"""`jarvis v4 ...` as a real process, against a scripted service socket."""

from contextlib import redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest import mock

from fake_connector import FakeConnector

from jarvis.v4 import cli

ROOT = Path(__file__).resolve().parents[2]
TASK = "vt_" + "a" * 22


class Cli(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="v4c-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.data = self.base / "v4"
        self.data.mkdir(mode=0o700)
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.base), "PYTHONPATH": str(ROOT), "NO_COLOR": "1",
                    "JARVIS_V4_DIR": str(self.data), "JARVIS_V4_LINK": str(self.base / "c" / "link.json"),
                    "JARVIS_V4_CONNECTOR": "http://127.0.0.1:9"}
        self.requests = []

    def serve(self, *scripts):
        """Answer one connection per script; a script is a list of events, or an Event to wait on."""
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(self.data / "v4.sock"))
        server.listen()
        self.addCleanup(server.close)

        def run():
            for script in scripts:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                Thread(target=answer, args=(connection, script), daemon=True).start()

        def answer(connection, script):
            with connection, connection.makefile("rwb") as stream:
                self.requests.append(json.loads(stream.readline()))
                for event in script:
                    if isinstance(event, Event):
                        event.wait(10)
                        continue
                    stream.write(json.dumps(event).encode() + b"\n")
                    stream.flush()

        Thread(target=run, daemon=True).start()

    def jarvis(self, *words, **kw):
        return subprocess.run([sys.executable, "-m", "jarvis", "v4", *words], env=self.env, cwd=self.base,
                              capture_output=True, text=True, timeout=30, **kw)

    def test_say_prints_the_reply(self):
        self.serve([{"event": "started", "id": TASK}, {"event": "text", "text": "It is "},
                    {"event": "text", "text": "blue."}, {"event": "reply", "text": "It is blue.", "outcome": "done"},
                    {"event": "end"}])
        run = self.jarvis("say", "what", "colour?")
        self.assertEqual((run.returncode, run.stdout.strip()), (0, "It is blue."), run.stderr)
        self.assertEqual(self.requests, [{"op": "say", "text": "what colour?"}])

    def test_say_reads_standard_input(self):
        self.serve([{"event": "reply", "text": "Ok.", "outcome": "done"}, {"event": "end"}])
        self.assertEqual(self.jarvis("say", "-", input="type this\n").returncode, 0)
        self.assertEqual(self.requests, [{"op": "say", "text": "type this"}])

    def test_say_shows_the_approval_link_and_the_report(self):
        self.serve([{"event": "approval", "link": "https://pc.example.invalid/approvals/abcdefgh",
                     "summary": "Click \x1b[31mDelete", "expiresAt": "2030-01-08T10:00:00.000Z"},
                    {"event": "approval_settled", "status": "executed"},
                    {"event": "reply", "text": "Started.", "outcome": "done"},
                    {"event": "watching", "threads": [{"id": "t1", "title": "Fixture", "link": "https://t3.example.invalid/t1"}]},
                    {"event": "report", "threadId": "t1", "title": "Fixture", "reason": "finished", "text": "All done.",
                     "link": "https://t3.example.invalid/t1"}, {"event": "end"}])
        run = self.jarvis("say", "go")
        shown = run.stdout + run.stderr
        self.assertIn("https://pc.example.invalid/approvals/abcdefgh", shown)
        self.assertIn("All done.", run.stdout)
        self.assertNotIn("\x1b", shown)

    def test_no_wait_leaves_after_the_reply(self):
        never = Event()
        self.addCleanup(never.set)
        self.serve([{"event": "reply", "text": "Started.", "outcome": "done"},
                    {"event": "watching", "threads": [{"id": "t1", "title": "Fixture", "link": None}]}, never])
        run = self.jarvis("say", "--no-wait", "go")
        self.assertEqual(run.returncode, 0)
        self.assertIn("Started.", run.stdout)

    def test_a_failure_is_plain_and_exits_1(self):
        self.serve([{"event": "error", "reason": "usage_limit", "outcome": "failed",
                     "message": "Claude's plan limit is reached."}, {"event": "end"}])
        run = self.jarvis("say", "go")
        self.assertEqual(run.returncode, 1)
        self.assertIn("plan limit", run.stderr)
        self.assertNotIn("Traceback", run.stderr)

    def test_ctrl_c_stops_the_work(self):
        never = Event()
        self.addCleanup(never.set)
        self.serve([{"event": "action", "name": "click"}, never], [{"event": "stopped", "was": True}, {"event": "end"}])
        process = subprocess.Popen([sys.executable, "-m", "jarvis", "v4", "say", "go"], env=self.env, cwd=self.base,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 15
        while not self.requests and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.3)
        process.send_signal(signal.SIGINT)
        _, errors = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 130)
        self.assertNotIn("Traceback", errors)
        self.assertEqual(self.requests[-1], {"op": "stop"})

    def test_not_running(self):
        for words in (("say", "hello"), ("stop",), ("status",)):
            with self.subTest(words=words):
                run = self.jarvis(*words)
                self.assertIn("isn't running", run.stdout + run.stderr)
                self.assertNotIn("Traceback", run.stderr)
        self.assertEqual(self.jarvis("say", "hello").returncode, 1)
        self.assertIn("jarvis v4 start", self.jarvis("say", "hello").stderr)

    def test_status(self):
        self.serve([{"event": "status", "model": "claude-haiku-5-5", "effort": "low", "session": "ready", "spare": "ready",
                     "turns": 3, "contextTokens": 21000, "connector": "ok", "pcTools": True, "watching": 1,
                     "reports": [{"threadId": "t1", "title": "Fixture", "reason": "finished", "text": "All done.",
                                  "link": None}], "unsent": 2,
                     "usage": [{"name": "week", "used_percent": 71.0, "resets_at": "2030-01-09T11:00:00+00:00"}]},
                    {"event": "end"}])
        run = self.jarvis("status")
        self.assertEqual(run.returncode, 0, run.stderr)
        for words in ("claude-haiku-5-5", "71%", "All done.", "2"):
            self.assertIn(words, run.stdout)

    def test_timings_mark_the_slowest_stage(self):
        row = {"id": TASK, "startedAt": "2030-01-08T10:00:00+00:00", "kind": "computer", "input": "typed",
               "model": "claude-haiku-5-5", "session": "warm", "outcome": "done", "totalMs": 8000, "modelFirstMs": 500,
               "modelMs": 6000, "modelSteps": 5, "firstActionMs": 900, "actions": 4, "actionsMs": 1500, "unexplainedMs": 500}
        self.serve([{"event": "timings", "source": "connector", "unsent": 0, "entries": [row]}, {"event": "end"}])
        run = self.jarvis("timings")
        self.assertEqual(run.returncode, 0, run.stderr)
        line = next(line for line in run.stdout.splitlines() if "computer" in line)
        self.assertIn("8.0", line)
        self.assertRegex(line, r"6\.0\S* ?s?\*|\*6\.0")     # the slowest stage carries a star
        self.assertEqual(line.count("*"), 1)

    def test_the_service_outlives_the_group_it_was_started_from(self):
        """As when a T3 thread starts it: that ends its whole group after the turn."""
        env = {**self.env, **{key: value for key, value in os.environ.items() if key.startswith("XDG_")}}
        kept = self.base / "service.pid"
        command = cli._apart(["sh", "-c", 'echo $$ > "$1"; exec sleep 60', "sh", str(kept)], env)
        if command[0] != "systemd-run":
            try:
                works = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--collect", "true"], env=env,
                                       capture_output=True, timeout=20).returncode == 0
            except OSError:
                works = False
            self.assertFalse(works, "systemd works here, but the service would not get a group of its own")
            self.skipTest("no systemd for this user here")
        unit = f"v4check-{os.getpid()}.scope"
        group = subprocess.Popen(["systemd-run", "--user", "--scope", "--quiet", "--collect",
                                  "--expand-environment=no", f"--unit={unit}", "--", sys.executable,
                                  "-c", "import subprocess, sys\nsubprocess.Popen(sys.argv[1:], start_new_session=True).wait()",
                                  *command], env=env)
        self.addCleanup(lambda: (group.kill(), group.wait()))
        deadline = time.monotonic() + 10
        while not (kept.exists() and kept.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.02)
        service = int(kept.read_text())
        self.addCleanup(lambda: os.kill(service, signal.SIGKILL))
        subprocess.run(["systemctl", "--user", "stop", unit], env=env, check=True, timeout=20)
        group.wait(10)
        self.assertEqual(Path(f"/proc/{service}/comm").read_text(), "sleep\n")

    def test_start_still_works_without_systemd(self):
        self.assertEqual(cli._apart(["true"], {"PATH": str(self.base)}), ["true"])

    def test_start_needs_the_sign_in_first(self):
        run = self.jarvis("start")
        self.assertEqual(run.returncode, 1)
        self.assertIn("jarvis v4 link", run.stderr)
        self.assertFalse((self.data / "v4.sock").exists())

    def test_link_refuses_without_a_terminal(self):
        with FakeConnector() as fake:
            self.env["JARVIS_V4_CONNECTOR"] = fake.url
            run = self.jarvis("link", input="fake-connector-password\n")
            self.assertEqual(run.returncode, 1)
            self.assertNotIn("Traceback", run.stderr)
            self.assertEqual(fake.password_tries, 0)

    def test_other_commands_still_list_v4(self):
        run = subprocess.run([sys.executable, "-m", "jarvis", "--help"], env=self.env, cwd=self.base,
                             capture_output=True, text=True, timeout=60)
        self.assertIn("v4", run.stdout)

    def test_installed_say_skips_the_top_level_agent_import(self):
        self.serve([{"event": "reply", "text": "Ok.", "outcome": "done"}, {"event": "end"}])
        launcher = Path(sys.executable).with_name("jarvis")
        run = subprocess.run([str(launcher), "v4", "say", "go"], cwd=self.base,
                             env={**self.env, "PYTHONPROFILEIMPORTTIME": "1", "PYTHONDONTWRITEBYTECODE": "1"},
                             capture_output=True, text=True, timeout=10)
        self.assertEqual((run.returncode, run.stdout), (0, "Ok.\n"))
        modules = [line.rpartition("|")[2].strip() for line in run.stderr.splitlines()]
        self.assertFalse("jarvis.agent" in modules, "the installed `jarvis v4 say` imports the top-level agent")

    def test_installed_v4_help_lists_its_commands(self):
        launcher = Path(sys.executable).with_name("jarvis")
        run = subprocess.run([str(launcher), "v4", "--help"], cwd=self.base, env=self.env,
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_stop_waits_until_a_new_start_is_possible(self):
        self.serve([{"event": "bye"}, {"event": "end"}])
        holding = (self.data / "v4.lock").open("w")
        fcntl.flock(holding, fcntl.LOCK_EX)     # as the service does until its sessions are closed
        run = subprocess.Popen([sys.executable, "-m", "jarvis", "v4", "stop"], env=self.env, cwd=self.base,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(run.communicate)
        self.addCleanup(run.kill)
        while not self.requests:
            time.sleep(0.01)
        (self.data / "v4.sock").unlink()
        with self.assertRaises(subprocess.TimeoutExpired):
            run.wait(1)
        holding.close()
        self.assertEqual(run.wait(5), 0)


def answer(message="Done.", ok=True, **fields):
    return [{"event": "answer", "ok": ok, "message": message, **fields}, {"event": "end"}]


class Commands(unittest.TestCase):
    """The Voice 2.0 commands: one op each, and the answer's message."""

    setUp, serve, jarvis = Cli.setUp, Cli.serve, Cli.jarvis

    def test_commands_send_their_op(self):
        cases = [(("voice", "on"), {"op": "voice", "on": True}),
                 (("voice", "on", "--local"), {"op": "voice", "on": True, "engine": "local"}),
                 (("voice", "on", "--cloud"), {"op": "voice", "on": True, "engine": "cloud"}),
                 (("voice", "off"), {"op": "voice", "on": False}),
                 (("voice", "allow-cloud", "--off"), {"op": "settings", "cloudAllowed": False}),
                 (("voice", "limit", "3.5"), {"op": "settings", "usdLimit": 3.5}),
                 (("voice", "local"), {"op": "voice", "on": True, "engine": "local"}),
                 (("voice", "idle", "45"), {"op": "settings", "idleSeconds": 45}),
                 (("voice", "longest", "5"), {"op": "settings", "maxMinutes": 5}),
                 (("voice", "mic", "open"), {"op": "settings", "openMic": True}),
                 (("voice", "mic", "hold"), {"op": "settings", "openMic": False}),
                 (("voice", "talk-key", "right-alt"), {"op": "settings", "talkKey": "right-alt"}),
                 (("voice", "talk-key", "left-ctrl-alt"), {"op": "settings", "talkKey": "left-ctrl-alt"}),
                 (("cancel", "J1"), {"op": "stop", "id": "J1"}),
                 (("steer", "T4", "keep", "the", "font"), {"op": "steer", "id": "T4", "text": "keep the font"})]
        self.serve(*[answer("Fine.") for _ in cases])
        for words, _ in cases:
            run = self.jarvis(*words)
            self.assertEqual((run.returncode, run.stdout.splitlines()[0]), (0, "Fine."), (words, run.stderr))
        self.assertEqual(self.requests, [request for _, request in cases])

    def test_a_refusal_is_plain_and_exits_1(self):
        self.serve(answer("Cloud voice isn't allowed yet.", ok=False))
        run = self.jarvis("voice", "on", "--cloud")
        self.assertEqual((run.returncode, run.stderr), (1, "Cloud voice isn't allowed yet.\n"))

    def test_commands_when_not_running(self):
        for words in (("voice", "on"), ("jobs",), ("manager",), ("hud",), ("cancel", "T1")):
            run = self.jarvis(*words)
            self.assertEqual(run.returncode, 1, words)
            self.assertIn("isn't running", run.stderr)
            self.assertNotIn("Traceback", run.stderr)

    def test_manager_shows_and_changes(self):
        state = {"manager": {"provider": "claude", "model": "claude-opus-5-6", "effort": "high", "state": "ready",
                             "note": ""}}
        self.serve(answer(state=state), answer(state=state), answer("Switched."), answer(state=state), answer("Set."))
        shown = self.jarvis("manager")
        self.assertIn("claude-opus-5-6, high effort", shown.stdout)
        self.assertIn("gpt-6.3-astra", shown.stdout)
        self.assertEqual(self.jarvis("manager", "codex", "--model", "gpt-6.2-sol").stdout, "Switched.\n")
        self.assertEqual(self.jarvis("manager", "--effort", "low").stdout, "Set.\n")
        self.assertEqual(self.requests[2], {"op": "manager", "provider": "codex", "model": "gpt-6.2-sol"})
        self.assertEqual(self.requests[4], {"op": "manager", "provider": "claude", "effort": "low"})

    def test_jobs_and_tasks_are_one_clean_line_each(self):
        state = {"jobs": [{"id": "J1", "state": "needs-you", "project": "fixture-app", "title": "Labels\x1b[31m\nred",
                           "question": "Which font?", "last": "", "link": "https://t3.example.invalid/t1"}],
                 "tasks": [{"id": "T2", "kind": "desk", "state": "working", "text": "open it", "step": "Looking"}],
                 "approvals": [{"id": "a1", "task": "T2", "summary": "Click Delete",
                                "link": "http://localhost:9/approvals/a1"}]}
        self.serve(answer(state=state), answer(state=state))
        jobs = self.jarvis("jobs")
        self.assertIn("J1  needs-you  fixture-app  Labels red", jobs.stdout)
        self.assertIn("Which font?", jobs.stdout)
        self.assertNotIn("\x1b", jobs.stdout)
        tasks = self.jarvis("tasks")
        self.assertIn("T2  working  desk  open it  Looking", tasks.stdout)
        self.assertIn("http://localhost:9/approvals/a1", tasks.stdout)

    def test_asking_for_a_key_or_a_yes_needs_a_terminal(self):
        for words in (("voice", "key"), ("voice", "allow-cloud")):
            run = self.jarvis(*words, input="yes\n")
            self.assertEqual(run.returncode, 1, words)
            self.assertIn("terminal", run.stderr)
        self.assertEqual(self.requests, [])
        self.assertFalse((self.base / ".config").exists())

    def run_here(self, *words, typed=None):
        """In this process, as at a terminal: `typed` answers the hidden prompt or the question."""
        out, err = io.StringIO(), io.StringIO()
        env = {**self.env, "JARVIS_V4_OPENAI_KEY_FILE": str(self.base / "keys" / "openai.key")}
        with mock.patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err), \
                mock.patch("sys.stdin.isatty", lambda: True, create=True), \
                mock.patch("getpass.getpass", lambda _prompt: typed), \
                mock.patch("builtins.input", lambda _prompt: typed):
            code = cli.main(list(words))
        return code, out.getvalue(), err.getvalue()

    def test_the_key_is_saved_private_and_never_shown(self):
        code, out, err = self.run_here("voice", "key", typed="fake-token-123456")
        self.assertEqual(code, 0, err)
        path = self.base / "keys" / "openai.key"
        self.assertEqual(path.read_text(), "fake-token-123456\n")
        self.assertEqual((path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777), (0o600, 0o700))
        self.assertNotIn("fake-token", out + err)
        code, out, err = self.run_here("voice", "key", typed="short")
        self.assertEqual(code, 1)
        self.assertNotIn("short", out + err)

    def test_cloud_voice_needs_a_typed_yes_after_the_notice(self):
        state = {"settings": {"cloudAllowed": False, "idleSeconds": 45, "usdLimit": 0.5}}
        self.serve(*[answer(state=state)] * 2, answer("Saved."), *[answer(state=state)] * 2, answer("Saved."),
                   answer("Voice is on: GPT-Live."), answer(state={"settings": {"cloudAllowed": True}}), answer("On."),
                   answer(state={"settings": {**state["settings"], "openMic": True}}))
        code, out, _ = self.run_here("voice", "allow-cloud", typed="y")
        self.assertEqual((code, self.requests), (1, [{"op": "state"}]))
        for words in ("OpenAI", "Claude", "$0.05", "45 quiet seconds", "$0.50 a day", "15 seconds", "0.4 seconds"):
            self.assertIn(words, out)
        self.assertEqual(self.run_here("voice", "allow-cloud", typed=" yes ")[0], 0)
        self.assertEqual(self.requests[2:], [{"op": "settings", "cloudAllowed": True}])
        code, out, _ = self.run_here("voice", "gpt-live", typed="yes")      # asks the first time
        self.assertEqual((code, self.requests[-1]), (0, {"op": "voice", "on": True, "engine": "cloud"}))
        for words in ("To OpenAI:", "while you hold", "answers and reports", "tasks and threads", "Codex"):
            self.assertIn(words, out)
        code, out, _ = self.run_here("voice", "gpt-live", typed=None)       # and never again
        self.assertEqual((code, out), (0, "On.\n"))
        self.assertIn("ALL THE TIME", self.run_here("voice", "allow-cloud", typed="no")[1])

    def test_voices_cost_and_times_are_shown(self):
        state = {"settings": {"voice": "stone", "voiceId": ""},
                 "voice": {"usdSession": 0.0125, "secondsSession": 15, "usdToday": 0.25, "secondsToday": 300, "usdLimit": 1}}
        self.serve(answer(state=state), answer("Saved."), answer("the voice must be one of", ok=False), answer(state=state))
        out = self.run_here("voice", "voices")[1]
        self.assertIn("* stone: Irish", out)
        self.assertIn("  vesper: British", out)
        self.assertEqual(self.run_here("voice", "voices", "vesper")[0], 0)
        self.assertEqual(self.requests[-1], {"op": "settings", "voice": "vesper", "voiceId": "", "voiceDescription": ""})
        self.assertEqual(self.run_here("voice", "voices", "nobody")[0], 1)
        out = self.run_here("voice", "cost")[1]
        self.assertIn("$0.013 (15 seconds)", out)
        self.assertIn("$0.250 of $1.00 (300 seconds)", out)
        self.assertIn("No GPT-Live answer was timed yet.", self.run_here("voice", "times")[1])

    def test_a_custom_voice_is_made_and_its_id_saved(self):
        self.run_here("voice", "key", typed="fake-token-123456")
        self.serve(answer(state={}), answer("Saved."))
        with mock.patch("jarvis.v4.voices.create_voice", return_value="voice_123") as make:
            code, _, err = self.run_here("voice", "custom", "A calm adult voice", "--name", "Test")
        self.assertEqual(code, 0, err)
        make.assert_called_once_with("fake-token-123456", "A calm adult voice", name="Test")
        self.assertEqual(self.requests[1], {"op": "settings", "voiceId": "voice_123",
                                            "voiceDescription": "A calm adult voice"})

    def test_no_voice_is_made_when_it_could_not_be_saved(self):
        with mock.patch("jarvis.v4.voices.create_voice") as make:
            self.assertEqual(self.run_here("voice", "custom", "A calm adult voice")[0], 1)    # no key
            self.run_here("voice", "key", typed="fake-token-123456")
            self.assertEqual(self.run_here("voice", "custom", "A calm adult voice")[0], 1)    # not running
        make.assert_not_called()

    def test_hud_opens_the_address_and_never_shows_its_key(self):
        url = "http://localhost:9/#k=fake-token"
        self.serve(answer(url=url), answer(url=url))
        with mock.patch("jarvis.v4.opening.open_hud", return_value=True) as opened:
            code, out, _ = self.run_here("hud")
        opened.assert_called_once_with(url)
        self.assertEqual((code, "fake-token" in out), (0, False))
        with mock.patch("jarvis.v4.opening.open_hud", return_value=False):
            code, out, errors = self.run_here("hud")
        self.assertEqual((code, "fake-token" in out + errors, "localhost" in out + errors), (1, False, False))
        self.assertIn("double-tap the talk key", errors)
        self.assertEqual(self.requests, [{"op": "hud"}, {"op": "hud"}])


if __name__ == "__main__":
    unittest.main()
