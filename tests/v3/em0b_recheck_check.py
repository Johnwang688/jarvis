"""Re-check EM-0b automatic proposal holds using the review's fake services.

Verifier counterexamples (Sol, 2026-12-06). Two more were deferred to
docs/plans/2026-11-25-deferred-findings.md: a pre-dispatch policy refusal
holding a send, and a hold surviving a reassigned project name.
"""

from dataclasses import replace
import unittest
from unittest.mock import patch

from em0b_review_check import Crash, Scenario, basis, proposal
from jarvis.v3 import planner, policy
from jarvis.v3.executor import Executor
from jarvis.v3.messages import Result
from jarvis.v3.proposals import ProposalStore


class Counterexamples(Scenario, unittest.TestCase):
    # MEDIUM. A fresh basis lets an ignored worktree toggle repeat an identical start.
    def test_worktree_choice_is_ignored_for_project_without_base(self):
        self.registry.remove("demo")
        self.registry.add("demo", self.demo.path, provider="codex", model="test-model")
        thread = self.thread()
        item = proposal(basis(f"ledger:{thread.thread_id}", "thread"), "thread.start")
        first = self.draft(item)
        self.assertEqual(self.run_items(item).posted, 1)

        self.advance()
        self.ledger.record_status(thread.thread_id, status="running",
                                  waiting_on_owner=False, at=self.now)
        item["action"]["worktree"] = False
        second = self.draft(item)
        self.assertNotEqual(first.dedupe_key, second.dedupe_key)
        self.assertEqual(first.action["preview"], second.action["preview"])
        self.assertEqual(self.run_items(item).outcome, "ok")

        self.assertEqual(len(self.t3.starts) - len(self.notices()), 1)

    # MEDIUM. The planner sends the same instruction twice when its generated source framing changes.
    def test_same_send_text_repeats_when_generated_source_framing_changes(self):
        item = self.send_item()
        clean = self.draft(item)
        with_source = dict(item, basis=[basis(self.signal()), *item["basis"]])
        self.assertEqual(self.run_items(with_source).posted, 1)
        self.assertIn(planner.UNTRUSTED_SOURCES_HEADING, self.sent[0][1])

        self.advance()
        self.assertNotEqual(self.draft(item).dedupe_key, clean.dedupe_key)
        self.assertEqual(self.run_items(item).outcome, "ok")

        self.assertEqual(len(self.sent), 1)


class Hardening(Scenario, unittest.TestCase):
    def test_store_replay_holds_the_same_action_with_reordered_args(self):
        item = self.send_item()
        first = self.draft(item)
        self.assertEqual(self.run_items(item).posted, 1)
        self.advance(31 * 86400)
        self.store = ProposalStore(self.store.root, clock=lambda: self.now)
        current = self.draft(item)
        self.assertNotEqual(first.dedupe_key, current.dedupe_key)
        reordered = dict(current.action, args=dict(reversed(list(current.action["args"].items()))))

        self.assertIsNone(self.store.add(replace(current, action=reordered)))

    def test_send_crash_after_dispatch_preserves_hold_on_replay(self):
        item = self.send_item()
        with patch.object(self.store, "mark", side_effect=Crash), self.assertRaises(Crash):
            self.run_items(item)
        self.assertEqual(len(self.sent), 1)
        self.store = ProposalStore(self.store.root, clock=lambda: self.now)
        running, = self.store.proposals("running")
        outcome, = Executor(self.store, self.feed, self.work, policy.Policy(),
                            clock=lambda: self.now).sweep()
        self.assertEqual(outcome.outcome, "unknown")
        self.advance()
        self.signal()
        self.assertNotEqual(self.draft(item).dedupe_key, running["dedupe_key"])

        self.assertEqual(self.run_items(item), planner.Result("ok", 0))
        self.assertEqual(len(self.sent), 1)

    def test_retried_notice_is_fenced_hides_disallowed_id_and_is_delivered_once(self):
        thread_id = "0123456789abcdef0123"
        thread = self.thread(thread_id)
        text = "Please recheck the fixture."
        item = proposal(basis(f"ledger:{thread_id}", "thread"), "thread.send",
                        action={"thread_id": thread.thread_id, "message": text})
        with patch.object(self.messages, "send", return_value=Result("failed")):
            self.assertEqual(self.run_items(item).posted, 1)
        self.advance()
        self.assertEqual(self.run_items(), planner.Result("ok", 0))
        self.assertEqual(len(self.notices()), 1)
        self.advance()
        self.signal()
        self.assertEqual(self.run_items(), planner.Result("ok", 0))

        notice, = self.notices()
        self.assertEqual(notice.count("--- MESSAGE FROM JARVIS ---"), 1)
        self.assertEqual(notice.count("--- END OF MESSAGE ---"), 1)
        self.assertIn("The work thread is working on it now.", notice)
        self.assertNotIn(thread_id, notice)
        self.assertNotIn(text, notice)
