"""Screen task subprocess and helper coverage without launching Windows programs."""

from io import BytesIO
import json
import os
import select
import subprocess
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jarvis.v3 import codex_screen as screen
from windows import v3codex_screen as windows, v3voice_main as voice


def event(kind, **fields):
    return (json.dumps(dict(type=kind, **fields)) + "\n").encode()


def agent(text):
    return event("item.completed", item={"type": "agent_message", "text": text})


DONE = event("turn.completed", usage={})


class PipeProcess:
    """A stand-in Windows supervisor with pipes and a fake child tree."""

    def __init__(self, output, code):
        task_read, task_write = os.pipe()
        log_read, log_write = os.pipe()
        self.stdin = os.fdopen(task_write, "wb", buffering=0)
        self.stdout = os.fdopen(log_read, "rb", buffering=0)
        self.control = os.fdopen(task_read, "rb", buffering=0)
        self.log = os.fdopen(log_write, "wb", buffering=0)
        self.log.write(output)
        self.code = code
        self.tree_live = code is None
        self.prompt = b""
        self.reaped = False
        if code is not None:
            self.log.close()

    def poll(self):
        return self.code

    def wait(self, timeout):
        # Windows reads EOF from the launcher and closes the job before exit.
        os.set_blocking(self.control.fileno(), False)
        while select.select([self.control], [], [], 0)[0]:
            chunk = self.control.read(65536)
            if not chunk:
                self.tree_live = False
                self.log.close()
                self.reaped = True
                return self.code
            self.prompt += chunk
        raise subprocess.TimeoutExpired("fake supervisor", timeout)

    def kill(self):
        # Killing the WSL wrapper by itself would leave the Windows tree alive.
        self.code = 1

    def close(self):
        for stream in (self.stdin, self.stdout, self.control, self.log):
            stream.close()


class RunnerCheck(unittest.TestCase):
    def setup_runner(self, output, code=0):
        self.process = PipeProcess(output, code)
        self.addCleanup(self.process.close)
        self.windows = Mock(spec=screen.Windows)
        self.windows.app_running.return_value = True
        self.windows.spawn.return_value = self.process
        self.stop = Event()

    def run_task(self, **options):
        return screen.run_task("Read the example window.", self.stop, bridge=lambda: "/example/bridge",
                               make_windows=lambda _: self.windows, **options)

    def test_last_plain_summary_with_malformed_events_and_directives(self):
        self.setup_runner(
            b'log line\n{bad\n[]\n'
            + event("thread.started")
            + event("item.completed", item={"type": "error", "message": "features.multi_agent deprecated"})
            + agent("Looking now.") + agent("I read the title.")
            + agent('::browser-complete{title="example"}')
            + DONE.rstrip(b"\n")
        )
        self.assertEqual(self.run_task(), screen.Outcome(screen.State.DONE, "I read the title."))
        self.assertEqual(json.loads(self.process.prompt),
                         f"{screen.PROMPT}\n\nOwner task:\nRead the example window.")
        self.windows.launch_app.assert_not_called()

    def test_exact_plugin_refusal_stops_the_tree_and_names_the_app(self):
        refusal = event("item.completed", item={
            "type": "mcp_tool_call", "server": "cua_repl", "tool": "js",
            "result": {"content": [{"type": "text", "text": "Computer Use was not approved to use Example (Beta)"}]},
        })
        self.setup_runner(refusal, None)
        outcome = self.run_task()
        self.assertEqual(outcome, screen.Outcome(screen.State.APP_NOT_ALLOWED, "Example (Beta)"))
        self.assertEqual(outcome.message,
                         "Codex isn't allowed to use Example (Beta). It's not on the computer-use list.")
        self.assertFalse(self.process.tree_live)

    def test_nonzero_or_missing_completion_fails(self):
        for code, tail in ((1, DONE), (0, b""), (0, event("turn.failed") + DONE)):
            with self.subTest(code=code, tail=tail):
                self.setup_runner(agent("I read the title.") + tail, code)
                self.assertEqual(self.run_task().state, screen.State.FAILED)

    def test_timeout_reaps_the_windows_tree(self):
        self.setup_runner(b"", None)
        self.assertEqual(screen.TASK_TIMEOUT_S, 900)
        clock = Mock(side_effect=[0, 0, 900])
        self.assertEqual(self.run_task(clock=clock).state, screen.State.TIMED_OUT)
        self.assertTrue(self.process.reaped)
        self.assertFalse(self.process.tree_live)

    def test_stop_reaps_the_windows_tree(self):
        self.setup_runner(b"", None)
        received = []

        def stop_after_prompt():
            if select.select([self.process.control], [], [], 2)[0]:
                received.append(self.process.control.read(4096))
            self.stop.set()

        reader = Thread(target=stop_after_prompt)
        reader.start()
        self.addCleanup(reader.join, 2)
        self.assertEqual(self.run_task().state, screen.State.STOPPED)
        self.assertIn("Read the example window.", json.loads(received[0]))
        self.assertTrue(self.process.reaped)
        self.assertFalse(self.process.tree_live)

    def test_runner_launches_missing_app_and_waits_until_it_is_running(self):
        self.setup_runner(agent("I read the title.") + DONE)
        self.windows.app_running.side_effect = [False, False, True]
        self.stop.wait = Mock(return_value=False)
        self.assertEqual(self.run_task().state, screen.State.DONE)
        self.windows.launch_app.assert_called_once()
        self.assertEqual(self.windows.app_running.call_count, 3)

    def test_runner_launcher_error_or_startup_deadline_prevents_exec(self):
        for launch_error in (None, OSError("fake failure")):
            with self.subTest(launch_error=launch_error):
                self.setup_runner(b"")
                self.windows.app_running.return_value = False
                self.windows.launch_app.side_effect = launch_error
                clock = Mock(side_effect=[0, 0, screen.APP_WAIT_S])
                self.assertEqual(self.run_task(clock=clock).state, screen.State.FAILED)
                self.windows.spawn.assert_not_called()


