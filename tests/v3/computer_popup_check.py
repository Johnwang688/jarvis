"""Check point input to owned Windows pop-ups without importing the live bridge."""

import ast
import ctypes
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from jarvis.v3.computer import ComputerDrive
from tests.v2.desktop_guard_check import FakeDesktop, HUD_REGION, TARGET
from tests.v3.computer_act_check import FakeDesktop as FakeSession, row
from tests.v3.computer_bridge_check import BRIDGE
from windows import windowpolicy as policy
from windows.desktopguard import Guard, MaskedTree, Rect, Refused, require_expected_control
from windows.uiatree import StaleRef

TARGET_HWND, POPUP, OTHER = 10, 20, 30
POINT = (25, 25)
BOUNDS = Rect(20, 20, 30, 30)
CONTROL = {"name": "Status bar", "role": "menuitem"}
COVERED = "Another window covers this point."
PROBE_COVERED = "The requested point is covered."
MOVED = "The pointer or control moved. Inspect the window again."


class PopupDesktop(FakeDesktop):
    def __init__(self):
        super().__init__()
        self.owners = {}
        self.add_popup(POPUP)
        self.hit = POPUP

    def add_popup(self, hwnd, parent=TARGET_HWND):
        self.add(hwnd, replace(self.info[TARGET_HWND], window_class="#32768"), BOUNDS, "")
        self.pids[hwnd] = self.pids[TARGET_HWND]
        self.owners[hwnd] = parent

    def owner(self, hwnd):
        return self.owners.get(hwnd)


