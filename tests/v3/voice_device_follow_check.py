"""The Windows voice helper follows a changed default audio device (fake devices only)."""

from contextlib import contextmanager
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from voice_helper_check import DEVICE_WORDS, FakeDevices, FakePopup, until
from windows import v3voice_audio as audio, v3voice_main as main


class OneShotDevices(FakeDevices):
    """Each fault set by the test raises once from the microphone, as a device switch does."""

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.pending = None

    @contextmanager
    def recorder(self, reference):
        with super().recorder(reference) as stream:
            read = stream.read

            def read_once():
                with self.lock:
                    fault, self.pending = (self.pending, None) if not reference else (None, self.pending)
                if fault is not None:
                    raise fault
                return read()

            yield SimpleNamespace(read=read_once)


class FollowDevice(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(main, "_DEVICE_SETTLE_S", 0.05)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.devices = OneShotDevices()
        self.transport = Mock()
        self.helper = main.Helper("127.0.0.1", 1, None, logger=Mock(), devices=self.devices,
                                  make_canceller=lambda: None,
                                  make_client=Mock(return_value=self.transport),
                                  make_key=Mock(), make_popup=FakePopup)
        self.helper._connect()
        self.addCleanup(self.helper._disconnect)
        until(lambda: self.devices.opened == [1, 1] and self.transport.send_audio.called)

    def problems(self):
        return [state for state, _ in self.helper._popup.states if state.kind == "problem"]

    def change(self, fault=None):
        opened = self.devices.opened[0]
        with self.devices.lock:
            self.devices.pending = audio.DeviceChanged() if fault is None else fault
        return opened

    def test_device_change_reopens_both_streams_without_a_problem(self):
        player = self.helper._playback._thread
        opened = self.change()
        until(lambda: self.devices.opened == [opened + 1, opened + 1])
        self.transport.send_audio.reset_mock()
        until(lambda: self.transport.send_audio.called)
        self.assertIsNone(self.helper._capture.reason)
        self.assertIsNot(self.helper._playback._thread, player)
        until(lambda: self.helper._playback.opened)
        self.assertEqual(self.problems(), [])

    def test_a_burst_of_changes_gives_up_with_the_device_problem(self):
        for _ in range(main._DEVICE_REOPENS):
            opened = self.change()
            until(lambda: self.devices.opened[0] == opened + 1 and self.helper._capture.reason is None)
            self.transport.send_audio.reset_mock()
            until(lambda: self.transport.send_audio.called)
        opened = self.change()
        until(lambda: len(self.problems()) == 1)
        self.assertEqual(self.problems()[0].line, "Audio device changed.")
        time.sleep(main._DEVICE_SETTLE_S * 4)
        self.assertEqual(self.devices.opened[0], opened)

    def test_a_device_error_soon_after_a_change_is_retried(self):
        opened = self.change()
        until(lambda: self.devices.opened[0] == opened + 1 and self.helper._capture.reason is None)
        opened = self.change(OSError(DEVICE_WORDS))
        until(lambda: self.devices.opened[0] == opened + 1 and self.helper._capture.reason is None)
        self.assertEqual(self.problems(), [])

    def test_a_device_error_without_a_change_still_stops_capture(self):
        opened = self.change(OSError(DEVICE_WORDS))
        until(lambda: len(self.problems()) == 1)
        self.assertEqual(self.problems()[0].line, "Audio capture stopped after a device error.")
        self.assertNotIn(DEVICE_WORDS, repr(self.helper._popup.states))
        time.sleep(main._DEVICE_SETTLE_S * 4)
        self.assertEqual(self.devices.opened[0], opened)

    def test_disconnect_during_the_pause_opens_nothing(self):
        with patch.object(main, "_DEVICE_SETTLE_S", 5):
            opened = self.change()
            until(lambda: self.helper._capture.reason is not None)
            started = time.monotonic()
            self.helper._disconnect()
            self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.devices.opened[0], opened)
        self.assertEqual(self.devices.closed, self.devices.opened)


if __name__ == "__main__":
    unittest.main()
