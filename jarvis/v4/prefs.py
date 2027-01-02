"""What the owner chose for Voice 2.0, kept between runs, and the OpenAI key in a file of its own.

Both files are private. A preferences file that is missing or wrong in any way means the defaults, which keep cloud
voice off. The key is never logged, never put in an error and never handed to a client.
"""

import json
import os
from pathlib import Path
import re
import secrets
import stat
from threading import Lock

MANAGERS = {
    "claude": {"models": ["claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"],
               "efforts": ["low", "medium", "high"]},
    "codex": {"models": ["gpt-6.2-sol", "gpt-6.3-astra"], "efforts": ["low", "medium", "high"]},
}
# As the voice helper on the PC knows them.
TALK_KEYS = {"right-ctrl": "Right Ctrl", "right-alt": "Right Alt", "left-ctrl-alt": "left Ctrl+Alt"}
ENGINES = {"local": "the local voice", "cloud": "GPT-Live"}
# OpenAI's own masculine voices, in the words of its voice guide.
VOICES = {"vesper": "British, natural", "meridian": "North American", "ripple": "Australian", "stone": "Irish",
          "cinder": "Southern United States", "beacon": "Filipino English"}
DEFAULTS = {"managerProvider": "claude", "managerModel": "claude-opus-5-6", "managerEffort": "high",
            "voiceEngine": "local", "cloudAllowed": False, "voice": "vesper", "voiceId": "", "voiceDescription": "",
            "usdLimit": 1.0, "idleSeconds": 30, "maxMinutes": 10, "openMic": False, "talkKey": "right-ctrl"}
_OLD_LIMIT = 2.0            # the default before `voiceEngine` came, written down with any other change
_WHOLE = {"idleSeconds": (10, 600, "the quiet seconds before GPT-Live closes"),
          "maxMinutes": (1, 60, "the longest GPT-Live session in minutes")}
_VOICE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_KEY = re.compile(r"[\x20-\x7e]{8,400}")


class Prefs:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = Lock()
        self._values = self._load()

    def get(self) -> dict:
        with self._lock:
            return dict(self._values)

    def update(self, **fields) -> dict:
        """Check the whole result, save it, then use it. Raises ValueError with a plain message."""
        unknown = sorted(set(fields) - set(DEFAULTS))
        if unknown:
            raise ValueError(f"unknown setting: {unknown[0]}")
        with self._lock:
            values = _checked({**self._values, **fields})
            _write_private(self.path, json.dumps(values, indent=1))
            self._values = values
            return dict(values)

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            if "voiceEngine" not in data and data.get("usdLimit") == _OLD_LIMIT:
                del data["usdLimit"]        # nobody chose it
            return _checked({key: data.get(key, value) for key, value in DEFAULTS.items()})
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            return dict(DEFAULTS)


def _checked(values: dict) -> dict:
    choices = MANAGERS.get(values["managerProvider"]) if isinstance(values["managerProvider"], str) else None
    if choices is None:
        raise ValueError(f"the manager must be one of {', '.join(MANAGERS)}")
    if values["managerModel"] not in choices["models"]:
        raise ValueError(f"the model for this manager must be one of {', '.join(choices['models'])}")
    if values["managerEffort"] not in choices["efforts"]:
        raise ValueError(f"effort must be one of {', '.join(choices['efforts'])}")
    for name in ("cloudAllowed", "openMic"):
        if not isinstance(values[name], bool):
            raise ValueError(f"{name} must be true or false")
    if values["voiceEngine"] not in tuple(ENGINES):
        raise ValueError(f"the voice must be one of {', '.join(ENGINES)}")
    if values["voice"] not in tuple(VOICES):
        raise ValueError(f"the GPT-Live voice must be one of {', '.join(VOICES)}")
    voice = values["voiceId"]
    if not isinstance(voice, str) or (voice and not _VOICE_ID.fullmatch(voice)):
        raise ValueError("the voice id may only hold letters, digits, - and _ (at most 128)")
    described = values["voiceDescription"]
    if not isinstance(described, str) or len(described) > 600 or not described.isprintable():
        raise ValueError("the voice description must be one line of at most 600 characters")
    limit = values["usdLimit"]
    if type(limit) not in (int, float) or not 0 <= limit <= 50:
        raise ValueError("the daily limit must be from 0 to 50 dollars")
    for name, (least, most, what) in _WHOLE.items():
        if type(values[name]) is not int or not least <= values[name] <= most:
            raise ValueError(f"{what} must be a whole number from {least} to {most}")
    if values["talkKey"] not in tuple(TALK_KEYS):
        raise ValueError(f"the talk key must be one of {', '.join(TALK_KEYS)}")
    return {**values, "usdLimit": float(limit)}


def read_key(settings) -> str | None:
    """The key, or None when there is none or its file is not private."""
    path = settings.openai_key_file
    if path is None:
        return None
    try:
        if Path(path).parent.is_symlink():
            return None
        # NONBLOCK: something else put at this name, such as a pipe, must not hang the service.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            found = os.fstat(fd)
            if not stat.S_ISREG(found.st_mode) or found.st_uid != os.getuid() or found.st_mode & 0o077:
                return None
            key = handle.read(1024).decode("ascii").removesuffix("\n")
    except (OSError, UnicodeDecodeError):
        return None
    return key if _KEY.fullmatch(key) else None


def write_key(settings, key: str) -> None:
    path = settings.openai_key_file
    if path is None:
        raise ValueError("there is no place set for the OpenAI key")
    key = key.strip()
    if not _KEY.fullmatch(key):
        raise ValueError("that does not look like a key: one line of 8 to 400 plain characters")
    path = Path(path)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("the key file or its folder is a link, so the key was not written")
    _write_private(path, key + "\n")


def _write_private(path: Path, text: str) -> None:
    """A 0600 file in a 0700 folder, replaced in one step."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = path.parent.stat()
    if folder.st_uid == os.getuid() and folder.st_mode & 0o077:
        os.chmod(path.parent, 0o700)
    temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
