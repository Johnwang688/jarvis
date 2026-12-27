"""Watching the threads a request started, and ending its timing record when they end.

One wait_for_threads call at a time covers every watched thread. Code makes the call, not the model, so a
finished thread is noticed at once and the model's turns are spent on the owner.
"""

import asyncio
from collections import Counter
from dataclasses import dataclass, field
import time

from jarvis.v4.connector import ConnectorError
from jarvis.v4.hands import fields, web

OUTCOMES = {"completed": "done", "failed": "failed"}
TERMINAL = ("completed", "failed", "interrupted", "cancelled")     # a status-changed to one of these ends a thread
GIVE_UP_AFTER = 3     # reads in a row that find a thread unreadable or gone


@dataclass(eq=False)
class Watch:
    """The threads one request started. `clock` is None when that request's record was already written."""

    clock: object
    sink: object
    titles: dict
    deadline: float
    open: set = field(default_factory=set)
    waiting: set = field(default_factory=set)      # threads that need the owner
    outcomes: list = field(default_factory=list)


class Watcher:
    """`report(watch, item)` gets each thing worth saying, `ended(watch)` the end of a watch, `record(dict)` its record."""

    def __init__(self, connector, settings, *, report, ended, record, clock=time.monotonic):
        self.connector, self.s, self.clock = connector, settings, clock
        self.report, self.ended, self.record = report, ended, record
        self._by_id = {}
        self._since = None
        self._misses = Counter()
        self._changed = asyncio.Event()     # a thread was added: restart the wait with it

    @property
    def count(self) -> int:
        return len(self._by_id)

    def add(self, clock, sink, threads: list[dict]) -> None:
        start = clock.started if clock is not None else self.clock()
        watch = Watch(clock, sink, {thread["id"]: thread["title"] for thread in threads}, start + self.s.watch_limit_s,
                      open={thread["id"] for thread in threads})
        self._by_id.update(dict.fromkeys(watch.open, watch))
        self._since = self._since or min(thread["at"] for thread in threads)
        self._changed.set()

    async def run(self) -> None:
        while True:
            if not self._by_id:
                self._since = None
                self._changed.clear()
                await self._changed.wait()
                continue
            arguments = {"threadIds": sorted(self._by_id), "timeoutSeconds": self.s.wait_s}
            if self._since:
                arguments["since"] = self._since
            self._changed.clear()
            start = self.clock()
            call = asyncio.ensure_future(self.connector.call("wait_for_threads", arguments, timeout=self.s.wait_s + 30))
            woke = asyncio.ensure_future(self._changed.wait())
            try:
                done, _ = await asyncio.wait({call, woke}, timeout=self._left(), return_when=asyncio.FIRST_COMPLETED)
            finally:
                call.cancel()
                woke.cancel()
                await asyncio.gather(call, woke, return_exceptions=True)
            self._span(start, self.clock())
            self._expire()
            if call in done:
                await self._answered(call)

    async def stop(self) -> None:
        for watch in set(self._by_id.values()):
            self._finish(watch, "stopped")

    async def _answered(self, call) -> None:
        try:
            answer = call.result()
        except ConnectorError:
            answer = {"isError": True}
        data = fields(answer)
        if answer.get("isError") or not isinstance(data.get("changed"), list):
            await asyncio.sleep(self.s.wait_retry_s)
            return
        self._since = data.get("checkedAt") or self._since
        unreadable = set()
        for change in data["changed"]:
            self._change(change, unreadable)
        for thread in set(self._misses) - unreadable:
            del self._misses[thread]
        if unreadable:
            await asyncio.sleep(self.s.wait_retry_s)     # don't hammer a thread that may only be slow to read

    def _change(self, change: dict, unreadable: set) -> None:
        thread, reason = change.get("threadId"), change.get("reason")
        watch = self._by_id.get(thread)
        if watch is None:
            return
        if reason in ("finished", "failed"):
            self._end(watch, thread, change, OUTCOMES.get(change.get("status"), "stopped"))
        elif reason == "status-changed" and change.get("status") in TERMINAL:     # it may skip the active scan
            status = change["status"]
            self._end(watch, thread, {**change, "reason": "finished" if status == "completed" else "failed"},
                      OUTCOMES.get(status, "stopped"))
        elif reason == "needs-you":
            watch.waiting.add(thread)
            self.report(watch, self._item(watch, thread, change))
        elif reason in ("unreadable", "gone"):
            unreadable.add(thread)
            self._misses[thread] += 1
            if self._misses[thread] >= GIVE_UP_AFTER:
                self._end(watch, thread, change, "failed")

    def _end(self, watch, thread: str, change: dict, outcome: str) -> None:
        del self._by_id[thread]
        self._misses.pop(thread, None)
        watch.open.discard(thread)
        watch.waiting.discard(thread)
        watch.outcomes.append(outcome)
        self.report(watch, self._item(watch, thread, change))
        if not watch.open:
            self._finish(watch, None)

    def _finish(self, watch, outcome: str | None) -> None:
        """The last thread ended (outcome None), or the watch was cut short."""
        for thread in watch.open:
            self._by_id.pop(thread, None)
            self._misses.pop(thread, None)
        watch.open.clear()
        if watch.clock is not None:
            if outcome is None:
                outcome = "done" if set(watch.outcomes) == {"done"} else "failed" if "failed" in watch.outcomes else "stopped"
            self.record(watch.clock.finish(kind="thread", outcome=outcome, at=self.clock()))
        self.ended(watch)

    def _expire(self) -> None:
        now = self.clock()
        for watch in {watch for watch in self._by_id.values() if watch.deadline <= now}:
            self._finish(watch, "timeout")

    def _left(self) -> float | None:
        if not self._by_id:
            return None
        return max(0.0, min(watch.deadline for watch in self._by_id.values()) - self.clock())

    def _span(self, start: float, end: float) -> None:
        """The wait is the thread's own work, or the owner's time once one of them needs him."""
        for watch in set(self._by_id.values()):
            if watch.clock is not None:
                watch.clock.span("approval" if watch.waiting else "actions", start, end)

    @staticmethod
    def _item(watch, thread: str, change: dict) -> dict:
        link = change.get("link")
        return {"threadId": thread, "reason": change.get("reason"), "text": change.get("lastAssistantMessage") or "",
                "title": change.get("title") or watch.titles.get(thread) or "", "link": link if web(link) else None}
