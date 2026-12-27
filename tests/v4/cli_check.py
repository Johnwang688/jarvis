"""`jarvis v4 ...` as a real process, against a scripted service socket."""

import fcntl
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

from fake_connector import FakeConnector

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


if __name__ == "__main__":
    unittest.main()
