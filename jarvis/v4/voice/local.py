"""The speech engines on this PC, with v4's desk as the one that answers.

v3's `VoiceSession` listens and speaks, `VoiceTurns` keeps its sentences in order, and `DeskBrain` stands where v3 has a
Claude session of its own. Speech stays on this PC. Everything heavy is imported when local voice starts, not before.
"""

import asyncio
from dataclasses import dataclass
from itertools import count
import logging
import time

from jarvis import config
from jarvis.v4.voice import SEVERAL, spawn

WAKE_NOTE = "Say “Jarvis”, or hold the talk key to talk."
MISSING = "The local speech engines aren't installed. Run `jarvis voice setup`, then turn voice on again."
PAUSE_S = 0.8
SAY_S = 3.0         # a report the session agreed to speak starts within this
PLAY_S = 60.0
DETAIL_TOKENS = 115     # v3 speaks 300 characters of a report at most: end at a sentence before that
_KINDS = {"failed": "failed", "stopped": "stopped", "needs-you": "waiting", "question": "waiting"}
LOG = logging.getLogger(__name__)


class LocalUnavailable(RuntimeError):
    """The message is a plain sentence for the owner."""


def engines():
    """The engines v3's daemon would pick: (transcriber, (fast voice, best voice), settings). Slow: it loads them."""
    from jarvis.v3.voice import settings as voice_settings
    from jarvis.v3.voice.engines import EngineUnavailable, KokoroVoice, cuda_voice_available, pick_transcriber
    from jarvis.v3.voice.gpu_voice import KokoroWorkerVoice

    chosen = voice_settings.load(config.V3_DIR)
    transcriber = pick_transcriber().engine
    if transcriber is None:
        raise LocalUnavailable(MISSING)
    fast = best = None
    if config.V3_VOICE in ("auto", "kokoro-gpu", "kokoro-cpu"):
        fast = KokoroVoice(device="cpu", speed=chosen.speed)
        if not fast.available():
            fast = None
    if config.V3_VOICE in ("auto", "kokoro-gpu"):
        if cuda_voice_available():
            best = KokoroVoice(device="cuda", speed=chosen.speed)
        else:
            try:
                best = KokoroWorkerVoice(speed=chosen.speed, data_dir=config.V3_DIR)
            except EngineUnavailable:
                pass
    if fast is None and best is None:
        transcriber.close()
        raise LocalUnavailable(MISSING)
    return transcriber, (fast, best), chosen


def build(host, *, clock=time.monotonic):
    """Called off the loop. Raises LocalUnavailable."""
    from jarvis.v3.voice.session import VoiceSession
    from jarvis.v3.voice.turns import VoiceTurns

    transcriber, voices, chosen = engines()
    brain = DeskBrain(host)
    turns = brain.turns = VoiceTurns(brain, on_event=lambda *_args, **_fields: None)
    session = VoiceSession(turns, transcriber=transcriber, voices=voices, names=tuple, follow_up_s=chosen.follow_up_s,
                           end_silence_ms=chosen.end_silence_ms, stop_screen=brain.stop, quiet=lambda: False)
    return Local(host, brain, turns, session, clock=clock)


