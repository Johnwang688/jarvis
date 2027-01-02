"""Voice link v3 codecs, shared verbatim with the Windows helper."""

import hashlib
import hmac
import json
import re
import secrets
import struct
from unicodedata import category


UP, DOWN = b"U", b"D"
HELLO, AUDIO, KEY, PLAYED, FLUSHED, CLICK, PING, LEVEL, MUTE, ACTION = range(1, 11)
EVENT, AUDIO_OUT, PONG = range(0x81, 0x84)
MUTE_SUPPORT = {"kind": "notice", "title": "", "text": "", "helper_action": "mute_supported"}
# The panel is v4's list of jobs and held approvals. Neither side sends it, or an ACTION, before this notice.
PANEL_SUPPORT = {"kind": "notice", "title": "", "text": "", "helper_action": "panel_supported"}
PANEL_JOBS, PANEL_APPROVALS, PANEL_TITLE, PANEL_SUMMARY, PANEL_HINT = 3, 1, 60, 160, 48
JOB_STATES = ("waiting", "starting", "running", "needs-you", "finished", "failed", "stopped", "unknown")
# "forget" is the hold of the talk key, called off. "away" says that the PC is being locked or put to sleep.
ACTIONS = ("open", "withdraw", "stop", "forget", "away")
_ACTION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
FIRST, LAST = 1, 2
MAX_LINE = MAX_CONTROL = 4096
MAX_AUDIO = 16384
MAX_TEXT = 600
MIC_SAMPLES = 320
MIC_BYTES = MIC_SAMPLES * 2
CHUNK_MS = 200
HANDSHAKE_TIMEOUT_S = 5.0
MAX_UNAUTHENTICATED = 4
LIVENESS_S = 8.0
HEARTBEAT_S = 2.0
LEVEL_PER_SECOND = 10
MAX_QUEUED_AUDIO_S = 2
MAX_QUEUED_EVENTS = 256
_HEADER = struct.Struct(">BII")
_SPEECH = struct.Struct(">IBI")
_FLUSH_NUMBER = struct.Struct(">I")
MAC_BYTES = 8
UINT32_MAX = 2**32 - 1
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_TYPES = {UP: frozenset(range(HELLO, ACTION + 1)), DOWN: {EVENT, AUDIO_OUT, PONG}}
_STATES = {"resting", "listening", "working", "speaking", "asking", "unavailable"}
_EVENT_TEXT = {
    "state": ("state",), "partial": ("text",), "heard": ("text",), "say": ("text",),
    "asking": ("digest", "tool", "sentence"), "earcon": ("name",), "flush": (),
    "error": ("reason",), "notice": ("title", "text"), "panel": (),
}


class ProtocolError(ValueError):
    """Invalid wire data. Diagnostics must never include its contents."""


def _require(condition):
    if not condition:
        raise ProtocolError("Invalid voice link message.")


def parse_key(data):
    _require(re.fullmatch(rb"[0-9a-fA-F]{64}\n?", data) is not None)
    return bytes.fromhex(data.decode("ascii"))


def _mac(key, data):
    return hmac.digest(key, data, hashlib.sha256)


def derive_k3(key):
    return _mac(key, b"jarvis-voice-link-v3/1")


def _hex(value):
    return isinstance(value, str) and _HEX64.fullmatch(value) is not None


def _nonces(nonce_a, nonce_d):
    _require(_hex(nonce_a) and _hex(nonce_d) and nonce_a.lower() != nonce_d.lower())


def _proof(k3, label, first, second):
    # Use the ASCII hex spelling on the wire, as in the original voice link.
    return _mac(k3, b"|".join((label, first.encode("ascii"), second.encode("ascii"))))


def derive_ks(k3, nonce_a, nonce_d):
    _nonces(nonce_a, nonce_d)
    return _proof(k3, b"session", nonce_a, nonce_d)


def new_nonce():
    return secrets.token_hex(32)


def helper_hello(nonce_a):
    _require(_hex(nonce_a))
    return {"hello": "jarvis-voice3-helper", "v": 3, "nonce_a": nonce_a}


