"""`jarvis heavy`: check the PC's free memory and disk before a heavy job, and take turns when they are short.

State is one folder in /tmp, which clears at restart and is shared by sandboxed agents: a JSON record per job.
A job is alive while its record is flocked, never by pid: sandboxes number their processes themselves.

What changes shared state, and the locks it takes, in order (admission = flock on the folder):
- Turn.__init__   admission, then the new record's own lock (nobody else can hold it).
- Turn.attempt    admission, then the render lock files without waiting. Writes the record; keeps the locks on "go".
- Place.load      caller holds admission. Tries each record's lock and deletes the records nobody holds.
- Place.check, Place.status   admission, then the render lock files without waiting, dropped at once.
- Turn.release    no admission: render locks, then its own record is deleted, then its lock is dropped.
- Turn.note_session   rewrites its own locked record under admission.
- Turn.lend_card  no admission: drops a render lock this job holds, or takes it back without waiting.
- Place._shared   one reading file's lock, never together with admission; a probe program may run under it.
Nothing sleeps, probes Windows or starts a job while it holds admission. Linux memory and space on C: are plain system
calls, so they are read under it, after whatever another job wrote before it freed its turn.
"""

import argparse
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
import fcntl
from glob import glob
import json
from math import isfinite
import os
from pathlib import Path
import re
import secrets
import select
import signal
import stat
import subprocess
import sys
import time

from . import resources, turn_guardian
from .turn_guardian import _end_session, _members, _stat

# What each kind of job needs in GiB: graphics card, Windows memory, Linux memory, space on C:.
KINDS = {
    "render": (True, 1.5, 1, 2),    # works on the card; writes frames and video to the Windows drive
    "build": (False, 1, 4, 2),      # compilers and bundlers fill Linux memory
    "tests": (False, 1, 3, 1),      # one test tree is capped at 3 GiB
    "agents": (False, 1, 4, 1),     # several agents, each with its own small tools
    "light": (False, 0, 0, 0),      # lint and the like: never waits, takes no turn
}
NAMES = {"windows": "Windows memory", "linux": "Linux memory", "disk": "space on C:"}
# Must still be free after the job's need, even when it runs alone. C: is high because a drop of about
# 5.5 GB (5.2 GiB) within 15 minutes has been observed. Its cause isn't established. A job that starts at the limit
# still leaves about 5.8 GiB after its own need and one such drop.
FLOOR = {"windows": 3, "linux": 4, "disk": 11}
# Must be left for a job to start next to another heavy job that uses the same resource.
ROOMY = {"windows": 6, "linux": 6, "disk": 20}
GRAPHICS_FLOOR = 3
WINDOWS_SETTLES_S = 120     # after this the Windows reading itself includes a running job
READING_MAX_AGE_S = 10
POLL_S = 1
SAY_EVERY_S = 50            # with a poll and a slow probe on top, still at least once a minute
STUCK_S = 60                # a waiting job that stopped asking (Ctrl-Z) keeps its place but blocks nobody
GRACE_S = 10
LOCK_WAIT_S = 25
MAX_WAIT_MIN = 60
CHECK_KIND = "build"
EXIT_WAIT = 75
SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
# Render scripts from before this command take lock files of their own with flock(1). Ours takes them all too: the
# files that match, and the paths in a private list (one per line). A listed path below LOCKS_MADE_IN is created when
# missing, because /tmp clears at restart and a script started later must meet our lock.
RENDER_LOCKS = ("/tmp/*-blender.lock", "/mnt/c/*/gpu.lock")
RENDER_LOCK_LIST = Path.home() / ".config" / "jarvis" / "render-locks"
LOCKS_MADE_IN = "/tmp"
_GIB = 1024**3
_ID = re.compile(r"[0-9a-f]{12}")


class HeavyError(RuntimeError):
    """The text is one plain sentence for the person or agent who ran the command."""


class NoTurn(HeavyError):
    """The job may not start now; the text says why."""


@dataclass(frozen=True)
class Readings:
    """Free GiB; None is "could not be read". `outside` says why the render locks can't be had, if so."""
    windows: float | None = None
    linux: float | None = None
    disk: float | None = None
    graphics: float | None = None
    outside: str = ""


