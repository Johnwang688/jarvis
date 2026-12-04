"""A Discord gateway and a tool-free responder for the configured group."""

from collections import deque
import json
import logging
import math
import threading
import time

from jarvis import config, untrusted
from . import group


REPLY_LIMIT = 1900
QUEUE_LIMIT = 5
QUESTION_LIMIT = 1500
_QUESTION_FENCE_LIMIT = 2000
_GUARD_NOTICE = "I've hit my reply limit for now. I'll be back in a bit."
_FAILED_ANSWER = "I couldn't answer that just now."
_INTENTS = (1 << 9) | (1 << 15)
_GATEWAY = "wss://gateway.discord.gg/?v=10&encoding=json"
_SOCKET_TIMEOUT = 4.0
_STOP_GRACE = 5.0
_INTENT_PROBLEM = (
    "Discord does not let the bot read message text. "
    "Turn on Message Content Intent for the bot, then restart Jarvis."
)
_FATAL_CLOSES = {
    4004: "Discord refused the bot login. Run jarvis auth discord again.",
    4013: _INTENT_PROBLEM,
    4014: _INTENT_PROBLEM,
}
LOG = logging.getLogger(__name__)


class GatewayClosed(RuntimeError):
    def __init__(self, code: int):
        self.code = code
        super().__init__(f"Discord gateway closed ({code}).")


def _is_id(value) -> bool:
    return isinstance(value, str) and bool(value)


def question_text(message: dict, bot_id: str) -> str:
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        return ""
    content = content.replace(f"<@{bot_id}>", "").replace(f"<@!{bot_id}>", "")
    return group.one_line(content).strip()[:QUESTION_LIMIT]


def should_reply(message: dict, bot_id: str, setting: group.Setting) -> bool:
    if not _is_id(bot_id) or not isinstance(message, dict) or not isinstance(setting, group.Setting):
        return False
    if message.get("guild_id") != setting.guild_id or message.get("channel_id") != setting.channel_id:
        return False
    kind = message.get("type", 0)
    if type(kind) is not int or kind not in (0, 19) or "webhook_id" in message:
        return False
    author = message.get("author")
    if not isinstance(author, dict) or not _is_id(author.get("id")) or author["id"] == bot_id:
        return False
    if author.get("bot", False) is not False:
        return False
    mentions = message.get("mentions")
    return (
        isinstance(mentions, list)
        and all(isinstance(mention, dict) and _is_id(mention.get("id")) for mention in mentions)
        and any(mention["id"] == bot_id for mention in mentions)
        and bool(question_text(message, bot_id))
    )


def _load_setting(path) -> group.Setting | None:
    try:
        return group.load(path)
    except group.GroupError:
        return None


class ReplyCap:
    def __init__(self, per_hour: int, per_day: int, *, clock=time.monotonic):
        self._per_hour = per_hour
        self._per_day = per_day
        self._clock = clock
        self._hour = deque()
        self._day = deque()
        self._noticed = False
        self._lock = threading.Lock()

    def take(self) -> str:
        with self._lock:
            now = self._clock()
            for window, duration in ((self._hour, 3600), (self._day, 86400)):
                while window and window[0] <= now - duration:
                    window.popleft()
            if len(self._hour) < self._per_hour and len(self._day) < self._per_day:
                self._hour.append(now)
                self._day.append(now)
                self._noticed = False
                return "ok"
            if self._noticed:
                return "quiet"
            self._noticed = True
            return "notice"


def _asker(author: dict) -> str:
    name = author.get("global_name")
    if not isinstance(name, str) or not name:
        name = author.get("username")
    name = group.format_author(name).strip() if isinstance(name, str) else ""
    return untrusted.neutralize_markers(name) or "A group member"


