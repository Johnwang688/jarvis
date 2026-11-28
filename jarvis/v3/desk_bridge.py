"""Launch the already provisioned Windows desktop bridge without a console."""

import os
from pathlib import Path
import subprocess

from jarvis import config

from .voice.installation import HelperUnavailable, WSL_INTEROP_SOCKET, _convert


class BridgeUnavailable(RuntimeError):
    pass


_NOT_SET_UP = "The Windows bridge is not set up. Run jarvis desktop setup."
_LAUNCH_UNAVAILABLE = "Windows launch is unavailable. Open WSL and retry."


def launch(port) -> subprocess.Popen:
    try:
        bridge = Path(_convert("-u", config.DESKTOP_BRIDGE_DIR))
        python = bridge / "venv" / "Scripts" / "pythonw.exe"
        if (not bridge.is_absolute() or not bridge.is_dir() or not python.is_file()
                or not (bridge / "run-bridge.cmd").is_file()):
            raise BridgeUnavailable(_NOT_SET_UP)

        env = os.environ.copy()
        interop = env.get("WSL_INTEROP")
        if not interop or not Path(interop).is_socket():
            if not WSL_INTEROP_SOCKET.is_socket():
                raise BridgeUnavailable(_LAUNCH_UNAVAILABLE)
            env["WSL_INTEROP"] = str(WSL_INTEROP_SOCKET)
        script = _convert("-w", config.REPO_ROOT / "windows" / "bridge.py")
        return subprocess.Popen(
            [str(python), script, "127.0.0.1", str(port)],
            cwd=bridge, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
    except (HelperUnavailable, OSError, subprocess.SubprocessError):
        raise BridgeUnavailable(_LAUNCH_UNAVAILABLE) from None
