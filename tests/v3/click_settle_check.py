"""Compare legacy and settled point input using only in-process desktop fakes."""

import ast
import ctypes
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jarvis.desktop import DesktopError
from jarvis.v3 import cli, computer, fastpath
from tests.v2.desktop_guard_check import HUD_REGION, TARGET
from tests.v3.computer_act_check import B, FakeDesktop as FakeSession, row
from tests.v3.computer_bridge_check import BRIDGE
from tests.v3.computer_own_window_check import own_window
from tests.v3.computer_popup_check import (
    BOUNDS, POINT, POPUP, TARGET_HWND, FakeInput, PopupDesktop, load_window_ops,
)
from windows import windowpolicy as policy
from windows.desktopguard import (
    Guard, MaskedTree, POINT_OUTSIDE_CONTROL, PointOutsideControl, Rect, Refused,
    require_expected_control,
)
from windows.uiatree import StaleRef


INITIAL = {"name": "Example card", "role": "button"}
ACTED = {"name": "Example preview", "role": "link"}
MISMATCH = "The control does not match the expected name and role. Inspect it again."
SETTLE_ONLY = "Settle is only for point clicks and scrolls."
REPLACED = "A newer screenshot or window list replaced the one this action used. Look again."


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleep = Mock(side_effect=self.advance)

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Bridge:
    def __init__(self):
        self.desktop = PopupDesktop()
        self.desktop.order.remove(POPUP)
        self.desktop.hit = TARGET_HWND
        self.desktop._process_info = Mock(return_value=("example.exe", False))
        self.desktop.set_dpi_context = Mock(return_value=-1)
        self.desktop.require_idle_input = Mock()
        self.desktop.move_pointer = Mock()
        self.desktop.pointer_at = Mock(return_value=True)
        self.desktop.wheel_reversed = Mock(return_value=False)
        self.guard = Guard(self.desktop)
        window = self.guard.windows()[0]["window"]
        self.scope = ("fake-scope", window)
        self.send = Mock(side_effect=lambda count, *_: count)
        self.clock = Clock()
        self.info = {**INITIAL, "enabled": True, "offscreen": False, "rect": [20, 20, 30, 30]}
        self.describe = Mock(side_effect=lambda _: dict(self.info))
        self.node_owner = None

        self.ops = load_window_ops(
            extra=("_no_new_masks", "_settled_window_input", "_scoped_window_op"),
            _WINDOW_DESKTOP=self.desktop, _WINDOW_GUARD=self.guard,
            _WINDOW_SCREENSHOTS={self.scope: TARGET}, _WINDOW_REFS={self.scope: {"fake-ref": object()}},
            Refused=Refused, PointOutsideControl=PointOutsideControl, StaleRef=StaleRef,
            ScreenRect=Rect, MaskedTree=MaskedTree, require_expected_control=require_expected_control,
            _window_backend=lambda _: SimpleNamespace(root=None, describe=self.describe),
            resolve=lambda tree, meta: self.node(), ctypes=ctypes, time=self.clock,
            os=SimpleNamespace(getpid=lambda: 1),
            auto=SimpleNamespace(ControlFromPoint=lambda *_: self.node(),
                                 ControlsAreSame=lambda *_: True),
            WindowsInput=lambda: SimpleNamespace(INPUT=FakeInput, user32=SimpleNamespace(SendInput=self.send)),
        )
        tree = ast.parse(BRIDGE.read_text(encoding="utf-8"))
        assignments = {"_WINDOW_SETTLE_SECONDS", "_WINDOW_SETTLE_PAUSE", "_WINDOW_SETTLE_READS",
                       "_window_settle_sleep", "_WINDOW_OPS"}
        nodes = [node for node in tree.body if isinstance(node, ast.Assign)
                 and isinstance(node.targets[0], ast.Name) and node.targets[0].id in assignments]
        # Unsupported ops must be refused at dispatch, before entering their handlers.
        for name in ("op_windows", "op_window_snapshot", "op_window_front", "op_window_screenshot",
                     "op_window_type", "op_window_type_focus", "op_window_key"):
            self.ops[name] = Mock(side_effect=AssertionError("Unexpected window operation"))
        exec(compile(ast.Module(nodes, []), str(BRIDGE), "exec"), self.ops)

    def node(self):
        owner = self.desktop.hit if self.node_owner is None else self.node_owner
        return SimpleNamespace(NativeWindowHandle=owner, GetParentControl=lambda: None)

    def call(self, op="click", *, point=POINT, **fields):
        request = {"scope": self.scope[0], "window": self.scope[1], "hud_sensitive": (
            1 if TARGET_HWND in self.desktop.hud else None), "popups": True, **fields}
        if point is not None:
            request.update(zip(("x", "y"), point))
        return self.ops["_scoped_window_op"](f"window_{op}", request, True)

    def after_move(self, callback):
        self.desktop.move_pointer.side_effect = lambda _: callback()

    def mask(self, *rects):
        self.desktop.hud.add(TARGET_HWND)
        self.desktop.regions[TARGET_HWND] = rects

    def show_popup(self):
        self.desktop.add_popup(POPUP)
        self.desktop.hit = POPUP

    def add_mask_during_lookup(self):
        self.mask(Rect(70, 70, 80, 80))

        def describe(_):
            if self.desktop.move_pointer.called:
                self.mask(HUD_REGION)
            return dict(self.info)

        self.describe.side_effect = describe