@dataclass(frozen=True)
class Job:
    id: str
    label: str
    kind: str
    gpu: bool
    needs: dict
    seq: float = float("inf")
    ancestors: list = field(default_factory=list)
    since: float = 0.0
    pid: int = 0
    started: float = 0.0
    sid: int = 0
    pid_space: str = ""
    # Worked out by whoever reads the record, never saved.
    coming: dict = field(default_factory=dict)
    stuck: bool = False

    @property
    def orphaned(self):
        """Its runner is dead, so the guardian is stopping it. A pid of another sandbox says nothing here."""
        return self.pid_space == os.readlink("/proc/self/ns/pid") and _stat(self.pid) is None

    @property
    def title(self):
        return f'"{self.label}" ({self.kind})' if self.label else f"this {self.kind} job"


@dataclass(frozen=True)
class Verdict:
    go: bool
    reason: str
    held: frozenset = frozenset()


# ------------------------------------------------------------------ the rules

def decide(readings, running, waiting) -> dict[str, Verdict]:
    """Go or wait, with the reason, for every waiting job. Pure: no clock, no files.

    A nested job (started inside a running one) is judged more loosely, because its parent cannot finish without
    it: it never waits for its own ancestors, for a job that is itself waiting on a nested job, or for the queue.
    Without all three, two batches (or a batch and the queue) would wait for each other for ever."""
    verdicts, ahead, running = {}, [], list(running)
    for job in sorted(waiting, key=lambda job: job.seq):
        verdicts[job.id] = verdict = _judge(job, readings, running, waiting, ahead)
        if job.stuck:
            continue
        if verdict.go:
            running.append(replace(job, coming=job.needs))
        else:
            ahead.append((job, verdict.held))
    return verdicts


def _judge(job, readings, running, waiting, ahead):
    own = [other for other in running if other.id in job.ancestors]
    others = running
    uses = {name for name in NAMES if job.needs[name]}
    held, why = set(), []

    def wait(name, text):
        held.add(name)
        why.append(text)

    if job.gpu:     # a nested render uses the outer one's card, but takes turns with the others inside it
        uses.add("gpu")
        holder = next((other for other in running if other.gpu and other.id not in job.ancestors), None)
        if holder:
            wait("gpu", f"waiting for {holder.title}: one render at a time uses the graphics card")
        elif readings.outside:
            wait("gpu", readings.outside)
        elif readings.graphics is None:
            wait("gpu", "couldn't read free graphics memory")
        elif readings.graphics < GRAPHICS_FLOOR:
            wait("gpu", f"only {readings.graphics:.1f} GiB of graphics memory is free; a render needs "
                 f"{GRAPHICS_FLOOR:.1f} GiB")
    if own:     # leaves out its own ancestors and every other job that has a nested one
        parents = {ancestor for other in (*running, *waiting) for ancestor in other.ancestors}
        others = [other for other in running if other.id not in parents]
    for name, title in NAMES.items():
        need, free = job.needs[name], getattr(readings, name)
        if not need:
            continue
        if free is None:
            wait(name, f"couldn't read free {title}")
            continue
        coming = sum(other.coming[name] for other in others)
        left = free - coming - need
        beside = next((other for other in others if other.needs[name]), None)
        if left < FLOOR[name]:
            wait(name, f"only {free:.1f} GiB of {title} is free"
                 + (f", and running jobs may still use {coming:.1f} GiB of it" if coming else "")
                 + f"; this job needs {need:.1f} GiB and {FLOOR[name]:.1f} GiB must stay free")
        elif beside and left < ROOMY[name]:
            wait(name, f"waiting for {beside.title}: running next to it takes {coming + need + ROOMY[name]:.1f} GiB of "
                 f"free {title}, and {free:.1f} GiB is free")
    if not own:
        for earlier, its_held in ahead:
            shared = its_held & uses - held
            if shared:
                names = " and ".join(NAMES.get(name, "the graphics card") for name in sorted(shared))
                why.append(f"behind {earlier.title} in the line for {names}")
                held |= shared
    if why:
        return Verdict(False, "; ".join(why), frozenset(held))
    if not uses:
        return Verdict(True, "light jobs never wait")
    names = [*(NAMES[name] for name in NAMES if name in uses), *(["the graphics card"] if "gpu" in uses else [])]
    listed = " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))
    return Verdict(True, f"there is enough room for {job.title}: {listed}")


# ------------------------------------------------------------------ processes