class PopupGuardCheck(unittest.TestCase):
    def setUp(self):
        self.desktop = PopupDesktop()
        self.guard = Guard(self.desktop)
        self.window = next(row["window"] for row in self.guard.windows() if row["front"])

    def surface(self, **fields):
        return self.guard.surface_at(self.window, POINT, **fields)

    def act(self, point=POINT, **fields):
        return self.guard.act(self.window, point=point, **fields)

    def assert_covered(self, **fields):
        self.assertIsNone(self.surface(**fields))
        with self.assertRaises(Refused) as refused:
            self.act(**fields)
        self.assertEqual(str(refused.exception), COVERED)

    def test_owns_a_drivable_popup_in_front_of_the_target(self):
        self.assertEqual(self.surface(popups=True), POPUP)
        self.assertEqual(self.act(popups=True).hwnd, TARGET_HWND)

    def test_target_itself_is_the_surface_for_a_see_only_window(self):
        self.desktop.hit = TARGET_HWND
        self.desktop.info[TARGET_HWND] = replace(self.desktop.info[TARGET_HWND], window_class="ConsoleWindowClass")
        self.assertEqual(self.surface(), TARGET_HWND)

    def test_submenu_and_owner_chain_limit(self):
        self.desktop.add_popup(OTHER, POPUP)
        self.desktop.hit = OTHER
        self.assertEqual(self.surface(popups=True), OTHER)
        self.act(popups=True)
        for hwnd in range(31, 38):
            self.desktop.add_popup(hwnd, self.desktop.hit)
            self.desktop.hit = hwnd
        self.desktop.hit = 36
        self.assertEqual(self.surface(popups=True), 36)
        self.act(popups=True)
        self.desktop.hit = 37
        self.assert_covered(popups=True)

    def test_rejects_an_owner_chain_that_does_not_reach_the_target(self):
        self.desktop.add_popup(OTHER, POPUP)
        for owner in (None, 0, True, -1, float(TARGET_HWND), str(TARGET_HWND), POPUP, OTHER):
            with self.subTest(owner=owner):
                self.desktop.owners[POPUP] = owner
                self.assert_covered(popups=True)
        self.desktop.owners[OTHER] = None
        self.assert_covered(popups=True)

    def test_the_reason_a_popup_was_not_accepted_is_kept_for_the_bridge_log(self):
        self.assertEqual(self.surface(popups=True), POPUP)
        self.assertIsNone(self.guard.popup_refusal)
        self.desktop.owners[POPUP] = None
        self.assertIsNone(self.surface(popups=True))
        self.assertEqual(self.guard.popup_refusal, "the owner chain ends at step 1 without reaching the target")
        self.desktop.owners[POPUP] = TARGET_HWND
        self.desktop.front = POPUP
        self.assertIsNone(self.surface(popups=True))
        self.assertEqual(self.guard.popup_refusal, "the target is not in the foreground")
        # Not asked for, or the target itself on top: there is nothing to explain.
        self.assertIsNone(self.surface())
        self.assertIsNone(self.guard.popup_refusal)

    def test_the_final_hit_test_must_find_the_surface_the_caller_resolved(self):
        self.desktop.add_popup(OTHER)
        self.assertEqual(self.act(popups=True, surface=POPUP).hwnd, TARGET_HWND)
        with self.assertRaises(Refused) as refused:
            self.act(popups=True, surface=OTHER)
        self.assertEqual(str(refused.exception), COVERED)

    def test_desktop_without_an_owner_method_accepts_no_popup(self):
        desktop = FakeDesktop()
        guard = Guard(desktop)
        window = guard.windows()[0]["window"]
        desktop.add(POPUP, desktop.info[TARGET_HWND], BOUNDS, "")
        desktop.pids[POPUP] = desktop.pids[TARGET_HWND]
        desktop.hit = POPUP
        self.assertIsNone(guard.surface_at(window, POINT, popups=True))

    def test_only_literal_true_enables_popups(self):
        for fields in ({}, {"popups": False}, {"popups": 1}, {"popups": "true"}):
            with self.subTest(fields=fields):
                self.assert_covered(**fields)

    def test_process_id_and_full_image_must_both_match(self):
        pid = self.desktop.pids[TARGET_HWND]
        image = self.desktop.info[TARGET_HWND].image
        for popup_pid, popup_image in ((pid + 1, "example.exe"), (pid + 1, image),
                                       (pid, r"C:\Example\Notepad.exe"), (None, image), (pid, None)):
            with self.subTest(pid=popup_pid, image=popup_image):
                self.desktop.pids[POPUP] = popup_pid
                self.desktop.info[POPUP] = replace(self.desktop.info[POPUP], image=popup_image)
                self.assert_covered(popups=True)

    def test_popup_must_be_drivable_with_no_protected_areas(self):
        facts = self.desktop.info[POPUP]
        for fields in ({"elevated": True}, {"own": True}, {"window_class": None},
                       {"image": "keepass.exe"}, {"window_class": "TaskSwitcherWnd"},
                       {"window_class": "ConsoleWindowClass"}):
            with self.subTest(fields=fields):
                self.desktop.info[POPUP] = replace(facts, **fields)
                self.assert_covered(popups=True)
        self.desktop.info[POPUP] = facts
        self.mask(POPUP)
        self.assert_covered(popups=True)

    def mask(self, hwnd):
        self.guard.set_hud(1)
        self.desktop.hud.add(hwnd)
        self.desktop.regions[hwnd] = [HUD_REGION]

    def test_target_with_masks_refuses_popup_even_outside_the_masks(self):
        self.mask(TARGET_HWND)
        self.assert_covered(popups=True)

    def test_see_only_target_refuses_popup(self):
        self.desktop.info[TARGET_HWND] = replace(self.desktop.info[TARGET_HWND], window_class="ConsoleWindowClass")
        self.assertIsNone(self.surface(popups=True))
        with self.assertRaises(Refused) as refused:
            self.act(popups=True)
        self.assertEqual(str(refused.exception), policy.SEE_ONLY_MESSAGE)

    def test_target_must_keep_the_foreground(self):
        self.desktop.add_popup(OTHER)
        for front in (OTHER, POPUP):
            with self.subTest(front=front):
                self.desktop.front = front
                self.assert_covered(popups=True)

    def test_popup_must_be_in_window_order(self):
        self.desktop.order.remove(POPUP)
        self.assert_covered(popups=True)

    def test_point_outside_the_target_is_refused_even_inside_the_popup(self):
        self.desktop.bounds[POPUP] = Rect(90, 90, 130, 130)
        with self.assertRaises(Refused) as refused:
            self.act(point=(110, 110), popups=True)
        self.assertEqual(str(refused.exception), "The point is outside the window.")

    def test_another_program_on_top_covers_the_popup(self):
        self.desktop.add(OTHER, policy.Window("example.exe", False), BOUNDS, "")
        self.desktop.hit = OTHER
        self.assert_covered(popups=True)

    def test_rejects_a_changed_target_identity(self):
        original = self.desktop.pids[TARGET_HWND]
        for read in (self.surface, self.act):
            with self.subTest(read=read.__name__):
                self.desktop.pids[TARGET_HWND] = original
                self.window = next(row["window"] for row in self.guard.windows() if row["front"])
                self.desktop.pids[TARGET_HWND] += 1
                with self.assertRaises(Refused) as refused:
                    read(popups=True)
                self.assertEqual(str(refused.exception), "The window has changed. List windows again.")

    def test_owner_lookup_failure_uses_the_safe_refusal(self):
        self.desktop.owner = Mock(side_effect=OSError("fake lookup failure"))
        for read in (self.surface, self.act):
            with self.subTest(read=read.__name__), self.assertRaises(Refused) as refused:
                read(popups=True)
            self.assertEqual(str(refused.exception), "Windows could not be inspected safely.")


