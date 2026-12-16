"""Timing records waiting for the connector: one private file each, so a crash or a restart loses none.

A record stays until the connector takes it or refuses it for good. A connector that has no such route yet
only makes records wait.
"""

import json
import logging
import os
from pathlib import Path
import time

from jarvis.v4 import records
from jarvis.v4.connector import ConnectorError

LOG = logging.getLogger("jarvis.v4")
_TAKEN = (200, 201)
_FINAL = (400, 409, 413)    # the same record would be refused again


class Outbox:
    def __init__(self, folder: Path, send, *, limit: int = 1000):
        self.folder, self.send, self.limit = Path(folder), send, limit
        self._flushing = False

    def put(self, record: dict) -> None:
        bad = records.problems(record)
        if bad:
            raise ValueError("not a timing record: " + ", ".join(bad))
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.folder / f"{time.time_ns():020d}-{record['id']}.json"
        temp = path.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(record, handle)
        os.replace(temp, path)
        for old in self._files()[:-self.limit]:
            old.unlink(missing_ok=True)

    def pending(self) -> list[dict]:
        return [record for path in self._files() if (record := _read(path)) is not None]

    async def flush(self) -> None:
        if self._flushing:
            return
        self._flushing = True
        try:
            for path in self._files():
                record = _read(path)
                if record is None:
                    path.unlink(missing_ok=True)
                    continue
                try:
                    status = await self.send(record)
                except ConnectorError:
                    return
                if status in _TAKEN:
                    path.unlink(missing_ok=True)
                elif status in _FINAL:
                    path.unlink(missing_ok=True)
                    LOG.warning("timing record refused for good: status %d", status)
                else:
                    return
        finally:
            self._flushing = False

    def _files(self) -> list[Path]:
        return sorted(self.folder.glob("*.json"))


def _read(path: Path) -> dict | None:
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return record if not records.problems(record) else None
