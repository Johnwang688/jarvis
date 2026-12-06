"""Private initiative records shared by the chat and voice surfaces."""

from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, fields, replace
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import time
import unicodedata

from jarvis import config

from .work import WorkError, _directory, _file, _NOFOLLOW, _read, _unique_object


STATES = ("scoping", "building", "review", "waiting", "done", "dropped")
OPEN_STATES = STATES[:4]
ROLES = ("scope", "build", "review", "fix")
TITLE_LIMIT = 120
REQUEST_LIMIT = 8000
NOTE_LIMIT = 2000
QUESTION_LIMIT = 2000
ANSWER_LIMIT = 4000
DOC_LIMIT = 500
_NOTE_COUNT = 200
_QUESTION_COUNT = 100
_THREAD_COUNT = 50
_INITIATIVE_COUNT = 500
_FILE_LIMIT = 8 * 1024 * 1024
_ID = re.compile(r"[0-9a-f]{12}")


class ManagerError(ValueError):
    """An initiative request or the board file could not be used."""


@dataclass(frozen=True)
class Link:
    thread_id: str
    role: str
    linked_at: float


@dataclass(frozen=True)
class Note:
    text: str
    at: float


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    thread_id: str | None
    asked_at: float
    reply: str | None
    answered_at: float | None


@dataclass(frozen=True)
class Initiative:
    id: str
    title: str
    project: str
    request: str
    state: str
    created_at: float
    updated_at: float
    doc: str | None
    threads: tuple[Link, ...]
    questions: tuple[Question, ...]
    notes: tuple[Note, ...]

    @property
    def open_questions(self) -> tuple[Question, ...]:
        return tuple(q for q in self.questions if q.reply is None)


def _text(value, label, limit=None):
    if not isinstance(value, str):
        raise ManagerError(f"{label} must be text.")
    # Check before stripping so a control at either edge is refused too.
    if any(unicodedata.category(char) in {"Cc", "Cs"} for char in value if char not in "\n\t"):
        raise ManagerError(f"{label} contains an invalid character.")
    value = value.strip()
    if not value:
        raise ManagerError(f"{label} is empty.")
    if limit is not None and len(value) > limit:
        raise ManagerError(f"{label} is too long.")
    return value


def _initiative_id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ManagerError("Invalid initiative id.")
    return value


def _choice(value, choices, label):
    value = _text(value, label)
    if value not in choices:
        raise ManagerError(f"Invalid {label.lower()}.")
    return value