class DeskBrain:
    """v3's `VoiceBrain` over `desk.submit` and `desk.stop`. Events are sent from the loop, so they keep their order."""

    def __init__(self, host):
        self._host = host
        self._listeners = []
        self._ids = count(1)
        self._running = {}      # turn -> the desk task, or None until it is submitted, which a stop can prevent
        self._newest = None     # v3 speaks for one turn at a time
        self.turns = None
        self.jobs = set()
        self.closed = False

    def is_connected(self) -> bool:
        return True

    def pending_approvals(self, _turn) -> list:
        return []               # nothing said here can approve anything

    def subscribe(self, callback):
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    def send(self, text: str, *, steer: bool, input_id: str, fresh_after: float) -> None:
        if self.closed:
            raise RuntimeError("voice is off")
        self._host.post(self._send, text, input_id)

    def stop(self) -> None:
        self._host.post(self._stop)

    def _send(self, text: str, input_id: str, *more: str) -> None:
        if self.closed:
            return
        turn = self._newest = f"V{next(self._ids)}"
        self._running[turn] = False if more else None       # a question about a stop is not what that stop means
        self._emit("user", turn, input_id=input_id)
        self._spawn(self._ask(turn, text, *more))

    def _stop(self) -> None:
        """He said no more than "stop". v3 can call this twice for one: the host knows."""
        if self.closed:
            return
        turn, task = next(reversed(self._running.items()), (None, True))
        how = self._host.stop_one(coming=task is None)
        if task is None:
            del self._running[turn]
            self._emit("stopped", turn)
        elif how == "which":
            self._send("Stop.", "", SEVERAL)

    async def _ask(self, turn: str, text: str, *more: str) -> None:
        # v3 puts what was just announced in front, on a line of its own.
        said = text.split("\n\n", 1)[-1] if text.startswith("[") else text
        try:
            window = await self._host.window()
            if self.closed or turn not in self._running:    # voice went off, or he said stop meanwhile
                return
            if said != text:
                more = (text[:-len(said)].strip(), *more)
            task = self._running[turn] = self._host.ask(said, window, *more)
            self._host.said("you", said)
            await asyncio.wait({task.done})
        except Exception as error:
            LOG.warning("v4 voice: the desk refused a request, %s", type(error).__name__)
            self._running.pop(turn, None)
            self._emit("error", turn, reason="unknown")
            return
        self._running.pop(turn, None)
        self._answer(turn, said, task.done)

    def _answer(self, turn: str, asked: str, done) -> None:
        from jarvis.v4.voice.live import answer

        text = answer(done)
        self._host.said("jarvis", text)
        unheard = turn != self._newest or not self.turns.can_interrupt()
        if turn == self._newest:
            self._emit("step_end", turn, text=text, has_tools=False)
            self._emit("reply", turn, text=text)
        if unheard:     # a later request took over, or only the speech was cut: v3 won't speak this one
            result = None if done.cancelled() or done.exception() is not None else done.result()
            self._host.announce(asked, "finished" if result and result.outcome == "done" else "failed", text)

    def _emit(self, kind: str, turn: str, **fields) -> None:
        for listener in tuple(self._listeners):
            listener({"kind": kind, "turn": turn, **fields})

    def _spawn(self, work) -> None:
        spawn(self.jobs, work)


class Ear:
    """v3's session as the pop-up's link sees it, with v4's buttons, and with what it says noted on the way out."""

    def __init__(self, local, on_event, on_audio):
        self._local, self._on_event, self._on_audio = local, on_event, on_audio
        session = local.voice
        self.feed, self.key, self.playback_stopped = session.feed, session.key, session.playback_stopped

    def start(self):
        self._local.joined(self)

    def stop(self):
        self._local.left(self)

    detach = stop

    def set_mute(self, mic: bool, speaker: bool):
        self._local.host.popup_mute(mic, speaker)

    def played(self, sentence):
        self._local.voice.played(sentence)
        self._local.host.post(self._local.was_played, sentence)

    def action(self, do: str, ident: str):
        if do == "forget":
            self._local.voice.forget()
        else:
            self._local.host.action(do, ident)

    def on_event(self, kind: str, **fields):
        self._on_event(kind, **fields)
        self._local.host.post(self._local.noted, kind, fields)

    def on_audio(self, sentence, pcm, rate, first, last):
        self._on_audio(sentence, pcm, rate, first, last)
        if last:
            self._local.host.post(self._local.was_sent, sentence)


@dataclass(eq=False)
class _Telling:
    done: asyncio.Future        # heard, cut or lost
    noticed: bool = False       # v3 took it: its next sentence is this report
    sentence: str | None = None
    sent: bool = False          # all of its sound


