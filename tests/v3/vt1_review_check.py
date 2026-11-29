"""VT-1 review regressions (from the verifier's round 1), using fake voice engines and temp files."""

from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from jarvis import config
from jarvis.v3.daemon import Daemon
from jarvis.v3.voice import voice_log
import voice_log_wiring_check as wiring


class VoiceRecords(unittest.TestCase):
    def setUp(self):
        self.voice = wiring.VoiceLogWiringCheck()
        self.addCleanup(self.voice.doCleanups)
        self.voice.setUp()

    def test_muting_buffered_reply_marks_turn_cut(self):
        voice = self.voice
        voice.open()
        voice.begin_reply()
        voice.session.set_mute(False, True)
        cutoff = voice.log.record("cutoff")
        turn = voice.log.record("turn")
        self.assertEqual(cutoff["cause"], "speaker_mute")
        self.assertTrue(turn["cut"], "muting dropped the buffered reply but the turn says it was uncut")


class VoiceFiles(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory())) / "v3"
        self.root = self.data / "voice" / "log"
        self.root.mkdir(parents=True, mode=0o700)
        self.now = datetime(2026, 11, 29, 12)

    def test_retention_applies_on_startup_without_a_new_voice_turn(self):
        old_day = (self.now - timedelta(days=31)).date()
        old = self.root / f"{old_day}.jsonl"
        old.write_text('{}\n', encoding="utf-8")
        log = voice_log.VoiceLog(self.data, clock=self.now.timestamp)
        log.close()
        self.assertFalse(old.exists(), "an expired day survived an entire quiet writer lifecycle")

    def test_log_thread_start_failure_does_not_disable_voice(self):
        daemon = SimpleNamespace(
            _data_dir=self.data, _chat=SimpleNamespace(approvals=None, work=None, _calendar=None),
            _voice_settings=SimpleNamespace(speed=1.0, follow_up_s=8, end_silence_ms=500),
            _voice_log=None, computer=None,
        )
        with patch.object(config, "V3_VOICE", "off"), patch.object(voice_log, "Thread") as writer:
            writer.return_value.start.side_effect = RuntimeError("fixture: could not start the log writer")
            try:
                brain, turns, session = Daemon._new_voice(daemon)
            except RuntimeError as exc:
                self.fail(f"optional voice log prevented voice initialization: {exc}")
        self.addCleanup(brain.close)
        self.addCleanup(turns.close)
        self.addCleanup(session.close)


if __name__ == "__main__":
    unittest.main()
