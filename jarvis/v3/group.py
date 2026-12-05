"""The owner's single Discord group channel and its chat tools."""

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import stat

import httpx

from jarvis import config, untrusted
from jarvis.private_write import write_private


MESSAGE_LIMIT = 2000
POST_LIMIT = 6000
READ_COUNT = 30
_AUTHOR_LIMIT = 40
_READ_TEXT_LIMIT = 500
# Leave room for the fence and any escaping of markers in the capped lines.
_READ_LIMIT = 20_000
_ID = r"[0-9]{17,20}"
_PAIR = re.compile(rf"({_ID})/({_ID})")
_LINK = re.compile(
    r"(?ai:https://(?:discord\.com|discordapp\.com|ptb\.discord\.com|canary\.discord\.com))"
    rf"/channels/({_ID})/({_ID})(?:/{_ID})?",
)
_LINE_SPACES = re.compile(r"[\s\x00-\x1f\x7f-\x9f]+")
_BAD_SETTING = "The group channel setting could not be read."
_NO_CHANNEL = "No group channel is set."
_BAD_RESPONSE = "Discord returned an unexpected response."


class GroupError(RuntimeError):
    """A group operation failed with a message safe to show."""


@dataclass(frozen=True)
class Setting:
    guild_id: str
    channel_id: str


@dataclass(frozen=True)
class Message:
    author: str
    bot: bool
    text: str


def parse_channel(text: str) -> Setting:
    text = text.strip()
    match = _PAIR.fullmatch(text) or _LINK.fullmatch(text)
    if match is None:
        raise GroupError("Use a channel link like https://discord.com/channels/<guild>/<channel>.")
    return Setting(*match.groups())


def _setting_path(path):
    return Path(config.DISCORD_GROUP_PATH if path is None else path).expanduser()


def _valid_ids(*ids):
    return all(isinstance(value, str) and re.fullmatch(_ID, value) is not None for value in ids)


def _unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate setting key.")
    return data


def load(path=None) -> Setting | None:
    try:
        # A damaged setting must not block tool discovery on a FIFO, and a link is not the owner's file.
        fd = os.open(_setting_path(path), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise GroupError(_BAD_SETTING)
            data = json.load(stream, object_pairs_hook=_unique_object)
    except FileNotFoundError:
        return None
    except (OSError, TypeError, ValueError, RuntimeError):
        raise GroupError(_BAD_SETTING) from None
    if not isinstance(data, dict) or data.keys() != {"guild_id", "channel_id"} or not _valid_ids(*data.values()):
        raise GroupError(_BAD_SETTING)
    return Setting(**data)


def save(setting: Setting, path=None) -> None:
    if not _valid_ids(setting.guild_id, setting.channel_id):
        raise GroupError("The group channel setting has invalid ids.")
    try:
        path = _setting_path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(path, json.dumps(asdict(setting)).encode("utf-8"))
    except (OSError, ValueError, RuntimeError):
        raise GroupError("The group channel setting could not be saved.") from None


def clear(path=None) -> bool:
    try:
        _setting_path(path).unlink()
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RuntimeError):
        raise GroupError("The group channel setting could not be removed.") from None
    return True


def configured(path=None) -> bool:
    try:
        return load(path) is not None
    except GroupError:
        return False


