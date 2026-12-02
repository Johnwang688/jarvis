"""Memory-only grants for driving Windows, with a private action log."""

import base64
import fcntl
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hmac
import json
import os
from pathlib import Path
import secrets
import stat
import threading
import time

from jarvis import config, untrusted
from jarvis.desktop import DesktopError
from windows.desktopguard import FOCUS_TEXT_ERROR, KEY_NAMES, POINT_OUTSIDE_CONTROL, valid_focus_text
from ._paths import open_directory


class ComputerError(Exception):
    """A reason safe to show the driver."""


_REPLACED = "A newer screenshot or window list replaced the one this action used. Look again."
_PROBE_SETTLE_SECONDS = 0.3
_PROBE_SETTLE_PAUSE = 0.05
_PROBE_SETTLE_READS = 4
_probe_settle_sleep = time.sleep


def _log_state(reason: str) -> str:
    return "refused" if reason.startswith("Refused:") else "failed"


def _log_text(text: str, *private: str) -> str:
    # Match codes even if the bridge echoes them with invisible characters.
    for value in private:
        if value:
            visible = untrusted.strip_invisible(text)
            if value in visible:
                text = visible.replace(value, "[redacted]")
    return text[:200]


def _control_label(control):
    name, role = (control.get("name"), control.get("role")) if isinstance(control, dict) else (None, None)
    if not isinstance(name, str) or not isinstance(role, str) or not role:
        raise ComputerError("The desktop bridge returned an invalid control.")
    return {"name": name, "role": role}


class ComputerActionLog:
    def __init__(self, data_dir: Path):
        self._data_dir = data_dir
        self._lock = threading.Lock()

    def __call__(self, record: dict) -> None:
        line = (json.dumps(record) + "\n").encode("ascii")
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        with self._lock, open_directory(self._data_dir) as parent:
            fd = os.open("computer_actions.jsonl", flags, 0o600, dir_fd=parent)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or info.st_nlink != 1):
                    raise OSError("The desktop action log must be a private regular file.")
                # One writer at a time across processes too, so taking a fragment back cannot
                # remove another writer's line.
                fcntl.flock(fd, fcntl.LOCK_EX)
                size = os.fstat(fd).st_size
                if os.write(fd, line) != len(line):
                    # Take the fragment back, or the next record would be glued to it.
                    os.ftruncate(fd, size)
                    raise OSError("Incomplete desktop action log write.")
            finally:
                os.close(fd)


@dataclass(frozen=True)
class _Window:
    id: str
    app: str
    title: str


@dataclass(frozen=True)
class _Screenshot:
    window: _Window
    width: int
    height: int
    id: str


@dataclass(eq=False, repr=False)
class _Grant:
    code: str
    scope: str
    screenshot: _Screenshot | None = None
    # A caller that carries its screenshot's id (the voice brain) keeps its own latest one, so it
    # and the command-line driver never aim with each other's picture.
    private: _Screenshot | None = None
    windows: tuple[_Window, ...] | None = None


def _new_grant() -> _Grant:
    return _Grant(secrets.token_urlsafe(32), "computer-" + secrets.token_hex(16))


