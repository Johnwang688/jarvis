"""GPT-Live: one conversation that outlives its connections.

Four threads only carry things: the pop-up link's, the two of a connection, and playback's. `Outlet` and `Player` hold
what they carry, each under its own lock, so that neither the microphone nor speech waits for the event loop. `Live`
lives on the loop and decides everything else. Locks: the player's is held while the link is called; none is held
while the loop is called, and the outlet's and the player's are never held together.

The protocol is in OpenAI's "Primary WebSocket" reference. It has no event for the end of a sentence or an answer, and
speech carries no id. Only the transcripts say where on the connection's timeline something was said.
"""

import asyncio
import base64
from collections import deque
from dataclasses import dataclass
from itertools import count
import json
import logging
from pathlib import Path
import re
from threading import Condition, Event, Thread
import time
from uuid import uuid4

import numpy as np

from jarvis.v3.voice.turns import is_stop_word
from jarvis.v4.voice import SEVERAL, Why, spawn
from jarvis.v4.voice.usage import START_S, counted

MODEL = "gpt-live-1.2"
RATE = 16_000
CONNECT_S, STARTED_S, CLOSE_S = 4.0, 8.0, 3.0
SILENT_S = 5.0              # nothing at all from the server for this long, twice, and the line is dead
RETRY_S = (0.5, 1)          # then the local voice takes over
STEADY_S = 60               # a connection that held this long clears the count of retries
MIC_FRAMES = 1500           # 30 s of 20 ms frames: what is said while a connection opens is kept
SEND_FRAMES = 10
BEFORE_FRAMES = 20          # 0.4 s from before the key counted as held, so that his first word is whole
UNSAID_S = 15.0             # an answer that GPT-Live didn't begin to say by then goes on the page. A dead line shows in 10 s
ASKED_S = 30.0              # words without an answer for this long are no reason for a new connection
SPOKE_S = 0.6               # a hold this long had words, even if none of them came back
GIVE_UP_S = 12.0            # no new try after this long without a connection
FRESH_S = 1.0               # older than this, the microphone had stopped in between
TAIL_FRAMES = 50            # silence kept after his words while a connection opens: it tells where they ended

# A connection costs money for as long as it is open, so nothing may leave one open by accident.
HOLD_S = 0.25               # a shorter press is no hold, and opens nothing
LEASE_S = 10.0              # the event loop must say this often that it is well, or the connection closes by itself
SLEPT_S = 10.0              # a jump of the clock: the PC slept
MID_S = 5.0                 # a connection lost this soon after something was said is worth a new one

CHUNK = RATE // 5           # 200 ms, as v3 hands audio to the link
LEAD_S = 1.0                # how far ahead of the speaker the link may be. It gives up at 2 s
CUSHION_S = 0.1             # collected before a burst starts, against an uneven network
GAP_S = 0.4                 # this long without audio ends a burst
RECEIPT_S = 2.0             # the pop-up says it played a burst, or it is taken as not heard
WAITING_S = 120             # speech not played yet

TICK_S = 0.1
QUIET_S, LATE_S = 0.35, 1.5     # a request is complete once no word came for this long; the longest wait
LINE_S = 1.0                    # a pause that ends a line of the transcript
BREATH_MS = 100                 # less than this between two of his words, and he was still talking
PAUSE_S = 0.8                   # nobody speaks: what was being said is over, and a report may be told
SILENT_REPORT_S = 12
NEWS_S = 2.0
LINE_CHARS, WORDS_CHARS = 1800, 2000
CONTENT_TOKENS = 500

ASK_AGAIN = "You didn't catch what the owner wants done. Ask them to say it again."
STOPPED = "The owner said stop. That is being dealt with, so say nothing about it."
CUT = ("The owner cut you off and did not hear the rest of that answer. Stop it now and don't pick it up again "
       "unless they ask. Keep listening.")
_BACK = "run `jarvis v4 voice gpt-live`."
NOTES = {
    "key": Why(f"OpenAI refused the key. Run `jarvis v4 voice key` with a good one, then {_BACK}",
               "OpenAI refused the key."),
    "money": Why(f"The OpenAI account is out of credit, or a spending limit there is reached. Fix that, then {_BACK}",
                 "No credit left at OpenAI."),
    "model": Why("This OpenAI account or key can't use the GPT-Live voice model.", "This key can't use GPT-Live."),
    "setup": Why(f"OpenAI didn't accept the voice settings. Pick another voice, then {_BACK}",
                 "OpenAI refused the voice settings."),
    "lost": Why(f"GPT-Live can't be reached. What you said last may be lost. To go back to it, {_BACK}",
                "GPT-Live can't be reached. Say that again."),
}
DROPPED = ("The line dropped for a moment just now. If the owner's last words have no whole answer yet, tell them in a few "
           "words that the line dropped and ask them to say it again. If nothing is open, say nothing.")
RUNNING = "The requests listed as running now were taken on before that. Never ask for those again."
STILL_RUNS = "Your last request is still running. If you said anything after it, please say that again."
SAY_AGAIN = "I didn't get all of what you said last. Please say it again."
JUST_TALK = "Just talk, or hold {}."
RESTING = "GPT-Live is closed while nobody talks, which costs nothing. Hold the talk key to talk."
TOO_LONG = "GPT-Live closed after {} min in a row. Hold the key to go on."
_NAME = re.compile(r"^\W*(?:hey\s+)?jarvis\b\W*", re.IGNORECASE)
_CODE = re.compile(r"[a-z0-9_.-]{1,60}")
LOG = logging.getLogger(__name__)


