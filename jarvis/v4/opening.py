"""Open a web link in the owner's browser on Windows, from WSL.

It uses v3's Windows launcher: a fixed program, no shell, and a small environment with no keys in it. Links here come
from the HUD, the connector and threads, so anything that is not a plain http(s) address is refused.
"""

import re
import subprocess
from urllib.parse import urlsplit

from jarvis.v3 import pc

URL_CHARS = 2000
HUD_SIZE = (980, 860)
# Printable ASCII without the space, quotes, backslash, angle brackets or backtick a Windows program could misread.
_PLAIN = re.compile(r"[!#-;=?-\[\]-_a-~]+")


def clean_url(url) -> bool:
    if not isinstance(url, str) or len(url) > URL_CHARS or "%00" in url or not _PLAIN.fullmatch(url):
        return False
    try:
        parts = urlsplit(url)
        parts.port      # raises for a port that is not a number
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and "@" not in parts.netloc


def open_link(url: str) -> bool:
    """Blocks for as long as Windows takes to start the browser, 3 seconds at most."""
    if not clean_url(url):
        return False
    try:
        pc._launch(("rundll32.exe", "url.dll,FileProtocolHandler", url))
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def open_hud(url: str) -> bool:
    """The HUD in a window of its own when Chrome or Edge is there, otherwise in the browser."""
    if not clean_url(url):
        return False
    from jarvis.face.server import launch_window

    try:
        launch_window(url, HUD_SIZE)
    except (OSError, RuntimeError, ValueError):
        return open_link(url)
    return True
