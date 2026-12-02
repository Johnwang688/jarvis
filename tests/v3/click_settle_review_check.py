"""Review cases for the settle rule: what must still refuse, and what must stay private."""

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from click_settle_check import B, INITIAL, Bridge, SequenceSession
from computer_own_window_check import HELPER, own_window
from computer_popup_check import OTHER, TARGET_HWND
from jarvis.v3 import computer, fastpath
from jarvis.v3.computer import ComputerDrive
from windows.desktopguard import Rect, Refused


class ClickSettleReviewCheck(unittest.TestCase):
    def test_an_observed_surface_switch_refuses_even_if_restored(self):
        bridge = Bridge()
        bridge.after_move(bridge.show_popup)
        bridge.clock.sleep.side_effect = lambda _: setattr(bridge.desktop, "hit", TARGET_HWND)
        with self.assertRaisesRegex(Refused, "pointer or control moved"):
            bridge.call(settle=True, expect=INITIAL)
        bridge.send.assert_not_called()

    def test_acted_never_echoes_private_ids_to_result_or_voice(self):
        for voice in (False, True):
            with self.subTest(voice=voice):
                records = []
                session = SequenceSession([INITIAL], None)
                drive = computer.ComputerDrive(session, enabled=lambda: True, log=records.append)
                code = drive.start()
                shot = drive.screenshot(code, private=voice).get("shot")
                if not voice:
                    shot = drive._grant.screenshot.id
                session.acted = {"name": f"Example {code} {shot}", "role": f"button {B}"}
                if voice:
                    picture = SimpleNamespace(width=800, height=600, window_width=800,
                                              window_height=600, shot=shot)
                    turn = SimpleNamespace(computer=drive, latest_picture=lambda: picture,
                                           picture_is_new=lambda: False)
                    with patch.object(fastpath, "_screen_picture", side_effect=lambda *_, action: action):
                        result = fastpath._screen_mouse(turn, code, lambda: True, op="click", x=1, y=1)
                else:
                    result = drive.click(code, 1, 1)
                self.assertEqual(records[-1]["state"], "done")
                for value in (code, shot, B):
                    self.assertNotIn(value, str(records[-1]))
                leaked = [label for label, value in (("code", code), ("shot", shot), ("window", B))
                          if value in str(result)]
                self.assertEqual(leaked, [])

    def test_stale_bounds_cannot_hide_a_new_mask(self):
        bridge = Bridge()
        clear_mask = Rect(70, 70, 80, 80)
        bridge.mask(clear_mask)

        def describe(_):
            if bridge.describe.call_count == 1:
                bridge.mask(Rect(20, 20, 30, 30))
                return {**bridge.info, "rect": [50, 50, 60, 60]}
            return dict(bridge.info)

        bridge.describe.side_effect = describe
        bridge.clock.sleep.side_effect = lambda _: bridge.mask(clear_mask)
        with self.assertRaises(Refused):
            bridge.call(settle=True)
        bridge.desktop.move_pointer.assert_not_called()
        bridge.send.assert_not_called()

    def test_owner_holds_input_after_pointer_move(self):
        bridge = Bridge()

        def idle():
            if bridge.desktop.move_pointer.called:
                raise Refused("Fake held input.")

        bridge.desktop.require_idle_input.side_effect = idle
        with self.assertRaisesRegex(Refused, "Fake held input"):
            bridge.call(settle=True)
        bridge.send.assert_not_called()

    def test_popup_loses_foreground_after_final_pointer_check(self):
        bridge = Bridge()
        bridge.show_popup()

        def pointer_at(_):
            bridge.desktop.front = OTHER
            return True

        bridge.desktop.pointer_at.side_effect = pointer_at
        with self.assertRaisesRegex(Refused, "target window must be in the foreground"):
            bridge.call(settle=True)
        bridge.send.assert_not_called()

    def test_malformed_acted_control_remains_done(self):
        for label in ([], {}, {"name": "Example", "role": 1}, {"name": "Example", "role": ""}):
            with self.subTest(label=label):
                records = []
                desktop = SequenceSession([INITIAL], label)
                drive = ComputerDrive(desktop, enabled=lambda: True, log=records.append)
                code = drive.start()
                drive.screenshot(code)
                result = drive.click(code, 1, 1)
                self.assertEqual(result["control"], INITIAL)
                self.assertEqual([record["state"] for record in records], ["start", "done"])
                self.assertNotIn("acted", records[-1])

    def test_a_shrinking_or_growing_helper_mask(self):
        for after, clicked in ((Rect(65, 65, 85, 85), True), (Rect(55, 55, 95, 95), False)):
            with self.subTest(after=after):
                bridge = Bridge()
                own_window(bridge.desktop, bounds=Rect(60, 60, 90, 90))
                bridge.after_move(lambda: bridge.desktop.bounds.update({HELPER: after}))
                if clicked:
                    self.assertTrue(bridge.call(settle=True)["clicked"])
                    bridge.send.assert_called_once()
                else:
                    with self.assertRaisesRegex(Refused, "protected areas changed"):
                        bridge.call(settle=True)
                    bridge.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