class Responder:
    def __init__(self, *, client_factory=None, completion=None, cap=None, path=None):
        self._client_factory = group.Client if client_factory is None else client_factory
        self._completion = completion
        self._cap = cap if cap is not None else ReplyCap(
            config.V3_GROUP_REPLIES_PER_HOUR, config.V3_GROUP_REPLIES_PER_DAY,
        )
        self._path = path

    def respond(self, message: dict, bot_id: str) -> str:
        try:
            setting = _load_setting(self._path)
            if setting is None or not should_reply(message, bot_id, setting):
                return "ignored"
            message_id = message.get("id")
            if not _is_id(message_id):
                return "ignored"
            decision = self._cap.take()
            if decision == "quiet":
                return "quiet"
            client = self._client_factory(setting)

            def deliver(text):
                # The owner may have turned the channel off or changed it while the model answered.
                if _load_setting(self._path) != setting:
                    return False
                client.reply(message_id, text)
                return True

            if decision == "notice":
                client.reply(message_id, _GUARD_NOTICE)
                return "notice"
            try:
                client.typing()
            except Exception:
                LOG.warning("Group typing failed.")
            history = group.fence_history(client.recent(group.READ_COUNT))
            question = untrusted.fence_chat(
                question_text(message, bot_id), "a group member's message", _QUESTION_FENCE_LIMIT,
            )
            name = _asker(message["author"])
            messages = [
                {"role": "system", "content": config.V3_GROUP_REPLY_PROMPT},
                {"role": "user", "content": (
                    f"{history}\n\nThe question is from {name}.\n{question}\n\n"
                    "Please reply to that group member."
                )},
            ]
            from jarvis import llm, models

            completion = llm.chat if self._completion is None else self._completion
            try:
                reply = completion(models.tier("orchestrator"), messages, max_tokens=700, cache=False)
            except Exception:
                LOG.warning("Group completion failed.")
                deliver(_FAILED_ANSWER)
                return "failed"
            text = getattr(reply, "text", None)
            if not isinstance(text, str) or not (text := untrusted.strip_invisible(text).strip()):
                return "failed"
            return "replied" if deliver(text[:REPLY_LIMIT]) else "ignored"
        except Exception:
            LOG.warning("Group answer failed.")
            return "failed"


class _Connection:
    def __init__(self, socket, timeout_error):
        self._socket = socket
        self._timeout_error = timeout_error

    def send_json(self, payload: dict) -> None:
        self._socket.send(json.dumps(payload))

    def recv_json(self, timeout: float) -> dict | None:
        self._socket.settimeout(timeout)
        try:
            opcode, data = self._socket.recv_data()
        except self._timeout_error:
            return None
        if opcode == 8:  # A close frame starts with a two-byte network-order code.
            raise GatewayClosed(int.from_bytes(data[:2], "big") if len(data) >= 2 else 0)
        frame = json.loads(data)
        if not isinstance(frame, dict):
            raise ValueError("Expected a Discord gateway object.")
        return frame

    def close(self) -> None:
        self._socket.close(timeout=0)


def _connect(_token):
    import websocket

    socket = websocket.create_connection(_GATEWAY, timeout=_SOCKET_TIMEOUT)
    return _Connection(socket, websocket.WebSocketTimeoutException)


def _read_token() -> str:
    from jarvis.tools.discord import _load_bundle

    return _load_bundle()["bot_token"]