def _own_memory(sid):
    """GiB of private memory held by a session."""
    total = 0
    for pid in _members(sid):
        with suppress(OSError, ValueError, IndexError):
            line = next((row for row in Path(f"/proc/{pid}/status").read_text().splitlines()
                         if row.startswith("RssAnon:")), "x 0")
            total += int(line.split()[1])
    return total * 1024 / _GIB


def _inside(pid, sid):
    """Whether `pid` belongs to session `sid` or was started by it, however deep."""
    for _ in range(64):
        found = _stat(pid)
        if found is None:
            return False
        if found[1] == sid:
            return True
        pid = found[0]
    return False


def _flock(fd, seconds):
    end = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= end:
                return False
            time.sleep(0.02)


def _drop(fds):
    """Unlock, then close: a forked copy of the descriptor would otherwise keep the lock."""
    for fd in fds:
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ------------------------------------------------------------------ the shared folder

def _amount(value):
    return float(value) if type(value) in (int, float) and isfinite(value) and value >= 0 else None


def _gib(size):
    return None if size is None else size / _GIB


class Place:
    """The state folder, its records and the readings."""

    def __init__(self):
        default = f"/tmp/jarvis-heavy-{os.getuid()}"
        chosen = os.environ.get("JARVIS_HEAVY_DIR") or default
        if not os.path.isabs(chosen):
            raise HeavyError("JARVIS_HEAVY_DIR must be an absolute path.")
        self.root = Path(chosen)
        self.fake = os.environ.get("JARVIS_HEAVY_FAKE") or None
        self.own_folder = os.path.realpath(chosen) != os.path.realpath(default)
        if self.fake and not self.own_folder:
            raise HeavyError("JARVIS_HEAVY_FAKE (test readings) works only with JARVIS_HEAVY_DIR set to a test folder.")
        self.note = "TEST READINGS: " if self.fake else ""

    def open(self):
        try:
            with suppress(FileExistsError):
                os.mkdir(self.root, 0o700)
            info = os.lstat(self.root)
        except OSError as exc:
            raise HeavyError(f"Couldn't open the queue folder {self.root}: {exc.strerror}.") from None
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise HeavyError(f"The queue folder {self.root} is not a private folder of this user.")
        return self

    @contextmanager
    def admission(self):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not _flock(fd, LOCK_WAIT_S):
                raise NoTurn("another process is holding the queue and does not answer")
            yield
        finally:
            _drop([fd])

    def load(self) -> tuple[list[Job], list[Job]]:
        """(running, waiting in order). The caller holds admission."""
        running, waiting = [], []
        for path in self.root.glob("*.job"):
            try:
                fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
            except FileNotFoundError:
                continue        # its owner has just finished
            try:
                if _flock(fd, 0):
                    path.unlink(missing_ok=True)
                    continue
                job = self._parse(path.stem, os.pread(fd, 65536, 0), os.fstat(fd).st_mtime)
            finally:
                os.close(fd)
            (running if job.started else waiting).append(job)
        return sorted(running, key=lambda job: job.started), sorted(waiting, key=lambda job: job.seq)

    @staticmethod
    def _parse(name, raw, asked_at):
        try:
            job = Job(**json.loads(raw))
            if job.id != name or None in [_amount(job.needs[key]) for key in NAMES]:
                raise ValueError
        except (ValueError, TypeError, KeyError, RecursionError):
            # Somebody holds this turn and cannot say what for: count it as using everything.
            needs = {key: max(row[place] for row in KINDS.values()) for place, key in enumerate(NAMES, 1)}
            return Job(name, "a job with an unreadable record", "unknown", True, needs, started=1.0, coming=needs)
        if not job.started:
            return replace(job, stuck=time.time() - asked_at > STUCK_S)
        coming = dict(job.needs)
        if coming["linux"] and job.sid and job.pid_space == os.readlink("/proc/self/ns/pid"):
            coming["linux"] = max(0.0, coming["linux"] - _own_memory(job.sid))
        if time.time() - job.started > WINDOWS_SETTLES_S:
            coming["windows"] = 0
        return replace(job, coming=coming)

    # -- readings

    def readings(self, graphics) -> Readings:
        """What only a program can tell; `now` adds the rest. Not under admission: a probe can take seconds."""
        if self.fake:
            try:
                row = json.loads(Path(self.fake).read_text())
                return Readings(*(_amount(row.get(f"{key}_gib")) for key in ("windows", "linux", "disk", "vram")))
            except (OSError, ValueError, AttributeError):
                return Readings()
        return Readings(windows=self._shared("windows", resources.windows_available_bytes),
                        graphics=self._shared("graphics", resources.graphics_available_bytes) if graphics else None)

    def _shared(self, name, read):
        """One reading for everyone who waits: at most READING_MAX_AGE_S old, probed by one process at a time."""
        fd = os.open(self.root / f"{name}.reading", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            if not _flock(fd, LOCK_WAIT_S):
                return None         # somebody's probe hangs; a second one would hang too
            with suppress(ValueError, TypeError):
                at, value = json.loads(os.pread(fd, 200, 0))
                if 0 <= time.time() - at <= READING_MAX_AGE_S:
                    return _amount(value)
            free = _gib(read())
            os.ftruncate(fd, 0)
            os.pwrite(fd, json.dumps([time.time(), free]).encode(), 0)
            return free
        finally:
            _drop([fd])

    def refuse_impossible(self, job):
        """Raise for a job that would not fit an empty PC: it could only hold up the line. Unknown is no refusal."""
        totals = {}
        if self.fake:
            with suppress(OSError, ValueError, AttributeError):
                row = json.loads(Path(self.fake).read_text())
                totals = {name: _amount(row.get(f"{name}_total_gib")) for name in NAMES}
        else:
            totals = {"linux": _gib(resources.mem_total_bytes()), "disk": _gib(resources.drive_total_bytes())}
            if job.needs["windows"] > KINDS[job.kind][1]:       # a slow program, so only when in doubt
                totals["windows"] = self._shared("windows-total", resources.windows_total_bytes)
        for name, title in NAMES.items():
            need, total = job.needs[name], totals.get(name)
            if need and total is not None and need + FLOOR[name] > total:
                raise HeavyError(f"{self.note}this job can never start here: it needs {need:.1f} GiB of {title} and "
                                 f"{FLOOR[name]:.1f} GiB must stay free, but {'C:' if name == 'disk' else 'the PC'} has "
                                 f"{total:.1f} GiB")

    def _render_locks(self) -> list[tuple[str, bool]]:
        """The render lock files in the order to take them, each with "create it when missing"."""
        if self.own_folder:
            return [(str(self.root / "gpu.lock"), True), (str(self.root / "gpu-2.lock"), False)]
        listed = []
        with suppress(FileNotFoundError):
            listed = [line.strip() for line in RENDER_LOCK_LIST.read_text(encoding="utf-8").splitlines()]
        listed = [os.path.normpath(line) for line in listed if line and not line.startswith("#")]
        if not all(map(os.path.isabs, listed)):
            raise ValueError
        found = [path for pattern in RENDER_LOCKS for path in glob(pattern) if os.path.isfile(path)]
        return [(path, path in listed and path.startswith(f"{LOCKS_MADE_IN}/")) for path in sorted({*found, *listed})]

    def _take_render_locks(self, fds) -> str:
        """Lock them without waiting, adding the descriptors to `fds`. Returns why a render can't start, or ""."""
        try:
            files = self._render_locks()
        except (OSError, ValueError):
            return f"couldn't read the list of render lock files ({RENDER_LOCK_LIST}; one absolute path per line)"
        seen = set()
        try:
            for path, create in files:
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | (os.O_CREAT if create else 0), 0o666)
                except FileNotFoundError:
                    if create:
                        raise
                    continue
                fds.append(fd)
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) not in seen:      # one file under two names would block itself
                    seen.add((info.st_dev, info.st_ino))
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "a render started outside this queue is using the graphics card"
        except (OSError, ValueError) as exc:
            return f"couldn't use the render lock file {path} ({getattr(exc, 'strerror', None) or exc})"
        return ""

    @contextmanager
    def now(self, readings, jobs):
        """Under admission: the readings completed with Linux memory, space on C: and the render locks, and those
        locks' descriptors while the block runs. The block takes the ones it wants to keep out of the list."""
        if not self.fake:
            readings = replace(readings, linux=_gib(resources.mem_available_bytes()),
                               disk=_gib(resources.drive_available_bytes()))
        fds = []
        try:
            if any(job.gpu for job in jobs) and not any(job.gpu and job.started for job in jobs):
                readings = replace(readings, outside=self._take_render_locks(fds))
            yield readings, fds
        finally:
            _drop(fds)

    # -- questions that take no turn

    def _look(self, extra=None):
        readings = self.readings(True)
        with self.admission():
            running, waiting = self.load()
            if extra:
                waiting.append(extra(running))
            # A pretend render, so that the render lock is looked at even when no render waits.
            probe = Job("", "", "render", True, {})
            with self.now(readings, [*running, *waiting, probe]) as (readings, _fds):
                return readings, running, waiting, decide(readings, running, waiting)

    def check(self, job):
        readings, _running, _waiting, verdicts = self._look(lambda running: _nest(job, running))
        return readings, verdicts[job.id]

    def status(self):
        return self._look()


