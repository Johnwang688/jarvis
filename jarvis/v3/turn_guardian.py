"""The guardian of one `jarvis heavy run` turn: if the runner dies without a word, end its job and so free the turn.

It is this file, fed on stdin to a bare Python with a command line of its own, so that a `pkill -f` aimed at the runner
misses it. Only modules that are built in or plain Python: that Python may not find its compiled ones. It holds the
turn's locks through descriptors it inherits; the turn stays taken until it exits. heavy.py uses the helpers too."""

from contextlib import suppress
import os
import signal
import sys
import time


def _stat(pid):
    """(parent pid, session id) of a live process, or None."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as file:
            raw = file.read()
        fields = raw[raw.rindex(b")") + 2:].split()
        return None if fields[0] in (b"Z", b"X") else (int(fields[1]), int(fields[3]))
    except (OSError, ValueError, IndexError):
        return None


def _members(sid):
    return [int(name) for name in os.listdir("/proc")
            if name.isdigit() and (found := _stat(name)) and found[1] == sid]


def _end_session(sid, signum, grace):
    """Ask every process of a session to stop, then kill what is left after `grace` seconds."""
    def send(number):
        members = _members(sid)
        for pid in members:
            with suppress(OSError):
                os.kill(pid, number)
        return members

    send(signum)
    end = time.monotonic() + grace
    while _members(sid) and time.monotonic() < end:
        time.sleep(0.1)
    while send(signal.SIGKILL) and time.monotonic() < end + 5:
        time.sleep(0.1)


def _guard(pipe, answer, grace):
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)
    with suppress(OSError), open("/proc/self/comm", "w") as name:       # for a pkill without -f
        name.write("turn-guardian")
    os.write(answer, b"watching")
    os.close(answer)
    said = b""
    while chunk := os.read(pipe, 64):
        said += chunk
    if said and b"done" not in said:
        _end_session(int(said.split()[0]), signal.SIGTERM, grace)


if __name__ == "__main__":
    _guard(int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]))