class BridgeCheck(unittest.TestCase):
    def test_verdict_table(self):
        def own_mask(bridge):
            own_window(bridge.desktop, bounds=BOUNDS)

        def covered(bridge):
            bridge.desktop.add(30, policy.Window("example.exe", False), BOUNDS, "")
            bridge.desktop.hit = 30

        def target_flags(**changes):
            def change(bridge):
                desktop = bridge.desktop
                desktop.info[TARGET_HWND] = replace(desktop.info[TARGET_HWND], **changes)
            return change

        cases = [
            ("same control", lambda b: None, "acted", False),
            ("name changes after probe", lambda b: b.info.update(name="Example preview"), MISMATCH, True),
            ("role changes after probe", lambda b: b.info.update(role="link"), MISMATCH, True),
            ("control changes on hover", lambda b: b.after_move(lambda: b.info.update(ACTED)), MISMATCH, True),
            ("point in a mask", lambda b: b.mask(BOUNDS), "The point is in a protected area.", False),
            ("point in Jarvis's pop-up", own_mask, "The point is in a protected area.", False),
            ("overlaps a protected mask", lambda b: b.mask(Rect(36, 28, 44, 36)),
             "The requested control is protected.", False),
            ("point covered", covered, "The requested point is covered.", False),
            ("protected window", target_flags(window_class=None), policy.PROTECTED_MESSAGE, False),
            ("elevated window", target_flags(elevated=True), policy.PROTECTED_MESSAGE, False),
            ("window closed during act", lambda b: b.after_move(b.desktop.order.clear),
             "The window is no longer available.", False),
            ("window moved during act", lambda b: b.after_move(
                lambda: b.desktop.bounds.update({TARGET_HWND: Rect(1, 0, 101, 100)})),
             "The window moved. Inspect it again.", False),
            ("surface changes on hover", lambda b: b.after_move(b.show_popup),
             "The pointer or control moved. Inspect the window again.", False),
            ("protected areas change", Bridge.add_mask_during_lookup,
             "The protected areas changed. Inspect the window again.", False),
            ("pointer moved by owner", lambda b: b.desktop.pointer_at.configure_mock(return_value=False),
             "The pointer or control moved. Inspect the window again.", False),
            ("input not idle", lambda b: b.desktop.require_idle_input.configure_mock(
                side_effect=Refused("Release held mouse buttons or modifiers and try again.")),
             "Release held mouse buttons or modifiers and try again.", False),
            ("control disabled", lambda b: b.info.update(enabled=False), "The control is disabled.", False),
            ("control offscreen", lambda b: b.info.update(offscreen=True),
             "The requested control is offscreen.", False),
            ("control belongs elsewhere", lambda b: setattr(b, "node_owner", 30),
             "The control does not belong to this window.", False),
            ("stale screenshot", lambda b: b.ops["_WINDOW_SCREENSHOTS"].clear(),
             "Take a fresh screenshot of this window before using coordinates.", False),
        ]
        print("| Case | Before | After |")
        print("| --- | --- | --- |")
        for label, arrange, before, flips in cases:
            verdicts = []
            for settle in (False, True):
                bridge = Bridge()
                probe = bridge.call("probe")
                arrange(bridge)
                fields = {"settle": True} if settle else {"expect": probe}
                try:
                    result = bridge.call(**fields)
                except Refused as exc:
                    bridge.send.assert_not_called()
                    verdicts.append(f"Refused: {exc}")
                else:
                    bridge.send.assert_called_once()
                    self.assertTrue(result["clicked"])
                    verdicts.append("acted")
            print(f"| {label} | {' | '.join(verdicts)} |")
            original = before if before == "acted" else f"Refused: {before}"
            with self.subTest(case=label):
                self.assertEqual(verdicts, [original, "acted" if flips else original])

    def test_settle_is_only_for_point_clicks_and_scrolls(self):
        bridge = Bridge()
        cases = (
            ("click", None, {"ref": "fake-ref", "expect": INITIAL}),
            ("scroll", None, {"ref": "fake-ref", "expect": INITIAL, "amount": 1}),
            ("click", None, {"focus": True}),
            ("type", None, {"ref": "fake-ref", "text": "Example"}),
            ("type_focus", None, {"text": "Example"}),
            ("key", None, {"keys": ["left"]}),
            ("probe", POINT, {}),
            ("screenshot", None, {}),
        )
        for op, point, fields in cases:
            with self.subTest(op=op, fields=fields):
                with self.assertRaises(Refused) as caught:
                    bridge.call(op, point=point, settle=True, **fields)
                self.assertEqual(str(caught.exception), SETTLE_ONLY)
        for value in (False, 1, "true", None):
            with self.subTest(value=value), self.assertRaisesRegex(Refused, SETTLE_ONLY):
                bridge.call(settle=value)
        bridge.send.assert_not_called()
        bridge.desktop.move_pointer.assert_not_called()

    def test_legacy_ref_still_works_without_settle(self):
        bridge = Bridge()
        self.assertEqual(bridge.call(point=None, ref="fake-ref", expect=INITIAL), {"clicked": True})
        bridge.send.assert_called_once()

    def test_hover_settles_on_two_reads_with_the_same_name_role_and_bounds(self):
        bridge = Bridge()
        settled = {**bridge.info, **ACTED}
        bridge.describe.side_effect = [dict(bridge.info), {**bridge.info, "name": "Example hover"},
                                       {**settled, "rect": [19, 20, 30, 30]}, settled, settled]
        with patch.object(bridge.guard, "act", wraps=bridge.guard.act) as act:
            result = bridge.call(settle=True)
        self.assertEqual(result, {"clicked": True, "control": ACTED})
        self.assertEqual(bridge.describe.call_count, 5)
        self.assertEqual(bridge.clock.sleep.call_count, 3)
        self.assertEqual(act.call_args.kwargs["element"], BOUNDS)

    def test_never_settled_uses_the_last_read_within_the_read_budget(self):
        bridge = Bridge()
        bridge.describe.side_effect = [{**bridge.info, "name": f"Example {n}"} for n in range(7)]
        result = bridge.call("scroll", settle=True, amount=-1)
        self.assertEqual(result, {"scrolled": -1, "control": {"name": "Example 6", "role": "button"}})
        self.assertEqual(bridge.describe.call_count, 7)  # one pre-move read, six after moving
        self.assertLessEqual(bridge.clock.now, 0.3)
        bridge.send.assert_called_once()

    def test_time_budget_can_end_the_wait_before_the_read_limit(self):
        bridge = Bridge()

        def describe(_):
            bridge.clock.advance(0.13)
            return {**bridge.info, "name": f"Example {bridge.describe.call_count}"}

        bridge.describe.side_effect = describe
        self.assertEqual(bridge.call(settle=True)["control"]["name"], "Example 2")
        bridge.clock.sleep.assert_not_called()

    def test_retries_stale_bounds_before_moving_the_pointer(self):
        bridge = Bridge()
        stale = {**bridge.info, "rect": [55, 55, 70, 70]}
        bridge.describe.side_effect = [stale, bridge.info, bridge.info, bridge.info]
        self.assertEqual(bridge.call(settle=True), {"clicked": True, "control": INITIAL})
        self.assertEqual(bridge.describe.call_count, 4)
        bridge.desktop.move_pointer.assert_called_once_with(POINT)

    def test_persistent_stale_bounds_refuse_without_moving_the_pointer(self):
        bridge = Bridge()
        bridge.info["rect"] = [55, 55, 70, 70]
        with self.assertRaisesRegex(Refused, POINT_OUTSIDE_CONTROL):
            bridge.call(settle=True)
        self.assertEqual(bridge.describe.call_count, 6)
        bridge.desktop.move_pointer.assert_not_called()
        bridge.send.assert_not_called()

    def test_stale_bounds_do_not_retry_a_disabled_control(self):
        bridge = Bridge()
        bridge.info.update(rect=[55, 55, 70, 70], enabled=False)
        with self.assertRaisesRegex(Refused, "The control is disabled."):
            bridge.call(settle=True)
        self.assertEqual(bridge.describe.call_count, 1)
        bridge.clock.sleep.assert_not_called()
        bridge.send.assert_not_called()

    def test_scroll_still_requires_foreground_after_the_pointer_moves(self):
        for fields in ({"expect": INITIAL}, {"settle": True}):
            bridge = Bridge()
            bridge.after_move(lambda: setattr(bridge.desktop, "front", 30))
            with self.subTest(fields=fields), self.assertRaisesRegex(Refused, "foreground to scroll"):
                bridge.call("scroll", amount=1, **fields)
            bridge.send.assert_not_called()


