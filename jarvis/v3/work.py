"""Owner-registered projects and a ledger of T3 threads started by Jarvis.

Limits, by design:
- The registry names a folder by its path. A different folder later put at
  the same path is the same project; the path is resolved and checked again
  when work is planned and when it starts, not held open in between.
- The registry and the ledger are trusted as the owner's private files
  (0600 in a 0700 folder); their contents are checked for shape, not origin.
- What T3 answers is untrusted. A thread or run id that is not a plain
  identifier is refused and never stored, shown or put in an error.
"""

from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, time as local_time, timedelta
import fcntl
import hashlib
import io
from itertools import chain
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import sys
from threading import Event, Lock, Thread as Worker
import time
import unicodedata
from uuid import uuid4

from jarvis import config, untrusted

from . import codex_screen, resources, t3_client
from ._paths import open_directory
from .work_status import (
    FINAL as _FINAL_STATUSES, category as work_category, scrub_drive_messages,
)


_REGISTRY_LIMIT = 256 * 1024
_LEDGER_LIMIT = 8 * 1024 * 1024
_PROJECT_LIMIT = 32
_TEXT_LIMIT = 16_000
_NOFOLLOW = os.O_NOFOLLOW | os.O_NONBLOCK
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
# T3's ids look like `cli:<uuid>` for a thread and
# `cli:thread:cli%3A<uuid>:message:1` for a run. Anything that is not a short
# identifier of that alphabet (no spaces) is treated as text T3 was made to
# echo, and is not used.
_T3_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:%-]{0,127}")
_SUFFIX = re.compile(r"[a-f0-9]{4}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
# Default-ignorable marks, fillers and blank glyphs outside the shared control categories.
_INVISIBLE_PATH = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u2800\u3164"
    r"\ud800-\udfff\ufe00-\ufe0f\uffa0\ufff0-\ufff8\U00013441\U00013442"
    r"\U0001d159\U000e0000-\U000e0fff]"
)
_CREDENTIAL_DIRS = (".config/jarvis", ".ssh", ".gnupg", ".claude", ".codex", ".t3")
_PROJECT_FIELDS = {"path", "provider", "model", "base"}
# A registry row may also carry an effort; a plan never does (stored previews keep loading).
_ROW_FIELDS = _PROJECT_FIELDS | {"effort"}
_PLAN_FIELDS = _PROJECT_FIELDS | {"project", "title", "brief", "branch"}
_EVENT_FIELDS = {"v", "kind", "thread_id", "at"}
_START_FIELDS = _EVENT_FIELDS | {"run_id", "project", "title", "branch", "brief_sha256"}
_GENERAL_PROJECT = "jarvis"
_WORKSPACE_PROJECT = "jarvis-workspace"
GENERAL_WORKSPACE = "General workspace"
_MESSAGE_PROVIDER = "codex"
_MESSAGE_MODEL = "gpt-6.2-sol"
# The OpenAI speed rule (claude-workflows skill): ultrafast where a model has it, else priority.
_CODEX_ULTRAFAST = frozenset({"gpt-6.2-sol"})
_DELEGATE_PROVIDER = "claudeAgent"
_DELEGATE_MODEL = "claude-opus-5-5"
DELEGATE_MODEL_LABEL = "Claude Opus 5.5"
# Driver threads from before delegations moved to Claude were Sol threads.
_DRIVE_PROVIDER = "codex"
_DRIVE_MODEL = "gpt-6.2-sol"
_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
_DEFAULT_CLAUDE_EFFORT = "high"
WORKFLOW_RULES = (
    "- When the task involves code, follow /claude-workflows as the orchestrator: write the task card, "
    "route building to the cheapest tier that fits, name the model on every subagent, and have the Sol "
    "verifier review at high effort.\n"
    "- Read the repo's AGENTS.md and CLAUDE.md before changing anything.\n"
    "- Work in a git worktree on its own branch, never in the owner's own checkout and never on main. "
    "If you were not started in a worktree, make one with `git worktree add` on a new branch from origin/main.\n"
    "- Finish every code change, even a two-line fix, by committing on your branch, pushing the branch, and "
    "opening a PR with `gh pr create`. Uncommitted work is not done. If you cannot open a PR, say exactly why.\n"
    "- Never push to main, deploy to production or write to a live database without the owner's say. "
    "Do not read or print credential files.\n"
    "- RAM: the machine has 32 GB and WSL is capped at 22 GB. Run heavy builds, test suites and Codex inside "
    "`systemd-run --user --scope -p MemoryMax=5G -p MemorySwapMax=0`, and no more than about two at once.\n"
    "- End with a short, plain summary: what changed, the PR URL and its merge state, and what is left.\n"
    "- If the task is not about code, just do it."
)
WORKFLOW_PREAMBLE = "How to work in this thread (from Jarvis):\n" + WORKFLOW_RULES
DELEGATE_TASK_LIMIT = 4_000
DELEGATE_DAILY_LIMIT = 12
DELEGATE_DAY_ERROR = "Only 12 tasks may be handed off per day."
DELEGATE_PROMPT = (
    "The owner asked Jarvis for this task. Jarvis handed it to you to do in the background. "
    "Do the task. If something you need is missing or the task is unsafe or unclear, stop and say "
    "what you need instead of guessing. Finish with a short, plain summary of what you did and "
    "what, if anything, is left."
)
_DELEGATE_ORIGINS = frozenset({"desk", "voice", "phone"})
_DRIVE_ORIGINS = frozenset({"desk", "voice"})
SCREEN_BUSY = "A screen task is already running."
SCREEN_GRANT_POLL_S = 1.0
LOG = logging.getLogger(__name__)
_STATUS_FIELDS = _EVENT_FIELDS | {"status", "waiting_on_owner"}
_UNKNOWN_THREAD = "That is not a thread Jarvis started."
_WRONG_THREAD = "T3 returned a different thread than requested."


class WorkError(Exception):
    """An error safe to show to the owner."""


@dataclass(frozen=True)
class Project:
    name: str
    path: str
    provider: str
    model: str
    base: str | None
    effort: str | None = None


@dataclass(frozen=True)
class Thread:
    thread_id: str
    project: str
    title: str
    started_at: float
    branch: str | None
    brief_sha256: str
    status: str
    waiting_on_owner: bool
    updated_at: float
    message: bool = False
    notice_key: str | None = None
    settled_once: bool = False
    fallback_status: str | None = None
    fallback: dict | None = field(default=None, repr=False)
    relay_sha256: str | None = None
    delegated: bool = False
    origin: str | None = None
    noticed_categories: frozenset[str] = frozenset()
    drive: bool = False
    # A message thread outside the daily message cap (D1 "started" notices).
    uncapped: bool = False
    # The owner or a newer digest closed it. It stays in the ledger for the cap and the notice key.
    closed: bool = False


