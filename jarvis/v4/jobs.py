"""The jobs handed to T3: written down before their thread starts, and kept until they are over.

One private file holds the open jobs, news nobody has been told yet, and the reports. It is replaced whole, so a crash
leaves the old one or the new one. It holds no conversation, and a brief leaves it once the thread has it.

Everything here runs on one loop. Each function decides and writes down before it awaits anything; what must not
change during a call to the connector is checked again after it. What changes a job, and what can meet it:

- `start` and `start_waiting`: first a look at the threads T3 has. Then, with nothing awaited in between, every check
  and the job as `starting` on disk, so a second start is refused. So is one that another job of the same name came or
  changed beside, because both may be the same start. A stop during the start call is only noted, and is sent on as
  soon as the thread is known.
- `message`, `stop` and `answer`: news about the same job that lands during the call is kept back until it is known
  whether the message went out, because that decides whether the news is old. What he asked for last, to stop or to go
  on, holds in whatever order the calls return (`_wish`). A stop that was sent stays in the file until the message
  that takes it back has gone out.
- `change`: news from the watch. Counted once, never for a run that ended before the last message, nor when newer news
  was counted already.
"""

import asyncio
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import time

from jarvis.v4.connector import ConnectorError
from jarvis.v4.hands import ENDING, Refused, fields, first_text, web

LOG = logging.getLogger("jarvis.v4")
WATCHED = ("running", "needs-you")
ENDED = ("finished", "failed", "stopped")
STATES = ("waiting", "starting", *WATCHED, *ENDED, "unknown")
OUTCOMES = {"completed": "finished", "failed": "failed"}
TERMINAL = ("completed", "failed", "interrupted", "cancelled")
WORKING = ("queued", "preparing", "starting", "running")
TITLE_CHARS, LAST_CHARS, REPORT_CHARS, NEWS_CHARS = 200, 300, 600, 4000
DAY_S = 24 * 3600.0
KEEP_JOBS_S, KEEP_HEARD_S, KEEP_REPORTS = 7 * DAY_S, DAY_S, 200
STOP_TEXT = ("Stop here, please. Start nothing new: finish or undo the step you are on, leave the work in a safe "
             "state, and say in one line where it stands.")
DAMAGED = ("I couldn't read all of my job list, so some jobs may be missing from it. Their threads go on in T3. "
           "The old file is kept as {}.")
UNSAVED = "I can't save my job list right now. If Jarvis stops, it may forget the latest changes."
NOT_WRITTEN = "The job couldn't be written down, so nothing was started."
NOT_STOPPED = ("I can't be sure that {} was told to stop, because Jarvis was cut off while asking it. Stop it again if "
               "it still should.")
CANT_TELL = ("I don't know whether {} started. I couldn't see all of T3's threads before the start, so I can't tell "
             "which one is mine. Look in T3 before you start it again.")
LISTED = 100              # the most threads list_threads gives
LOOK_FIRST_S = 20.0       # how long a start waits for the look before it
# The connector refused the start before it asked T3, so there is no thread. No other error proves that.
_NOT_STARTED = re.compile(
    r"(MCP error -32602: )?(Input validation error: |Tool \S+ not found)|No (T3|such) project\b"
    r"|T3 state database not found|t3 CLI (not found|failed to start)|Already \d+ \w+ running|Unknown model "
    r"|Can't check effort |\S+ \(\w+\) takes effort |[^\n]{1,200} is not in the Jarvis registry,")


@dataclass(eq=False)
class Job:
    id: str
    title: str
    project: str
    state: str
    at: float                       # when it was made
    after: str | None = None        # the job it waits for
    link: str | None = None
    last: str = ""                  # its latest result, or why it didn't start
    question: str = ""              # what it asks him
    stopAsked: bool = False         # he wants it stopped, and it was or will be told
    stopSent: bool = False          # the thread has been told, and nothing has reached it since that takes it back
    brief: str = ""                 # until its thread has it
    manager: bool = False           # it runs in a manager thread
    options: dict = field(default_factory=dict)     # of its start
    thread: str | None = None
    since: str = ""                 # the watch asks for changes after this
    moved: str = ""                 # when it was last started or sent a message
    told: list = field(default_factory=list)        # the changes counted since then
    newest: str = ""                # the time of the newest one
    before: list | None = None      # until its start is settled: the threads from before it. None: not all are known
    ended: float | None = None
    lost: str = ""                  # an unknown one: looking, or gave-up


