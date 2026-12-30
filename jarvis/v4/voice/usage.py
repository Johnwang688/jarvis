"""How long cloud voice ran on each local day, so that a daily limit can hold. The file has dates and numbers only."""

from datetime import date
import json
import logging
import math
import os
from pathlib import Path
import secrets

USD_PER_MINUTE = 0.05       # GPT-Live-1.2, an active audio session
KEEP_DAYS = 60
LOG = logging.getLogger(__name__)


class Usage:
    """Used on the event loop only."""

    def __init__(self, path: Path, *, today=lambda: date.today().isoformat()):
        self.path, self._today = Path(path), today
        self._days = self._load()

    @property
    def seconds(self) -> float:
        return self._days.get(self._today(), 0)

    def usd(self, more: float = 0) -> float:
        """What today cost so far, with `more` seconds that are not counted yet."""
        return (self.seconds + more) * USD_PER_MINUTE / 60

    def add(self, seconds: float) -> None:
        if seconds <= 0:
            return
        day = self._today()
        self._days[day] = self._days.get(day, 0) + seconds
        for old in sorted(self._days)[:-KEEP_DAYS]:
            del self._days[old]
        try:
            self._save()
        except OSError as error:        # today's count still holds in memory
            LOG.warning("v4 voice: usage not saved, errno=%s", error.errno)

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            return {date.fromisoformat(day).isoformat(): seconds for day, seconds in data.items() if counted(seconds)}
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            return {}

    def _save(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = self.path.with_name(f".{self.path.name}.{secrets.token_hex(4)}.tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(self._days, handle)
            os.replace(temp, self.path)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise


def counted(seconds) -> bool:
    """Whether this is a length of time, whoever sent it."""
    return type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0
