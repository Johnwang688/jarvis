"""The Windows voice helper follows a changed default audio device (fake devices only)."""

from contextlib import contextmanager
from queue import Queue
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from jarvis.v3.voice import wire
from voice_helper_check import DEVICE_WORDS, FakeDevices, FakePopup, until
from windows import v3voice_audio as audio, v3voice_main as main

SPEECH = np.full(audio.DEVICE_STEP, 16384, dtype="<i2").tobytes()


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


class SlowOpenDevices(OneShotDevices):
    """The microphone can take a while to open, and records when it finished."""

    def __init__(self):
        super().__init__()
        self.open_delay = 0
        self.mic_open_at = None

    @contextmanager
    def recorder(self, reference):
        if not reference:
            time.sleep(self.open_delay)
        with super().recorder(reference) as stream:
            if not reference:
                self.mic_open_at = time.monotonic()
            yield stream


class FollowDevice(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(main, "_DEVICE_SETTLE_S", 0.05)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.devices = SlowOpenDevices()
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

    def test_a_burst_of_changes_shows_the_problem_once_and_keeps_retrying(self):
        with patch.object(main, "_DEVICE_WATCH_S", 0.05):
            for _ in range(main._DEVICE_REOPENS):
                opened = self.change()
                until(lambda: self.devices.opened[0] == opened + 1 and self.helper._capture.reason is None)
                self.transport.send_audio.reset_mock()
                until(lambda: self.transport.send_audio.called)
            opened = self.change()
            until(lambda: len(self.problems()) == 1)
            self.assertEqual(self.problems()[0].line, "Audio device changed.")
            # The quiet retry opens the microphone again and clears the problem.
            until(lambda: self.devices.opened[0] > opened and self.helper._popup.states[-1][0].kind == "hidden")
            self.transport.send_audio.reset_mock()
            until(lambda: self.transport.send_audio.called)
        self.assertEqual(len(self.problems()), 1)

    def test_a_missing_microphone_is_retried_until_it_returns(self):
        with patch.object(main, "_DEVICE_WATCH_S", 0.05):
            self.devices.fault = OSError(DEVICE_WORDS)
            until(lambda: len(self.problems()) == 1, timeout=5)
            self.assertEqual(self.problems()[0].line, "Audio capture stopped after a device error.")
            self.assertNotIn(DEVICE_WORDS, repr(self.helper._popup.states))
            player = self.helper._playback._thread
            opened = self.devices.opened[0]
            until(lambda: self.devices.opened[0] >= opened + 3)
            # Quiet retries leave working playback alone and show the problem once.
            self.assertIs(self.helper._playback._thread, player)
            self.assertEqual(len(self.problems()), 1)
            self.assertEqual(self.helper._popup.states[-1][0].kind, "problem")
            self.devices.fault = None
            until(lambda: self.helper._popup.states[-1][0].kind == "hidden")
            self.transport.send_audio.reset_mock()
            until(lambda: self.transport.send_audio.called)
        self.assertEqual(len(self.problems()), 1)
        self.assertIs(self.helper._playback._thread, player)

    def test_a_quiet_retry_restarts_playback_that_failed(self):
        with patch.object(main, "_DEVICE_WATCH_S", 0.05), patch.object(main, "_DEVICE_REOPENS", 0):
            self.devices.fault = OSError(DEVICE_WORDS)
            until(lambda: len(self.problems()) == 1)
            player = self.helper._playback._thread
            self.helper._device_error("Audio playback stopped after a device error.", playback=True)
            until(lambda: self.helper._playback._thread is not player and self.helper._playback.opened)
            self.devices.fault = None
            until(lambda: self.helper._popup.states[-1][0].kind == "hidden")
        self.assertFalse(self.helper._playback_down)

    def test_a_device_error_soon_after_a_change_is_retried(self):
        opened = self.change()
        until(lambda: self.devices.opened[0] == opened + 1 and self.helper._capture.reason is None)
        opened = self.change(OSError(DEVICE_WORDS))
        until(lambda: self.devices.opened[0] == opened + 1 and self.helper._capture.reason is None)
        self.assertEqual(self.problems(), [])

    def test_a_missing_speaker_leaves_working_capture_running(self):
        def fail(_):
            raise OSError("Fixture playback failed.")

        with patch.object(main, "_DEVICE_WATCH_S", 0.05), patch.object(main, "_DEVICE_REOPENS", 0):
            opened = self.devices.opened[0]
            self.devices.before_write = fail
            until(lambda: len(self.problems()) == 1)
            time.sleep(main._DEVICE_WATCH_S * 6)
            self.assertEqual(self.devices.opened[0], opened)
            self.transport.send_audio.reset_mock()
            until(lambda: self.transport.send_audio.called)
            self.devices.before_write = lambda _: None
            until(lambda: self.helper._popup.states[-1][0].kind == "hidden")
        self.assertEqual(self.devices.opened[0], opened)
        self.assertEqual(len(self.problems()), 1)

    def test_recovery_waits_for_the_streams_to_stay_open(self):
        with patch.object(main, "_DEVICE_WATCH_S", 0.05), patch.object(main, "_DEVICE_REOPENS", 0):
            self.devices.fault = OSError(DEVICE_WORDS)
            until(lambda: len(self.problems()) == 1)
            self.devices.open_delay = main._DEVICE_RECOVERED_S + 0.3
            self.devices.mic_open_at = None
            self.devices.fault = None
            until(lambda: self.helper._popup.states[-1][0].kind == "hidden", timeout=5)
            cleared = time.monotonic()
        self.assertGreaterEqual(cleared - self.devices.mic_open_at, main._DEVICE_RECOVERED_S)

    def test_recovery_leaves_a_newer_problem_in_place(self):
        with patch.object(main, "_DEVICE_WATCH_S", 0.05), patch.object(main, "_DEVICE_REOPENS", 0):
            self.devices.fault = OSError(DEVICE_WORDS)
            until(lambda: len(self.problems()) == 1)
            self.helper._device_error(main._HOOK_STOPPED)
            until(lambda: self.helper._popup.states[-1][0].line == main._HOOK_STOPPED)
            self.devices.fault = None
            until(lambda: any(call.args == ("Voice audio recovered on the current default devices.",)
                              for call in self.helper._logger.info.call_args_list))
        self.assertEqual(self.helper._popup.states[-1][0].line, main._HOOK_STOPPED)

    def test_an_unplugged_microphone_reopens_capture_without_a_problem(self):
        # Unplugging fails the stream with a plain error before any default change is seen.
        opened = self.change(OSError(DEVICE_WORDS))
        until(lambda: self.devices.opened[0] == opened + 1 and self.helper._capture.reason is None)
        self.transport.send_audio.reset_mock()
        until(lambda: self.transport.send_audio.called)
        self.assertEqual(self.problems(), [])

    def test_disconnect_during_the_pause_opens_nothing(self):
        with patch.object(main, "_DEVICE_SETTLE_S", 5):
            opened = self.change()
            until(lambda: self.helper._capture.reason is not None)
            started = time.monotonic()
            self.helper._disconnect()
            self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.devices.opened[0], opened)
        self.assertEqual(self.devices.closed, self.devices.opened)

    def test_speech_announced_during_the_pause_still_reports_played(self):
        self.helper._interrupted.add(6)
        with patch.object(main, "_DEVICE_SETTLE_S", 0.3):
            opened = self.change()
            until(lambda: self.helper._capture.reason is not None)
            self.helper._event({"kind": "say", "n": 5, "id": "spoken", "text": "Example sentence."})
            until(lambda: self.devices.opened[0] == opened + 1 and self.helper._playback.opened)
        self.assertIn(6, self.helper._interrupted)
        self.helper._audio(6, wire.FIRST | wire.LAST, audio.DEVICE_RATE, SPEECH)
        self.helper._audio(5, wire.FIRST | wire.LAST, audio.DEVICE_RATE, SPEECH)
        until(lambda: any(call.args == (wire.PLAYED, {"id": "spoken"})
                          for call in self.transport.send.call_args_list))
        self.assertEqual(sum(bool(np.any(chunk)) for chunk in self.devices.writes), 1)

    def test_reopen_retires_an_interrupted_sentence_and_its_late_chunks(self):
        completed = Queue()
        played = self.helper._playback._played

        def record_receipt(index):
            played(index)
            completed.put(index)

        self.helper._playback._played = record_receipt
        self.helper._event({"kind": "say", "n": 1, "id": "question", "text": "Allow the fixture action?"})
        self.helper._audio(1, wire.FIRST, audio.DEVICE_RATE, SPEECH)
        until(lambda: any(np.any(chunk) for chunk in self.devices.writes))
        opened = self.change()
        until(lambda: self.devices.opened[0] == opened + 1 and self.helper._playback.opened)
        self.helper._audio(1, wire.LAST, audio.DEVICE_RATE, SPEECH)
        self.helper._event({"kind": "say", "n": 2, "id": "next", "text": "A new sentence."})
        self.helper._audio(2, wire.FIRST | wire.LAST, audio.DEVICE_RATE, SPEECH)
        self.assertEqual(completed.get(timeout=2), 2)
        self.assertEqual([call.args for call in self.transport.send.call_args_list
                          if call.args[0] == wire.PLAYED], [(wire.PLAYED, {"id": "next"})])
        self.assertNotIn(1, self.helper._sentences)

    def test_failed_player_retires_the_current_sentence_and_reopens(self):
        def fail(samples):
            if np.any(samples):
                raise OSError("Fixture playback failed.")

        self.devices.before_write = fail
        player = self.helper._playback._thread
        self.helper._event({"kind": "say", "n": 1, "id": "question", "text": "Allow the fixture action?"})
        self.helper._audio(1, wire.FIRST, audio.DEVICE_RATE, SPEECH)
        until(lambda: self.helper._playback._thread not in (None, player) and self.helper._playback.opened)
        self.assertNotIn(1, self.helper._sentences)
        self.assertIn(1, self.helper._interrupted)
        self.assertNotIn(wire.PLAYED, [call.args[0] for call in self.transport.send.call_args_list])


