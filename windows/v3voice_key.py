"""Physical push-to-talk for Windows: Right Ctrl, or another key from KEYS."""

from contextlib import contextmanager
from queue import Empty, SimpleQueue
import threading
import time


RIGHT_CTRL, RIGHT_ALT = 0xA3, 0xA5
KEYS = {"right-ctrl": (RIGHT_CTRL, "Right Ctrl"), "right-alt": (RIGHT_ALT, "Right Alt")}
# Apps open their menu when Alt is pressed and let go by itself, so they never get to see it.
KEPT_FROM_APPS = frozenset({RIGHT_ALT})
HOLD_SECONDS = 120
# A double tap is two clean presses, each shorter than TAP_SECONDS, starting within DOUBLE_SECONDS.
TAP_SECONDS = 0.25
DOUBLE_SECONDS = 0.4
_DOWN = (0x0100, 0x0104)
_UP = (0x0101, 0x0105)
_INJECTED = 0x02 | 0x10


def physical_event(key, flags, message):
    if flags & _INJECTED or message not in (*_DOWN, *_UP):
        return None
    return key, message in _DOWN


def kept(key, flags, message, talk, is_down):
    """Whether the talk key stays hidden from every app. One that Windows already counts as down, because it was held before
    this began, goes through until it is up: hiding only its end would leave it stuck."""
    return (key == talk and key in KEPT_FROM_APPS and physical_event(key, flags, message) is not None
            and not is_down(key))


class Hold:
    def __init__(self, on_key, on_double=None, key=RIGHT_CTRL):
        self._on_key, self._on_double, self._key = on_key, on_double, key
        self._pressed = set()
        self._until = None
        self._down_at = self._tap_at = None  # Starts of the press in progress and of the last tap.

    def end(self):
        if self._until is not None:
            self._until = None
            self._on_key(False)

    def tick(self, now):
        if self._until is not None and now >= self._until:
            self.end()

    def event(self, key, down, now):
        self.tick(now)
        if not down:
            self._pressed.discard(key)
            if key == self._key:
                self.end()
                self._released(now)
        elif key not in self._pressed:
            self._pressed.add(key)
            if key != self._key:
                self.end()
                self._down_at = self._tap_at = None  # A shortcut is not a tap.
            elif len(self._pressed) == 1:
                self._until = now + HOLD_SECONDS
                self._down_at = now
                self._on_key(True)

    def _released(self, now):
        started, self._down_at = self._down_at, None
        if started is None or now - started >= TAP_SECONDS:
            self._tap_at = None
        elif self._tap_at is None or started - self._tap_at > DOUBLE_SECONDS:
            self._tap_at = started
        else:
            self._tap_at = None
            if self._on_double is not None:
                self._on_double()


class WindowsHook:
    def __init__(self, talk=RIGHT_CTRL):
        self._talk = talk

    @contextmanager
    def open(self, enqueue):
        import ctypes as c
        from ctypes import wintypes as w

        class Key(c.Structure):
            _fields_ = [("key", w.DWORD), ("scan", w.DWORD), ("flags", w.DWORD),
                        ("time", w.DWORD), ("extra", c.c_size_t)]

        callback_type = c.WINFUNCTYPE(c.c_ssize_t, c.c_int, w.WPARAM, w.LPARAM)
        user = c.WinDLL("user32", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.GetModuleHandleW.argtypes = (w.LPCWSTR,)
        kernel.GetModuleHandleW.restype = w.HMODULE
        user.SetWindowsHookExW.argtypes = (c.c_int, callback_type, w.HINSTANCE, w.DWORD)
        user.SetWindowsHookExW.restype = w.HANDLE
        user.UnhookWindowsHookEx.argtypes = (w.HANDLE,)
        user.CallNextHookEx.argtypes = (w.HANDLE, c.c_int, w.WPARAM, w.LPARAM)
        user.CallNextHookEx.restype = c.c_ssize_t
        user.GetAsyncKeyState.argtypes = (c.c_int,)
        user.GetAsyncKeyState.restype = c.c_short
        user.MsgWaitForMultipleObjects.argtypes = (w.DWORD, c.c_void_p, w.BOOL, w.DWORD, w.DWORD)
        user.PeekMessageW.argtypes = (c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
        user.TranslateMessage.argtypes = (c.POINTER(w.MSG),)
        user.DispatchMessageW.argtypes = (c.POINTER(w.MSG),)
        user.DispatchMessageW.restype = c.c_ssize_t

        def is_down(key):       # inside the hook this is still the state from before the event
            return user.GetAsyncKeyState(key) < 0

        @callback_type
        def callback(code, message, address):
            if code == 0:
                data = c.cast(address, c.POINTER(Key)).contents
                enqueue(data.key, data.flags, message)
                if kept(data.key, data.flags, message, self._talk, is_down):
                    return 1
            return user.CallNextHookEx(None, code, message, address)

        message = w.MSG()
        handle = user.SetWindowsHookExW(13, callback, kernel.GetModuleHandleW(None), 0)
        if not handle:
            raise OSError("Could not install the talk key hook.")

        def pump():
            user.MsgWaitForMultipleObjects(0, None, False, 20, 0x04FF)
            while user.PeekMessageW(c.byref(message), None, 0, 0, 1):
                user.TranslateMessage(c.byref(message))
                user.DispatchMessageW(c.byref(message))

        try:
            yield pump
        finally:
            user.UnhookWindowsHookEx(handle)


class TalkKey:
    def __init__(self, on_key, *, hook=None, on_error=None, on_double=None, clock=time.monotonic,
                 talk=RIGHT_CTRL):
        self._hold = Hold(on_key, on_double, talk)
        self._hook = WindowsHook(talk) if hook is None else hook
        self._on_error, self._clock = on_error, clock
        self._events = SimpleQueue()
        self._stop = threading.Event()
        self._thread = None

    def enqueue(self, key, flags, message):
        self._events.put((key, flags, message))

    def drain(self):
        while True:
            try:
                event = physical_event(*self._events.get_nowait())
            except Empty:
                break
            if event is not None:
                self._hold.event(*event, self._clock())
        self._hold.tick(self._clock())

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()

    def _run(self):
        try:
            with self._hook.open(self.enqueue) as pump:
                while not self._stop.is_set():
                    pump()
                    self.drain()
        except Exception:
            if self._on_error is not None:
                self._on_error("Talk key stopped after a hook error.")
        finally:
            self._hold.end()
