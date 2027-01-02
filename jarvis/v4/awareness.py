"""The front window's app and title, while voice is awake and at no other time.

It reads one list of windows and never takes a picture. What it knew goes when voice rests or goes off, and an answer
that arrives later is dropped. It never asks again while the PC still owes it an answer, and seldom while the owner has
turned PC control off.
"""

import asyncio
import re
import time

READ_TIMEOUT_S = 3.0        # after this an old title is no longer shown, but the PC is not asked again


class Awareness:
    def __init__(self, pc, hub, *, projects=lambda: [], every_s=2.0, off_every_s=15.0, min_gap_s=1.0, ttl_s=10.0,
                 clock=time.monotonic):
        self.pc, self.hub, self.projects = pc, hub, projects
        self.every_s, self.off_every_s, self.min_gap_s = every_s, off_every_s, min_gap_s
        self.ttl_s, self.clock = ttl_s, clock
        self._following: asyncio.Task | None = None
        self._on = False
        self._session = 0                               # an answer only counts for the session that asked
        self._reading: asyncio.Task | None = None
        self._asked = float("-inf")
        self._seen: tuple[str, float] | None = None     # the line, and when the read that gave it was sent

    def start(self) -> None:
        if not self._on:
            self._on = True
            self._session += 1
            self.hub.set("desktop", {"watching": True})
            self._following = asyncio.create_task(self._follow())

    def stop(self) -> None:
        self._on = False
        self._session += 1
        self._seen = None
        if self._following is not None:
            self._following.cancel()
            self._following = None
        if self._reading is not None:
            self._reading.cancel()
            self._reading = None
        self.hub.set("desktop", {"watching": False})

    def look(self) -> None:
        if not self._on or (self._reading is not None and not self._reading.done()):
            return
        now = self.clock()
        if now - self._asked < self.min_gap_s:
            return
        self._asked = now
        self._reading = asyncio.create_task(self._read(self._session, now))

    async def line(self, wait_s=0.4) -> str:
        self.look()
        if self._reading is not None and not self._reading.done():
            await asyncio.wait({self._reading}, timeout=wait_s)     # a slow read goes on: it is not cancelled
        if not self._on or self._seen is None or self.clock() - self._seen[1] > self.ttl_s:
            return ""
        return self._seen[0]

    async def _follow(self) -> None:
        while True:             # he switches windows without a word, and the HUD shows where he is
            self.look()
            await asyncio.sleep(self.off_every_s if self.pc.off else self.every_s)

    async def _read(self, session: int, sent: float) -> None:
        late = asyncio.get_running_loop().call_later(READ_TIMEOUT_S, self._forget, session)     # he may have switched
        try:
            rows = await self.pc.fresh()    # however long it takes: until then the PC isn't asked again
        finally:
            late.cancel()
        if session != self._session:
            return
        # Whatever went wrong, the old window may no longer be the front one.
        front = next((row for row in rows or () if row["front"]), {})
        app, title = front.get("app", ""), front.get("title", "")
        project = _project(title, self.projects())
        if (not app and not title) or self.clock() - sent > self.ttl_s:
            self._forget(session)
            return
        line = "Front window: " + app
        if title:
            shown = title.replace('"', "'")     # so a title cannot close its own quotes
            line += f', "{shown}"'
        if project:
            line += f" (project {project})"
        self._seen = (line, sent)
        self.hub.set("desktop", {"watching": True, "app": app, "title": title, "project": project})

    def _forget(self, session: int) -> None:
        if session == self._session:
            self._seen = None
            self.hub.set("desktop", {"watching": True})


def _project(title: str, names) -> str:
    found = [name for name in names if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", title, re.IGNORECASE)]
    return max(found, key=len, default="")
