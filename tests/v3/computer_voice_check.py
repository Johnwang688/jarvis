"""Check voice driving and gated screen hand-offs with a fake desktop and T3."""

import ast
from itertools import count
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from queue import Queue
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import a6c1_acceptance_check as chat_fixture
import voice_brain_check as voice_fixture

from jarvis import config
from jarvis.v3 import chat, claude_jobs, codex_screen, daemon, desk_bridge, pc, phone_routes, policy, t3_client, work
from jarvis.v3.computer import ComputerDrive, ComputerError
from jarvis.v3.voice.claude_brain import ClaudeVoiceBrain
from jarvis.v3.voice.installation import HelperUnavailable
from jarvis.v3.work import DELEGATE_DAILY_LIMIT, Ledger, Registry, WorkError, WorkService
from jarvis.v3.work_watch import Notice
from jarvis.v3 import resources

resources.start_gate = lambda: resources.Gate(True)     # these checks never read the PC


TASK = "Read the title of the front window."
SCREEN = ("screen_task", {"task": TASK})
OFF = "Error: Desktop driving is off. The owner turns it on with jarvis voice start."
RESULT = f'Handed off to Codex to do on your screen: "{TASK}".'


class GrantCheck(unittest.TestCase):
    def setUp(self):
        self.enabled = True
        self.drive = ComputerDrive(SimpleNamespace(connected=True), enabled=lambda: self.enabled)

    def test_ensure_started_preserves_active_code(self):
        self.assertTrue(self.drive.ensure_started())
        code = self.drive.thread_code()
        self.assertFalse(self.drive.ensure_started())
        self.assertEqual(self.drive.thread_code(), code)
        with self.drive._lock:
            self.assertEqual(self.drive._grant_for_code(code).code, code)

    def test_ensure_started_refuses_disabled_driving(self):
        self.enabled = False
        with self.assertRaisesRegex(ComputerError, r"^Desktop driving is switched off\.$"):
            self.drive.ensure_started()

    def test_thread_code_requires_a_started_enabled_grant(self):
        with self.assertRaisesRegex(ComputerError, r"^Desktop driving is off\.$"):
            self.drive.thread_code()
        self.assertEqual(self.drive.start(), self.drive.thread_code())
        self.enabled = False
        with self.assertRaisesRegex(ComputerError, r"^Desktop driving is off\.$"):
            self.drive.thread_code()

    def test_thread_code_refuses_after_stop(self):
        self.drive.start()
        self.drive.stop()
        with self.assertRaisesRegex(ComputerError, r"^Desktop driving is off\.$"):
            self.drive.thread_code()


