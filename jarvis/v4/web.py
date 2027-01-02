"""The HUD: a small page on this computer only, and the two routes it reads and commands the service through.

The page is served to anyone who asks on 127.0.0.1 and holds nothing. Reading the state or sending a command takes
a key made fresh at each start, which reaches the page in the address's fragment, so it is never sent as a path.
The server runs on its own threads; commands are run on the service's loop.
"""

import asyncio
from concurrent.futures import TimeoutError as NotYet
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
from threading import Event, Thread
import time

from jarvis import config

PAGES = {"/": ("index.html", "text/html"), "/hud.js": ("hud.js", "text/javascript"), "/hud.css": ("hud.css", "text/css")}
# `hud` is left out on purpose: it hands out the key.
OPS = frozenset("state say stop steer voice mute hush manager settings read withdraw open".split())
FIELDS = frozenset("id text on engine mic speaker provider model effort cloudAllowed voiceId voiceDescription usdLimit "
                   "idleSeconds".split())
BODY_LIMIT = 32 * 1024
DRAIN_LIMIT = 1024 * 1024
POLL_S = 20.0
COMMAND_S = 60.0
SLICE_S = 0.25          # how soon a waiting request notices that the server is closing
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


class Web:
    def __init__(self, service, *, port: int | None = None):
        self.service = service
        self.url = ""
        self._port = service.s.hud_port if port is None else port
        self._key = secrets.token_urlsafe(32)
        self._closing = Event()
        self._server = None
        self._loop = None

    async def start(self) -> bool:
        """False when the port is taken: Jarvis runs on without the page."""
        folder = Path(__file__).with_name("hud")
        pages = {path: ((folder / name).read_bytes(), kind) for path, (name, kind) in PAGES.items()}
        try:
            server = _Server(("127.0.0.1", self._port), _Handler)
        except OSError:
            return False
        server.web, server.pages = self, pages
        self._server, self._loop = server, asyncio.get_running_loop()
        Thread(target=server.serve_forever, args=(0.1,), name="v4-hud", daemon=True).start()
        self.url = f"http://localhost:{server.server_address[1]}/#k={self._key}"
        return True

    async def close(self) -> None:
        self._closing.set()
        server, self._server = self._server, None
        if server is not None:
            await asyncio.to_thread(server.shutdown)
            server.server_close()

    # The rest runs on a request's thread.

    def allows(self, header: str) -> bool:
        return hmac.compare_digest(header.encode("latin-1", "replace"), f"Bearer {self._key}".encode())

    def state(self, rev: int, boot: str) -> tuple[int, dict | None]:
        """The state once it is newer than what the page has; nothing after a while, so the page asks again."""
        hub = self.service.hub
        if boot != hub.boot:
            return 200, hub.snapshot()
        end = time.monotonic() + POLL_S
        while not self._closing.is_set():
            left = end - time.monotonic()
            if left <= 0:
                return 204, None
            state = hub.wait(rev, min(SLICE_S, left))
            if state is not None:
                return 200, state
        return 503, None

    def command(self, op: str, fields: dict) -> tuple[int, dict]:
        try:
            future = asyncio.run_coroutine_threadsafe(self.service.command(op, **fields), self._loop)
        except RuntimeError:            # the loop has ended
            return 503, {"ok": False, "message": "Jarvis is stopping."}
        end = time.monotonic() + COMMAND_S
        while not self._closing.is_set() and time.monotonic() < end:
            try:
                return 200, future.result(SLICE_S)
            except NotYet:
                if future.done():       # the command's own time limit, not this wait's
                    break
            except Exception:
                return 500, {"ok": False, "message": "That didn't work. The service log has a code for it."}
        # Not cancelled: an action that started must finish on its own terms.
        return 200, {"ok": False, "message": "No answer yet. Check the list before trying again."}


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False      # a page that is waiting for news never holds up the end

    def handle_error(self, request, client_address):
        pass                    # a traceback could carry what was typed


class _Handler(BaseHTTPRequestHandler):
    server_version = "jarvis"
    sys_version = ""
    timeout = 15

    def log_message(self, *args):
        pass                    # logs never hold what was typed

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if not self._own():
            return self._say(403, "Not from here.")
        if path in self.server.pages:
            body, kind = self.server.pages[path]
            return self._send(200, body, f"{kind}; charset=utf-8")
        if path != "/api/state":
            return self._say(404, "Nothing here.")
        if not self._keyed():
            return
        given = dict(part.partition("=")[::2] for part in query.split("&"))
        try:
            rev = int(given.get("rev", "-1"))
        except ValueError:
            rev = -1
        status, state = self.server.web.state(rev, given.get("boot", ""))
        self._send(status, b"" if state is None else json.dumps(state).encode())

    def do_POST(self):
        length = self.headers.get("Content-Length", "")
        length = int(length) if length.isascii() and length.isdigit() and len(length) < 10 else None
        if length is None or length > BODY_LIMIT:
            if length is not None:
                self.rfile.read(min(length, DRAIN_LIMIT))       # so that the refusal arrives
            return self._say(411 if length is None else 413, "That is too much to send at once.")
        raw = self.rfile.read(length)
        if not self._own():
            return self._say(403, "Not from here.")
        if self.path != "/api/do":
            return self._say(404, "Nothing here.")
        if not self._keyed():
            return
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("op"), str):
            return self._say(400, "That wasn't a command.")
        op = body.pop("op")
        if op not in OPS:
            return self._say(403, "The page can't do that.")
        if not set(body) <= FIELDS:
            return self._say(400, "That command has a field the page doesn't send.")
        if body.get("cloudAllowed") is True:        # the terminal says what it sends and costs, and asks for a yes
            return self._say(403, "Run `jarvis v4 voice gpt-live` in a terminal to allow that.")
        status, answer = self.server.web.command(op, body)
        self._send(status, json.dumps(answer).encode())

    def _own(self) -> bool:
        """This computer by its own name, and no other site asking through the browser."""
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or not config.own_host_header(hosts[0], self.server.server_address[1]):
            return False
        if self.path.startswith("/api/") and self.headers.get("Sec-Fetch-Site") == "cross-site":
            return False
        return self.headers.get_all("Origin", []) in ([], [f"http://{hosts[0]}"])

    def _keyed(self) -> bool:
        allowed = self.server.web.allows(self.headers.get("Authorization", ""))
        if not allowed:
            self._say(401, "Open this window again with `jarvis v4 hud`.")
        return allowed

    def _say(self, status: int, message: str) -> None:
        self._send(status, json.dumps({"ok": False, "message": message}).encode())

    def _send(self, status: int, body: bytes, kind: str = "application/json") -> None:
        try:
            self.send_response(status)
            for name, value in {**HEADERS, "Content-Type": kind, "Content-Length": str(len(body))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass                # the page went away
