from contextlib import closing
from dataclasses import replace
from threading import Event
import unittest
from unittest.mock import patch

from voice_popup_check import FakeWin32, SAMPLES, drawing, popup


class PausedPaint(FakeWin32):
    def __init__(self):
        super().__init__()
        self.paint_started = Event()
        self.resume_paint = Event()
        self.pause_next = False

    def paint(self, position, dimensions, data):
        if self.pause_next:
            self.pause_next = False
            self.paint_started.set()
            if not self.resume_paint.wait(2):
                raise AssertionError("test did not release paint")
        super().paint(position, dimensions, data)


def button_pair(state, position, action="approve"):
    left, top, right, bottom = dict(drawing._layout(state, 1.5, 470, ()).buttons)[action]
    x, y = position[0] + (left + right) // 2, position[1] + (top + bottom) // 2
    return (0, popup.WM_LBUTTONDOWN, x, y), (0, popup.WM_LBUTTONUP, x, y)


class Click(unittest.TestCase):
    def test_click_queued_before_replacement_is_painted_cannot_answer_it(self):
        fake = PausedPaint()
        received = []
        self.enterContext(patch.object(popup, "monotonic", return_value=100.0))
        window = popup.Popup(received.append, win32=fake)
        self.addCleanup(window.close)
        self.addCleanup(fake.resume_paint.set)
        old = replace(SAMPLES["asking"], line="Apply the first change?")
        new = replace(old, line="Apply the other change?")
        window.set(old, expires_in=30)
        position, _, _ = fake.until("paint")
        fake.sync()
        fake.pause_next = True
        window.set(new, expires_in=30)
        self.assertTrue(fake.paint_started.wait(2))
        # The old frame is still visible. Both physical events wait for the pump.
        fake.mouse(*button_pair(old, position))
        fake.resume_paint.set()
        self.assertEqual(fake.until("paint")[0], position)
        fake.sync()
        self.assertEqual(received, [])

    def test_zero_remaining_cannot_be_clicked_with_set_state(self):
        fake = FakeWin32()
        received, drops = [], []
        window = popup.Popup(received.append, on_drop=drops.append, win32=fake)
        self.addCleanup(window.close)
        state = replace(SAMPLES["asking"], expires=0)
        window.set(state)
        position, _, _ = fake.until("paint")
        fake.sync()
        for action in ("approve", "deny"):
            with self.subTest(action=action):
                events = button_pair(state, position, action)
                window.set(state)  # A new publication: the drop log is capped for each one.
                fake.sync()
                self.assertFalse(fake.button_at(*events[0][2:]))
                drops.clear()
                fake.mouse(*events)
                fake.sync()
                self.assertEqual((received, drops), ([], ["not clickable"] * 2))
        # Control: the same click on the same card with time left does answer it.
        live = replace(state, expires=1)
        window.set(live)
        self.assertEqual(fake.until("paint")[0], position)
        fake.sync()
        fake.mouse(*button_pair(live, position))
        fake.sync()
        self.assertEqual(received, [{"id": live.id, "digest": live.digest, "decision": "approve"}])

    def test_countdown_card_cannot_be_approved_once_its_time_is_up(self):
        state = SAMPLES["asking"]
        approval = {"id": state.id, "digest": state.digest, "decision": "approve"}
        for at, expected, reasons in ((102.9, [approval], []),
                                      (103.0, [], ["not clickable"] * 2),
                                      (104.0, [], ["not clickable"] * 2)):
            with self.subTest(at=at), patch.object(popup, "monotonic", return_value=100.0) as now:
                fake = FakeWin32()
                received, drops = [], []
                with closing(popup.Popup(received.append, on_drop=drops.append, win32=fake)) as window:
                    window.set(state, expires_in=3)
                    position, _, _ = fake.until("paint")
                    fake.sync()
                    events = button_pair(state, position)
                    self.assertTrue(fake.button_at(*events[0][2:]))
                    now.return_value = at
                    self.assertEqual(fake.button_at(*events[0][2:]) == "approve", bool(expected))
                    fake.mouse(*events)
                    fake.sync()
                    self.assertEqual((received, drops), (expected, reasons))


if __name__ == "__main__":
    unittest.main()
