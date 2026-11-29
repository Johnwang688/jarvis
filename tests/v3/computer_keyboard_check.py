"""Exercise focused keyboard input with the real guard and fake Win32 and UIA."""

import ast
import ctypes
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from tests.v2.desktop_guard_check import FakeDesktop, HUD_REGION, TARGET
from tests.v3.computer_bridge_check import BRIDGE
from tests.v3.computer_popup_check import load_window_ops
from windows.desktopguard import (
    FOCUS_TEXT_ERROR, KEY_NAMES, Guard, Rect, Refused, require_expected_control, valid_focus_text,
)
from windows.voicetype import WindowsInput
from windows.windowpolicy import Window


class FakeKey(ctypes.Structure):
    _fields_ = [(field, ctypes.c_uint) for field in ("vk", "scan", "flags", "time", "extra")]


class FakeInput(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint), ("ki", FakeKey)]


class KeyboardBridgeCheck(unittest.TestCase):
    def setUp(self):
        self.desktop = FakeDesktop()
        self.desktop.add(20, Window("example.exe", False), TARGET, "Example", front=False)
        self.guard = Guard(self.desktop)
        self.req = {"window": self.guard.windows()[0]["window"], "scope": "fake-scope"}
        self.node = self.control()
        self.focus = Mock(return_value=self.node)
        self.sent = []
        self.send = Mock(side_effect=self.record_send)
        backend = WindowsInput.__new__(WindowsInput)
        backend.INPUT = FakeInput
        backend.KEYBDINPUT = FakeKey
        backend.ctypes = ctypes
        backend.user32 = SimpleNamespace(SendInput=self.send)
        self.ops = load_window_ops(
            extra=("op_window_type_focus", "op_window_key", "_window_keys", "_send_window_keys",
                   "WindowTypeFailed"),
            _WINDOW_DESKTOP=self.desktop, _WINDOW_GUARD=self.guard, ScreenRect=Rect,
            Refused=Refused, valid_focus_text=valid_focus_text, FOCUS_TEXT_ERROR=FOCUS_TEXT_ERROR,
            require_expected_control=require_expected_control,
            _window_backend=lambda _: SimpleNamespace(describe=self.describe),
            auto=SimpleNamespace(GetFocusedControl=self.focus, ControlsAreSame=lambda a, b: a is b),
            WindowsInput=lambda: backend,
        )
        # Reuse the production vocabulary and virtual-key table in the isolated bridge namespace.
        tree = ast.parse(BRIDGE.read_text(encoding="utf-8"))
        tables = [node for node in tree.body if isinstance(node, ast.Assign)
                  and getattr(node.targets[0], "id", None) in {"_WINDOW_MODIFIER_CODES", "_WINDOW_KEY_CODES", "_FOCUS_TYPE_BATCH"}]
        exec(compile(ast.Module(tables, []), str(BRIDGE), "exec"), self.ops)
        self.assertEqual(set(self.ops["_WINDOW_KEY_CODES"]), KEY_NAMES)
        self.desktop.user = SimpleNamespace(GetAsyncKeyState=Mock(return_value=0))
        self.desktop.require_idle_input = self.ops["WindowsDesktop"].require_idle_input.__get__(self.desktop)

    @staticmethod
    def control(owner=10, *, password=False, rect=Rect(10, 10, 30, 30)):
        root = SimpleNamespace(NativeWindowHandle=owner, GetParentControl=lambda: None)
        return SimpleNamespace(NativeWindowHandle=0, GetParentControl=lambda: root, HasKeyboardFocus=True,
                               IsPassword=password, rect=[rect.left, rect.top, rect.right, rect.bottom],
                               SetFocus=Mock())

    @staticmethod
    def describe(node):
        return {"name": "Example", "role": "editable" if node.IsPassword else "pane",
                "rect": node.rect, "enabled": True, "offscreen": False}

    def record_send(self, count, events, _size):
        self.sent.append([(event.ki.vk, event.ki.scan, event.ki.flags) for event in events[:count]])
        return count

    def type(self, text="Aé😀", **fields):
        return self.ops["op_window_type_focus"]({**self.req, "text": text, **fields})

    def key(self, *keys):
        info = self.describe(self.node)
        expect = {key: info[key] for key in ("name", "role")}
        return self.ops["op_window_key"]({**self.req, "expect": expect, "keys": list(keys)})

    def test_inserts_unicode_without_selecting_or_moving_focus(self):
        self.assertEqual(self.type(enter=True), {"typed": True})
        units = [ord("A"), ord("é"), 0xD83D, 0xDE00]
        self.assertEqual(self.sent, [[event for unit in units for event in ((0, unit, 4), (0, unit, 6))],
                                     [(13, 0, 0), (13, 0, 2)]])
        self.node.SetFocus.assert_not_called()

    def test_accepts_focused_password_field(self):
        self.focus.return_value = self.control(password=True)
        self.assertEqual(self.type("fake-password"), {"typed": True})
        self.assertEqual(sum(len(batch) for batch in self.sent), 2 * len("fake-password"))

    def test_refuses_focus_in_a_different_window(self):
        self.focus.return_value = self.control(owner=20)
        with self.assertRaisesRegex(Refused, "does not belong"):
            self.type()
        self.send.assert_not_called()

    def test_refuses_unfocused_control(self):
        self.node.HasKeyboardFocus = False
        with self.assertRaisesRegex(Refused, "focused control is unavailable"):
            self.type()
        self.send.assert_not_called()

    def test_refuses_window_that_lost_foreground(self):
        self.desktop.front = 20
        with self.assertRaisesRegex(Refused, "must be in the foreground"):
            self.type()
        self.focus.assert_not_called()
        self.send.assert_not_called()

    def test_refuses_focus_that_touches_a_protected_region(self):
        self.desktop.add(30, Window("fake-bridge.exe", False, own=True), HUD_REGION, "Example badge")
        self.focus.return_value = self.control(rect=Rect(20, 40, HUD_REGION.left, 60))
        with self.assertRaisesRegex(Refused, "control is protected"):
            self.type()
        self.send.assert_not_called()

    def test_refuses_held_input(self):
        self.desktop.user.GetAsyncKeyState.side_effect = lambda key: 0x8000 if key == 0x10 else 0
        with self.assertRaisesRegex(Refused, "Release held mouse buttons or modifiers"):
            self.type()
        self.send.assert_not_called()

    def test_refuses_control_characters_and_surrogates(self):
        for char in ("\x00", "\n", "\x7f", "\x85", "\u2028", "\u202e", "\ud800"):
            with self.subTest(char=repr(char)), self.assertRaisesRegex(Refused, "plain text"):
                self.type("example" + char)
        self.send.assert_not_called()

    def test_enforces_text_length_and_boolean_flag(self):
        for text in (123, "", "x" * 2001):
            with self.assertRaisesRegex(Refused, "1 to 2000"):
                self.type(text)
        with self.assertRaisesRegex(Refused, "boolean Enter"):
            self.type(enter=1)
        self.send.assert_not_called()
        self.assertEqual(self.type("x" * 2000), {"typed": True})
        self.assertEqual(sum(len(batch) for batch in self.sent), 4000)

    def test_text_validator_requires_a_string(self):
        self.assertFalse(valid_focus_text(["x"]))

    def test_rechecks_the_same_focus_before_the_first_batch(self):
        self.focus.side_effect = [self.node, self.control()]
        with self.assertRaisesRegex(Refused, "lost focus"):
            self.type()
        self.send.assert_not_called()

    def test_rechecks_focus_between_batches_and_before_enter(self):
        failed = self.ops["WindowTypeFailed"]
        for text, reason in (("x" * 65, "could not send all"), ("x", "Enter could not be completed")):
            with self.subTest(text_length=len(text)):
                self.sent.clear()
                self.focus.side_effect = [self.node, self.node, self.control()]
                with self.assertRaisesRegex(failed, reason):
                    self.type(text, enter=True)
                self.assertEqual(len(self.sent), 1)

    def test_stops_within_one_small_batch_when_another_window_takes_the_front(self):
        failed = self.ops["WindowTypeFailed"]
        self.assertLessEqual(self.ops["_FOCUS_TYPE_BATCH"], 16)

        def steal_after_first(count, events, size):
            result = self.record_send(count, events, size)
            self.desktop.front = 20
            return result

        self.send.side_effect = steal_after_first
        with self.assertRaisesRegex(failed, "could not send all"):
            self.type("fake-secret-" * 10, enter=True)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.sent[0]), self.ops["_FOCUS_TYPE_BATCH"])

        # The last batch is checked afterwards too: the caller hears it may not have landed.
        self.sent.clear()
        self.desktop.front = 10
        with self.assertRaisesRegex(failed, "could not send all"):
            self.type("fake")
        self.assertEqual(len(self.sent), 1)

    def test_keyboard_guard_refuses_system_and_permanent_delete_chords(self):
        for keys in (("shift", "delete"), ("alt", "tab"), ("ctrl", "esc"), ("win", "r")):
            with self.subTest(keys=keys), self.assertRaises(Refused):
                self.key(*keys)
        self.send.assert_not_called()
        self.assertEqual(self.key("a", "ctrl"), {"sent": ["a", "ctrl"]})
        self.assertEqual(self.sent, [[(162, 0, 0), (65, 0, 0), (65, 0, 2), (162, 0, 2)]])


if __name__ == "__main__":
    unittest.main()
