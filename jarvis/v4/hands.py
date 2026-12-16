"""The connector's tools as the session's tools.

Hidden ones are left out, speed defaults are filled in, and every call is tagged with its task, timed,
and held at the owner's approval when the connector asks for it.
"""

import asyncio
from datetime import datetime, timezone
import json
import re
from urllib.parse import urlsplit

from claude_agent_sdk._internal._mcp_compat import build_tool_server
from mcp.types import CallToolResult, Tool

from jarvis.v4.connector import ConnectorError

T3_TOOLS = frozenset({"list_projects", "list_threads", "start_manager_thread", "start_thread", "message_thread",
                      "get_thread_status", "get_pending_requests", "answer_pending_request", "wait_for_threads",
                      "search_logs", "get_logs"})
# v4 waits for approvals and threads itself; the logs are for the owner's `timings`.
HIDDEN = frozenset({"await_approval", "cancel_approval", "wait_for_threads", "search_logs", "get_logs"})
THREAD_TOOLS = ("start_thread", "start_manager_thread")
BENCHMARK = ("quiz", "quizRun")
SKIPPED = "Skipped: an earlier action in this step failed or wasn't approved. Look at the screen first."
REPORTING = "No tools while you report on a thread. Say it in one or two sentences."
DICTATE = Tool.model_validate({
    "name": "dictate",
    "description": "Type the owner's own dictated words into the focused app. Line breaks become spaces "
                   "unless newlines is true, which is only for when he asked for a new line or Enter.",
    "inputSchema": {"type": "object", "required": ["text"], "properties": {
        "text": {"type": "string", "minLength": 1, "maxLength": 5000},
        "newlines": {"type": "boolean", "default": False}}},
    "annotations": {"destructiveHint": True}})
_BREAKS = re.compile(r"[\r\n]+")


def kind_of(ran) -> str:
    """What the request turned out to be, from the tools that ran. Nothing reads his words."""
    if any(name in THREAD_TOOLS and ok for name, ok in ran):
        return "thread"
    if any(name == "dictate" for name, _ in ran):
        return "dictation"
    return "computer" if any(name not in T3_TOOLS for name, _ in ran) else "chat"


def first_text(raw: dict) -> str:
    return next((block.get("text", "") for block in raw.get("content") or () if block.get("type") == "text"), "")


