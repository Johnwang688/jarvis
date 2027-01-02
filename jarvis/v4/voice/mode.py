"""Voice, on or off: which engine runs, the pop-up it talks through, muting, reports and the daily limit.

`start`, `stop` and `close` can be called at the same moment. One lock lets a single one of them change what runs, and
`_stops` lets a stop win over a start that is still on its way. An engine is used only while it is `self._engine`.
"""

import asyncio
from collections import deque
import logging
from threading import Lock
import time

from jarvis.v4.prefs import TALK_KEYS, read_key
from jarvis.v4.voice import SEVERAL, TURNED_OFF, Why, spawn
from jarvis.v4.voice.timing import Timing
from jarvis.v4.voice.usage import START_S, USD_PER_MINUTE, Usage

LIMIT = ("Today's limit of {} for GPT-Live is reached. It works again tomorrow, or with a higher limit: "
         "`jarvis v4 voice limit USD`.")
NO_HELPER = "The voice window on the PC isn't connected. Run `jarvis voice setup` if it never opens."
TOOK_OVER = "The local voice took over."
LOCAL_ON = "The local voice is on."
UNCOUNTED = "GPT-Live's cost can't be counted."
STAYED, INSTEAD = "Jarvis stays on the local voice.", "The local voice is on instead."
HELPER_S = 30.0         # how long the pop-up may take to show up before the owner hears about it
JOIN_S, QUIT_S = 5.0, 0.5
TICK_S = 0.1
STOP_S = 3              # "stop" again within this long is the same stop
OPEN_JOBS = ("needs-you", "running", "starting", "waiting", "unknown")
LINK_NOTES = {
    "key_missing": "The voice window isn't paired with this PC. Run `jarvis voice setup`.",
    "key_invalid": "The voice window's pairing file isn't safe to use. Run `jarvis voice-link setup` again.",
    "bind_failed": "The voice window's port is taken. Is another Jarvis running?",
}
LOG = logging.getLogger(__name__)


