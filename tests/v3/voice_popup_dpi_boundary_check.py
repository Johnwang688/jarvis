"""Win32 boundary checks for low-level voice pop-up hit testing."""

import ctypes
import unittest
from unittest.mock import Mock, call, patch

from windows.v3voice_popup import _Win32


class HookPoint(unittest.TestCase):
    def test_failed_context_switch_cannot_validate_a_physical_hit(self):
        api = _Win32()
        api.hwnd = 9
        user = api.user = Mock()
        user.SetThreadDpiAwarenessContext.return_value = None
        # At 150%, an unaware lookup of (300, 200) checks (450, 300)
        # physically. That point can hit the pop-up while (300, 200) is covered.
        for hit in (None, api.hwnd):
            with self.subTest(unaware_lookup=hit):
                user.reset_mock()
                user.WindowFromPoint.return_value = hit
                self.assertFalse(api.is_popup_at(300, 200))
                self.assertEqual(user.SetThreadDpiAwarenessContext.call_args_list, [call(-4)])
                user.WindowFromPoint.assert_not_called()

    def test_another_window_covering_the_point_is_rejected(self):
        api = _Win32()
        api.hwnd = 9
        user = api.user = Mock()
        user.SetThreadDpiAwarenessContext.return_value = 16
        user.WindowFromPoint.return_value = 10

        self.assertFalse(api.is_popup_at(300, 200))
        self.assertEqual(user.SetThreadDpiAwarenessContext.call_args_list, [call(-4), call(16)])

    @unittest.skipUnless(ctypes.sizeof(ctypes.c_void_p) == 8, "64-bit pointer ABI")
    def test_dpi_context_round_trips_through_ctypes(self):
        pointer = ctypes.c_void_p
        prototype = ctypes.CFUNCTYPE(pointer, pointer)
        previous = 0x1234_5678_ABCD_1234
        received = []

        @prototype
        def native_set_context(context):
            received.append(context)
            return previous

        user, gdi, kernel = Mock(), Mock(), Mock()
        user.SetThreadDpiAwarenessContext = prototype(ctypes.cast(native_set_context, pointer).value)
        user.LoadCursorW.return_value = 12
        user.CreateWindowExW.return_value = 9
        user.WindowFromPoint.return_value = 9
        kernel.GetModuleHandleW.return_value = 5
        api = _Win32()
        with patch.object(ctypes, "WinDLL", side_effect=(user, gdi, kernel), create=True), patch.object(
                ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, create=True):
            api.open(Mock(), Mock(), Mock())
        self.assertTrue(api.is_popup_at(300, 200))
        pmv2 = (1 << 64) - 4
        self.assertEqual(received, [pmv2, pmv2, previous])


if __name__ == "__main__":
    unittest.main()