class BridgeLaunchCheck(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bridge = self.root / "bridge"
        self.interop = self.root / "interop"
        self.fallback = self.root / "fallback"
        self.sockets = {self.interop, self.fallback}
        self.python = self.bridge / "venv" / "Scripts" / "pythonw.exe"
        self.marker = self.bridge / "run-bridge.cmd"
        self.python.parent.mkdir(parents=True)
        self.python.touch()
        self.marker.touch()
        self.key = self.bridge / "voice-link.key"
        self.key.touch()
        self.repo = self.root / "repository"
        self.win_bridge = r"C:\Example\Bridge"
        self.win_script = r"\\example.invalid\fixture\windows\bridge.py"
        self.enterContext(patch.multiple(config, DESKTOP_BRIDGE_DIR=self.win_bridge, REPO_ROOT=self.repo))
        self.convert = self.enterContext(patch.object(desk_bridge, "_convert",
                                                      side_effect=[str(self.bridge), self.win_script]))
        self.spawn = self.enterContext(patch.object(desk_bridge.subprocess, "Popen"))
        self.enterContext(patch.object(Path, "is_socket", autospec=True, side_effect=self.sockets.__contains__))
        self.enterContext(patch.object(desk_bridge, "WSL_INTEROP_SOCKET", self.fallback))
        self.enterContext(patch.dict(os.environ, {"WSL_INTEROP": str(self.interop), "D6_FIXTURE": "kept"}))

    def test_launch_uses_fixed_argv_and_detaches_without_streams(self):
        self.assertIs(desk_bridge.launch(19204), self.spawn.return_value)
        self.convert.assert_has_calls([call("-u", self.win_bridge), call("-w", self.repo / "windows" / "bridge.py")])
        self.spawn.assert_called_once_with(
            [str(self.python), self.win_script, "127.0.0.1", "19204"], cwd=self.bridge,
            env=os.environ.copy(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )

    def test_invalid_interop_uses_fallback(self):
        self.sockets.remove(self.interop)
        desk_bridge.launch(19204)
        self.assertEqual(self.spawn.call_args.kwargs["env"]["WSL_INTEROP"], str(self.fallback))

    def test_missing_interop_or_failed_spawn_is_reported(self):
        self.sockets.clear()
        with self.assertRaisesRegex(desk_bridge.BridgeUnavailable, r"^Windows launch is unavailable\. Open WSL and retry\.$"):
            desk_bridge.launch(19204)
        self.spawn.assert_not_called()
        self.sockets.add(self.fallback)
        self.convert.side_effect = [str(self.bridge), self.win_script]
        self.spawn.side_effect = OSError("fixture launch failure")
        with self.assertRaisesRegex(desk_bridge.BridgeUnavailable, "^Windows launch is unavailable\\."):
            desk_bridge.launch(19204)
        self.spawn.assert_called_once()

    def test_an_unpaired_bridge_folder_is_not_launched(self):
        # From the review: the daemon accepts only the paired bridge, so this one would never connect.
        self.key.unlink()
        with self.assertRaisesRegex(desk_bridge.BridgeUnavailable,
                                    r"^The Windows bridge is not paired\. Run jarvis voice-link setup\.$"):
            desk_bridge.launch(19204)
        self.spawn.assert_not_called()

    def test_missing_folder_executable_or_launcher_is_reported(self):
        for missing in ("folder", "executable", "launcher"):
            with self.subTest(missing=missing):
                path = self.bridge if missing != "folder" else self.root / "missing"
                file = {"executable": self.python, "launcher": self.marker}.get(missing)
                if file is not None:
                    file.unlink()
                self.convert.side_effect = [str(path)]
                with self.assertRaisesRegex(
                    desk_bridge.BridgeUnavailable, r"^The Windows bridge is not set up\. Run jarvis desktop setup\.$",
                ):
                    desk_bridge.launch(19204)
                if file is not None:
                    file.touch()
        self.spawn.assert_not_called()

    def test_bridge_initializes_when_there_is_no_stdout(self):
        bridge = Path(__file__).resolve().parents[2] / "windows" / "bridge.py"
        tree = ast.parse(bridge.read_text(encoding="utf-8"))
        statements = [statement for statement in tree.body if any(
            isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "sys"
            and node.attr in {"stdout", "stderr"} for node in ast.walk(statement)
        )]
        self.assertTrue(statements)
        initialize = compile(ast.Module(statements, []), str(bridge), "exec")
        with patch.object(sys, "stdout", None), patch.object(sys, "stderr", None):
            exec(initialize, {"sys": sys})


class VoiceDriveCheck(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.desktop = SimpleNamespace(connected=False, stop=Mock(), bound_port=19204,
                                       quit_bridge=Mock(return_value=True))
        with (patch.object(daemon, "DesktopSession", return_value=self.desktop),
              patch.object(daemon.Daemon, "_new_voice", return_value=(None, None, None))):
            self.d = daemon.Daemon(port=0, phone_host=None, data_dir=root, jobs=[], browser=Mock())
        self.addCleanup(self.d.stop)
        self.d._computer_online = True
        self.link = self.d._voice_link = Mock()
        self.link.launch_helper.return_value = True
        self.process = Mock()
        self.process.poll.return_value = None
        self.launch = self.enterContext(patch.object(desk_bridge, "launch", return_value=self.process))
        self.enabled = self.enterContext(patch.object(config, "desktop_drive", return_value=True))

    def test_disabled_preserves_voice_reply(self):
        self.enabled.return_value = False
        self.assertEqual(self.d._voice_helper("start"), (200, {"message": "Started the Windows voice helper."}))
        self.launch.assert_not_called()

    def test_second_voice_start_keeps_the_bridge_and_code(self):
        self.link.launch_helper.side_effect = [True, False]
        self.assertEqual(self.d._voice_helper("start"), (200, {
            "message": "Started the Windows voice helper. Desktop driving is on; the Windows bridge is starting.",
        }))
        code = self.d.computer.thread_code()
        self.assertEqual(self.d._voice_helper("start"), (200, {
            "message": "The Windows voice helper is already starting or connected. "
                       "Desktop driving is on; the Windows bridge is starting.",
        }))
        self.assertEqual(self.d.computer.thread_code(), code)
        self.launch.assert_called_once_with(19204)  # the daemon's own listener, not the default port

    def test_connected_bridge_is_neither_launched_nor_terminated(self):
        self.desktop.connected = True
        self.assertEqual(self.d._voice_helper("start"), (200, {
            "message": "Started the Windows voice helper. Desktop driving is on.",
        }))
        self.assertEqual(self.d._voice_helper("stop"), (200, {
            "message": "Asked the Windows voice helper to quit. Desktop driving stopped.",
        }))
        self.assertFalse(self.d.computer.status()["driving"])
        self.assertTrue(self.desktop.connected)
        self.launch.assert_not_called()
        self.process.terminate.assert_not_called()
        self.desktop.quit_bridge.assert_not_called()

    def test_launch_or_grant_failure_preserves_voice_success(self):
        self.launch.side_effect = desk_bridge.BridgeUnavailable("Bridge fixture unavailable.")
        self.assertEqual(self.d._voice_helper("start"), (200, {
            "message": "Started the Windows voice helper. Desktop driving is not on: Bridge fixture unavailable.",
        }))
        self.assertFalse(self.d.computer.status()["driving"])
        self.desktop.connected = True
        with patch.object(self.d.computer, "ensure_started", side_effect=ComputerError("Grant fixture unavailable.")):
            self.assertEqual(self.d._voice_helper("start"), (200, {
                "message": "Started the Windows voice helper. Desktop driving is not on: Grant fixture unavailable.",
            }))

    # From the independent review.

    def test_a_failed_launch_with_a_grant_already_active_says_driving_stays_on(self):
        code = self.d.computer.start()
        self.launch.side_effect = desk_bridge.BridgeUnavailable("Bridge fixture unavailable.")
        self.assertEqual(self.d._voice_helper("start"), (200, {
            "message": "Started the Windows voice helper. Desktop driving stays on, but the Windows bridge "
                       "was not started: Bridge fixture unavailable.",
        }))
        self.assertEqual(self.d.computer.thread_code(), code)

    def test_a_closed_desktop_listener_launches_nothing(self):
        self.desktop.bound_port = None
        status, reply = self.d._voice_helper("start")
        self.assertEqual(status, 200)
        self.assertIn("Desktop driving is not on: The daemon's desktop listener is not open.", reply["message"])
        self.launch.assert_not_called()
        self.assertFalse(self.d.computer.status()["driving"])

    def test_a_bridge_that_cannot_be_stopped_is_said_in_the_stop_reply(self):
        self.d._voice_helper("start")
        self.process.terminate.side_effect = PermissionError("fixture")
        self.link.request_quit.return_value = True
        status, reply = self.d._voice_helper("stop")
        self.assertEqual(status, 200)
        self.assertIn("Desktop driving stopped.", reply["message"])
        self.assertIn("The Windows bridge could not be stopped; close it on Windows.", reply["message"])
        self.assertFalse(self.d.computer.status()["driving"])
        self.process.terminate.side_effect = None  # let the clean-up at the end of the test end it

    def test_voice_helper_conflict_skips_driving(self):
        self.link.launch_helper.side_effect = HelperUnavailable("Voice fixture unavailable.")
        self.assertEqual(self.d._voice_helper("start"), (409, {"message": "Voice fixture unavailable."}))
        self.launch.assert_not_called()
        self.assertFalse(self.d.computer.status()["driving"])

    def test_voice_stop_revokes_grant_and_escalates_an_owned_process(self):
        self.d._voice_helper("start")
        self.link.request_quit.return_value = False
        self.process.wait.side_effect = [subprocess.TimeoutExpired(["fake-bridge"], 1), 0]
        self.assertEqual(self.d._voice_helper("stop"), (200, {
            "message": "No Windows voice helper is connected. Desktop driving stopped.",
        }))
        self.assertFalse(self.d.computer.status()["driving"])
        self.assertEqual(self.process.mock_calls[-4:],
                         [call.terminate(), call.wait(timeout=1), call.kill(), call.wait(timeout=1)])
        self.assertEqual(self.d._voice_helper("stop"), (200, {"message": "No Windows voice helper is connected."}))
        self.process.terminate.assert_called_once()

    def test_voice_stop_asks_the_bridge_it_started_to_exit(self):
        # Ending the launcher on this side leaves the Windows program running (seen live: two
        # bridges from earlier starts were still dialing hours later).
        self.d._voice_helper("start")
        self.desktop.quit_bridge.assert_not_called()
        self.d._voice_helper("stop")
        self.desktop.quit_bridge.assert_called_once_with()
        self.process.terminate.assert_called_once()
        self.d._voice_helper("stop")
        self.desktop.quit_bridge.assert_called_once_with()

    def test_a_busy_bridge_that_was_not_told_to_exit_is_said_in_the_stop_reply(self):
        # From the independent review: a bridge still working after the wait is only
        # disconnected, so it redials and keeps running.
        self.d._voice_helper("start")
        self.desktop.quit_bridge.return_value = False
        status, reply = self.d._voice_helper("stop")
        self.assertEqual(status, 200)
        self.assertIn("The Windows bridge could not be stopped; close it on Windows.", reply["message"])
        self.process.terminate.assert_called_once()

    def test_voice_stop_keeps_the_independently_started_bridge(self):
        self.assertEqual(self.d._bridge_start()[0], 200)
        self.d._voice_helper("start")
        self.assertTrue(self.d.computer.status()["driving"])
        self.d._voice_helper("stop")
        self.assertFalse(self.d.computer.status()["driving"])
        self.launch.assert_called_once_with(19204)
        self.process.terminate.assert_not_called()

    def test_daemon_stop_ends_the_launched_bridge(self):
        self.d._voice_helper("start")
        self.d.stop()
        self.process.terminate.assert_called_once()
        self.process.kill.assert_not_called()
        self.assertFalse(self.d.computer.status()["driving"])


class ScreenChatCheck(chat_fixture.Base):
    def setUp(self):
        super().setUp()
        self.desktop = SimpleNamespace(connected=True)
        self.enabled = True
        self.drive = ComputerDrive(self.desktop, enabled=lambda: self.enabled)
        root = self.v3 / "work"
        self.ledger = Ledger(root / "threads.jsonl")
        self.t3 = Mock(spec=t3_client.T3)
        self.targets = {}
        self.t3.project_at.side_effect = self.targets.get
        self.t3.project_add.side_effect = self.register_t3
        starts = count(1)
        self.t3.start.side_effect = lambda *_args, **_kwargs: self.fake_run(next(starts))
        self.runner = Mock(return_value=codex_screen.Outcome(codex_screen.State.DONE, "I read the title."))
        self.notices = Queue()
        self.work = WorkService(registry=Registry(root / "projects.json"), ledger=self.ledger,
                                t3=self.t3, clock=self.clock, screen_runner=self.runner, announce=self.notices.put)
        workers = []

        def make_worker(**kwargs):
            worker = Thread(**kwargs)
            workers.append(worker)
            return worker

        def finish_workers():
            self.work.stop_screen_task()
            for worker in workers:
                worker.join(2)
                self.assertFalse(worker.is_alive())

        self.enterContext(patch.object(work, "Worker", side_effect=make_worker))
        self.addCleanup(finish_workers)
        self.enterContext(patch.object(t3_client, "resolve", return_value="/example/bin/fake-t3"))
        invoke = self.enterContext(patch.object(t3_client.T3, "_invoke", side_effect=AssertionError("real T3")))
        self.addCleanup(invoke.assert_not_called)

    def register_t3(self, path, *, title):
        self.targets[path] = "project-fixture-workspace"

    @staticmethod
    def fake_run(number):
        return t3_client.Run(f"fixture-thread-{number}", f"fixture-run-{number}", "queued")

    def desk(self, *steps, **options):
        self.model = chat_fixture.Model(*steps)
        kwargs = {"work": self.work, "approvals": self.broker, "computer": self.drive, **options}
        return self.service(self.model, **kwargs)

    def finish(self, service):
        self.assertEqual(self.wait_idle(service), "idle")
        return self.results()

    def approve(self, decision="approve"):
        card = self.next_card()
        self.broker.answer(card["id"], card["digest"], decision)
        return card

    def test_phone_origin_and_invalid_plan_are_refused_by_work_service(self):
        preview = self.work.plan_screen_task(TASK)
        with self.assertRaisesRegex(WorkError, "only available from desk chat or voice"):
            self.work.start_screen_task(preview, origin="phone", guard=lambda: None)
        with self.assertRaisesRegex(WorkError, "Invalid screen task plan"):
            self.work.start_screen_task(dict(preview, title="Changed"), origin="desk", guard=lambda: None)
        for task in (" \n ", "x" * 4_001, "Hidden\u200b text"):
            with self.subTest(task=task[:30]), self.assertRaises(WorkError):
                self.work.plan_screen_task(task)
        self.runner.assert_not_called()

    def test_daily_limit_is_shared_with_delegation_and_rechecked_at_start(self):
        screen = self.work.plan_screen_task(TASK)
        delegate = self.work.plan_delegate(TASK)
        for _ in range(DELEGATE_DAILY_LIMIT - 1):
            self.work.start_delegate(delegate, origin="desk")
        self.work.start_screen_task(screen, origin="voice", guard=lambda: None)
        self.notices.get(timeout=2)
        with self.assertRaisesRegex(WorkError, "^Only 12"):
            self.work.plan_screen_task(TASK)
        with self.assertRaisesRegex(WorkError, "^Only 12"):
            self.work.start_screen_task(screen, origin="voice", guard=lambda: None)
        with self.assertRaisesRegex(WorkError, "^Only 12"):
            self.work.plan_delegate(TASK)
        self.assertEqual(sum(thread.delegated for thread in self.ledger.threads()), DELEGATE_DAILY_LIMIT - 1)

    def test_driving_off_refuses_without_approval(self):
        policy.set_auto(self.policy_file, True)
        ask = self.enterContext(patch.object(self.broker, "ask", wraps=self.broker.ask))
        code = self.enterContext(patch.object(self.drive, "thread_code", wraps=self.drive.thread_code))
        for mode in ("no binding", "no grant", "disabled", "disconnected"):
            with self.subTest(mode=mode):
                self.enabled = self.desktop.connected = True
                self.drive.stop()
                if mode != "no grant":
                    self.drive.ensure_started()
                self.enabled = mode != "disabled"
                self.desktop.connected = mode != "disconnected"
                service = self.desk(chat_fixture.reply(calls=[SCREEN]), chat_fixture.reply("Finished."),
                                    computer=None if mode == "no binding" else self.drive)
                service.new_session()
                service.send("What is on the screen?")
                self.assertEqual(self.finish(service)[-1], OFF)
        ask.assert_not_called()
        code.assert_not_called()
        self.assertEqual(self.states(None), [])
        self.t3.start.assert_not_called()

    def test_denied_approval_does_not_read_the_code_or_start(self):
        self.drive.ensure_started()
        ask = self.enterContext(patch.object(self.broker, "ask", return_value=False))
        code = self.enterContext(patch.object(self.drive, "thread_code", wraps=self.drive.thread_code))
        service = self.desk(chat_fixture.reply(calls=[SCREEN]), chat_fixture.reply("Finished."))
        service.send("What is on the screen?")
        self.assertTrue(self.finish(service)[-1].startswith("The user declined"))
        ask.assert_called_once()
        code.assert_not_called()
        self.t3.project_add.assert_not_called()
        self.t3.start.assert_not_called()

    def test_approved_desk_turn_runs_codex_and_delivers_both_notices(self):
        self.drive.ensure_started()
        code = self.drive.thread_code()
        read_code = self.enterContext(patch.object(self.drive, "thread_code", wraps=self.drive.thread_code))
        message = Queue()
        self.t3.start.side_effect = lambda *args, **kwargs: (
            message.put((args, kwargs)) or self.fake_run(1)
        )
        service = self.desk(chat_fixture.reply(calls=[SCREEN]), chat_fixture.reply("Finished."))
        service.send("What is on the screen?")
        card = self.next_card()
        self.runner.assert_not_called()
        self.t3.start.assert_not_called()
        self.assertEqual(card["card"]["title"], "Hand a desk PC screen task to Codex")
        self.assertIn({"label": "Task", "value": TASK}, card["card"]["rows"])
        self.broker.answer(card["id"], card["digest"], "approve")
        self.assertEqual(self.finish(service)[-1], RESULT)
        self.assertEqual(self.notices.get(timeout=2), Notice(None, TASK, "finished", detail="I read the title."))
        (_, body), kwargs = message.get(timeout=2)
        self.assertEqual(kwargs["title"], f"Screen task done: {TASK}")
        self.assertIn("I read the title.", body)
        self.assertNotIn(code, body)
        # The code is read only in-process, to tie the task to this grant.
        self.assertNotIn(code, repr(self.runner.call_args))
        read_code.assert_called()
        self.assertEqual(self.runner.call_args.args[0], TASK)

    def test_busy_refuses_before_another_card_and_desk_stop_reaches_the_runner(self):
        entered = Event()

        def run(task, stop):
            entered.set()
            if not stop.wait(3):
                raise AssertionError("screen task was not stopped")
            return codex_screen.Outcome(codex_screen.State.STOPPED)

        self.runner.side_effect = run
        self.drive.ensure_started()
        service = self.desk(chat_fixture.reply(calls=[SCREEN]), chat_fixture.reply("Started."),
                            chat_fixture.reply(calls=[SCREEN]), chat_fixture.reply("Busy."))
        service.send("Look at the screen.")
        self.approve()
        self.assertEqual(self.finish(service)[-1], RESULT)
        self.assertTrue(entered.wait(2))
        snapshot = service.snapshot()
        self.assertIs(snapshot["screen_task_running"], True)
        self.assertNotIn("screen_task_running", phone_routes._chat(snapshot))
        service.send("Check the screen again.")
        self.assertEqual(self.finish(service)[-1], "A screen task is already running.")
        service.stop(phone=True)
        self.assertFalse(self.runner.call_args.args[1].is_set())
        service.stop()
        self.assertEqual(self.notices.get(timeout=2).detail, "The screen task was stopped.")
        self.assertNotIn("screen_task_running", service.snapshot())
        self.runner.assert_called_once()

    def _blocking_runner(self):
        entered = Event()

        def run(task, stop):
            entered.set()
            if not stop.wait(3):
                raise AssertionError("screen task was not stopped")
            return codex_screen.Outcome(codex_screen.State.STOPPED)

        self.runner.side_effect = run
        return entered

    def test_stopping_or_replacing_desktop_driving_stops_the_running_task(self):
        self.enterContext(patch.object(work, "SCREEN_GRANT_POLL_S", 0.01))
        for end in ("stop", "replace", "switch off"):
            with self.subTest(end=end):
                self.enabled = True
                self.drive.stop()
                entered = self._blocking_runner()
                self.drive.ensure_started()
                service = self.desk(chat_fixture.reply(calls=[SCREEN]), chat_fixture.reply("Started."))
                service.send("Look at the screen.")
                self.approve()
                self.assertEqual(self.finish(service)[-1], RESULT)
                self.assertTrue(entered.wait(2))
                if end == "stop":
                    self.drive.stop()
                elif end == "replace":
                    self.drive.start()
                else:
                    self.enabled = False
                self.assertEqual(self.notices.get(timeout=2).detail, "The screen task was stopped.")
                self.assertFalse(self.work.screen_task_running())

    def test_stop_and_status_do_not_wait_for_the_delegation_lock(self):
        preview = self.work.plan_screen_task(TASK)
        held, release, started = Event(), Event(), Event()
        errors = Queue()

        def hold():
            with self.ledger.delegation():
                held.set()
                release.wait(5)

        def start():
            started.set()
            try:
                self.work.start_screen_task(preview, origin="voice", guard=lambda: None)
            except WorkError as exc:
                errors.put(str(exc))
            else:
                errors.put(None)

        holder = Thread(target=hold)
        holder.start()
        self.assertTrue(held.wait(2))
        starter = Thread(target=start)
        starter.start()
        self.assertTrue(started.wait(2))
        done = Event()

        def status_and_stop():
            self.work.screen_task_running()
            self.work.stop_screen_task()
            done.set()

        Thread(target=status_and_stop).start()
        self.assertTrue(done.wait(2), "status/stop queued behind the delegation lock")
        release.set()
        holder.join(2)
        starter.join(2)
        self.assertEqual(errors.get(timeout=2), "The screen task was stopped before it started.")
        self.assertFalse(self.work.screen_task_running())
        self.runner.assert_not_called()
        self.work.plan_screen_task(TASK)  # the slot and the day's count were not consumed

    def test_grant_revoked_while_approval_is_pending_starts_nothing(self):
        self.drive.ensure_started()
        service = self.desk(chat_fixture.reply(calls=[SCREEN]), chat_fixture.reply("Finished."))
        service.send("What is on the screen?")
        card = self.next_card()
        self.drive.stop()
        self.broker.answer(card["id"], card["digest"], "approve")
        self.assertEqual(self.finish(service)[-1], OFF)
        self.t3.start.assert_not_called()

    # From the independent review.

    def test_a_bridge_that_drops_while_the_card_is_open_starts_nothing(self):
        self.drive.ensure_started()
        service = self.desk(chat_fixture.reply(calls=[SCREEN]), chat_fixture.reply("Finished."))
        service.send("What is on the screen?")
        card = self.next_card()
        self.desktop.connected = False
        self.broker.answer(card["id"], card["digest"], "approve")
        self.assertEqual(self.finish(service)[-1], OFF)
        self.t3.start.assert_not_called()

    def test_a_phone_turn_cannot_send_new_work_to_a_legacy_driver_thread(self):
        self.ledger.record_start(thread_id="fixture-thread", run_id="fixture-run", project="jarvis-workspace",
                                 title=TASK, branch=None, brief_sha256="a" * 64, at=self.clock(),
                                 delegated=True, origin="desk", drive=True)
        thread, = self.ledger.threads()
        self.assertIs(self.work.is_driver(thread.thread_id), True)
        self.assertIs(self.work.is_driver("fixture-thread-unknown"), False)
        registered = self.tmp / "fixture"
        registered.mkdir()
        Registry(self.ledger.path.with_name("projects.json")).add(
            "fixture", registered, provider="codex", model="gpt-6.2-sol",
        )
        ask = self.enterContext(patch.object(self.broker, "ask", wraps=self.broker.ask))
        follow_up = ("work_send", {"thread_id": thread.thread_id, "message": "Now click Save."})
        service = self.desk(chat_fixture.reply(calls=[follow_up]), chat_fixture.reply("Finished."))
        service.send("Tell it to click Save.", phone=True)
        self.assertIn(pc.PHONE_REFUSAL, self.finish(service)[-1])
        ask.assert_not_called()
        self.t3.send.assert_not_called()

    def test_phone_omits_screen_tool_and_refuses_it_if_already_offered(self):
        ask = self.enterContext(patch.object(self.broker, "ask", wraps=self.broker.ask))
        service = self.desk(chat_fixture.reply(calls=[SCREEN]), chat_fixture.reply("Finished."))
        self.drive.ensure_started()
        service.send("What is on the screen?", phone=True)
        self.assertIn("screen_task is not available to this agent", self.finish(service)[-1])
        request = self.model.seen[0]
        self.assertNotIn("screen_task", request["tools"])
        self.assertNotIn(config.V3_SCREEN_PARAGRAPH, request["messages"][0]["content"])
        self.assertNotIn("screen_task", phone_routes._chat(service.snapshot())["tools"])

        def steer_from_phone(_messages):
            service.send("Try from the phone.", phone=True)
            return chat_fixture.reply(calls=[SCREEN])

        service = self.desk(steer_from_phone, chat_fixture.reply("Finished."))
        service.send("What is on the screen?")
        self.assertIn(pc.PHONE_REFUSAL, self.finish(service)[-1])
        self.assertIn("screen_task", self.model.seen[0]["tools"])
        ask.assert_not_called()
        self.t3.start.assert_not_called()

    def test_shared_turn_limit_counts_both_handoffs(self):
        policy.set_auto(self.policy_file, True)
        self.drive.ensure_started()
        delegate = ("delegate", {"task": "Check the fixture."})
        service = self.desk(chat_fixture.reply(calls=[SCREEN, delegate, delegate, delegate, SCREEN]),
                            chat_fixture.reply("Finished."))
        service.send("Hand off these tasks.")
        results = self.finish(service)
        self.assertEqual(results[:3], [RESULT, 'Handed off to Claude: "Check the fixture.".',
                                      'Handed off to Claude: "Check the fixture.".'])
        self.assertTrue(all("Only 3 tasks" in result for result in results[3:]), results)
        self.assertEqual(len(results), 5)
        self.assertEqual(len([event for event in service.events(0)["events"] if event["kind"] == "auto"]), 3)

    def test_desk_offers_handoff_and_voice_keeps_quick_tools(self):
        self.drive.ensure_started()
        service = self.desk(chat_fixture.reply("Ready."))
        service.send("What can you do with the screen?")
        self.finish(service)
        request = self.model.seen[0]
        self.assertIn("screen_task", service.snapshot()["tools"])
        self.assertIn("screen_task", request["tools"])
        self.assertFalse(set(request["tools"]) & chat.SCREEN_TOOLS)
        self.assertEqual(request["messages"][0]["content"].count(config.V3_SCREEN_PARAGRAPH), 1)
        self.enterContext(patch.object(claude_jobs, "resolve_native_cli", return_value="/example/bin/fake-claude"))
        self.enterContext(patch.object(claude_jobs, "cli_version_status", return_value="ok"))
        spawn = self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("real child process")))
        self.addCleanup(spawn.assert_not_called)
        factory = voice_fixture.Factory()
        self.desktop.request = Mock(return_value={"windows": [
            {"window": "fake-window", "app": "example.exe", "title": "Example",
             "access": "drivable", "front": True},
        ]})
        factory.scripts.append(voice_fixture.script(("", [("screen_windows", {})])))
        brain = ClaudeVoiceBrain(self.v3, approvals=self.broker, work=self.work, computer=self.drive,
                                 client_factory=factory, wall_clock=self.clock)
        self.addCleanup(brain.close)
        events = voice_fixture.Recorder()
        brain.subscribe(events)
        turn = brain.send("What is on the screen?", steer=True, input_id="fixture", fresh_after=600)
        events.wait("reply", turn=turn)
        client = factory.clients[-1]
        self.assertIn(voice_fixture.PREFIX + "screen_task", client.options.allowed_tools)
        self.assertTrue({voice_fixture.PREFIX + name for name in chat.SCREEN_TOOLS}
                        <= set(client.options.allowed_tools))
        self.assertIn(config.V3_SCREEN_PARAGRAPH, client.options.system_prompt)
        self.assertEqual(client.options.system_prompt.count(config.V3_SCREEN_DIRECT_PARAGRAPH), 1)
        self.assertEqual(client.results[-1][1], "1. example.exe - Example (in front)")
        self.assertEqual(self.ledger.threads(), [])
        self.t3.start.assert_not_called()



class DriveCodeScrubCheck(unittest.TestCase):
    """From the independent review: the first version went by shape and let one code in about
    1,500 through (no digit), and blanked ordinary long file names."""

    def scrub(self, text):
        from jarvis.v3.work_status import scrub_drive_messages

        (_, result), = scrub_drive_messages([("assistant", text)])
        return result

    def test_every_remembered_code_is_blanked_whatever_its_characters(self):
        import base64

        from jarvis.v3.work_status import remember_drive_code

        codes = [base64.urlsafe_b64encode(bytes(32)).decode().rstrip("="),  # letters only
                 "Ab1" * 14 + "A", "-" * 43, "fake-code"]
        for code in codes:
            remember_drive_code(code)
        for code in codes:
            with self.subTest(code=code):
                self.assertEqual(self.scrub(f"Driving code: {code}"), "Driving code: [driving code]")
                self.assertEqual(self.scrub(f"export JARVIS_COMPUTER_CODE={code}\nDone, {code}."),
                                 "export JARVIS_COMPUTER_CODE=[driving code]\nDone, [driving code].")

    def test_a_code_split_by_characters_with_no_width_is_blanked_whole(self):
        from jarvis.v3 import fastpath
        from jarvis.v3.work_status import remember_drive_code

        code = "Zx9" * 14 + "Q"
        remember_drive_code(code)
        for gap in ("\u200b", "\u200d", "\u2060", "\ufeff", "\u00ad"):
            with self.subTest(gap=repr(gap)):
                split = code[:21] + gap + code[21:]
                result = self.scrub(f"I used {split} as told.")
                self.assertEqual(result, "I used [driving code] as told.")
                self.assertNotIn(code, fastpath.card_text(result, limit=None))

    def test_ordinary_text_is_left_alone(self):
        plain = ("DailySalesReport2026ForNorthAmericaOperations.xlsx and "
                 "test_a_window_that_takes_the_front_later_gets_no_click_or_wheel, see https://example.invalid/a/b")
        self.assertEqual(self.scrub(plain), plain)


if __name__ == "__main__":
    unittest.main()