_TYPES = {**dict.fromkeys("id title project state last question brief since moved newest lost".split(), str),
          **dict.fromkeys(("after", "link", "thread"), (str, type(None))),
          **dict.fromkeys(("stopAsked", "stopSent", "manager"), bool), "before": (list, type(None)),
          "at": (int, float), "ended": (int, float, type(None)), "options": dict, "told": list}
_REPORT = {"id": str, "job": (str, type(None)), "kind": str, "text": str, "heard": bool, "at": (int, float)}
_NEWS = {"id": str, "job": str, "kind": str, "text": str}


def _fits(row, types) -> bool:
    return isinstance(row, dict) and all(key in row and isinstance(row[key], kind) for key, kind in types.items())


def _job(row) -> Job | None:
    if not isinstance(row, dict) or not all(
            key in _TYPES and isinstance(value, _TYPES[key]) for key, value in row.items()):
        return None
    try:
        job = Job(**row)
    except TypeError:
        return None
    return job if job.state in STATES and re.fullmatch(r"J\d+", job.id) else None


@dataclass(eq=False)
class _Wish:
    """What he asked of a job: to stop, or to go on. `sent` once its thread has it."""

    stop: bool
    sent: bool = False


class Book:
    """The file. `jobs` by id, `news` and `reports` in order."""

    def __init__(self, path: Path, *, clock=time.time):
        self.path, self.clock = Path(path), clock
        self.jobs, self.news, self.reports = {}, [], []
        self._ids = {"J": 0, "R": 0, "N": 0}
        self._unsaved = False
        self.folder = self.path.parent

    def load(self) -> None:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return
        except OSError:
            raw = b""
        try:
            data = json.loads(raw)
            rows, news, reports, ids = (data[key] for key in ("jobs", "news", "reports", "ids"))
            jobs = [_job(row) for row in rows]
            whole = (None not in jobs and all(_fits(row, _NEWS) for row in news)
                     and all(_fits(row, _REPORT) for row in reports) and _fits(ids, dict.fromkeys(self._ids, int)))
        except (ValueError, KeyError, TypeError, RecursionError):
            jobs, news, reports, ids, whole = [], [], [], {}, False
        self.jobs = {job.id: job for job in jobs if job is not None}
        self.news = [row for row in news if _fits(row, _NEWS) and row["job"] in self.jobs]
        self.reports = [row for row in reports if _fits(row, _REPORT)]
        used = {"J": self.jobs, "R": [row["id"] for row in self.reports], "N": [row["id"] for row in self.news]}
        self._ids = {key: max([ids.get(key, 0) if isinstance(ids, dict) and type(ids.get(key)) is int else 0,
                               *(int(id[1:]) for id in used[key] if id[1:].isdigit())]) for key in used}
        if not whole:
            kept = self.path.with_name(f"{self.path.stem}.damaged-{int(self.clock())}.json")
            try:
                os.replace(self.path, kept)
            except OSError:
                kept = self.path
            LOG.warning("the job list was damaged: kept %d jobs", len(self.jobs))
            self.report(None, "notice", DAMAGED.format(kept.name))

    def next_id(self, kind: str) -> str:
        self._ids[kind] += 1
        return f"{kind}{self._ids[kind]}"

    def report(self, job: str | None, kind: str, text: str) -> dict:
        row = {"id": self.next_id("R"), "job": job, "kind": kind, "text": text[:REPORT_CHARS], "heard": False,
               "at": self.clock()}
        self.reports.append(row)
        return row

    def save(self) -> None:
        """Write the whole book, or raise OSError and leave the old one."""
        self._prune()
        # A stop that is being taken back still holds after a restart: the message may never have left.
        jobs = [{**asdict(job), "stopAsked": job.stopAsked or job.stopSent} for job in self.jobs.values()]
        data = json.dumps({"ids": self._ids, "jobs": jobs, "news": self.news, "reports": self.reports},
                          ensure_ascii=False, indent=1).encode("utf-8", "replace")
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = self.path.with_name(f".{self.path.name}.tmp")
        temp.unlink(missing_ok=True)
        try:
            with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        self._unsaved = False

    def keep(self) -> None:
        """Save a change that has already happened. A failure can't undo it, so he is told, once."""
        try:
            self.save()
        except OSError as error:
            LOG.warning("the job list couldn't be saved: %s", type(error).__name__)
            if not self._unsaved:
                self._unsaved = True
                self.report(None, "notice", UNSAVED)

    def _prune(self) -> None:
        now = self.clock()
        needed = {job.after for job in self.jobs.values() if job.state == "waiting"} | {row["job"] for row in self.news}
        for job in list(self.jobs.values()):
            over = job.ended if job.state in ENDED else job.at if job.lost == "gave-up" else None
            if over is not None and now - over > KEEP_JOBS_S and job.id not in needed:
                del self.jobs[job.id]
        self.reports = [row for row in self.reports if not (row["heard"] and now - row["at"] > KEEP_HEARD_S)]
        while len(self.reports) > KEEP_REPORTS:
            self.reports.remove(next((row for row in self.reports if row["heard"]), self.reports[0]))