class VoiceMode:
    """What the service holds. The engines know it as their host."""

    def __init__(self, service, *, link_factory=None, live_connect=None, local_factory=None, clock=time.monotonic):
        self.service, self.clock = service, clock
        self._link_factory, self._live_connect, self._local_factory = link_factory, live_connect, local_factory
        self.recent = deque(maxlen=12)      # cloud conversation only: local words never go to OpenAI
        self.usage = Usage(service.s.usage_file)
        self.timing = Timing(service.s.voice_times_file)
        self._changing = asyncio.Lock()
        self._stops = 0
        self._closed = False
        self._loop = self._engine = self._link = None
        self._jobs = set()
        self._running = []                  # the tasks that go with the engine
        self._talk = "right-ctrl"           # from when voice was turned on
        self._launched = self._joined = False       # a pop-up was started; it is there
        self._waiting_since = 0.0
        self._panel = None
        self._notice = None                 # title and text for the next pop-up that arrives
        self.instead = ""                   # why it is not the voice he chose
        self._mute_lock = Lock()            # the pop-up and the HUD can mute at the same moment
        self._mine, self._popups = (False, False), (False, False)
        self._asked = []                    # his spoken requests that aren't over, whichever engine heard them
        self._stopped_at = float("-inf")
        self.spent(0)

    # --- the service's side --------------------------------------------------------------------------------------

    async def start(self, engine: str | None = None) -> str | None:
        """None once it runs, or a plain sentence saying why it doesn't."""
        if engine not in (None, "cloud", "local"):
            return "Voice is either cloud or local."
        self._loop = asyncio.get_running_loop()
        stops = self._stops
        async with self._changing:
            if self._closed or stops != self._stops:
                return TURNED_OFF
            self.instead = ""
            kind = engine or self.service.prefs.get()["voiceEngine"]
            if kind == "cloud" and (problem := self.cloud_problem(more=START_S)):
                if engine or not self._local_ready:
                    return problem
                kind, self.instead = "local", problem
            if self._engine is not None:
                if self._engine.name == kind:
                    self._engine.wake()
                    if not self._link.status()["connected"]:        # one that found no link for a while has left
                        self._waiting_since = self.clock()
                        return await self._launch()
                    return None
                owed, following = self._engine.unfinished()
                await self._down()
            else:
                owed, following = [], []
            if self.instead:
                self._say_why(problem, INSTEAD)
            problem = await self._up(kind, stops)
            self._carry(owed, following)
            return problem

    async def stay_local(self) -> str:
        """GPT-Live was asked for and can't run. What the local voice does about it, in a plain sentence."""
        if self._engine is not None and self._engine.name == "local":
            return STAYED
        if self.service.hub.get("voice")["on"] or not self._local_ready:
            return ""
        return await self.start("local") or INSTEAD

    async def stop(self) -> None:
        self._stops += 1
        if self._engine is not None:
            self._engine.silence()      # now, not when a start that holds the lock is done
            self.attend()
        async with self._changing:
            self._notice = None
            if self._engine is not None:
                from jarvis.v4.voice.live import SAY_AGAIN, STILL_RUNS

                owed, following = self._engine.unfinished()
                await self._down()
                self._carry([text for text in owed if text not in (SAY_AGAIN, STILL_RUNS)], following)    # to the page
            with self._mute_lock:       # only here: a switch of engine, or a fault, is no unmute
                self._mine = self._popups = (False, False)
            self._show_mutes()

    async def close(self) -> None:
        self._closed = True
        await self.stop()
        for job in list(self._jobs):
            job.cancel()
        await asyncio.gather(*self._jobs, return_exceptions=True)

    async def mute(self, mic: bool | None = None, speaker: bool | None = None) -> None:
        with self._mute_lock:
            self._mine = tuple(old if new is None else bool(new) for old, new in zip(self._mine, (mic, speaker)))
            self._apply_mutes()
        self._show_mutes()

    async def hush(self) -> None:
        if self._engine is not None:
            self._engine.hush()

    @property
    def talk_key(self) -> str:
        return TALK_KEYS[self._talk]

    @property
    def held_first(self) -> bool:
        """Whether the pop-up reports a hold only after a quarter of a second. It does so for two keys."""
        return self._talk == "left-ctrl-alt"

    @property
    def _local_ready(self) -> bool:
        return bool(self._local_factory or self.service.hub.get("settings").get("localReady"))

    # --- up and down, always with the lock held -------------------------------------------------------------------

    async def _up(self, kind: str, stops: int) -> str | None:
        self.service.hub.update("voice", on=True, engine=kind, state="starting", note="", helper=False)
        self._talk = self.service.prefs.get()["talkKey"]
        try:
            engine = await self._build(kind)
        except Exception as error:
            LOG.warning("v4 voice: %s did not start, %s", kind, type(error).__name__)
            return self._off(_plain(error, "The local voice could not start. Run `jarvis voice setup`."))
        with self._mute_lock:
            self._engine = engine
            self._apply_mutes()
        problem = TURNED_OFF
        if stops == self._stops:
            problem = await self._open_popup(engine)
            if stops != self._stops:
                problem = TURNED_OFF
        if problem:
            await self._down(problem)
            return problem
        self.service.office.reports.rewind()
        self._running = [self._spawn(self._tell_reports(engine)), self._spawn(self._watch(engine))]
        return None

    async def _build(self, kind: str):
        if kind == "cloud":
            from jarvis.v4.voice.live import Live

            return Live(self, connect=self._live_connect, clock=self.clock)
        build = self._local_factory
        if build is None:
            from jarvis.v4.voice.local import build
        return await asyncio.to_thread(build, self, clock=self.clock)

    async def _open_popup(self, engine) -> str | None:
        make = self._link_factory or self._default_link
        self._waiting_since, self._panel = self.clock(), None
        try:
            self._link = link = make(engine.session)
            if not await asyncio.to_thread(link.start):
                return LINK_NOTES.get(link.status().get("reason"), "The voice window's connection could not be opened.")
        except Exception as error:
            LOG.warning("v4 voice: no link, %s", type(error).__name__)
            return "The voice window's connection could not be opened."
        return await self._launch()

    async def _launch(self) -> str | None:
        try:
            await asyncio.to_thread(self._link.launch_helper)
            self._launched = True
        except Exception as error:
            LOG.warning("v4 voice: no pop-up, %s", type(error).__name__)
            return _plain(error, "The voice window on the PC could not be started. Run `jarvis voice setup`.")
        return None

    def _default_link(self, session_factory):
        from jarvis.v3.voice.link import VoiceLink

        return VoiceLink(session_factory, port=self.service.s.voice_port, panel=True,
                         talk_key=None if self._talk == "right-ctrl" else self._talk)

    async def _down(self, note: str = "") -> None:
        engine, link, coming = self._engine, self._link, self._launched and not self._joined
        engine.silence()
        self.service.awareness.stop()
        for job in self._running:
            job.cancel()
        await asyncio.gather(*self._running, return_exceptions=True)
        self._running = []
        for step, work in (("engine", engine.close()), ("pop-up", asyncio.to_thread(_quit, link, coming))):
            try:
                await work
            except Exception as error:
                LOG.warning("v4 voice: the %s did not close cleanly, %s", step, type(error).__name__)
        with self._mute_lock:
            self._engine, self._popups = None, (False, False)
        self._link, self._launched, self._joined = None, False, False
        self.attend()           # a pop-up that arrived while this was closing must not leave it reading
        self._off(note)

    def _off(self, note: str = "") -> str:
        self.service.hub.update("voice", on=False, engine=None, state="off", note=note, helper=False)
        self.spent(0)
        return note

    # --- what the engines ask for --------------------------------------------------------------------------------

    def post(self, work, *args) -> None:
        """Run this on the loop, in the order it was asked. From any thread, and it never waits."""
        try:
            self._loop.call_soon_threadsafe(work, *args)
        except RuntimeError:
            pass        # the service is gone

    def show(self, *, state: str, note: str) -> None:
        self.service.hub.update("voice", state=state, note=note)

    def helper(self, there: bool) -> None:
        """The pop-up came or went. From the link's thread."""
        with self._mute_lock:
            self._popups = (False, False)       # a new pop-up says so itself when it is muted
            self._apply_mutes()
        self.post(self._helper, there)

    def popup_mute(self, mic: bool, speaker: bool) -> None:
        """The pop-up sends both switches when one changed, so only the changed one counts. From the link's thread."""
        with self._mute_lock:
            said = (mic, speaker)
            self._mine = tuple(mine if new == old else new for mine, new, old in zip(self._mine, said, self._popups))
            self._popups = said
            self._apply_mutes()
        self.post(self._show_mutes)

    def action(self, do: str, ident: str) -> None:
        """A click in the pop-up. From the link's thread, which holds the link's lock: it must not wait."""
        if do == "forget":
            self.post(self._called_off)
        elif do == "away":
            self.post(self._away)
        elif do in ("open", "withdraw", "stop") and ident:
            self.post(lambda: self._spawn(self.service.command(do, id=ident)))

    def _called_off(self) -> None:
        if self._engine is not None and self._engine.name == "cloud":
            self._engine.forget()

    def _away(self) -> None:
        """The PC is being locked or put to sleep. Nothing may go on costing money."""
        if self._engine is not None and self._engine.name == "cloud":
            self._engine.away()

    def key(self) -> str:
        return read_key(self.service.s) or ""

    def cloud_problem(self, line=None, uncounted: float = 0, more: float = 0) -> str | None:
        """Why cloud voice may not run now.

        `uncounted` is what this connection used and today's count does not have yet. `more` must fit under the limit
        as well: what other connections used, and what this one costs at least or needs to end.
        """
        prefs = self.service.prefs.get()
        if not prefs["cloudAllowed"]:
            return Why("GPT-Live needs your yes first. Run `jarvis v4 voice gpt-live` in a terminal.",
                       "GPT-Live still needs your yes.")
        if not self.key():
            return Why("GPT-Live needs an OpenAI key. Run `jarvis v4 voice key` first.", "GPT-Live needs an OpenAI key.")
        if line is not None:
            self.usage.hold(line, uncounted)
        if problem := self.usage.problem():
            return problem
        if self.usage.usd(uncounted + more) >= prefs["usdLimit"]:
            return Why(LIMIT.format(_dollars(prefs["usdLimit"])), "Today's limit for GPT-Live is reached.")
        return None

    def settle(self, line) -> None:
        self.usage.settle(line)

    def spent(self, seconds: float, line=None, uncounted: float = 0, session: float | None = None) -> None:
        """`session` is what the connection used in all. The last one's stays on show."""
        self.usage.add(seconds, line, uncounted)
        self.running(session, uncounted)

    def running(self, session: float | None, uncounted: float = 0) -> None:
        """Show what it costs by now. In whole seconds, so that the page isn't told of each tick."""
        usd = lambda seconds: round(int(seconds) * USD_PER_MINUTE / 60, 4)
        if session is not None:
            self.service.hub.update("voice", secondsSession=int(session + uncounted), usdSession=usd(session + uncounted))
        today = self.usage.seconds + uncounted
        self.service.hub.update("voice", secondsToday=int(today), usdToday=usd(today),
                                usdLimit=self.service.prefs.get()["usdLimit"])

    def ended(self, engine, note: str) -> bool:
        """Cloud voice gave up, for whatever reason. True when the local voice takes over, and says why."""
        self.show(state="error", note=note)
        if self._local_ready:
            self._spawn(self._take_over(engine, self._stops, note))
        return self._local_ready

    async def _take_over(self, engine, stops: int, note: str) -> None:
        async with self._changing:
            if self._closed or stops != self._stops or self._engine is not engine:
                return
            owed, following = engine.unfinished()
            await self._down(f"{note} {TOOK_OVER}")
            self._say_why(note, TOOK_OVER)
            await self._up("local", stops)
            self._carry(owed, following)

    def _say_why(self, note: str, then: str) -> None:
        """Whole on the page, and short in the pop-up that comes next."""
        self.service.hub.line("jarvis", f"{note} {then}", via="system")
        self._notice = "Stopped", f"{getattr(note, 'short', UNCOUNTED)} {LOCAL_ON}"

    def _carry(self, owed: list, following: list) -> None:
        """What he asked before the voice changed is still answered."""
        for text in owed:
            self._hear(text)
        for task in following:
            self._spawn(self._follow(task))

    async def _follow(self, task) -> None:
        from jarvis.v4.voice.live import answer

        await asyncio.wait({task.done})
        self._hear(answer(task.done))

    def _hear(self, text: str) -> None:
        self.service.hub.line("jarvis", text)
        if self._engine is not None and self._engine.name == "local":
            self._engine.announce("your request", "finished", text)
        elif self._engine is not None and self._joined:     # asked of the local voice, so OpenAI doesn't get it
            self._engine.event("notice", title="Finished", text=text)
        elif self._engine is not None and self._notice is None:     # the first one stays: it can say why the voice is another one now
            self._notice = "Finished", text

    def attend(self) -> None:
        """The front window is read only while voice is awake, and this is the one place that decides it."""
        if self._engine is not None and self._joined and self._engine.awake:
            self.service.awareness.start()
        else:
            self.service.awareness.stop()

    async def window(self) -> str:
        return await self.service.awareness.line()

    def context(self, window: str, *more: str) -> str:
        """What the desk may need to understand a request: where the owner is, and what was just said."""
        rows = [f"{'Owner' if row['who'] == 'you' else 'Jarvis'}: {' '.join(row['text'].split())[:300]}"
                for row in self.service.hub.get("transcript")[-6:]]
        talk = ["Said just before, some of it already dealt with:\n" + "\n".join(rows)] if rows else []
        return "\n\n".join(part for part in (window, *more, *talk) if part)

    def ask(self, words: str, window: str = "", *more: str):
        """Hand his words to the desk. Raises when it takes none."""
        task = self.service.desk.submit(words, via="voice", context=self.context(window, *more))
        task.cloud = self._engine is not None and self._engine.name == "cloud"
        self._asked = [other for other in self._asked if not other.done.done()] + [task]
        if SEVERAL not in more:         # a stop after this one is a new stop
            self._stopped_at = float("-inf")
        return task

    def stop_one(self, *, coming: bool = False) -> str | None:
        """He said no more than "stop": end his newest spoken request, or else the only one there is.

        "stopped" once that is on its way, "which" when it could mean several, None when nothing runs. `coming` says
        that his newest request hasn't reached the desk: then the caller drops it, and nothing else ends.
        """
        if self.just_stopped and not coming:
            return "stopped"
        busy = [row["id"] for row in self.service.hub.get("tasks")
                if row["kind"] == "desk" and row["state"] in ("waiting", "working", "approval")]
        spoken = [task.id for task in self._asked if not task.done.done()]
        if not (coming or spoken or busy):
            return None
        self._stopped_at = self.clock()
        if not (coming or spoken) and len(busy) > 1:
            return "which"
        if not coming:
            self._spawn(self.service.desk.stop((spoken or busy)[-1]))
        return "stopped"

    @property
    def just_stopped(self) -> bool:
        return self.clock() - self._stopped_at < STOP_S

    def said(self, who: str, text: str) -> None:
        self.service.hub.line(who, text)

    def announce(self, asked: str, kind: str, text: str) -> None:
        self._engine.announce(asked, kind, text)

    def job_title(self, ident) -> str:
        return next((row["title"] for row in self.service.hub.get("jobs") if row["id"] == ident), "a job")

    # --- while it runs -------------------------------------------------------------------------------------------

    def _apply_mutes(self) -> None:
        if self._engine is not None:
            self._engine.set_mute(*self._muted)

    @property
    def _muted(self) -> tuple[bool, bool]:
        return tuple(mine or popup for mine, popup in zip(self._mine, self._popups))

    def _show_mutes(self) -> None:
        mic, speaker = self._muted
        self.service.hub.update("voice", micMuted=mic, speakerMuted=speaker)

    def _helper(self, there: bool) -> None:
        there = there and self._engine is not None      # a late post from a link that is gone
        self._joined, self._panel, self._waiting_since = there, None, self.clock()
        if self._engine is not None:
            self.service.hub.update("voice", helper=there)
            self._show_mutes()
            if there and self._notice is not None:
                (title, text), self._notice = self._notice, None
                self._engine.event("notice", title=title, text=text)
        self.attend()

    async def _watch(self, engine) -> None:
        while True:
            await asyncio.sleep(TICK_S)
            if not self._joined and self.clock() - self._waiting_since >= HELPER_S:
                self.show(state="error", note=NO_HELPER)
            hub = self.service.hub
            jobs = sorted((row for row in hub.get("jobs") if row["state"] in OPEN_JOBS),
                          key=lambda row: row["state"] != "needs-you")
            panel = {"jobs": [{"id": row["id"], "title": row["title"][:60], "state": row["state"]} for row in jobs[:3]],
                     "approvals": [{"id": row["id"], "summary": row["summary"][:160]}
                                   for row in hub.get("approvals")[:1]],
                     "hint": engine.hint}
            if self._joined and panel != self._panel:
                self._panel = panel
                engine.event("panel", **panel)

    async def _tell_reports(self, engine) -> None:
        """One report at a time, at a pause. One that was not heard waits for the owner's next words."""
        reports = self.service.office.reports
        while True:
            row = await reports.next()
            while (unread := any(other["id"] == row["id"] for other in reports.unread())) and not engine.can_tell(
                    asked=reports.awaited()):
                await asyncio.sleep(TICK_S / 2)
            if not unread:
                continue            # read in the HUD meanwhile
            how = await engine.tell(row)
            if how == "heard":
                reports.heard(row["id"])
                continue
            reports.rewind()
            at = self.clock()
            while how == "cut" and not engine.words_since(at):
                await asyncio.sleep(TICK_S / 2)

    def _spawn(self, work) -> asyncio.Task:
        return spawn(self._jobs, work)


def _dollars(amount: float) -> str:
    return f"${amount:.2f}" if round(amount, 2) == amount else f"${amount:g}"


def _plain(error, otherwise: str) -> str:
    """These two say what is wrong in words for the owner. Any other error's text is for nobody."""
    return str(error) if type(error).__name__ in ("HelperUnavailable", "LocalUnavailable") else otherwise


def _quit(link, coming: bool) -> None:
    """Off the loop. A pop-up that isn't told to quit stays for a while, so give it time to arrive."""
    if link is None:
        return
    end = time.monotonic() + JOIN_S
    while coming and not link.status()["connected"] and time.monotonic() < end:
        time.sleep(0.05)
    if link.request_quit():
        end = time.monotonic() + QUIT_S
        while link.status()["connected"] and time.monotonic() < end:
            time.sleep(0.02)
    link.close()