def fields(raw: dict) -> dict:
    try:
        data = json.loads(first_text(raw))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _failed(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def web(link) -> bool:
    return (isinstance(link, str) and link.isprintable() and " " not in link
            and urlsplit(link).scheme in ("http", "https"))


class Hands:
    def __init__(self, connector, settings, tools: list[dict]):
        self.connector, self.settings = connector, settings
        self.tools, self._props = {}, {}
        for raw in tools:
            if raw["name"] not in HIDDEN:
                clean = _without_benchmark(raw)
                self.tools[raw["name"]] = Tool.model_validate(clean)
                self._props[raw["name"]] = clean["inputSchema"]["properties"]
        if "type_text" in self.tools:
            self.tools["dictate"] = DICTATE
        self.names = tuple(self.tools)
        self.has_pc = any(name not in T3_TOOLS and name != "dictate" for name in self.names)
        self.signature = json.dumps([tool.model_dump(mode="json", exclude_none=True) for tool in self.tools.values()],
                                    sort_keys=True)

    def server(self, session) -> dict:
        """The in-process MCP server for one session; its calls belong to whatever turn the session is running."""
        async def run(name, arguments):
            return CallToolResult.model_validate(await self._run(session.turn, name, arguments))

        return {"type": "sdk", "name": "jarvis",
                "instance": build_tool_server("jarvis", "1.0.0", list(self.tools.values()), run)}

    async def _run(self, turn, name, arguments) -> dict:
        if turn is None or name not in self.tools:
            return _failed("No such tool.")
        if turn.report:
            return _failed(REPORTING)
        turn.tool_start()
        try:
            async with turn.lock:     # the CLI may send a step's calls together; they run one after another
                if turn.interrupt.is_set():
                    return _failed("This request is ending.")
                if turn.skip:
                    await asyncio.sleep(0.05)   # the frame that clears the flag may not have been read yet
                    if turn.skip:
                        return _failed(SKIPPED)
                raw, ok = await self._act(turn, name, arguments)
                turn.ran.append((name, ok))
                if not ok:
                    turn.skip = True
                elif name in THREAD_TOOLS:
                    self._started(turn, arguments, raw)
                return raw
        finally:
            turn.tool_end()

    async def _act(self, turn, name, arguments) -> tuple[dict, bool]:
        arguments = {key: value for key, value in arguments.items() if key not in BENCHMARK}
        turn.emit("action", name=name)
        if name == "dictate":
            text = arguments["text"]
            target, arguments = "type_text", {"text": text if arguments.get("newlines") else _BREAKS.sub(" ", text).strip()}
        else:
            target = name
        try:
            with turn.clock.action():
                raw = await self.connector.call(target, self._speedy(target, arguments), task=turn.clock.id,
                                                timeout=self.settings.call_timeout)
            held = fields(raw)
            if held.get("status") == "needs_approval" and isinstance(held.get("approvalId"), str):
                return await self._hold(turn, held)
        except ConnectorError as error:
            ran = "It didn't run." if error.ran is False else "It may have run; look before doing it again."
            return _failed(f"{error} {ran}"), False
        return raw, not raw.get("isError")

    def _speedy(self, name, arguments) -> dict:
        """The owner waits on every picture, so ask for the quick kind unless the model chose."""
        props = self._props[name]
        shot = name == "screenshot" or (
            "screenshot" in props and arguments.get("screenshot", props["screenshot"].get("default", True)) is not False)
        if not shot:
            return arguments
        arguments = dict(arguments)
        if "settleMs" in props:
            arguments.setdefault("settleMs", self.settings.settle_ms)
        if "fastShot" in props and not (name == "screenshot" and arguments.get("region")):
            arguments.setdefault("fastShot", True)
        return arguments

    async def _hold(self, turn, held) -> tuple[dict, bool]:
        """Wait here for the owner so the model doesn't spend steps polling. Returns the final answer."""
        link = held.get("approveAt")
        turn.emit("approval", link=link if web(link) else None, summary=str(held.get("summary") or ""),
                  expiresAt=held.get("expiresAt"))
        approval_id, final = held["approvalId"], None
        try:
            with turn.clock.stage("approval"):
                while final is None:
                    answer = await self._poll(turn, approval_id)
                    if answer is None:
                        break
                    if fields(answer).get("status") not in ("pending", "approved"):
                        final = answer
        except ConnectorError:
            pass
        if final is None:     # stopped, or the connector went away: nobody else can free the PC
            await self._withdraw(turn, approval_id)
            turn.emit("approval_settled", status="cancelled")
            return _failed("The approval was withdrawn. Nothing was done."), False
        status = fields(final).get("status")
        turn.emit("approval_settled", status=status if isinstance(status, str) else "unknown")
        return final, status == "executed"

    async def _poll(self, turn, approval_id) -> dict | None:
        """One await_approval, or None when the turn is ended first."""
        poll = self.settings.approval_poll_s
        call = asyncio.ensure_future(self.connector.call(
            "await_approval", {"approvalId": approval_id, "timeoutSeconds": poll}, task=turn.clock.id, timeout=poll + 30))
        ended = asyncio.ensure_future(turn.interrupt.wait())
        try:
            await asyncio.wait({call, ended}, return_when=asyncio.FIRST_COMPLETED)
            return call.result() if call.done() else None
        finally:
            call.cancel()
            ended.cancel()
            await asyncio.gather(call, ended, return_exceptions=True)

    async def _withdraw(self, turn, approval_id) -> None:
        try:
            await asyncio.shield(self.connector.call("cancel_approval", {"approvalId": approval_id},
                                                     task=turn.clock.id, timeout=5.0))
        except ConnectorError:
            pass

    @staticmethod
    def _started(turn, arguments, raw) -> None:
        thread = fields(raw).get("threadId")
        if isinstance(thread, str):
            link = fields(raw).get("link")
            now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            turn.threads.append({"id": thread, "title": str(arguments.get("title") or ""),
                                 "link": link if web(link) else None, "at": now})


def _without_benchmark(raw: dict) -> dict:
    """The quiz fields are for the owner's timed runs; the model never sees them."""
    schema = dict(raw["inputSchema"])
    schema["properties"] = {key: value for key, value in schema.get("properties", {}).items() if key not in BENCHMARK}
    if "required" in schema:
        schema["required"] = [key for key in schema["required"] if key not in BENCHMARK]
    return {**raw, "inputSchema": schema}