def _stamp(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Invalid timestamp.")
    return value


def _record(cls, row):
    if type(row) is not dict or row.keys() != {field.name for field in fields(cls)}:
        raise ValueError
    return cls(**row)


def _records(cls, rows, limit):
    if type(rows) is not list or len(rows) > limit:
        raise ValueError
    return tuple(_record(cls, row) for row in rows)


def _stored_text(value, label, limit=None):
    if _text(value, label, limit) != value:
        raise ValueError


def _initiative(row):
    record = _record(Initiative, row)
    _initiative_id(record.id)
    _stored_text(record.title, "Title", TITLE_LIMIT)
    _stored_text(record.project, "Project")
    _stored_text(record.request, "Request", REQUEST_LIMIT)
    if record.state not in STATES:
        raise ValueError
    _stamp(record.created_at)
    _stamp(record.updated_at)
    if record.doc is not None:
        _stored_text(record.doc, "Document", DOC_LIMIT)

    notes = _records(Note, record.notes, _NOTE_COUNT)
    for note in notes:
        _stored_text(note.text, "Note", NOTE_LIMIT)
        _stamp(note.at)

    threads = _records(Link, record.threads, _THREAD_COUNT)
    thread_ids = set()
    for link in threads:
        _stored_text(link.thread_id, "Thread id")
        _stamp(link.linked_at)
        if link.role not in ROLES or link.thread_id in thread_ids:
            raise ValueError
        thread_ids.add(link.thread_id)

    questions = _records(Question, record.questions, _QUESTION_COUNT)
    for number, question in enumerate(questions, start=1):
        if question.id != f"q{number}":
            raise ValueError
        _stored_text(question.text, "Question", QUESTION_LIMIT)
        _stamp(question.asked_at)
        if question.thread_id is not None:
            _stored_text(question.thread_id, "Thread id")
        if question.reply is not None:
            _stored_text(question.reply, "Answer", ANSWER_LIMIT)
            _stamp(question.answered_at)
        elif question.answered_at is not None:
            raise ValueError
    return replace(record, threads=threads, questions=questions, notes=notes)


class Board:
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
                raw = _read(fd, _FILE_LIMIT)
                if before != os.fstat(fd).st_ctime_ns:
                    raise ManagerError("Initiative board changed during the read.")
        except FileNotFoundError:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
            if (type(data) is not dict or data.keys() != {"version", "initiatives"}
                    or type(data["version"]) is not int or data["version"] != 1):
                raise ValueError
            rows = data["initiatives"]
            if type(rows) is not list or len(rows) > _INITIATIVE_COUNT:
                raise ValueError
            records = {}
            for row in rows:
                record = _initiative(row)
                if record.id in records:
                    raise ValueError
                records[record.id] = record
            return records
        except (ValueError, OverflowError, RecursionError):
            raise ManagerError("Initiative board is malformed.") from None

    def _replace(self, directory, records):
        data = {"version": 1, "initiatives": [asdict(row) for row in records.values()]}
        raw = (json.dumps(data, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        if len(raw) > _FILE_LIMIT:
            raise ManagerError("Initiative board exceeds its size limit.")
        tmp = ".initiatives-" + secrets.token_hex(16)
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

    def _load(self):
        try:
            with self._locked() as directory:
                return self._read(directory)
        except FileNotFoundError:
            return {}
        except (OSError, WorkError):
            raise ManagerError("Initiative board could not be read safely.") from None

    @contextmanager
    def _edit(self):
        try:
            with self._locked(write=True) as directory:
                records = self._read(directory)
                yield records
                self._replace(directory, records)
        except (OSError, WorkError):
            raise ManagerError("Initiative board could not be updated safely.") from None

    def _now(self):
        try:
            return _stamp(self._clock())
        except (ValueError, OverflowError):
            raise ManagerError("Invalid board clock time.") from None

    @staticmethod
    def _get(records, initiative_id):
        record = records.get(_initiative_id(initiative_id))
        if record is None:
            raise ManagerError("Unknown initiative.")
        return record

    def create(self, title, project, request) -> Initiative:
        title = _text(title, "Title", TITLE_LIMIT)
        project = _text(project, "Project")
        request = _text(request, "Request", REQUEST_LIMIT)
        with self._edit() as records:
            if len(records) >= _INITIATIVE_COUNT:
                raise ManagerError("Initiative limit reached.")
            initiative_id = secrets.token_hex(6)
            while initiative_id in records:
                initiative_id = secrets.token_hex(6)
            now = self._now()
            record = Initiative(initiative_id, title, project, request, "scoping",
                                now, now, None, (), (), ())
            records[initiative_id] = record
        return record

    def get(self, initiative_id) -> Initiative:
        return self._get(self._load(), initiative_id)

    def list(self, *, include_closed=False) -> list[Initiative]:
        return sorted((row for row in self._load().values() if include_closed or row.state in OPEN_STATES),
                      key=lambda row: row.updated_at, reverse=True)

    def update(self, initiative_id, *, state=None, doc=None, note=None) -> Initiative:
        return self._update(initiative_id, state=state, doc=doc, note=note)

    def link(self, initiative_id, thread_id, role) -> Initiative:
        return self._update(initiative_id, thread_link=(thread_id, role))

    def _update(self, initiative_id, *, state=None, doc=None, note=None, thread_link=None):
        """Apply field changes and an optional link as one board edit."""
        changes = {}
        if state is not None:
            changes["state"] = _choice(state, STATES, "State")
        if doc is not None:
            changes["doc"] = _text(doc, "Document", DOC_LIMIT)
        if note is not None:
            note = _text(note, "Note", NOTE_LIMIT)
        if thread_link is not None:
            thread_id = _text(thread_link[0], "Thread id")
            role = _choice(thread_link[1], ROLES, "Role")

        with self._edit() as records:
            row = self._get(records, initiative_id)
            now = self._now()
            if note is not None:
                if len(row.notes) >= _NOTE_COUNT:
                    raise ManagerError("Note limit reached.")
                changes["notes"] = row.notes + (Note(note, now),)
            if thread_link is not None:
                links = list(row.threads)
                for index, link in enumerate(links):
                    if link.thread_id == thread_id:
                        links[index] = replace(link, role=role)
                        break
                else:
                    if len(links) >= _THREAD_COUNT:
                        raise ManagerError("Thread limit reached.")
                    links.append(Link(thread_id, role, now))
                changes["threads"] = tuple(links)
            updated = replace(row, updated_at=now, **changes)
            records[row.id] = updated
        return updated

    def ask(self, initiative_id, text, thread_id=None) -> Question:
        text = _text(text, "Question", QUESTION_LIMIT)
        if thread_id is not None:
            thread_id = _text(thread_id, "Thread id")
        with self._edit() as records:
            row = self._get(records, initiative_id)
            if len(row.questions) >= _QUESTION_COUNT:
                raise ManagerError("Question limit reached.")
            now = self._now()
            question = Question(f"q{len(row.questions) + 1}", text, thread_id, now, None, None)
            records[row.id] = replace(row, questions=row.questions + (question,), updated_at=now)
        return question

    def record_answer(self, initiative_id, question_id, text) -> Question:
        question_id = _text(question_id, "Question id")
        text = _text(text, "Answer", ANSWER_LIMIT)
        with self._edit() as records:
            row = self._get(records, initiative_id)
            questions = list(row.questions)
            for index, question in enumerate(questions):
                if question.id == question_id:
                    if question.reply is not None:
                        raise ManagerError("Question already answered.")
                    now = self._now()
                    answered = replace(question, reply=text, answered_at=now)
                    questions[index] = answered
                    records[row.id] = replace(row, questions=tuple(questions), updated_at=now)
                    break
            else:
                raise ManagerError("Unknown question.")
        return answered

    def for_thread(self, thread_id) -> Initiative | None:
        thread_id = _text(thread_id, "Thread id")
        return max((row for row in self._load().values()
                    if any(link.thread_id == thread_id for link in row.threads)),
                   key=lambda row: row.updated_at, default=None)


def default_board() -> Board:
    return Board(config.V3_DIR / "manager" / "initiatives.json")
