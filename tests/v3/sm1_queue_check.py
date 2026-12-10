"""SM-1 acceptance, card A: the memory-gated start queue, Feed.supersede and the watcher fold.

Written by the orchestrator before the build. The builder may not edit this file.
Contract: docs/plans/2026-12-09-session-manager.md and task card A.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

from jarvis import config
from jarvis.v3 import resources, t3_client, work, work_watch
from jarvis.v3.feed import Feed, FeedError
from jarvis.v3.resources import Gate
from jarvis.v3.work import Ledger, Registry, WorkError, WorkService

from w2_acceptance_check import Clock as WClock, FakeFeed, FakeLedger, FakeT3, thread as wthread


LOW = Gate(False, "only 3.1 GiB of memory free, need 6.0 GiB")
OK = Gate(True)


class Switch:
    def __init__(self, gate=LOW):
        self.gate, self.calls = gate, 0

    def __call__(self):
        self.calls += 1
        return self.gate


class Queue(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = root / "home"
        self.home.mkdir()
        self.v3 = root / "state"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "JARVIS_V3_DIR": str(self.v3)}))
        self.enterContext(patch.object(config, "V3_DIR", self.v3))
        self.folder = root / "project"
        self.folder.mkdir()
        self.registry = Registry(self.v3 / "work" / "projects.json")
        self.registry.add("demo", self.folder, provider="codex", model="demo-model", base="main")
        self.t3 = Mock(spec=t3_client.T3)
        self.t3.start.side_effect = lambda *a, **k: t3_client.Run(f"thread-{self.t3.start.call_count}", "run-1", "running")
        self.t3.project_at.return_value = "project-1"
        self.gate = Switch()
        self.now = 1_900_000_000.0
        self.service = WorkService(t3=self.t3, clock=lambda: self.now, token=Mock(return_value="a1b2"),
                                   memory_gate=self.gate)
        self.queue_path = self.v3 / "work" / "queued-starts.json"

    def plan(self, title="Fix login"):
        return self.service.plan_start("demo", title, "Make the login page work.")

    def queue_start(self, title="Fix login"):
        with self.assertRaises(work.StartQueued) as caught:
            self.service.start(self.plan(title))
        return caught.exception

    def test_low_memory_queues_the_start_and_never_asks_t3(self):
        exc = self.queue_start()
        self.assertIsInstance(exc, WorkError)
        text = str(exc)
        self.assertTrue(text.startswith("Queued: "), text)
        self.assertIn("3.1 GiB", text)
        self.assertIn("Fix login", text)
        self.t3.start.assert_not_called()
        (entry,) = self.service.queued_starts()
        self.assertEqual(exc.entry, entry)
        self.assertRegex(entry.id, r"^[0-9a-f]{12}$")
        self.assertEqual((entry.kind, entry.title, entry.project, entry.queued_at, entry.reason),
                         ("start", "Fix login", "demo", self.now, LOW.reason))
        self.assertEqual(self.service.threads(), [])
        self.assertEqual(stat.S_IMODE(os.stat(self.queue_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.queue_path.parent).st_mode), 0o700)

    def test_enough_memory_starts_at_once(self):
        self.gate.gate = OK
        started = self.service.start(self.plan())
        self.assertEqual(started.thread_id, "thread-1")
        self.assertEqual(self.service.queued_starts(), [])
        self.assertGreaterEqual(self.gate.calls, 1)

    def test_guard_runs_before_queueing(self):
        def stop():
            raise WorkError("The chat turn is stopping.")
        with self.assertRaises(WorkError) as caught:
            self.service.start(self.plan(), guard=stop)
        self.assertNotIsInstance(caught.exception, work.StartQueued)
        self.assertEqual(self.service.queued_starts(), [])

    def test_drain_waits_for_memory_then_starts_the_oldest_once(self):
        self.queue_start("First job")
        self.queue_start("Second job")
        self.assertEqual([e.title for e in self.service.queued_starts()], ["First job", "Second job"])
        event = self.service.drain_queue()
        self.assertEqual((event.outcome, event.thread, event.entry.title), ("waiting", None, "First job"))
        self.assertEqual(len(self.service.queued_starts()), 2)
        self.t3.start.assert_not_called()

        self.gate.gate = OK
        event = self.service.drain_queue()
        self.assertEqual((event.outcome, event.entry.title), ("started", "First job"))
        self.assertEqual(event.thread.title, "First job")
        self.assertEqual(self.t3.start.call_count, 1)
        self.assertEqual(self.t3.start.call_args.kwargs["title"], "First job")
        self.assertEqual(self.t3.start.call_args.kwargs.get("branch"), "jarvis/first-job-a1b2")
        self.assertEqual([t.title for t in self.service.threads()], ["First job"])
        self.assertEqual([e.title for e in self.service.queued_starts()], ["Second job"])

        self.assertEqual(self.service.drain_queue().outcome, "started")
        self.assertIsNone(self.service.drain_queue())
        self.assertEqual(self.t3.start.call_count, 2)

    def test_a_replay_that_cannot_start_is_recorded_and_dropped(self):
        self.queue_start()
        self.registry.remove("demo")
        self.gate.gate = OK
        event = self.service.drain_queue()
        self.assertEqual(event.outcome, "failed")
        self.assertTrue(event.detail)
        self.assertEqual(self.service.queued_starts(), [])
        ((entry, detail, at),) = self.service.queue_failures()
        self.assertEqual((entry.title, detail, at), ("Fix login", event.detail, self.now))
        self.t3.start.assert_not_called()

    def test_the_queue_persists_across_service_instances(self):
        self.queue_start()
        again = WorkService(t3=self.t3, clock=lambda: self.now, memory_gate=Switch(OK))
        self.assertEqual([e.title for e in again.queued_starts()], ["Fix login"])
        self.assertEqual(again.drain_queue().outcome, "started")

    def test_a_malformed_queue_fails_closed_and_is_kept(self):
        self.queue_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.queue_path.write_text("{not json")
        self.queue_path.chmod(0o600)
        with self.assertRaises(WorkError):
            self.service.queued_starts()
        with self.assertRaises(WorkError):
            self.service.start(self.plan())
        self.assertEqual(self.queue_path.read_text(), "{not json")
        self.t3.start.assert_not_called()

    def test_delegate_starts_are_gated_and_replayed_with_their_origin(self):
        preview = self.service.plan_delegate("Tidy the README.", "demo")
        with self.assertRaises(work.StartQueued):
            self.service.start_delegate(preview, origin="phone")
        (entry,) = self.service.queued_starts()
        self.assertEqual(entry.kind, "delegate")
        self.t3.start.assert_not_called()
        self.gate.gate = OK
        event = self.service.drain_queue()
        self.assertEqual(event.outcome, "started")
        saved = self.service.threads()[0]
        self.assertEqual((saved.delegated, saved.origin), (True, "phone"))

    def test_the_default_gate_is_resources_memory_gate_read_at_start_time(self):
        service = WorkService(t3=self.t3, clock=lambda: self.now, token=Mock(return_value="a1b2"))
        plan = service.plan_start("demo", "Fix login", "Brief.")
        with patch.object(resources, "memory_gate", return_value=LOW) as gate:
            with self.assertRaises(work.StartQueued):
                service.start(plan)
        gate.assert_called()
        self.t3.start.assert_not_called()

    def test_message_threads_are_not_gated(self):
        from jarvis.v3.messages import Message

        self.gate.gate = LOW
        thread = self.service.start_message(Message("Morning brief", "Body."), at=self.now)
        self.assertTrue(thread.message)
        self.assertEqual(self.t3.start.call_count, 1)


class Supersede(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "feed"
        clock = lambda: datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
        self.feed = Feed(self.root, clock=clock)
        self.clock = clock

    def fields(self, ask, key):
        return {"kind": "news", "rank": 4, "ask": ask, "context": [{"label": "T3 thread", "ref": "t-1"}],
                "idempotency_key": key}

    def test_one_open_item_and_the_old_one_stays_out_of_recent(self):
        first = self.feed.supersede(None, self.fields("Session: one", "session:a:1"))
        second = self.feed.supersede(first["id"], self.fields("Session: two", "session:a:2"))
        self.assertNotEqual(first["id"], second["id"])
        snap = self.feed.snapshot()
        self.assertEqual([b["ask"] for b in snap["briefs"]], ["Session: two"])
        self.assertEqual(snap["recent"], [])
        old = self.feed.get(first["id"])
        self.assertEqual((old["state"], old["resolved_by"], old["answer"]), ("done", "jarvis", None))

        replayed = Feed(self.root, clock=self.clock)
        snap = replayed.snapshot()
        self.assertEqual([b["ask"] for b in snap["briefs"]], ["Session: two"])
        self.assertEqual(snap["recent"], [])
        self.assertEqual(replayed.get(first["id"])["state"], "done")

    def test_idempotent_and_tolerant_of_unknown_or_closed_old_ids(self):
        first = self.feed.supersede(None, self.fields("Session: one", "session:b:1"))
        again = self.feed.supersede(None, self.fields("Session: one", "session:b:1"))
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(len(self.feed.snapshot()["briefs"]), 1)
        self.feed.answer(first["id"], "not_now")
        third = self.feed.supersede(first["id"], self.fields("Session: two", "session:b:2"))
        self.assertEqual(self.feed.get(first["id"])["state"], "dismissed")
        fourth = self.feed.supersede("0" * 32, self.fields("Session: three", "session:b:3"))
        self.assertEqual({b["id"] for b in self.feed.snapshot()["briefs"]}, {third["id"], fourth["id"]})
        same = self.feed.supersede(third["id"], self.fields("Session: two", "session:b:2"))
        self.assertEqual(same["id"], third["id"])
        self.assertEqual(self.feed.get(third["id"])["state"], "open")

    def test_requires_an_idempotency_key_and_valid_fields(self):
        with self.assertRaises(FeedError):
            self.feed.supersede(None, {"kind": "news", "rank": 4, "ask": "No key"})
        first = self.feed.supersede(None, self.fields("Session: one", "session:c:1"))
        with self.assertRaises(FeedError):
            self.feed.supersede(first["id"], {"kind": "news", "rank": 9, "ask": "Bad", "idempotency_key": "session:c:2"})
        self.assertEqual(self.feed.get(first["id"])["state"], "open")


class Fold(unittest.TestCase):
    def setUp(self):
        self.clock = WClock()
        self.t3, self.feed = FakeT3(), FakeFeed()

    def run_one(self, fold):
        ledger = FakeLedger([wthread("th-1", "running")])
        self.t3.set("th-1", "running", True)
        result = work_watch.Watcher(ledger=ledger, t3=self.t3, feed=self.feed, clock=self.clock, fold=fold).run()
        return ledger, result

    def test_a_folded_thread_gets_no_feed_line_but_its_status_is_recorded(self):
        seen = []
        ledger, result = self.run_one(lambda thread: seen.append(thread.thread_id) or True)
        self.assertEqual(self.feed.posts, [])
        self.assertEqual(seen, ["th-1"])
        self.assertEqual(ledger.calls[-1][:3], ("th-1", "running", True))
        self.assertEqual(result.outcome, "ok")

    def test_fold_false_or_raising_posts_as_before(self):
        self.run_one(lambda thread: False)
        self.assertEqual(len(self.feed.posts), 1)
        self.t3, self.feed = FakeT3(), FakeFeed()

        def broken(thread):
            raise RuntimeError("session board unreadable")
        self.run_one(broken)
        self.assertEqual(len(self.feed.posts), 1)
        self.assertIn("is waiting on you", self.feed.posts[0][0]["ask"])


if __name__ == "__main__":
    unittest.main()
