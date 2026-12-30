"""Watching every open job with one shared call, and looking for the thread of a start whose answer was lost.

Code makes the calls, not a model, so a finished thread is noticed at once and the models' turns are spent on the owner.
What a change means is decided in jobs.py. This only asks, and asks again from where it stopped.
"""

import asyncio
from itertools import count
import json
import time

from jarvis.v4.connector import ConnectorError
from jarvis.v4.hands import fields, first_text

IDS = 20                  # the most wait_for_threads takes in one call
ROTATE_S = 20             # how long one group may keep the others waiting, when there are more
GIVE_UP_AFTER = 3         # reads in a row that find a thread unreadable or gone
GIVE_UP_S = 600.0         # and for at least this long: T3 itself may only be restarting
LOOK_S = 60.0             # between looks for a lost start, after a few quick ones
LOOK_FOR_S = 24 * 3600.0


class Watcher:
    """`jobs` is a jobs.Jobs: it says which jobs are open and is told what changed."""

    def __init__(self, connector, settings, jobs, *, clock=time.monotonic, wall=time.time):
        self.connector, self.s, self.jobs, self.clock, self.wall = connector, settings, jobs, clock, wall
        self._new, self._look = asyncio.Event(), asyncio.Event()
        self._known = set()                             # the threads this round of the wait is about
        self._order, self._asked = count(1), {}         # thread -> when it was last in a call
        self._misses = {}                               # thread -> (reads in a row that failed, since when)
        self._quiet = 0                                 # answers in a row that said "changed" and held nothing new
        self._due, self._tries = {}, {}                 # job id -> when to look (again), and how often it was looked at

    @property
    def count(self) -> int:
        return len(self.jobs.watched())

    def poke(self) -> None:
        """A job changed: restart the wait when it has a thread that is not in it, and look again at what is due."""
        if any(job.thread not in self._known for job in self.jobs.watched()):
            self._new.set()
        self._look.set()

    # --- the wait -----------------------------------------------------------------------------------------

    async def run(self) -> None:
        while True:
            self._new.clear()
            jobs = self.jobs.watched()
            self._known = {job.thread for job in jobs}
            if not jobs:
                await self._new.wait()
                continue
            group = sorted(jobs, key=lambda job: self._asked.get(job.thread, 0))[:IDS]
            self._asked = {job.thread: self._asked.get(job.thread, 0) for job in jobs}
            self._asked.update((job.thread, next(self._order)) for job in group)
            wait_s = self.s.wait_s if len(group) == len(jobs) else min(ROTATE_S, self.s.wait_s)
            arguments = {"threadIds": sorted(job.thread for job in group), "timeoutSeconds": wait_s,
                         "since": min(job.since for job in group)}
            call = asyncio.ensure_future(self.connector.call("wait_for_threads", arguments, timeout=wait_s + 30))
            new = asyncio.ensure_future(self._new.wait())
            try:
                await asyncio.wait({call, new}, return_when=asyncio.FIRST_COMPLETED)
                answered = call.done()
            finally:
                call.cancel()
                new.cancel()
                await asyncio.gather(call, new, return_exceptions=True)
            if answered:
                await self._answered(call, group)

    async def _answered(self, call, group) -> None:
        try:
            answer = call.result()
        except ConnectorError:
            answer = {"isError": True}
        data = fields(answer)
        changes = data.get("changed")
        if answer.get("isError") or not isinstance(changes, list):
            await self._pause()
            return
        unreadable, counted = set(), False
        for change in changes:
            if not isinstance(change, dict):
                continue
            if change.get("reason") in ("unreadable", "gone"):
                unreadable.add(change.get("threadId"))
                counted = self._missed(change) or counted
            else:
                counted = self.jobs.change(change) or counted
        for thread in {job.thread for job in group} - unreadable:
            self._misses.pop(thread, None)
        self.jobs.seen(group, data.get("checkedAt"))      # last: until it is saved, the same changes come again
        self._quiet = self._quiet + 1 if changes and not counted else 0
        if unreadable or self._quiet > 1:       # don't hammer a thread that may only be slow to read, or old news
            await self._pause()

    def _missed(self, change: dict) -> bool:
        thread = change.get("threadId")
        reads, since = self._misses.get(thread, (0, self.clock()))
        self._misses[thread] = reads + 1, since
        if reads + 1 < GIVE_UP_AFTER or self.clock() - since < GIVE_UP_S:
            return False
        del self._misses[thread]
        return self.jobs.change(change)

    async def _pause(self) -> None:
        await asyncio.sleep(self.s.wait_retry_s)

    # --- looking ------------------------------------------------------------------------------------------

    async def look(self) -> None:
        """Find lost starts by their title, and notice when he answered a thread's question in T3 itself: the wait
        doesn't report that."""
        while True:
            self._look.clear()
            jobs = {job.id: job for job in (*self.jobs.missing(), *self.jobs.asking())}
            self._due = {id: due for id, due in self._due.items() if id in jobs}
            self._tries = {id: tries for id, tries in self._tries.items() if id in jobs}
            for id, job in jobs.items():
                if job.state == "needs-you":
                    if self._due.setdefault(id, self.clock() + LOOK_S) <= self.clock():
                        self._due[id] = self.clock() + LOOK_S
                        await self._still_asking(job)
                elif self._due.get(id, 0) <= self.clock():
                    tries = self._tries[id] = self._tries.get(id, 0) + 1
                    self._due[id] = self.clock() + min(LOOK_S, self.s.wait_retry_s * 2 ** min(tries, 10))
                    await self._search(job)
            left = min(self._due.values(), default=None)
            try:
                async with asyncio.timeout(None if left is None else max(0.0, left - self.clock())):
                    await self._look.wait()
            except TimeoutError:
                pass

    async def _search(self, job) -> None:
        if self.wall() - self.jobs.started_at(job) > LOOK_FOR_S:
            self.jobs.give_up(job, f"I never found out whether {job.title} started. Look in T3 before you start it "
                                   "again.")
            return
        arguments = {"limit": 100} if job.manager else {"limit": 100, "project": job.project}
        try:
            answer = await self.connector.call("list_threads", arguments, timeout=self.s.call_timeout)
            rows = json.loads(first_text(answer))
        except (ConnectorError, ValueError):
            return
        if not answer.get("isError") and isinstance(rows, list):
            await self.jobs.found(job, rows)

    async def _still_asking(self, job) -> None:
        moved = job.moved
        try:
            answer = await self.connector.call("get_thread_status", {"threadId": job.thread, "messages": 0},
                                               timeout=self.s.call_timeout)
        except ConnectorError:
            return
        if not answer.get("isError") and fields(answer).get("needsYou") is False and job.moved == moved:
            self.jobs.resumed(job, fields(answer).get("status"))
