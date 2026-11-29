"""The owner-only voice log: one JSON line per voice turn and per early playback stop.

Records hold text and timings, never audio. Each local day has its own file,
``<data_dir>/voice/log/YYYY-MM-DD.jsonl`` (directory 0700, files 0600), and
day files older than ``RETENTION_DAYS`` are deleted. No agent tool reads this
log; the owner reads it with ``jarvis voice log``.

Writing never blocks the caller on disk and never raises: ``write`` queues the
record for one background writer thread, and every failure is logged once at
warning level and otherwise ignored, so a broken disk cannot break a voice turn.
"""

from collections import deque
from datetime import date, datetime
import json
import logging
from math import isfinite
import os
from pathlib import Path
import stat
from threading import Condition, Thread, current_thread
import time

from .._paths import open_directory

RETENTION_DAYS = 30
MAX_TEXT = 2000  # characters kept of any one string field; longer text is cut and marked
MAX_DAY_BYTES = 5_000_000  # a day file stops growing past this size
QUEUE_LIMIT = 1000  # queued records beyond this are dropped
KINDS = frozenset({"turn", "cutoff"})
# Why playback ended early. "playback_timeout" and "speech_failed" are recorded
# even though they are not deliberate stops, so the owner can see them.
CUT_CAUSES = frozenset({
    "key", "stop_word", "wake_request", "new_turn", "interrupt", "brain_stopped",
    "approval", "approval_end", "speaker_mute", "disconnect", "speech_failed",
    "playback_timeout", "other",
})
END_REASONS = frozenset({"silence", "max_length", "key"})
TRUNCATED_MARK = "…"

LOG = logging.getLogger(__name__)
_FILE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK


def _day_name(name):
    if len(name) == 16 and name.endswith(".jsonl"):
        try:
            day = date.fromisoformat(name[:-6])
        except ValueError:
            return None
        if day.isoformat() == name[:-6]:
            return day
    return None


def _check_file(fd):
    attrs = os.fstat(fd)
    if not stat.S_ISREG(attrs.st_mode) or attrs.st_uid != os.getuid() or attrs.st_nlink != 1:
        raise OSError("Voice log requires an owner-held regular day file.")
    return attrs.st_size


def _json_value(value, ancestors=frozenset()):
    value_type = type(value)
    if value_type is str:
        return value if len(value) <= MAX_TEXT else value[:MAX_TEXT - len(TRUNCATED_MARK)] + TRUNCATED_MARK
    if value is None or value_type is bool:
        return value
    if value_type is int:
        try:
            str(value)
        except ValueError:
            return None
        return value
    if value_type is float:
        return value if isfinite(value) else None
    if value_type in (dict, list, tuple) and id(value) not in ancestors:
        ancestors = ancestors | {id(value)}
        if value_type is dict:
            if any(type(key) not in (str, int, float, bool, type(None)) or
                   (type(key) is float and not isfinite(key)) for key in value):
                return None
            return {key: _json_value(item, ancestors) for key, item in value.items()}
        return [_json_value(item, ancestors) for item in value]
    return None


