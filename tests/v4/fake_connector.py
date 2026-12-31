"""A loopback stand-in for the T3 connector: its OAuth, /mcp and /logs, with no PC and no T3.

Answers the way the real server does: stateless MCP over an event stream, 401 before any tool runs,
rotating refresh tokens, and `POST /logs/tasks` as strict as the written contract.
"""

import base64
from datetime import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
from threading import Event, Lock, Thread
import time
from urllib.parse import parse_qs, urlencode, urlsplit

TOOLS = json.loads((Path(__file__).parent / "fixtures/connector_tools.json").read_text())
T3_TOOLS = {"list_projects", "list_threads", "start_manager_thread", "start_thread", "message_thread",
            "get_thread_status", "get_pending_requests", "answer_pending_request", "wait_for_threads",
            "search_logs", "get_logs"}
PASSWORD = "fake-connector-password"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
# The public name the real server advertises. Nothing may ever be sent there.
PUBLIC = "https://connector.example.invalid"
INSTRUCTIONS = "Fixture instructions from the connector."
PICTURE = base64.b64encode(b"\xff\xd8fixture-jpeg" * 40).decode()

# Copied from the written contract on purpose, not imported from jarvis.v4.records.
_TIMES = {"totalMs", "requestMs", "endpointMs", "sttMs", "modelFirstMs", "modelMs", "firstActionMs", "actionsMs",
          "speechFirstMs", "speechMs", "approvalMs", "unexplainedMs"}
_COUNTS = {"modelSteps", "inputTokens", "cachedTokens", "outputTokens", "actions"}
_WORDS = {"kind": {"chat", "computer", "dictation", "thread"}, "input": {"voice", "typed"},
          "session": {"warm", "spare", "cold"}, "outcome": {"done", "failed", "stopped", "timeout"}}


def text(value, **fields):
    body = value if isinstance(value, str) else json.dumps(value, indent=1)
    return {"content": [{"type": "text", "text": body}], **fields}


def done(summary="Click", picture=True):
    answer = text({"status": "done", "summary": summary})
    if picture:
        answer["content"].append({"type": "image", "data": PICTURE, "mimeType": "image/jpeg"})
    return answer


def held(approval_id="approval-fixture-1", link="http://localhost:9/approvals/approval-fixture-1"):
    return text({"status": "needs_approval", "approvalId": approval_id, "summary": 'Click "Delete" button',
                 "reasons": ['the click target is "Delete"'], "approveAt": link,
                 "expiresAt": "2030-01-08T10:00:00.000Z", "next": "In your reply, show the link."})


