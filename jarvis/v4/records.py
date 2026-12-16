"""The timing record for one request, as the connector's `POST /logs/tasks` takes it.

Numbers and fixed words only: nothing here may hold what was said, typed or read.
"""

import base64
from contextlib import contextmanager
from datetime import datetime
import math
import re
import secrets
import time

KINDS = ("chat", "computer", "dictation", "thread")
INPUTS = ("voice", "typed")
SESSIONS = ("warm", "spare", "cold")
OUTCOMES = ("done", "failed", "stopped", "timeout")
DAY_MS = 86_400_000
TOKEN_LIMIT = 100_000_000
# stage -> the record field that holds its summed time
STAGES = {"endpoint": "endpointMs", "stt": "sttMs", "model": "modelMs", "actions": "actionsMs",
          "speech": "speechMs", "approval": "approvalMs"}
_TIMES = ("totalMs", "requestMs", "modelFirstMs", "firstActionMs", "speechFirstMs", "unexplainedMs",
          *STAGES.values())
_COUNTS = ("modelSteps", "inputTokens", "cachedTokens", "outputTokens", "actions")
_ID = re.compile(r"vt_[A-Za-z0-9_-]{22}")
_MODEL = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")


def new_id() -> str:
    return "vt_" + base64.urlsafe_b64encode(secrets.token_bytes(16)).rstrip(b"=").decode()


def problems(record) -> list[str]:
    """The fields that break the contract; empty when the record may be sent."""
    if not isinstance(record, dict):
        return ["record"]
    bad = []
    words = {"kind": KINDS, "input": INPUTS, "session": SESSIONS, "outcome": OUTCOMES}
    for key, value in record.items():
        if key == "id":
            ok = isinstance(value, str) and _ID.fullmatch(value)
        elif key == "startedAt":
            try:
                ok = datetime.fromisoformat(value).tzinfo is not None
            except (TypeError, ValueError):
                ok = False
        elif key == "model":
            ok = isinstance(value, str) and _MODEL.fullmatch(value)
        elif key in words:
            ok = value in words[key]
        elif key in _TIMES or key in _COUNTS:
            limit = DAY_MS if key in _TIMES else TOKEN_LIMIT
            ok = value is None or (type(value) is int and 0 <= value <= limit)
        else:
            ok = False
        if not ok:
            bad.append(str(key))
    bad.extend(key for key in ("id", "startedAt", "model", "totalMs", *words) if record.get(key) is None)
    return sorted(set(bad))


class TaskClock:
    """Collects one request's stages. All times are `time.monotonic()` seconds."""

    def __init__(self, *, model: str, input: str = "typed", clock=time.monotonic, wall=None):
        self.id = new_id()
        self.model, self.input, self.clock = model, input, clock
        self.session = "warm"
        self.started = clock()
        self.started_at = (wall or (lambda: datetime.now().astimezone()))().isoformat(timespec="milliseconds")
        self.model_steps = self.actions = 0
        self.tokens = {"inputTokens": 0, "cachedTokens": 0, "outputTokens": 0}
        self._counted = False
        self._firsts = {}
        self._spans = {stage: [] for stage in STAGES}

    def mark_first(self, what: str, at: float | None = None) -> None:
        """`model`, `action` or `speech`: only the first call counts."""
        self._firsts.setdefault(what, self.clock() if at is None else at)

    def span(self, stage: str, start: float, end: float | None = None) -> None:
        self._spans[stage].append((start, self.clock() if end is None else end))

    @contextmanager
    def stage(self, stage: str):
        row = [self.clock(), math.inf]      # open until it ends: `finish` cuts it to the request
        self._spans[stage].append(row)
        try:
            yield
        finally:
            row[1] = self.clock()

    @contextmanager
    def action(self):
        """One connector tool call leaving v4."""
        self.mark_first("action")
        self.actions += 1
        with self.stage("actions"):
            yield

    def model_step(self, start: float, end: float | None = None) -> None:
        self.model_steps += 1
        self.span("model", start, end)

    def count_tokens(self, *, input: int = 0, cached: int = 0, output: int = 0) -> None:
        self._counted = True
        for key, value in (("inputTokens", input), ("cachedTokens", cached), ("outputTokens", output)):
            self.tokens[key] += value

    def finish(self, *, kind: str, outcome: str, at: float | None = None) -> dict:
        """The record. Spans are cut to the request, so a late or open stage cannot outrun the total."""
        end = self.clock() if at is None else at
        total = max(0.0, end - self.started)
        spans = {stage: [(max(a, self.started), min(b, end)) for a, b in rows if min(b, end) > max(a, self.started)]
                 for stage, rows in self._spans.items()}
        covered, reach = 0.0, self.started
        for a, b in sorted(row for rows in spans.values() for row in rows):
            covered += max(0.0, b - max(a, reach))
            reach = max(reach, b)
        record = {"id": self.id, "startedAt": self.started_at, "kind": kind, "input": self.input,
                  "model": self.model, "session": self.session, "outcome": outcome, "totalMs": _ms(total),
                  "unexplainedMs": _ms(total - covered), "actions": self.actions}
        for stage, rows in spans.items():
            if self._spans[stage]:
                record[STAGES[stage]] = _ms(sum(b - a for a, b in rows))
        for what, key in (("model", "modelFirstMs"), ("action", "firstActionMs"), ("speech", "speechFirstMs")):
            if what in self._firsts:
                record[key] = _ms(self._firsts[what] - self.started)
        if self.model_steps:
            record["modelSteps"] = self.model_steps
        if self._counted:
            record.update({key: min(value, TOKEN_LIMIT) for key, value in self.tokens.items()})
        return record


def _ms(seconds: float) -> int:
    return min(DAY_MS, max(0, math.floor(seconds * 1000 + 0.5)))


def slowest(record: dict) -> str | None:
    """The field with the most time in it, the unexplained part included."""
    times = {key: record.get(key) or 0 for key in (*STAGES.values(), "unexplainedMs")}
    key = max(times, key=times.get)
    return key if times[key] else None