class Listener:
    def __init__(self, responder, *, connect=None, token=None, path=None, poll_s=30.0, sleep=time.sleep):
        self._responder = responder
        self._connect = _connect if connect is None else connect
        self._token = _read_token if token is None else token
        self._path = path
        self._poll_s = poll_s
        self._stop = threading.Event()
        self._pause = self._stop.wait if sleep is time.sleep else sleep
        self._lifecycle = threading.Lock()
        self._state = threading.Condition()
        self._connection = None
        self._connected = False
        self._problem = None
        self._threads = ()
        self._questions = deque()
        self._seen = deque(maxlen=200)

    def start(self) -> None:
        with self._lifecycle:
            if self._problem is not None or any(thread.is_alive() for thread in self._threads):
                return
            self._stop.clear()
            self._threads = (
                threading.Thread(target=self._answer_questions, name="discord-group-answers", daemon=True),
                threading.Thread(target=self._serve, name="discord-group-gateway", daemon=True),
            )
            for thread in self._threads:
                thread.start()

    def stop(self) -> None:
        with self._lifecycle:
            deadline = time.monotonic() + _STOP_GRACE
            self._stop.set()
            with self._state:
                self._questions.clear()
                self._state.notify_all()
            self._disconnect()
            # An already-running completion or REST call owns its own timeout.
            for thread in self._threads:
                if thread.ident is not None and thread is not threading.current_thread():
                    thread.join(max(0, deadline - time.monotonic()))

    def status(self) -> dict:
        with self._state:
            connected, problem = self._connected, self._problem
        return {"set": group.configured(self._path), "connected": connected, "problem": problem}

    @staticmethod
    def _close(conn) -> None:
        try:
            conn.close()
        except Exception:
            LOG.warning("Group gateway close failed.")

    def _disconnect(self) -> bool:
        with self._state:
            conn, self._connection = self._connection, None
            connected, self._connected = self._connected, False
        if conn is not None:
            self._close(conn)
        return connected

    def _read_login(self) -> str | None:
        try:
            return self._token()
        except Exception as exc:
            from jarvis.tools.discord import DiscordError

            if not isinstance(exc, DiscordError):
                raise
            with self._state:
                self._problem = str(exc)
            LOG.warning("Group gateway token load failed.")
            return None

    def _serve(self) -> None:
        pause = 5
        try:
            while not self._stop.is_set():
                if not group.configured(self._path):
                    self._stop.wait(self._poll_s)
                    continue
                fatal = None
                try:
                    token = self._read_login()
                    if token is None or self._stop.is_set():
                        return
                    conn = self._connect(token)
                    with self._state:
                        self._connection = conn
                    self._session(conn, token)
                    continue
                except GatewayClosed as exc:
                    fatal = _FATAL_CLOSES.get(exc.code)
                    if not self._stop.is_set():
                        LOG.warning("Group gateway closed (%d).", exc.code)
                except Exception:
                    if not self._stop.is_set():
                        LOG.warning("Group gateway connection failed.")
                finally:
                    if self._disconnect():
                        pause = 5
                if fatal is not None:
                    with self._state:
                        self._problem = fatal
                    return
                if not self._stop.is_set() and group.configured(self._path):
                    self._pause(pause)
                    pause = min(pause * 2, 60)
        finally:
            self._stop.set()
            with self._state:
                self._questions.clear()
                self._state.notify_all()

    def _session(self, conn, token) -> None:
        bot_id = ""
        seq = None
        heartbeat_every = None
        acked = True
        deadline = time.monotonic() + _SOCKET_TIMEOUT
        next_poll = time.monotonic() + self._poll_s
        while not self._stop.is_set():
            now = time.monotonic()
            if now >= next_poll:
                if not group.configured(self._path):
                    return
                next_poll = now + self._poll_s
            if now >= deadline:
                if heartbeat_every is None:
                    raise TimeoutError("Discord gateway did not send HELLO.")
                if not acked:
                    # Discord answers every heartbeat. Silence means the connection is dead.
                    raise ConnectionError("Discord gateway missed a heartbeat acknowledgement.")
                conn.send_json({"op": 1, "d": seq})
                acked = False
                deadline = now + heartbeat_every
            frame = conn.recv_json(min(deadline, next_poll, now + 1) - now)
            if frame is None:
                continue
            if frame.get("s") is not None:
                seq = frame["s"]
            op, kind, data = frame.get("op"), frame.get("t"), frame.get("d")
            if type(op) is not int:
                raise ValueError("Invalid Discord gateway opcode.")
            if op == 11:
                acked = True
            elif heartbeat_every is None:
                if op != 10:
                    raise ValueError("Expected Discord gateway HELLO.")
                heartbeat_every = data["heartbeat_interval"] / 1000
                if not math.isfinite(heartbeat_every) or heartbeat_every <= 0:
                    raise ValueError("Invalid Discord heartbeat interval.")
                conn.send_json({"op": 2, "d": {
                    "token": token,
                    "intents": _INTENTS,
                    "properties": {"os": "linux", "browser": "jarvis", "device": "jarvis"},
                }})
                deadline = time.monotonic() + heartbeat_every
            elif op == 1:
                conn.send_json({"op": 1, "d": seq})
            elif op in (7, 9):
                raise ConnectionError("Discord gateway requested reconnect.")
            elif op == 0 and kind == "READY":
                bot_id = data["user"]["id"]
                if not _is_id(bot_id):
                    raise ValueError("Invalid Discord gateway bot id.")
                with self._state:
                    if not self._stop.is_set():
                        self._connected = True
            elif op == 0 and kind == "MESSAGE_CREATE":
                self._enqueue(data, bot_id)

    def _enqueue(self, message: dict, bot_id: str) -> None:
        setting = _load_setting(self._path)
        if setting is None or not should_reply(message, bot_id, setting):
            return
        message_id = message.get("id")
        if not _is_id(message_id) or message_id in self._seen:
            return
        self._seen.append(message_id)
        with self._state:
            if not self._stop.is_set() and len(self._questions) < QUEUE_LIMIT:
                self._questions.append((message, bot_id))
                self._state.notify()

    def _answer_questions(self) -> None:
        while True:
            with self._state:
                self._state.wait_for(lambda: self._stop.is_set() or self._questions)
                if self._stop.is_set():
                    return
                message, bot_id = self._questions.popleft()
            try:
                self._responder.respond(message, bot_id)
            except Exception:
                LOG.warning("Group answer worker failed.")
            finally:
                del message  # Do not retain the last question while the worker is idle.
