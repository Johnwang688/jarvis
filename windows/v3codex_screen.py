"""Windows entry points for the Codex desktop app and one screen task."""

import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread, Timer

if __package__:
    from .v3_process_job import join_kill_on_close_job
else:
    from v3_process_job import join_kill_on_close_job


APP_ID = r"shell:AppsFolder\OpenAI.Codex_2p2nqsd0c76g0!App"
TASK_TIMEOUT_S = 15 * 60
MAX_PROMPT_FRAME = 64 * 1024
CODEX_COMMAND = "codex exec --skip-git-repo-check --json -c features.multi_agent=false -"
APP_PATH_PATTERN = r"\\WindowsApps\\OpenAI\.Codex_[^\\]+\\(?:[^\\]+\\)*ChatGPT\.exe$"
_CHECK_APP = (
    "$ErrorActionPreference = 'Stop'; "
    "$apps = Get-CimInstance Win32_Process -Filter \"Name='ChatGPT.exe'\"; "
    # The executable sits in a subfolder of the package (app, today).
    f"if ($apps.ExecutablePath -match '{APP_PATH_PATTERN}') "
    "{ exit 0 }; exit 3"
)


def app_running(run=subprocess.run):
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / (
        r"System32\WindowsPowerShell\v1.0\powershell.exe"
    )
    result = run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", _CHECK_APP],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=4)
    if result.returncode not in (0, 3):
        raise OSError("Could not check the Codex desktop app.")
    return result.returncode == 0


def launch_app():
    os.startfile(APP_ID)


def run_task(control, *, spawn=subprocess.Popen, join_job=join_kill_on_close_job,
             exit_process=os._exit):
    # The parent's stdin stays open after this one frame. EOF signals Stop or
    # a lost parent. Codex receives its prompt through a separate stdin pipe.
    frame = control.readline(MAX_PROMPT_FRAME + 1)
    if not frame.endswith(b"\n") or len(frame) > MAX_PROMPT_FRAME:
        return 1
    prompt = json.loads(frame).encode("utf-8")
    join_job()  # non-inheritable handle held by this process until exit

    def stop():
        try:
            control.read(1)
        finally:
            exit_process(130)  # exiting closes the job and kills cmd and all descendants

    watchdog = Timer(TASK_TIMEOUT_S, exit_process, args=(124,))
    watchdog.daemon = True
    watchdog.start()
    Thread(target=stop, daemon=True).start()
    cmd = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe"
    # The command is fixed. Use cmd's native quoting so it resolves the npm shim.
    try:
        process = spawn(f'"{cmd}" /d /c "{CODEX_COMMAND}"', executable=str(cmd),
                        stdin=subprocess.PIPE, stderr=subprocess.STDOUT)
        process.communicate(prompt)
        return process.returncode
    finally:
        watchdog.cancel()


def main(action):
    if action == "running":
        return 0 if app_running() else 3
    if action == "launch":
        launch_app()
        return 0
    if action == "run":
        # The control reader may still be waiting at normal completion.
        os._exit(run_task(sys.stdin.buffer))
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1]))
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        if sys.argv[1:] == ["run"]:
            os._exit(1)
        raise SystemExit(1) from None