def _nest(job, running):
    """The job with its running ancestors, named by the environment its parent gave it."""
    parent = os.environ.get("JARVIS_HEAVY_JOB", "")
    if not _ID.fullmatch(parent):
        return job
    return replace(job, ancestors=[parent, *next((other.ancestors for other in running if other.id == parent), [])])


def make_job(kind, label, **overrides) -> Job:
    gpu, *needs = KINDS[kind]
    needs = {name: float(need if overrides.get(name) is None else overrides[name]) for name, need in zip(NAMES, needs)}
    label = "".join(c if c.isprintable() else " " for c in label).strip()[:100]
    return Job(secrets.token_hex(6), label, kind, gpu, needs, since=time.time(), pid=os.getpid(),
               pid_space=os.readlink("/proc/self/ns/pid"))


# ------------------------------------------------------------------ a turn

class Turn:
    """One job's place in the queue, from joining to `release`."""

    def __init__(self, place, job):
        self.place, self.card = place.open(), []
        self.path = place.root / f"{job.id}.job"
        with place.admission():
            running, waiting = place.load()
            last = max((other.seq for other in (*running, *waiting) if isfinite(other.seq)), default=0)
            self.job = replace(_nest(job, running), seq=last + 1)
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._write()

    def _write(self):
        # In place, because the lock is on this file. One short write, so a reader never meets half a record.
        row = {key: value for key, value in asdict(self.job).items() if key not in ("coming", "stuck")}
        os.pwrite(self.fd, json.dumps(row, ensure_ascii=False).encode().ljust(2048), 0)

    def attempt(self) -> Verdict:
        place = self.place
        try:
            readings = place.readings(self.job.gpu or self._render_in_line())
            with place.admission():
                running, waiting = place.load()
                if self.job.id not in [other.id for other in waiting]:
                    raise HeavyError("This job's record was removed from the queue folder, so it lost its place.")
                with place.now(readings, [*running, *waiting]) as (readings, fds):
                    verdict = decide(readings, running, waiting)[self.job.id]
                    if verdict.go:
                        self.job = replace(self.job, started=time.time())
                        if self.job.gpu:
                            self.card, fds[:] = list(fds), []
                    self._write()       # also when waiting: its time says this job still asks
                    return verdict
        except NoTurn as exc:
            return Verdict(False, str(exc))

    def _render_in_line(self):
        """A hint only, read without the lock: is free graphics memory worth reading for somebody else's sake?"""
        for path in self.place.root.glob("*.job"):
            with suppress(OSError, ValueError, AttributeError):
                if json.loads(path.read_bytes()).get("gpu"):
                    return True
        return False

    def wait(self, deadline, say, stopped=lambda: False) -> str | None:
        """None when it is this job's turn (or `stopped`), else why not. The first attempt always counts; no other
        begins after `deadline` (monotonic)."""
        told, told_at = None, 0.0
        while True:
            verdict = self.attempt()
            now = time.monotonic()
            if verdict.go or stopped():
                return None
            if now >= deadline:
                return verdict.reason
            shape = re.sub(r"\d+\.\d", "", verdict.reason)
            if shape != told or now - told_at >= SAY_EVERY_S:
                say(f"WAIT: {verdict.reason}")
                told, told_at = shape, now
            time.sleep(min(POLL_S, deadline - now))
            if time.monotonic() >= deadline:
                return verdict.reason

    def note_session(self, sid):
        """Record the job's session, so that others can see how much of its memory need it has taken."""
        self.job = replace(self.job, sid=sid)
        with suppress(NoTurn), self.place.admission():
            self._write()

    def lend_card(self, sid):
        """Give the render lock to a script of this job that waits for it, and take it back once it is free.

        Scripts written before this queue take the lock themselves, so such a script inside our render would wait
        for us while we wait for it. The queue still counts this job as the one using the card."""
        if not self.card:
            return
        with suppress(OSError):
            rows = [row.split() for row in Path("/proc/locks").read_text().splitlines()]
            wanted = {row[6].rpartition(":")[2] for row in rows
                      if len(row) > 6 and row[1:3] == ["->", "FLOCK"] and _inside(int(row[5]), sid)}
            for fd in self.card:
                lend = str(os.fstat(fd).st_ino) in wanted
                with suppress(BlockingIOError):     # the script has it still, or a render from outside
                    fcntl.flock(fd, fcntl.LOCK_UN if lend else fcntl.LOCK_EX | fcntl.LOCK_NB)

    def release(self):
        if self.fd is None:
            return
        _drop(self.card)
        self.path.unlink(missing_ok=True)
        _drop([self.fd])
        self.card, self.fd = [], None


