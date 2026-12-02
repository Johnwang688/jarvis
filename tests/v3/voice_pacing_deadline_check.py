from threading import Event
import unittest
from unittest.mock import patch

from jarvis.v3.voice.session import PLAYED_GRACE_S
import voice_pacing_check as fixture


class LongPlaybackDeadlineCheck(unittest.TestCase):
    def test_missing_receipt_expires_after_estimated_playback_plus_grace(self):
        f = fixture.PlaybackPacingCheck()
        self.addCleanup(f.doCleanups)
        f.open(12)
        delivered, fenced = Event(), Event()
        handle = f.session._handle

        def observe(action, *args):
            if action == "fixture_fence":
                fenced.set()
                return
            handle(action, *args)
            if action == "delivered":
                delivered.set()

        with patch.object(f.session, "_handle", observe):
            f.reply("A pebble rolled.")
            f.chunks.wait(lambda rows: len(rows) >= 6)
            for count in range(7, 61):
                f.advance(0.2)
                f.chunks.wait(lambda rows: len(rows) >= count)
            self.assertTrue(delivered.wait(1))
            ident, _, _, last, _ = f.chunks.rows[-1]
            self.assertTrue(last)
            item = f.session._playback[ident]
            f.advance(item.ends_at + PLAYED_GRACE_S + 0.1 - f.clock())
            # The worker expires deadlines before taking each mailbox action.
            f.session._post("fixture_fence")
            self.assertTrue(fenced.wait(1))
            self.assertEqual(f.counter("playback_timeouts"), 1,
                             f"Missing receipt still pending at {f.clock():.2f}; "
                             f"estimated end {item.ends_at:.2f}, deadline {item.deadline:.2f}")


if __name__ == "__main__":
    unittest.main()
