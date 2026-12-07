"""Voice screen tools with a fake SDK and a desktop transport that opens no sockets."""

import base64
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from voice_brain_check import Factory, FakeClient, PREFIX, Recorder, script
from jarvis import config, runtime, tools
from jarvis.desktop import DesktopSession
from jarvis.v3 import chat, claude_jobs, fastpath, pc, screen, t3_client
from jarvis.v3.computer import ComputerActionLog, ComputerDrive, ComputerError
from jarvis.v3.voice.claude_brain import ClaudeVoiceBrain, STEP_LIMIT_REPLY


ARGS = {
    "screen_look": {},
    "screen_click": {"x": 640, "y": 160},
    "screen_scroll": {"x": 1279, "y": 319, "amount": -2},
    "screen_type": {"text": "fake-voice-typing-marker"},
    "screen_key": {"keys": ["left"]},
    "screen_windows": {},
    "screen_front": {"n": 1},
}
STOP = "The chat turn is stopping."
REPLACED = "A newer screenshot or window list replaced the one this action used. Look again."


def shot(size):
    buffer = BytesIO()
    Image.new("RGB", size, "navy").save(buffer, "PNG")
    return {"image_b64": base64.b64encode(buffer.getvalue()).decode("ascii"), "size": list(size),
            "shot": "fake-shot", "app": "example.exe", "title": "Example panel"}


class Transport:
    """Drives the actual DesktopSession send gate and reply handling."""

    def __init__(self):
        self.timeline = []
        self.sent = []
        self.after_write = lambda op: None
        self.before_write = lambda: None
        self.faults = {}
        self.shot = shot((2560, 640))
        self.windows = [
            {"window": "fake-a", "app": "exam\u200bple.exe", "title": "Example panel",
             "front": True, "access": "drivable"},
            {"window": "fake-b", "app": "viewer.exe", "title": "Example viewer",
             "front": False, "access": "see_only"},
        ]
        self.control = {"name": "Example\u200b control", "role": "button"}

    def settimeout(self, _timeout):
        self.before_write()

    def write(self, data):
        payload = json.loads(data)
        self.sent.append(payload)
        self.timeline.append(payload["op"])

    def flush(self):
        pass

    def readline(self):
        request = self.sent[-1]
        op = request["op"]
        self.after_write(op)
        if op in self.faults:
            return json.dumps({"id": request["id"], "ok": False, "error": self.faults[op]})
        response = {"windows": {"windows": self.windows}, "window_screenshot": self.shot,
                    "window_probe": self.control}.get(op, {})
        return json.dumps({"id": request["id"], "ok": True, "result": response})


def drive(transport, *, enabled=lambda: True, log=None):
    desktop = DesktopSession(port=0, managed=True)
    desktop._server = SimpleNamespace(getsockname=lambda: ("127.0.0.1", 1))
    desktop._conn = desktop._stream = transport
    desktop._paired = True
    return ComputerDrive(desktop, enabled=enabled, log=log)


class PictureCheck(unittest.TestCase):
    def test_scale_wide_tall_and_small(self):
        for original, size in [((2560, 640), (1280, 320)), ((720, 2880), (320, 1280)),
                               ((90, 120), (90, 120)), ((1, 2560), (1, 1280))]:
            with self.subTest(original=original):
                result = screen.picture(shot(original))
                self.assertEqual((result.width, result.height), size)
                self.assertEqual((result.window_width, result.window_height), original)
                self.assertEqual(result.shot, "fake-shot")
                self.assertEqual((result.app, result.title), ("example.exe", "Example panel"))
                with Image.open(BytesIO(base64.b64decode(result.image_b64))) as png:
                    self.assertEqual((png.format, png.size), ("PNG", size))

    def test_map_pixel_centres_and_reject_invalid_coordinates(self):
        picture = screen.picture(shot((2560, 640)))
        for point, expected in {
            (0, 0): (1, 1), (1279, 0): (2559, 1), (0, 319): (1, 639),
            (1279, 319): (2559, 639), (640, 160): (1281, 321),
        }.items():
            with self.subTest(point=point):
                self.assertEqual(screen.window_point(picture, *point), expected)
        for point in ((-1, 0), (1280, 0), (0, -1), (0, 320), (1.0, 0), (0, False), ("1", 0)):
            with self.subTest(point=point), self.assertRaisesRegex(ComputerError, "whole-number coordinates"):
                screen.window_point(picture, *point)

    def test_invalid_images_and_decode_bound(self):
        valid = shot((5, 10))
        for broken in ({**valid, "image_b64": "aGVsbG8="}, {**valid, "image_b64": "###"},
                       {**valid, "size": [10, 5]}):
            with self.subTest(broken=broken), self.assertRaisesRegex(ComputerError, "invalid screenshot"):
                screen.picture(broken)
        with patch.object(screen.Image, "open") as decode:
            with self.assertRaisesRegex(ComputerError, "invalid screenshot"):
                screen.picture({**valid, "size": [16_385, 1]})
            with self.assertRaisesRegex(ComputerError, "invalid screenshot"):
                screen.picture({**valid, "size": [8_000, 5_001]})
            decode.assert_not_called()


