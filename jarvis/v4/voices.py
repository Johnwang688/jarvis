"""Make a custom GPT-Live voice from a written description of how it should sound.

One request to OpenAI. No recording is sent, and the key never appears in an error.
"""

from urllib.parse import urlsplit

import httpx

from jarvis.v4.prefs import _VOICE_ID

OPENAI = "https://api.openai.com"
TIMEOUT_S = 120.0
_STATUS = {
    400: "OpenAI did not accept that description. Describe how the voice sounds, not who it sounds like.",
    401: "OpenAI refused the key. Run `jarvis v4 voice key` with a good one.",
    403: "This key may not make custom voices.",
    404: "This key may not make custom voices.",
    429: "OpenAI's limit for making voices is reached. Try again later.",
}


class VoiceError(Exception):
    """Plain text for the owner."""


def create_voice(key: str, description: str, *, name: str = "Jarvis", base_url: str = OPENAI) -> str:
    """The new voice's id. Each call saves another voice at OpenAI."""
    parts = urlsplit(base_url)
    if base_url != OPENAI and not (parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost")):
        raise VoiceError("The voice address must be OpenAI's or this computer.")
    if not description.strip() or len(description) > 600 or not description.isprintable():
        raise VoiceError("Describe the voice in one line of at most 600 characters.")
    if not name.strip() or len(name) > 64 or not name.isprintable():
        raise VoiceError("The voice name must be 1 to 64 plain characters.")
    try:
        with httpx.Client(trust_env=False, timeout=TIMEOUT_S) as http:
            reply = http.post(base_url + "/v1/audio/voices", headers={"Authorization": f"Bearer {key}"},
                              json={"type": "prompt", "name": name, "prompt": description, "model": "auto"})
    except httpx.ConnectError:
        raise VoiceError("Can't reach OpenAI.") from None
    except (httpx.HTTPError, ValueError):
        raise VoiceError("The connection to OpenAI broke. The voice may still have been made.") from None
    if reply.status_code != 200:
        # The body is not shown: OpenAI's errors can quote part of the key.
        raise VoiceError(_STATUS.get(reply.status_code, f"OpenAI answered {reply.status_code}."))
    try:
        voice = reply.json()["id"]
    except (ValueError, KeyError, TypeError):
        voice = None
    if not isinstance(voice, str) or not _VOICE_ID.fullmatch(voice):
        raise VoiceError("OpenAI's answer had no voice id I could use.")
    return voice
