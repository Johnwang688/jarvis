"""Check that startup pruning preserves retention on the first write."""

from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch

from jarvis.v3.voice import voice_log


class VoiceLogRetentionCheck(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory())) / "v3"
        self.root = self.data / "voice" / "log"
        self.root.parent.mkdir(parents=True)
        self.now = datetime(2026, 11, 29, 23, 59, 59)

    def day_file(self, directory, disposition):
        day = self.now.date() - timedelta(days=voice_log.RETENTION_DAYS + disposition)
        path = directory / f"{day}.jsonl"
        path.write_text("{}\n", encoding="utf-8")
        return path

    def first_write(self, log):
        log.write("turn", heard="Fixture request.")
        self.assertTrue(log.flush())
        self.assertTrue((self.root / f"{self.now.date()}.jsonl").is_file())

    def test_first_write_retries_after_owner_repairs_log_path(self):
        restored = self.data / "restored-log"
        restored.mkdir()
        old = self.day_file(restored, 1)
        self.root.symlink_to(restored, target_is_directory=True)
        log = voice_log.VoiceLog(self.data, clock=lambda: self.now.timestamp())
        self.addCleanup(log.close)
        self.assertTrue(old.is_file(), "startup prune followed a directory symlink")
        self.root.unlink()
        restored.rename(self.root)

        self.first_write(log)
        self.assertFalse((self.root / old.name).exists(), "first write skipped retention after repair")

    def test_first_write_prunes_when_writer_starts_after_midnight(self):
        self.root.mkdir()
        expires_at_midnight = self.day_file(self.root, 0)
        ready = Event()

        def delayed_thread(*, target, **kwargs):
            def run():
                ready.wait()
                target()

            return Thread(target=run, **kwargs)

        with patch.object(voice_log, "Thread", side_effect=delayed_thread):
            log = voice_log.VoiceLog(self.data, clock=lambda: self.now.timestamp())
        self.addCleanup(log.close)
        self.addCleanup(ready.set)
        self.assertTrue(expires_at_midnight.is_file())
        self.now += timedelta(seconds=2)
        ready.set()

        self.first_write(log)
        self.assertFalse(expires_at_midnight.exists(), "first write skipped the new day's retention")


if __name__ == "__main__":
    unittest.main()