class ScreenToolCheck(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}, clear=True))
        self.transport = Transport()
        self.records = []
        self.enabled = True
        self.computer = drive(self.transport, enabled=lambda: self.enabled, log=self.records.append)
        self.code = self.computer.start()
        self.stopping = Event()
        self.phone = False
        self.picture = None
        self.approve = Mock(side_effect=AssertionError("Screen tools must not ask for approval."))
        self.addCleanup(self.approve.assert_not_called)
        self.binding = fastpath._TurnTools(
            "fake-session", "fake-turn", self.root, self.root / "feed", lambda: 0,
            None, self.stopping.is_set, None, lambda: False, None,
            phone_input=lambda: self.phone, computer=self.computer, origin="voice",
            latest_picture=lambda: self.picture, set_picture=self.set_picture,
            screen_sleep=lambda seconds: self.transport.timeline.append(seconds),
        )
        fastpath.register_tools()

    def set_picture(self, picture):
        self.picture = picture

    def call(self, name):
        token = fastpath._TURN.set(self.binding)
        try:
            with runtime.tools_bound(chat.SCREEN_TOOLS):
                return fastpath.dispatch_chat_tool(name, json.dumps(ARGS[name]), self.approve)
        finally:
            fastpath._TURN.reset(token)

    def assert_failure(self, op, stage, detail, state="failed"):
        self.assertEqual(len(self.records), 1)
        record = self.records.pop()
        self.assertEqual((record["op"], record["stage"], record["detail"], record["state"]),
                         (op, stage, detail, state))
        return record

    def test_stale_shot_is_logged_without_calling_the_bridge(self):
        first = self.computer.screenshot(self.code, private=True)["shot"]
        latest = self.computer.screenshot(self.code, private=True)["shot"]
        self.computer.screenshot(self.code)
        self.assertRegex(first, r"^[0-9a-f]{16}$")
        self.assertNotEqual(first, latest)
        before = self.transport.sent.copy()
        for method, args in ((self.computer.click, (1, 1)), (self.computer.scroll, (1, 1, -1))):
            with self.subTest(method=method.__name__):
                with self.assertRaises(ComputerError) as stale:
                    method(self.code, *args, shot=first)
                self.assertEqual(str(stale.exception), REPLACED)
                self.assertEqual(self.transport.sent, before)
                self.assert_failure(method.__name__, "check", REPLACED)
        self.computer.click(self.code, 1, 1, shot=latest)
        self.computer.scroll(self.code, 1, 1, -1, shot=None)
        self.assertEqual(self.transport.timeline[-4:],
                         ["window_probe", "window_click", "window_probe", "window_scroll"])
        self.assertEqual([row["state"] for row in self.records], ["start", "done"] * 2)

    def test_voice_and_command_line_pictures_do_not_replace_each_other(self):
        # The command-line driver looks at one window; voice then looks at another.
        cli = self.computer.screenshot(self.code)
        self.transport.windows[0]["front"], self.transport.windows[1]["front"] = False, True
        self.transport.windows[1]["access"] = "drivable"
        self.assertNotIn("Error", self.call("screen_look").text)
        self.transport.windows[0]["front"], self.transport.windows[1]["front"] = True, False
        # The command-line click still goes to the window its own screenshot showed.
        self.computer.click(self.code, 1, 1)
        self.assertEqual(self.transport.sent[-1]["op"], "window_click")
        self.assertEqual(self.transport.sent[-1]["window"], "fake-a")
        # A command-line screenshot does not make voice's picture stale, and its id is not voice's.
        self.computer.screenshot(self.code)
        self.assertNotIn("Error", self.call("screen_click").text)
        self.assertEqual([p["window"] for p in self.transport.sent if p["op"] == "window_click"],
                         ["fake-a", "fake-b"])
        with self.assertRaises(ComputerError) as wrong:
            self.computer.click(self.code, 1, 1, shot=cli["shot"])
        self.assertEqual(str(wrong.exception), REPLACED)

    def test_point_chosen_before_the_picture_existed_is_refused(self):
        self.call("screen_look")
        self.binding.picture_is_new = lambda: True
        before = self.transport.sent.copy()
        for name in ("screen_click", "screen_scroll"):
            reason = "The picture changed in this step. Choose the point from the new picture."
            self.assertEqual(self.call(name).text, f"Error: {reason}")
            self.assert_failure(name.removeprefix("screen_"), "voice", reason)
        self.assertEqual(self.transport.sent, before)
        self.assertEqual(self.records, [])

    def test_keyboard_needs_a_picture_from_an_earlier_step(self):
        for name in ("screen_type", "screen_key"):
            self.assertEqual(self.call(name).text, "Error: Look at the screen first.")
            self.assert_failure(name.removeprefix("screen_"), "voice", "Look at the screen first.")
        self.call("screen_look")
        self.binding.picture_is_new = lambda: True
        before = self.transport.sent.copy()
        for name in ("screen_type", "screen_key"):
            reason = "The picture changed in this step. Check it before sending keyboard input."
            self.assertEqual(self.call(name).text, f"Error: {reason}")
            self.assert_failure(name.removeprefix("screen_"), "voice", reason)
        self.assertEqual(self.transport.sent, before)

    def test_keyboard_stays_bound_to_the_voices_picture(self):
        self.call("screen_look")
        self.transport.windows[0]["front"], self.transport.windows[1]["front"] = False, True
        self.computer.screenshot(self.code)
        result = self.call("screen_type")
        self.assertEqual(result.text, "Typed text. Picture 1280x320.")
        self.assertIsNotNone(result.image_b64)
        typed, = (request for request in self.transport.sent if request["op"] == "window_type_focus")
        self.assertEqual((typed["window"], typed["text"], typed["enter"]),
                         ("fake-a", ARGS["screen_type"]["text"], False))

    def test_keyboard_refuses_replaced_pictures_and_stopped_grants(self):
        self.call("screen_look")
        self.computer.screenshot(self.code, private=True)
        before = self.transport.sent.copy()
        self.assertEqual(self.call("screen_type").text, f"Error: {REPLACED}")
        with self.assertRaisesRegex(ComputerError, "Take a screenshot"):
            self.computer.type(self.code, "example")
        self.assertEqual(self.transport.sent, before)
        self.computer.screenshot(self.code)
        before = self.transport.sent.copy()
        self.computer.stop()
        with self.assertRaisesRegex(ComputerError, "invalid or expired"):
            self.computer.type(self.code, "example")
        self.assertEqual(self.transport.sent, before)

    def test_send_gate_refuses_typing_if_the_screenshot_was_replaced(self):
        self.computer.screenshot(self.code)
        self.transport.timeline.clear()

        def replace_picture_at_last_check():
            # A screenshot attempt clears this slot before it waits for the bridge.
            with self.computer._lock:
                self.computer._grant.screenshot = None

        self.transport.before_write = replace_picture_at_last_check
        with self.assertRaisesRegex(ComputerError, "replaced"):
            self.computer.type(self.code, "example")
        self.assertEqual(self.transport.timeline, [])

    def test_phone_refused_first_for_all_tools(self):
        self.phone = True
        self.enabled = False
        self.stopping.set()
        for name in ARGS:
            with self.subTest(name=name):
                reason = f"Refused: {pc.PHONE_REFUSAL}"
                self.assertEqual(self.call(name).text, reason)
                op = "screenshot" if name == "screen_look" else name.removeprefix("screen_")
                self.assert_failure(op, "voice", reason, state="refused")
        self.assertFalse(self.transport.sent)

    def test_not_ready_refuses_all_tools_before_stopping(self):
        self.stopping.set()
        code = self.enterContext(patch.object(self.computer, "thread_code", wraps=self.computer.thread_code))
        for status in ("enabled", "driving", "bridge"):
            ready = dict.fromkeys(("enabled", "driving", "bridge"), True)
            ready[status] = False
            with patch.object(self.computer, "status", return_value=ready):
                for name in ARGS:
                    with self.subTest(status=status, name=name):
                        self.assertEqual(self.call(name).text, fastpath._SCREEN_OFF)
                        op = "screenshot" if name == "screen_look" else name.removeprefix("screen_")
                        self.assert_failure(op, "voice", fastpath._SCREEN_OFF.removeprefix("Error: "))
        code.assert_not_called()
        self.assertFalse(self.transport.sent)

    def test_stopping_refuses_all_tools(self):
        self.stopping.set()
        for name in ARGS:
            with self.subTest(name=name):
                self.assertEqual(self.call(name).text, f"Error: {STOP}")
                op = "screenshot" if name == "screen_look" else name.removeprefix("screen_")
                self.assert_failure(op, "voice", STOP)
        self.assertFalse(self.transport.sent)

    def test_look_windows_and_front_use_the_current_grant(self):
        code = self.enterContext(patch.object(self.computer, "thread_code", wraps=self.computer.thread_code))
        looked = self.call("screen_look")
        self.assertEqual(looked.text, "Window in front: example.exe - Example panel. Picture 1280x320.")
        self.assertTrue(looked.image_b64)
        self.assertEqual(self.picture.image_b64, "")
        latest = self.picture
        windows = self.call("screen_windows")
        self.assertEqual(windows.text, "1. example.exe - Example panel (in front)\n"
                                       "2. viewer.exe - Example viewer (see only)")
        self.assertIsNone(windows.image_b64)
        self.assertIs(self.picture, latest)
        raised = self.call("screen_front")
        self.assertEqual(raised.text, "Brought example.exe - Example panel to the front. Picture 1280x320.")
        self.assertTrue(raised.image_b64)
        self.assertIsNot(self.picture, latest)
        self.assertEqual(self.transport.timeline[-4:], ["window_front", 0.4, "windows", "window_screenshot"])
        self.assertEqual(code.call_count, 3)

    def test_click_and_scroll_send_scaled_point_and_shot_then_wait(self):
        self.call("screen_look")
        checks = (
            ("click", (1281, 321), (), "Clicked Example control (button)"),
            ("scroll", (2559, 639), (-2,), "Scrolled -2 at Example control (button)"),
        )
        for op, point, tail, description in checks:
            latest = self.picture
            method = getattr(self.computer, op)
            with patch.object(self.computer, op, wraps=method) as act:
                result = self.call("screen_" + op)
            self.assertEqual(act.call_args.args, (self.code, *point, *tail))
            self.assertTrue(act.call_args.kwargs["wanted"]())
            self.assertEqual(act.call_args.kwargs["shot"], latest.shot)
            self.assertEqual(result.text, f"{description} in example.exe - Example panel. Picture 1280x320.")
            self.assertTrue(result.image_b64)
            self.assertNotEqual(latest.shot, self.picture.shot)
            self.assertEqual(self.transport.timeline[-5:],
                             ["window_probe", "window_" + op, 0.4, "windows", "window_screenshot"])

    def test_click_and_scroll_need_a_picture(self):
        for name in ("screen_click", "screen_scroll"):
            self.assertEqual(self.call(name).text, "Error: Look at the screen first.")
            self.assert_failure(name.removeprefix("screen_"), "voice", "Look at the screen first.")
        self.assertFalse(self.transport.sent)

    def test_outside_picture_is_logged_without_using_picture_pixels_as_window_coordinates(self):
        self.call("screen_look")
        before = self.transport.sent.copy()
        with patch.dict(ARGS, screen_click={"x": 1280, "y": 10}):
            reason = "Use whole-number coordinates inside the latest picture."
            self.assertEqual(self.call("screen_click").text, f"Error: {reason}")
        record = self.assert_failure("click", "voice", reason)
        self.assertNotIn("x", record)
        self.assertNotIn("y", record)
        self.assertEqual(self.transport.sent, before)

    def test_probe_refusal_through_voice_is_logged_once_in_window_coordinates(self):
        self.call("screen_look")
        reason = "Refused: The requested control is protected."
        self.transport.faults["window_probe"] = reason
        self.assertEqual(self.call("screen_click").text, reason)
        record = self.assert_failure("click", "probe", reason, state="refused")
        self.assertEqual((record["x"], record["y"]), (1281, 321))

    def test_grant_lost_between_readiness_and_code_lookup_is_logged(self):
        reason = "Desktop driving is off."
        with patch.object(self.computer, "thread_code", side_effect=ComputerError(reason)):
            self.assertEqual(self.call("screen_windows").text, f"Error: {reason}")
        self.assert_failure("windows", "voice", reason)
        self.assertFalse(self.transport.sent)

    def test_picture_decode_failure_after_capture_is_logged_once(self):
        self.transport.shot["image_b64"] = "aGVsbG8="
        reason = "The desktop bridge returned an invalid screenshot."
        self.assertEqual(self.call("screen_look").text, f"Error: {reason}")
        self.assert_failure("screenshot", "voice", reason)

    def test_failed_second_look_keeps_action_sentence_and_drops_picture(self):
        self.call("screen_look")
        self.transport.faults["window_screenshot"] = "Example capture failed."
        result = self.call("screen_click")
        self.assertEqual(result.text, "Clicked Example control (button) in example.exe - Example panel. "
                                      "Could not look again: Example capture failed.")
        self.assertIsNone(result.image_b64)
        self.assertIsNone(self.picture)
        self.assertEqual([r["state"] for r in self.records], ["start", "done", "failed"])
        self.assertEqual((self.records[-1]["op"], self.records[-1]["stage"], self.records[-1]["detail"]),
                         ("screenshot", "bridge", "Example capture failed."))

    def test_computer_error_and_unexpected_error_text(self):
        self.transport.faults["windows"] = "Example list failed."
        self.assertEqual(self.call("screen_look").text, "Error: Example list failed.")
        self.transport.faults["windows"] = "Refused: Example refusal."
        self.assertEqual(self.call("screen_windows").text, "Refused: Example refusal.")
        self.records.clear()
        with patch.object(self.computer, "windows", side_effect=RuntimeError("private fixture detail")):
            self.assertEqual(self.call("screen_windows").text, "Error: Tool could not complete.")
        # The log keeps the kind of error and never its text.
        self.assert_failure("windows", "voice", "Tool could not complete. (RuntimeError)")

    def test_labels_strip_invisible_characters_and_limit_length(self):
        self.transport.windows[0]["title"] = "Example\u200b " + ("x" * 250)
        result = self.call("screen_look")
        label = result.text.removeprefix("Window in front: example.exe - ").split(". Picture")[0]
        self.assertTrue(label.startswith("Example "))
        self.assertEqual(len(label), 200)
        self.assertNotIn("\u200b", label)

    def test_stop_during_wait_prevents_a_post_action_look(self):
        self.call("screen_look")

        def cancel(seconds):
            self.transport.timeline.append(seconds)
            self.stopping.set()

        self.binding.screen_sleep = cancel
        result = self.call("screen_scroll")
        self.assertEqual(result.text, "Scrolled -2 at Example control (button) in example.exe - Example panel. "
                                      f"Could not look again: {STOP}")
        self.assertIsNone(self.picture)
        self.assertIsNone(result.image_b64)
        self.assertEqual(self.transport.timeline[-3:], ["window_probe", "window_scroll", 0.4])
        self.assertEqual([r["state"] for r in self.records], ["start", "done", "failed"])
        self.assertEqual((self.records[-1]["op"], self.records[-1]["stage"], self.records[-1]["detail"]),
                         ("screenshot", "voice", STOP))

    def test_initial_wanted_check_stops_input_after_probe(self):
        for op, args in (("click", (1, 1)), ("scroll", (1, 1, -1))):
            for bound in (True, False):
                with self.subTest(op=op, wanted=bound):
                    self.stopping.clear()
                    self.computer.screenshot(self.code)
                    self.transport.timeline.clear()
                    self.records.clear()
                    self.transport.after_write = lambda request: (
                        self.stopping.set() if request == "window_probe" else None)
                    wanted = (lambda: not self.stopping.is_set()) if bound else None
                    act = lambda: getattr(self.computer, op)(self.code, *args, wanted=wanted)
                    if bound:
                        with self.assertRaisesRegex(ComputerError, STOP):
                            act()
                    else:
                        act()
                    self.assertEqual(self.transport.timeline,
                                     ["window_probe"] if bound else ["window_probe", "window_" + op])
                    self.assertEqual([row["state"] for row in self.records],
                                     ["start", "failed" if bound else "done"])
                    self.transport.after_write = lambda request: None

    def test_send_gate_rechecks_wanted_before_writing_front(self):
        self.computer.windows(self.code)
        for bound in (True, False):
            with self.subTest(wanted=bound):
                self.stopping.clear()
                self.transport.before_write = self.stopping.set
                self.transport.timeline.clear()
                self.records.clear()
                if bound:
                    with self.assertRaisesRegex(ComputerError, STOP):
                        self.computer.front(self.code, 1, wanted=lambda: not self.stopping.is_set())
                else:
                    self.computer.front(self.code, 1)
                self.assertTrue(self.stopping.is_set())
                self.assertEqual(self.transport.timeline, [] if bound else ["window_front"])
                self.assertEqual([row["state"] for row in self.records],
                                 ["start", "failed" if bound else "done"])

    def test_send_gate_rechecks_wanted_before_writing_type(self):
        self.computer.screenshot(self.code)
        self.transport.timeline.clear()
        self.transport.before_write = self.stopping.set
        with self.assertRaisesRegex(ComputerError, STOP):
            self.computer.type(self.code, "example", wanted=lambda: not self.stopping.is_set())
        self.assertTrue(self.stopping.is_set())
        self.assertEqual(self.transport.timeline, [])
        self.assertEqual([row["state"] for row in self.records], ["start", "failed"])

    def test_stop_after_window_list_prevents_capture(self):
        for bound in (True, False):
            with self.subTest(wanted=bound):
                self.stopping.clear()
                self.transport.timeline.clear()
                self.transport.after_write = lambda op: self.stopping.set() if op == "windows" else None
                if bound:
                    with self.assertRaisesRegex(ComputerError, STOP):
                        self.computer.screenshot(self.code, wanted=lambda: not self.stopping.is_set())
                else:
                    self.computer.screenshot(self.code)
                self.assertEqual(self.transport.timeline, ["windows"] if bound else ["windows", "window_screenshot"])

    def test_input_already_written_keeps_its_outcome(self):
        self.computer.screenshot(self.code)
        self.transport.after_write = lambda op: self.stopping.set() if op == "window_click" else None
        result = self.computer.click(self.code, 1, 1, wanted=lambda: not self.stopping.is_set())
        self.assertTrue(self.stopping.is_set())
        self.assertEqual(result["control"]["role"], "button")
        self.assertEqual(self.records[-1]["state"], "done")