class VoiceLog:
    """Append-only voice log rooted at ``data_dir / "voice" / "log"``.

    ``clock`` returns epoch seconds; the record's ``at`` field and the day file
    are taken from it (local time) when ``write`` is called, not when the
    writer thread gets to it.
    """

    def __init__(self, data_dir, *, clock=time.time, retention_days=RETENTION_DAYS):
        self._root = Path(data_dir) / "voice" / "log"
        self._clock = clock
        self._retention_days = retention_days
        self._changed = Condition()
        self._queue = deque()
        self._queued = self._done = 0
        self._closed = False
        self._warnings = set()
        self._warned = set()
        self._writer = Thread(target=self._run, name="voice-log", daemon=True)
        # Prune at start too, so expired days go even when voice stays unused.
        self.prune()
        self._writer.start()

    def write(self, kind: str, **fields) -> None:
        """Queue one record. ``kind`` must be in KINDS; anything else is dropped.

        The stored line is ``{"kind": kind, "at": <epoch float>, **fields}``.
        String values (also inside lists and dicts) longer than MAX_TEXT are cut
        to MAX_TEXT characters ending in TRUNCATED_MARK. Values that JSON cannot
        encode are stored as ``None``. Never raises and never blocks on disk.
        After ``close`` it does nothing.
        """
        try:
            if kind not in KINDS:
                return
            with self._changed:
                if self._closed:
                    return
            at = float(self._clock())
            day = datetime.fromtimestamp(at).date()
            record = {"kind": kind, "at": at}
            for name, value in fields.items():
                if name not in record:
                    try:
                        record[name] = _json_value(value)
                    except (ValueError, RecursionError):
                        record[name] = None
            line = (json.dumps(record, allow_nan=False) + "\n").encode("utf-8")
            with self._changed:
                if self._closed:
                    return
                if len(self._queue) < QUEUE_LIMIT:
                    self._queue.append((day, line))
                    self._queued += 1
                    self._changed.notify_all()
                    return
            self._warn("queue full")
        except Exception:
            self._warn("record encoding failed")

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until every record queued so far is on disk (or dropped). True if done in time."""
        with self._changed:
            target = self._queued
            return self._changed.wait_for(lambda: self._done >= target, timeout=timeout)

    def prune(self) -> int:
        """Delete day files older than the retention window; return how many were deleted.

        A file named for local date D is deleted when D is more than
        ``retention_days`` days before today's local date. Only names that match
        ``YYYY-MM-DD.jsonl`` are touched. The writer also prunes before its first
        write of each local day.
        """
        try:
            with open_directory(self._root) as directory:
                return self._prune(directory)
        except FileNotFoundError:
            return 0
        except (OSError, ValueError, OverflowError):
            self._warn("prune failed")
            return 0

    def close(self) -> None:
        """Flush what is queued (bounded wait) and stop the writer thread. Idempotent."""
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        self._writer.join(timeout=5)

    def _warn(self, reason):
        # Hand warnings to the writer too. A caller's logging handlers may do disk I/O.
        with self._changed:
            if reason in self._warned:
                return
            self._warned.add(reason)
            if current_thread() is not self._writer:
                self._warnings.add(reason)
                self._changed.notify_all()
                return
        LOG.warning("Voice log: %s.", reason)

    def _prune(self, directory):
        if os.fstat(directory).st_uid != os.getuid():
            raise PermissionError("Voice log directory must belong to the owner.")
        today = datetime.fromtimestamp(self._clock()).date()
        deleted = 0
        for name in os.listdir(directory):
            day = _day_name(name)
            if day is None or (today - day).days <= self._retention_days:
                continue
            try:
                attrs = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISREG(attrs.st_mode) and attrs.st_uid == os.getuid():
                    os.unlink(name, dir_fd=directory)
                    deleted += 1
            except FileNotFoundError:
                pass
            except OSError:
                self._warn("prune failed")
        return deleted

    def _append(self, directory, day, line):
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | _FILE_FLAGS
        fd = os.open(f"{day.isoformat()}.jsonl", flags, 0o600, dir_fd=directory)
        try:
            size = _check_file(fd)
            os.fchmod(fd, 0o600)
            if size and os.pread(fd, 1, size - 1) != b"\n":
                # Isolate a partial line left by a short write or a crashed writer.
                line = b"\n" + line
            if size + len(line) > MAX_DAY_BYTES:
                self._warn("day file size limit reached")
            elif os.write(fd, line) != len(line):
                self._warn("short write")
        finally:
            os.close(fd)

    def _run(self):
        last_day = datetime.fromtimestamp(self._clock()).date()
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._queue or self._warnings or self._closed)
                warnings, self._warnings = self._warnings, set()
                item = self._queue.popleft() if self._queue else None
                if item is None and not warnings and self._closed:
                    return
            for warning in warnings:
                LOG.warning("Voice log: %s.", warning)
            if item is None:
                continue
            day, line = item
            try:
                with open_directory(self._root, create=True) as directory:
                    if os.fstat(directory).st_uid != os.getuid():
                        raise PermissionError("Voice log directory must belong to the owner.")
                    os.fchmod(directory, 0o700)
                    if day != last_day:
                        try:
                            self._prune(directory)
                        except (OSError, ValueError, OverflowError):
                            self._warn("prune failed")
                        last_day = day
                    self._append(directory, day, line)
            except (OSError, ValueError):
                self._warn("append failed")
            finally:
                with self._changed:
                    self._done += 1
                    self._changed.notify_all()


def read_records(data_dir, *, days: int = 1, limit: int = 50, clock=time.time) -> list[dict]:
    """Return up to ``limit`` most recent records from the last ``days`` local days, oldest first.

    Lines that are not JSON objects are skipped. A missing directory gives [].
    Symlinked directories or files are not followed (treated as missing).
    """
    if days < 1 or limit < 1:
        return []
    today = datetime.fromtimestamp(clock()).date()
    records = deque(maxlen=limit)
    try:
        with open_directory(Path(data_dir) / "voice" / "log") as directory:
            for name in sorted(os.listdir(directory)):
                day = _day_name(name)
                if day is None or not 0 <= (today - day).days < days:
                    continue
                try:
                    fd = os.open(name, os.O_RDONLY | _FILE_FLAGS, dir_fd=directory)
                    with os.fdopen(fd, "rb") as stream:
                        _check_file(stream.fileno())
                        for line in stream:
                            try:
                                record = json.loads(line)
                            except (ValueError, RecursionError):
                                continue
                            if isinstance(record, dict):
                                records.append(record)
                except OSError:
                    continue
    except OSError:
        return []
    return list(records)


def format_record(record: dict) -> str:
    """One human-readable line for ``jarvis voice log``.

    Starts with the local ``HH:MM:SS`` of ``at``. A turn line contains the heard
    text, the joined ``said`` sentences, the end reason and the timings that are
    present; when ``cut`` is true it says so. A cutoff line contains the word
    "cut", its cause and, when present, the decoded words in quotes.
    """
    try:
        at = datetime.fromtimestamp(record.get("at")).strftime("%H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        at = "--:--:--"
    if record.get("kind") == "cutoff":
        parts = [at, "cut", str(record.get("cause", "other"))]
        if "words" in record:
            parts.append(json.dumps(record["words"], ensure_ascii=False))
    else:
        heard = record.get("heard", "")
        said = record.get("said")
        speech = " ".join(text for text in said if isinstance(text, str)) if isinstance(said, list) else ""
        parts = [at, f"Heard: {heard}", f"Said: {speech}"]
        if end := record.get("end_reason"):
            parts.append(f"end={end}")
        for name in ("silence_ms", "decode_ms", "audio_ms", "first_audio_ms", "first_ack_s", "first_say_s", "end_s"):
            if record.get(name) is not None:
                parts.append(f"{name}={record[name]}")
        if record.get("cut"):
            parts.append("cut")
    line = " ".join(" ".join(parts).splitlines())
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in line)
