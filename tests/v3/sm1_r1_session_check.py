"""SM-1 r1 counterexamples for the session feed and its inputs."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event
import unittest
from unittest.mock import Mock, patch

from jarvis import config
from jarvis.v3 import t3_client, work_watch
from jarvis.v3.feed import Feed
from jarvis.v3.work import Ledger, WorkService

from sm2_session_check import Fixture, PR, Writer, th


class SessionCounterexamples(Fixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(config, "V3_DIR", self.dir))
        self.feed = Feed(self.dir / "feed", clock=lambda: datetime.fromtimestamp(self.clock(), UTC))

    def snapshot(self):
        return Feed(self.feed.root).snapshot()["briefs"]

    def test_waiting_thread_beyond_the_brief_limit_still_gets_a_notice(self):
        ledger = Ledger(self.dir / "work" / "threads.jsonl")
        t3 = Mock(spec=t3_client.T3)
        self.work = WorkService(ledger=ledger, t3=t3, clock=self.clock)
        service = self.service()
        service.start("Track the release")
        for index in range(self.sessions.MAX_THREADS + 1):
            self.clock.now += 1
            ledger.record_start(thread_id=f"thread-{index}", run_id=f"run-{index}", project="demo",
                                title=f"Release task {index}", branch=None, brief_sha256="0" * 64,
                                at=self.clock())
        self.assertEqual(service.tick(), "posted")

        def show(thread_id, *, messages):
            waiting = thread_id == "thread-0"
            return t3_client.State(thread_id, "waiting" if waiting else "running", waiting, 0,
                                   ledger.get(thread_id).title, "codex", "fake-model", [])

        t3.show.side_effect = show
        watcher = work_watch.Watcher(ledger=ledger, t3=t3, feed=self.feed, fold=service.owns, clock=self.clock)
        for minute in range(1, 5):
            self.clock.now += 60
            if minute % 2 == 0:
                self.assertEqual(watcher.run().errors, 0)
            service.tick()

        self.assertTrue(ledger.get("thread-0").waiting_on_owner)
        notices = [(row["rank"], row["ask"] + " " + row["why_now"]) for row in self.snapshot()]
        self.assertTrue(any(rank == 2 and "Release task 0" in text for rank, text in notices), notices)

    def test_emoji_in_a_waiting_thread_title_does_not_block_the_feed(self):
        service = self.service()
        service.start("Track the release")
        self.work.rows = [th("thread-1", "Review the 👩‍💻 toolbar", "waiting", True)]

        self.assertEqual(service.tick(), "posted")
        row, = self.snapshot()
        self.assertEqual(row["rank"], 2)
        self.assertIn("thread-1", [item["ref"] for item in row["context"]])

    def test_ending_while_a_tick_writes_leaves_only_the_wrap_open(self):
        writing, release = Event(), Event()

        def writer(prompt, schema):
            writing.set()
            if not release.wait(timeout=5):
                raise AssertionError("The end call did not finish.")
            return None

        service = self.service()
        service.start("Track the release")
        self.work.rows = [th("thread-1", "Check the release")]
        self.assertEqual(service.tick(), "posted")
        self.clock.now += self.sessions.DEBOUNCE_S
        self.work.set("thread-1", status="waiting", waiting_on_owner=True)

        with ThreadPoolExecutor(max_workers=1) as pool:
            tick = pool.submit(self.service(writer=writer).tick)
            try:
                self.assertTrue(writing.wait(timeout=5))
                service.end()
            finally:
                release.set()
            tick.result(timeout=5)

        self.assertIsNone(self.store.current())
        self.assertEqual([row["ask"] for row in self.snapshot()], ["Session wrap: Track the release"])

    def test_malformed_neon_thread_id_preserves_the_deterministic_waiting_step(self):
        service = self.service(writer=Writer({"headline": "Ready for review", "next": [
            {"thread_id": ["thread-1"], "step": "A malformed step."},
        ]}))
        service.start("Track the release")
        self.work.rows = [th("thread-1", "Choose a release target", "waiting", True)]

        self.assertEqual(service.tick(), "posted")
        row, = self.snapshot()
        self.assertEqual(row["rank"], 2)
        self.assertIn({"ref": "thread-1", "label": "Choose a release target: Answer it in T3."}, row["context"])

    def test_session_job_refreshes_a_previously_closed_pr_when_reopened(self):
        self.service().start("Track the release")
        self.work.rows = [th("thread-1", "Check the release", "completed")]
        self.work.messages["thread-1"] = [("assistant", f"Pull request {PR}")]
        with (patch.object(self.sessions, "default_store", return_value=self.store),
              patch.object(self.sessions.manager, "default_board", return_value=self.board),
              patch.object(self.sessions, "default_writer", return_value=self.writer),
              patch.object(self.sessions, "_FINAL_PRS", {}),
              patch.object(self.sessions, "default_pr_state", return_value="closed") as pr_state):
            self.assertEqual(self.sessions.run_tick(work=self.work, feed=self.feed, clock=self.clock), "posted")
            self.assertIn("closed unmerged", self.snapshot()[0]["context"][0]["label"])
            self.clock.now += self.sessions.DEBOUNCE_S
            pr_state.return_value = "open"
            self.sessions.run_tick(work=self.work, feed=self.feed, clock=self.clock)

        row, = self.snapshot()
        self.assertIn("Review and merge PR #7", row["context"][0]["label"])

    def test_session_store_remains_readable_as_seen_threads_accumulate(self):
        service = self.service()
        service.start("Track the release")
        batch_size = self.sessions.MAX_THREADS
        for offset in range(0, 201, batch_size):
            for index in range(offset, min(offset + batch_size, 201)):
                self.clock.now += 1
                self.work.rows.append(th(f"thread-{index}", f"Release task {index}", "completed", at=self.clock()))
            service.status()

        try:
            self.assertEqual(self.store.current().goal, "Track the release")
        except self.sessions.SessionError as exc:
            self.fail(f"The service wrote an unreadable session file: {exc}")


if __name__ == "__main__":
    unittest.main()
