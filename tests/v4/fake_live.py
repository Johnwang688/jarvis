"""A loopback stand-in for GPT-Live's WebSocket: one text frame per event, as strict as the published contract."""

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import struct
from threading import Condition, Thread
import time

MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
KEY = "fake-live-key"
VOICES = ("vesper", "meridian", "ripple", "stone", "cinder", "beacon")      # the masculine ones in OpenAI's guide
SPOKEN = ("session.commentary.append", "session.thinking.append", "session.instructions.append")


class FakeLive:
    """`with FakeLive() as live:` then point `live_url` at `live.url`. `live.peers[-1]` is the newest connection."""

    def __init__(self):
        self.changed = Condition()
        self.peers, self.refused = [], 0
        self.start_error = None         # an `error` event to answer session.start with
        self.dumb = False           # True: it takes session.start and never answers
        self.deaf = False           # True: nothing that is appended gets confirmed
        self.no = None                  # (HTTP status, error code) to refuse every connection with
        self.slow = 0.0                 # seconds until a connection is there

    def __enter__(self):
        fake = self

        class Handler(_Handler):
            live = fake

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"ws://127.0.0.1:{self.server.server_address[1]}/v1/live/sessions"
        Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_exc):
        for peer in self.peers:
            peer.drop()
        self.server.shutdown()
        self.server.server_close()

    @property
    def peer(self):
        return self.peers[-1]


class Peer:
    def __init__(self, live, handler):
        self.live, self.handler = live, handler
        self.events, self.open, self.audio = [], True, b""
        self.seconds = 0.0

    def of(self, kind):
        with self.live.changed:
            return [event for event in self.events if event["type"] == kind]

    def send(self, kind, **fields):
        data = json.dumps({"type": kind, "event_id": f"event_{time.monotonic_ns()}", **fields}).encode()
        head = bytes([0x81]) + (bytes([len(data)]) if len(data) < 126 else b"\x7e" + struct.pack(">H", len(data))
                                if len(data) < 65536 else b"\x7f" + struct.pack(">Q", len(data)))
        with self.live.changed:
            self.handler.wfile.write(head + data)
            self.handler.wfile.flush()

    def heard(self, words, start=0):
        """The owner says this, in pieces as the real service sends them."""
        for n, piece in enumerate(words.split(" ")):
            self.send("session.input_transcript.delta", delta=piece if n == 0 else " " + piece,
                      start_ms=start + n * 100, end_ms=start + n * 100 + 90)

    def says(self, words, samples=3200, start=0):
        self.send("session.output_transcript.delta", delta=words, start_ms=start, end_ms=start + 500)
        self.send("session.output_audio.delta", delta=base64.b64encode(b"\x10\x00" * samples).decode())

    def delegate(self, ident="item_1", offset=1000):
        self.send("session.delegation.created", offset_ms=offset,
                  delegation={"id": ident, "type": "delegation", "target": "client"})

    def usage(self, seconds):
        self.seconds = seconds
        self.send("session.usage.updated", usage={"type": "duration", "seconds": seconds})

    def drop(self):
        self.open = False
        try:
            self.handler.connection.shutdown(2)
        except OSError:
            pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    live = None

    def log_message(self, *_args):
        pass

    def do_GET(self):
        time.sleep(self.live.slow)
        if self.live.no is not None:
            status, code = self.live.no
            body = json.dumps({"error": {"code": code, "type": code, "message": "secret text"}}).encode()
            self.live.refused += 1
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path != "/v1/live/sessions" or self.headers.get("Authorization") != "Bearer " + KEY:
            self.live.refused += 1
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        accept = base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] + MAGIC).encode()).digest()).decode()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True
        peer = Peer(self.live, self)
        with self.live.changed:
            self.live.peers.append(peer)
        try:
            while (event := self._read()) is not None:
                self._take(peer, event)
        except (OSError, ValueError, struct.error):
            pass
        peer.open = False

    def _read(self):
        text = b""
        while True:
            head = self.rfile.read(2)
            if len(head) < 2:
                return None
            size = head[1] & 0x7F
            if size == 126:
                size = struct.unpack(">H", self.rfile.read(2))[0]
            elif size == 127:
                size = struct.unpack(">Q", self.rfile.read(8))[0]
            mask = self.rfile.read(4)
            data = bytes(byte ^ mask[n % 4] for n, byte in enumerate(self.rfile.read(size)))
            kind = head[0] & 0x0F
            if kind == 8:
                return None
            if kind == 9:
                with self.live.changed:
                    self.wfile.write(bytes([0x8A, len(data)]) + data)
                    self.wfile.flush()
                continue
            if kind == 10:
                continue
            text += data
            if head[0] & 0x80:
                return json.loads(text)

    def _take(self, peer, event):
        kind = event["type"]
        if not peer.events and kind != "session.start":
            return peer.send("error", error={"type": "invalid_request_error", "code": "session_not_started", "message": "x"})
        if kind == "session.start":
            session = event["session"]
            if self.live.start_error:
                peer.events.append(event)
                return peer.send("error", error=self.live.start_error)
            assert session["model"].startswith("gpt-live-") and session["audio"]["format"]["type"] == "audio/pcm"
            assert session["store"] is False and session["delegation"]["type"] == "client"
            voice = session["audio"]["output"]["voice"]
            if not isinstance(voice, dict) and voice not in VOICES:
                return peer.send("error", error={"type": "invalid_request_error", "code": "invalid_voice", "message": "x"})
        with self.live.changed:
            if kind == "session.input_audio.append":
                raw = base64.b64decode(event["audio"], validate=True)
                if len(raw) % 2:
                    return peer.send("error", error={"type": "invalid_request_error", "code": "bad_audio", "message": "x"})
                peer.audio += raw
            peer.events.append(event)
        if kind == "session.start" and self.live.dumb:
            return
        if kind == "session.start":
            peer.send("session.started", session={"id": "live_fixture", "status": "active", "expires_at": 1893456000})
        elif kind in SPOKEN and not self.live.deaf:
            peer.send(kind + "ed", client_event_id=event.get("event_id"), delegation_id=event.get("delegation_id"))
        elif kind == "session.close":
            peer.send("session.closed", usage={"type": "duration", "seconds": peer.seconds}, reason="client_request")
