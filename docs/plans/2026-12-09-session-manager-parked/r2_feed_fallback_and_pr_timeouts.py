"""SM-1 r2 counterexamples for the feed fallback and closed PR refresh."""

from datetime import UTC, datetime
import subprocess
import unittest
from unittest.mock import patch

from jarvis.v3.feed import Feed

from sm2_session_check import Fixture, Writer, th


class SessionCounterexamples(Fixture):
    def setUp(self):
        super().setUp()
        self.feed = Feed(self.dir / "feed", clock=lambda: datetime.fromtimestamp(self.clock(), UTC))

    def test_emoji_in_a_thread_title_does_not_hide_an_initiative_question(self):
        service = self.service()
        service.start("Prepare the release")
        initiative = self.board.create("Release checklist", "sample-app", "Prepare the rollout.")
        question = self.board.ask(initiative.id, "Which rollout window should we use?")
        self.clock.now += 10
        self.work.rows = [th("thread-1", "Review the 👩‍💻 toolbar")]

        self.assertEqual(service.tick(), "posted")
        brief, = self.feed.snapshot()["briefs"]
        self.assertEqual(brief["rank"], 2)
        visible = [brief["ask"], brief["why_now"], *(item["label"] for item in brief["context"])]
        self.assertIn(question.text, "\n".join(visible))

    def test_emoji_in_a_thread_title_does_not_drop_the_wrap_pickup(self):
        pickup = "Confirm the rollout window with the release team."
        service = self.service(writer=Writer({"headline": "Release review done", "next": [], "pickup": pickup}))
        service.start("Prepare the release")
        self.clock.now += 10
        self.work.rows = [th("thread-1", "Review the 👩‍💻 toolbar")]

        self.assertEqual(service.tick(), "posted")
        self.assertIn(pickup, service.end())
        brief, = self.feed.snapshot()["briefs"]
        self.assertEqual(brief["ask"], "Session wrap: Prepare the release")
        self.assertIn(pickup, brief["why_now"])

    def test_previously_closed_prs_cannot_consume_a_whole_session_job_interval(self):
        service = self.service(pr_state=self.sessions.default_pr_state)
        service.start("Review the release fixes")
        self.clock.now += 10
        for number in range(1, 6):
            thread_id = f"thread-{number}"
            self.work.rows.append(th(thread_id, f"Release fix {number}", "completed"))
            self.work.messages[thread_id] = [("assistant", f"https://github.com/example/app/pull/{number}")]

        offline = False

        def gh(argv, *, timeout, **kwargs):
            if offline:
                self.clock.now += timeout
                raise subprocess.TimeoutExpired(argv, timeout)
            return subprocess.CompletedProcess(argv, 0, stdout='{"state":"CLOSED"}')

        with (patch.object(self.sessions, "_local_binary", return_value="/fake/gh"),
              patch.object(self.sessions.subprocess, "run", side_effect=gh)):
            self.assertEqual(service.tick(), "posted")
            self.assertEqual(len(self.store.current().prs), 5)
            brief, = self.feed.snapshot()["briefs"]
            self.assertEqual(sum("closed unmerged" in item["label"] for item in brief["context"]), 5)
            self.clock.now += 60
            offline = True
            started = self.clock()
            service.tick()

        self.assertLessEqual(self.clock() - started, 60, "The PR lookups overran the minute-long job interval.")


if __name__ == "__main__":
    unittest.main()
