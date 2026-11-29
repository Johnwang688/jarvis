"""File safety and grant revocation while the computer action log is in use."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from jarvis.v3.computer import ComputerActionLog, ComputerDrive, ComputerError
from tests.v3.computer_act_check import A, FakeDesktop, row


class ComputerLogCheck(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "computer_actions.jsonl"
        self.log = ComputerActionLog(self.root)

    def fake_drive(self):
        desktop = FakeDesktop([row(A, front=True, app="Fake App", title="Fake Window")])
        drive = ComputerDrive(desktop, enabled=lambda: True, log=self.log)
        return desktop, drive, drive.start()

    def records(self):
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text(encoding="ascii").splitlines()]

    def assert_failure_record(self, op, state, stage, detail, **fields):
        records = self.records()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertRegex(record.pop("id"), r"^[0-9a-f]{32}$")
        self.assertEqual(datetime.fromisoformat(record.pop("at")).tzinfo, timezone.utc)
        self.assertEqual(record, dict(op=op, state=state, stage=stage, detail=detail, **fields))
        self.path.unlink()

    def test_refused_probe_logs_click_and_scroll_once(self):
        desktop, drive, code = self.fake_drive()
        drive.screenshot(code)
        reason = "Refused: The requested control is protected."
        desktop.fail["window_probe"] = reason
        for op, tail, fields in (("click", (), {}), ("scroll", (-3,), {"amount": -3})):
            with self.subTest(op=op), self.assertRaises(ComputerError) as caught:
                getattr(drive, op)(code, 5, 6, *tail)
            self.assertEqual(str(caught.exception), reason)
            self.assert_failure_record(op, "refused", "probe", reason, app="Fake App",
                                       title="Fake Window", x=5, y=6, **fields)
        self.assertEqual([op for op, _ in desktop.calls],
                         ["windows", "window_screenshot", "window_probe", "window_probe"])

    def test_mouse_checks_log_once_with_only_known_metadata(self):
        _, drive, code = self.fake_drive()
        with self.assertRaises(ComputerError):
            drive.click(code, 1, 2)
        self.assert_failure_record("click", "failed", "check", "Take a screenshot before using coordinates.",
                                   x=1, y=2)
        old = drive.screenshot(code, private=True)["shot"]
        drive.screenshot(code, private=True)
        with self.assertRaises(ComputerError):
            drive.click(code, 1, 2, shot=old)
        self.assert_failure_record("click", "failed", "check",
                                   "A newer screenshot or window list replaced the one this action used. Look again.",
                                   x=1, y=2)
        drive.screenshot(code)
        with self.assertRaises(ComputerError):
            drive.click(code, 800, 5)
        self.assert_failure_record("click", "failed", "check",
                                   "Use whole-number coordinates inside the latest screenshot.",
                                   app="Fake App", title="Fake Window", x=800, y=5)
        with self.assertRaises(ComputerError):
            drive.scroll(code, 1, 2, True)
        self.assert_failure_record("scroll", "failed", "check",
                                   "Use a signed scroll amount of 1 to 100 wheel notches.",
                                   app="Fake App", title="Fake Window", x=1, y=2)
        drive.stop()
        with self.assertRaises(ComputerError):
            drive.click(code, 1, 2)
        self.assert_failure_record("click", "failed", "check",
                                   "The desktop driving code is invalid or expired.", x=1, y=2)

    def test_numeric_metadata_omits_nonints_and_unserializable_ints(self):
        _, drive, code = self.fake_drive()
        with self.assertRaises(ComputerError):
            drive.front(code, True)
        self.assert_failure_record("front", "failed", "check", "List windows before selecting one.")
        for y in (object(), float("inf"), "2", 2.0, 10**10000):
            with self.assertRaises(ComputerError):
                drive.click(code, True, y)
            self.assert_failure_record("click", "failed", "check",
                                       "Take a screenshot before using coordinates.")

    def test_front_look_and_list_failures_log_once(self):
        desktop, drive, code = self.fake_drive()
        with self.assertRaises(ComputerError):
            drive.front(code, 1)
        self.assert_failure_record("front", "failed", "check", "List windows before selecting one.", n=1)
        desktop.windows[0]["front"] = False
        with self.assertRaises(ComputerError):
            drive.screenshot(code)
        self.assert_failure_record("screenshot", "failed", "check",
                                   "There is no single front window available to capture.")
        desktop.windows[0]["front"] = True
        desktop.fail["window_screenshot"] = "Refused: The window moved."
        with self.assertRaises(ComputerError):
            drive.screenshot(code)
        self.assert_failure_record("screenshot", "refused", "bridge", "Refused: The window moved.",
                                   app="Fake App", title="Fake Window")
        desktop.fail["windows"] = "Refused: Cannot list windows."
        with self.assertRaises(ComputerError):
            drive.windows(code)
        self.assert_failure_record("windows", "refused", "bridge", "Refused: Cannot list windows.")

    def test_successful_look_and_list_do_not_log(self):
        _, drive, code = self.fake_drive()
        drive.screenshot(code)
        drive.windows(code)
        self.assertFalse(self.path.exists())

    def test_refused_click_keeps_its_existing_start_and_outcome_pair(self):
        desktop, drive, code = self.fake_drive()
        drive.screenshot(code)
        reason = "Refused: The pointer moved."
        desktop.fail["window_click"] = reason
        with self.assertRaises(ComputerError):
            drive.click(code, 5, 6)
        start, outcome = self.records()
        self.assertEqual((start["op"], start["state"]), ("click", "start"))
        self.assertEqual(outcome, {"id": start["id"], "at": outcome["at"], "state": "refused", "detail": reason})

    def test_typing_writes_only_metadata_even_if_the_title_or_bridge_echoes_text(self):
        desktop, drive, code = self.fake_drive()
        marker = "fake-typing-privacy-marker"
        desktop.windows[0]["title"] = marker
        drive.screenshot(code)
        drive.type(code, marker)
        desktop.fail["window_type_focus"] = f"Refused: fake bridge echo {marker}"
        with self.assertRaises(ComputerError):
            drive.type(code, marker, enter=True)
        self.assertEqual([fields["text"] for op, fields in desktop.calls if op == "window_type_focus"],
                         [marker, marker])
        self.assertNotIn(marker, self.path.read_text(encoding="ascii"))
        start, done, retry, refused = self.records()
        for record, enter in ((start, False), (retry, True)):
            self.assertEqual((record["op"], record["state"], record["length"], record["enter"]),
                             ("type", "start", len(marker), enter))
        self.assertEqual((done["id"], done["state"]), (start["id"], "done"))
        self.assertEqual((refused["id"], refused["state"]), (retry["id"], "refused"))

    def test_key_logs_names_and_outcome(self):
        desktop, drive, code = self.fake_drive()
        drive.screenshot(code)
        self.assertEqual(drive.key(code, ["Ctrl", "a"]), {"keys": ["ctrl", "a"]})
        start, done = self.records()
        self.assertEqual((start["op"], start["keys"]), ("key", ["ctrl", "a"]))
        self.assertEqual((done["id"], done["state"]), (start["id"], "done"))
        self.assertEqual(desktop.calls[-1][0], "window_key")

    def test_typing_requires_a_writable_start_record(self):
        desktop, drive, code = self.fake_drive()
        drive.screenshot(code)
        desktop.calls.clear()
        self.path.mkdir()
        with self.assertRaisesRegex(ComputerError, "Could not write"):
            drive.type(code, "example")
        self.assertEqual(desktop.calls, [])

    def test_unwritable_log_does_not_replace_refused_probe_reason(self):
        desktop, drive, code = self.fake_drive()
        drive.screenshot(code)
        reason = "Refused: The requested control is protected."
        desktop.fail["window_probe"] = reason
        self.path.mkdir()
        with self.assertRaises(ComputerError) as caught:
            drive.click(code, 5, 6)
        self.assertEqual(str(caught.exception), reason)
        self.assertNotIn("window_click", [op for op, _ in desktop.calls])

    def test_start_write_failure_is_logged_when_possible_without_sending_input(self):
        desktop = FakeDesktop([row(A, front=True, app="Fake App", title="Fake Window")])

        def log(record):
            if record["state"] == "start":
                raise OSError("Example write failure.")
            self.log(record)

        drive = ComputerDrive(desktop, enabled=lambda: True, log=log)
        code = drive.start()
        drive.screenshot(code)
        reason = "Could not write the desktop action log."
        with self.assertRaises(ComputerError) as caught:
            drive.click(code, 5, 6)
        self.assertEqual(str(caught.exception), reason)
        self.assert_failure_record("click", "failed", "log", reason, x=5, y=6,
                                   app="Fake App", title="Fake Window")
        self.assertNotIn("window_click", [op for op, _ in desktop.calls])

    def test_grant_ending_between_probe_and_start_is_logged(self):
        desktop, drive, code = self.fake_drive()
        drive.screenshot(code)
        reason = "The desktop driving grant ended."
        # Allow both grant checks in the probe, then fail the check before start.
        with patch.object(drive, "_current", side_effect=[True, True, False]):
            with self.assertRaises(ComputerError) as caught:
                drive.click(code, 5, 6)
        self.assertEqual(str(caught.exception), reason)
        self.assert_failure_record("click", "failed", "check", reason, x=5, y=6,
                                   app="Fake App", title="Fake Window")
        self.assertNotIn("window_click", [op for op, _ in desktop.calls])

    def test_details_are_redacted_before_truncation_and_encoded_as_ascii(self):
        desktop, drive, code = self.fake_drive()
        shot = drive.screenshot(code)["shot"]
        split_code = code[:12] + "\u200b" + code[12:]
        reason = f"Refused: {code} {split_code} {shot} {A} " + ("é" * 220)
        expected = ("Refused: [redacted] [redacted] [redacted] [redacted] " + ("é" * 220))[:200]
        desktop.fail["window_probe"] = reason
        with self.assertRaises(ComputerError) as caught:
            drive.click(code, 5, 6)
        self.assertEqual(str(caught.exception), reason)
        raw = self.path.read_bytes()
        self.assertTrue(raw.isascii())
        for secret in (code, shot, A):
            self.assertNotIn(secret.encode("ascii"), raw)
        self.assert_failure_record("click", "refused", "probe", expected,
                                   app="Fake App", title="Fake Window", x=5, y=6)

        desktop.fail = {"window_click": reason}
        desktop.control["name"] = code
        with self.assertRaises(ComputerError):
            drive.click(code, 5, 6)
        start, outcome = self.records()
        self.assertEqual(start["control"]["name"], "[redacted]")
        self.assertEqual(outcome["detail"], expected)

    def test_creates_a_private_file_and_appends_complete_json_lines(self):
        records = [{"id": "fake-action", "state": "start", "title": "Example\nwindow"},
                   {"id": "fake-action", "state": "done", "detail": ""}]
        with patch("jarvis.v3.computer.os.write", wraps=os.write) as write:
            for record in records:
                self.log(record)
            self.assertEqual(write.call_count, 2)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        lines = self.path.read_bytes().splitlines(keepends=True)
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(line.endswith(b"\n") for line in lines))
        self.assertEqual([json.loads(line) for line in lines], records)

    def test_refuses_a_symlink_without_touching_target(self):
        target = self.root / "target"
        target.touch(mode=0o600)
        self.path.symlink_to(target)
        with self.assertRaises(OSError):
            self.log({"state": "start"})
        self.assertEqual(target.read_bytes(), b"")

    def test_refuses_a_group_readable_file(self):
        self.path.touch(mode=0o600)
        self.path.chmod(0o640)
        with self.assertRaises(OSError):
            self.log({"state": "start"})
        self.assertEqual(self.path.read_bytes(), b"")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)

    def test_refuses_a_directory(self):
        self.path.mkdir()
        with self.assertRaises(OSError):
            self.log({"state": "start"})

    def test_refuses_a_file_with_a_different_owner(self):
        info = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=os.getuid() + 1, st_nlink=1)
        with patch("jarvis.v3.computer.os.fstat", return_value=info), self.assertRaises(OSError):
            self.log({"state": "start"})
        self.assertEqual(self.path.read_bytes(), b"")

    def test_stop_can_revoke_a_grant_while_a_start_record_is_written(self):
        writing, release = Event(), Event()

        def blocked_log(record):
            if record["state"] == "start":
                writing.set()
                self.assertTrue(release.wait(timeout=5))
            self.log(record)

        desktop = FakeDesktop([row(A, front=True)])
        drive = ComputerDrive(desktop, enabled=lambda: True, log=blocked_log)
        code = drive.start()
        drive.screenshot(code)
        with ThreadPoolExecutor(max_workers=2) as pool:
            action = pool.submit(drive.click, code, 5, 5)
            try:
                self.assertTrue(writing.wait(timeout=5))
                self.assertTrue(pool.submit(drive.stop).result(timeout=2))
            finally:
                release.set()
            with self.assertRaisesRegex(ComputerError, "grant ended"):
                action.result(timeout=5)
        self.assertNotIn("window_click", [op for op, _ in desktop.calls])
        self.assertEqual([json.loads(line)["state"] for line in self.path.read_bytes().splitlines()],
                         ["start", "failed"])

    def test_already_sent_click_records_success_after_stop(self):
        desktop = FakeDesktop([row(A, front=True)])
        drive = ComputerDrive(desktop, enabled=lambda: True, log=self.log)
        code = drive.start()
        drive.screenshot(code)
        desktop.during = lambda op: drive.stop() if op == "window_click" else None
        self.assertEqual(drive.click(code, 5, 5)["control"], {"name": "Send", "role": "button"})
        self.assertEqual([json.loads(line)["state"] for line in self.path.read_bytes().splitlines()],
                         ["start", "done"])


if __name__ == "__main__":
    unittest.main()
