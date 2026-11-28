"""Status categories shared by the work ledger and its watcher."""

import threading
import unicodedata

from . import t3_client


FINISHED = frozenset({"completed", "idle", "exported"})
FINAL = t3_client.SETTLED - {"waiting"} | {"gone"}


def category(status, waiting):
    if status in FINISHED:
        return "finished"
    if status in FINAL:
        return "stopped"
    return "waiting" if waiting else "running"


# A driver thread's first message carries a desktop driving code, and a reply can echo it.
# The codes handed out by this process are remembered here, in memory only, and blanked from
# whatever Jarvis reads back from such a thread. A code from before a restart is no longer
# valid and is not remembered.
_DRIVE_CODES = set()
_DRIVE_CODES_LOCK = threading.Lock()
DRIVE_CODE_MARK = "[driving code]"


def remember_drive_code(code):
    with _DRIVE_CODES_LOCK:
        _DRIVE_CODES.add(code)


def _blank(text, codes):
    # Characters with no width (Unicode category Cf) are skipped while matching, so a code
    # split by one of them is still found, and the whole span is replaced.
    kept = [(index, char) for index, char in enumerate(text) if unicodedata.category(char) != "Cf"]
    skeleton = "".join(char for _, char in kept)
    spans = []
    for code in codes:
        at = skeleton.find(code)
        while at != -1:
            spans.append((kept[at][0], kept[at + len(code) - 1][0] + 1))
            at = skeleton.find(code, at + len(code))
    for first, last in sorted(spans, reverse=True):
        text = text[:first] + DRIVE_CODE_MARK + text[last:]
    return text


def scrub_drive_messages(messages):
    """The (role, text) messages of a driver thread with every remembered driving code blanked."""
    with _DRIVE_CODES_LOCK:
        codes = sorted(_DRIVE_CODES)
    return [(role, _blank(text, codes) if isinstance(text, str) and codes else text)
            for role, text in messages]