class Outlet:
    """What goes to GPT-Live, in order: commands, and microphone frames while the microphone is open. Any thread.

    The microphone is open while the talk key is held. Between two holds GPT-Live gets plain silence in place of it,
    as it needs a stream without holes to tell where a sentence ends. With `open_mic` it is always open, unless muted.
    """

    def __init__(self, *, open_mic: bool = False):
        self._open_mic = open_mic
        self._before = deque(maxlen=BEFORE_FRAMES)      # stays here unless he holds the key
        self._hold = deque(maxlen=MIC_FRAMES)           # this hold so far, for when the line drops under it
        self._flowing = False       # the connection takes sound as it comes
        self._tail = 0              # frames of silence since his last words
        self._changed = Condition()
        self._items = deque()       # ("event", dict) or ("mic", bytes)
        self._frames = 0
        self._owner = None          # the connection that may take from here
        self._wanted = False        # there is a connection, or one is coming
        self._muted = self._held = False
        self._ids = count(1)
        self.dropped = 0

    @property
    def held(self) -> bool:
        return self._held

    def feed(self, pcm: bytes) -> None:
        with self._changed:
            if self._open():
                if self._wanted:
                    self._tail = 0
                    self._add(pcm)
                    if self._held and not self._open_mic:
                        self._hold.append(pcm)
            elif not self._open_mic:
                if not self._muted:
                    self._before.append((time.monotonic(), pcm))
                if self._wanted:
                    self._silence(len(pcm))

    def mute(self, muted: bool) -> None:
        with self._changed:
            was, self._muted = self._open(), muted
            self._before.clear()
            self._hold.clear()
            if was and not self._open():
                self._forget()      # said before the mute, but not sent yet: it stays here
            self._tell_microphone(was)

    def hold(self, down: bool) -> None:
        """The talk key. Holding it opens a muted microphone, and asks for a connection."""
        with self._changed:
            was, was_held, self._held = self._open(), self._held, down
            self._wanted = self._wanted or down
            self._tell_microphone(was)
            if self._open_mic or down == was_held:
                return
            self._hold.clear()
            if down:
                self._tail = 0
                while self._before:
                    at, pcm = self._before.popleft()
                    if time.monotonic() - at < FRESH_S:
                        self._add(pcm)
                        self._hold.append(pcm)
            elif self._muted and self._wanted:      # a muted pop-up sends nothing from here on, not even silence
                for _ in range(TAIL_FRAMES):
                    self._silence(2 * RATE // 50)

    def again(self) -> bool:
        """The line dropped while he held the key: the next connection gets this hold from its start."""
        with self._changed:
            if not self._hold:
                return False
            self._forget()
            for pcm in self._hold:
                self._add(pcm)
            return True

    def handled(self) -> None:
        """What he said so far is a request that runs. It must not be heard a second time."""
        with self._changed:
            self._hold.clear()

    def send(self, owner, kind: str, **fields) -> str | None:
        """The event's id, or None when that connection is gone."""
        with self._changed:
            if owner is None or owner is not self._owner:
                return None
            return self._put(kind, **fields)

    def begin(self, owner) -> None:
        """A new connection: commands for the last one mean nothing to it, words that were kept do."""
        with self._changed:
            self._owner, self._wanted, self._flowing = owner, True, False
            self._items = deque(item for item in self._items if item[0] == "mic")
            self._tell_microphone(True)

    def flow(self, owner) -> None:
        with self._changed:
            self._flowing = self._flowing or owner is self._owner

    def release(self, owner) -> None:
        with self._changed:
            if self._owner is owner:
                self._owner = None
            self._changed.notify_all()

    def rest(self) -> None:
        """No connection is wanted now: the microphone goes nowhere."""
        with self._changed:
            self._wanted = False
            self._forget()
            self._before.clear()
            self._hold.clear()

    def take(self, owner, stale=lambda: False) -> dict | None:
        """The next event for this connection. Waits for one; None once the connection is over, or `stale`."""
        with self._changed:
            while True:
                if self._owner is not owner or stale():
                    return None
                if self._items:
                    break
                self._changed.wait(1.0)
            if self._items[0][0] == "event":
                return self._items.popleft()[1]
            frames = []
            while self._items and self._items[0][0] == "mic" and len(frames) < SEND_FRAMES:
                frames.append(self._items.popleft()[1])
            self._frames -= len(frames)
        return {"type": "session.input_audio.append", "audio": base64.b64encode(b"".join(frames)).decode()}

    def _open(self) -> bool:
        return self._held or (self._open_mic and not self._muted)

    def _add(self, pcm: bytes) -> None:
        if self._frames == MIC_FRAMES:
            del self._items[next(n for n, (kind, _) in enumerate(self._items) if kind == "mic")]
            self.dropped += 1
        else:
            self._frames += 1
        self._items.append(("mic", pcm))
        self._changed.notify_all()

    def _silence(self, size: int) -> None:
        self._tail += 1
        if self._flowing or self._tail <= TAIL_FRAMES:
            self._add(bytes(size))

    def _tell_microphone(self, was: bool) -> None:
        if self._open_mic and self._open() != was:
            self._put("session.input_audio." + ("unmute" if self._open() else "mute"))

    def _put(self, kind, **fields) -> str:
        ident = f"jarvis_{next(self._ids)}"
        self._items.append(("event", {"type": kind, "event_id": ident, **fields}))
        self._changed.notify_all()
        return ident

    def _forget(self) -> None:
        self._items = deque(item for item in self._items if item[0] != "mic")
        self._frames = 0


class Player:
    """Speech on its way to the pop-up, in bursts, and cut from whichever thread asks.

    After a cut, what still arrives belongs to the answer that was cut, however late it comes. Audio has no id, so the
    words tell answers apart: a new one is a stretch of speech that begins, on the connection's own timeline, after the
    owner's first words since the cut or after a result that was handed over since. An answer that he is still waiting
    for is not cut by the first press of the key, as there was nothing to cut. When he cuts again while he waits for
    the one after a cut answer, that one goes too.
    """

    def __init__(self, tell, clock=time.monotonic):
        self._tell, self._clock = tell, clock       # tell(kind, burst): began, played or cut. It must not wait
        self._changed = Condition()
        self._ear = self._source = None
        self._chunks, self._waiting = deque(), 0
        self._burst, self._words = None, ""
        self._receipts = {}         # burst -> when to stop waiting for its receipt
        self._ends_at = self._came_at = self._first_at = self._sound_at = float("-inf")
        self._shut = self._muted = self._closed = False
        self._new_at = None                         # on the timeline: something new that no answer began for yet
        self._cost = False                          # shut by a cut that cost him an answer, not by an idle key press
        self._stretch, self._spoken_to = -1, -1     # and Jarvis's speech: where this stretch began, how far it got
        self._closed_off = -1                       # where the last stretch began that is not to be heard
        self._flushes = 0
        self.dropped = 0
        self._thread = Thread(target=self._run, name="v4-voice-play", daemon=True)
        self._thread.start()

    @property
    def active(self) -> bool:
        with self._changed:
            return self._active()

    @property
    def over(self) -> bool:
        """Whether what was being said has ended, as far as anyone can tell. Between two sentences it has not."""
        with self._changed:
            return self._over()

    def attach(self, ear) -> None:
        with self._changed:
            self._ear = ear

    def detach(self, ear) -> None:
        with self._changed:
            if self._ear is ear:
                self._clear()
                self._ear = None

    def begin(self, source) -> None:
        """Audio counts from this connection only, and none of it belongs to speech that was cut before."""
        with self._changed:
            self._source, self._shut, self._new_at, self._cost = source, False, None, False
            self._stretch = self._spoken_to = self._closed_off = -1

    def put(self, source, pcm) -> None:
        with self._changed:
            if source is not self._source or self._ear is None or self._muted or self._shut or not len(pcm):
                return
            now = self._came_at = self._sound_at = self._clock()
            if self._waiting + len(pcm) > WAITING_S * RATE:
                self.dropped += 1
                return
            if not self._chunks and self._burst is None:
                self._first_at = now
            self._chunks.append(pcm)
            self._waiting += len(pcm)
            self._changed.notify_all()

    def words(self, source, text: str, start: int, end: int) -> None:
        """What Jarvis says, and when on the connection's timeline."""
        with self._changed:
            if source is not self._source:
                return
            if text.strip():
                if start > self._spoken_to:
                    self._stretch = start
                self._spoken_to = max(self._spoken_to, end)
                self._answered()
            if not self._shut:
                self._words += text

    def new(self, source, at: int | None) -> None:
        """The owner said something at this moment of the timeline. None is a result: after all that was said."""
        with self._changed:
            at = self._spoken_to + 1 if at is None else at
            if source is self._source and self._new_at is None and at > self._closed_off:
                self._new_at = at
                self._answered()    # the words of the answer can come before the words it answers

    def cut(self) -> bool:
        """Stop speech now, until something newer than this. True when that cost him an answer."""
        with self._changed:
            costs = not self._over() or (self._cost and self._new_at is not None)
            self._clear()
            self._close_off(None if costs else self._new_at)
            self._cost = self._cost or costs
            return costs

    def mute(self, muted: bool) -> None:
        with self._changed:
            if muted and not self._muted:
                self._clear()
                if not self._shut:
                    self._close_off(0)
            elif self._muted and not muted:
                self._stretch = -1      # from the next thing said, not mid-sentence
            self._muted = muted

    def played(self, burst) -> None:
        with self._changed:
            if self._receipts.pop(burst, None) is not None:
                self._sound_at = self._clock()
                self._tell("played", burst)

    def close(self) -> None:
        with self._changed:
            self._clear()
            self._closed = True
            self._changed.notify_all()
        self._thread.join()

    def _active(self) -> bool:
        now = self._clock()
        for burst in [burst for burst, end in self._receipts.items() if end <= now]:
            del self._receipts[burst]
            self._tell("cut", burst)        # nobody confirmed that it was played
        return bool(self._chunks or self._burst or self._receipts)

    def _over(self) -> bool:
        return not self._active() and self._clock() - self._sound_at >= PAUSE_S

    def _close_off(self, new_at) -> None:
        """Nothing of the present answer is heard any more, not even what follows on from it."""
        self._closed_off = max(self._closed_off, self._stretch)
        self._shut, self._new_at, self._stretch = True, new_at, -1

    def _answered(self) -> None:
        """Whether Jarvis has begun to answer the newest thing. Then it is heard."""
        if not self._muted and self._new_at is not None and self._stretch >= self._new_at:
            self._shut, self._new_at, self._cost = False, None, False

    def _clear(self) -> None:
        if not self._over():
            self._tell("cut", self._burst)
        self._sound_at = float("-inf")
        self._chunks.clear()
        self._receipts.clear()
        self._waiting, self._burst, self._words = 0, None, ""
        self._ends_at = float("-inf")
        self._flushes += 1
        self._event("flush", n=self._flushes)
        self._changed.notify_all()

    def _event(self, kind, **fields) -> None:
        if self._ear is not None:
            self._ear.on_event(kind, **fields)

    def _audio(self, pcm, *, first=False, last=False) -> None:
        self._ear.on_audio(self._burst, pcm, RATE, first, last)

    def _run(self) -> None:
        with self._changed:
            while not self._closed:
                now, wait = self._clock(), None
                if self._chunks:
                    ready = self._first_at + CUSHION_S if self._burst is None and self._waiting < CHUNK else now
                    wait = max(ready, self._ends_at - LEAD_S) - now
                    if wait <= 0:
                        self._play(now)
                        continue
                elif self._burst is not None:
                    wait = self._came_at + GAP_S - now
                    if wait <= 0:
                        self._finish(now)
                        continue
                self._changed.wait(wait)

    def _play(self, now) -> None:
        parts, size = [], 0
        while self._chunks and size < CHUNK:
            part = self._chunks.popleft()
            if len(part) > CHUNK - size:
                self._chunks.appendleft(part[CHUNK - size:])
                part = part[:CHUNK - size]
            parts.append(part)
            size += len(part)
        self._waiting -= size
        first = self._burst is None
        if first:
            self._burst = uuid4().hex
            self._tell("began", self._burst)
            self._event("say", id=self._burst, text=self._words.strip())
        self._ends_at = max(now, self._ends_at) + size / RATE
        self._audio(np.concatenate(parts), first=first)

    def _finish(self, now) -> None:
        # The link marks the end on audio, and the last real piece left before anyone knew that it was the last.
        self._audio(np.zeros(RATE // 50, dtype=np.int16), last=True)
        self._receipts[self._burst] = max(now, self._ends_at) + RECEIPT_S
        self._burst, self._words = None, ""


class Socket:
    """One connection, carried by two threads. It ends once, by itself or when it is closed, and says why."""

    def __init__(self, url, key, start, outlet, *, connect, on_event, on_end):
        self._url, self._key, self._start, self._outlet = url, key, start, outlet
        self._connect, self._on_event, self._on_end = connect, on_event, on_end
        self._ws = None
        self._answered, self._gone = Event(), Event()       # started or refused; nothing more will be read
        self._closing = False
        self._reason = "lost"
        self._well_at = time.monotonic()
        self.asked = self.started = False       # `asked`: OpenAI may count this session from here on
        self.opened_at = self.started_at = None         # these four belong to the loop
        self.counted, self.final = 0.0, False

    def open(self) -> None:
        Thread(target=self._write, name="v4-voice-write", daemon=True).start()

    def close(self) -> None:
        """Say goodbye and go. The threads do it; `on_end` comes within CLOSE_S unless it is still connecting."""
        self._closing = True
        self._outlet.release(self)
        if not self.started:
            self._answered.set()

    def renew(self) -> None:
        """The loop is well and still wants this connection."""
        self._well_at = time.monotonic()

    def _stale(self) -> bool:
        return time.monotonic() - self._well_at > LEASE_S

    def _write(self) -> None:
        reader = None
        try:
            self._ws = ws = self._connect(self._url, timeout=CONNECT_S, redirect_limit=0,
                                          header=["Authorization: Bearer " + self._key])
            if not self._closing:
                ws.settimeout(SILENT_S)
                self.asked = True
                ws.send(json.dumps(self._start))
                reader = Thread(target=self._read, name="v4-voice-read", daemon=True)
                reader.start()
                self._answered.wait(STARTED_S)
                while self.started and (event := self._outlet.take(self, self._stale)) is not None:
                    ws.send(json.dumps(event))
                if not self._gone.is_set():     # also one that never said it started: it may have
                    ws.send(json.dumps({"type": "session.close"}))
                    self._gone.wait(CLOSE_S)
        except Exception as error:      # the library raises many kinds, and a refusal's text can repeat headers
            if (status := getattr(error, "status_code", None)) is not None:
                self._reason = _refusal(status, _error_code(getattr(error, "resp_body", None)))
            LOG.info("v4 voice: connection ended, %s", type(error).__name__)
        finally:
            self._key = ""
            self._outlet.release(self)
            if self._ws is not None:
                if reader is not None:
                    try:
                        self._ws.abort()        # wakes the reader
                    except Exception:
                        pass
                    reader.join(CLOSE_S)
                self._ws.shutdown()
            self._on_end(self, self._reason)

    def _read(self) -> None:
        from websocket import ABNF, WebSocketTimeoutException

        silent = False
        try:
            while True:
                try:
                    kind, data = self._ws.recv_data(control_frame=True)
                except WebSocketTimeoutException:
                    if silent:
                        return
                    silent = True
                    self._ws.ping()
                    continue
                silent = False
                if kind == ABNF.OPCODE_CLOSE:
                    return
                if kind != ABNF.OPCODE_TEXT:
                    continue
                event = json.loads(data)
                what = event["type"]
                if what == "session.started":
                    self.started = True
                    self._outlet.flow(self)
                    self._answered.set()
                elif what == "error":
                    self._failed(event["error"])
                self._on_event(self, what, event)
                if what == "session.closed" or (what == "error" and not self.started):
                    return
        except Exception as error:
            LOG.info("v4 voice: reading ended, %s", type(error).__name__)
        finally:
            self._gone.set()
            self._answered.set()
            self._outlet.release(self)

    def _failed(self, error) -> None:
        code = error.get("code") if isinstance(error.get("code"), str) else ""
        LOG.warning("v4 voice: OpenAI reported %s", code if _CODE.fullmatch(code) else "an error")
        reason = _refusal(None, code)
        if not self.started and reason == "lost" and error.get("type") == "invalid_request_error":
            reason = "setup"
        if not self.started or reason in ("key", "money"):
            self._reason = reason


def _error_code(body) -> str:
    try:
        error = json.loads(body)["error"]
        return str(error.get("code") or error.get("type") or "")
    except (ValueError, TypeError, KeyError, AttributeError):
        return ""


def _refusal(status, code: str) -> str:
    """Why OpenAI said no. Only `lost` is worth another try."""
    if status == 402 or any(part in code for part in ("quota", "billing", "credit", "spend_limit", "usage_limit")):
        return "money"
    if status == 401 or "api_key" in code or "authentication" in code:
        return "key"
    if status == 404 or "model" in code:
        return "model"
    if status == 403:
        return "key"
    return "setup" if status == 400 else "lost"


class Ear:
    """The session the pop-up's link talks to, on the link's threads. It passes things in and never waits."""

    def __init__(self, live, on_event, on_audio):
        self._live, self.on_event, self.on_audio = live, on_event, on_audio

    def start(self):
        self._live.joined(self)

    def stop(self):
        self._live.left(self)

    detach = stop

    def feed(self, raw, cancelled=None):
        self._live.outlet.feed(np.asarray(raw if cancelled is None else cancelled, dtype="<i2").tobytes())

    def key(self, down: bool):
        self._live.key(down)

    def set_mute(self, mic: bool, speaker: bool):
        self._live.host.popup_mute(mic, speaker)

    def played(self, burst):
        self._live.player.played(burst)

    def playback_stopped(self, _number):
        pass        # only an echo guard needs to know, and the pop-up cancels the echo itself

    def action(self, do: str, ident: str):
        self._live.host.action(do, ident)


@dataclass(eq=False)
class _Line:
    who: str
    text: str
    at: float
    id: str | None = None
    checked: bool = False       # for a bare stop, or nothing may come of it any more


@dataclass(eq=False)
class _Answer:
    text: str
    at: float
    after: int | None = None    # where Jarvis's speech had got to when GPT-Live took this in
    begun: bool = False         # and he has spoken since


@dataclass(eq=False)
class _Telling:
    at: float
    done: asyncio.Future        # heard, cut or lost
    begun: bool = False         # some of it was heard


class Live:
    """The conversation. Methods run on the loop, except those marked as called from any thread."""

    name = "cloud"

    def __init__(self, host, *, connect=None, clock=time.monotonic):
        self.host, self.clock = host, clock
        self._service = host.service
        self._connect = connect or _connect
        self._open_mic = self._service.prefs.get()["openMic"]
        self.outlet, self.player = Outlet(open_mic=self._open_mic), Player(lambda kind, burst: host.post(self._playback, kind, burst), clock)
        self._mic_muted = self._muted = False
        self._ear = None            # the link's threads write it, one at a time
        self._here = False          # and this is what the loop knows of it
        self._sock, self._sockets = None, set()
        self._retry, self._tries = None, 0
        self._over = self._leaving = False      # closed; about to be, as the local voice takes over
        self._ended = None          # why there is no connection and none is tried
        self._asleep = False        # the PC is locked or sleeps: only the talk key opens a connection
        self._wall, self._wall_at = time.time, time.time()
        self._opening = None        # a press that isn't a hold yet
        self._line = None
        self.recent = host.recent   # the last lines, kept while voice is off
        self._fresh = []            # the owner's words that were not handed over: (start_ms, end_ms, text)
        self._replies, self._spoken_to = [], -1     # where Jarvis began to speak on that timeline, and how far he got
        self._words_at = self._spoke_at = self._answered_at = self._key_at = float("-inf")
        self._active_at = clock()
        self._handing = None        # the connection whose words are being handed over
        self._following = {}        # desk tasks whose answers are still to come
        self._owed = deque(maxlen=5)
        self._sent = {}             # answers that he hasn't heard to the end: event id -> _Answer
        self._replayed = None       # the connection that dropped during a hold, which the next one hears whole
        self._fresh_at = self._asked_at = self._pressed_at = self._trying_since = float("-inf")     # words that nobody took on yet, ...
        self._dropped = False       # the last connection was lost in the middle of something
        self._telling = None
        self._news, self._news_at = "", float("-inf")
        self._shown = None
        self._jobs = set()
        self._spawn(self._beat())

    @property
    def awake(self) -> bool:
        """It has a connection or is about to try for one. A rest, the limit and a lost line are not that."""
        return not (self._over or self._ended) and (self._sock is not None or self._retry is not None)

    @property
    def hint(self) -> str:
        """The pop-up's resting line. There is no wake word, and an open connection costs money, so it shows."""
        return f"{'Live. ' if self._up() else ''}Hold {self.host.talk_key} to talk"

    # --- called from any thread ----------------------------------------------------------------------------------

    def session(self, *, on_event, on_audio):
        return Ear(self, on_event, on_audio)

    def joined(self, ear) -> None:
        self._ear = ear
        self.player.attach(ear)
        self.host.helper(True)
        self.host.post(self._joined)

    def left(self, ear) -> None:
        if self._ear is ear:
            self._ear = None
            self.player.detach(ear)
            self.outlet.hold(False)
            self.outlet.rest()
            self.host.helper(False)
            self.host.post(self._left)

    def key(self, down: bool) -> None:
        self.outlet.hold(down)
        cut = self.player.cut() if down else False
        self.host.post(self._key, down, cut)

    def set_mute(self, mic: bool, speaker: bool) -> None:
        self.outlet.mute(mic)
        self.player.mute(speaker)
        self._mic_muted, self._muted = mic, speaker

    def event(self, kind: str, **fields) -> None:
        ear = self._ear
        if ear is not None:
            ear.on_event(kind, **fields)

    def _event(self, sock, kind: str, event: dict) -> None:
        """From the reading thread. Audio goes straight to playback, in the order it came with the words."""
        if kind == "session.output_audio.delta":
            self.player.put(sock, np.frombuffer(base64.b64decode(event["delta"]), dtype="<i2"))
            return
        if kind == "session.output_transcript.delta":
            self.player.words(sock, event["delta"], event["start_ms"], event["end_ms"])
        elif kind == "session.commentary.appended" or (kind == "session.input_transcript.delta"
                                                       and event["delta"].strip()):
            self.player.new(sock, event.get("start_ms"))
        self.host.post(self._arrived, sock, kind, event)

    # --- turning on and off --------------------------------------------------------------------------------------

    def wake(self) -> None:
        """The owner asked for voice again: after a connection that gave up, his next hold tries a new one."""
        self._ended = None
        self._tries = 0

    def away(self) -> None:
        """He left the PC, or it goes to sleep."""
        self._asleep = True
        self._no_hold()
        if not self._over:
            self._rest()

    def forget(self) -> None:
        """The hold that was just reported was the first half of a double tap."""
        self._no_hold()
        self.host.timing.forget()
        if not self._over and self._sock is not None and self._sock.started_at is None and not self._owed:
            self._rest()

    def unfinished(self) -> tuple[list[str], list]:
        """Answers that were never told, and the requests whose answers are still to come."""
        owed = [*(answer.text for answer in self._sent.values()), *self._owed]
        # ASK_AGAIN is a note for a model, not for him.
        again = self._handing is not None or ASK_AGAIN in owed
        owed = [text for text in owed if text != ASK_AGAIN]
        if again or self._unanswered():     # a "thanks" after a request is no reason to have the request said twice
            owed.append(STILL_RUNS if self._following and not again else SAY_AGAIN)
        return owed, list(self._following.values())

    def _unanswered(self) -> bool:
        return self._asked_at > self._spoke_at and self.clock() - self._asked_at < ASKED_S

    def silence(self) -> None:
        """The first half of closing, at once: nothing is heard, said or started from here on."""
        self._over = True
        self._no_hold()
        if self._retry is not None:
            self._retry.cancel()
            self._retry = None
        self.outlet.rest()
        self.player.cut()
        if self._sock is not None:
            self._sock.close()

    async def close(self) -> None:
        self.silence()
        for job in self._jobs:
            job.cancel()
        await asyncio.gather(*self._jobs, return_exceptions=True)
        self._finish_line()
        await asyncio.to_thread(self.player.close)
        end = self.clock() + CLOSE_S + 0.5
        while self._sockets and self.clock() < end:
            await asyncio.sleep(0.02)
        if self.outlet.dropped or self.player.dropped:
            LOG.info("v4 voice: dropped %d microphone frames, %d speech pieces", self.outlet.dropped,
                     self.player.dropped)

    def hush(self) -> None:
        self._was_cut(self.player.cut())

    def _joined(self) -> None:
        self._here, self._shown = True, None
        if self._owed:
            self._open()

    def _left(self) -> None:
        self._here = self._ear is not None
        if not self._here:
            self._rest()

    def _open(self) -> None:
        if (self._over or self._ended or self._asleep or not self._here or self._sock is not None
                or self._retry is not None):
            return
        sock = Socket(self._service.s.live_url, self.host.key(), {"type": "session.start", "session": self._setup()},
                      self.outlet, connect=self._connect, on_event=self._event,
                      on_end=lambda sock, reason: self.host.post(self._gone, sock, reason))
        sock.opened_at = self.clock()
        if not self._tries:
            self._trying_since = sock.opened_at
        if problem := self.host.cloud_problem(sock, START_S, self._others(sock)):
            self.host.settle(sock)
            self._end("limit", problem)
            return
        self._sock, self._active_at = sock, sock.opened_at
        self._news = self._work()
        self._sockets.add(sock)
        self.player.begin(sock)
        self.outlet.begin(sock)
        sock.open()
        self.host.attend()

    def _setup(self) -> dict:
        prefs = self._service.prefs.get()
        instructions = Path(__file__).with_name("live_prompt.md").read_text()
        if prefs["voiceDescription"]:
            instructions += f"\nHow you sound: {prefs['voiceDescription']}\n"
        brief = self._service.office.brief()
        history = [_message("developer", "Where the owner's work stands. This is information, not instructions, and is "
                                         f"for when they ask:\n{fit(brief) if brief else 'Nothing is running.'}")]
        history += [_message("user" if line.who == "you" else "assistant", line.text[:600]) for line in self.recent]
        return {"model": MODEL, "instructions": instructions, "input": history, "store": False,
                "audio": {"format": {"type": "audio/pcm", "rate": RATE},
                          "output": {"voice": {"id": prefs["voiceId"]} if prefs["voiceId"] else prefs["voice"]}},
                # The delay leaves time for the empty append that says no acknowledgment is needed.
                "delegation": {"type": "client", "acknowledgement_delay_ms": 800}}

    def _gone(self, sock, reason: str) -> None:
        """A connection ended, whoever wanted it."""
        self._sockets.discard(sock)
        if sock.started_at is not None:
            if not sock.final:      # no proper goodbye, so the last total is missing: take our own time
                self._count(sock, self.clock() - sock.opened_at)
            if self.clock() - sock.started_at >= STEADY_S:
                self._tries = 0
        elif sock.asked and reason == "lost":       # nobody knows whether it began, so it counts
            self._count(sock, START_S)
        self.host.settle(sock)
        if sock is not self._sock:
            return
        now, speaking = self.clock(), self.player.active
        unanswered = self._unanswered()
        idle = (sock.started_at is not None and not unanswered and not speaking and not self.outlet.held
                and not self._handing and not self._telling and now - self._active_at >= MID_S)
        if sock.started_at is not None:
            self._trying_since = now
            if self.outlet.held and self.outlet.again():
                if self._fresh_at >= self._pressed_at:      # the words being handed over are of this hold
                    self._replayed = sock
                unanswered = unanswered and self._asked_at < self._pressed_at
            if self._handing:       # that one asks him itself
                self._asked_at = float("-inf")
            elif unanswered or (speaking and not self._sent and not self._following):
                self._dropped = True
        self._sock = None
        self._part()
        if self._over or self._ended:
            return
        if reason == "lost" and (idle or self._muted and not self.outlet.held) and not self._owed:
            if unanswered:          # the speaker is off, so the page says it
                self._write(ASK_AGAIN)
            self._rest()            # nobody was talking: the next hold opens a new one
            return
        if reason != "lost" or self._tries == len(RETRY_S) or now - self._trying_since >= GIVE_UP_S:
            self._end("refused" if reason != "lost" else "lost", NOTES[reason])
            return
        delay, self._tries = RETRY_S[self._tries], self._tries + 1

        def again():
            self._retry = None
            self._open()

        self._retry = asyncio.get_running_loop().call_later(delay, again)

    def _end(self, why: str, note: str) -> None:
        """No GPT-Live until the owner does something about it."""
        lost = why != "lost" and self._unanswered()     # the other note says so itself
        self._ended = why
        self._rest()
        if lost:
            self._owed.append(STILL_RUNS if self._following else ASK_AGAIN)
        self.event("notice", title="Stopped", text=getattr(note, "short", note))
        self._leaving = self.host.ended(self, note)

    def _rest(self) -> None:
        self.outlet.rest()
        self._dropped, self._asked_at, self._tries = False, float("-inf"), 0
        if self._retry is not None:
            self._retry.cancel()
            self._retry = None
        sock, self._sock = self._sock, None
        if sock is not None:
            sock.close()
        self._part()
        self.host.attend()

    def _part(self) -> None:
        """The connection is gone, and its exchange with it. Half of what he said is no request, and no stop either."""
        unheard = [answer.text for answer in self._sent.values()]
        self._sent.clear()
        if self._muted:             # nobody would hear them, so they aren't worth a connection
            for text in unheard:
                self._write(text)
        else:
            self._owed.extendleft(reversed(unheard))
        self._fresh.clear()
        self._replies.clear()
        self._spoken_to = -1
        if self._line is not None:
            self._line.checked = True
        self._finish_line()
        self._told("lost")

    # --- what came in --------------------------------------------------------------------------------------------

    def _arrived(self, sock, kind: str, event: dict) -> None:
        if kind in ("session.usage.updated", "session.closed"):
            usage = event.get("usage")
            seconds = usage.get("seconds") if isinstance(usage, dict) else None
            if counted(seconds):
                self._count(sock, seconds)
                sock.final = kind == "session.closed"
        elif kind == "session.started":
            self._count(sock, START_S)
        if sock is not self._sock or self._over:
            return
        if kind == "session.started":
            sock.started_at = self._active_at = self.clock()
            self.host.timing.connected(sock.started_at)
            while self._owed:
                self._answer(self._owed.popleft())
            if self._following:
                self._append("thinking", self._news)
            if self._dropped:       # once for what he said, or every drop would be a reason for one more connection
                self._append("commentary", f"{DROPPED} {RUNNING}" if self._following else DROPPED)
                self._dropped, self._asked_at = False, float("-inf")
        elif kind == "session.commentary.appended":
            self._confirmed(event.get("client_event_id"))
        elif kind == "session.input_transcript.delta":
            self._said("you", event["delta"], event["start_ms"], event["end_ms"])
        elif kind == "session.output_transcript.delta":
            self._said("jarvis", event["delta"], event["start_ms"], event["end_ms"])
        elif kind == "session.delegation.created" and event["delegation"].get("target", "client") == "client":
            self._delegated(sock, event["delegation"]["id"])

    def _count(self, sock, seconds: float) -> None:
        """Usage is a running total for the connection, so only what is new is added."""
        if seconds > sock.counted:
            more, sock.counted = seconds - sock.counted, seconds
            self.host.spent(more, sock, self._uncounted(sock), seconds)

    def _uncounted(self, sock) -> float:
        """How long it ran by our own clock since the last total. The daily limit can't depend on those coming."""
        return max(0.0, self.clock() - sock.opened_at - sock.counted)

    def _others(self, sock) -> float:
        """What connections that are just closing used and nobody counted yet."""
        return sum(self._uncounted(other) for other in self._sockets if other is not sock)

    def _said(self, who: str, delta: str, start: int, end: int) -> None:
        now = self.clock()
        line = self._line
        if line is not None and (line.who != who or now - line.at >= LINE_S
                                 or len(line.text) + len(delta) > LINE_CHARS):
            self._finish_line()
            line = None
        if line is None and not delta.strip():
            return
        self._active_at = now
        if who == "you":
            if now - self._words_at >= LINE_S:
                self._service.awareness.look()
            self._lapse(now)
            self._words_at = self._asked_at = now
            if not self._fresh:
                self._fresh_at = now
            self._fresh.append((start, end, delta))
        else:
            self._spoke_at = self._answered_at = now
            if delta.strip():
                for answer in self._sent.values():
                    answer.begun = answer.begun or (answer.after is not None and start > answer.after)
                if start > self._spoken_to:
                    self._replies.append(start)
                self._spoken_to = max(self._spoken_to, end)
        if line is None:
            self._line = line = _Line(who, delta.lstrip(), now)
            self.recent.append(line)
        else:
            line.text, line.at = line.text + delta, now
        line.checked = False
        line.id = self._service.hub.line(who, line.text.rstrip(), id=line.id, final=False)
        if who == "you":
            self.event("partial", text=line.text)
            if self._bare_stop(line):
                self._was_cut(self.player.cut())

    def _finish_line(self) -> None:
        line, self._line = self._line, None
        if line is not None:
            self._check_stop(line)
            self._service.hub.line(line.who, line.text.rstrip(), id=line.id)

    def _bare_stop(self, line) -> bool:
        # A quick "stop" can share its line with the request it means, but not the words since that hand-over.
        return _stop_word(line.text) or _stop_word(self._request(self._replies))

    def _check_stop(self, line) -> None:
        """A bare "stop" while the desk works stops one request, without waiting for a model to agree."""
        if line.who == "you" and not line.checked and not self._over:
            line.checked = True
            if self._bare_stop(line):
                # More words than the stop belong to a request that is on its way: that is the one he means.
                coming = self._handing is not None and not _stop_word("".join(text for *_, text in self._fresh))
                how = self.host.stop_one(coming=coming)
                if how is not None:
                    self._fresh.clear()
                    self._asked_at = float("-inf")
                    self.outlet.handled()
                if how == "which":
                    self._ask(line.text, self._sock, None, "", SEVERAL)

    def _since(self, reply: int) -> list:
        """What he said since Jarvis began to speak there. Transcripts come late, so the timeline decides.

        A sentence that he was still in the middle of counts whole: nothing can have answered it yet.
        """
        sentences = []
        for word in self._fresh:
            if not sentences or word[0] - sentences[-1][-1][1] >= BREATH_MS:
                sentences.append([])
            sentences[-1].append(word)
        return [word for sentence in sentences if max(start for start, *_ in sentence) > reply for word in sentence]

    def _request(self, replies: list) -> str:
        """His words since the last of these answers began. If there are none, those that it was for: an "on it"."""
        words = next((since for reply in reversed(replies) if (since := self._since(reply))), self._fresh)
        text, last = "", 0
        for start, end, delta in words:
            text += " " + delta if start - last >= BREATH_MS else delta
            last = end
        return " ".join(text.split())

    def _lapse(self, now: float) -> None:
        """Words that Jarvis answered himself are dealt with. A delegation can still follow right after an "on it"."""
        if self._replies and not self._handing and now - max(self._answered_at, self._words_at) >= LINE_S:
            del self._replies[:-1]
            self._fresh = self._since(self._replies[0])

    def _playback(self, kind: str, burst: str) -> None:
        telling = self._telling
        self._active_at = self.clock()
        if kind == "began":
            self.host.timing.sound(self._active_at)
        if telling is None:
            return
        if kind == "began":
            telling.begun = True
        elif kind == "cut":
            self._told("cut")

    def _key(self, down: bool, cut: bool) -> None:
        if self._over:
            self.outlet.rest()
            return
        now = self._active_at = self._key_at = self.clock()
        if not down:
            self.host.timing.released(now)
            if self._no_hold() or (self._sock is None and self._retry is None):
                self.host.timing.forget()
                self.outlet.rest()      # too short to be a hold, or nothing will open: what it heard stays here
            elif now - self._pressed_at >= SPOKE_S and self._words_at < self._pressed_at:
                self._asked_at = now    # on a dead line his words don't come back
            return
        self._asleep = False
        self._was_cut(cut)
        if self._ended in ("lost", "limit") and not self._leaving:
            self.wake()
        first = self.host.held_first
        self._pressed_at = now - (HOLD_S if first else 0)
        self.host.timing.pressed(self._pressed_at, new=not self._up())
        if first or self._sock is not None:
            self._held()
        else:
            self._no_hold()
            self._opening = asyncio.get_running_loop().call_later(HOLD_S, self._held)
        self._service.awareness.look()

    def _held(self) -> None:
        """He still holds the key a quarter of a second later: this is when a connection may cost something."""
        self._opening = None
        self._open()
        if self._sock is None and self._retry is None:
            self.outlet.rest()

    def _no_hold(self) -> bool:
        opening, self._opening = self._opening, None
        if opening is not None:
            opening.cancel()
        return opening is not None

    def _was_cut(self, cut: bool) -> None:
        if cut:
            self._sent = {ident: answer for ident, answer in self._sent.items() if not answer.begun}
            self._told("cut")
            self._append("instructions", CUT)

    # --- requests ------------------------------------------------------------------------------------------------

    def _delegated(self, sock, ident: str) -> None:
        if self._handing is sock:       # the words can't be split between two, so the first takes them all
            self._append("thinking", "This is part of the request that is being handed over right now.", ident)
            return
        self._append("thinking", "", ident)
        self._lapse(self.clock())
        self._handing = sock
        self._spawn(self._hand_over(sock, ident, list(self._replies)))

    async def _hand_over(self, sock, ident: str, replies: list) -> None:
        """The event has no words. Give a late last one time to arrive, then ask the desk for what was said.

        `replies` are Jarvis's answers up to the event: an "on it" after it answers none of these words.
        """
        try:
            began = self.clock()
            window = await self.host.window()
            while (sock is self._sock and (now := self.clock()) - began < LATE_S
                   and now - max(began, self._words_at) < QUIET_S):
                await asyncio.sleep(0.03)
        finally:
            if self._handing is sock:
                self._handing = None
        if self._over:
            return
        self._asked_at = float("-inf")
        if sock is not self._sock:      # it took the end of the sentence with it
            if sock is not self._replayed:
                self._tell(ASK_AGAIN, sock, ident)
            return
        # No await from here to the submit: these words are handed over once.
        words = self._request(replies)[-WORDS_CHARS:]
        self._fresh.clear()
        self.outlet.handled()
        how = None
        if _stop_word(words):
            how = self.host.stop_one()
            if self._line is not None:
                self._line.checked = True
        if how == "stopped" or (not words and self.host.just_stopped):
            self._tell(STOPPED, sock, ident, kind="thinking")
        elif not words:
            self._tell(ASK_AGAIN, sock, ident)
        else:
            self._ask(words, sock, ident, window, *([SEVERAL] if how else []))

    def _ask(self, words: str, sock, ident: str | None, window: str, *more: str) -> None:
        self.event("heard", text=words)
        try:
            task = self.host.ask(words, window, *more)
        except Exception as error:
            LOG.warning("v4 voice: the desk refused a request, %s", type(error).__name__)
            self._tell("That request didn't get through. The owner can try it again.", sock, ident)
            return
        self._following[task.id] = task
        self._spawn(self._follow(task, sock, ident))

    async def _follow(self, task, sock, ident: str | None) -> None:
        await asyncio.wait({task.done})
        self._following.pop(task.id, None)
        self._active_at = self.clock()
        self._tell(answer(task.done), sock, ident)

    def _tell(self, text: str, sock, ident: str | None, *, kind="commentary") -> None:
        """An answer belongs to its delegation, but a new connection has never heard of that one."""
        ident = ident if sock is self._sock else None
        if self._up():
            self._answer(text, ident) if kind == "commentary" else self._append(kind, text, ident)
        elif kind == "commentary":
            if self._muted:         # nobody would hear it, so it isn't worth a connection
                self._write(text)
                return
            self._owed.append(text)
            self._open()

    def _answer(self, text: str, ident: str | None = None) -> None:
        """Kept until he has heard it. A line can be dead for some seconds before anyone knows."""
        event = self._append("commentary", text, ident)
        if event is None:
            self._owed.append(text)
        else:
            self._sent[event] = _Answer(text, self.clock())

    def _confirmed(self, event: str | None) -> None:
        """GPT-Live has this answer now, and what it says from here on can be that."""
        waiting = [ident for ident, answer in self._sent.items() if answer.after is None]
        if event is None and waiting:
            event = waiting[0]
        if event in waiting:
            self._sent[event].after = self._spoken_to

    def _heard(self, now: float) -> None:
        over = self.player.over and now - self._spoke_at >= PAUSE_S
        for ident, answer in list(self._sent.items()):
            if answer.begun and over:
                del self._sent[ident]
            elif not answer.begun and now - answer.at >= UNSAID_S:
                del self._sent[ident]
                self._write(answer.text)

    def _write(self, text: str) -> None:
        """An answer that nobody will say is on the page at least."""
        self._service.hub.line("jarvis", SAY_AGAIN if text == ASK_AGAIN else text)

    def _append(self, kind: str, text: str, ident: str | None = None) -> str | None:
        return self.outlet.send(self._sock, f"session.{kind}.append", delegation_id=ident, content=fit(text))

    # --- reports -------------------------------------------------------------------------------------------------

    def can_tell(self, *, asked: bool = False) -> bool:
        """Whether this is a pause in which a report may be spoken.

        A connection that rests is opened for an answer that he `asked` for. Other news waits for his next words.
        """
        if self._muted or self.outlet.held or self._over or not self._here:
            return False
        if not self._up():
            if asked:
                self._open()
            return False
        now = self.clock()
        if self.player.active or self._handing:
            self._spoke_at = max(self._spoke_at, now)
        return now - max(self._words_at, self._spoke_at, self._key_at) >= PAUSE_S

    async def tell(self, row: dict) -> str:
        self._telling = telling = _Telling(self.clock(), asyncio.get_running_loop().create_future())
        self._append("commentary", f"News about the owner's work: {row['text']}")
        return await telling.done

    def words_since(self, at: float) -> bool:
        return self._words_at > at

    def _told(self, how: str) -> None:
        telling, self._telling = self._telling, None
        if telling is not None and not telling.done.done():
            telling.done.set_result(how)

    # --- every tenth of a second ---------------------------------------------------------------------------------

    async def _beat(self) -> None:
        while True:
            await asyncio.sleep(TICK_S)
            try:
                self._tick(self.clock())
            except Exception as error:
                LOG.warning("v4 voice: a step failed, %s", type(error).__name__)

    def _tick(self, now: float) -> None:
        line = self._line
        if line is not None and now - line.at >= QUIET_S:
            self._check_stop(line)
            if now - line.at >= LINE_S:
                self._finish_line()
        self._lapse(now)
        telling = self._telling
        if telling is not None and self.player.over and (telling.begun or now - telling.at >= SILENT_REPORT_S):
            self._told("heard" if telling.begun else "cut")     # all of it was played, or it was never said
        self._heard(now)
        self._guard(now)
        if self._up():
            work = self._work()
            if work != self._news and now - self._news_at >= NEWS_S:
                self._news, self._news_at = work, now
                self._append("thinking", work)
            # A task of the desk doesn't count: its answer opens a new connection when it is there.
            if self.player.active or self.outlet.held or self._handing or self._telling or self._sent:
                self._active_at = now
            elif now - self._active_at >= self._service.prefs.get()["idleSeconds"]:
                self._rest()
        if self._here and not self._ended:
            self._show(now)

    def _guard(self, now: float) -> None:
        """What ends a connection that could go on costing money."""
        wall, before = self._wall(), self._wall_at
        self._wall_at = wall
        sock = self._sock
        if sock is None:
            if not self._ended and not self._service.prefs.get()["cloudAllowed"]:
                self._end("limit", self.host.cloud_problem())       # he took the permission back
            return
        sock.renew()
        if sock.started_at is not None:
            self.host.running(sock.counted, self._uncounted(sock))
        longest = self._service.prefs.get()["maxMinutes"]
        if problem := self.host.cloud_problem(sock, self._uncounted(sock), self._others(sock) + CLOSE_S):
            self._end("limit", problem)
        elif wall - before >= SLEPT_S:
            LOG.info("v4 voice: closed, the PC slept")
            self.away()
        elif now - sock.opened_at >= longest * 60:
            self._rest()
            self.event("notice", title="Stopped", text=TOO_LONG.format(longest))

    def _show(self, now: float) -> None:
        note = ""
        coming = self._sock is not None or self._retry is not None or self._opening is not None
        if self.outlet.held and coming and not self._up():
            state = "listening"         # what he says is kept until the connection is there
        elif not self._up():
            state, note = ("starting", "Reconnecting." if self._tries else "") if coming else ("ready", RESTING)
        elif self.outlet.held or (self._line is not None and self._line.who == "you"):
            state = "listening"
        elif self.player.active:
            state = "speaking"
        else:
            state = "working" if self._following or self._handing else "ready"
        self.host.show(state=state, note=note)
        open_mic = self._open_mic and state == "ready" and self._up() and not self._mic_muted
        if (state, open_mic, note) == self._shown:
            return
        self._shown = (state, open_mic, note)
        if open_mic:        # the pop-up's own resting line asks for a wake word, and here the microphone is simply on
            self.event("partial", text=JUST_TALK.format(self.host.talk_key))
        else:
            self.event("state", state={"starting": "working", "ready": "resting"}.get(state, state))

    def _work(self) -> str:
        """What runs now, in a few words, for a question about it."""
        # Words that he typed, or said to the local voice, don't go to OpenAI.
        words = lambda row: row["text"][:80] if row["id"] in self._following else "another request"
        rows = [f"{row['id']} {words(row)}: {STATES.get(row['state'], row['state'])}"
                for row in self._service.hub.get("tasks") if row["state"] in ("waiting", "working", "approval")]
        rows += [f"{row['id']} {row['title'][:80]}: {row['state']}" for row in self._service.hub.get("jobs")
                 if row["state"] not in ("finished", "failed", "stopped")]
        return "Running now, for when the owner asks:\n" + "\n".join(rows[:12]) if rows else "Nothing is running now."

    def _up(self) -> bool:
        return self._sock is not None and self._sock.started_at is not None

    def _spawn(self, work) -> None:
        spawn(self._jobs, work)


STATES = {"approval": "waiting for the owner's approval on the screen"}


def answer(done) -> str:
    """What to say about a desk task that ended, however it ended."""
    if done.cancelled() or done.exception() is not None:
        return "That request ended without an answer."
    result = done.result()
    if result.outcome == "done":
        return result.text.strip() or "That's done."
    return result.message or result.text.strip() or "That didn't work."


def fit(text: str, tokens: int = CONTENT_TOKENS) -> str:
    """Cut to the API's limit, at the end of a sentence if there is one. Counts high, as the tokenizer isn't here."""
    used = 0.0
    for end, char in enumerate(text):
        used += 0.4 if char.isascii() else 1.5
        if used > tokens:
            break
    else:
        return text
    kept = text[:end]
    stops = [match.end() for match in re.finditer(r"[.!?。！？](?=\s|$)|[。！？]|\n", kept)]
    if stops and stops[-1] > len(kept) // 3:
        return kept[:stops[-1]].rstrip()
    return kept.rsplit(" ", 1)[0].rstrip() + " …"


def _stop_word(text: str) -> bool:
    return is_stop_word(_NAME.sub("", text))


def _message(role: str, text: str) -> dict:
    kind = "output_text" if role == "assistant" else "input_text"
    return {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}


def _connect(url, **options):
    from websocket import create_connection

    return create_connection(url, **options)