@contextmanager
def turn(kind, label, *, max_wait_s=0, say=lambda text: None):
    """Hold a turn while the block runs, for work inside this process. Raises NoTurn with the reason."""
    deadline = time.monotonic() + max_wait_s
    mine = Turn(Place(), make_job(kind, label))
    try:
        if why := mine.wait(deadline, say):
            raise NoTurn(why)
        yield
    finally:
        mine.release()


# ------------------------------------------------------------------ running a command

def _start_guardian(keep):
    """(the guardian process, the pipe that tells it about the job), once it is watching (`turn_guardian`).

    It shares the runner's locks (`keep`), so the turn stays taken until it exits."""
    pipe, tell = os.pipe()
    answer, reply = os.pipe()
    guardian, said = None, b""
    with suppress(OSError), open(turn_guardian.__file__, "rb") as script:
        guardian = subprocess.Popen(["turn-guardian", "-I", "-S", "-", str(pipe), str(reply), str(GRACE_S)],
                                    executable=sys.executable, stdin=script, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, cwd="/", start_new_session=True,
                                    pass_fds=(pipe, reply, *keep))
    os.close(pipe)
    os.close(reply)
    if guardian and select.select([answer], [], [], LOCK_WAIT_S)[0]:
        said = os.read(answer, 16)      # nothing: it has already ended
    os.close(answer)
    if said:
        return guardian, tell
    os.close(tell)
    if guardian:
        guardian.kill()
        guardian.wait()
    raise HeavyError("the process that guards the turn could not be started, so the command was not started")