def load_window_ops(*, extra=(), **scope):
    wanted = {
        "WindowsDesktop", "_window_grant", "_window_context", "_same_window", "_window_selector",
        "_window_point", "_owned_window_control", "_window_control", "_window_input_control",
        "_window_mouse", "op_window_probe", "op_window_click", "op_window_scroll",
    } | set(extra)
    tree = ast.parse(BRIDGE.read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if getattr(node, "name", None) in wanted]
    exec(compile(ast.Module(nodes, []), str(BRIDGE), "exec"), scope)
    return scope


class FakeMouse(ctypes.Structure):
    _fields_ = [("dwFlags", ctypes.c_uint), ("mouseData", ctypes.c_uint)]


class FakeInput(ctypes.Structure):
    _fields_ = [("mi", FakeMouse)]


class PopupBridgeCheck(unittest.TestCase):
    def setUp(self):
        self.desktop = PopupDesktop()
        self.guard = Guard(self.desktop)
        window = next(row["window"] for row in self.guard.windows() if row["front"])
        self.context = ("fake-scope", window)
        self.request = {"scope": self.context[0], "window": window, "x": POINT[0], "y": POINT[1],
                        "expect": CONTROL}
        self.desktop.require_idle_input = Mock()
        self.desktop.move_pointer = Mock()
        self.desktop.pointer_at = Mock(return_value=True)
        self.desktop.wheel_reversed = Mock(return_value=False)
        self.send = Mock(side_effect=lambda count, *_: count)
        self.node_owner = None
        self.ops = load_window_ops(
            _WINDOW_DESKTOP=self.desktop, _WINDOW_GUARD=self.guard, _WINDOW_SCREENSHOTS={self.context: TARGET},
            _WINDOW_REFS={self.context: {"test-ref": object()}}, Refused=Refused, StaleRef=StaleRef,
            ScreenRect=Rect, MaskedTree=MaskedTree, require_expected_control=require_expected_control,
            _window_backend=lambda _: SimpleNamespace(root=None, describe=self.describe),
            resolve=lambda tree, meta: self.node(TARGET_HWND), ctypes=ctypes,
            auto=SimpleNamespace(ControlFromPoint=self.control_at, ControlsAreSame=Mock(return_value=True)),
            WindowsInput=lambda: SimpleNamespace(INPUT=FakeInput, user32=SimpleNamespace(SendInput=self.send)),
        )

    def node(self, owner):
        root = SimpleNamespace(NativeWindowHandle=owner, GetParentControl=lambda: None)
        return SimpleNamespace(NativeWindowHandle=0, GetParentControl=lambda: root)

    def control_at(self, x, y):
        owner = self.desktop.hit if self.node_owner is None else self.node_owner
        return self.node(owner)

    def describe(self, node):
        return {**CONTROL, "rect": [BOUNDS.left, BOUNDS.top, BOUNDS.right, BOUNDS.bottom],
                "offscreen": False, "enabled": True}

    def call(self, op, **fields):
        return self.ops[f"op_window_{op}"]({**self.request, **fields})

    def assert_refused(self, message, call):
        with self.assertRaises(Refused) as refused:
            call()
        self.assertEqual(str(refused.exception), message)
        self.send.assert_not_called()

    def test_win32_owner_uses_gw_owner_and_maps_zero_to_none(self):
        get_window = Mock(side_effect=[TARGET_HWND, 0])
        desktop = SimpleNamespace(user=SimpleNamespace(GetWindow=get_window))
        owner = self.ops["WindowsDesktop"].owner
        self.assertEqual(owner(desktop, POPUP), TARGET_HWND)
        self.assertIsNone(owner(desktop, POPUP))
        for call in get_window.call_args_list:
            self.assertEqual(call.args, (POPUP, 4))

    def test_probe_click_and_scroll_reach_the_popup(self):
        probe = self.call("probe", popups=True)
        self.assertEqual(probe, {**CONTROL, "rect": [20, 20, 30, 30]})
        self.assertEqual(self.call("click", popups=True), {"clicked": True})
        self.assertEqual(self.call("scroll", popups=True, amount=2), {"scrolled": 2})
        self.assertEqual([call.args[0] for call in self.send.call_args_list], [2, 1])

    def test_control_can_belong_to_the_target_but_not_a_third_window(self):
        self.node_owner = TARGET_HWND
        self.assertEqual(self.call("probe", popups=True)["name"], CONTROL["name"])
        self.node_owner = OTHER
        for op in ("probe", "click", "scroll"):
            with self.subTest(op=op):
                self.assert_refused("The control does not belong to this window.",
                                    lambda: self.call(op, popups=True, amount=2))

    def test_legacy_point_requests_are_refused_before_moving(self):
        for op in ("probe", "click", "scroll"):
            with self.subTest(op=op):
                self.assert_refused(PROBE_COVERED, lambda: self.call(op, amount=2))
        self.desktop.move_pointer.assert_not_called()

    def test_a_closed_popup_cannot_click_the_same_named_target_control(self):
        def close(_):
            self.desktop.order.remove(POPUP)
            self.desktop.hit = TARGET_HWND

        self.desktop.move_pointer.side_effect = close
        self.assert_refused(MOVED, lambda: self.call("click", popups=True))
        self.desktop.move_pointer.assert_called_once_with(POINT)

    def test_a_replacement_popup_cannot_scroll_the_same_named_control(self):
        def replace_popup(_):
            self.desktop.order.remove(POPUP)
            self.desktop.add_popup(OTHER)
            self.desktop.hit = OTHER

        self.desktop.move_pointer.side_effect = replace_popup
        self.assert_refused(MOVED, lambda: self.call("scroll", popups=True, amount=2))
        self.desktop.move_pointer.assert_called_once_with(POINT)

    def test_a_popup_that_opens_cannot_receive_the_targets_click(self):
        self.desktop.hit = TARGET_HWND
        self.desktop.move_pointer.side_effect = lambda _: setattr(self.desktop, "hit", POPUP)
        self.assert_refused(MOVED, lambda: self.call("click", popups=True))

    # From the independent review of the first build.

    def test_another_popup_at_the_final_hit_test_gets_no_input(self):
        # The bridge compared pop-up A on both reads; the guard's last look found pop-up B.
        self.desktop.add_popup(OTHER)
        self.desktop.window_at = Mock(side_effect=[POPUP, POPUP, POPUP, OTHER])
        self.assert_refused(COVERED, lambda: self.call("click", popups=True))

    def test_a_target_that_loses_the_foreground_after_the_checks_gets_no_popup_click(self):
        def switch(_):
            self.desktop.front = OTHER
            return True

        self.desktop.add(OTHER, replace(self.desktop.info[TARGET_HWND], image="C:\\Fake\\other.exe"),
                         Rect(200, 200, 300, 300), "")
        self.desktop.front, self.desktop.hit = TARGET_HWND, POPUP
        self.desktop.pointer_at.side_effect = switch  # the last read before the input is sent
        self.assert_refused("The target window must be in the foreground.",
                            lambda: self.call("click", popups=True))

    def test_the_bridge_takes_only_a_literal_true(self):
        for value in (1, "true", "True", [True], {"popups": True}):
            for op in ("probe", "click", "scroll"):
                with self.subTest(value=value, op=op):
                    self.assert_refused(PROBE_COVERED, lambda: self.call(op, popups=value, amount=2))
        self.desktop.move_pointer.assert_not_called()

    def test_a_pointer_that_is_not_where_it_was_put_gets_no_input(self):
        self.desktop.pointer_at.return_value = False
        self.assert_refused(MOVED, lambda: self.call("click", popups=True))

    def test_a_control_renamed_after_the_pointer_moved_gets_no_input(self):
        names = iter(["Status bar", "Exit"])
        first = self.describe

        def describe(node):
            return {**first(node), "name": next(names)}

        self.describe = describe
        self.assert_refused("The control does not match the expected name and role. Inspect it again.",
                            lambda: self.call("click", popups=True))
        self.desktop.move_pointer.assert_called_once_with(POINT)

    def test_an_older_request_never_asks_the_guard_about_popups(self):
        self.guard.surface_at = Mock(side_effect=AssertionError("older callers keep their own check"))
        for op in ("probe", "click", "scroll"):
            with self.subTest(op=op):
                self.assert_refused(PROBE_COVERED, lambda: self.call(op, amount=2))

    def test_ref_selector_cannot_use_popups_to_act_on_a_covered_control(self):
        req = {"scope": self.context[0], "window": self.context[1], "ref": "test-ref",
               "expect": CONTROL, "popups": True}
        self.assert_refused(COVERED, lambda: self.ops["op_window_click"](req))
        self.desktop.move_pointer.assert_not_called()


class PopupDaemonCheck(unittest.TestCase):
    def test_only_point_probe_click_and_scroll_wire_requests_opt_in(self):
        desktop = FakeSession([row("a" * 16, front=True)])
        drive = ComputerDrive(desktop, enabled=lambda: True, log=lambda _: None)
        code = drive.start()
        drive.windows(code)
        drive.screenshot(code)
        drive.click(code, *POINT)
        drive.scroll(code, *POINT, -2)
        drive.front(code, 1)
        self.assertEqual([op for op, _ in desktop.calls],
                         ["windows", "windows", "window_screenshot", "window_probe", "window_click",
                          "window_probe", "window_scroll", "window_front"])
        for op, fields in desktop.calls:
            with self.subTest(op=op):
                if op in {"window_probe", "window_click", "window_scroll"}:
                    self.assertIs(fields["popups"], True)
                else:
                    self.assertNotIn("popups", fields)


if __name__ == "__main__":
    unittest.main()
