"""The connector's MCP endpoint and timing log, from a plain HTTP client.

The server is stateless: no handshake, one JSON-RPC post per request, answered as JSON or an event stream.
Nothing is retried except after a 401, which the server answers before any tool runs, so an action never runs twice.
No token appears in any message, and every error is raised `from None` so none hides in a cause.
"""

import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import time

import httpx

from jarvis.v4 import link

RELINK = "Jarvis v4 isn't signed in to the connector. Run `jarvis v4 link`."
NOT_LOCAL = "The saved sign-in has an address that isn't the local connector's. Run `jarvis v4 link`."
_TIMEOUT = httpx.Timeout(10.0, read=None)   # a call's own deadline is asyncio's, so keepalive lines can't extend it
_HEADERS = {"Accept": "application/json, text/event-stream"}
_BODY_CAP = 2048
_REFRESH_S = 15.0


class ConnectorError(Exception):
    """`code`: not_linked, unreachable, refused, bad_answer or ended. `ran`: False means it certainly did not run."""

    def __init__(self, code: str, message: str, ran: bool | None = None):
        super().__init__(message)
        self.code, self.ran = code, ran


class _Unauthorized(Exception):
    pass


@contextmanager
def _wire():
    try:
        yield
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise ConnectorError("unreachable", "Can't reach the connector. Is it running?", ran=False) from None
    except (httpx.HTTPError, httpx.InvalidURL):   # InvalidURL: a senseless redirect, never followed
        raise ConnectorError("unreachable", "The connection to the connector broke.", ran=None) from None