def _supervise(mine, command, caught):
    """Run the command in its own session while holding the turn. Returns its exit status."""
    guardian, tell = _start_guardian([mine.fd, *mine.card])
    over = False
    try:
        if caught:
            over = True
            return 128 + caught[0]
        _say(mine.place, f"GO: started {mine.job.title}.")
        try:
            # The child reports its own session before it becomes the command, so there is no moment in which the
            # command runs and the guardian doesn't know it. Our descriptors close by themselves on exec.
            child = subprocess.Popen(command, start_new_session=True, close_fds=False,
                                     env={**os.environ, "JARVIS_HEAVY_JOB": mine.job.id},
                                     preexec_fn=lambda: os.write(tell, b"%d\n" % os.getpid()))
        except (OSError, subprocess.SubprocessError) as exc:
            over = True
            _say(mine.place, f"couldn't start {command[0]}: {getattr(exc, 'strerror', None) or exc}")
            return 127 if isinstance(exc, FileNotFoundError) else 126
        mine.note_session(child.pid)
        while True:
            with suppress(subprocess.TimeoutExpired):
                code = child.wait(timeout=0.5)
                if code < 0:        # killed: what it started is not wanted any more, and would go on without a turn
                    _end_session(child.pid, signal.SIGTERM, GRACE_S)
                over = True
                return code if code >= 0 else 128 - code
            if caught:
                _end_session(child.pid, caught[0], GRACE_S)
                child.wait()
                over = True
                return 128 + caught[0]
            mine.lend_card(child.pid)
    finally:
        if over:
            mine.release()      # before "done": a process the command left behind must not keep the turn
            with suppress(OSError):
                os.write(tell, b"done\n")
        os.close(tell)
        guardian.wait()


def _say(place, text):
    with suppress(OSError, ValueError):
        print(f"jarvis heavy: {place.note}{text}", file=sys.stderr, flush=True)


