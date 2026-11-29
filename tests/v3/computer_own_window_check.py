"""A control that reaches under Jarvis's own pop-up can be clicked at a point outside it.

Found 2026-11-28: with the voice pop-up on screen most points of a browser page were refused
("The requested control is protected."), because the page is one control from edge to edge and
the pop-up lies on it. The owner chose to judge the click point for Jarvis's own windows.
"""

import ctypes
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from tests.v2.desktop_guard_check import FakeDesktop, TARGET
from tests.v3.computer_popup_check import FakeInput, load_window_ops
from windows import windowpolicy as policy
from windows.desktopguard import Grant, Guard, MaskedTree, Rect, Refused, require_expected_control
from windows.uiatree import StaleRef
from windows.windowpolicy import Window

HELPER = 20
POPUP = Rect(40, 80, 60, 95)         # Jarvis's own pop-up, lying on the target
CARD = Rect(40, 40, 60, 60)          # an approval card inside the HUD window
PAGE = Rect(0, 10, 100, 100)         # one page-sized control that reaches under both
BUTTON = Rect(5, 12, 20, 20)         # a small control clear of everything
PROTECTED = "The requested control is protected."
PAGE_CONTROL = {"name": "Fake page", "role": "group"}


def own_window(desktop, bounds=POPUP, **changes):
    facts = {"image": "python.exe", "elevated": False, "window_class": "FakeVoicePopup", "own": True}
    desktop.add(HELPER, Window(**{**facts, **changes}), bounds, "")


class OwnWindowGuardCheck(unittest.TestCase):
    def setUp(self):
        self.desktop = FakeDesktop()
        own_window(self.desktop)
        self.guard = Guard(self.desktop)
        self.window = self.guard.windows()[0]["window"]

    def refused(self, message, call):
        with self.assertRaises(Refused) as refused:
            call()
        self.assertEqual(str(refused.exception), message)

    def test_the_grant_says_which_masks_are_jarvis_own_windows(self):
        grant = self.guard.capture(self.window)
        self.assertEqual((grant.masks, grant.own), ((POPUP,), (POPUP,)))

    def test_a_point_outside_the_popup_may_pick_a_control_that_reaches_under_it(self):
        grant = self.guard.capture(self.window)
        for point in ((50, 50), (39, 85), (60, 85), (50, 79), (50, 95), (1, 11)):
            with self.subTest(point=point):
                grant.check_point(point)
                grant.check_control(PAGE, point)

    def test_a_point_on_the_popup_is_refused_whatever_the_control(self):
        grant = self.guard.capture(self.window)
        for point in ((40, 80), (59, 94), (50, 87)):
            with self.subTest(point=point):
                self.refused("The point is in a protected area.", lambda: grant.check_point(point))
                for bounds in (PAGE, POPUP, Rect(45, 82, 55, 90)):
                    with self.assertRaises(Refused):
                        grant.check_control(bounds, point)

    def test_a_control_picked_by_ref_or_focus_keeps_the_whole_rectangle_rule(self):
        grant = self.guard.capture(self.window)
        self.refused(PROTECTED, lambda: grant.check_control(PAGE))
        # A control that only shares an edge with the pop-up still counts, as before.
        self.refused(PROTECTED, lambda: grant.check_control(Rect(30, 82, 40, 90)))
        grant.check_control(BUTTON)

    def test_an_approval_card_keeps_the_whole_rectangle_rule_for_points_too(self):
        desktop = FakeDesktop()
        desktop.hud.add(10)
        desktop.regions[10] = [CARD]
        guard = Guard(desktop)
        guard.set_hud(1)
        grant = guard.capture(guard.windows()[0]["window"])
        self.assertEqual(grant.own, ())
        self.assertEqual(len(grant.masks), 1)
        self.refused(PROTECTED, lambda: grant.check_control(PAGE, (5, 15)))
        grant.check_control(BUTTON, (6, 13))

    def test_a_control_under_both_a_card_and_the_popup_is_refused(self):
        self.desktop.hud.add(10)
        self.desktop.regions[10] = [CARD]
        self.guard.set_hud(1)
        grant = self.guard.capture(self.window)
        self.assertEqual(grant.own, (POPUP,))
        self.assertEqual(len(grant.masks), 2)
        self.refused(PROTECTED, lambda: grant.check_control(PAGE, (5, 15)))
        # Clear of the card, under the pop-up only.
        grant.check_control(Rect(0, 75, 100, 100), (5, 78))

    def test_a_popup_with_exactly_a_cards_rectangle_is_judged_as_the_card(self):
        padded = Rect(CARD.left - policy.MASK_MARGIN, CARD.top - policy.MASK_MARGIN,
                      CARD.right + policy.MASK_MARGIN, CARD.bottom + policy.MASK_MARGIN)
        self.desktop.bounds[HELPER] = padded
        self.desktop.hud.add(10)
        self.desktop.regions[10] = [CARD]
        self.guard.set_hud(1)
        grant = self.guard.capture(self.window)
        self.assertEqual((grant.masks, grant.own), ((padded,), ()))
        self.refused(PROTECTED, lambda: grant.check_control(PAGE, (5, 15)))

    def test_only_an_unelevated_own_window_is_treated_this_way(self):
        for changes in ({"elevated": True}, {"elevated": None}, {"own": False, "image": "1password.exe"}):
            desktop = FakeDesktop()
            own_window(desktop, **changes)
            guard = Guard(desktop)
            with self.subTest(changes=changes), self.assertRaisesRegex(Refused, "protected window"):
                guard.capture(guard.windows()[0]["window"])

    def test_a_window_counted_as_own_because_its_program_is_unreadable_keeps_the_old_rule(self):
        # From the independent review: such a window is masked like a helper, but nothing says
        # it is one.
        for image in (None, "", r"C:\fake\HELPER~1.EXE"):
            desktop = FakeDesktop()
            own_window(desktop, image=image)
            guard = Guard(desktop)
            grant = guard.capture(guard.windows()[0]["window"])
            with self.subTest(image=image):
                self.assertEqual((grant.masks, grant.own), ((POPUP,), ()))
                self.refused(PROTECTED, lambda: grant.check_control(PAGE, (5, 15)))
                self.refused("The point is in a protected area.", lambda: grant.check_point((50, 87)))

    def test_a_grant_built_without_own_windows_is_as_strict_as_before(self):
        grant = Grant(10, TARGET, (POPUP,))
        self.refused(PROTECTED, lambda: grant.check_control(PAGE, (5, 15)))
        self.refused(PROTECTED, lambda: grant.check_control(PAGE))


