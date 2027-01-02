"""The one picture of what Jarvis is doing, for the pop-up, the HUD, the voice and the models alike.

Everything here lives in memory and ends with the process: words that were said are never written down.
Any thread may write or read. A reader gets its own copy, and waits for the next one with `wait`.
"""

from copy import deepcopy
from itertools import count
import secrets
from threading import Condition
import time

TRANSCRIPT_LINES = 60
LINE_CHARS = 2000
OFF = {"on": False, "engine": None, "state": "off", "micMuted": False, "speakerMuted": False, "note": "",
       "helper": False, "secondsSession": 0, "usdSession": 0.0, "secondsToday": 0, "usdToday": 0.0, "usdLimit": 0.0}
UNSEEN = {"watching": False}
# What each section holds. Rows are plain JSON; docs/plans/2026-12-30-jarvis-voice-2.md has the fields.
EMPTY = {"voice": OFF, "desktop": UNSEEN, "transcript": [], "tasks": [], "jobs": [], "approvals": [], "reports": [],
         "manager": {}, "settings": {}}


class Hub:
    def __init__(self, *, clock=time.time):
        self.boot = secrets.token_hex(4)
        self._clock = clock
        self._changed = Condition()
        self._rev = 0
        self._state = deepcopy(EMPTY)
        self._ids = count(1)

    def set(self, section: str, value) -> None:
        """Replace one section. The same value again is not a change."""
        value = deepcopy(value)
        with self._changed:
            if self._state[section] != value:
                self._state[section] = value
                self._bump()

    def update(self, section: str, **fields) -> None:
        """Change some fields of a section that is one row (voice, desktop, manager, settings)."""
        with self._changed:
            value = {**self._state[section], **deepcopy(fields)}
            if self._state[section] != value:
                self._state[section] = value
                self._bump()

    def line(self, who: str, text: str, *, id: str | None = None, final: bool = True, via: str = "voice") -> str:
        """Add a transcript line (`who` is you or jarvis), or replace the one with this id. Returns its id."""
        with self._changed:
            rows = self._state["transcript"]
            row = next((row for row in rows if row["id"] == id), None) if id else None
            if row is None:
                row = {"id": id or f"L{next(self._ids)}", "at": self._clock()}
                rows.append(row)
                del rows[:-TRANSCRIPT_LINES]
            row.update(who=who, text=text[:LINE_CHARS], final=final, via=via)
            self._bump()
            return row["id"]

    def clear_transcript(self) -> None:
        self.set("transcript", [])

    def get(self, section: str):
        with self._changed:
            return deepcopy(self._state[section])

    def snapshot(self) -> dict:
        with self._changed:
            return self._copy()

    def wait(self, rev: int, timeout: float) -> dict | None:
        """The state once it is newer than `rev`, or None when nothing changed in time. Blocks: call it off the loop."""
        with self._changed:
            if self._changed.wait_for(lambda: self._rev != rev, timeout):
                return self._copy()
            return None

    def _bump(self) -> None:
        self._rev += 1
        self._changed.notify_all()

    def _copy(self) -> dict:
        return {"rev": self._rev, "boot": self.boot, **deepcopy(self._state)}