def split_message(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    if limit < 1:
        raise ValueError("The message limit must be positive.")
    parts = []
    while len(text) > limit:
        end = text.rfind("\n", 1, limit + 1)
        if end == -1:
            parts.append(text[:limit])
            text = text[limit:]
        else:
            parts.append(text[:end])
            text = text[end + 1:]
    if text:
        parts.append(text)
    return parts


class Client:
    def __init__(self, setting: Setting, *, request=None):
        if not _valid_ids(setting.guild_id, setting.channel_id):
            raise GroupError("The group channel setting has invalid ids.")
        self._setting = setting
        self._channel = f"/channels/{setting.channel_id}"
        self._request = request

    def _call(self, method, path, **kwargs):
        # Use the existing Discord API's token reader only when making a request.
        from jarvis.tools import discord

        request = discord._api if self._request is None else self._request
        try:
            response = request(method, path, **kwargs)
        except httpx.HTTPError:
            raise GroupError("Discord could not be reached.") from None
        except discord.DiscordError as exc:
            if isinstance(exc.__cause__, OSError):
                raise GroupError("The Discord token bundle is unreadable.") from None
            raise GroupError(str(exc)) from None

        status = response.status_code
        if status == 403:
            action = "post in" if method == "POST" else "see"
            raise GroupError(f"The bot cannot {action} that channel.")
        if status == 404:
            raise GroupError("The group channel was not found.")
        if status == 429:
            raise GroupError("Discord is rate limiting requests.")
        if not 200 <= status < 300:
            raise GroupError(f"Discord returned status {status}.")
        return response

    def check(self) -> None:
        response = self._call("GET", self._channel)
        if response.status_code != 200:
            raise GroupError(f"Discord returned status {response.status_code}.")
        try:
            body = response.json()
        except ValueError:
            raise GroupError(_BAD_RESPONSE) from None
        if not isinstance(body, dict) or body.get("guild_id") != self._setting.guild_id:
            raise GroupError("The channel is not in the configured group server.")

    def post(self, text: str) -> int:
        parts = split_message(text)
        for sent, part in enumerate(parts):
            try:
                self._call("POST", f"{self._channel}/messages",
                           json={"content": part, "allowed_mentions": {"parse": []}})
            except GroupError as exc:
                if not sent:
                    raise
                # Say what already reached the channel, so a retry does not repeat it unknowingly.
                raise GroupError(f"{exc} {sent} of {len(parts)} parts were posted before that.") from None
        return len(parts)

    def reply(self, message_id: str, text: str) -> None:
        if len(text) > MESSAGE_LIMIT:
            raise GroupError(f"Discord replies may contain at most {MESSAGE_LIMIT:,} characters.")
        self._call("POST", f"{self._channel}/messages", json={
            "content": text,
            "allowed_mentions": {"parse": [], "replied_user": False},
            "message_reference": {"message_id": message_id, "fail_if_not_exists": False},
        })

    def typing(self) -> None:
        self._call("POST", f"{self._channel}/typing")

    def recent(self, limit: int = READ_COUNT) -> list[Message]:
        response = self._call("GET", f"{self._channel}/messages", params={"limit": limit})
        try:
            items = response.json()
            if not isinstance(items, list):
                raise ValueError
            messages = []
            for item in reversed(items):
                author = item["author"]
                name = author.get("global_name")
                if not isinstance(name, str) or not name:
                    name = author["username"]
                text = item["content"]
                if not isinstance(name, str) or not isinstance(text, str):
                    raise ValueError
                messages.append(Message(name, author.get("bot") is True, text))
        except (AttributeError, KeyError, TypeError, ValueError):
            raise GroupError(_BAD_RESPONSE) from None
        return messages


def one_line(text: str, limit: int | None = None) -> str:
    spaced = _LINE_SPACES.sub(" ", text)
    return _LINE_SPACES.sub(" ", untrusted.strip_invisible(spaced))[:limit]


def format_author(name: str) -> str:
    return one_line(name, _AUTHOR_LIMIT)


def fence_history(messages: list[Message]) -> str:
    lines = []
    for message in messages:
        author = format_author(message.author)
        bot = " (bot)" if message.bot else ""
        text = one_line(message.text, _READ_TEXT_LIMIT)
        lines.append(f"{author}{bot}: {text}")
    return untrusted.fence_chat("\n".join(lines), "the group channel", _READ_LIMIT)


class Desk:
    def __init__(self, *, path=None, client_factory=None):
        self._path = path
        self._client_factory = client_factory

    def available(self) -> bool:
        return configured(self._path)

    def _client(self):
        setting = load(self._path)
        if setting is None:
            raise GroupError(_NO_CHANNEL)
        factory = Client if self._client_factory is None else self._client_factory
        return factory(setting)

    def preview(self, text: str) -> dict:
        from .feed import _redact_text

        if not text.strip():
            raise GroupError("Write a message for the group channel.")
        if len(text) > POST_LIMIT:
            raise GroupError(f"Group messages may contain at most {POST_LIMIT:,} characters.")
        text = _redact_text(text)
        if not text.strip():
            raise GroupError("There is no message left after redaction.")
        if len(text) > POST_LIMIT:
            raise GroupError(f"The redacted message exceeds the {POST_LIMIT:,}-character limit.")
        return {"text": text, "parts": len(split_message(text))}

    def post(self, preview: dict, guard) -> str:
        if (refusal := guard()) is not None:
            return refusal
        count = self._client().post(preview["text"])
        if count == 1:
            return "Posted to the group channel."
        return f"Posted to the group channel in {count} messages."

    def read(self) -> str:
        messages = self._client().recent()
        if not messages:
            return "The group channel has no recent messages."
        return fence_history(messages)