class SequenceSession(FakeSession):
    def __init__(self, probes, acted):
        super().__init__([row(B, front=True, app="example.exe", title="Example window")])
        self.probe = Mock(side_effect=probes)
        self.acted = acted

    def request(self, op, *args, **fields):
        result = super().request(op, *args, **fields)
        if op == "window_probe":
            return self.probe()
        if op in ("window_click", "window_scroll"):
            return {**result, "control": self.acted}
        return result


class DaemonCheck(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.enterContext(patch.object(computer, "_probe_settle_sleep", self.clock.sleep))
        self.enterContext(patch.object(computer, "time", self.clock))
        self.directory = Path(self.enterContext(TemporaryDirectory()))

    def looked(self, probes, acted=ACTED):
        self.session = SequenceSession(probes, acted)
        self.drive = computer.ComputerDrive(self.session, enabled=lambda: True,
                                            log=computer.ComputerActionLog(self.directory))
        self.code = self.drive.start()
        return self.drive.screenshot(self.code, private=True)["shot"]

    def calls(self, op):
        return [fields for name, fields in self.session.calls if name == op]

    def records(self):
        return [json.loads(line) for line in (self.directory / "computer_actions.jsonl").read_text().splitlines()]

    def test_one_probe_for_start_and_the_acted_control_for_done_and_cli(self):
        # The first read of a page is often shallow. The bridge settles; the daemon probes once.
        shallow = {"name": "", "role": "pane"}
        shot = self.looked([shallow])
        result = self.drive.click(self.code, 1, 1, shot=shot)
        self.assertEqual(len(self.calls("window_probe")), 1)
        self.clock.sleep.assert_not_called()
        click, = self.calls("window_click")
        self.assertIs(click["settle"], True)
        self.assertIs(click["popups"], True)
        # A bridge started before the settle rule still checks the probed control.
        self.assertEqual(click["expect"], shallow)
        self.assertEqual(result["control"], ACTED)
        start, done = self.records()
        self.assertEqual((start["state"], start["control"]), ("start", shallow))
        self.assertEqual((done["state"], done["acted"]), ("done", ACTED))
        self.assertEqual(cli._computer_result_lines("click", result),
                         ['clicked: link "Example preview" in example.exe - Example window'])

    def test_scroll_retries_stale_probe_and_scrubs_acted_log(self):
        stale = DesktopError(f"Refused: {POINT_OUTSIDE_CONTROL}")
        shot = self.looked([stale, stale, INITIAL])
        self.session.acted = {"name": f"Example {self.code[:4]}\u200b{self.code[4:]}", "role": "link"}
        result = self.drive.scroll(self.code, 1, 1, -1, shot=shot)
        self.assertEqual(len(self.calls("window_probe")), 3)
        scroll, = self.calls("window_scroll")
        self.assertIs(scroll["settle"], True)
        self.assertIs(scroll["popups"], True)
        self.assertEqual(scroll["expect"], INITIAL)
        self.assertEqual(result["control"], {"name": "Example [redacted]", "role": "link"})
        self.assertEqual(self.records()[-1]["acted"], {"name": "Example [redacted]", "role": "link"})

    def test_mask_probe_refusal_is_final(self):
        reason = "Refused: The point is in a protected area."
        shot = self.looked([DesktopError(reason)])
        with self.assertRaisesRegex(computer.ComputerError, reason):
            self.drive.click(self.code, 1, 1, shot=shot)
        self.assertEqual(len(self.calls("window_probe")), 1)
        self.assertFalse(self.calls("window_click"))
        self.clock.sleep.assert_not_called()
        failure, = self.records()
        self.assertEqual((failure["state"], failure["stage"]), ("refused", "probe"))

    def test_stale_bounds_on_every_probe_are_refused_without_input(self):
        stale = DesktopError(f"Refused: {POINT_OUTSIDE_CONTROL}")
        shot = self.looked([stale] * 4)
        with self.assertRaisesRegex(computer.ComputerError, POINT_OUTSIDE_CONTROL):
            self.drive.click(self.code, 1, 1, shot=shot)
        self.assertEqual(len(self.calls("window_probe")), 4)
        self.assertFalse(self.calls("window_click"))
        failure, = self.records()
        self.assertEqual((failure["state"], failure["stage"]), ("refused", "probe"))

    def test_an_older_bridge_reply_without_the_control_is_still_a_done_click(self):
        shot = self.looked([INITIAL], acted=None)
        result = self.drive.click(self.code, 1, 1, shot=shot)
        self.assertEqual(result["control"], INITIAL)
        start, done = self.records()
        self.assertEqual(done["state"], "done")
        self.assertNotIn("acted", done)

    def test_replaced_screenshot_between_probes_stops_before_the_next_request(self):
        stale = DesktopError(f"Refused: {POINT_OUTSIDE_CONTROL}")
        shot = self.looked([stale, INITIAL])
        self.clock.sleep.side_effect = lambda _: self.drive.screenshot(self.code, private=True)
        with self.assertRaisesRegex(computer.ComputerError, REPLACED):
            self.drive.click(self.code, 1, 1, shot=shot)
        self.assertEqual(len(self.calls("window_probe")), 1)
        self.assertFalse(self.calls("window_click"))
        failure, = self.records()
        self.assertEqual(failure["stage"], "probe")

    def test_cancelled_turn_between_probes_stops_before_the_next_request(self):
        stale = DesktopError(f"Refused: {POINT_OUTSIDE_CONTROL}")
        shot = self.looked([stale, INITIAL])
        wanted = Mock(return_value=True)
        self.clock.sleep.side_effect = lambda _: wanted.configure_mock(return_value=False)
        with self.assertRaisesRegex(computer.ComputerError, "The chat turn is stopping."):
            self.drive.click(self.code, 1, 1, shot=shot, wanted=wanted)
        self.assertEqual(len(self.calls("window_probe")), 1)
        self.assertFalse(self.calls("window_click"))

    def test_voice_sentence_names_the_acted_control(self):
        shot = self.looked([INITIAL, INITIAL])
        picture = SimpleNamespace(width=800, height=600, window_width=800, window_height=600, shot=shot)
        turn = SimpleNamespace(computer=self.drive, latest_picture=lambda: picture, picture_is_new=lambda: False)
        with patch.object(fastpath, "_screen_picture", side_effect=lambda *args, action: action):
            sentence = fastpath._screen_mouse(turn, self.code, lambda: True, op="click", x=1, y=1)
        self.assertEqual(sentence, "Clicked Example preview (link) in example.exe - Example window.")


if __name__ == "__main__":
    unittest.main()
