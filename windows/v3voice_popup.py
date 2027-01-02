"""A nonactivating Windows voice pop-up, with an offline PNG preview mode."""

import argparse
from collections import deque
import ctypes
from ctypes import wintypes as w
from dataclasses import replace
from math import ceil, hypot
import os
from pathlib import Path
import struct
import threading
from time import monotonic, sleep

from PIL import Image

if __package__:
    from . import v3voice_render as drawing
else:
    import v3voice_render as drawing


WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_MOVING = 0x0216
WM_NCHITTEST = 0x0084
WM_SETCURSOR = 0x0020
WM_NCLBUTTONDOWN = 0x00A1
WM_ENTERSIZEMOVE = 0x0231
WM_EXITSIZEMOVE = 0x0232
WM_POWERBROADCAST, PBT_APMSUSPEND = 0x0218, 4
WM_WTSSESSION_CHANGE, WTS_SESSION_LOCK = 0x02B1, 7
HTCLIENT = 1
HTCAPTION = 2
IDC_ARROW = 32512
IDC_HAND = 32649
ERROR_INVALID_HOOK_HANDLE = 1404
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
LLMHF_INJECTED = 0x01
LLMHF_LOWER_IL_INJECTED = 0x02
_INJECTED = LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED
_FRAME_SECONDS = 1 / 30
_COUNTDOWN_FRAME_SECONDS = 1 / 10
_CLICK_DROP_LIMIT = 3
_REHOOK_LIMIT = 3  # reinstalls per _REHOOK_SECONDS
_REHOOK_SECONDS = 60
_NOTICE_SECONDS = 5
_ANIMATED = ("listening", "working", "speaking")
_STATIC = ("resting", "finished", "problem")
_WINDOW_STYLE = 0x00080000 | 0x00000008 | 0x08000000 | 0x00000080
#               LAYERED      TOPMOST      NOACTIVATE   TOOLWINDOW


def physical_click(flags, message):
    return message == WM_LBUTTONUP and not flags & _INJECTED


def placement(work_area, dimensions, scale):
    left, _, right, bottom = work_area
    width, height = dimensions
    return left + (right - left - width) // 2, bottom - round(80 * scale) - height


def _drop_anchor(rect, work, scale):
    left, _, right, bottom = rect
    work_left, _, work_right, work_bottom = work
    center = (left + right) / 2
    width = right - left
    default_left, default_bottom = placement(work, (width, 0), scale)
    default_center = default_left + width / 2
    if hypot(center - default_center, bottom - default_bottom) <= 32 * scale:
        return None
    fraction = (center - work_left) / (work_right - work_left)
    distance = work_bottom - bottom
    return max(0, min(1, fraction)), max(0, distance) / scale


def _anchored_placement(work, size, scale, anchor):
    left, top, right, bottom = work
    width, height = size
    fraction, distance = anchor
    x = left + round(fraction * (right - left) - width / 2)
    y = bottom - round(distance * scale) - height
    return min(max(x, left), right - width), min(max(y, top), bottom - height)


def _stack_notice(panel, position, banner, work, gap):
    x, y = position
    left, top, right, bottom = work
    if banner.width > right - left:
        return panel, position
    banner_y = y - gap - banner.height
    if banner_y < top or banner_y + banner.height > bottom:
        banner_y = y + panel.height + gap
        if banner_y < top or banner_y + banner.height > bottom:
            return panel, position
    width = max(panel.width, banner.width)
    banner_x = x + (width - banner.width) // 2 - (width - panel.width) // 2
    banner_x = min(max(banner_x, left), right - banner.width)
    stack_x, stack_y = min(x, banner_x), min(y, banner_y)
    stack_right = max(x + panel.width, banner_x + banner.width)
    stack_bottom = max(y + panel.height, banner_y + banner.height)
    stacked = Image.new("RGBA", (stack_right - stack_x, stack_bottom - stack_y))
    stacked.paste(panel, (x - stack_x, y - stack_y))
    stacked.paste(banner, (banner_x - stack_x, banner_y - stack_y))
    return stacked, (stack_x, stack_y)


def premultiplied_bgra(image):
    red, green, blue, alpha = image.convert("RGBa").split()
    return Image.merge("RGBA", (blue, green, red, alpha)).tobytes()


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("screen", w.RECT), ("work", w.RECT), ("flags", w.DWORD)]


