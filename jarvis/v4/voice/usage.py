"""How long cloud voice ran on each local day, so that a daily limit can hold. The file has dates and numbers only.

A count that can't be read or written down holds no limit, so `problem` says why cloud voice must wait. A day whose
count was damaged is written as null: that outlives a restart, and it is over with the day.

The file is written ahead. While a connection runs, today's number there includes the seconds it may use next, so a
crash or a full disk can't make it say less than was used. When the connection has ended the number is put right.
"""

from datetime import date
import json
import logging
import math
import os
from pathlib import Path
import secrets
import time

USD_PER_MINUTE = 0.05       # GPT-Live-1.2, an active audio session
START_S = 15                # OpenAI counts at least this much for each session
KEEP_DAYS = 60
RESERVE_S = 10              # how far ahead the file is. A crash costs him at most this much of his day
LEFT_S = 5                  # and with less than this left it is written again: ending a connection takes a moment
UNREAD = ("I can't read how long cloud voice ran today, so it stays off. Check the disk and the permissions of {} in "
          "Jarvis's data folder, then try again.")
DAMAGED = ("Today's count for cloud voice was damaged, so it stays off until tomorrow. The old file is kept beside the "
           "new one. To use cloud voice today anyway, delete {} in Jarvis's data folder, then try again.")
UNSAVED = ("I can't write down how long cloud voice runs, so it stays off. Check the free space on the disk and the "
           "permissions of Jarvis's data folder, then try again.")
LOG = logging.getLogger(__name__)


class Usage:
    """Used on the event loop only."""

    def __init__(self, path: Path, *, today=lambda: date.today().isoformat()):
        self.path, self._today = Path(path), today
        self._days = {}             # what was counted
        self._held = {}             # connection -> what it used since then, and may use next
        self._held_on = None        # the day those were last written under
        self._read = self._saved = False
        self._load()

    @property
    def seconds(self) -> float:
        return self._days.get(self._today()) or 0

    def problem(self) -> str | None:
        """Why the daily limit can't be held right now, or None. Looks again each time: the owner may have fixed it."""
        if not self._read or self._unknown():
            self._load()
        if not self._read:
            return UNREAD.format(self.path.name)
        if not self._saved:
            self._save()
        if not self._saved:
            return UNSAVED
        return DAMAGED.format(self.path.name) if self._unknown() else None

    def usd(self, more: float = 0) -> float:
        """What today cost so far, with `more` seconds that are not counted yet."""
        return (self.seconds + more) * USD_PER_MINUTE / 60

    def hold(self, line, uncounted: float) -> None:
        """Write down what this connection may use next. It must end if there is a `problem` after this."""
        if self._held.get(line, 0) < uncounted + LEFT_S or self._held_on != self._today():
            self._held[line] = uncounted + RESERVE_S
            self._keep()

    def settle(self, line) -> None:
        """This connection has ended, and everything it used was added."""
        if self._held.pop(line, None) is not None:
            self._keep()

    def add(self, seconds: float, line=None, uncounted: float = 0) -> None:
        """Count this. The connection it is from has used `uncounted` more since."""
        if seconds <= 0:
            return
        if line is not None:
            self._held[line] = uncounted + RESERVE_S
        day = self._today()
        if not self._unknown():
            self._days[day] = self._days.get(day, 0) + seconds
        for old in sorted(self._days)[:-KEEP_DAYS]:
            del self._days[old]
        self._keep()

    def _keep(self) -> None:
        self._saved = False
        if self._read:      # never over a count that is still there to be read
            self._save()

    def _unknown(self) -> bool:
        return self._days.get(self._today(), 0) is None

    def _load(self) -> None:
        """Take the file's days. What was counted while it could not be read is added to them."""
        counted_here = {} if self._read else self._days
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            raw = b"{}"
        except OSError as error:
            LOG.warning("v4 voice: usage not read, errno=%s", error.errno)
            self._read = False
            return
        days, whole = _days(raw)
        today = self._today()
        if not whole:
            days.setdefault(today, None)
            try:        # a second name first, so that the damaged file is never gone before the new one is there
                os.link(self.path, self.path.with_name(f"{self.path.stem}.damaged-{time.time_ns()}.json"))
            except OSError as error:
                LOG.warning("v4 voice: damaged usage not kept, errno=%s", error.errno)
                self._read = False
                return
        for day, seconds in counted_here.items():
            if seconds is None:     # it was damaged before. What the file says now counts
                continue
            days[day] = None if days.get(day, 0) is None else days.get(day, 0) + seconds
        self._days, self._read, self._saved = days, True, False       # the first check tries whether it can be saved
        if not whole:
            self._save()

    def _save(self) -> None:
        try:
            self._write()
            self._saved = True
        except OSError as error:
            LOG.warning("v4 voice: usage not saved, errno=%s", error.errno)

    def _write(self) -> None:
        today, days = self._today(), dict(self._days)
        if self._held and not self._unknown():
            days[today] = self.seconds + sum(self._held.values())
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = self.path.with_name(f".{self.path.name}.{secrets.token_hex(4)}.tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(days, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
            self._held_on = today
        except BaseException:
            temp.unlink(missing_ok=True)
            raise


def _days(raw: bytes) -> tuple[dict, bool]:
    """The days that make sense, and whether that is all of them."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}, False
    if not isinstance(data, dict):
        return {}, False
    days = {}
    for day, seconds in data.items():
        try:
            if seconds is None or counted(seconds):
                days[date.fromisoformat(day).isoformat()] = seconds
        except ValueError:
            pass
    return days, len(days) == len(data)


def counted(seconds) -> bool:
    """Whether this is a length of time, whoever sent it."""
    return type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0