class OwnWindowBridgeCheck(unittest.TestCase):
    """The same rule through the bridge's probe and click, with fake Win32 calls."""

    def setUp(self):
        self.desktop = FakeDesktop()
        own_window(self.desktop)
        self.guard = Guard(self.desktop)
        window = next(row["window"] for row in self.guard.windows() if row["front"])
        self.context = ("fake-scope", window)
        self.request = {"scope": self.context[0], "window": window, "popups": True, "expect": PAGE_CONTROL}
        self.desktop.require_idle_input = Mock()
        self.desktop.move_pointer = Mock()
        self.desktop.pointer_at = Mock(return_value=True)
        self.desktop.wheel_reversed = Mock(return_value=False)
        self.send = Mock(side_effect=lambda count, *_: count)
        self.bounds = PAGE
        self.ops = load_window_ops(
            _WINDOW_DESKTOP=self.desktop, _WINDOW_GUARD=self.guard, _WINDOW_SCREENSHOTS={self.context: TARGET},
            _WINDOW_REFS={self.context: {"fake-ref": object()}}, Refused=Refused, StaleRef=StaleRef,
            ScreenRect=Rect, MaskedTree=MaskedTree, require_expected_control=require_expected_control,
            _window_backend=lambda _: SimpleNamespace(root=None, describe=self.describe),
            resolve=lambda tree, meta: self.node(), ctypes=ctypes,
            auto=SimpleNamespace(ControlFromPoint=lambda x, y: self.node(),
                                 ControlsAreSame=Mock(return_value=True)),
            WindowsInput=lambda: SimpleNamespace(INPUT=FakeInput, user32=SimpleNamespace(SendInput=self.send)),
        )

    def node(self):
        root = SimpleNamespace(NativeWindowHandle=10, GetParentControl=lambda: None)
        return SimpleNamespace(NativeWindowHandle=0, GetParentControl=lambda: root)

    def describe(self, node):
        bounds = self.bounds
        return {**PAGE_CONTROL, "rect": [bounds.left, bounds.top, bounds.right, bounds.bottom],
                "offscreen": False, "enabled": True}

    def call(self, op, x, y, **fields):
        return self.ops[f"op_window_{op}"]({**self.request, "x": x, "y": y, **fields})

    def refused(self, message, call):
        with self.assertRaises(Refused) as refused:
            call()
        self.assertEqual(str(refused.exception), message)
        self.send.assert_not_called()
        self.desktop.move_pointer.assert_not_called()

    def test_probe_click_and_scroll_pass_on_the_page_away_from_the_popup(self):
        self.assertEqual(self.call("probe", 50, 50), {**PAGE_CONTROL, "rect": [0, 10, 100, 100]})
        self.assertEqual(self.call("click", 50, 50), {"clicked": True})
        self.assertEqual(self.call("scroll", 50, 50, amount=-3), {"scrolled": -3})
        self.assertEqual([call.args[0] for call in self.send.call_args_list], [2, 1])
        self.assertEqual([call.args[0] for call in self.desktop.move_pointer.call_args_list], [(50, 50)] * 2)

    def test_a_point_on_the_popup_gets_no_input(self):
        for op in ("probe", "click", "scroll"):
            with self.subTest(op=op):
                self.refused("The point is in a protected area.", lambda: self.call(op, 50, 87, amount=1))

    def test_the_popup_under_the_pointer_gets_no_input_even_if_its_rectangle_was_misread(self):
        # The window found under the point decides too, apart from the rectangles.
        self.desktop.hit = HELPER
        self.refused("The requested point is covered.", lambda: self.call("probe", 50, 50))
        self.refused("The requested point is covered.", lambda: self.call("click", 50, 50))

    def test_a_ref_to_the_page_is_still_refused(self):
        request = {key: value for key, value in self.request.items() if key != "popups"}
        with self.assertRaises(Refused) as refused:
            self.ops["op_window_click"]({**request, "ref": "fake-ref"})
        self.assertEqual(str(refused.exception), PROTECTED)
        self.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