class _MouseEvent(ctypes.Structure):
    _fields_ = [("point", w.POINT), ("mouse_data", w.DWORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", ctypes.c_size_t)]


class _Message(ctypes.Structure):
    _fields_ = [("hwnd", w.HWND), ("message", w.UINT), ("wparam", w.WPARAM), ("lparam", w.LPARAM),
                ("time", w.DWORD), ("point", w.POINT), ("private", w.DWORD)]


class _Win32:
    """Own the message pump, hooks, window and top-down DIB on one thread."""

    def __init__(self):
        self.hwnd = self.dc = self.bitmap = self.previous = self.hook = self.signal = None
        self.dpi_context = self.registered = None
        self.shown = False
        self.dimensions = None
        self._draggable = False
        self._move_start = self._move_end = None
        self._drop_monitor = self._drop_foreground = None
        self._hook_messages = None
        self._rehook_due = self._rehooked = False
        self._rehooks = deque()
        self._away = False
        self._sessions = None

    def open(self, mouse_handler, button_at, on_unmatched_mouse):
        u = self.user = ctypes.WinDLL("user32", use_last_error=True)
        g = self.gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        k = self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        ptr, integer, result = ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t
        window_proc = ctypes.WINFUNCTYPE(result, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        hook_proc = ctypes.WINFUNCTYPE(result, integer, w.WPARAM, w.LPARAM)

        class WindowClass(ctypes.Structure):
            _fields_ = [("style", w.UINT), ("proc", window_proc), ("class_extra", integer),
                        ("window_extra", integer), ("instance", w.HINSTANCE), ("icon", w.HICON),
                        ("cursor", w.HANDLE), ("background", w.HBRUSH), ("menu", w.LPCWSTR),
                        ("name", w.LPCWSTR)]

        def signature(function, restype, *args):
            function.restype, function.argtypes = restype, args

        signature(k.GetModuleHandleW, w.HMODULE, w.LPCWSTR)
        signature(k.CreateEventW, w.HANDLE, ptr, w.BOOL, w.BOOL, w.LPCWSTR)
        signature(k.SetEvent, w.BOOL, w.HANDLE)
        signature(k.CloseHandle, w.BOOL, w.HANDLE)
        signature(k.GetTickCount64, ctypes.c_uint64)
        signature(u.SetThreadDpiAwarenessContext, ptr, ptr)
        signature(u.RegisterClassW, w.ATOM, ctypes.POINTER(WindowClass))
        signature(u.UnregisterClassW, w.BOOL, w.LPCWSTR, w.HINSTANCE)
        signature(u.CreateWindowExW, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                  integer, integer, integer, integer, w.HWND, w.HMENU, w.HINSTANCE, ptr)
        signature(u.DestroyWindow, w.BOOL, w.HWND)
        signature(u.ShowWindow, w.BOOL, w.HWND, integer)
        signature(u.SetWindowPos, w.BOOL, w.HWND, w.HWND,
                  integer, integer, integer, integer, w.UINT)
        signature(u.DefWindowProcW, result, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        signature(u.GetCursorPos, w.BOOL, ctypes.POINTER(w.POINT))
        signature(u.LoadCursorW, w.HANDLE, w.HINSTANCE, ptr)
        signature(u.SetCursor, w.HANDLE, w.HANDLE)
        signature(u.GetMessageTime, w.LONG)
        signature(u.GetForegroundWindow, w.HWND)
        signature(u.GetWindowRect, w.BOOL, w.HWND, ctypes.POINTER(w.RECT))
        signature(u.MonitorFromWindow, w.HMONITOR, w.HWND, w.DWORD)
        signature(u.MonitorFromPoint, w.HMONITOR, w.POINT, w.DWORD)
        signature(u.GetMonitorInfoW, w.BOOL, w.HMONITOR, ctypes.POINTER(_MonitorInfo))
        signature(u.GetDpiForWindow, w.UINT, w.HWND)
        signature(u.WindowFromPoint, w.HWND, w.POINT)
        signature(u.UpdateLayeredWindow, w.BOOL, w.HWND, w.HDC, ptr, ptr, w.HDC, ptr, w.DWORD, ptr, w.DWORD)
        signature(g.CreateCompatibleDC, w.HDC, w.HDC)
        signature(g.CreateDIBSection, w.HBITMAP, w.HDC, ptr, w.UINT, ctypes.POINTER(ptr), w.HANDLE, w.DWORD)
        signature(g.SelectObject, w.HGDIOBJ, w.HDC, w.HGDIOBJ)
        signature(g.DeleteObject, w.BOOL, w.HGDIOBJ)
        signature(g.DeleteDC, w.BOOL, w.HDC)
        signature(u.SetWindowsHookExW, w.HANDLE, integer, hook_proc, w.HINSTANCE, w.DWORD)
        signature(u.CallNextHookEx, result, w.HANDLE, integer, w.WPARAM, w.LPARAM)
        signature(u.UnhookWindowsHookEx, w.BOOL, w.HANDLE)
        signature(u.MsgWaitForMultipleObjectsEx, w.DWORD, w.DWORD, ctypes.POINTER(w.HANDLE),
                  w.DWORD, w.DWORD, w.DWORD)
        signature(u.PeekMessageW, w.BOOL, ctypes.POINTER(_Message), w.HWND, w.UINT, w.UINT, w.UINT)
        signature(u.DispatchMessageW, result, ctypes.POINTER(_Message))
        arrow = self._check(u.LoadCursorW(None, IDC_ARROW))
        hand = self._check(u.LoadCursorW(None, IDC_HAND))
        hook_messages = self._hook_messages = deque(maxlen=32)

        @window_proc
        def window_event(hwnd, message, wparam, lparam):
            if message == 0x0021:  # WM_MOUSEACTIVATE
                return 3  # MA_NOACTIVATE
            if (message, wparam) in ((WM_POWERBROADCAST, PBT_APMSUSPEND), (WM_WTSSESSION_CHANGE, WTS_SESSION_LOCK)):
                self._away = True
            if hwnd == self.hwnd:
                if message == WM_NCHITTEST:
                    x = ctypes.c_short(lparam & 0xFFFF).value
                    y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
                    return HTCAPTION if self._draggable and not button_at(x, y) else HTCLIENT
                if message == WM_SETCURSOR and (lparam & 0xFFFF) in (HTCLIENT, HTCAPTION):
                    point = w.POINT()
                    over_button = u.GetCursorPos(ctypes.byref(point)) and button_at(point.x, point.y)
                    u.SetCursor(hand if over_button else arrow)
                    return 1
                if message == WM_NCLBUTTONDOWN and not self._draggable:
                    return 0  # A caption press may have queued before an approval painted.
                if message == WM_ENTERSIZEMOVE and self._draggable:
                    self._move_start = self._window_rect()
                if message == WM_MOVING and self._move_start is not None:
                    rect = ctypes.cast(lparam, ctypes.POINTER(w.RECT)).contents
                    u.SetWindowPos(hwnd, None, rect.left, rect.top, 0, 0,
                                   SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
                    return 1  # TRUE
                if message == WM_EXITSIZEMOVE and self._move_start is not None:
                    rect = self._window_rect()
                    if rect is not None and rect[:2] != self._move_start[:2]:
                        self._move_end = rect
                    self._move_start = None
                if message in (WM_LBUTTONDOWN, WM_LBUTTONUP):
                    received = message, u.GetMessageTime() & 0xFFFFFFFF
                    if received in hook_messages:
                        hook_messages.remove(received)
                    elif self.hook:
                        # A window message cannot prove physical input. Use it only to
                        # report a missing hook event, never as an approval fallback.
                        on_unmatched_mouse()
                        # Windows may have removed a hook that timed out while keeping
                        # our handle valid-looking. Reinstall it after this pump pass.
                        self._rehook_due = True
                    return 0
            return u.DefWindowProcW(hwnd, message, wparam, lparam)

        @hook_proc
        def mouse_event(code, message, data):
            try:
                if code == 0 and message in (WM_LBUTTONDOWN, WM_LBUTTONUP):
                    event = ctypes.cast(data, ctypes.POINTER(_MouseEvent)).contents
                    hook_messages.append((message, event.time))
                    # Expand the message's 32-bit uptime to the same clock
                    # used by paint(), including across a DWORD wrap.
                    now = k.GetTickCount64()
                    event_time = now - ((now - event.time) & 0xFFFFFFFF)
                    mouse_handler(event.flags, message, event.point.x, event.point.y, event_time)
            except Exception:
                pass  # A failed hit check cannot deliver a click.
            return u.CallNextHookEx(None, code, message, data)

        self.window_proc, self.mouse_proc = window_event, mouse_event
        self.dpi_context = self._check(u.SetThreadDpiAwarenessContext(-4))  # per-monitor v2
        self.signal = self._check(k.CreateEventW(None, False, False, None))  # auto-reset
        self.instance = self._check(k.GetModuleHandleW(None))
        self.name = f"JarvisVoicePopup-{id(self):x}"
        klass = WindowClass(proc=self.window_proc, instance=self.instance, cursor=arrow, name=self.name)
        self.registered = self._check(u.RegisterClassW(ctypes.byref(klass)))
        self.hwnd = self._new_window(0, 0)
        self.dc = self._check(g.CreateCompatibleDC(None))
        self.bits = ptr()
        self.blend = (ctypes.c_ubyte * 4)(0, 0, 255, 1)  # AC_SRC_OVER, AC_SRC_ALPHA

    @staticmethod
    def _check(value):
        if not value:
            raise ctypes.WinError(ctypes.get_last_error())
        return value

    def _new_window(self, x, y):
        return self._check(self.user.CreateWindowExW(
            _WINDOW_STYLE, self.name, "Jarvis Voice", 0x80000000,
            x, y, 1, 1, None, None, self.instance, None))

    def _foreground_monitor(self):
        u = self.user
        foreground = u.GetForegroundWindow()
        return self._check(u.MonitorFromWindow(foreground, 2) if foreground
                           else u.MonitorFromPoint(w.POINT(0, 0), 1))  # nearest, or primary

    def monitor(self):
        foreground = self._foreground_monitor()
        # Stay on the drop display until the foreground moves to another display.
        if self._drop_monitor is not None and foreground == self._drop_foreground:
            try:
                return self._monitor_geometry(self._drop_monitor)
            except OSError:
                pass  # The drop monitor may have been disconnected.
        self._drop_monitor = self._drop_foreground = None
        return self._monitor_geometry(foreground)

    def _monitor_geometry(self, target):
        u = self.user
        info = _MonitorInfo(size=ctypes.sizeof(_MonitorInfo))
        self._check(u.GetMonitorInfoW(target, ctypes.byref(info)))
        work = info.work
        if u.MonitorFromWindow(self.hwnd, 2) == target:
            dpi = self._check(u.GetDpiForWindow(self.hwnd))
        else:
            # A foreground app's HWND can report virtualized DPI. Query our own
            # per-monitor-aware HWND on that display, before showing the frame.
            probe = self._new_window((work.left + work.right) // 2, (work.top + work.bottom) // 2)
            try:
                dpi = self._check(u.GetDpiForWindow(probe))
            finally:
                u.DestroyWindow(probe)
        return (work.left, work.top, work.right, work.bottom), dpi / 96

    def _window_rect(self):
        rect = w.RECT()
        if self.user.GetWindowRect(self.hwnd, ctypes.byref(rect)):
            return rect.left, rect.top, rect.right, rect.bottom

    def watch_away(self):
        """Windows tells every window about sleep, but about a lock only those that asked."""
        try:
            sessions = ctypes.WinDLL("wtsapi32", use_last_error=True)
            sessions.WTSRegisterSessionNotification.argtypes = (w.HWND, w.DWORD)
            sessions.WTSUnRegisterSessionNotification.argtypes = (w.HWND,)
            if sessions.WTSRegisterSessionNotification(self.hwnd, 0):  # NOTIFY_FOR_THIS_SESSION
                self._sessions = sessions
        except OSError:
            pass  # GPT-Live still closes by itself when nobody talks.

    def take_away(self):
        away, self._away = self._away, False
        return away

    def set_draggable(self, enabled):
        self._draggable = enabled

    def take_move(self):
        rect, self._move_end = self._move_end, None
        if rect is not None:
            self._drop_monitor = self._check(self.user.MonitorFromWindow(self.hwnd, 2))
            self._drop_foreground = self._foreground_monitor()
            work, scale = self._monitor_geometry(self._drop_monitor)
            return rect, work, scale

    def _free_bitmap(self):
        if self.previous:
            self.gdi.SelectObject(self.dc, self.previous)
        if self.bitmap:
            self.gdi.DeleteObject(self.bitmap)
        self.bitmap = self.previous = self.dimensions = None

    def paint(self, position, dimensions, data):
        ref = ctypes.byref
        if dimensions != self.dimensions:
            self._free_bitmap()
            width, height = dimensions
            info = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0) + bytes(4)
            self.bitmap = self._check(self.gdi.CreateDIBSection(self.dc, info, 0, ref(self.bits), None, 0))
            self._check(self.bits)
            self.previous = self._check(self.gdi.SelectObject(self.dc, self.bitmap))
            self.dimensions = dimensions
        ctypes.memmove(self.bits, data, len(data))
        self._check(self.user.UpdateLayeredWindow(
            self.hwnd, None, ref(w.POINT(*position)), ref(w.SIZE(*dimensions)), self.dc,
            ref(w.POINT(0, 0)), 0, ref(self.blend), 2))  # ULW_ALPHA
        if not self.shown:
            self.user.ShowWindow(self.hwnd, 4)  # SW_SHOWNOACTIVATE
            self.shown = True
        self.painted_at = self.kernel.GetTickCount64()

    def hide(self):
        if self.shown:
            self.user.ShowWindow(self.hwnd, 0)  # SW_HIDE
            self.shown = False

    def watch_mouse(self, enabled):
        if enabled and not self.hook:
            self.hook = self._check(self.user.SetWindowsHookExW(14, self.mouse_proc, self.instance, 0))
        elif not enabled and self.hook:
            if not self.user.UnhookWindowsHookEx(self.hook):
                if ctypes.get_last_error() != ERROR_INVALID_HOOK_HANDLE:
                    self._check(False)
            self.hook = None

    def is_popup_at(self, x, y):
        # Windows runs low-level hook callbacks in the process DPI awareness
        # (unaware for this helper), not this thread's per-monitor context.
        # Hook points are physical, so an unaware lookup on a scaled display
        # misses the pop-up and every click on it would be ignored.
        previous = self.user.SetThreadDpiAwarenessContext(-4)
        if not previous:
            return False  # An unaware lookup could match a different physical point.
        try:
            return self.user.WindowFromPoint(w.POINT(x, y)) == self.hwnd
        finally:
            self.user.SetThreadDpiAwarenessContext(previous)

    def wake(self):
        self._check(self.kernel.SetEvent(self.signal))

    def wait(self, timeout):
        milliseconds = 0xFFFFFFFF if timeout is None else ceil(timeout * 1000)
        handles = (w.HANDLE * 1)(self.signal)
        u = self.user
        if u.MsgWaitForMultipleObjectsEx(1, handles, milliseconds, 0x04FF, 4) == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())  # QS_ALLINPUT, MWMO_INPUTAVAILABLE
        message = _Message()
        ref = ctypes.byref(message)
        for _ in range(32):
            if not u.PeekMessageW(ref, None, 0, 0, 1):  # PM_REMOVE
                break
            if message.message == 0x0012:  # WM_QUIT
                return False
            u.DispatchMessageW(ref)
            if self._move_end is not None:
                break
        if self._rehook_due:
            self._rehook_due = False
            self._reinstall_hook()
        return True

    def _reinstall_hook(self):
        if not self.hook:
            return
        now = monotonic()
        while self._rehooks and now - self._rehooks[0] >= _REHOOK_SECONDS:
            self._rehooks.popleft()
        if len(self._rehooks) >= _REHOOK_LIMIT:
            return
        self._rehooks.append(now)
        try:
            self.watch_mouse(False)
        except OSError:
            self.hook = None  # Already gone. Install a fresh one below.
        if self._hook_messages is not None:
            self._hook_messages.clear()
        self.watch_mouse(True)
        self._rehooked = True

    def take_rehooked(self):
        rehooked, self._rehooked = self._rehooked, False
        return rehooked

    def close(self):
        if self.hook:
            self.user.UnhookWindowsHookEx(self.hook)
        if self.dc:
            self._free_bitmap()
            self.gdi.DeleteDC(self.dc)
        if self._sessions is not None:
            self._sessions.WTSUnRegisterSessionNotification(self.hwnd)
        if self.hwnd:
            self.user.DestroyWindow(self.hwnd)
        if self.registered:
            self.user.UnregisterClassW(self.name, self.instance)
        if self.signal:
            self.kernel.CloseHandle(self.signal)
        if self.dpi_context:
            self.user.SetThreadDpiAwarenessContext(self.dpi_context)


class Popup:
    """Publish immutable state from any thread. Clicks run on the window thread.

    The approval callback receives id, digest and decision. The mute callback
    receives the control name. Both should return promptly.
    """

    def __init__(self, on_click=None, *, on_mute=None, on_drop=None, anchor=None, on_anchor_change=None,
                 on_away=None, win32=None, font_paths=()):
        self._on_click = on_click
        self._on_mute = on_mute
        self.on_action = None  # Receives do and id for a panel row's button.
        self._on_away = on_away  # The PC is being locked or put to sleep.
        self._on_drop = on_drop
        self._anchor, self._on_anchor_change = anchor, on_anchor_change
        self._fonts = tuple(font_paths)
        self._state = drawing.PopupState()
        self._countdown = None
        self._publication = self._revision = 0
        self._click_until = None
        self._notice = None
        self._closed = False
        self._lock = threading.RLock()
        self._thread = self._active = None
        self._shown = self._pressed = self._pending = None
        self._drop_revision, self._drop_count = -1, 0
        self._drop_reasons = []
        self.error = None
        if win32 is not None or os.name == "nt":
            api = win32 if win32 is not None else _Win32()
            self._thread = threading.Thread(target=self._run, args=(api,), name="Jarvis voice popup", daemon=True)
            self._thread.start()

    def set(self, state, *, expires_in=None, click_expires_in=None, refresh=False):
        """Publish a state, optionally animating its approval from link seconds.

        A playback update may refresh the same shown approval. Other
        publications supersede the previous click target.
        """
        with self._lock:
            if self._closed:
                return
            if type(state.kind) is not str or state.kind not in ("hidden", "resting", *drawing.LABELS):
                state = drawing.PopupState()
            if state.kind == "hidden":
                self._notice = None
            if type(state.t) not in (int, float) or not -(2**53) <= state.t <= 2**53:
                state = replace(state, t=0.0)
            if state.kind in _STATIC:
                state = drawing.PopupState(kind=state.kind, t=state.t, label=drawing._clean(state.label),
                                           line=drawing._clean(state.line), sub=drawing._clean(state.sub),
                                           mic_muted=state.mic_muted, speaker_muted=state.speaker_muted,
                                           jobs=state.jobs, asks=state.asks)
                if state == self._state:
                    return
            previous = self._state
            level_only = state.kind == "listening" and replace(state, level=previous.level) == previous
            same_card = (refresh and self._click_until is not None
                         and drawing.valid_duration(click_expires_in)
                         and drawing.buttons_enabled(previous) and drawing.buttons_enabled(state)
                         and (state.id, state.digest, state.line) == (previous.id, previous.digest, previous.line))
            old_click_until = self._click_until
            self._countdown = None
            self._click_until = None
            if state.kind in drawing.APPROVALS and drawing.valid_duration(click_expires_in):
                self._click_until = monotonic() + click_expires_in
                if same_card:
                    self._click_until = min(self._click_until, old_click_until)
            if state.kind in drawing.APPROVALS and expires_in is not None:
                if not drawing.valid_duration(expires_in):
                    state = replace(state, expires=0, buttons=state.buttons and self._click_until is not None)
                elif drawing.buttons_enabled(state):
                    self._countdown = monotonic() + expires_in, expires_in
            self._state = state
            self._publication += 1
            if not (same_card or level_only):
                self._revision += 1
            self._wake()

    def notice(self, state):
        """Show a temporary notice alongside the current state."""
        with self._lock:
            if not self._closed:
                self._notice = state, monotonic() + _NOTICE_SECONDS
                self._wake()

    def _wake(self):
        if self._active is not None:
            try:
                self._active.wake()
            except (OSError, ctypes.ArgumentError) as error:
                self.error = error

    def close(self):
        with self._lock:
            self._closed = True
            if self._active is not None:
                self._active.wake()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()

    def _mouse(self, flags, message, x, y, event_time):
        # Hook work only. Deliver the callback after returning to the message pump.
        if message not in (WM_LBUTTONDOWN, WM_LBUTTONUP) or self._shown is None:
            return
        pressed, self._pressed = self._pressed, None
        if not self._active.is_popup_at(x, y):
            return
        target, state, painted_at = self._shown
        if event_time <= painted_at:
            self._drop("stale paint")  # Same-tick input cannot be placed reliably on either card.
            return
        if flags & _INJECTED:
            self._drop("injected")
            return
        if not self._clickable(target, state):
            self._drop("not clickable")
            return
        action = self._hit_button(target, state, x, y)
        if action is None:
            if pressed is not None or state.kind in drawing.APPROVALS:
                self._drop("missed buttons")
            return
        hit = target, action
        if message == WM_LBUTTONDOWN:
            self._pressed = hit
        elif physical_click(flags, message) and pressed == hit:
            self._pending = hit
        else:
            self._drop("press/release mismatch")

    def _hit_button(self, target, state, x, y):
        _, position, scale = target
        return drawing.hit_test(state, x - position[0], y - position[1],
                                scale=scale, font_paths=self._fonts)

    def _button_at(self, x, y):
        if self._shown is not None:
            target, state, _ = self._shown
            return self._clickable(target, state) and self._hit_button(target, state, x, y)
        return False

    def _unmatched_mouse(self):
        if self._shown is not None and self._clickable(*self._shown[:2]):
            self._drop("hook event missing or late")

    def _drop(self, reason):
        # Hook and window callbacks queue fixed text. The log runs after the pump.
        if self._on_drop is None or self._shown is None:
            return
        revision = self._shown[0][0]
        if revision != self._drop_revision:
            self._drop_revision, self._drop_count = revision, 0
        if self._drop_count < _CLICK_DROP_LIMIT:
            self._drop_count += 1
            self._drop_reasons.append(reason)

    def _clickable(self, target, state):
        with self._lock:
            if self._closed or target[0] != self._revision or state.kind == "hidden":
                return False
            if state.kind not in drawing.APPROVALS:
                return True
            return (drawing.buttons_enabled(state)
                    and (self._click_until is None or monotonic() < self._click_until)
                    and (self._click_until is not None or self._countdown is None
                         or monotonic() < self._countdown[0]))

    def _run(self, api):
        try:
            api.open(self._mouse, self._button_at, self._unmatched_mouse)
            if self._on_away is not None:
                api.watch_away()
            with self._lock:
                self._active = api
            start = monotonic()
            deadline, last_publication, answered, last_notice = None, -1, -1, None
            dx = dy = panel_width = panel_height = 0
            while True:
                move = api.take_move()
                if move is not None:
                    self._shown = self._pressed = self._pending = None
                    rect, work, scale = move
                    # The layered window can also contain a notice.
                    x, y = rect[0] + dx, rect[1] + dy
                    self._anchor = _drop_anchor((x, y, x + panel_width, y + panel_height), work, scale)
                    if self._on_anchor_change is not None:
                        self._on_anchor_change(self._anchor)
                with self._lock:
                    if self._closed:
                        break
                    state, revision, countdown = self._state, self._revision, self._countdown
                    publication = self._publication
                    click_until = self._click_until
                    now = monotonic()
                    if self._notice is not None and self._notice[1] <= now:
                        self._notice = None
                    notice = self._notice
                timeout = None
                if state.kind == "hidden":
                    if self._shown is not None or move is not None:
                        self._shown = self._pressed = None
                        api.set_draggable(False)
                        api.watch_mouse(False)
                        api.hide()
                else:
                    if (move is not None or publication != last_publication or notice is not last_notice
                            or (deadline is not None and now >= deadline)):
                        expires_at = None
                        if countdown is not None:
                            expires_at, duration = countdown
                            left = max(0, (expires_at - now) / duration)
                            state = replace(state, expires=left)
                            if not left and click_until is not None and state.kind == "asking":
                                state = replace(state, kind="needs_click", label=drawing.LABELS["needs_click"],
                                                sub=drawing.CLICK_HINT)
                        if click_until is not None and now >= click_until:
                            state = replace(state, click_live=False)
                        timed = expires_at is not None and now < expires_at
                        animated = state.kind in _ANIMATED or timed
                        if animated:
                            state = replace(state, t=state.t + now - start)
                        work, monitor_scale = api.monitor()
                        scale = monitor_scale
                        enabled = drawing.buttons_enabled(state)
                        panel = drawing.render(state, scale=scale, font_paths=self._fonts)
                        if self._anchor is None:
                            position = placement(work, panel.size, scale)
                        else:
                            available = work[2] - work[0], work[3] - work[1]
                            while panel.width > available[0] or panel.height > available[1]:
                                # Re-render at the scale used by hit_test on very small work areas.
                                scale *= min(available[0] / panel.width, available[1] / panel.height, .99)
                                panel = drawing.render(state, scale=scale, font_paths=self._fonts)
                            position = _anchored_placement(work, panel.size, monitor_scale, self._anchor)
                        target = revision, position, scale
                        same_target = self._shown is not None and self._shown[0] == target
                        if not same_target:
                            self._shown = self._pressed = None
                        frame, paint_at = panel, position
                        if notice is not None:
                            banner = drawing.render(notice[0], scale=scale, font_paths=self._fonts, controls=False)
                            frame, paint_at = _stack_notice(panel, position, banner, work, round(8 * scale))
                        api.paint(paint_at, frame.size, premultiplied_bgra(frame))
                        dx, dy = position[0] - paint_at[0], position[1] - paint_at[1]
                        panel_width, panel_height = panel.size
                        painted_at = self._shown[2] if same_target else api.painted_at
                        self._shown = target, state, painted_at
                        api.set_draggable(not enabled)
                        api.watch_mouse(True)
                        interval = _COUNTDOWN_FRAME_SECONDS if timed else _FRAME_SECONDS
                        deadline = now + interval if animated else None
                        if timed:
                            deadline = min(deadline, expires_at)
                        if click_until is not None and now < click_until:
                            deadline = click_until if deadline is None else min(deadline, click_until)
                        if notice is not None:
                            deadline = notice[1] if deadline is None else min(deadline, notice[1])
                    if deadline is not None:
                        timeout = max(0, deadline - monotonic())
                last_publication = publication
                last_notice = notice
                pending, self._pending = self._pending, None
                if pending is not None and self._shown is not None:
                    target, action = pending
                    if target == self._shown[0]:
                        # Serialize delivery with state publications. The callback only queues work.
                        with self._lock:
                            shown_state = self._shown[1]
                            if not self._clickable(target, shown_state):
                                self._drop("not clickable")
                            elif action in drawing.MUTE_ACTIONS and shown_state.kind not in drawing.APPROVALS:
                                if self._on_mute is not None:
                                    self._on_mute(action)
                            elif type(action) is tuple:
                                if self.on_action is not None:
                                    self.on_action(*action)
                            elif revision == answered:
                                self._drop("already answered")
                            elif action in ("approve", "deny") and self._on_click is not None:
                                answered = revision
                                self._on_click({"id": shown_state.id, "digest": shown_state.digest,
                                                "decision": action})
                    else:
                        self._drop("press/release mismatch")
                for reason in self._drop_reasons:
                    self._on_drop(reason)
                self._drop_reasons.clear()
                if not api.wait(timeout):
                    break
                if self._on_away is not None and api.take_away():
                    self._on_away()
                if getattr(api, "take_rehooked", lambda: False)():
                    self._pressed = None  # A press seen before the reinstall cannot pair with a release after it.
        except (OSError, ctypes.ArgumentError) as error:
            self.error = error
        finally:
            with self._lock:
                self._active = None
                self._closed = True
            api.close()


def _sample_states():
    state = drawing.PopupState()
    events = (
        {"kind": "state", "state": "resting"},
        {"kind": "partial", "text": "open the practice folder and start a…"},
        {"kind": "heard", "text": "Opening the practice folder"},
        {"kind": "say", "text": "The folder is open, and the practice thread is running."},
        {"kind": "asking", "sentence": "Send “use the smaller logo” to the practice thread",
         "expires_in": 60, "id": "sample-approval", "digest": "sample-digest"},
        {"kind": "asking", "sentence": "Pay $12.00 for the example domain renewal",
         "expires_in": 60, "voice_allowed": False, "id": "sample-click", "digest": "click-digest"},
        {"kind": "notice", "title": "Practice thread", "text": "Login page fixed, two tests added."},
        {"kind": "error"},
    )
    states = [state, *(drawing.state_from_event(state, event) for event in events)]
    samples = {
        "listening": {"level": .72}, "working": {"sub": '“open the practice folder and…”'},
        "speaking": {"level": .56}, "asking": {"expires": .62}, "needs_click": {"expires": .88},
    }
    return tuple(replace(state, **samples.get(state.kind, {})) for state in states)


def _render_dir(folder):
    folder.mkdir(parents=True, exist_ok=True)
    for state in _sample_states():
        drawing.render(state).save(folder / f"{state.kind}.png")
        if state.kind == "listening":
            for index, t in enumerate((.25, .5, .75), 1):
                drawing.render(replace(state, t=t)).save(folder / f"listening-{index}.png")
        if state.kind == "resting":
            drawing.render(replace(state, mic_muted=True, speaker_muted=True)).save(folder / "resting-muted.png")
        if state.kind == "speaking":
            drawing.render(replace(state, speaker_muted=True)).save(folder / "speaking-muted.png")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--render-dir", type=Path, metavar="FOLDER")
    mode.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    if args.render_dir is not None:
        _render_dir(args.render_dir)
        return
    if os.name != "nt":
        parser.error("--demo requires Windows")
    popup = Popup()
    try:
        states = _sample_states()
        seconds = 20 / len(states)
        for state in states:
            popup.set(state, expires_in=seconds)
            sleep(seconds)
    finally:
        popup.close()
    if popup.error is not None:
        parser.exit(1, "The Windows pop-up could not be displayed.\n")


if __name__ == "__main__":
    main()