class Jobs:
    """What can be done with a job. `changed(job)` is called after every change, `news(job, row, change)` when he or the
    manager should hear of it; both before anything else can run."""

    def __init__(self, connector, settings, book: Book, *, changed, news):
        self.connector, self.s, self.book = connector, settings, book
        self.changed, self.news = changed, news
        self.can_stop = False       # the connector has a stop_thread tool
        self._busy = Counter()      # job id -> messages on their way
        self._late = {}             # job id -> changes that came during one
        self._wishes = {}           # job id -> the last one that was sent, and those on their way after it
        for job in book.jobs.values():
            if job.state == "starting":     # Jarvis stopped between the call and its answer
                job.state, job.lost = "unknown", "looking"
            elif job.state in WATCHED and job.stopAsked and not job.stopSent:       # and here before the stop had one
                job.stopAsked = False
                book.report(job.id, "notice", NOT_STOPPED.format(job.title))

    # --- what the watch asks ------------------------------------------------------------------------------

    def watched(self) -> list[Job]:
        return [job for job in self.book.jobs.values() if job.state in WATCHED and job.thread]

    def missing(self) -> list[Job]:
        """Starts whose answer was lost and that are still being looked for."""
        return [job for job in self.book.jobs.values() if job.state == "unknown" and job.lost == "looking"]

    def asking(self) -> list[Job]:
        return [job for job in self.watched() if job.state == "needs-you"]

    @staticmethod
    def started_at(job: Job) -> float:
        return when(job.moved) or job.at

    def open(self) -> list[Job]:
        return [job for job in self.book.jobs.values() if job.state not in ENDED]

    def of_thread(self, thread) -> Job | None:
        return next((job for job in self.book.jobs.values() if job.thread == thread), None) if thread else None

    def get(self, id: str) -> Job:
        job = self.book.jobs.get(id)
        if job is None:
            raise Refused(f"There is no job {str(id)[:40]}.")
        return job

    # --- starting -----------------------------------------------------------------------------------------

    async def start(self, *, title: str, brief: str, project: str = "", after: str | None = None, manager: bool = False,
                    options: dict | None = None, made=lambda job: None, wanted=lambda: True) -> Job:
        """Write the job down and start its thread, or keep it waiting for `after`. `made(job)` runs before the call.
        Nothing starts when the request is no longer `wanted()` by then."""
        title = title[:TITLE_CHARS]
        twins = self._twins(title, project)
        before = None if self._must_wait(after) else await self._threads("" if manager else project)
        if not wanted():
            raise Refused(ENDING)
        waits = self._must_wait(after)
        self._same_twins(twins, title, project)
        now = stamp()
        job = Job(self.book.next_id("J"), title, project, "waiting" if waits else "starting",
                  self.book.clock(), after=after, brief=brief, manager=manager, options=dict(options or {}),
                  since=now, moved=now, before=before)
        self.book.jobs[job.id] = job
        try:
            self.book.save()
        except OSError:
            del self.book.jobs[job.id]
            raise Refused(NOT_WRITTEN) from None
        made(job)
        self.changed(job)
        if not waits:
            await self._launch(job, back="failed")
        return job

    def _must_wait(self, after: str | None) -> bool:
        if after is None:
            return False
        first = self.get(after)
        if first.state in ("failed", "stopped"):
            raise Refused(f"{after} {first.state}, so nothing can wait for it. Leave out `after` to start now.")
        return first.state != "finished"

    def _twins(self, title: str, project: str, but: Job | None = None) -> dict:
        """The other jobs of this name, as they are now. Refused while one of them may be starting."""
        twins = [job for job in self.book.jobs.values()
                 if job.title == title and job.project == project and job is not but]
        for job in twins:
            if job.state in ("starting", "unknown"):
                raise Refused(f"{job.id} has the same title and may have started already. Wait until that is known, "
                              "or stop it first.")
        return {job.id: (job.state, job.thread) for job in twins}

    def _same_twins(self, before: dict, title: str, project: str, but: Job | None = None) -> None:
        """Refused when one of them came or changed during the look: it may be the very start that is asked for here."""
        for id, now in self._twins(title, project, but).items():
            if before.get(id) != now:
                raise Refused(f"{id} has the same title and changed just now (it is {now[0]}), so nothing was started. "
                              f"Start this one only if it is other work than {id}.")

    async def _threads(self, project: str) -> list | None:
        """The threads that are there before a start: none of them is the one it makes, whatever it is called later.
        None when T3 couldn't be read or may have more threads than it lists."""
        rows = await self.listed(project, timeout=min(LOOK_FIRST_S, self.s.call_timeout))
        return None if rows is None or len(rows) >= LISTED else [row["threadId"] for row in rows]

    async def listed(self, project: str, *, timeout: float) -> list | None:
        """The newest threads of a project, or of all of them for "". None when they couldn't be read."""
        try:
            where = {"project": project} if project else {}
            raw = await self.connector.call("list_threads", {"limit": LISTED, **where}, timeout=timeout)
            rows = json.loads(first_text(raw))
        except (ConnectorError, ValueError):
            return None
        if raw.get("isError") or not isinstance(rows, list):
            return None
        return [row for row in rows if isinstance(row, dict) and isinstance(row.get("threadId"), str)]

    def _startable(self, id: str) -> Job:
        job = self.get(id)
        if job.state != "waiting":
            raise Refused(f"{id} isn't waiting: it is {job.state}.")
        first = self.book.jobs.get(job.after)
        if first is not None and first.state not in ENDED:
            raise Refused(f"{id} waits for {first.id}, which is {first.state}.")
        return job

    async def start_waiting(self, id: str, brief: str = "", *, wanted=lambda: True) -> Job:
        job = self._startable(id)
        old = job.brief
        twins = self._twins(job.title, job.project, job)
        before = await self._threads("" if job.manager else job.project)
        if not wanted():
            raise Refused(ENDING)
        self._startable(id)         # it may have been started or stopped meanwhile, or been told more
        self._same_twins(twins, job.title, job.project, job)
        was = job.brief, job.since, job.moved, job.before
        job.state, job.brief, job.last = "starting", (brief or old) + job.brief.removeprefix(old), ""
        job.since = job.moved = stamp()
        job.before = before
        try:
            self.book.save()
        except OSError:
            job.state = "waiting"
            job.brief, job.since, job.moved, job.before = was
            raise Refused(NOT_WRITTEN) from None
        self.changed(job)
        await self._launch(job, back="waiting")
        return job

    async def _launch(self, job: Job, *, back: str) -> None:
        """One start call for a job that is `starting` on disk. Cancelled, it stays that way: a restart looks for it."""
        name, words = ("start_manager_thread", {"goal": job.brief}) if job.manager else (
            "start_thread", {"project": job.project, "task": job.brief})
        try:
            raw = await self.connector.call(name, {**words, "title": job.title, **job.options},
                                            timeout=self.s.call_timeout)
        except ConnectorError as error:
            why, proven = str(error), error.ran is False
        else:
            answer, thread = first_text(raw), fields(raw).get("threadId")
            if raw.get("isError"):
                why, proven = answer, _NOT_STARTED.match(answer)
            elif isinstance(thread, str) and thread:
                self._started(job, thread, fields(raw).get("link"))
                await self._stop_late(job)
                return
            else:
                why, proven = "", False
        job.last = why[:LAST_CHARS]
        if not proven:
            job.state, job.lost = "unknown", "looking"
            self._keep(job)
            return
        job.before = None
        if job.stopAsked or back == "failed":
            job.state = "stopped" if job.stopAsked else "failed"
            job.brief, job.options, job.ended = "", {}, self.book.clock()
        else:
            job.state = "waiting"
        self._keep(job)
        raise Refused(f"{job.id} didn't start: {job.last}")

    def _started(self, job: Job, thread: str, link) -> None:
        job.thread, job.link = thread, link if web(link) else None
        job.state, job.lost, job.last, job.brief, job.options, job.before = "running", "", "", "", {}, None
        self._keep(job)

    async def found(self, job: Job, rows: list) -> None:
        """The threads T3 has: one with the job's title that wasn't there before its start is the lost one."""
        if job not in self.missing():
            return
        if job.before is None:
            self.give_up(job, CANT_TELL.format(job.title))
            return
        taken = {*job.before, *(other.thread for other in self.book.jobs.values())}
        rows = [row for row in rows if isinstance(row, dict) and isinstance(row.get("threadId"), str)]
        named = {str(row.get("project")).lower() for row in rows}
        wanted = job.project.lower()
        if job.manager or (wanted not in named and len(named) == 1):
            wanted = None       # it was asked for by another of the project's names, or the connector chose the project
        rows = [row for row in rows if row.get("title") == job.title and row["threadId"] not in taken
                and (wanted is None or str(row.get("project")).lower() == wanted)
                and when(row.get("updatedAt")) is not None and not older(row["updatedAt"], job.moved)]
        if len(rows) == 1:
            self._started(job, rows[0]["threadId"], rows[0].get("link"))
            await self._stop_late(job)
        elif rows:
            self.give_up(job, f"There is more than one thread called {job.title}, so I can't tell which one is mine. "
                              "Look in T3.")

    async def _stop_late(self, job: Job) -> None:
        """He asked for the stop before the thread was known."""
        if job.stopAsked:
            try:
                await self._ask_to_stop(job)
            except Refused as error:
                self.tell(job, "failed", f"{job.title} did start, but it couldn't be told to stop. {error}")

    def give_up(self, job: Job, text: str) -> None:
        job.lost, job.before = "gave-up", None
        job.stopAsked = False       # a stop has no thread to go to: he can close the job instead
        self.tell(job, "unknown", text)

    def tell(self, job: Job, kind: str, text: str) -> None:
        """Something code already has the words for."""
        self.book.report(job.id, kind, text)
        self._keep(job)

    # --- messages -----------------------------------------------------------------------------------------

    async def message(self, id: str, text: str) -> str:
        job = self.get(id)
        if job.state == "waiting":
            job.brief += f"\n\nAdded later:\n{text}"
            self._keep(job)
            return f"{id} hasn't started yet, so I added that to its brief."
        if not job.thread:
            raise Refused(f"{id} can't be reached: it is {job.state}." if job.state != "unknown" else
                          f"It isn't known whether {id} started, so it can't be reached yet.")
        raw = await self._send(job, "message_thread", {"threadId": job.thread, "message": text}, stop=False)
        said = {"started": f"{id} is working on that now.", "queued": f"{id} gets that when its current turn ends."}
        return said.get(fields(raw).get("delivered"), f"{id} has that in its running turn.")

    async def write(self, thread: str, text: str) -> dict:
        """A message to a thread that is no job of ours."""
        return await self._call("message_thread", {"threadId": thread, "message": text})

    async def answer(self, thread: str, arguments: dict) -> dict:
        """Answer a thread's question. For a job it counts as a message, but one that says nothing about a stop."""
        job = self.of_thread(thread)
        if job is None:
            return await self._call("answer_pending_request", arguments)
        return await self._send(job, "answer_pending_request", arguments)

    async def stop(self, id: str) -> str:
        job = self.get(id)
        if job.state in ENDED:
            return f"{id} is already {job.state}."
        if job.state == "waiting" or job.lost == "gave-up":
            job.state, job.brief, job.options, job.lost, job.ended = "stopped", "", {}, "", self.book.clock()
            self._keep(job)
            return f"{id} won't be started."
        if job.stopAsked:
            return f"{id} was already asked to stop."
        if not job.thread:
            job.stopAsked = True
            self._keep(job)
            now = f"{id} is only starting." if job.state == "starting" else f"It isn't known yet whether {id} started."
            return now + " It is asked to stop as soon as its thread is known."
        return await self._ask_to_stop(job)

    async def _ask_to_stop(self, job: Job) -> str:
        try:
            if self.can_stop:
                with self._wish(job, True):
                    await self._call("stop_thread", {"threadId": job.thread})
            else:
                await self._send(job, "message_thread", {"threadId": job.thread, "message": STOP_TEXT}, stop=True)
        except asyncio.CancelledError:
            if not job.stopAsked:
                self.tell(job, "notice", NOT_STOPPED.format(job.title))
            raise
        return f"{job.id} was asked to stop. It shows as stopped once T3 says so."

    @contextmanager
    def _wish(self, job: Job, stop: bool):
        """For the length of the call that tells the thread. Nothing else sets or clears a stop once there is a thread.
        What he asked for last counts from before the call, so an end that lands meanwhile is that stop. A wish that
        wasn't sent is taken back, and one that returns late changes nothing that he asked for after it."""
        wishes = self._wishes.setdefault(job.id, [_Wish(job.stopSent, job.stopSent)])
        mine = _Wish(stop)

        def show():
            last = wishes[-1]
            now = last.stop, last.sent if last.stop else wishes[0].stop     # the first is the last one that was sent
            if now != (job.stopAsked, job.stopSent):
                job.stopAsked, job.stopSent = now
                self._keep(job)

        wishes.append(mine)
        show()
        try:
            yield
            mine.sent = True
            if mine in wishes:
                del wishes[:wishes.index(mine)]
        except BaseException:
            if mine in wishes:
                wishes.remove(mine)
            raise
        finally:
            show()

    async def _send(self, job: Job, name: str, arguments: dict, *, stop: bool | None = None) -> dict:
        """One message to the job's thread. Afterwards it is running, and news from before the message is old. But one that
        was only queued answers nothing that the thread still waits for. `stop` is whether he wants the job stopped from
        now on; None leaves that as it is."""
        before = stamp()
        self._busy[job.id] += 1
        try:
            with nullcontext() if stop is None else self._wish(job, stop):
                raw = await self._call(name, arguments)
            if job.state != "needs-you" or fields(raw).get("delivered") != "queued":
                job.moved, job.told = max(job.moved, before), []
                job.state, job.question, job.ended = "running", "", None
            job.since = max(job.since, before)
            self._keep(job)
            return raw
        finally:
            self._busy[job.id] -= 1
            if not self._busy[job.id]:
                del self._busy[job.id]
                for change in self._late.pop(job.id, ()):
                    self.change(change)

    async def _call(self, name: str, arguments: dict) -> dict:
        try:
            raw = await self.connector.call(name, arguments, timeout=self.s.call_timeout)
        except ConnectorError as error:
            sent = ("Nothing was sent." if error.ran is False else
                    "It may have been sent, so check the thread before you send it again.")
            raise Refused(f"{error} {sent}") from None
        if raw.get("isError"):
            raise Refused(first_text(raw)[:LAST_CHARS] or "T3 refused that.")
        return raw

    # --- news ---------------------------------------------------------------------------------------------

    def change(self, change: dict) -> bool:
        """One change from the watch. True when it counted: it was new, and about the run that is watched."""
        job = self.of_thread(change.get("threadId"))
        if job is None or job.state not in WATCHED:
            return False
        if self._busy[job.id]:
            self._late.setdefault(job.id, []).append(change)
            return True
        reason, status, updated = change.get("reason"), change.get("status"), change.get("updatedAt")
        if older(updated, job.moved) or older(updated, job.newest):
            return False
        key = f"{reason} {updated}"
        if updated and key in job.told:
            return False
        job.newest = updated if when(updated) is not None else job.newest
        said = str(change.get("lastAssistantMessage") or "")
        job.link = change["link"] if web(change.get("link")) else job.link
        if reason in ("finished", "failed") or (reason == "status-changed" and status in TERMINAL):
            state = "failed" if reason == "failed" else OUTCOMES.get(status, "stopped")
            self._end(job, "stopped" if job.stopAsked else state, said, change)
        elif reason in ("gone", "unreadable"):
            self._end(job, "failed", "", change)
        elif reason == "needs-you":
            question = (questions(change.get("pendingQuestions")) or said)[:LAST_CHARS]
            repeated = job.state == "needs-you" and job.question == question
            job.state, job.question = "needs-you", question
            job.told = [*job.told, key][-10:]
            self._keep(job) if repeated else self._news(job, "needs-you", said, change)
        elif status in WORKING and job.state == "needs-you":
            self.resumed(job, status)
        else:
            return False
        return True

    def resumed(self, job: Job, status) -> None:
        """He answered in T3 itself."""
        if job.state == "needs-you" and status in WORKING:
            job.state, job.question = "running", ""
            self._keep(job)

    def _end(self, job: Job, state: str, said: str, change: dict) -> None:
        job.state, job.question, job.ended = state, "", self.book.clock()
        job.last = said[:LAST_CHARS] or job.last
        self._news(job, state, said, change)

    def _news(self, job: Job, kind: str, text: str, change: dict) -> None:
        row = {"id": self.book.next_id("N"), "job": job.id, "kind": kind, "text": text[:REPORT_CHARS]}
        self.book.news.append(row)
        self._keep(job)
        self.news(job, row, {**change, "text": text[:NEWS_CHARS]})

    def seen(self, jobs: list[Job], at) -> None:
        """The watch looked at these: the next call asks for what comes after."""
        moved = [job for job in jobs if job.state in WATCHED and older(job.since, at) and not self._busy[job.id]]
        for job in moved:
            job.since = at
        if moved:
            self.book.keep()

    def _keep(self, job: Job) -> None:
        self.book.keep()
        self.changed(job)


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def when(value) -> float | None:
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def older(value, than) -> bool:
    """Whether one time is before the other. A time that is missing or unreadable is never older."""
    at, limit = when(value), when(than)
    return at is not None and limit is not None and at < limit


def questions(pending) -> str:
    """The questions in the connector's list of pending requests, one per line."""
    found, rows = [], [pending]
    while rows:
        row = rows.pop(0)
        if isinstance(row, list):
            rows = [*row, *rows]
        elif isinstance(row, dict):
            if isinstance(row.get("question"), str):
                found.append(row["question"].strip())
            elif isinstance(row.get("questions"), list):
                rows = [*row["questions"], *rows]
    return "\n".join(line for line in found if line)
