"""Sign in to the connector once, on this machine, and keep the tokens in a private file.

It is the flow of the connector's own `link-computer.js`: register a public client, PKCE, read the
approval redirect without visiting it, swap the code for tokens. The password is used once and never saved.
"""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import httpx

from jarvis.v4.settings import LINK_REDIRECT

LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
REFRESH_BEFORE_S = 120
_TIMEOUT = 15.0


class LinkError(Exception):
    """The message is plain text for the owner and never holds a secret."""


def read_link(link_file: Path) -> dict | None:
    try:
        data = json.loads(Path(link_file).read_text())
    except (OSError, ValueError):
        return None
    keys = ("url", "resource", "tokenPath", "clientId", "accessToken", "accessExpiresAt", "refreshToken")
    return data if isinstance(data, dict) and all(key in data for key in keys) else None


def write_link(link_file: Path, data: dict) -> None:
    link_file = Path(link_file)
    link_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = link_file.with_name(f".{link_file.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=1)
        os.replace(temp, link_file)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def token_fields(answer: dict, now: float | None = None) -> dict:
    """What a token answer adds to the link file. Raises KeyError when a token is missing."""
    now = time.time() if now is None else now
    return {"accessToken": answer["access_token"], "refreshToken": answer["refresh_token"],
            "accessExpiresAt": now + (float(answer.get("expires_in") or 3600))}


def sign_in(url: str, password: str, link_file: Path) -> None:
    base = url.rstrip("/")
    parts = urlsplit(base)
    if parts.scheme != "http" or parts.hostname not in LOCAL_HOSTS:
        raise LinkError("The connector address must be http on this machine (127.0.0.1 or localhost).")
    try:
        with httpx.Client(trust_env=False, timeout=_TIMEOUT, follow_redirects=False) as http:
            data = _sign_in(http, base, password)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError):   # InvalidURL: a senseless redirect
        raise LinkError("The connector gave an answer I couldn't use. Is it running?") from None
    write_link(link_file, {"url": base, **data, "linkedAt": time.time()})


def local_endpoint(base: str, path) -> httpx.URL:
    """The address of `path` on the local connector, as the client that sends to it reads it. ValueError for any other."""
    if not isinstance(path, str) or len(path) > 2000 or not re.fullmatch(r"/(?!/)[^\\?#\x00-\x1f\x7f-\x9f]*", path):
        raise ValueError("endpoint path")
    try:
        home, url = httpx.URL(base), httpx.URL(base + path)
    except (httpx.InvalidURL, ValueError):
        raise ValueError("endpoint address") from None
    if home.scheme != "http" or home.host not in LOCAL_HOSTS or home.userinfo or url.userinfo \
            or (url.scheme, url.host, url.port) != (home.scheme, home.host, home.port) \
            or not url.path.startswith("/") or url.path.startswith("//"):
        raise ValueError("endpoint address")
    return url


def _path(advertised) -> str:
    """The server advertises its public address; only the path is used, against the local base."""
    if not isinstance(advertised, str):
        raise ValueError("endpoint")
    return urlsplit(advertised).path


def _sign_in(http: httpx.Client, base: str, password: str) -> dict:
    def get_json(path: str) -> dict:
        reply = http.get(base + path)
        reply.raise_for_status()
        return reply.json()

    prm = get_json("/.well-known/oauth-protected-resource/mcp")
    resource = prm["resource"]
    meta = get_json("/.well-known/oauth-authorization-server")
    token_path = _path(meta["token_endpoint"])
    register, authorize, token = (local_endpoint(base, path) for path in (      # all three before anything is sent
        _path(meta["registration_endpoint"]), _path(meta["authorization_endpoint"]), token_path))
    reply = http.post(register, json={
        "client_name": "jarvis-v4", "redirect_uris": [LINK_REDIRECT],
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "token_endpoint_auth_method": "none"})
    reply.raise_for_status()
    client_id = reply.json()["client_id"]

    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    page = http.get(authorize, params={
        "response_type": "code", "client_id": client_id, "redirect_uri": LINK_REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state, "resource": resource})
    request = re.search(r'name="req" value="([^"]+)"', page.text)
    if page.status_code != 200 or not request:
        raise ValueError("authorize page")

    approved = http.post(base + "/approve", data={"req": request.group(1), "password": password})
    if approved.status_code == 401:
        raise LinkError("Wrong password. Five wrong tries lock the sign-in page for 15 minutes.")
    if approved.status_code == 429:
        raise LinkError("The connector locked sign-in after too many wrong passwords. Try again in 15 minutes.")
    if approved.status_code != 302:
        raise ValueError("approve")
    back = urlsplit(approved.headers["location"])
    wanted = urlsplit(LINK_REDIRECT)
    query = parse_qs(back.query)
    if (back.scheme, back.netloc, back.path) != (wanted.scheme, wanted.netloc, wanted.path) \
            or query.get("state") != [state] or not query.get("code"):
        raise ValueError("redirect")

    reply = http.post(token, data={
        "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": LINK_REDIRECT,
        "client_id": client_id, "code_verifier": verifier, "resource": resource})
    reply.raise_for_status()
    return {"resource": resource, "tokenPath": token_path, "clientId": client_id, **token_fields(reply.json())}