def check_helper_hello(value):
    _require(value.keys() == {"hello", "v", "nonce_a"} and type(value["v"]) is int
             and value == helper_hello(value.get("nonce_a")))
    return value["nonce_a"]


def daemon_hello(k3, nonce_a, nonce_d):
    _nonces(nonce_a, nonce_d)
    return {"hello": "jarvis-voice3-link", "v": 3, "nonce_d": nonce_d,
            "proof": _proof(k3, b"daemon", nonce_a, nonce_d).hex()}


def _check_proof(value, expected):
    _require(_hex(value) and hmac.compare_digest(bytes.fromhex(value), expected))


def check_daemon_hello(k3, nonce_a, value):
    _require(value.keys() == {"hello", "v", "nonce_d", "proof"}
             and value["hello"] == "jarvis-voice3-link" and type(value["v"]) is int and value["v"] == 3)
    nonce_d = value["nonce_d"]
    _nonces(nonce_a, nonce_d)
    _check_proof(value["proof"], _proof(k3, b"daemon", nonce_a, nonce_d))
    return nonce_d


def helper_proof(k3, nonce_a, nonce_d):
    _nonces(nonce_a, nonce_d)
    return {"proof": _proof(k3, b"helper", nonce_d, nonce_a).hex()}


def check_helper_proof(k3, nonce_a, nonce_d, value):
    _nonces(nonce_a, nonce_d)
    _require(value.keys() == {"proof"})
    _check_proof(value["proof"], _proof(k3, b"helper", nonce_d, nonce_a))


def _unique_object(pairs):
    value = dict(pairs)
    _require(len(pairs) == len(value))
    return value


def _invalid_constant(_):
    raise ProtocolError("Invalid voice link JSON.")


def _json_object(data):
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object,
                           parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        raise ProtocolError("Invalid voice link JSON.") from None
    _require(isinstance(value, dict))
    return value


def _json_bytes(value):
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise ProtocolError("Invalid voice link JSON.") from None


def json_line(value):
    line = _json_bytes(value) + b"\n"
    _require(len(line) <= MAX_LINE)
    return line


def read_json(stream):
    line = stream.readline(MAX_LINE + 1)
    _require(len(line) <= MAX_LINE and line.endswith(b"\n"))
    return _json_object(line)


def _payload_limit(direction, kind):
    _require(kind in _TYPES.get(direction, ()))
    return MAX_AUDIO if kind in (AUDIO, AUDIO_OUT) else MAX_CONTROL


class FrameWriter:
    def __init__(self, ks, direction):
        self._key, self._direction, self._seq = ks, direction, 0

    def encode(self, kind, payload):
        _require(len(payload) <= _payload_limit(self._direction, kind) and self._seq <= UINT32_MAX)
        data = _HEADER.pack(kind, len(payload), self._seq) + payload
        tag = _mac(self._key, self._direction + data)[:MAC_BYTES]
        self._seq += 1
        return data + tag


class FrameReader:
    def __init__(self, ks, direction):
        self._key, self._direction, self._seq = ks, direction, 0

    def read(self, stream):
        header = stream.read(_HEADER.size)
        _require(len(header) == _HEADER.size)
        kind, length, seq = _HEADER.unpack(header)
        _require(length <= _payload_limit(self._direction, kind) and seq == self._seq)
        body = stream.read(length + MAC_BYTES)
        _require(len(body) == length + MAC_BYTES)
        payload, tag = body[:length], body[length:]
        expected = _mac(self._key, self._direction + header + payload)[:MAC_BYTES]
        _require(hmac.compare_digest(tag, expected))
        self._seq += 1
        return kind, decode_payload(kind, payload)


def _id(value):
    return isinstance(value, str) or type(value) is int


def _flush_number(value):
    return type(value) is int and 1 <= value <= UINT32_MAX


def _approval_duration(value):
    return type(value) in (int, float) and 0 <= value <= 600


def _action_id(value):
    return isinstance(value, str) and _ACTION_ID.fullmatch(value) is not None