class Connector:
    def __init__(self, url: str, link_file: Path):
        self.url, self.file = url.rstrip("/"), Path(link_file)
        self._http = httpx.AsyncClient(trust_env=False, timeout=_TIMEOUT, follow_redirects=False,
                                       limits=httpx.Limits(keepalive_expiry=4))   # Node closes idle sockets at 5 s
        self._refreshing: asyncio.Task | None = None

    def linked(self) -> bool:
        return link.read_link(self.file) is not None

    async def aclose(self) -> None:
        if self._refreshing is not None:      # the server may have issued a new pair already: save it first
            await asyncio.wait({self._refreshing}, timeout=5)
        await self._http.aclose()

    async def tools(self) -> tuple[str, list[dict]]:
        hello = await self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                               "clientInfo": {"name": "jarvis-v4", "version": "0"}}, 15.0)
        listed = await self._rpc("tools/list", {}, 15.0)
        return hello.get("instructions") or "", listed["tools"]

    async def call(self, name, arguments, *, task: str | None = None, timeout: float = 90.0,
                   over: asyncio.Event | None = None) -> dict:
        """One tool. Once `over` is set it isn't sent any more; a call that already left is followed to its answer."""
        params = {"name": name, "arguments": arguments}
        if task:
            params["_meta"] = {"jarvis/task": task}
        return await self._rpc("tools/call", params, timeout, over)

    async def post_task(self, record: dict) -> int:
        async def attempt(token):
            with _wire():
                reply = await self._http.post(self.url + "/logs/tasks", json=record, headers=_auth(token))
            if reply.status_code == 401:
                raise _Unauthorized
            return reply.status_code

        return await self._authed(attempt, 15.0)

    async def task_logs(self, limit: int) -> list[dict] | None:
        async def attempt(token):
            with _wire():
                reply = await self._http.get(self.url + "/logs", params={"kind": "task", "limit": limit},
                                             headers=_auth(token))
            if reply.status_code == 401:
                raise _Unauthorized
            return reply.json()["entries"] if reply.status_code == 200 else None

        try:
            return await self._authed(attempt, 15.0)
        except (ConnectorError, ValueError, KeyError, TypeError):
            return None

    async def _rpc(self, method: str, params: dict, timeout: float, over: asyncio.Event | None = None) -> dict:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}

        async def attempt(token):
            with _wire():
                async with self._http.stream("POST", self.url + "/mcp", json=body, headers=_auth(token)) as reply:
                    if reply.status_code != 200:
                        await reply.aread()
                        if reply.status_code == 401:
                            raise _Unauthorized
                        raise ConnectorError("refused", f"The connector answered {reply.status_code}.")
                    # A picture is megabytes of base64 on one line: hand it over as parsed, no more.
                    if "event-stream" not in reply.headers.get("content-type", ""):
                        return _result(json.loads(await reply.aread()))
                    async for line in reply.aiter_lines():
                        if line.startswith("data:"):
                            message = json.loads(line[5:])
                            if message.get("id") == 1:
                                return _result(message)
            raise ConnectorError("bad_answer", "The connector ended without an answer.")

        try:
            return await self._authed(attempt, timeout, over)
        except ValueError:
            raise ConnectorError("bad_answer", "The connector gave an answer I couldn't read.") from None

    async def _authed(self, attempt, timeout: float, over: asyncio.Event | None = None):
        try:
            async with asyncio.timeout(timeout):
                token = await self._token_unless(over)
                try:
                    return await attempt(token)
                except _Unauthorized:
                    pass
                token = await self._token_unless(over, stale=token)
                try:
                    return await attempt(token)
                except _Unauthorized:
                    raise ConnectorError("not_linked", RELINK, ran=False) from None
        except TimeoutError:
            raise ConnectorError("unreachable", "The connector didn't answer in time.", ran=None) from None

    async def _token_unless(self, over: asyncio.Event | None, stale: str | None = None) -> str:
        """The token for a send that follows at once, or an error when the request ended while it was being renewed."""
        if over is None:
            return await self._token(stale)
        token, ended = asyncio.ensure_future(self._token(stale)), asyncio.ensure_future(over.wait())
        try:
            await asyncio.wait({token, ended}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            token.cancel()      # the renewal itself is shielded and still saves what it gets
            ended.cancel()
            await asyncio.gather(token, ended, return_exceptions=True)
        if over.is_set():       # last: nothing is awaited between this and the send
            raise ConnectorError("ended", "This request is ending.", ran=False)
        return token.result()

    async def _token(self, stale: str | None = None) -> str:
        """A good access token; `stale` is one the server just refused."""
        data = link.read_link(self.file)     # every time: a new `jarvis v4 link` is picked up without a restart
        if data is None or data["url"] != self.url:     # a sign-in is only ever sent to the address that gave it
            raise ConnectorError("not_linked", RELINK, ran=False)
        if data["accessToken"] != stale and data["accessExpiresAt"] - time.time() > link.REFRESH_BEFORE_S:
            return data["accessToken"]
        if self._refreshing is None or self._refreshing.done():
            # Own task, shielded: cancelling a call must not lose a rotated pair the server already issued.
            self._refreshing = asyncio.create_task(self._refresh(data))
            self._refreshing.add_done_callback(lambda task: task.cancelled() or task.exception())
        return await asyncio.shield(self._refreshing)

    async def _refresh(self, data: dict) -> str:
        try:
            endpoint = link.local_endpoint(self.url, data["tokenPath"])
        except ValueError:
            raise ConnectorError("not_linked", NOT_LOCAL, ran=False) from None
        try:
            async with asyncio.timeout(_REFRESH_S):     # every later call joins this one: it can't hang for ever
                with _wire():
                    reply = await self._http.post(endpoint, data={
                        "grant_type": "refresh_token", "refresh_token": data["refreshToken"],
                        "client_id": data["clientId"], "resource": data["resource"]})
        except TimeoutError:
            raise ConnectorError("unreachable", "The connector didn't renew the sign-in in time.", ran=False) from None
        if reply.status_code in (400, 401):
            raise ConnectorError("not_linked", RELINK, ran=False)
        try:
            reply.raise_for_status()
            fresh = {**data, **link.token_fields(reply.json())}
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise ConnectorError("unreachable", "The connector wouldn't renew the sign-in.", ran=False) from None
        current = link.read_link(self.file)
        if current is not None and current["refreshToken"] != data["refreshToken"]:
            return current["accessToken"]     # `jarvis v4 link` ran meanwhile: its sign-in wins
        link.write_link(self.file, fresh)     # saved before anything uses it: the old refresh token is dead now
        return fresh["accessToken"]


def _auth(token: str) -> dict:
    return {**_HEADERS, "Authorization": f"Bearer {token}"}


def _result(message: dict) -> dict:
    if "error" in message:
        text = str((message["error"] or {}).get("message", ""))[:_BODY_CAP]
        raise ConnectorError("refused", f"The connector refused the request: {text}".strip(), ran=None)
    return message["result"]
