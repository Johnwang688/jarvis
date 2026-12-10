"""A closed digest stays closed, cleanup retries a storage hiccup, and a refused start leaves T3 alone."""

from datetime import UTC, datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from jarvis.v3 import owner_routes, work
from jarvis.v3.feed import Feed
from jarvis.v3.messages import Message, MessageService
from jarvis.v3.t3_client import Run, State, T3
from jarvis.v3.work_watch import Watcher

DAY = 86_400
NOW = 1_800_000_000
KEY = "b" * 64
MORNING = {"kind": "digest", "rank": 3, "ask": "Morning brief · 1 item"}


class DigestCloseReview(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ledger = work.Ledger(root / "work" / "threads.jsonl")
        self.registry = work.Registry(root / "work" / "projects.json")
        self.feed = Feed(root / "feed", clock=lambda: datetime.fromtimestamp(NOW, UTC))
        self.t3 = Mock(spec=T3)
        self.t3.project_at.side_effect = lambda path: "fixture-project"
        self.t3.start.return_value = Run("new-thread", "new-run", "queued")
        self.service = work.WorkService(
            registry=self.registry, ledger=self.ledger, t3=self.t3, clock=lambda: NOW,
        )
        self.message = Message("Morning brief", "Here is today's fixture item.")

    def start(self, thread_id, *, at=NOW, digest=True, recover=False, notice_key=None):
        fields = dict(thread_id=thread_id, run_id=f"run-{thread_id}", project="jarvis",
                      title="Morning brief" if digest else "Check the fixture", branch=None,
                      brief_sha256="a" * 64, at=at)
        if digest:
            fields.update(message=True, fallback=MORNING)
        if notice_key is not None:
            fields["notice_key"] = notice_key
        if recover:
            self.ledger.recover_start(**fields)
        else:
            self.ledger.record_start(**fields)

    def close(self, thread_id):
        route = owner_routes.ROUTES["POST", "/v3/owner/work/close"]
        return route.run({"thread_id": thread_id}, None,
                         get_work=lambda: (self.registry, self.ledger))

    def watcher(self, *, clock=lambda: NOW, max_per_run=12):
        return Watcher(ledger=self.ledger, feed=self.feed, t3=self.t3, clock=clock,
                       messages=MessageService(self.service, clock=clock), max_per_run=max_per_run)

    def test_dismissed_digest_is_not_posted_again_after_relay_failure(self):
        self.start("dismissed")
        self.assertEqual(self.close("dismissed"), (200, {"closed": True}))
        self.t3.show.return_value = State(
            "dismissed", "failed", False, 0, "Morning brief", "codex", "fixture", [], run_count=1,
        )
        self.assertEqual(self.watcher().run().errors, 0)
        self.assertTrue(self.ledger.get("dismissed").closed)
        self.assertEqual(self.feed.briefs("open"), [])

    def test_watcher_retries_cleanup_after_a_temporary_backup_failure(self):
        self.start("older", at=NOW - DAY)
        self.start("newest")
        before = self.ledger.path.read_bytes()
        watcher = self.watcher(max_per_run=0)
        with patch.object(self.ledger, "_backup", side_effect=work.WorkError("Temporary failure")):
            self.assertEqual(watcher.run().outcome, "ok")
        self.assertEqual(self.ledger.path.read_bytes(), before)

        self.assertEqual(watcher.run().outcome, "ok")
        self.assertTrue(self.ledger.get("older").closed)
        self.assertFalse(self.ledger.get("newest").closed)

    def test_future_rejection_precedes_builtin_t3_project_setup(self):
        self.t3.project_at.side_effect = [None, "fixture-project"]
        with self.assertRaisesRegex(work.WorkError, "future"):
            self.service.start_message(self.message, at=NOW + 2 * DAY)
        self.assertEqual(self.t3.mock_calls, [])


if __name__ == "__main__":
    unittest.main()