class WindowsHelperCheck(unittest.TestCase):
    def test_windows_supervisor_joins_job_before_spawn_and_passes_prompt_on_stdin(self):
        control_read, control_write = os.pipe()
        with os.fdopen(control_read, "rb") as control, os.fdopen(control_write, "wb") as sender:
            stopped = Event()
            seen = Mock()
            child = Mock(returncode=0)
            seen.spawn.return_value = child
            sender.write(b'"Read the example window."\n')
            sender.flush()

            def exit_process(code):
                seen.exit(code)
                stopped.set()

            self.assertEqual(windows.run_task(control, spawn=seen.spawn, join_job=seen.join_job,
                                              exit_process=exit_process), 0)
            sender.close()
            self.assertTrue(stopped.wait(2))
            self.assertEqual([entry[0] for entry in seen.mock_calls],
                             ["join_job", "spawn", "spawn().communicate", "exit"])
            second = seen.spawn.call_args
            self.assertIn(' /c "codex exec --skip-git-repo-check --json -c features.multi_agent=false -"',
                          second.args[0])
            self.assertNotIn("Read the example window.", second.args[0])
            self.assertEqual(second.kwargs["stdin"], subprocess.PIPE)
            child.communicate.assert_called_once_with(b"Read the example window.")
            seen.exit.assert_called_once_with(130)

    def test_job_setup_failure_never_spawns_cmd(self):
        spawn = Mock()
        with self.assertRaises(OSError):
            windows.run_task(BytesIO(b'"Example."\n'), spawn=spawn, join_job=Mock(side_effect=OSError),
                             exit_process=Mock())
        spawn.assert_not_called()

    def test_packaged_app_check_and_launcher_use_fixed_identity(self):
        run = Mock(side_effect=[SimpleNamespace(returncode=0), SimpleNamespace(returncode=3)])
        self.assertTrue(windows.app_running(run))
        self.assertFalse(windows.app_running(run))
        command = run.call_args.args[0][-1]
        self.assertIn("Name='ChatGPT.exe'", command)
        self.assertIn(r"OpenAI\.Codex_", command)
        with patch.object(os, "startfile", create=True) as start:
            windows.launch_app()
        start.assert_called_once_with(r"shell:AppsFolder\OpenAI.Codex_2p2nqsd0c76g0!App")

    def test_voice_starts_app_only_if_needed_and_logs_a_single_generic_warning(self):
        for running, failure in ((True, None), (False, None), (False, OSError("fake error"))):
            with self.subTest(running=running, failure=failure):
                helper = voice.Helper.__new__(voice.Helper)
                helper._logger = Mock()
                helper._key = helper._popup = Mock()
                helper._disconnect = Mock()
                helper._rejected = False
                helper._codex_running = Mock(return_value=running)
                helper._launch_codex = Mock(side_effect=failure)
                # Run startup without real audio, link, or process calls.
                worker = Mock(wraps=helper._start_codex)
                finished = Event()

                def check():
                    worker()
                    finished.set()

                helper._start_codex = check
                helper._client = Mock()
                helper._client.run.side_effect = lambda: self.assertTrue(finished.wait(2))
                with patch.object(voice.sys, "platform", "win32"):
                    self.assertEqual(helper.run(), 0)
                self.assertEqual(helper._launch_codex.call_count, int(not running))
                if failure:
                    helper._logger.warning.assert_called_once_with("Could not check or start the Codex desktop app.")
                else:
                    helper._logger.warning.assert_not_called()


class AppPathPattern(unittest.TestCase):
    """The check must match the packaged app's real layout (found live 2026-12-06)."""

    def test_matches_the_packaged_app_in_its_app_subfolder(self):
        import re
        pattern = re.compile(windows.APP_PATH_PATTERN, re.IGNORECASE)
        self.assertIn(windows.APP_PATH_PATTERN, windows._CHECK_APP)
        for path in (
            r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0\app\ChatGPT.exe",
            r"C:\Program Files\WindowsApps\OpenAI.Codex_1.0.0.0_x64__2p2nqsd0c76g0\ChatGPT.exe",
        ):
            with self.subTest(path=path):
                self.assertIsNotNone(pattern.search(path))
        for path in (
            r"C:\Users\example\AppData\Local\ChatGPT\ChatGPT.exe",
            r"C:\Program Files\WindowsApps\Other.App_1.0_x64__abc\app\ChatGPT.exe",
            r"C:\Program Files\WindowsApps\OpenAI.Codex_1.0_x64__abc\app\NotChatGPT.exe.bak",
        ):
            with self.subTest(path=path):
                self.assertIsNone(pattern.search(path))
