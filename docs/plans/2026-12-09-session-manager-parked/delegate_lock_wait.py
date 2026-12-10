"""SM-1 r1 counterexamples for queue admission and the proposal executor."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import fcntl
from threading import Event
import unittest
from unittest.mock import patch

from jarvis import config
from jarvis.v3 import policy, sessions, work
from jarvis.v3._paths import open_directory
from jarvis.v3.executor import Executor
from jarvis.v3.feed import Feed
from jarvis.v3.proposals import Draft, ProposalStore

import sm1_queue_check as fixture


class QueueCounterexamples(unittest.TestCase):
    def setUp(self):
        fixture.Queue.setUp(self)
        self.policy_path = self.v3 / "policy.json"
        self.enterContext(patch.object(config, "V3_POLICY_FILE", self.policy_path))
        self.feed = Feed(self.v3 / "feed", clock=lambda: datetime.fromtimestamp(self.now, UTC))
        self.store = ProposalStore(self.v3 / "proposals", clock=lambda: self.now)
        self.executor = Executor(self.store, self.feed, self.service, policy.Policy(self.policy_path),
                                 clock=lambda: self.now)

    def draft(self):
        args = dict(project="demo", title="Check the release", brief="Read the release notes.", worktree=True)
        return Draft(kind="thread.start", level_proposed="L1", basis=[{"type": "signal", "id": "fake-signal"}],
                     brief={"kind": "decision", "rank": 3, "ask": "Check the release?"},
                     action={"tool": "work_start", "args": args, "preview": self.service.plan_start(**args)},
                     dedupe_key="thread.start:demo:release", project="demo", tainted=False)

    def test_auto_start_does_not_run_after_owner_disables_automatic_running(self):
        policy.set_auto(self.policy_path, True)
        with open_directory(self.store.root, create=True) as directory:
            fcntl.flock(directory, fcntl.LOCK_EX)
            proposal = self.store.add(self.draft(), auto=True)
            self.executor.autorun(proposal, directory)
        self.assertEqual(self.t3.start.call_count, 0)

        policy.set_auto(self.policy_path, False)
        self.gate.gate = fixture.OK
        sessions.run_tick(work=self.service, feed=self.feed, clock=lambda: self.now)

        self.assertEqual(self.t3.start.call_count, 0)

    def test_approved_proposal_is_not_reported_failed_while_its_start_is_queued(self):
        proposal = self.store.add(self.draft())
        brief_id = self.store.brief(proposal["id"], self.feed)
        self.feed.answer(brief_id, "approve")
        self.executor.sweep()

        queued, = self.service.queued_starts()
        self.assertEqual(queued.title, "Check the release")
        self.t3.start.assert_not_called()
        state_while_queued = self.store.get(proposal["id"])["state"]
        self.gate.gate = fixture.OK
        sessions.run_tick(work=self.service, feed=self.feed, clock=lambda: self.now)

        self.assertEqual(self.t3.start.call_count, 1)
        self.assertNotEqual(state_while_queued, "failed")

    def test_delegate_rechecks_memory_after_waiting_for_the_delegation_lock(self):
        self.gate.gate = fixture.OK
        preview = self.service.plan_delegate("Read the release notes.", "demo")
        ledger = self.service._ledger
        delegation = ledger.delegation
        entering = Event()

        def observed_delegation():
            entering.set()
            return delegation()

        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch.object(ledger, "delegation", side_effect=observed_delegation)):
            with delegation():
                started = pool.submit(self.service.start_delegate, preview, origin="voice")
                self.assertTrue(entering.wait(timeout=5))
                self.gate.gate = fixture.LOW
            with self.assertRaises(work.StartQueued):
                started.result(timeout=5)

        self.t3.start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
