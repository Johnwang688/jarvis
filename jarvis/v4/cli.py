"""`jarvis v4 ...`: start and stop the service, and talk to it over its socket.

Every `say` pays for import time, so only `start`, `link` and `serve` import more than the standard library.
Anything that comes back from the service was read off a screen or written by another agent, so it is cleaned
of control characters before it reaches the terminal.
"""

import argparse
from datetime import datetime
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import unicodedata
import warnings

from jarvis.v4 import records, settings as cfg

ROOT = Path(__file__).resolve().parents[2]
NOT_RUNNING = "Jarvis v4 isn't running. Start it with `jarvis v4 start`."
START_WAIT_S = 30.0
STOP_WAIT_S = 10.0
_ESCAPES = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-?]*[ -/]*[@-~]|\x1b.?")


class NotRunning(Exception):
    pass


def clean(text) -> str:
    text = _ESCAPES.sub("", str(text))
    return "".join(char for char in text if char in "\n\t" or unicodedata.category(char) != "Cc")


def say_err(text: str) -> None:
    print(clean(text), file=sys.stderr, flush=True)


# --- the socket -----------------------------------------------------------------------------------------------

def _ask(settings: cfg.Settings, request: dict | None, timeout: float | None = None) -> socket.socket:
    """Connect, and send the request unless it is None (a bare knock to see whether anyone is there)."""
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(timeout)
    try:
        sock.connect(str(settings.socket))
    except (FileNotFoundError, ConnectionRefusedError):
        sock.close()
        raise NotRunning from None
    if request is not None:
        sock.sendall(json.dumps(request).encode() + b"\n")
    return sock


def _events(sock: socket.socket):
    """Events until `end`; a connection that closes before it is a ConnectionError."""
    with sock.makefile("rb") as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("event") == "end":
                return
            yield event
    raise ConnectionError


def _one(settings: cfg.Settings, request: dict, timeout: float = 10.0) -> dict:
    with _ask(settings, request, timeout) as sock:
        return next(_events(sock), {})


def _not_running() -> int:
    say_err(NOT_RUNNING)
    return 1


# --- say ------------------------------------------------------------------------------------------------------

class _Out:
    """Stdout that knows whether the last thing it wrote ended a line."""

    def __init__(self):
        self.fresh = True

    def text(self, text: str) -> None:
        text = clean(text)
        if text:
            sys.stdout.write(text)
            sys.stdout.flush()
            self.fresh = text.endswith("\n")

    def line(self) -> None:
        if not self.fresh:
            self.text("\n")


def say(args) -> int:
    text = (sys.stdin.read() if args.words == ["-"] else " ".join(args.words)).strip()
    if not text:
        say_err("Nothing to say.")
        return 1
    settings = cfg.from_env()
    try:
        sock = _ask(settings, {"op": "say", "text": text})
    except NotRunning:
        return _not_running()
    out, replied, streamed, code, started = _Out(), False, False, 0, None
    try:
        with sock:
            for event in _events(sock):
                kind = event.get("event")
                if kind == "started":
                    started = event.get("id")
                elif kind == "text":
                    out.text(event.get("text", ""))
                    streamed = True
                elif kind == "restart":     # another session is answering: what was shown so far isn't the reply
                    out.line()
                    streamed = False
                elif kind == "action":
                    say_err(f"  doing: {event.get('name')}")
                elif kind == "approval":
                    say_err(f"Needs your OK: {event.get('summary')}")
                    say_err(f"  {event['link']}" if event.get("link") else "  Approve it on the PC.")
                elif kind == "blocked":
                    say_err(f"  {event.get('message')}")
                elif kind == "approval_settled":
                    say_err(f"  approval {event.get('status')}")
                elif kind == "reply":
                    if not streamed:
                        out.text(event.get("text", ""))
                    out.line()
                    replied = True
                elif kind == "error":
                    out.line()
                    say_err(event.get("message") or "Something went wrong.")
                    code = 1
                elif kind == "watching":
                    for thread in event.get("threads", []):
                        say_err(f"Watching: {thread.get('title')} {thread.get('link') or ''}".rstrip())
                    if args.no_wait:
                        say_err("Not waiting. Reports will show in `jarvis v4 status`.")
                        break
                elif kind == "report":
                    out.line()
                    out.text(f"{event.get('title')} ({event.get('reason')})\n{event.get('text')}\n")
                    if event.get("link"):
                        say_err(f"  {event['link']}")
    except KeyboardInterrupt:
        if replied:
            say_err("Leaving. The report will show in `jarvis v4 status`.")
            return code
        return _interrupted(settings, started)
    except ConnectionError:
        out.line()
        say_err("Lost the connection to Jarvis v4.")
        return 1
    out.line()
    return code


def _interrupted(settings: cfg.Settings, started: str | None) -> int:
    """Stop this request only, once its id is known: a newer one may have replaced it since."""
    try:
        event = _one(settings, {"op": "stop", **({"id": started} if isinstance(started, str) else {})}, timeout=5.0)
        say_err(event.get("message") or "Stopped.")
    except TimeoutError:
        say_err("Stopping. The last action may still be running, so check the screen.")
    except (NotRunning, OSError, ConnectionError):
        pass
    return 130