class FakeConnector:
    """`with FakeConnector() as c:` then read `c.url`, `c.calls`, `c.tasks`."""

    def __init__(self):
        self.lock = Lock()
        self.calls = []           # {name, arguments, meta, at, client}
        self.tasks = {}           # id -> record
        self.task_posts = 0
        self.replies = {}         # tool name -> result, or function(arguments) -> result
        self.pc_online = True
        self.task_endpoint = True  # False: today's connector, which has no such route
        self.tasks_answer = None   # a forced (status, body) for POST /logs/tasks
        self.clients, self.codes, self.pages = {}, {}, {}
        self.access, self.refresh = {}, {}
        self.refreshes = self.password_tries = 0
        self.refuse_next = 0       # answer this many /mcp posts with 401
        self.release = Event()     # ends the blocking replies below
        self.aborted = []          # names of calls whose caller went away
        self.list_calls = 0
        self.requests = []         # (method, path) of every request, in order
        self.endpoints = {}        # answers other addresses than the usual ones, by their name in the metadata
        self.moved = {}            # path -> address it redirects to

    def __enter__(self):
        fake = self

        class Handler(_Handler):
            connector = fake

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_exc):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()

    def issue(self, client="fixture-client"):
        """A signed-in client without the sign-in: the token response."""
        access, refresh = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        with self.lock:
            self.access[access] = client
            self.refresh[refresh] = client
        return {"access_token": access, "refresh_token": refresh, "token_type": "bearer", "expires_in": 3600}

    def revoke_access(self):
        with self.lock:
            self.access.clear()

    def named(self, name):
        with self.lock:
            return [call for call in self.calls if call["name"] == name]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 5
    connector = None

    def log_message(self, *_args):
        pass

    def _send(self, status, body, kind="application/json", headers=()):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _client(self):
        token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
        with self.connector.lock:
            return self.connector.access.get(token)

    def _redirected(self, path):
        with self.connector.lock:
            self.connector.requests.append((self.command, path))
        if path in self.connector.moved:
            self._send(307, "", headers=[("Location", self.connector.moved[path])])
        return path in self.connector.moved

    def do_GET(self):
        fake, url = self.connector, urlsplit(self.path)
        if self._redirected(url.path):
            return None
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        if url.path == "/.well-known/oauth-protected-resource/mcp":
            return self._send(200, {"resource": PUBLIC + "/mcp", "authorization_servers": [PUBLIC + "/"]})
        if url.path == "/.well-known/oauth-authorization-server":
            return self._send(200, {"issuer": PUBLIC + "/", "authorization_endpoint": PUBLIC + "/authorize",
                                    "token_endpoint": PUBLIC + "/token", "registration_endpoint": PUBLIC + "/register",
                                    **fake.endpoints})
        if url.path == "/authorize":
            client = fake.clients.get(query.get("client_id"))
            if (client is None or query.get("redirect_uri") not in client["redirect_uris"]
                    or query.get("code_challenge_method") != "S256" or query.get("resource") != PUBLIC + "/mcp"):
                return self._send(400, {"error": "invalid_request"})
            page = secrets.token_urlsafe(16)
            fake.pages[page] = query
            return self._send(200, f'<form><input type="hidden" name="req" value="{page}"></form>', "text/html")
        if url.path == "/logs":
            if self._client() is None:
                return self._send(401, {"error": "invalid_token"})
            if query.get("kind") == "task":
                if not fake.task_endpoint:
                    return self._send(400, {"error": "invalid_request", "fields": ["kind"]})
                rows = [{**row, "taskKind": row["kind"], "kind": "task"} for row in fake.tasks.values()]
                rows.sort(key=lambda row: row["startedAt"], reverse=True)
                return self._send(200, {"entries": rows[:int(query.get("limit", 50))], "nextCursor": None})
        return self._send(404, {"error": "not_found"})

    def do_POST(self):
        fake, path = self.connector, urlsplit(self.path).path
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self._redirected(path):
            return None
        if path in ("/register", "/mcp", "/logs/tasks"):
            body = json.loads(raw)
        else:
            body = {key: values[0] for key, values in parse_qs(raw.decode()).items()}
        if path == "/register":
            if body.get("redirect_uris") != [REDIRECT]:
                return self._send(400, {"error": "invalid_client_metadata"})
            client = {**body, "client_id": secrets.token_hex(8)}
            fake.clients[client["client_id"]] = client
            return self._send(201, client)
        if path == "/approve":
            fake.password_tries += 1
            page = fake.pages.get(body.get("req"))
            if page is None:
                return self._send(400, "expired", "text/plain")
            if body.get("password") != PASSWORD:
                return self._send(401, "Wrong password.", "text/html")
            code = secrets.token_urlsafe(16)
            fake.codes[code] = page
            return self._send(302, "", headers=[(
                "Location", page["redirect_uri"] + "?" + urlencode({"code": code, "state": page.get("state", "")}))])
        if path == "/token":
            return self._token(body)
        if self._client() is None:
            return self._send(401, {"error": "invalid_token"})
        if path == "/mcp":
            return self._mcp(body)
        if path == "/logs/tasks" and fake.task_endpoint:
            return self._task(raw, body)
        return self._send(404, {"error": "not_found"})

    def _token(self, body):
        fake = self.connector
        if body.get("grant_type") == "authorization_code":
            page = fake.codes.pop(body.get("code"), None)
            digest = hashlib.sha256(body.get("code_verifier", "").encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if page is None or page["code_challenge"] != challenge or page["client_id"] != body.get("client_id"):
                return self._send(400, {"error": "invalid_grant"})
            return self._send(200, fake.issue(page["client_id"]))
        with fake.lock:
            fake.refreshes += 1
            client = fake.refresh.pop(body.get("refresh_token"), None)
            if client is not None:
                fake.access = {token: owner for token, owner in fake.access.items() if owner != client}
        if client is None:
            return self._send(400, {"error": "invalid_grant"})
        return self._send(200, fake.issue(client))

    def _mcp(self, body):
        fake, client = self.connector, self._client()
        if fake.refuse_next:
            fake.refuse_next -= 1
            return self._send(401, {"error": "invalid_token"})
        method, params = body["method"], body.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "t3-connector", "version": "0"}, "instructions": INSTRUCTIONS}
        elif method == "tools/list":
            fake.list_calls += 1
            result = {"tools": [tool for tool in TOOLS if fake.pc_online or tool["name"] in T3_TOOLS]}
        else:
            name, arguments = params["name"], params.get("arguments") or {}
            with fake.lock:
                fake.calls.append({"name": name, "arguments": arguments, "meta": params.get("_meta"),
                                   "at": time.monotonic(), "client": client})
            reply = fake.replies.get(name, done())
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self._gone = False
            result = reply(arguments) if callable(reply) else reply
            while isinstance(result, Event):   # a reply that blocks until the test lets it go
                gate = result
                while not gate.wait(0.05):
                    try:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    except OSError:
                        with fake.lock:
                            fake.aborted.append(name)
                        return
                result = getattr(gate, "result", done())
            answer = {"jsonrpc": "2.0", "id": body["id"], "result": result}
            try:
                self.wfile.write(b": keepalive\n\nevent: message\ndata: " + json.dumps(answer).encode() + b"\n\n")
            except OSError:
                pass
            return
        answer = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        return self._send(200, f"event: message\ndata: {json.dumps(answer)}\n\n", "text/event-stream")

    def _task(self, raw, body):
        fake = self.connector
        fake.task_posts += 1
        if fake.tasks_answer is not None:
            return self._send(*fake.tasks_answer)
        if len(raw) > 8192:
            return self._send(413, {"error": "too_large"})
        if set(body) - _TIMES - _COUNTS - set(_WORDS) - {"id", "startedAt", "model"}:
            return self._send(400, {"error": "invalid_request", "fields": []})
        bad = [key for key, words in _WORDS.items() if body.get(key) not in words]
        bad += [key for key in _TIMES | _COUNTS if body.get(key) is not None and not (
            type(body[key]) is int and 0 <= body[key] <= (86_400_000 if key in _TIMES else 100_000_000))]
        if not re.fullmatch(r"vt_[A-Za-z0-9_-]{22}", str(body.get("id"))):
            bad.append("id")
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,63}", str(body.get("model"))):
            bad.append("model")
        if datetime.fromisoformat(body["startedAt"]).tzinfo is None:
            bad.append("startedAt")
        if bad:
            return self._send(400, {"error": "invalid_request", "fields": sorted(bad)})
        with fake.lock:
            known = fake.tasks.setdefault(body["id"], body)
        if known != body:
            return self._send(409, {"error": "conflict"})
        return self._send(201, {"id": body["id"]})