class CapturingClient(FakeClient):
    async def call(self, name, args):
        self.results.append((name, await self.rpc("tools/call", name=name, arguments=args)))


class CapturingBrain(ClaudeVoiceBrain):
    def _dispatch(self, session, *args):
        self.fixture_session = session
        return super()._dispatch(session, *args)


class VoiceScreenCheck(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.root / "data"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}, clear=True))
        self.enterContext(patch.object(config, "GOOGLE_TOKEN_PATH", self.root / "absent-token"))
        self.enterContext(patch.object(t3_client, "resolve", return_value="/example/bin/fake-t3"))
        self.enterContext(patch.object(claude_jobs, "resolve_native_cli", return_value="/example/bin/fake-claude"))
        self.enterContext(patch.object(claude_jobs, "cli_version_status", return_value="ok"))
        spawn = self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("real child process")))
        self.addCleanup(spawn.assert_not_called)
        self.transport = Transport()
        self.computer = drive(self.transport, log=ComputerActionLog(self.data))
        self.code = self.computer.start()
        self.factory = Factory()
        self.events = Recorder()
        self.broker = Mock()
        self.broker.ask.side_effect = AssertionError("Screen tools must not ask for approval.")
        self.addCleanup(self.broker.ask.assert_not_called)
        self.work = SimpleNamespace(plan_screen_task=lambda: None, plan_delegate=lambda: None, projects=list)

    def start(self, *, computer=True):
        def client_factory(options):
            client = CapturingClient(options, self.factory)
            self.factory.clients.append(client)
            return client

        self.brain = CapturingBrain(self.data, approvals=self.broker, work=self.work,
                                    computer=self.computer if computer else None,
                                    client_factory=client_factory, screen_sleep=lambda _: None)
        self.addCleanup(self.brain.close)
        self.brain.subscribe(self.events)
        self.assertTrue(self.brain.warm())
        return self.factory.clients[-1]

    def send(self, text="Example walk-through.", *, fresh_after=600):
        return self.brain.send(text, steer=True, input_id="fake-input", fresh_after=fresh_after)

    def run_steps(self, *calls, fresh_after=600):
        self.factory.scripts.append(script(*(("", [call]) for call in calls)))
        turn = self.send(fresh_after=fresh_after)
        return self.events.wait("reply", turn=turn)

    def test_voice_results_events_privacy_and_taint(self):
        client = self.start()
        session_started = self.run_steps(*ARGS.items())
        self.assertTrue(self.brain.fixture_session.outside_text)
        self.assertIn("no-session-persistence", client.options.extra_args)
        results = dict(client.results)
        pictures = []
        for name, _args in ARGS.items():
            response = results[name]
            self.assertFalse(response["isError"])
            content = response["content"]
            if name == "screen_windows":
                self.assertEqual(content, [{"type": "text", "text":
                    "1. example.exe - Example panel (in front)\n2. viewer.exe - Example viewer (see only)"}])
            else:
                self.assertEqual([part["type"] for part in content], ["text", "image"])
                self.assertEqual(content[1]["mimeType"], "image/png")
                pictures.append(content[1]["data"])
            self.assertNotIn(self.code, json.dumps(response))

        completed = [event for event in self.events.events if event["kind"] == "tool_end"
                     and event["turn"] == session_started["turn"]]
        self.assertEqual([(e["name"], e["summary"], e["changes_state"]) for e in completed], [
            ("screen_look", "Looked at the screen.", False),
            ("screen_click", "Clicked on the screen.", True),
            ("screen_scroll", "Scrolled the screen.", True),
            ("screen_type", "Typed on the screen.", True),
            ("screen_key", "Pressed keys on the screen.", True),
            ("screen_windows", "Listed the windows.", False),
            ("screen_front", "Switched windows.", True),
        ])
        self.assertFalse(any(e["kind"] == "approval_pending" for e in self.events.events))
        event_text = json.dumps(self.events.events)
        self.assertNotIn("Example panel", event_text)
        self.assertNotIn("Example control", event_text)
        files = [path for path in self.data.rglob("*") if path.is_file()]
        self.assertIn(self.data / "computer_actions.jsonl", files)
        text_blocks = json.dumps([part for response in results.values() for part in response["content"]
                                  if part["type"] == "text"])
        for data in (self.code, *pictures, self.transport.shot["image_b64"], ARGS["screen_type"]["text"]):
            self.assertTrue(data not in event_text, "Screen data reached a voice event.")
            self.assertTrue(data not in text_blocks, "Screen data reached model-visible text.")
            for path in files:
                self.assertTrue(data.encode("ascii") not in path.read_bytes(), "Screen data reached disk.")

    def test_look_alone_taints_a_clean_session(self):
        self.start()
        self.run_steps(("screen_look", {}))
        self.assertTrue(self.brain.fixture_session.outside_text)

    def test_picture_survives_turns_and_is_cleared_by_fresh_session(self):
        client = self.start()
        self.run_steps(("screen_look", {}))
        self.run_steps(("screen_click", ARGS["screen_click"]))
        self.assertFalse(client.results[-1][1]["isError"])
        self.run_steps(("screen_click", ARGS["screen_click"]), fresh_after=0)
        fresh = self.factory.clients[-1]
        self.assertIsNot(fresh, client)
        self.assertEqual(fresh.results[-1][1]["content"],
                         [{"type": "text", "text": "Error: Look at the screen first."}])

    def test_desk_and_phone_tool_lists_match_the_previous_lists(self):
        common = {"get_datetime", "vault_list", "vault_read", "vault_search", "index_search",
                  "skill_view", "skill_names", "brief_post", "vault_add", "vault_patch",
                  "vault_archive", "app_open", "folder_open", "link_open", "delegate"}
        desk = sorted(common | {"screen_task"})
        phone = sorted(common)
        self.assertEqual(chat.available_tools(gated=True, work=self.work), desk)
        self.assertEqual(chat.available_tools(gated=True, work=self.work, phone=True), phone)
        client = self.start(computer=False)
        self.assertEqual(client.options.allowed_tools, [PREFIX + name for name in desk])
        self.assertIn(config.V3_SCREEN_PARAGRAPH, client.options.system_prompt)
        self.assertNotIn(config.V3_SCREEN_DIRECT_PARAGRAPH, client.options.system_prompt)

    def test_voice_with_drive_offers_direct_tools_and_handoff(self):
        client = self.start()
        offered = set(client.options.allowed_tools)
        self.assertEqual(offered & {PREFIX + name for name in ARGS}, {PREFIX + name for name in ARGS})
        self.assertIn(PREFIX + "screen_task", offered)
        self.assertIn(config.V3_SCREEN_DIRECT_PARAGRAPH, client.options.system_prompt)
        self.assertIn(config.V3_SCREEN_PARAGRAPH, client.options.system_prompt)
        all_prompt = config.V3_SCREEN_PARAGRAPH + "\n\n" + config.V3_SCREEN_DIRECT_PARAGRAPH
        self.assertEqual(config.narrow_prompt(all_prompt, ()), "")
        self.assertEqual(config.narrow_prompt(all_prompt, {"screen_task"}), config.V3_SCREEN_PARAGRAPH)
        self.assertEqual(config.narrow_prompt(all_prompt, ARGS), config.V3_SCREEN_DIRECT_PARAGRAPH)
        self.assertEqual(config.narrow_prompt(all_prompt, ARGS.keys() - {"screen_front"}), "")

    def test_voice_without_an_approval_broker_holds_no_screen_tools(self):
        self.broker = None
        client = self.start()
        offered = set(client.options.allowed_tools)
        self.assertEqual(offered & {PREFIX + name for name in ARGS}, set())
        self.assertNotIn(config.V3_SCREEN_DIRECT_PARAGRAPH, client.options.system_prompt)

    def test_second_click_in_one_model_step_is_refused(self):
        self.start()
        self.run_steps(("screen_look", {}))
        click = ("screen_click", ARGS["screen_click"])
        self.factory.scripts.append(script(("", [click, click]), ("", [click])))
        turn = self.send()
        self.events.wait("reply", turn=turn)
        results = [response["content"][0]["text"] for _, response in self.factory.clients[-1].results[-3:]]
        self.assertTrue(results[0].startswith("Clicked "))
        self.assertEqual(results[1], "Error: The picture changed in this step. Choose the point from the new picture.")
        # The next step has seen the new picture, so its click goes out.
        self.assertTrue(results[2].startswith("Clicked "))
        self.assertEqual(self.transport.timeline.count("window_click"), 2)
        records = [json.loads(line) for line in (self.data / "computer_actions.jsonl").read_text().splitlines()]
        self.assertEqual([record["state"] for record in records], ["start", "done", "failed", "start", "done"])
        self.assertEqual((records[2]["op"], records[2]["stage"], records[2]["detail"]),
                         ("click", "voice", results[1].removeprefix("Error: ")))

    def test_screen_step_limit_is_30_and_plain_step_limit_is_8(self):
        self.start()
        unrelated = ("get_datetime", {})
        for screen_call, limit in ((True, 30), (False, 8)):
            with self.subTest(screen=screen_call):
                # A first screen tool in step 8 must be admitted and extend that turn.
                calls = ([unrelated] * 7 + [("screen_look", {})] if screen_call else [])
                event = self.run_steps(*(calls + [unrelated] * 32))
                kinds = self.events.kinds(event["turn"])
                self.assertEqual(event["text"], STEP_LIMIT_REPLY)
                self.assertEqual(kinds.count("step_end"), limit)
                self.assertEqual(kinds.count("tool_start"), limit - 1)
                tool_events = [e for e in self.events.events if e["turn"] == event["turn"]
                               and e["kind"] == "tool_end"]
                if screen_call:
                    self.assertEqual(tool_events[7]["name"], "screen_look")

    def test_spoken_replacement_during_probe_prevents_input(self):
        self.start()
        self.run_steps(("screen_look", {}))
        self.factory.scripts.append(script(("", [("screen_click", ARGS["screen_click"])])))
        self.factory.scripts.append(script())

        def replace_during_probe(op):
            if op == "window_probe":
                self.send("Example interruption.")

        self.transport.after_write = replace_during_probe
        turn = self.send()
        self.events.wait("stopped", turn=turn)
        self.events.wait("reply", count=2)
        self.assertEqual(self.transport.timeline, ["windows", "window_screenshot", "window_probe"])
        records = [json.loads(line) for line in (self.data / "computer_actions.jsonl").read_text().splitlines()]
        self.assertEqual([record["state"] for record in records], ["start", "failed"])
        self.assertEqual(records[-1]["detail"], STOP)


if __name__ == "__main__":
    unittest.main()
