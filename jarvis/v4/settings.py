"""Every path, limit and default v4 uses. Read at call time, so tests can repoint them."""

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from jarvis import config

MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5"}
DEFAULT_MODEL = "haiku"
DEFAULT_EFFORT = "low"  # measured 2026-12-15: 1.4 s per quiz page on both models
EFFORTS = ("low", "medium", "high")
MODEL_ID = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")

DEFAULT_CONNECTOR = "http://127.0.0.1:8787"
# The connector only registers Claude's own callback addresses. Sign-in reads the
# redirect's Location header and never visits it, so no new address is needed.
LIVE_URL = "wss://api.openai.com/v1/live/sessions"
LINK_REDIRECT = "https://claude.ai/api/mcp/auth_callback"


def model_id(name: str) -> str:
    """`haiku`, `sonnet` or a full model id. Raises ValueError for anything else."""
    model = MODELS.get(name, name)
    if not (model.startswith("claude-") and MODEL_ID.fullmatch(model)):
        raise ValueError(f"unknown model: {name}")
    return model


@dataclass(frozen=True)
class Settings:
    """One daemon's configuration. `from_env()` is the real one."""

    data_dir: Path
    link_file: Path
    openai_key_file: Path | None = None      # None: no cloud voice
    connector_url: str = DEFAULT_CONNECTOR
    model: str = MODELS[DEFAULT_MODEL]
    effort: str = DEFAULT_EFFORT

    # Session
    connect_timeout: float = 15.0
    output_timeout: float = 30.0      # no model output for this long while no tool runs
    task_timeout: float = 20 * 60.0   # one request, approval waits included
    max_steps: int = 200
    interrupt_timeout: float = 5.0
    rotate_tokens: int = 60_000       # hand over to the spare before long-context pricing at 100k
    recap_turns: int = 6
    recap_chars: int = 300

    # Hands
    settle_ms: int = 250              # the connector's own default is 700
    call_timeout: float = 90.0
    action_settle_s: float = 4.0      # how long a finished request waits for actions that already left
    pc_wait_s: float = 10.0           # how long a new action waits for an earlier one to let go of the PC
    approval_poll_s: int = 30
    approval_retry_s: float = 1.0     # between tries to close an approval that nobody waits for any more
    approval_limit_s: float = 600.0   # no approval stays open this long: the PC's own limit is 5 minutes
    tools_retry_s: float = 15.0       # while the PC tools are missing
    tools_refresh_s: float = 300.0

    # Threads
    wait_s: int = 300
    wait_retry_s: float = 10.0
    watch_limit_s: float = 24 * 3600.0

    # Timing records
    flush_s: float = 60.0
    queue_limit: int = 1000

    # Voice and the HUD. Nothing here turns anything on.
    hud_port: int = config.V4_HUD_PORT
    voice_port: int = config.V4_VOICE_PORT
    live_url: str = LIVE_URL

    extra_env: dict = field(default_factory=dict)

    @property
    def socket(self) -> Path:
        return self.data_dir / "v4.sock"

    @property
    def lock(self) -> Path:
        return self.data_dir / "v4.lock"

    @property
    def log(self) -> Path:
        return self.data_dir / "v4.log"

    @property
    def queue_dir(self) -> Path:
        return self.data_dir / "timings"

    @property
    def prefs_file(self) -> Path:
        return self.data_dir / "prefs.json"

    @property
    def jobs_file(self) -> Path:
        return self.data_dir / "jobs.json"

    @property
    def usage_file(self) -> Path:
        return self.data_dir / "voice-usage.json"

    @property
    def voice_times_file(self) -> Path:
        return self.data_dir / "voice-times.jsonl"


def live_url(value: str) -> str:
    """OpenAI's address, or a server on this computer for tests: the owner's voice and key go nowhere else."""
    parts = urlsplit(value)
    if value != LIVE_URL and not (parts.scheme == "ws" and parts.hostname in ("127.0.0.1", "localhost")):
        raise ValueError("the live voice address must be OpenAI's or this computer")
    return value


def from_env(*, model: str | None = None, effort: str | None = None) -> Settings:
    env = os.environ.get
    effort = effort or env("JARVIS_V4_EFFORT") or DEFAULT_EFFORT
    if effort not in EFFORTS:
        raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
    return Settings(
        data_dir=Path(env("JARVIS_V4_DIR") or Path.home() / ".local/share/jarvis/v4").expanduser().absolute(),
        # ~/.config/jarvis is already closed to every agent's file and shell tools.
        link_file=Path(env("JARVIS_V4_LINK") or Path.home() / ".config/jarvis/v4_connector.json")
        .expanduser().absolute(),
        openai_key_file=Path(env("JARVIS_V4_OPENAI_KEY_FILE") or Path.home() / ".config/jarvis/v4_openai.key")
        .expanduser().absolute(),
        live_url=live_url(env("JARVIS_V4_LIVE_URL") or LIVE_URL),
        connector_url=(env("JARVIS_V4_CONNECTOR") or DEFAULT_CONNECTOR).rstrip("/"),
        model=model_id(model or env("JARVIS_V4_MODEL") or DEFAULT_MODEL),
        effort=effort,
        settle_ms=int(env("JARVIS_V4_SETTLE_MS") or 250),
    )
