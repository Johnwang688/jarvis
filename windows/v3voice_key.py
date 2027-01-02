"""Physical push-to-talk for Windows: Right Ctrl, or another choice from KEYS."""

from contextlib import contextmanager
from queue import Empty, SimpleQueue
import threading
import time


LEFT_CTRL, RIGHT_CTRL, LEFT_ALT, RIGHT_ALT = 0xA2, 0xA3, 0xA4, 0xA5
LEFT_BOTH = frozenset({LEFT_CTRL, LEFT_ALT})
_SIDELESS = {0x11: LEFT_CTRL, 0x12: LEFT_ALT}     # a program may send Ctrl or Alt without a side: that is the left one
KEYS = {"right-ctrl": (RIGHT_CTRL, "Right Ctrl"), "right-alt": (RIGHT_ALT, "Right Alt"),
        "left-ctrl-alt": (LEFT_BOTH, "left Ctrl+Alt")}
# Apps open their menu when Alt is pressed and let go by itself, so they never get to see it.
KEPT_FROM_APPS = frozenset({RIGHT_ALT})
HOLD_SECONDS = 120
# A double tap is two clean presses, each shorter than TAP_SECONDS, starting within DOUBLE_SECONDS.
TAP_SECONDS = 0.25
DOUBLE_SECONDS = 0.4
SETTLE_SECONDS = 0.1    # Windows counts a key as down a moment after the hook has seen it
_NO_KEY = 0xE8          # assigned to nothing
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


class Chord:
    """Two keys held together, and no other. Every app still gets them, as they are part of other shortcuts.

    It begins once they were held for TAP_SECONDS, so a tap or a quick shortcut is nothing at all. A third key calls off
    what had begun: then `on_forget` comes in place of the end.

    Once a program has let go of one of the keys, Windows counts it as up while he still holds it. `unsure` is for that:
    until the key is heard of again, Windows isn't asked about it.
    """

    def __init__(self, on_key, on_forget, keys, *, is_down, settle):
        self._on_key, self._on_forget, self._keys = on_key, on_forget, keys
        self._is_down, self._settle = is_down, settle
        self._pressed = {}      # key -> when
        self._unsure = set()
        self._since = self._until = None

    def end(self):
        self._since = None
        if self._until is not None:
            self._until = None
            self._on_key(False)

    def tick(self, now):
        """Once every event so far was taken in: a key that is up by now, without one, was let go out of sight.

        That happens on the lock screen and after Ctrl+Alt+Del.
        """
        gone = [key for key, at in self._pressed.items()
                if key not in self._unsure and now - at >= SETTLE_SECONDS and not self._is_down(key)]
        for key in gone:
            del self._pressed[key]
        if self._keys.intersection(gone):
            self._call_off()
        self._advance(now)

    def unsure(self, key):
        self._unsure.add(key)

    def _advance(self, now):
        if self._since is not None and now - self._since >= TAP_SECONDS:
            self._since, self._until = None, now + HOLD_SECONDS
            self._on_key(True)
        elif self._until is not None and now >= self._until:
            self.end()

    def event(self, key, down, now):
        self._advance(now)
        if key in self._unsure:
            self._unsure.discard(key)
            if down and key in self._pressed:       # a repeat: Windows counts it as down again in a moment
                self._pressed[key] = now
        if not down:
            self._pressed.pop(key, None)
            if key in self._keys:
                self.end()
        elif key not in self._pressed:
            self._pressed[key] = now
            if self._pressed.keys() == self._keys:
                self._since = now
                self._settle()
            else:
                self._call_off()

    def _call_off(self):
        self._since = None
        if self._until is not None:
            self._until = None
            self._on_forget()


class WindowsHook:
    def __init__(self, talk=RIGHT_CTRL):
        self._talk = talk
        self._user = None

    def is_down(self, key):     # inside the hook this is still the state from before the event
        return self._user.GetAsyncKeyState(key) < 0

    def settle(self):
        """Press a key that does nothing. An Alt with another key after it opens no menu when it is let go."""
        for flags in (0, 2):
            self._user.keybd_event(_NO_KEY, 0, flags, 0)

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
        user.keybd_event.argtypes = (w.BYTE, w.BYTE, w.DWORD, c.c_size_t)
        user.keybd_event.restype = None
        user.MsgWaitForMultipleObjects.argtypes = (w.DWORD, c.c_void_p, w.BOOL, w.DWORD, w.DWORD)
        user.PeekMessageW.argtypes = (c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
        user.TranslateMessage.argtypes = (c.POINTER(w.MSG),)
        user.DispatchMessageW.argtypes = (c.POINTER(w.MSG),)
        user.DispatchMessageW.restype = c.c_ssize_t

        self._user = user

        @callback_type
        def callback(code, message, address):
            if code == 0:
                data = c.cast(address, c.POINTER(Key)).contents
                enqueue(data.key, data.flags, message)
                if kept(data.key, data.flags, message, self._talk, self.is_down):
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
    """Two keys have no double tap. What `on_forget` calls off was never said."""

    def __init__(self, on_key, *, hook=None, on_error=None, on_double=None, on_forget=None, clock=time.monotonic,
                 talk=RIGHT_CTRL):
        self._hook = WindowsHook(talk) if hook is None else hook
        if isinstance(talk, frozenset):
            self._hold = Chord(on_key, on_forget, talk, is_down=self._hook.is_down, settle=self._hook.settle)
        else:
            self._hold = Hold(on_key, on_double, talk)
        self._on_error, self._clock = on_error, clock
        self._events = SimpleQueue()
        self._stop = threading.Event()
        self._thread = None

    def enqueue(self, key, flags, message):
        self._events.put((key, flags, message))

    def drain(self):
        while True:
            try:
                key, flags, message = self._events.get_nowait()
            except Empty:
                break
            event = physical_event(key, flags, message)
            if event is not None:
                self._hold.event(*event, self._clock())
            elif message in _UP and isinstance(self._hold, Chord):
                self._hold.unsure(_SIDELESS.get(key, key))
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