# --- status and timings ---------------------------------------------------------------------------------------

def _usage_lines(windows) -> list[str]:
    lines = []
    for window in windows or []:
        resets = ""
        try:
            resets = ", resets " + datetime.fromisoformat(window["resets_at"]).astimezone().strftime("%a %H:%M")
        except (KeyError, TypeError, ValueError):
            pass
        lines.append(f"plan usage, {window.get('name')}: {window.get('used_percent'):.0f}%{resets}")
    return lines


def _read_usage():
    try:
        from jarvis.v3 import claude_usage

        return claude_usage.read_windows()
    except Exception:
        return None


def status(_args) -> int:
    settings = cfg.from_env()
    try:
        event = _one(settings, {"op": "status"})
    except NotRunning:
        say_err(NOT_RUNNING)
        for line in _usage_lines(_read_usage()):
            print(line)
        return 1
    plural = lambda n, word: f"{n} {word}" + ("" if n == 1 else "s")
    lines = [f"Jarvis v4 is running: {event.get('model')}, {event.get('effort')} effort",
             f"session: {event.get('session')}, spare: {event.get('spare')}",
             f"turns: {event.get('turns')}, context: {event.get('contextTokens')} tokens",
             f"connector: {event.get('connector')}, PC tools: {'yes' if event.get('pcTools') else 'no'}",
             f"watching: {plural(event.get('watching') or 0, 'thread')}",
             f"timing records not sent yet: {event.get('unsent')}"]
    lines += _usage_lines(event.get("usage"))
    reports = event.get("reports") or []
    lines.append(f"waiting reports: {len(reports)}")
    for report in reports:
        lines.append(f"  {report.get('title')} ({report.get('reason')}): {str(report.get('text'))[:300]}")
    print(clean("\n".join(lines)))
    return 0


def _secs(ms) -> str:
    return "-" if ms is None else f"{ms / 1000:.1f}"


def _timing_cells(row: dict) -> list[str]:
    slow = records.slowest(row)

    def stage(key: str, extra: str = "") -> str:
        value = _secs(row.get(key))
        return ("*" if key == slow else " ") + value + (f" ({extra})" if extra and value != "-" else "")

    try:
        when = datetime.fromisoformat(row["startedAt"]).astimezone().strftime("%m-%d %H:%M:%S")
    except (KeyError, TypeError, ValueError):
        when = "-"
    model = next((name for name in cfg.MODELS if name in str(row.get("model"))), row.get("model"))
    total, lost = row.get("totalMs") or 0, row.get("unexplainedMs")
    percent = f"{100 * lost / total:.0f}%" if lost is not None and total else "-"
    return [when, str(row.get("kind")), str(model), str(row.get("session")), str(row.get("outcome")),
            _secs(row.get("totalMs")), _secs(row.get("firstActionMs")),
            stage("modelMs", str(row.get("modelSteps"))), stage("actionsMs", str(row.get("actions"))),
            stage("approvalMs"), stage("unexplainedMs", percent)]


