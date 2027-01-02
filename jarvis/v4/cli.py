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
COMMAND_WAIT_S = 20.0
SLOW_WAIT_S = 60.0      # turning voice on, or switching the manager, starts another program or a connection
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


def _apart(command: list, env: dict) -> list:
    """The same command in a group of its own, where this PC's systemd can do that.

    A T3 thread ends everything in its group a while after its turn. A service that was started from one must live on.
    """
    scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no", "--"]
    try:
        works = subprocess.run([*scope, "true"], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        return [*scope, *command] if works.returncode == 0 else command
    except (OSError, subprocess.SubprocessError):
        return command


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
    env = _job_env("v4", False, extra)
    try:
        child = subprocess.Popen(
            _apart([sys.executable, "-m", "jarvis", "v4", "serve", "--model", settings.model,
                    "--effort", settings.effort], env),
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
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


def _secret(prompt: str, command: str, what: str) -> str | None:
    """Read one hidden line from a terminal, or say why not and return None."""
    if not sys.stdin.isatty():
        say_err(f"Run `jarvis v4 {command}` in a terminal: it asks for {what} and won't read it from a pipe.")
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)      # no echo fallback
            value = getpass.getpass(prompt)
    except (getpass.GetPassWarning, EOFError):
        say_err(f"Can't read {what} here without showing it.")
        return None
    if not value:
        say_err("Nothing given.")
        return None
    return value


def link_command(_args) -> int:
    password = _secret("Connector password: ", "link", "the connector password")
    if password is None:
        return 1
    from jarvis.v4 import link

    settings = cfg.from_env()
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


# --- commands to the running service --------------------------------------------------------------------------

def _command(op: str, *, wait: float = COMMAND_WAIT_S, **fields) -> dict | None:
    """One command and its answer. None, with the reason already shown, when there is no good one."""
    try:
        with _ask(cfg.from_env(), {"op": op, **fields}, wait) as sock:
            event = next(iter(list(_events(sock))), {})     # read to `end`, so the service isn't cut off
    except NotRunning:
        say_err(NOT_RUNNING)
        return None
    except TimeoutError:
        say_err("Jarvis v4 didn't answer in time. Check `jarvis v4 status`.")
        return None
    if event.get("ok") is not True:
        say_err(event.get("message") or "Jarvis v4 couldn't do that.")
        return None
    return event


def _do(op: str, *, wait: float = COMMAND_WAIT_S, **fields) -> int:
    event = _command(op, wait=wait, **fields)
    if event is None:
        return 1
    print(clean(event.get("message") or "Done."))
    return 0


def voice_on(args) -> int:
    return _do("voice", wait=SLOW_WAIT_S, on=True, **({"engine": args.engine} if args.engine else {}))


def voice_local(_args) -> int:
    return _do("voice", wait=SLOW_WAIT_S, on=True, engine="local")


def voice_gpt_live(_args) -> int:
    """GPT-Live, now and from now on. The first time it says what leaves the PC, and asks."""
    event = _command("state")
    if event is None:
        return 1
    if not (event.get("state", {}).get("settings") or {}).get("cloudAllowed") and not _allow():
        return 1
    return _do("voice", wait=SLOW_WAIT_S, on=True, engine="cloud")


def voice_off(_args) -> int:
    return _do("voice", wait=SLOW_WAIT_S, on=False)


CLOUD_NOTICE = """GPT-Live is OpenAI's voice. What leaves this PC while you use it:
  To OpenAI:
  - {mic}
  - the words you and Jarvis said with GPT-Live, now and at the next connections
  - Jarvis's answers and reports, which can repeat what is on your screen, in a file or in a memory
  - your running tasks and threads: titles, project names, states and what they ask
  To Claude, as with the local voice (and to OpenAI too, if Codex is the manager):
  - your words and the front window's title
  - to Claude only: pictures of the screen
OpenAI is asked to store nothing for the app. It may keep its own safety logs for up to 30 days.
Price: $0.05 a minute while it is open, at least 15 seconds each time, billed to your OpenAI key.
It opens when you hold the talk key, or to speak an answer you asked it for. It closes after {idle} quiet seconds
and stops at ${limit:.2f} a day."""
MIC = {False: "your microphone while you hold the talk key, and 0.4 seconds from before it",
       True: "your microphone ALL THE TIME while a connection is open, as you set `voice mic open`"}


def voice_allow_cloud(args) -> int:
    if args.off:
        return _do("settings", cloudAllowed=False)
    return 0 if _allow() else 1


def _allow() -> bool:
    if not sys.stdin.isatty():
        say_err("Run this in a terminal: it needs you to type yes.")
        return False
    event = _command("state")
    if event is None:
        return False
    now = event.get("state", {}).get("settings") or {}
    print(CLOUD_NOTICE.format(mic=MIC[now.get("openMic") is True], idle=now.get("idleSeconds", 30), limit=now.get("usdLimit", 1.0)))
    try:
        answer = input("Type yes to allow GPT-Live: ")
    except EOFError:
        answer = ""
    if answer.strip().lower() != "yes":
        say_err("Not changed.")
        return False
    return _do("settings", cloudAllowed=True) == 0


def voice_key(_args) -> int:
    key = _secret("OpenAI API key: ", "voice key", "your OpenAI key")
    if key is None:
        return 1
    from jarvis.v4 import prefs

    try:
        prefs.write_key(cfg.from_env(), key)
    except ValueError as exc:
        say_err(str(exc))
        return 1
    except OSError:
        say_err("Couldn't save the key file.")
        return 1
    print("Key saved for your account only. It is only used for voice. Turn GPT-Live on with `jarvis v4 voice gpt-live`.")
    return 0


def voice_custom(args) -> int:
    from jarvis.v4 import prefs, voices

    key = prefs.read_key(cfg.from_env())
    if key is None:
        say_err("There is no OpenAI key yet. Run `jarvis v4 voice key` first.")
        return 1
    if _command("state") is None:       # asked first: a voice made now could not be saved
        return 1
    description = " ".join(args.description).strip()
    try:
        voice = voices.create_voice(key, description, name=args.name)
    except voices.VoiceError as exc:
        say_err(str(exc))
        return 1
    if _command("settings", voiceId=voice, voiceDescription=description) is None:
        say_err(f"The voice was made but not saved. Its id is {voice}.")
        return 1
    print("The new voice is saved. It is used the next time cloud voice connects.")
    return 0


def voice_talk_key(args) -> int:
    code = _do("settings", talkKey=args.key)
    if code == 0:
        print("It counts from the next time voice is turned on.")
    return code


def voice_limit(args) -> int:
    return _do("settings", usdLimit=args.usd)


def voice_idle(args) -> int:
    return _do("settings", idleSeconds=args.seconds)


def voice_longest(args) -> int:
    return _do("settings", maxMinutes=args.minutes)


def voice_mic(args) -> int:
    code = _do("settings", openMic=args.when == "open")
    if code == 0:
        print("It counts from the next time voice is turned on." + (
            " GPT-Live will then hear the room, without the talk key, until it closes." if args.when == "open" else ""))
    return code


def voice_voices(args) -> int:
    from jarvis.v4.prefs import VOICES

    if args.name:
        code = _do("settings", voice=args.name, voiceId="", voiceDescription="")
        if code == 0:
            print("It is used the next time GPT-Live connects.")
        return code
    event = _command("state")
    if event is None:
        return 1
    now = event.get("state", {}).get("settings") or {}
    for name, sound in VOICES.items():
        print(f"{'*' if name == now.get('voice') and not now.get('voiceId') else ' '} {name}: {sound}")
    if now.get("voiceId"):
        print("* your own voice, from `jarvis v4 voice custom`")
    print("Pick one with `jarvis v4 voice voices NAME`.")
    return 0


def voice_cost(_args) -> int:
    event = _command("state")
    if event is None:
        return 1
    now = event.get("state", {}).get("voice") or {}
    usd = lambda name: f"${now.get(name) or 0:.3f}"
    print(f"This session, or the last one: {usd('usdSession')} ({now.get('secondsSession') or 0} seconds)")
    print(f"Today: {usd('usdToday')} of ${now.get('usdLimit') or 0:.2f} ({now.get('secondsToday') or 0} seconds)")
    print("Counted here, at $0.05 a minute and at least 15 seconds a session. OpenAI's own bill is what counts.")
    return 0


def voice_times(_args) -> int:
    from jarvis.v4.voice import timing

    rows = timing.read(cfg.from_env().voice_times_file)
    if not rows:
        print("No GPT-Live answer was timed yet.")
        return 0
    for line in timing.summary(rows):
        print(line)
    for row in rows[-5:]:
        connected = "" if row["connected"] is None else f", connected after {row['connected']:.2f} s"
        print(f"  {row['at']}: first sound {row['sound']:.2f} s after the press, {row['answer']:.2f} s after the release"
              + connected)
    return 0


def hud(_args) -> int:
    event = _command("hud")
    if event is None:
        return 1
    from jarvis.v4 import opening

    if not opening.open_hud(str(event.get("url"))):     # its address holds the key, so it is not shown
        say_err("Couldn't open a browser from here. Turn on voice and double-tap the talk key, or run `jarvis v4 hud` "
                "again in a terminal that can open one.")
        return 1
    print("Opened the HUD.")
    return 0


def _rows(section: str) -> list | None:
    event = _command("state")
    return None if event is None else event.get("state", {}).get(section) or []


def _flat(*parts) -> str:
    """One row on one line: the words came from threads and the screen."""
    return "  ".join(" ".join(clean(part).split()) for part in parts if part)


def manager(args) -> int:
    event = _command("state")
    if event is None:
        return 1
    now = event.get("state", {}).get("manager") or {}
    if not (args.provider or args.model or args.effort):
        print(_flat(f"Manager: {now.get('provider')}, {now.get('model')}, {now.get('effort')} effort",
                    f"({now.get('state')})", now.get("note")))
        from jarvis.v4.prefs import MANAGERS

        for name, choices in MANAGERS.items():
            print(f"  {name}: {', '.join(choices['models'])}; effort {', '.join(choices['efforts'])}")
        return 0
    fields = {"provider": args.provider or now.get("provider")}
    fields.update({key: value for key, value in (("model", args.model), ("effort", args.effort)) if value})
    return _do("manager", wait=SLOW_WAIT_S, **fields)


def jobs(_args) -> int:
    rows = _rows("jobs")
    if rows is None:
        return 1
    if not rows:
        print("No jobs.")
    for row in rows:
        stopping = "(stop asked)" if row.get("stopAsked") else ""
        print(_flat(row.get("id"), row.get("state"), stopping, row.get("project"), row.get("title")))
        for label in ("question", "last", "link"):
            if row.get(label):
                print("    " + _flat(row[label]))
    return 0


def tasks(_args) -> int:
    event = _command("state")
    if event is None:
        return 1
    state = event.get("state", {})
    rows = state.get("tasks") or []
    if not rows:
        print("No tasks.")
    for row in rows:
        print(_flat(row.get("id"), row.get("state"), row.get("kind"), row.get("text"), row.get("step")))
    for row in state.get("approvals") or []:
        print(_flat("Needs your OK:", row.get("task"), row.get("summary"), row.get("link")))
    return 0


def cancel(args) -> int:
    return _do("stop", id=args.id)


def steer(args) -> int:
    return _do("steer", id=args.id, text=" ".join(args.words))


# --- the parser -----------------------------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jarvis v4", description="Jarvis v4: a warm Claude session that uses the PC.")
    sub = parser.add_subparsers(
        dest="command", required=True,
        metavar="{start,stop,status,say,timings,link,voice,hud,manager,jobs,tasks,cancel,steer}")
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
    _more_commands(sub)
    return parser


def _more_commands(sub) -> None:
    voice = sub.add_parser("voice", help="turn voice on or off, and set up cloud voice")
    parts = voice.add_subparsers(dest="voice_command", required=True)
    on = parts.add_parser("on", help="start listening")
    engine = on.add_mutually_exclusive_group()
    engine.add_argument("--cloud", dest="engine", action="store_const", const="cloud")
    engine.add_argument("--local", dest="engine", action="store_const", const="local")
    on.set_defaults(run=voice_on)
    parts.add_parser("off", help="stop listening").set_defaults(run=voice_off)
    parts.add_parser("gpt-live", help="use OpenAI's GPT-Live voice from now on").set_defaults(run=voice_gpt_live)
    parts.add_parser("local", help="use the voice on this PC from now on").set_defaults(run=voice_local)
    parts.add_parser("cost", help="what GPT-Live cost this session and today").set_defaults(run=voice_cost)
    parts.add_parser("times", help="how long GPT-Live took to answer").set_defaults(run=voice_times)
    voices = parts.add_parser("voices", help="show GPT-Live's voices, or pick one")
    voices.add_argument("name", nargs="?")
    voices.set_defaults(run=voice_voices)
    idle = parts.add_parser("idle", help="the quiet seconds after which GPT-Live closes")
    idle.add_argument("seconds", type=int, metavar="SECONDS")
    idle.set_defaults(run=voice_idle)
    longest = parts.add_parser("longest", help="the longest single GPT-Live session")
    longest.add_argument("minutes", type=int, metavar="MINUTES")
    longest.set_defaults(run=voice_longest)
    mic = parts.add_parser("mic", help="whether GPT-Live hears you only while you hold the talk key")
    mic.add_argument("when", choices=("hold", "open"))
    mic.set_defaults(run=voice_mic)
    allow = parts.add_parser("allow-cloud", help="see what cloud voice sends and costs, and allow it")
    allow.add_argument("--off", action="store_true", help="take the permission back")
    allow.set_defaults(run=voice_allow_cloud)
    parts.add_parser("key", help="save your OpenAI key (asks without showing it)").set_defaults(run=voice_key)
    custom = parts.add_parser("custom", help="make a voice from a description of its sound; sends it to OpenAI")
    custom.add_argument("description", nargs="+", help="how it sounds, never who it sounds like")
    custom.add_argument("--name", default="Jarvis")
    custom.set_defaults(run=voice_custom)
    talk = parts.add_parser("talk-key", help="the key you hold to talk")
    talk.add_argument("key", choices=("right-ctrl", "right-alt", "left-ctrl-alt"))
    talk.set_defaults(run=voice_talk_key)
    limit = parts.add_parser("limit", help="the most cloud voice may cost in a day")
    limit.add_argument("usd", type=float, metavar="USD")
    limit.set_defaults(run=voice_limit)

    sub.add_parser("hud", help="open the HUD in your browser").set_defaults(run=hud)
    chooser = sub.add_parser("manager", help="show or change who manages T3 threads")
    chooser.add_argument("provider", nargs="?", choices=("claude", "codex"))
    chooser.add_argument("--model")
    chooser.add_argument("--effort", choices=cfg.EFFORTS)
    chooser.set_defaults(run=manager)
    sub.add_parser("jobs", help="work handed to T3 threads").set_defaults(run=jobs)
    sub.add_parser("tasks", help="requests in hand, and approvals waiting").set_defaults(run=tasks)
    canceller = sub.add_parser("cancel", help="stop one task or job")
    canceller.add_argument("id", metavar="ID")
    canceller.set_defaults(run=cancel)
    steerer = sub.add_parser("steer", help="add words to a running task or job")
    steerer.add_argument("id", metavar="ID")
    steerer.add_argument("words", nargs="+", metavar="WORDS")
    steerer.set_defaults(run=steer)


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.run(args)
    except KeyboardInterrupt:
        return 130
    except ConnectionError:
        say_err("Lost the connection to Jarvis v4.")
        return 1
