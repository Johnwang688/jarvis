"""Resource gates for heavy background work: free memory and disk, Claude usage, a memory-capped systemd scope.

A job that scans repositories or runs a model for minutes should start only when the machine
and the owner's subscription can spare it, and should never be able to take the machine down
if it misbehaves. Every gate answers with a `Gate`: not ok means "try again later", and an
unknown reading counts as not ok, because deferring is free and a mistaken start is not.
"""

from dataclasses import dataclass
import os
import shutil
import subprocess
import time

MIN_AVAILABLE_BYTES = 6 * 1024**3
MIN_WINDOWS_BYTES = 4 * 1024**3
MIN_DISK_BYTES = 12 * 1024**3
WINDOWS_DRIVE = "/mnt/c"
PROBE_TIMEOUT_S = 10
_POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
_NVIDIA_SMI = "/usr/lib/wsl/lib/nvidia-smi"
SCOPE_MEMORY_MAX = "4G"
SCAN_USAGE_LIMIT = 60.0
_GIB = 1024**3


@dataclass(frozen=True)
class Gate:
    ok: bool
    reason: str = ""


def mem_available_bytes(path="/proc/meminfo", name="MemAvailable:") -> int | None:
    """MemAvailable in bytes, or None when the file is unreadable or the line is missing or garbled."""
    try:
        with open(path, encoding="ascii", errors="replace") as stream:
            for line in stream:
                if line.startswith(name):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isascii() and parts[1].isdigit():
                        return int(parts[1]) * 1024
                    return None
    except (OSError, ValueError):
        return None
    return None


def mem_total_bytes() -> int | None:
    return mem_available_bytes(name="MemTotal:")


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


def _probe(argv, run) -> int | None:
    """The one whole number a probe program prints, or None for anything else."""
    try:
        result = run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=PROBE_TIMEOUT_S)
        text = result.stdout.strip()
        return int(text) if result.returncode == 0 and text.isdigit() and len(text) < 20 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _windows(kib_property, bytes_property, run) -> int | None:
    """One Windows memory figure in bytes. The CIM service can stall after a restart, so a second way is tried once."""
    shell = [shutil.which("powershell.exe") or _POWERSHELL, "-NoProfile", "-NonInteractive", "-Command"]
    kib = _probe([*shell, f"(Get-CimInstance Win32_OperatingSystem).{kib_property}"], run)
    if kib is not None:
        return kib * 1024
    return _probe([*shell, "Add-Type -AssemblyName Microsoft.VisualBasic; "
                   f"(New-Object Microsoft.VisualBasic.Devices.ComputerInfo).{bytes_property}"], run)


def windows_available_bytes(*, run=subprocess.run) -> int | None:
    return _windows("FreePhysicalMemory", "AvailablePhysicalMemory", run)


def windows_total_bytes(*, run=subprocess.run) -> int | None:
    return _windows("TotalVisibleMemorySize", "TotalPhysicalMemory", run)


def graphics_available_bytes(*, run=subprocess.run) -> int | None:
    """Free memory on the first graphics card, in bytes."""
    mib = _probe([shutil.which("nvidia-smi") or _NVIDIA_SMI, "--id=0", "--query-gpu=memory.free",
                  "--format=csv,noheader,nounits"], run)
    return None if mib is None else mib * 1024**2


def drive_available_bytes(path=WINDOWS_DRIVE, blocks="f_bavail") -> int | None:
    """Free bytes on the Windows drive, or None unless `path` is a mount: unmounted, it is the Linux disk."""
    try:
        if not os.path.ismount(path):
            return None
        stats = os.statvfs(path)
        return getattr(stats, blocks) * stats.f_frsize
    except OSError:
        return None


def drive_total_bytes(path=WINDOWS_DRIVE) -> int | None:
    return drive_available_bytes(path, "f_blocks")


def start_gate(*, windows=windows_available_bytes, drive=drive_available_bytes) -> Gate:
    """Whether the PC has room for one more coding thread: Linux memory, Windows memory and space on C:.
    A thread runs for hours, so this only looks; it takes no turn in the `jarvis heavy` queue."""
    gate = memory_gate()
    if not gate.ok:
        return gate
    for name, read, least in (("Windows memory", windows, MIN_WINDOWS_BYTES), ("space on C:", drive, MIN_DISK_BYTES)):
        try:
            free = read()
        except Exception:
            free = None
        if free is None:
            return Gate(False, f"couldn't read free {name}")
        if free < least:
            return Gate(False, f"only {free / _GIB:.1f} GiB of {name} free, need {least / _GIB:.1f} GiB")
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