def timings(args) -> int:
    settings = cfg.from_env()
    try:
        event = _one(settings, {"op": "timings", "limit": args.limit})
    except NotRunning:
        return _not_running()
    rows = event.get("entries") or []
    if not rows:
        print("No tasks recorded yet.")
        return 0
    header = ["when", "kind", "model", "session", "outcome", "total", "first action", "model (steps)",
              "actions (n)", "approval", "unexplained"]
    table = [header] + [_timing_cells(row) for row in rows]
    widths = [max(len(line[i]) for line in table) for i in range(len(header))]
    for line in table:
        print(clean("  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip()))
    print("Seconds. * marks the slowest stage.")
    if event.get("source") == "local":
        print("These come from this machine's queue: the connector can't list tasks yet.")
    if event.get("unsent"):
        print(f"{event['unsent']} not sent to the connector yet.")
    return 0


# --- start, stop, link ----------------------------------------------------------------------------------------

def _log_reason(settings: cfg.Settings) -> str | None:
    """The service's own last word, if it left one. Other log lines are not ours to show."""
    try:
        with open(settings.log, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 4096))
            lines = handle.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    ours = [line.partition("v4: ")[2].strip() for line in lines if "v4: " in line]
    return clean(ours[-1]) if ours and ours[-1] else None


def start(args) -> int:
    try:
        settings = cfg.from_env(model=args.model, effort=args.effort)
    except ValueError as exc:
        say_err(str(exc))
        return 1
    from jarvis.v4 import link
    from jarvis.v3.claude_jobs import _job_env

    if link.read_link(settings.link_file) is None:
        say_err("Jarvis v4 isn't signed in to the connector. Run `jarvis v4 link` first.")
        return 1
    try:
        _one(settings, {"op": "status"})
        print("Jarvis v4 is already running.")
        return 0
    except NotRunning:
        pass
    settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    log = os.open(settings.log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(log, 0o600)
    extra = {key: value for key, value in os.environ.items() if key.startswith("JARVIS_V4_") or key == "JARVIS_CLAUDE_CLI"}
    extra.update(JARVIS_V4_DIR=str(settings.data_dir), JARVIS_V4_LINK=str(settings.link_file),
                 JARVIS_V4_CONNECTOR=settings.connector_url,
                 PYTHONPATH=os.pathsep.join(filter(None, (str(ROOT), os.environ.get("PYTHONPATH")))))
    try:
        child = subprocess.Popen(
            [sys.executable, "-m", "jarvis", "v4", "serve", "--model", settings.model, "--effort", settings.effort],
            cwd=ROOT, env=_job_env("v4", False, extra), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            start_new_session=True)
    finally:
        os.close(log)
    deadline = time.monotonic() + START_WAIT_S
    while time.monotonic() < deadline:
        if child.poll() is not None:
            say_err("Jarvis v4 stopped while starting: " + (_log_reason(settings) or "see its log."))
            return 1
        try:
            session = _one(settings, {"op": "status"}).get("session")
        except (NotRunning, OSError, ConnectionError, ValueError):
            session = None
        if session == "ready":
            print(f"Jarvis v4 is ready ({settings.model}, {settings.effort} effort).")
            return 0
        if session == "down":
            say_err("Jarvis v4 started but has no Claude session: " + (_log_reason(settings) or "see its log.")
                    + " `jarvis v4 stop` stops it.")
            return 1
        time.sleep(0.2)
    say_err("Jarvis v4 is still connecting after 30 seconds. Check `jarvis v4 status`.")
    return 1


def stop(_args) -> int:
    settings = cfg.from_env()
    try:
        sock = _ask(settings, {"op": "shutdown"}, timeout=STOP_WAIT_S)
    except NotRunning:
        return _not_running()
    try:
        with sock:
            sock.makefile("rb").read()      # `bye`, then the service closes the connection
    except OSError:
        pass
    deadline = time.monotonic() + STOP_WAIT_S
    while time.monotonic() < deadline:
        try:
            _ask(settings, None, 1.0).close()
        except NotRunning:
            if _locked(settings):       # still closing its sessions: a `start` now would be refused
                time.sleep(0.1)
                continue
            print("Jarvis v4 stopped.")
            return 0
        time.sleep(0.2)
    say_err("Jarvis v4 didn't stop within 10 seconds.")
    return 1


def _locked(settings: cfg.Settings) -> bool:
    try:
        with open(settings.lock) as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def link_command(_args) -> int:
    if not sys.stdin.isatty():
        say_err("Run `jarvis v4 link` in a terminal: it asks for the connector password and won't read it from a pipe.")
        return 1
    from jarvis.v4 import link

    settings = cfg.from_env()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)      # no echo fallback
            password = getpass.getpass("Connector password: ")
    except (getpass.GetPassWarning, EOFError):
        say_err("Can't read a password here without showing it.")
        return 1
    if not password:
        say_err("No password given.")
        return 1
    try:
        link.sign_in(settings.connector_url, password, settings.link_file)
    except link.LinkError as exc:
        say_err(str(exc))
        return 1
    print("Signed in. Start Jarvis v4 with `jarvis v4 start`.")
    return 0


def serve(args) -> int:
    from jarvis.v4 import service

    try:
        settings = cfg.from_env(model=args.model, effort=args.effort)
    except ValueError as exc:
        print(f"v4: {exc}", file=sys.stderr)
        return 1
    return service.run(settings)


# --- the parser -----------------------------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jarvis v4", description="Jarvis v4: a warm Claude session that uses the PC.")
    sub = parser.add_subparsers(dest="command", required=True, metavar="{start,stop,status,say,timings,link}")
    starter = sub.add_parser("start", help="start the service and wait until it is ready")
    stopper = sub.add_parser("stop", help="stop the service")
    sub.add_parser("status", help="what it is doing, waiting reports, plan usage")
    talker = sub.add_parser("say", help="send it a request and print the reply")
    timer = sub.add_parser("timings", help="recent tasks with their stages timed")
    sub.add_parser("link", help="sign in to the connector once (asks for its password)")
    hidden = sub.add_parser("serve")
    for command in (starter, hidden):
        command.add_argument("--model", help="haiku, sonnet or a full model id")
        command.add_argument("--effort", choices=cfg.EFFORTS)
    talker.add_argument("--no-wait", action="store_true", help="leave once the reply is in; don't wait for threads")
    talker.add_argument("words", nargs="+", metavar="WORDS", help="what to say, or - to read standard input")
    timer.add_argument("--limit", type=int, default=20)
    for command, function in ((starter, start), (stopper, stop), (sub.choices["status"], status), (talker, say),
                              (timer, timings), (sub.choices["link"], link_command), (hidden, serve)):
        command.set_defaults(run=function)
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.run(args)
    except KeyboardInterrupt:
        return 130
    except ConnectionError:
        say_err("Lost the connection to Jarvis v4.")
        return 1
