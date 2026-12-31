"""The front window's app and title, while voice is awake and at no other time.

It reads one list of windows and never takes a picture. A title is written by whatever is on screen, so it is cleaned,
cut short and only ever information. What it knew goes when voice rests or goes off, and an answer that arrives later is
dropped.
"""

import asyncio
import json
import re
import time
import unicodedata

READ_TIMEOUT_S = 3.0
TITLE_CHARS = 120
APP_CHARS = 60


class Awareness:
    def __init__(self, connector, hub, *, projects=lambda: [], every_s=2.0, min_gap_s=1.0, ttl_s=10.0,
                 clock=time.monotonic):
        self.connector, self.hub, self.projects = connector, hub, projects
        self.every_s, self.min_gap_s, self.ttl_s, self.clock = every_s, min_gap_s, ttl_s, clock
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
            await asyncio.sleep(self.every_s)

    async def _read(self, session: int, sent: float) -> None:
        try:
            async with asyncio.timeout(READ_TIMEOUT_S):
                answer = await self.connector.call("list_windows", {}, timeout=READ_TIMEOUT_S)
            front = _front(answer)
            app, title = _clean(front.get("app"), APP_CHARS), _clean(front.get("title"), TITLE_CHARS)
            project = _project(title, self.projects())
        except Exception:       # whatever went wrong, the old window may no longer be the front one
            app = title = project = ""
        if session != self._session:
            return
        if not app and not title:
            self._seen = None
            self.hub.set("desktop", {"watching": True})
            return
        line = "Front window: " + app
        if title:
            shown = title.replace('"', "'")     # so a title cannot close its own quotes
            line += f', "{shown}"'
        if project:
            line += f" (project {project})"
        self._seen = (line, sent)
        self.hub.set("desktop", {"watching": True, "app": app, "title": title, "project": project})


def _front(answer: dict) -> dict:
    if answer.get("isError"):
        raise ValueError("the window list failed")
    rows = json.loads(next(part["text"] for part in answer["content"] if part.get("type") == "text"))
    return next((row for row in rows if row.get("front") is True and not row.get("minimized")), {})


def _clean(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    # Every "C" category: control, format (direction overrides, zero width), surrogates and private use.
    kept = "".join(" " if char.isspace() else char for char in value
                   if char.isspace() or not unicodedata.category(char).startswith("C"))
    return " ".join(kept.split())[:limit]


def _project(title: str, names) -> str:
    found = [name for name in names if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", title, re.IGNORECASE)]
    return max(found, key=len, default="")