def _short(value, limit):
    """One line of display text within the limit. Format and surrogate characters can't be shown or sent."""
    if not isinstance(value, str):
        return ""
    value = value[:4 * limit]
    text = " ".join("".join(c for c in value if c.isspace() or category(c) not in ("Cc", "Cf", "Cs")).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def panel_fields(jobs=(), approvals=(), hint=""):
    """The sender's rows cut to what a frame may carry. A row that couldn't be acted on is left out.

    `hint` stands in the resting pop-up when v3's own line about the wake word isn't true.
    """
    def rows(items, count):
        return [row for row in items if isinstance(row, dict) and _action_id(row.get("id"))][:count]

    return {
        "jobs": [{"id": row["id"], "title": _short(row.get("title"), PANEL_TITLE),
                  "state": row.get("state") if row.get("state") in JOB_STATES else "unknown"}
                 for row in rows(jobs, PANEL_JOBS)],
        "approvals": [{"id": row["id"], "summary": _short(row.get("summary"), PANEL_SUMMARY)}
                      for row in rows(approvals, PANEL_APPROVALS)],
        "hint": _short(hint, PANEL_HINT),
    }


def _panel(value):
    _require(value.keys() == {"kind", "jobs", "approvals", "hint"})
    _require(isinstance(value["hint"], str) and len(value["hint"]) <= PANEL_HINT)
    for name, count, text, limit, extra in (("jobs", PANEL_JOBS, "title", PANEL_TITLE, {"state"}),
                                            ("approvals", PANEL_APPROVALS, "summary", PANEL_SUMMARY, set())):
        _require(isinstance(value[name], list) and len(value[name]) <= count)
        for row in value[name]:
            _require(isinstance(row, dict) and row.keys() == {"id", text} | extra and _action_id(row["id"])
                     and isinstance(row[text], str) and len(row[text]) <= limit)
            _require("state" not in extra or row["state"] in JOB_STATES)


def _event(value):
    kind = value.get("kind")
    _require(isinstance(kind, str) and kind in _EVENT_TEXT)
    _require(all(isinstance(value.get(field), str) for field in _EVENT_TEXT[kind]))
    _require(all(not isinstance(field, str) or len(field) <= MAX_TEXT for field in value.values()))
    if kind == "state":
        _require(value["state"] in _STATES and isinstance(value.get("reason", ""), str))
    if kind in ("say", "asking"):
        _require(_id(value.get("id")))
    if kind == "say":
        _require(type(value.get("n")) is int and 0 <= value["n"] <= UINT32_MAX)
        _require(type(value.get("silent", False)) is bool)
    if kind == "asking" and "expires_in" in value:
        _require(_approval_duration(value["expires_in"]))
    if kind == "asking":
        if "click_expires_in" in value:
            _require(_approval_duration(value["click_expires_in"]))
        for field in ("voice_allowed", "voice_waiting", "voice_playback_failed", "sound_off"):
            if field in value:
                _require(type(value[field]) is bool)
    if kind == "flush":
        _require(_flush_number(value.get("n")))
    if kind == "panel":
        _panel(value)
    return value


def _json_payload(kind, value):
    if kind == HELLO:
        _require(isinstance(value.get("features"), list)
                 and all(isinstance(feature, str) for feature in value["features"])
                 and type(value.get("canceller")) is bool and isinstance(value.get("version"), str))
    elif kind == PLAYED:
        _require(_id(value.get("id")))
    elif kind == CLICK:
        _require(_id(value.get("id")) and isinstance(value.get("digest"), str)
                 and value.get("decision") in ("approve", "deny"))
    elif kind == ACTION:
        _require(value.keys() == {"do", "id"} and value["do"] in ACTIONS and _action_id(value["id"]))
    else:
        return _event(value)
    return value


def encode_event(kind, **fields):
    value = {key: field[:MAX_TEXT] if isinstance(field, str) else field for key, field in fields.items()}
    value["kind"] = kind
    if kind == "asking" and not _approval_duration(value.get("expires_in")):
        value.pop("expires_in", None)
    data = _json_bytes(_event(value))
    if len(data) <= MAX_CONTROL:
        return data
    # A 600-character field can take more than 600 bytes. Fit display strings
    # to the frame without cutting an identifier, digest, or UTF-8 code point.
    display = set(value) - {"kind", "id", "n", "digest", "state"}
    low, high = 0, MAX_TEXT
    while low < high:
        middle = (low + high + 1) // 2
        trial = {key: field[:middle] if key in display and isinstance(field, str) else field
                 for key, field in value.items()}
        if len(_json_bytes(trial)) <= MAX_CONTROL:
            low = middle
        else:
            high = middle - 1
    return encode_payload(EVENT, {key: field[:low] if key in display and isinstance(field, str) else field
                                  for key, field in value.items()})


def audio_chunk_samples(rate):
    _require(type(rate) is int and 5 <= rate <= UINT32_MAX)
    return min(rate * CHUNK_MS // 1000, (MAX_AUDIO - _SPEECH.size) // 2)


def _check_audio_out(flags, rate, pcm):
    _require(type(flags) is int and 0 <= flags <= (FIRST | LAST) and isinstance(pcm, bytes)
             and len(pcm) % 2 == 0 and 0 < len(pcm) <= 2 * audio_chunk_samples(rate))


def encode_payload(kind, value):
    if kind in (HELLO, PLAYED, CLICK, ACTION, EVENT):
        payload = _json_bytes(_json_payload(kind, value))
    elif kind == AUDIO:
        raw, cancelled = value
        _require(len(raw) == MIC_BYTES and (cancelled is None or len(cancelled) == MIC_BYTES))
        payload = raw + (cancelled or b"")
    elif kind == AUDIO_OUT:
        index, flags, rate, pcm = value
        _require(type(index) is int and 0 <= index <= UINT32_MAX)
        _check_audio_out(flags, rate, pcm)
        payload = _SPEECH.pack(index, flags, rate) + pcm
    elif kind in (KEY, LEVEL):
        _require(type(value) is bool if kind == KEY else type(value) is int and 0 <= value <= 255)
        payload = bytes((value,))
    elif kind == FLUSHED:
        _require(_flush_number(value))
        payload = _FLUSH_NUMBER.pack(value)
    elif kind == MUTE:
        mic, speaker = value
        _require(type(mic) is bool and type(speaker) is bool)
        payload = bytes((mic | (speaker << 1),))
    else:
        payload = value
        _require(kind in (PING, PONG) and isinstance(payload, bytes) and len(payload) == 8)
    _require(len(payload) <= _payload_limit(UP if kind < EVENT else DOWN, kind))
    return payload


def decode_payload(kind, payload):
    _require(len(payload) <= _payload_limit(UP if kind < EVENT else DOWN, kind))
    if kind in (HELLO, PLAYED, CLICK, ACTION, EVENT):
        return _json_payload(kind, _json_object(payload))
    if kind == AUDIO:
        _require(len(payload) in (MIC_BYTES, 2 * MIC_BYTES))
        return payload[:MIC_BYTES], payload[MIC_BYTES:] or None
    if kind == AUDIO_OUT:
        _require(len(payload) > _SPEECH.size)
        index, flags, rate = _SPEECH.unpack_from(payload)
        pcm = payload[_SPEECH.size:]
        _check_audio_out(flags, rate, pcm)
        return index, flags, rate, pcm
    if kind == KEY:
        _require(payload in (b"\x00", b"\x01"))
        return payload == b"\x01"
    if kind == LEVEL:
        _require(len(payload) == 1)
        return payload[0]
    if kind == MUTE:
        _require(len(payload) == 1 and payload[0] < 4)
        return bool(payload[0] & 1), bool(payload[0] & 2)
    if kind == FLUSHED:
        _require(len(payload) == _FLUSH_NUMBER.size)
        (number,) = _FLUSH_NUMBER.unpack(payload)
        _require(_flush_number(number))
        return number
    _require(kind in (PING, PONG) and len(payload) == 8)
    return payload