def _run(place, args):
    deadline = time.monotonic() + args.max_wait * 60
    command = args.words[1:] if args.words[:1] == ["--"] else args.words
    if not command:
        raise HeavyError("Name the command to run after --.")
    job = make_job(args.kind, args.label or os.path.basename(command[0]), **_overrides(args))
    if not job.gpu and not any(job.needs.values()):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)       # Python ignores it, and exec would pass that on
        try:
            os.execvp(command[0], command)
        except OSError as exc:
            _say(place, f"couldn't start {command[0]}: {exc.strerror}")
            return 127 if isinstance(exc, FileNotFoundError) else 126
    caught = []
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)           # ignored, it would hide the command's exit status
    for number in SIGNALS:
        if signal.getsignal(number) != signal.SIG_IGN:      # nohup's choice stands
            signal.signal(number, lambda signum, _frame: caught.append(signum))
    place.open().refuse_impossible(job)
    mine = Turn(place, job)
    try:
        why = mine.wait(deadline, lambda text: _say(place, text), lambda: bool(caught))
        if caught:
            return 128 + caught[0]
        if why:
            _say(place, f"WAIT: {why}. Not started" + (f" after waiting {args.max_wait:g} minutes." if args.max_wait
                                                       else "."))
            return EXIT_WAIT
        return _supervise(mine, command, caught)
    finally:
        mine.release()


# ------------------------------------------------------------------ the command line

def _reading_lines(readings, needs=None):
    rows = [(name, title, getattr(readings, name), FLOOR[name]) for name, title in NAMES.items()]
    for name, title, free, floor in [*rows, ("gpu", "graphics memory", readings.graphics, GRAPHICS_FLOOR)]:
        if needs is not None and not needs.get(name):
            continue
        limits = [f"this job needs {needs[name]:.1f}"] if needs and name in NAMES else []
        limits += ([f"{floor:.1f} must stay free", f"{ROOMY[name]:.1f} next to another heavy job"] if name in NAMES
                   else [f"a render needs {floor:.1f}"])
        shown = "couldn't be read" if free is None else f"{free:.1f} GiB free"
        yield f"  {title.rstrip(':')}: {shown} ({', '.join(limits)})"


def _as_json(place, readings):
    return {"readings_gib": {name: getattr(readings, name) for name in (*NAMES, "graphics")},
            "limits_gib": {"must_stay_free": {**FLOOR, "graphics": GRAPHICS_FLOOR}, "next_to_another_job": ROOMY},
            "test_readings": bool(place.fake)}


def _check(place, args):
    job = make_job(args.kind, args.label or "", **_overrides(args))
    if not job.gpu and not any(job.needs.values()):
        readings, verdict = Readings(), Verdict(True, "light jobs never wait")
    else:
        place.open().refuse_impossible(job)
        try:
            readings, verdict = place.check(job)
        except NoTurn as exc:
            readings, verdict = Readings(), Verdict(False, str(exc))
    if args.json:
        print(json.dumps({"go": verdict.go, "reason": verdict.reason, "kind": job.kind,
                          "needs_gib": job.needs, "needs_graphics_card": job.gpu, **_as_json(place, readings)}))
    else:
        print(f"{'GO' if verdict.go else 'WAIT'}: {place.note}{verdict.reason}")
        for line in _reading_lines(readings, {**job.needs, "gpu": job.gpu}):
            print(line)
    return 0 if verdict.go else EXIT_WAIT


def _status(place, args):
    readings, running, waiting, verdicts = place.open().status()
    now = time.time()

    def since(at):
        return f"{time.strftime('%H:%M', time.localtime(at))} ({max(0, int(now - at)) // 60} min)"

    def holds(job):
        return [*(["the graphics card"] if job.gpu else []),
                *(f"{job.needs[name]:.1f} GiB {title}" for name, title in NAMES.items() if job.needs[name])]

    def why(job):
        return "stopped asking for its turn, others may pass" if job.stuck else (
            "about to start" if verdicts[job.id].go else verdicts[job.id].reason)

    if args.json:
        print(json.dumps({
            **_as_json(place, readings), "outside_render": readings.outside or None,
            "running": [{"id": job.id, "label": job.label, "kind": job.kind, "runner_pid": job.pid,
                         "being_stopped": job.orphaned, "since": job.started, "holds": holds(job)} for job in running],
            "waiting": [{"id": job.id, "label": job.label, "kind": job.kind, "runner_pid": job.pid,
                         "since": job.since, "why": why(job)} for job in waiting]}))
        return 0
    print(f"{place.note}Free now, in GiB:", *_reading_lines(readings), sep="\n")
    print("Running:" if running else "Running: nothing.")
    for job in running:
        print(f"  {job.title}, runner pid {job.pid}{' is dead: the job is being stopped' if job.orphaned else ''}, "
              f"since {since(job.started)}, holds {', '.join(holds(job))}")
    if readings.outside:
        print(f"  {readings.outside}")
    print("Waiting, in order:" if waiting else "Waiting: nothing.")
    for number, job in enumerate(waiting, 1):
        print(f"  {number}. {job.title}, since {since(job.since)}: {why(job)}")
    return 0