class Local:
    """What `VoiceMode` drives when the engine is local. Methods run on the loop unless they say otherwise."""

    name = "local"
    hint = ""           # v3's own line is right here

    def __init__(self, host, brain, turns, session, *, clock=time.monotonic):
        self.host, self._brain, self._turns, self.voice, self.clock = host, brain, turns, session, clock
        self._ear = None
        self._mutes = (False, False)
        self._state, self._since = "resting", clock()
        self._heard_at = float("-inf")
        self._report = None         # the report that is being told

    def session(self, *, on_event, on_audio):
        return Ear(self, on_event, on_audio)

    def joined(self, ear) -> None:
        """From the link's thread."""
        self._ear = ear
        self.voice.attach(ear.on_event, ear.on_audio)
        self.voice.start()
        self.host.helper(True)

    def left(self, ear) -> None:
        """From the link's thread."""
        if self._ear is ear:
            self._ear = None
            self.voice.stop()
            self.voice.detach()
            self.host.helper(False)
            self.host.post(self._told, "lost")

    def set_mute(self, mic: bool, speaker: bool) -> None:
        """From any thread."""
        self._mutes = (mic, speaker)
        self.voice.set_mute(mic, speaker)

    def event(self, kind: str, **fields) -> None:
        ear = self._ear
        if ear is not None:
            ear._on_event(kind, **fields)

    @property
    def awake(self) -> bool:
        """It has no connection to rest or lose, so only turning it off ends it."""
        return not self._brain.closed

    def wake(self) -> None:
        pass

    def unfinished(self) -> tuple[list[str], list]:
        """Answers that were never told, and the requests whose answers are still to come."""
        from jarvis.v4.voice.live import SAY_AGAIN

        tasks = list(self._brain._running.values())
        return [SAY_AGAIN] if None in tasks else [], [task for task in tasks if task]

    def silence(self) -> None:
        self._brain.closed = True
        self.voice.stop()

    async def close(self) -> None:
        self.silence()
        for job in self._brain.jobs:
            job.cancel()
        await asyncio.gather(*self._brain.jobs, return_exceptions=True)
        self._told("lost")
        await asyncio.to_thread(self._close)

    def _close(self) -> None:
        self.voice.close()
        self._turns.close()

    def hush(self) -> None:
        """Speech only: the request goes on. Muting is what makes v3 drop every sentence it has waiting."""
        self._turns.interrupt()
        self.voice.set_mute(self._mutes[0], True)
        self.voice.set_mute(*self._mutes)

    # --- reports ---------------------------------------------------------------------------------------------------

    def can_tell(self, *, asked: bool = False) -> bool:
        return (self._ear is not None and not self._mutes[1] and self._state == "resting"
                and self.clock() - self._since >= PAUSE_S)

    async def tell(self, row: dict) -> str:
        """`heard` once the pop-up has played it."""
        self._report = report = _Telling(asyncio.get_running_loop().create_future())
        title = "your request" if row.get("kind") == "answer" else self.host.job_title(row.get("job"))
        self._notice(title, row.get("kind"), row["text"])
        self.host.said("jarvis", row["text"])
        await asyncio.wait({report.done}, timeout=SAY_S)
        if not report.done.done() and report.sentence is not None:
            await asyncio.wait({report.done}, timeout=PLAY_S)
        self._report = None
        return report.done.result() if report.done.done() else "cut"

    def announce(self, title: str, kind: str, text: str) -> None:
        """Told at the next pause: v3 only shows what comes while someone speaks."""
        async def at_a_pause():
            while not self.can_tell():
                await asyncio.sleep(0.05)
            self._notice(title, kind, text)

        spawn(self._brain.jobs, at_a_pause())

    def _notice(self, title: str, kind: str, text: str) -> None:
        from jarvis.v3.work_watch import Notice
        from jarvis.v4.voice.live import fit

        self._since = self.clock()      # the pause ends here, so that nothing else is told in it
        category = _KINDS.get(kind, "finished")
        self.voice.announce(Notice(None, title, "stopped" if category == "failed" else category,
                                   failed=category == "failed", detail=fit(text, DETAIL_TOKENS)))

    def words_since(self, at: float) -> bool:
        return self._heard_at > at

    def noted(self, kind: str, fields: dict) -> None:
        """What v3's session told the pop-up."""
        report = self._report
        if kind == "state":
            state = fields["state"]
            self._state, self._since = state, self.clock()
            if state == "unavailable":
                self.host.show(state="error", note=MISSING)
            else:
                self.host.show(state={"resting": "ready", "asking": "working"}.get(state, state),
                               note=WAKE_NOTE if state == "resting" else "")
        elif kind == "heard":
            self._heard_at = self.clock()
        elif kind == "flush":
            self._told("cut")
        elif report is not None and kind == "notice":
            report.noticed = True
        elif report is not None and report.noticed and report.sentence is None:
            if kind == "say":
                report.sentence = fields["id"]
            elif kind == "earcon":
                self._told("cut")       # v3 only showed it, so the next sentence is something else

    def was_sent(self, sentence: str) -> None:
        if self._report is not None and self._report.sentence == sentence:
            self._report.sent = True

    def was_played(self, sentence: str) -> None:
        if self._report is not None and self._report.sentence == sentence and self._report.sent:
            self._told("heard")

    def _told(self, how: str) -> None:
        if self._report is not None and not self._report.done.done():
            self._report.done.set_result(how)