class FlushWhileClosing(unittest.TestCase):
    def blocked_playback(self):
        devices, release, writing = FakeDevices(), threading.Event(), threading.Event()

        def block(samples):
            if np.any(samples):
                writing.set()
                release.wait(3)

        devices.before_write = block
        playback = audio.Playback(devices, played=lambda _: None)
        playback.start()
        self.addCleanup(playback.close)
        self.addCleanup(release.set)
        playback.put(0, wire.FIRST | wire.LAST, audio.DEVICE_RATE, SPEECH)
        self.assertTrue(writing.wait(2))
        return playback, release

    def test_a_flush_queued_before_close_is_acknowledged_once_the_stream_closes(self):
        playback, release = self.blocked_playback()
        acknowledged = []
        playback.flush(on_silent=lambda: acknowledged.append("flush"))
        closing = threading.Thread(target=playback.close)
        closing.start()
        time.sleep(0.05)
        self.assertEqual(acknowledged, [])
        release.set()
        closing.join(3)
        self.assertEqual(acknowledged, ["flush"])

    def test_a_flush_during_close_waits_for_the_stream_to_close(self):
        playback, release = self.blocked_playback()
        acknowledged = []
        closing = threading.Thread(target=playback.close)
        closing.start()
        until(lambda: playback._closed)
        playback.flush(on_silent=lambda: acknowledged.append("flush"))
        time.sleep(0.05)
        self.assertEqual(acknowledged, [])
        release.set()
        closing.join(3)
        self.assertEqual(acknowledged, ["flush"])
        playback.flush(on_silent=lambda: acknowledged.append("after"))
        self.assertEqual(acknowledged, ["flush", "after"])


if __name__ == "__main__":
    unittest.main()
