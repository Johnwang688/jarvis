"""Resource gates for heavy background work: free memory, Claude usage, a memory-capped systemd scope.

A job that scans repositories or runs a model for minutes should start only when the machine
and the owner's subscription can spare it, and should never be able to take the machine down
if it misbehaves. Every gate answers with a `Gate`: not ok means "try again later", and an
unknown reading counts as not ok, because deferring is free and a mistaken start is not.
"""

from dataclasses import dataclass
import time

MIN_AVAILABLE_BYTES = 6 * 1024**3
SCOPE_MEMORY_MAX = "4G"
SCAN_USAGE_LIMIT = 60.0
_GIB = 1024**3


@dataclass(frozen=True)
class Gate:
    ok: bool
    reason: str = ""


def mem_available_bytes(path="/proc/meminfo") -> int | None:
    """MemAvailable in bytes, or None when the file is unreadable or the line is missing or garbled."""
    try:
        with open(path, encoding="ascii", errors="replace") as stream:
            for line in stream:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isascii() and parts[1].isdigit():
                        return int(parts[1]) * 1024
                    return None
    except (OSError, ValueError):
        return None
    return None


def memory_gate(*, min_bytes=MIN_AVAILABLE_BYTES, read=mem_available_bytes) -> Gate:
    try:
        available = read()
    except Exception:
        available = None
    if available is None:
        return Gate(False, "free memory is unknown")
    if available < min_bytes:
        return Gate(False, f"only {available / _GIB:.1f} GiB of memory free, need {min_bytes / _GIB:.1f} GiB")
    return Gate(True)


def usage_gate(*, usage, now=time.time, limit=SCAN_USAGE_LIMIT) -> Gate:
    """Defer when Claude usage is unknown or the busiest live window is at or over `limit` percent."""
    from .budget import _peak

    try:
        peak = _peak(usage(), now())
    except Exception:
        peak = None
    if peak is None:
        return Gate(False, "Claude usage is unknown")
    if peak >= limit:
        return Gate(False, f"Claude usage is {peak:g}%, the limit for this job is {limit:g}%")
    return Gate(True)


def scope_argv(argv, *, memory_max=SCOPE_MEMORY_MAX, timeout_s=None) -> list[str]:
    """Wrap `argv` in a user systemd scope with a hard memory cap, no swap and an optional timeout."""
    wrapped = ["systemd-run", "--user", "--scope", "-q", "-p", f"MemoryMax={memory_max}", "-p", "MemorySwapMax=0"]
    if timeout_s:
        wrapped += ["timeout", str(int(timeout_s))]
    return wrapped + list(argv)