class ComputerDrive:
    def __init__(self, desktop, *, enabled=config.desktop_drive, log=None):
        self._desktop = desktop
        self._enabled = enabled
        self._log = log
        self._lock = threading.Lock()
        self._grant = None

    def _check_enabled(self) -> bool:
        """Read the switch and revoke any grant when off, with the lock held."""
        enabled = bool(self._enabled())
        if not enabled:
            self._grant = None
        return enabled

    @contextmanager
    def _no_send(self):
        """Hold off the bridge session's sends, so that after stop() returns nothing new goes out.

        A send that is stuck must not hold up the owner's stop: after two seconds the bridge
        connection is closed instead, so the stuck bytes never arrive, and the grant is revoked.
        """
        gate = getattr(self._desktop, "send_gate", None)
        held = gate is not None and gate.acquire(timeout=2)
        try:
            yield
        finally:
            if held:
                gate.release()
            elif gate is not None:
                self._desktop.drop_bridge()

    def start(self) -> str:
        with self._no_send(), self._lock:
            if not self._check_enabled():
                raise ComputerError("Desktop driving is switched off.")
            self._grant = _new_grant()
            return self._grant.code

    def ensure_started(self) -> bool:
        # No existing grant is replaced, so there is no in-flight send to revoke.
        with self._lock:
            if not self._check_enabled():
                raise ComputerError("Desktop driving is switched off.")
            if self._grant is not None:
                return False
            self._grant = _new_grant()
            return True

    def thread_code(self) -> str:
        with self._lock:
            if not self._check_enabled() or self._grant is None:
                raise ComputerError("Desktop driving is off.")
            return self._grant.code

    def stop(self, reason: str = "") -> bool:
        with self._no_send(), self._lock:
            active = self._check_enabled() and self._grant is not None
            self._grant = None
            return active

    def status(self) -> dict:
        with self._lock:
            enabled = self._check_enabled()
            driving = self._grant is not None
        return {"enabled": enabled, "driving": driving, "bridge": bool(self._desktop.connected)}

    def _current(self, grant: _Grant) -> bool:
        with self._lock:
            return self._current_locked(grant)

    def _current_locked(self, grant: _Grant) -> bool:
        return self._check_enabled() and self._grant is grant

    def _grant_for_code(self, code) -> _Grant:
        """Authenticate the code with the lock held."""
        if not self._check_enabled():
            raise ComputerError("Desktop driving is switched off.")
        grant = self._grant
        if (grant is None or not isinstance(code, str) or not code.isascii()
                or not hmac.compare_digest(code, grant.code)):
            raise ComputerError("The desktop driving code is invalid or expired.")
        return grant

    def _request(self, grant: _Grant, op: str, *, input_op=False, still=None, wanted=None, **fields):
        """One bridge call. `still()` says whether the screenshot or list an action was aimed with is the latest."""
        def unwanted():
            if not self._current(grant):
                return "The desktop driving grant ended."
            if wanted is not None and not wanted():
                return "The chat turn is stopping."
            if still is not None and not still():
                return _REPLACED
            return None

        if (reason := unwanted()) is not None:
            raise ComputerError(reason)
        try:
            result = self._desktop.request(op, timeout=30, require_pair=True, scope=grant.scope,
                                           hud_sensitive=None, current=lambda: unwanted() is None, **fields)
        except DesktopError as exc:
            # The session's own wording for a call that is no longer wanted is about chats.
            raise ComputerError(unwanted() or str(exc)) from None
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
            raise ComputerError("The desktop bridge returned an invalid reply.") from None
        # Once input was sent, keep its outcome even if the grant has ended.
        if not input_op and not self._current(grant):
            raise ComputerError("The desktop driving grant ended.")
        return result

    def record_failure(self, op: str, reason: str, *, stage: str, code="", shot="",
                       window: _Window | None = None, x=None, y=None, amount=None, n=None) -> None:
        """Record a failure before input starts, without replacing the caller's reason."""
        if self._log is None:
            return
        try:
            private = (code, shot, window.id if window else "")
            record = {"id": secrets.token_hex(16), "state": _log_state(reason),
                      "at": datetime.now(timezone.utc).isoformat(), "op": op, "stage": stage,
                      "detail": _log_text(reason, *private)}
            if window is not None:
                record.update(app=_log_text(window.app, *private), title=_log_text(window.title, *private))
            for key, value in (("x", x), ("y", y), ("amount", amount), ("n", n)):
                if type(value) is int:
                    try:
                        str(value)  # JSON uses the same decimal conversion limit.
                    except ValueError:
                        continue
                    record[key] = value
            self._log(record)
        except Exception:
            # No input is going out. Preserve the original failure even if the log is broken.
            pass

    @contextmanager
    def _record_failure(self, op, **record):
        record.setdefault("stage", "check")
        try:
            yield record
        except ComputerError as exc:
            self.record_failure(op, str(exc), **record)
            raise

    def screenshot(self, code, *, wanted=None, private=False) -> dict:
        with self._record_failure("screenshot") as audit:
            slot = "private" if private else "screenshot"
            with self._lock:
                grant = self._grant_for_code(code)
                setattr(grant, slot, None)

            audit.update(code=grant.code, stage="bridge")
            rows = self._window_rows(grant, wanted=wanted)
            front = [row for row in rows if row.get("front") is True
                     and row.get("access") in ("drivable", "see_only")
                     and isinstance(row.get("window"), str) and row["window"]]
            audit["stage"] = "check"
            if len(front) != 1:
                raise ComputerError("There is no single front window available to capture.")

            window = front[0]
            app, title = window.get("app"), window.get("title")
            app = app if isinstance(app, str) else ""
            title = title if isinstance(title, str) else ""
            target = _Window(window["window"], app, title)
            audit.update(stage="bridge", window=target)
            shot = self._request(grant, "window_screenshot", window=target.id, front=True, wanted=wanted)
            if not isinstance(shot, dict):
                raise ComputerError("The desktop bridge returned an invalid screenshot.")
            image, size = shot.get("image_b64"), shot.get("size")
            if (not isinstance(image, str) or not image or not isinstance(size, list)
                    or len(size) != 2 or any(type(side) is not int or side < 1 for side in size)):
                raise ComputerError("The desktop bridge returned an invalid screenshot.")
            try:
                base64.b64decode(image, validate=True)
            except ValueError:
                raise ComputerError("The desktop bridge returned an invalid screenshot.") from None
            audit["stage"] = "check"
            shot_id = secrets.token_hex(8)
            with self._lock:
                self._require_current_locked(grant)
                setattr(grant, slot, _Screenshot(_Window(target.id, app[:200], title[:200]), *size, shot_id))
            return {"image_b64": image, "size": size, "shot": shot_id,
                    "app": app, "title": title}

    def _require_current_locked(self, grant: _Grant) -> None:
        if not self._current_locked(grant):
            raise ComputerError("The desktop driving grant ended.")

    def _window_rows(self, grant: _Grant, *, wanted) -> list[dict]:
        result = self._request(grant, "windows", wanted=wanted)
        rows = result.get("windows") if isinstance(result, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ComputerError("The desktop bridge returned an invalid window list.")
        return rows

    def windows(self, code, *, wanted=None) -> list[dict]:
        with self._record_failure("windows") as audit:
            with self._lock:
                grant = self._grant_for_code(code)
                grant.windows = None
            audit.update(code=grant.code, stage="bridge")
            rows = self._window_rows(grant, wanted=wanted)
            windows, listed, ids = [], [], set()
            for n, row in enumerate(rows, 1):
                window, access = row.get("window"), row.get("access")
                if (not isinstance(window, str) or not window or window in ids
                        or access not in ("drivable", "see_only")):
                    raise ComputerError("The desktop bridge returned an invalid window list.")
                ids.add(window)
                app, title = row.get("app"), row.get("title")
                app = app[:200] if isinstance(app, str) else ""
                title = title[:200] if isinstance(title, str) else ""
                windows.append(_Window(window, app, title))
                listed.append({"n": n, "app": app, "title": title, "front": row.get("front") is True,
                               "access": access})
            audit["stage"] = "check"
            with self._lock:
                self._require_current_locked(grant)
                grant.windows = tuple(windows)
            return listed

    def click(self, code, x, y, *, shot=None, wanted=None) -> dict:
        return self._mouse(code, "click", x, y, shot=shot, wanted=wanted)

    def scroll(self, code, x, y, amount, *, shot=None, wanted=None) -> dict:
        return self._mouse(code, "scroll", x, y, amount, shot=shot, wanted=wanted)

    def type(self, code, text, *, enter=False, wanted=None, shot=None) -> dict:
        return self._keyboard(code, "type", {"text": text, "enter": enter}, shot=shot, wanted=wanted)

    def key(self, code, keys, *, wanted=None, shot=None) -> dict:
        return self._keyboard(code, "key", {"keys": keys}, shot=shot, wanted=wanted)

    def _keyboard(self, code, op, fields, *, shot, wanted) -> dict:
        with self._record_failure(op) as audit:
            slot = "screenshot" if shot is None else "private"
            with self._lock:
                grant = self._grant_for_code(code)
                latest = getattr(grant, slot)
            audit["code"] = grant.code
            if shot is not None and (latest is None or shot != latest.id):
                raise ComputerError(_REPLACED)
            if latest is None:
                raise ComputerError("Take a screenshot before sending keyboard input.")
            window = latest.window
            audit["shot"] = latest.id
            self._require_log()

            def still():
                return self._latest(grant, slot, latest)

            if op == "type":
                text = fields["text"]
                if not valid_focus_text(text):
                    raise ComputerError(f"Refused: {FOCUS_TEXT_ERROR}")
                if type(fields["enter"]) is not bool:
                    raise ComputerError("Refused: Use a boolean Enter flag.")
                record = {"length": len(text), "enter": fields["enter"]}
            else:
                keys = fields["keys"]
                if (not isinstance(keys, list) or not 1 <= len(keys) <= 12
                        or any(not isinstance(key, str) or not key.isascii()
                               or key.strip().lower() not in KEY_NAMES for key in keys)):
                    raise ComputerError("Refused: Supply one supported key name and any modifiers as a list.")
                record = {"keys": [key.strip().lower() for key in keys]}
                audit.update(window=window, stage="probe")
                probe = self._request(grant, "window_probe", window=window.id, focus=True,
                                      still=still, wanted=wanted)
                name, role = (probe.get("name"), probe.get("role")) if isinstance(probe, dict) else (None, None)
                if not isinstance(name, str) or not isinstance(role, str) or not role:
                    raise ComputerError("The desktop bridge returned an invalid control.")
                fields = {**record, "expect": {"name": name, "role": role}}
        self._act(grant, op, window, record, fields, still=still, wanted=wanted, audit=audit)
        return record

    def _settled_probe(self, grant, window, point, *, still, wanted):
        """Probe the point. Bounds can lag for a moment after a scroll, so that one refusal is retried.

        The bridge waits for the control to settle before it acts and reports what it acted on, so one
        accepted probe is enough here: it decides the refusals before anything is logged as started.
        """
        deadline = time.monotonic() + _PROBE_SETTLE_SECONDS
        for attempt in range(_PROBE_SETTLE_READS):
            try:
                reply = self._request(grant, "window_probe", window=window.id, popups=True,
                                      still=still, wanted=wanted, **point)
            except ComputerError as exc:
                if (str(exc) != f"Refused: {POINT_OUTSIDE_CONTROL}"
                        or attempt + 1 == _PROBE_SETTLE_READS
                        or deadline - time.monotonic() <= _PROBE_SETTLE_PAUSE):
                    raise
            else:
                return _control_label(reply)
            _probe_settle_sleep(_PROBE_SETTLE_PAUSE)

    def _mouse(self, code, op: str, x, y, amount=None, *, shot, wanted) -> dict:
        with self._record_failure(op, x=x, y=y, amount=amount) as audit:
            slot = "screenshot" if shot is None else "private"
            with self._lock:
                grant = self._grant_for_code(code)
                latest = getattr(grant, slot)
            audit["code"] = grant.code
            if shot is not None and (latest is None or shot != latest.id):
                raise ComputerError(_REPLACED)
            if latest is None:
                raise ComputerError("Take a screenshot before using coordinates.")
            window = latest.window
            audit.update(window=window, shot=latest.id)
            if type(x) is not int or type(y) is not int or not (0 <= x < latest.width and 0 <= y < latest.height):
                raise ComputerError("Use whole-number coordinates inside the latest screenshot.")
            extra = {}
            if op == "scroll":
                if type(amount) is not int or not 1 <= abs(amount) <= 100:
                    raise ComputerError("Use a signed scroll amount of 1 to 100 wheel notches.")
                extra["amount"] = amount
            self._require_log()
            point = {"x": x, "y": y}

            def still():
                return self._latest(grant, slot, latest)

            audit["stage"] = "probe"
            control = self._settled_probe(grant, window, point,
                                          still=still if shot is not None else None, wanted=wanted)
        # A bridge started before the settle rule ignores "settle" and checks "expect" as it always
        # did, so the probed control still goes along. The current bridge ignores it.
        acted = self._act(grant, op, window, {**point, "control": dict(control), **extra},
                          {**point, "expect": dict(control), "settle": True, "popups": True, **extra},
                          still=still, wanted=wanted, audit=audit) or control
        # A label read off the screen can show this grant's own codes; the log already blanks them.
        private = (grant.code, latest.id, window.id)
        return {"control": {key: _log_text(value, *private) for key, value in acted.items()},
                "app": window.app, "title": window.title, **extra}

    def front(self, code, n, *, wanted=None) -> dict:
        with self._record_failure("front", n=n) as audit:
            with self._lock:
                grant = self._grant_for_code(code)
                windows = grant.windows
            audit["code"] = grant.code
            if windows is None:
                raise ComputerError("List windows before selecting one.")
            if type(n) is not int or not 1 <= n <= len(windows):
                raise ComputerError("Use a window number from the latest list.")
            window = windows[n - 1]
            audit["window"] = window
            self._require_log()
        self._act(grant, "front", window, {}, {}, still=lambda: self._latest(grant, "windows", windows),
                  wanted=wanted, audit=audit)
        return {"app": window.app, "title": window.title}

    def _require_log(self) -> None:
        if self._log is None:
            raise ComputerError("The desktop action log is unavailable.")

    def _latest(self, grant: _Grant, kind: str, value) -> bool:
        with self._lock:
            return getattr(grant, kind) is value

    def _act(self, grant: _Grant, op: str, window: _Window, record: dict, fields: dict, *,
             still, wanted, audit: dict) -> dict | None:
        private = (grant.code, audit.get("shot", ""), window.id)
        with self._record_failure(op, **audit) as before_start:
            before_start["stage"] = "check"
            if not self._current(grant):
                raise ComputerError("The desktop driving grant ended.")
            id_ = secrets.token_hex(16)
            before_start["stage"] = "log"
            if "control" in record:
                record["control"] = {key: _log_text(value, *private) for key, value in record["control"].items()}
            # Window titles and diagnostics can contain text from a previous typing call.
            label = ({} if op == "type" else
                     {"app": _log_text(window.app, *private), "title": _log_text(window.title, *private)})
            try:
                self._log({"id": id_, "state": "start", "at": datetime.now(timezone.utc).isoformat(),
                           "op": op, **label, **record})
            except OSError:
                raise ComputerError("Could not write the desktop action log.") from None
        state, detail = "failed", ""
        acted, outcome = None, {}
        try:
            bridge_op = "window_type_focus" if op == "type" else f"window_{op}"
            result = self._request(grant, bridge_op, input_op=True, still=still, wanted=wanted,
                                   window=window.id, **fields)
            if op in ("click", "scroll"):
                # The input has happened. A reply without the control (an older bridge) is not a failure.
                try:
                    acted = _control_label(result.get("control") if isinstance(result, dict) else None)
                except ComputerError:
                    acted = None
                else:
                    outcome["acted"] = {key: _log_text(value, *private) for key, value in acted.items()}
            if op == "front":
                with self._lock:
                    if self._grant is grant:
                        grant.screenshot = grant.private = None
        except ComputerError as exc:
            detail = str(exc)
            state = _log_state(detail)
            if op == "type":
                detail = "The desktop typing operation did not complete."
            if op in ("type", "key"):
                # Some input may have landed. Retrying from the old picture could type it twice.
                with self._lock:
                    if self._grant is grant:
                        grant.screenshot = grant.private = None
            raise
        else:
            state = "done"
        finally:
            try:
                self._log({"id": id_, "state": state, "at": datetime.now(timezone.utc).isoformat(),
                           "detail": _log_text(detail, *private), **outcome})
            except OSError:
                # The input may already have happened. Preserve its outcome for the caller.
                pass
        return acted
