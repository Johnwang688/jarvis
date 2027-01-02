"""How long GPT-Live took to answer, so that it is measured on real use and not guessed.

One row for each answer: a date, times and whether the connection was new. Never a word of what was said. The sound
counts from when it is handed to the pop-up, which plays it a few hundredths of a second later.
"""

from datetime import datetime
import json
import logging
import os
from pathlib import Path
from statistics import median

KEEP = 200
FIELDS = ("connected", "sound", "answer")       # seconds from the press, from the press, and from the release
LOG = logging.getLogger(__name__)


class Timing:
    """Used on the event loop only."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._row = None        # the press that is being timed

    def pressed(self, at: float, *, new: bool) -> None:
        self._row = {"new": new, "pressed": at, "released": None, "connected": None}

    def connected(self, at: float) -> None:
        if self._row is not None and self._row["new"]:
            self._row["connected"] = at - self._row["pressed"]

    def released(self, at: float) -> None:
        if self._row is not None:
            self._row["released"] = at

    def forget(self) -> None:
        self._row = None

    def sound(self, at: float) -> None:
        """Jarvis is heard. Only the first sound after he let go of the key is an answer."""
        row = self._row
        if row is None or row["released"] is None:
            return
        self._row = None
        self._write({"at": datetime.now().isoformat(timespec="seconds"), "new": row["new"],
                     "connected": None if row["connected"] is None else round(row["connected"], 2),
                     "sound": round(at - row["pressed"], 2), "answer": round(at - row["released"], 2)})

    def _write(self, row: dict) -> None:
        try:
            rows = [*read(self.path), row][-KEEP:]
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.writelines(json.dumps(row) + "\n" for row in rows)
        except OSError as error:
            LOG.warning("v4 voice: times not saved, errno=%s", error.errno)


def read(path: Path) -> list[dict]:
    """The rows that make sense, oldest first."""
    try:
        lines = Path(path).read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
            if all(row[field] is None or type(row[field]) in (int, float) for field in FIELDS):
                rows.append({"at": str(row["at"]), "new": bool(row["new"]), **{field: row[field] for field in FIELDS}})
        except (ValueError, TypeError, KeyError):
            pass
    return rows


def summary(rows: list[dict]) -> list[str]:
    """Plain lines for the owner."""
    lines = []
    for new, what in ((True, "From a closed connection"), (False, "While it was still open")):
        some = [row for row in rows if row["new"] is new]
        if not some:
            continue
        said = f"{what}: first sound {_middle(some, 'answer')} after you let go of the key"
        if new:
            said += f", connected {_middle(some, 'connected')} after you pressed it"
        lines.append(f"{said} ({len(some)} {'answer' if len(some) == 1 else 'answers'}, the middle value).")
    return lines


def _middle(rows: list[dict], field: str) -> str:
    values = [row[field] for row in rows if row[field] is not None]
    return f"{median(values):.1f} s" if values else "an unknown time"