def _overrides(args):
    return {"windows": args.windows_gib, "linux": args.linux_gib, "disk": args.disk_gib}


def _number(text):
    value = None
    with suppress(ValueError):
        value = _amount(float(text))
    if value is None:
        raise argparse.ArgumentTypeError(f"must be a number, 0 or more, not '{text}'")
    return value


def _facts():
    """The end of --help, from the tables the rules use."""
    def row(first, cells):
        wide = (f"{cell:<{len(title) + 2}}" for cell, title in zip(cells, NAMES.values()))
        return f"  {first:<34}{''.join(wide)}".rstrip()

    yield row("Needs in GiB", NAMES.values())
    for kind, (gpu, *needs) in KINDS.items():
        if gpu or any(needs):
            yield row(kind + (" (and the graphics card)" if gpu else ""), needs)
        else:
            yield f"  {kind:<34}no check, no turn: starts at once"
    yield row("Must stay free after that", FLOOR.values())
    yield row("Left to start next to another job", ROOMY.values())
    yield f"""\
What is left next to another job comes on top of what both jobs need.
Kinds: build is a big build, tests a full test sweep, agents a batch of several agents,
light a lint or a single test file. Renders run one at a time and also need {GRAPHICS_FLOOR} GiB of
free graphics memory. --windows-gib, --linux-gib and --disk-gib replace a kind's needs.
`check` assumes --kind {CHECK_KIND}. `run` waits up to {MAX_WAIT_MIN} minutes (--max-wait). A job that asks
for more than is free now keeps its place in the line on purpose: small jobs would starve it.
`heavy run` inside a job takes a turn of its own, and never waits for the job it is in.
A stopped or killed job gets {GRACE_S} seconds to end before it is killed for good.
Exit status: 0 go, or CMD's own (128+n: signal n). {EXIT_WAIT} wait, or no turn in time: CMD was
not started. 2 refused: bad options, or a job that can never fit this PC. 126 or 127:
CMD could not be started."""


def command(args) -> int:
    try:
        return {"check": _check, "run": _run, "status": _status}[args.action](Place(), args)
    except (HeavyError, OSError) as exc:
        print(f"jarvis heavy: {exc}", file=sys.stderr)
        return 2


def add_commands(sub):
    facts = {"epilog": "\n".join(_facts()), "formatter_class": argparse.RawDescriptionHelpFormatter}
    heavy = sub.add_parser("heavy", help="check free memory and disk before a heavy job, and take turns", **facts)
    heavy.set_defaults(func=command)
    actions = heavy.add_subparsers(dest="action", required=True)
    # No abbreviated options: the permission rules read this command line too (`rules._HEAVY_RUN`).
    check = actions.add_parser("check", help="say go or wait, without taking a turn", allow_abbrev=False, **facts)
    run = actions.add_parser("run", help="wait for a turn, then run a command", allow_abbrev=False, **facts)
    status = actions.add_parser("status", help="show what is running, what is waiting and why", allow_abbrev=False)
    check.add_argument("--kind", choices=KINDS, default=CHECK_KIND)
    run.add_argument("--kind", choices=KINDS, required=True)
    for parser in (check, run):
        parser.add_argument("--label", help="a name others will see")
        for name, title in NAMES.items():
            parser.add_argument(f"--{name}-gib", type=_number, metavar="GiB", help=f"{title} this job needs")
    run.add_argument("--max-wait", type=_number, default=MAX_WAIT_MIN, metavar="MINUTES",
                     help="give up after this long, joining the line included; 0 means don't wait")
    run.add_argument("words", nargs=argparse.REMAINDER, metavar="-- CMD ARGS")
    for parser in (check, status):
        parser.add_argument("--json", action="store_true")


def main(argv) -> int:
    parser = argparse.ArgumentParser(prog="jarvis")
    add_commands(parser.add_subparsers(dest="group", required=True))
    return command(parser.parse_args(argv))