@dataclass(frozen=True)
class QueuedStart:
    """A coding-thread start held back because memory was low (SM-1)."""
    id: str
    kind: str
    title: str
    project: str
    queued_at: float
    reason: str


@dataclass(frozen=True)
class QueueEvent:
    entry: QueuedStart
    outcome: str
    thread: Thread | None
    detail: str


class StartQueued(WorkError):
    """The start was queued until memory frees up. The text is safe to show to the owner."""

    def __init__(self, message: str, entry: QueuedStart):
        super().__init__(message)
        self.entry = entry


# A thread that starts further ahead of the clock than this was never real.
_FUTURE_SKEW_S = 86_400


def digest_kind(thread) -> str | None:
    """The kind of a daily digest ("Morning brief", "Evening wrap-up", "Learning digest"), else None."""
    fallback = thread.fallback
    if thread.message and isinstance(fallback, dict) and fallback.get("kind") == "digest":
        ask = fallback.get("ask")
        if isinstance(ask, str):
            return ask.partition(" · ")[0] or None
    return None


def _checked(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except t3_client.T3Error as exc:
        raise WorkError(str(exc)) from None


def _name(value):
    if not isinstance(value, str) or _NAME.fullmatch(value) is None:
        raise WorkError("Invalid project name.")
    return value


def _allowed_path(path):
    home = Path.home().absolute()
    protected = (Path(config.V3_DIR).absolute(), *(home / part for part in _CREDENTIAL_DIRS))
    if path in (Path("/"), home, home.resolve()) or any(
        path.is_relative_to(root) or path.is_relative_to(root.resolve()) for root in protected
    ):
        raise WorkError("That directory cannot be registered for work.")


def _visible_path(path):
    text = str(path)
    if _INVISIBLE_PATH.search(text) or any(map(untrusted.unseen, text)):
        raise WorkError("Project path contains invisible or control characters.")


def _resolve_path(value):
    try:
        original = Path(value)
        if not original.is_absolute():
            raise WorkError("Project path must be absolute.")
        _visible_path(original)
        path = original.resolve(strict=True)
        _visible_path(path)
        if not path.is_dir() or original.resolve(strict=True) != path:
            raise WorkError("Project path must be a stable, existing directory.")
        _allowed_path(path)
    except (OSError, ValueError, TypeError, RuntimeError):
        raise WorkError("Project path must be a stable, existing directory.") from None
    return _checked(t3_client._project, path)


def _effort(value):
    if value is not None and (not isinstance(value, str) or value not in _EFFORTS):
        raise WorkError("Invalid effort.")
    return value


def _project(name, path, provider, model, base, effort=None):
    _checked(t3_client._project, path)
    # A registered directory can disappear. Keep its entry removable and
    # check that the canonical path still exists before handing it to T3.
    stored = Path(path)
    if stored.anchor != "/" or ".." in stored.parts or str(stored) != path:
        raise WorkError("Invalid registered project path.")
    _allowed_path(stored)
    return Project(
        _name(name), path, _checked(t3_client._arg, provider), _checked(t3_client._arg, model),
        None if base is None else _checked(t3_client._arg, base), _effort(effort),
    )


def _title(value, *, message=False):
    if not isinstance(value, str) or any(
        char in _BIDI_CONTROLS or unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"}
        for char in value
    ):
        raise WorkError("Invalid thread title.")
    if message and value.strip() and 4 <= len(value) <= 80:
        return value
    title = value.strip()
    if message:
        raise WorkError("Message subject must be 4 to 80 characters.")
    if not 1 <= len(title) <= 80:
        raise WorkError("Thread title must be 1 to 80 characters.")
    return _checked(t3_client._arg, title)


def _message(value):
    if not isinstance(value, str) or len(value) > _TEXT_LIMIT:
        raise WorkError("Work text must be 1 to 16,000 characters.")
    return _checked(t3_client._message, value)


def _shown_whole(value, what):
    # A card shows cleaned text. The agent must get exactly what the card showed.
    if untrusted.strip_invisible(value) != value:
        raise WorkError(f"The {what} has characters that cannot be shown. Write it in plain text.")


def _delegation_task(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= DELEGATE_TASK_LIMIT:
        raise WorkError("Task must be 1 to 4,000 characters after trimming.")
    _message(value)
    _shown_whole(value, "task")
    first_line = " ".join(value.strip().splitlines()[0].split())
    if len(first_line) > 60:
        prefix = first_line[:60]
        if first_line[60] != " ":
            # A first word longer than the limit (a link, a path) is cut where it stands.
            prefix = prefix.rpartition(" ")[0] or prefix
        first_line = prefix.rstrip()
    return _title(first_line)


def _slug(title):
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].rstrip("-") or "work"


def _valid_suffix(value):
    return isinstance(value, str) and _SUFFIX.fullmatch(value) is not None


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate work file key.")
    return result


def _version_one(data):
    return type(data) is dict and type(data.get("v")) is int and data["v"] == 1


@contextmanager
def _directory(path, *, create=False):
    with open_directory(path.parent, create=create) as directory:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise WorkError("Work state directory must be private.")
        yield directory


@contextmanager
def _file(directory, name, flags):
    fd = os.open(name, flags | _NOFOLLOW, 0o600, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise WorkError("Work state file must be private and regular.")
        yield fd
    finally:
        os.close(fd)


def _read(fd, limit):
    if os.fstat(fd).st_size > limit:
        raise WorkError("Work state file exceeds its size limit.")
    with os.fdopen(os.dup(fd), "rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise WorkError("Work state file exceeds its size limit.")
    return raw


class Registry:
    def __init__(self, path):
        self.path = Path(path)

    def _read(self, directory):
        try:
            with _file(directory, self.path.name, os.O_RDONLY) as fd:
                before = os.fstat(fd).st_ctime_ns
                raw = _read(fd, _REGISTRY_LIMIT)
                if before != os.fstat(fd).st_ctime_ns:
                    raise WorkError("Project registry changed during the read.")
        except FileNotFoundError:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
            if not _version_one(data) or data.keys() != {"v", "projects"}:
                raise ValueError
            rows = data["projects"]
            if type(rows) is not dict or len(rows) > _PROJECT_LIMIT:
                raise ValueError
            if any(type(row) is not dict or row.keys() not in (_PROJECT_FIELDS, _ROW_FIELDS)
                   for row in rows.values()):
                raise ValueError
            if any("effort" in row and row["effort"] is None for row in rows.values()):
                raise ValueError
            return {name: _project(name, **row) for name, row in rows.items()}
        except (OSError, ValueError, TypeError, RuntimeError, WorkError):
            pass
        raise WorkError("Project registry is malformed.")

    def _replace(self, directory, projects):
        rows = {name: {key: value for key, value in asdict(project).items()
                       if key != "name" and not (key == "effort" and value is None)}
                for name, project in projects.items()}
        raw = (json.dumps({"v": 1, "projects": rows}, ensure_ascii=False) + "\n").encode("utf-8")
        if len(raw) > _REGISTRY_LIMIT:
            raise WorkError("Project registry exceeds its size limit.")
        tmp = ".projects-" + uuid4().hex
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=directory)

    @contextmanager
    def _locked(self, lock, *, create=False):
        with _directory(self.path, create=create) as directory:
            # The directory inode stays stable across registry replacements.
            fcntl.flock(directory, lock)
            yield directory

    def list(self) -> list[Project]:
        try:
            with self._locked(fcntl.LOCK_SH) as directory:
                projects = self._read(directory)
        except FileNotFoundError:
            return []
        except OSError:
            raise WorkError("Project registry could not be read safely.") from None
        return [projects[name] for name in sorted(projects)]

    def get(self, name) -> Project:
        for project in self.list():
            if project.name == name:
                return project
        names = ", ".join(sorted(project.name for project in self.list())) or "none"
        raise WorkError(f"Unknown work project. Registered projects: {names}.")

    def message_project(self, name) -> tuple[Project, bool]:
        projects = {project.name: project for project in self.list()}
        project = projects.get(name) or projects.get(_GENERAL_PROJECT)
        if project is not None:
            return project, False
        return self.builtin_message_project(), True

    def builtin_message_project(self) -> Project:
        path = self._builtin_path(self.path.parent.parent / "messages", "Jarvis message project", create=True)
        return Project(_GENERAL_PROJECT, path, _MESSAGE_PROVIDER, _MESSAGE_MODEL, None)

    def builtin_workspace(self, *, create=False) -> Project:
        path = self._builtin_path(self.path.parent / "workspace", "Jarvis workspace", create=create)
        return Project(_WORKSPACE_PROJECT, path, _DELEGATE_PROVIDER, _DELEGATE_MODEL, None)

    @staticmethod
    def _builtin_path(path, label, *, create):
        # Keep these directories outside the owner-managed project registry.
        path = path.absolute()
        if create:
            with open_directory(path, create=True) as directory:
                info = os.fstat(directory)
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise WorkError(f"The {label} directory must be private.")
        return str(path)

    def add(self, name, path, *, provider, model, base=None, effort=None) -> Project:
        project = _project(name, _resolve_path(path), provider, model, base, effort)
        try:
            with self._locked(fcntl.LOCK_EX, create=True) as directory:
                projects = self._read(directory)
                if name in projects:
                    raise WorkError("A work project with that name already exists.")
                if len(projects) >= _PROJECT_LIMIT:
                    raise WorkError("The work registry already has 32 projects.")
                projects[name] = project
                self._replace(directory, projects)
        except OSError:
            raise WorkError("Project registry could not be updated safely.") from None
        return project

    def remove(self, name) -> None:
        _name(name)
        try:
            with self._locked(fcntl.LOCK_EX) as directory:
                projects = self._read(directory)
                if projects.pop(name, None) is None:
                    if name == _GENERAL_PROJECT:
                        raise WorkError("The built-in Jarvis project cannot be removed.")
                    raise WorkError("Unknown work project.")
                self._replace(directory, projects)
        except FileNotFoundError:
            if name == _GENERAL_PROJECT:
                raise WorkError("The built-in Jarvis project cannot be removed.") from None
            raise WorkError("Unknown work project.") from None
        except OSError:
            raise WorkError("Project registry could not be updated safely.") from None


def _fallback_fields(fields, *, replay=False):
    from .feed import FeedError, _fields

    try:
        return _fields(fields, replay=replay)
    except FeedError:
        raise WorkError("Invalid work notice fallback.") from None


def _event(row):
    if not _version_one(row):
        raise WorkError("Invalid work ledger event.")
    kind = row.get("kind")
    at = row.get("at")
    if type(at) not in (int, float) or not -sys.float_info.max <= at <= sys.float_info.max:
        raise WorkError("Invalid work ledger time.")
    if kind == "screen_task" and row.keys() == {"v", "kind", "at"}:
        return row
    _checked(t3_client._arg, row.get("thread_id"))
    if kind == "close" and row.keys() == _EVENT_FIELDS:
        return row
    if (kind == "start" and _START_FIELDS <= row.keys() <= _START_FIELDS | {
        "message", "notice_key", "fallback", "relay_sha256", "delegated", "origin", "drive", "uncapped",
    }):
        _checked(t3_client._arg, row["run_id"])
        _name(row["project"])
        digest = row["brief_sha256"]
        message = row.get("message", False)
        notice = row.get("notice_key")
        relay_digest = row.get("relay_sha256")
        if "delegated" in row or "origin" in row:
            origin = row.get("origin")
            if row.get("delegated") is not True or message or not isinstance(origin, str) or origin not in _DELEGATE_ORIGINS:
                raise WorkError("Invalid delegation in work ledger.")
        if "uncapped" in row and (row["uncapped"] is not True or message is not True):
            raise WorkError("Invalid uncapped message in work ledger.")
        if "drive" in row and (
            row["drive"] is not True or row.get("delegated") is not True
            or row["origin"] not in _DRIVE_ORIGINS or row["project"] != _WORKSPACE_PROJECT
        ):
            raise WorkError("Invalid driver thread in work ledger.")
        if (type(message) is bool
                and (not message or row["branch"] is None
                     or ("notice_key" in row and "relay_sha256" in row and "fallback" not in row))
                and ("notice_key" not in row
                     or (message and isinstance(notice, str) and _SHA256.fullmatch(notice)))
                and ("relay_sha256" not in row or (message and isinstance(relay_digest, str)
                                                   and _SHA256.fullmatch(relay_digest)))
                and _title(row["title"], message=message) == row["title"]
                and isinstance(digest, str) and _SHA256.fullmatch(digest) is not None):
            if row["branch"] is not None:
                _checked(t3_client._arg, row["branch"])
            if "fallback" in row:
                if not message:
                    raise WorkError("Invalid work ledger event.")
                _fallback_fields(row["fallback"], replay=True)
            return row
    if kind == "status" and row.keys() == _STATUS_FIELDS and type(row["waiting_on_owner"]) is bool:
        _checked(t3_client._arg, row["status"])
        return row
    if (kind == "fallback" and row.keys() == _EVENT_FIELDS | {"status"}
            and isinstance(row["status"], str) and row["status"] in _FINAL_STATUSES):
        return row
    raise WorkError("Invalid work ledger event.")


def _fold(lines, screen_starts=None):
    threads = {}
    for line in lines:
        try:
            row = _event(json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object))
        except (ValueError, RecursionError, WorkError):
            continue
        if row["kind"] == "screen_task":
            if screen_starts is not None:
                screen_starts.append(row["at"])
            continue
        thread_id, at = row["thread_id"], float(row["at"])
        if row["kind"] == "start":
            threads.setdefault(thread_id, Thread(
                thread_id, row["project"], row["title"], at, row["branch"], row["brief_sha256"],
                "started", False, at,
                row.get("message", False), row.get("notice_key"),
                fallback=row.get("fallback"), relay_sha256=row.get("relay_sha256"),
                delegated=row.get("delegated", False), origin=row.get("origin"),
                drive=row.get("drive", False), uncapped=row.get("uncapped", False),
            ))
        elif thread_id in threads:
            thread = threads[thread_id]
            if row["kind"] == "close":
                threads[thread_id] = replace(thread, closed=True)
            elif row["kind"] == "fallback":
                threads[thread_id] = replace(thread, fallback_status=thread.fallback_status or row["status"])
            else:
                categories = thread.noticed_categories
                if thread.delegated:
                    category = work_category(row["status"], row["waiting_on_owner"])
                    if category != "running":
                        categories = categories | {category}
                threads[thread_id] = replace(
                    thread, status=row["status"], waiting_on_owner=row["waiting_on_owner"], updated_at=at,
                    settled_once=thread.settled_once or row["status"] in _FINAL_STATUSES,
                    noticed_categories=categories,
                )
    return threads


class Ledger:
    def __init__(self, path):
        self.path = Path(path)
        self.recovery_path = self.path.with_name("message-starts.jsonl")
        self._unpersisted = {}

    def _read_file(self, path):
        try:
            with _directory(path) as directory, _file(directory, path.name, os.O_RDONLY) as fd:
                fcntl.flock(fd, fcntl.LOCK_SH)
                return _read(fd, _LEDGER_LIMIT)
        except FileNotFoundError:
            return b""
        except OSError:
            raise WorkError("Work ledger could not be read safely.") from None

    def _starts_to_recover(self):
        return self._read_file(self.recovery_path), self._unpersisted.copy()

    def _read(self, screen_starts=None):
        recovered, pending = self._starts_to_recover()
        return _fold(chain(io.BytesIO(recovered), pending.values(), io.BytesIO(self._read_file(self.path))),
                     screen_starts)

    def _append(self, row, *, path=None):
        _event(row)
        raw = (json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        starting = row["kind"] in ("start", "screen_task")
        path = self.path if path is None else path
        recovered, pending = (b"", {}) if starting else self._starts_to_recover()
        flags = os.O_RDWR | os.O_APPEND | (os.O_CREAT if starting or recovered or pending else 0)
        try:
            with _directory(path, create=starting) as directory, _file(directory, path.name, flags) as fd:
                fcntl.flock(fd, fcntl.LOCK_EX)
                if not starting:
                    events = chain(io.BytesIO(recovered), pending.values(), io.BytesIO(_read(fd, _LEDGER_LIMIT)))
                    if row["thread_id"] not in _fold(events):
                        raise WorkError(_UNKNOWN_THREAD)
                size = os.fstat(fd).st_size
                if size and os.pread(fd, 1, size - 1) != b"\n":
                    # A damaged tail must not absorb the next valid event.
                    raw = b"\n" + raw
                if size + len(raw) > _LEDGER_LIMIT:
                    raise WorkError("Work ledger exceeds its size limit.")
                if os.write(fd, raw) != len(raw):
                    os.ftruncate(fd, size)
                    raise WorkError("Work ledger append was incomplete.")
                os.fsync(fd)
                if path == self.recovery_path:
                    os.fsync(directory)
        except FileNotFoundError:
            if not starting:
                raise WorkError(_UNKNOWN_THREAD) from None
            raise WorkError("Work ledger could not be updated safely.") from None
        except OSError:
            raise WorkError("Work ledger could not be updated safely.") from None

    @contextmanager
    def _delivery_lock(self, name):
        with _directory(self.path, create=True) as directory:
            with _file(directory, name, os.O_RDWR | os.O_CREAT) as fd:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield

    def message_delivery(self):
        return self._delivery_lock("messages.lock")

    def notice_delivery(self):
        return self._delivery_lock("notices.lock")

    def delegation(self):
        return self._delivery_lock("delegation.lock")

    def check_delegate_day(self, at):
        day = datetime.fromtimestamp(at).date()
        start = datetime.combine(day, local_time.min).timestamp()
        end = datetime.combine(day + timedelta(days=1), local_time.min).timestamp()
        screen_starts = []
        threads = self._read(screen_starts)
        total = sum(t.delegated and start <= t.started_at < end for t in threads.values())
        total += sum(start <= at < end for at in screen_starts)
        if total >= DELEGATE_DAILY_LIMIT:
            raise WorkError(DELEGATE_DAY_ERROR)

    def record_screen_start(self, at):
        self._append(dict(v=1, kind="screen_task", at=at))

    def record_start(self, *, message=False, notice_key=None, **fields) -> None:
        if message:
            fields["message"] = True
        if notice_key is not None:
            fields["notice_key"] = notice_key
        self._append(dict(v=1, kind="start", **fields))

    def recover_start(self, **fields) -> None:
        row = dict(v=1, kind="start", **fields)
        try:
            self._append(row, path=self.recovery_path)
        except (WorkError, OSError):
            self._unpersisted[row["thread_id"]] = json.dumps(row).encode("ascii")

    def record_fallback(self, thread_id, *, status, at) -> None:
        self._append(dict(v=1, kind="fallback", thread_id=thread_id, status=status, at=at))

    def record_close(self, thread_id, *, at) -> None:
        self._append(dict(v=1, kind="close", thread_id=thread_id, at=at))

    def close_superseded(self, thread, *, at) -> int:
        """Close every other open digest of the same kind as `thread`, which has just been recorded."""
        kind = digest_kind(thread)
        if kind is None:
            return 0
        older = [other for other in self._read().values()
                 if other.thread_id != thread.thread_id and not other.closed and digest_kind(other) == kind]
        for other in older:
            self.record_close(other.thread_id, at=at)
        return len(older)

    def close_stale_digests(self, *, at) -> int:
        """Close the digests that piled up: every open one but the newest real digest of each kind.

        A digest dated ahead of the clock is never the newest. The ledger is copied first, and
        only when something will close, so a second run does nothing.
        """
        groups = {}
        for thread in self._read().values():
            kind = digest_kind(thread)
            if kind is not None and not thread.closed:
                groups.setdefault(kind, []).append(thread)
        stale = []
        for group in groups.values():
            real = [thread for thread in group if thread.started_at <= at + _FUTURE_SKEW_S]
            newest = max(real, key=lambda thread: thread.started_at, default=None)
            stale += [thread for thread in group if thread is not newest]
        if not stale:
            return 0
        self._backup(at)
        for thread in stale:
            self.record_close(thread.thread_id, at=at)
        return len(stale)

    def _backup(self, at):
        name = self.path.name + ".bak-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(at))
        try:
            with _directory(self.path) as directory:
                with _file(directory, self.path.name, os.O_RDONLY) as fd:
                    fcntl.flock(fd, fcntl.LOCK_SH)
                    raw = _read(fd, _LEDGER_LIMIT)
                copy = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=directory)
                with os.fdopen(copy, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(directory)
        except OSError:
            raise WorkError("Work ledger could not be backed up.") from None

    def record_status(self, thread_id, *, status, waiting_on_owner, at) -> None:
        self._append(dict(v=1, kind="status", thread_id=thread_id, status=status,
                          waiting_on_owner=waiting_on_owner, at=at))

    def threads(self, project=None) -> list[Thread]:
        threads = (thread for thread in self._read().values() if project is None or thread.project == project)
        return sorted(threads, key=lambda thread: thread.started_at, reverse=True)

    def get(self, thread_id) -> Thread:
        try:
            _checked(t3_client._arg, thread_id)
        except WorkError:
            raise WorkError(_UNKNOWN_THREAD) from None
        thread = self._read().get(thread_id)
        if thread is None:
            raise WorkError(_UNKNOWN_THREAD)
        return thread


_QUEUE_LIMIT = 2 * 1024 * 1024
_QUEUE_ENTRIES = 50
_QUEUE_FAILURES = 20
_QUEUE_ID = re.compile(r"[0-9a-f]{12}")
_QUEUE_KINDS = ("start", "delegate")
_QUEUE_PAYLOAD_KEYS = {"start": {"plan"}, "delegate": {"preview", "origin"}}
_QUEUE_ENTRY_FIELDS = {"id", "kind", "title", "project", "queued_at", "reason"}


def _queued(row):
    if (type(row) is not dict or not _QUEUE_ENTRY_FIELDS <= row.keys()
            or not all(type(row[key]) is str for key in ("id", "kind", "title", "project", "reason"))
            or type(row["queued_at"]) not in (int, float) or not _QUEUE_ID.fullmatch(row["id"])
            or row["kind"] not in _QUEUE_KINDS):
        raise ValueError
    return QueuedStart(**{key: row[key] for key in _QUEUE_ENTRY_FIELDS})


class StartQueue:
    """Coding-thread starts held back for memory: one private file, oldest first.

    Taking an entry removes it before its replay is tried, so a crash in the middle of a start can lose
    the entry. The last failed replays are kept for the session brief."""

    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self._clock = clock

    @contextmanager
    def _locked(self, *, write=False):
        with _directory(self.path, create=write) as directory:
            # Lock the directory inode because each write replaces the file inode.
            fcntl.flock(directory, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            yield directory

    def _read(self, directory):
        try:
            with _file(directory, self.path.name, os.O_RDONLY) as fd:
                before = os.fstat(fd).st_ctime_ns
                raw = _read(fd, _QUEUE_LIMIT)
                if before != os.fstat(fd).st_ctime_ns:
                    raise WorkError("Start queue changed during the read.")
        except FileNotFoundError:
            return [], []
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
            if not _version_one(data) or data.keys() != {"v", "queue", "failures"}:
                raise ValueError
            rows, failed = data["queue"], data["failures"]
            if (type(rows) is not list or len(rows) > _QUEUE_ENTRIES
                    or type(failed) is not list or len(failed) > _QUEUE_FAILURES):
                raise ValueError
            queue = []
            for row in rows:
                payload = row.get("payload") if type(row) is dict else None
                entry = _queued(row)
                if type(payload) is not dict or payload.keys() != _QUEUE_PAYLOAD_KEYS[entry.kind]:
                    raise ValueError
                queue.append((entry, payload))
            failures = []
            for row in failed:
                detail, at = row.get("detail"), row.get("failed_at")
                if type(detail) is not str or type(at) not in (int, float):
                    raise ValueError
                failures.append((_queued(row), detail, float(at)))
            return queue, failures
        except (ValueError, TypeError, AttributeError, RecursionError):
            raise WorkError("Start queue is malformed.") from None

    def _replace(self, directory, queue, failures):
        rows = [dict(asdict(entry), payload=payload) for entry, payload in queue]
        failed = [dict(asdict(entry), detail=detail, failed_at=at) for entry, detail, at in failures]
        raw = (json.dumps({"v": 1, "queue": rows, "failures": failed}, ensure_ascii=False,
                          allow_nan=False) + "\n").encode("utf-8")
        if len(raw) > _QUEUE_LIMIT:
            raise WorkError("The start queue is full.")
        tmp = ".queued-" + uuid4().hex
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=directory)

    @contextmanager
    def _edit(self):
        try:
            with self._locked(write=True) as directory:
                queue, failures = self._read(directory)
                yield queue, failures
                self._replace(directory, queue, failures)
        except OSError:
            raise WorkError("Start queue could not be updated safely.") from None

    def _load(self):
        try:
            with self._locked() as directory:
                return self._read(directory)
        except FileNotFoundError:
            return [], []
        except OSError:
            raise WorkError("Start queue could not be read safely.") from None

    def add(self, kind, payload, *, title, project, reason) -> QueuedStart:
        if kind not in _QUEUE_KINDS or type(payload) is not dict or payload.keys() != _QUEUE_PAYLOAD_KEYS[kind]:
            raise WorkError("Invalid queued start.")
        with self._edit() as (queue, _failures):
            if len(queue) >= _QUEUE_ENTRIES:
                raise WorkError("The start queue is full.")
            entry = QueuedStart(secrets.token_hex(6), kind, title, project, float(self._clock()), reason)
            queue.append((entry, payload))
        return entry

    def list(self) -> list[QueuedStart]:
        return [entry for entry, _payload in self._load()[0]]

    def failures(self) -> list[tuple[QueuedStart, str, float]]:
        return self._load()[1]

    def _take(self):
        """Remove the oldest entry and return it with its payload, or None when the queue is empty."""
        with self._edit() as (queue, _failures):
            return queue.pop(0) if queue else None

    def cancel(self, entry_id) -> bool:
        """Remove the entry with this id when it is still queued."""
        with self._edit() as (queue, _failures):
            for index, (entry, _payload) in enumerate(queue):
                if entry.id == entry_id:
                    del queue[index]
                    return True
        return False

    def _record_failure(self, entry, detail):
        with self._edit() as (_queue, failures):
            failures.append((entry, detail[:500], float(self._clock())))
            del failures[:-_QUEUE_FAILURES]


class WorkService:
    def __init__(self, *, registry=None, ledger=None, t3=None, clock=time.time, token=secrets.token_hex,
                 screen_runner=codex_screen.run_task, announce=None, memory_gate=None, queue=None):
        directory = Path(config.V3_DIR) / "work"
        self._registry = Registry(directory / "projects.json") if registry is None else registry
        self._ledger = Ledger(directory / "threads.jsonl") if ledger is None else ledger
        self._t3 = t3_client.T3() if t3 is None else t3
        self._clock = clock
        self._token = token
        self._screen_runner = screen_runner
        self._announce = announce
        self._memory_gate = memory_gate
        self._queue = StartQueue(directory / "queued-starts.json", clock=clock) if queue is None else queue
        self._screen_lock = Lock()
        self._screen_stop = None

    def projects(self) -> list[Project]:
        return self._registry.list()

    def current_project(self, name) -> Project:
        """Return the registered project after checking its canonical directory."""
        project = self._registry.get(name)
        if _resolve_path(project.path) != project.path:
            raise WorkError("Registered project path changed.")
        return project

    def plan_start(self, project, title, brief, *, worktree=True) -> dict:
        return self._plan_start(self.current_project(project), title, brief, worktree)

    def _plan_start(self, registered, title, brief, worktree):
        title = _title(title)
        _message(brief)
        _shown_whole(brief, "brief")
        branch = None
        if registered.base is not None and worktree:
            suffix = self._token(2)
            if not _valid_suffix(suffix):
                raise WorkError("Could not generate a work branch.")
            branch = f"jarvis/{_slug(title)}-{suffix}"
        return dict(project=registered.name, path=registered.path, provider=registered.provider,
                    model=registered.model, title=title, brief=brief, base=registered.base, branch=branch)

    def start(self, plan: dict, *, guard=None) -> Thread:
        """Start the planned thread. `guard`, when given, is called last, just
        before T3 is asked: it raises to stop a start that is no longer wanted."""
        project = self._checked_plan(plan)
        if guard is not None:
            guard()
        self._hold_for_memory("start", {"plan": plan}, plan["title"], plan["project"])
        return self._start_plan(plan, project, guard=guard)

    def _checked_plan(self, plan):
        if type(plan) is not dict or plan.keys() != _PLAN_FIELDS:
            raise WorkError("Invalid work start plan.")
        return self.current_project(plan["project"])

    def _hold_for_memory(self, kind, payload, title, project):
        """Queue the start and raise StartQueued when memory is below the floor."""
        gate = (self._memory_gate or resources.memory_gate)()
        if gate.ok:
            return
        entry = self._queue.add(kind, payload, title=title, project=project, reason=gate.reason)
        raise StartQueued(f'Queued: {gate.reason}. Jarvis will start "{title}" when memory frees up.', entry)

    def queued_starts(self) -> list[QueuedStart]:
        return self._queue.list()

    def cancel_queued(self, entry_id) -> bool:
        return self._queue.cancel(entry_id)

    def queue_failures(self) -> list[tuple[QueuedStart, str, float]]:
        return self._queue.failures()

    def drain_queue(self) -> QueueEvent | None:
        """Start the oldest queued start when memory allows. A replay that cannot start is recorded, not raised."""
        waiting = self._queue.list()
        if not waiting:
            return None
        gate = (self._memory_gate or resources.memory_gate)()
        if not gate.ok:
            return QueueEvent(waiting[0], "waiting", None, gate.reason)
        taken = self._queue._take()
        if taken is None:
            return None
        entry, payload = taken
        try:
            if entry.kind == "start":
                thread = self._start_plan(payload["plan"], self._checked_plan(payload["plan"]))
            else:
                self._check_origin(payload["origin"])
                thread = self._start_handoff(payload["preview"], payload["origin"], None)
        except WorkError as exc:
            self._queue._record_failure(entry, str(exc))
            return QueueEvent(entry, "failed", None, str(exc))
        return QueueEvent(entry, "started", thread, "")

    def _start_plan(self, plan, project, *, proposal=None, **kwargs):
        if any(plan[key] != getattr(project, key) for key in _PROJECT_FIELDS):
            raise WorkError("Registered project changed since the work was planned.")
        title = _title(plan["title"])
        if title != plan["title"]:
            raise WorkError("Invalid work start plan.")
        brief = plan["brief"]
        branch = plan["branch"]
        options = {}
        if branch is not None:
            prefix = f"jarvis/{_slug(title)}-"
            if (project.base is None or not isinstance(branch, str) or not branch.startswith(prefix)
                    or not _valid_suffix(branch[len(prefix):])):
                raise WorkError("Invalid work branch in start plan.")
            options = {"worktree": project.base, "branch": branch}
        prompt = None
        wire = f"{WORKFLOW_PREAMBLE}\n\n{brief}"
        if proposal is not None:
            from .messages import proposal_prompt

            title = _title(proposal.subject, message=True)
            # The directive stays first: it tells the agent to wait for the owner.
            prompt = (f"{proposal_prompt(proposal, brief)}\n\n"
                      f"If the owner agrees, do the proposed work this way:\n{WORKFLOW_RULES}")
        return self._start(project, title, brief, branch, options, prompt=prompt, wire=wire, **kwargs)

    def _delegate_project(self, name):
        if name is None:
            return self._registry.builtin_workspace()
        project = self.current_project(name)
        if project.base is None:
            raise WorkError(f"Project {name} has no worktree base, so the hand-off would run in the owner's "
                            "own folder. Register it with --base first.")
        # A Claude project's own effort carries over; a Codex effort belongs to a different model.
        return replace(project, provider=_DELEGATE_PROVIDER, model=_DELEGATE_MODEL,
                       effort=project.effort if project.provider == _DELEGATE_PROVIDER else None)

    def plan_delegate(self, task, project=None):
        title = _delegation_task(task)
        registered = self._delegate_project(project)
        plan = self._plan_start(registered, title, f"{DELEGATE_PROMPT}\n\n{task}", True)
        self._ledger.check_delegate_day(self._clock())
        return dict(plan, task=task, named=project is not None)

    @staticmethod
    def _check_origin(origin):
        if not isinstance(origin, str) or origin not in _DELEGATE_ORIGINS:
            raise WorkError("Invalid delegation plan.")

    def start_delegate(self, preview, *, origin, guard=None):
        self._check_origin(origin)
        plan = self._handoff_plan(preview)
        if guard is not None:
            guard()
        self._hold_for_memory("delegate", {"preview": preview, "origin": origin}, plan["title"], plan["project"])
        return self._start_handoff(preview, origin, guard)

    def plan_screen_task(self, task):
        title = _delegation_task(task)
        with self._screen_lock:
            if self._screen_stop is not None:
                raise WorkError(SCREEN_BUSY)
        self._ledger.check_delegate_day(self._clock())
        return {"title": title, "task": task}

    def start_screen_task(self, preview, *, origin, guard, alive=None):
        """Start one screen task. `alive()` turning false (desktop driving stopped,
        replaced or switched off) stops the running task."""
        if not isinstance(origin, str) or origin not in _DRIVE_ORIGINS:
            raise WorkError("Screen tasks are only available from desk chat or voice.")
        if (type(preview) is not dict or preview.keys() != {"title", "task"}
                or preview["title"] != _delegation_task(preview["task"])):
            raise WorkError("Invalid screen task plan.")
        # Reserve the slot, then wait for the shared delegation lock without
        # holding the screen lock, so Stop and status reads never queue behind it.
        with self._screen_lock:
            if self._screen_stop is not None:
                raise WorkError(SCREEN_BUSY)
            stop = self._screen_stop = Event()
        try:
            with self._ledger.delegation():
                at = self._clock()
                self._ledger.check_delegate_day(at)
                guard()
                if stop.is_set():
                    raise WorkError("The screen task was stopped before it started.")
                self._ledger.record_screen_start(at)
            worker = Worker(target=self._run_screen_task, args=(preview["title"], preview["task"], stop, alive),
                            daemon=True, name="jarvis-v3-screen-task")
            try:
                worker.start()
            except RuntimeError:
                raise WorkError("Could not start the screen task.") from None
        except BaseException:
            with self._screen_lock:
                if self._screen_stop is stop:
                    self._screen_stop = None
            raise
        return preview["title"]

    def stop_screen_task(self):
        with self._screen_lock:
            if self._screen_stop is not None:
                self._screen_stop.set()

    def screen_task_running(self):
        with self._screen_lock:
            return self._screen_stop is not None

    def _run_screen_task(self, title, task, stop, alive=None):
        from .messages import MessageService, screen_task_message
        from .work_watch import Notice

        finished = Event()
        if alive is not None:
            def watch():
                # The task runs under the desktop driving grant that started it.
                while not finished.wait(SCREEN_GRANT_POLL_S):
                    try:
                        still = alive()
                    except Exception:
                        still = False
                    if not still:
                        stop.set()
                        return
            Worker(target=watch, daemon=True, name="jarvis-v3-screen-grant").start()
        try:
            outcome = self._screen_runner(task, stop)
        except Exception:
            outcome = codex_screen.Outcome(codex_screen.State.FAILED, "Could not run Windows Codex.")
        finally:
            finished.set()
            with self._screen_lock:
                self._screen_stop = None
        notice = screen_task_message(title, outcome)
        if self._announce is not None:
            try:
                done = outcome.state is codex_screen.State.DONE
                self._announce(Notice(None, title, "finished" if done else "stopped", detail=notice.body))
            except Exception:
                LOG.warning("Could not announce the screen task outcome.")
        result = MessageService(self, clock=self._clock).send(notice, uncapped=True)
        if result.outcome != "sent":
            LOG.warning("Could not post the screen task outcome.")

    def is_driver(self, thread_id) -> bool:
        """Whether this is a driver thread Jarvis started (false for an unknown thread)."""
        try:
            return self._ledger.get(thread_id).drive
        except WorkError:
            return False

    @staticmethod
    def _handoff_plan(preview):
        if (type(preview) is not dict or preview.keys() != _PLAN_FIELDS | {"task", "named"}
                or type(preview["named"]) is not bool):
            raise WorkError("Invalid delegation plan.")
        task = preview["task"]
        plan = {key: preview[key] for key in _PLAN_FIELDS}
        if plan["title"] != _delegation_task(task) or plan["brief"] != f"{DELEGATE_PROMPT}\n\n{task}":
            raise WorkError("Invalid delegation plan.")
        return plan

    def _start_handoff(self, preview, origin, guard):
        plan = self._handoff_plan(preview)
        with self._ledger.delegation():
            at = self._clock()
            self._ledger.check_delegate_day(at)
            name = plan["project"] if preview["named"] else None
            project = self._delegate_project(name)
            if (plan["project"] != project.name or plan["path"] != project.path
                    or (plan["branch"] is None) != (project.base is None)):
                raise WorkError("Invalid delegation plan.")
            target = None
            if name is None:
                if guard is not None:
                    guard()
                workspace = self._registry.builtin_workspace(create=True)
                target = self._confirm_builtin_project(workspace, title="Jarvis workspace",
                                                       label="Jarvis workspace", guard=guard)
            mark = {"delegated": True, "origin": origin}
            return self._start_plan(plan, project, guard=guard, at=at, target=target, mark=mark)

    def message_delivery(self):
        return self._ledger.message_delivery()

    def _message_target(self, project):
        try:
            if _resolve_path(project.path) != project.path:
                return None
        except WorkError:
            return None
        return _checked(self._t3.project_at, project.path)

    def _confirm_builtin_project(self, project, *, title, label, guard=None):
        target = _checked(self._t3.project_at, project.path)
        if target is None:
            if guard is not None:
                guard()
            _checked(self._t3.project_add, project.path, title=title)
            target = _checked(self._t3.project_at, project.path)
        if target is None:
            raise WorkError(f"T3 could not confirm the exact {label}.")
        return target

    @staticmethod
    def _message_mark(message, notice_key, uncapped=False):
        from .messages import relay_sha256

        if notice_key is not None and not (isinstance(notice_key, str) and _SHA256.fullmatch(notice_key)):
            raise WorkError("Invalid work notice key.")
        mark = {"message": True, "relay_sha256": relay_sha256(f"Subject: {message.subject}\n\n{message.body}")}
        if notice_key is not None:
            mark["notice_key"] = notice_key
        if uncapped is True:
            mark["uncapped"] = True
        return mark

    def start_proposal(self, message, plan, *, at, notice_key) -> Thread:
        if type(plan) is not dict or plan.keys() != _PLAN_FIELDS:
            raise WorkError("Invalid work start plan.")
        if notice_key is None:
            raise WorkError("Invalid work notice key.")
        return self._start_plan(plan, self.current_project(plan["project"]), proposal=message,
                                at=at, mark=self._message_mark(message, notice_key))

    def start_message(self, message, *, at, notice_key=None, fallback=None, uncapped=False) -> Thread:
        from .messages import Message, thread_prompt

        self._check_not_future(at)
        mark = self._message_mark(message, notice_key, uncapped)
        project, builtin = self._registry.message_project(message.project)
        target = None if builtin else self._message_target(project)
        if target is None and not builtin:
            if message.project == project.name:
                message = Message(message.subject, f"About {project.name}:\n\n{message.body}")
                mark = self._message_mark(message, notice_key, uncapped)
            if project.name != _GENERAL_PROJECT:
                project, builtin = self._registry.message_project(None)
                target = None if builtin else self._message_target(project)
            if target is None and not builtin:
                project, builtin = self._registry.builtin_message_project(), True
        if builtin:
            target = self._confirm_builtin_project(project, title="Jarvis", label="Jarvis message project")
        if target is None:
            raise WorkError("T3 could not confirm the exact Jarvis message project.")

        project = replace(project, provider=_MESSAGE_PROVIDER, model=_MESSAGE_MODEL, effort=None)
        if fallback is not None:
            mark["fallback"] = _fallback_fields(fallback)
        return self._start(project, _title(message.subject, message=True), thread_prompt(message), None, {},
                           at=at, target=target, mark=mark)

    @staticmethod
    def _model_options(project) -> dict:
        if project.provider == "claudeAgent":
            return {"effort": project.effort or _DEFAULT_CLAUDE_EFFORT}
        if project.provider == "codex":
            options = {"serviceTier": "ultrafast" if project.model in _CODEX_ULTRAFAST else "priority"}
            if project.effort is not None:
                options["reasoningEffort"] = project.effort
            return options
        return {}

    def _check_not_future(self, at):
        if at is not None and at > self._clock() + _FUTURE_SKEW_S:
            raise WorkError("A thread cannot start in the future.")

    def _start(self, project, title, brief, branch, options, *, guard=None, at=None, target=None, mark=None,
               prompt=None, wire=None):
        self._check_not_future(at)
        raw = _message(brief)
        if prompt is not None:
            # The plan's text limit applies to the brief. Hash the full text T3 receives.
            raw = _checked(t3_client._message, prompt)
        # Without a prompt the hash is of the plan brief alone, even when `wire` adds the workflow
        # preamble: executor._recover matches started threads by sha256(plan["brief"]).
        brief_sha256 = hashlib.sha256(raw).hexdigest()
        text = prompt if prompt is not None else (brief if wire is None else wire)
        start_args = dict(options)
        model_options = self._model_options(project)
        if model_options:
            start_args["options"] = model_options
        if guard is not None:
            guard()
        run = _checked(self._t3.start, target if target is not None else project.path, text,
                       provider=project.provider, model=project.model, title=title, **start_args)
        at = self._clock() if at is None else at
        thread_id, run_id = run.thread_id, run.run_id
        if not all(isinstance(value, str) and _T3_ID.fullmatch(value) for value in (thread_id, run_id)):
            raise WorkError("T3 started work but returned an invalid thread id.")
        try:
            self._ledger.get(thread_id)
        except WorkError:
            pass
        else:
            raise WorkError("T3 returned the id of a thread Jarvis already recorded.")
        fields = dict(thread_id=thread_id, run_id=run_id, project=project.name, title=title, branch=branch,
                      brief_sha256=brief_sha256, at=at, **(mark or {}))
        try:
            self._ledger.record_start(**fields)
        except (WorkError, OSError):
            if mark is None:
                raise WorkError(f"Could not record the start of T3 thread {thread_id}.") from None
            # T3 already accepted the work. Keep the start for the cap and
            # watcher even when the main ledger could not append the event.
            self._ledger.recover_start(**fields)
        return Thread(thread_id, project.name, title, float(at), branch, brief_sha256, "started", False,
                      float(at), **(mark or {}))

    def threads(self, project=None) -> list[Thread]:
        return self._ledger.threads(project)

    def close_superseded_digests(self, thread) -> int:
        return self._ledger.close_superseded(thread, at=self._clock())

    def show(self, thread_id, *, messages=4) -> t3_client.State:
        thread = self._ledger.get(thread_id)
        state = _checked(self._t3.show, thread_id, messages=messages)
        if state.thread_id != thread_id:
            raise WorkError(_WRONG_THREAD)
        if thread.drive:
            # The first message contains a grant code, and later text can echo it: what Jarvis
            # reads back has that shape blanked, and the other fields come from its own ledger.
            if state.status not in t3_client.RUNNING | t3_client.SETTLED:
                raise WorkError("T3 returned an invalid thread status.")
            return replace(state, title=thread.title, provider=_DRIVE_PROVIDER, model=_DRIVE_MODEL,
                           messages=scrub_drive_messages(state.messages))
        return state

    def send(self, thread_id, message, *, guard=None) -> t3_client.Run:
        self._ledger.get(thread_id)
        _message(message)
        if guard is not None:
            guard()
        run = _checked(self._t3.send, thread_id, message)
        if run.thread_id != thread_id:
            raise WorkError(_WRONG_THREAD)
        # A thread that had finished is live again: the watch job follows it.
        self._ledger.record_status(thread_id, status="running", waiting_on_owner=False, at=self._clock())
        return run
