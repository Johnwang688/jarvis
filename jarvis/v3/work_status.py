"""Status categories shared by the work ledger and its watcher."""

import re

from . import t3_client


FINISHED = frozenset({"completed", "idle", "exported"})
FINAL = t3_client.SETTLED - {"waiting"} | {"gone"}


def category(status, waiting):
    if status in FINISHED:
        return "finished"
    if status in FINAL:
        return "stopped"
    return "waiting" if waiting else "running"


# A desktop driving code is 32 random bytes in URL-safe base64: 43 characters with, in
# practice, digits and both letter cases. A driver thread's first message carries one and a
# reply can echo it, so that shape is blanked from whatever Jarvis reads back from such a thread.
_CODE_RUN = re.compile(r"[A-Za-z0-9_-]{43,}")
DRIVE_CODE_MARK = "[driving code]"


def _blank_code(match):
    run = match.group()
    if any(c.isdigit() for c in run) and any(c.isupper() for c in run) and any(c.islower() for c in run):
        return DRIVE_CODE_MARK
    return run


def scrub_drive_messages(messages):
    """The (role, text) messages of a driver thread with anything shaped like a driving code blanked."""
    return [(role, _CODE_RUN.sub(_blank_code, text) if isinstance(text, str) else text)
            for role, text in messages]
