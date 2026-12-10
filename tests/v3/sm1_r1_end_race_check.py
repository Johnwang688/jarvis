"""SM-1 r1, orchestrator: a tick that posts while the wrap is being written does not stay open beside it."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest

from datetime import UTC, datetime
from unittest.mock import patch

from jarvis import config
from jarvis.v3.feed import Feed

from sm2_session_check import Fixture, th


class EndRace(Fixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(config, "V3_DIR", self.dir))
        self.feed = Feed(self.dir / "feed", clock=lambda: datetime.fromtimestamp(self.clock(), UTC))

    def snapshot(self):
        return Feed(self.feed.root).snapshot()["briefs"]

    def test_a_tick_posting_while_the_wrap_is_written_is_closed_by_the_wrap(self):
        writing, release = Event(), Event()

        def writer(prompt, schema):
            if "pick up next time" in prompt.lower():
                writing.set()
                if not release.wait(timeout=5):
                    raise AssertionError("The tick did not finish.")
            return None

        service = self.service(writer=writer)
        service.start("Track the release")
        self.work.rows = [th("thread-1", "Check the release")]
        self.assertEqual(service.tick(), "posted")
        self.clock.now += self.sessions.DEBOUNCE_S
        self.work.set("thread-1", status="waiting", waiting_on_owner=True)

        with ThreadPoolExecutor(max_workers=1) as pool:
            ending = pool.submit(service.end)
            try:
                self.assertTrue(writing.wait(timeout=5))
                self.assertEqual(self.service().tick(), "posted")
            finally:
                release.set()
            ending.result(timeout=5)

        self.assertEqual([row["ask"] for row in self.snapshot()], ["Session wrap: Track the release"])


if __name__ == "__main__":
    unittest.main()
