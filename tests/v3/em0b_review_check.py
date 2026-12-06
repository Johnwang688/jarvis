"""Independent EM-0b review using the pre-EM-0b planner fixtures."""

from pathlib import Path
import unittest
from unittest.mock import patch

import jarvis
import planner_check as fixture
from planner_check import basis, proposal, reply
from jarvis import config
from jarvis.v3 import planner, policy
from jarvis.v3.messages import Message, MessageService, Result
from jarvis.v3.proposals import ProposalStore
from jarvis.v3.t3_client import Run


def setUpModule():
    root = Path(__file__).resolve().parents[2]
    resolved = Path(jarvis.__file__).resolve()
    if not resolved.is_relative_to(root):
        raise AssertionError(f"Imported Jarvis from {resolved}")
    print(f"Jarvis imported from {resolved}", flush=True)


class Crash(BaseException):
    """Simulate abrupt termination after an external or filesystem write."""


class Scenario:
    register = fixture.PlannerCheck.register
    signal = fixture.PlannerCheck.signal
    signal_at = fixture.PlannerCheck.signal_at
    thread = fixture.PlannerCheck.thread
    inputs = fixture.PlannerCheck.inputs
    recorded = fixture.PlannerCheck.recorded
    run_planner = fixture.PlannerCheck.run_planner

    def setUp(self):
        fixture.PlannerCheck.setUp(self)
        policy.set_auto(config.V3_POLICY_FILE, True)
        self.messages = MessageService(self.work, clock=lambda: self.now, cap_per_day=1)
        self.sent = []
        self.t3.send = self.send

    def send(self, thread_id, text):
        self.sent.append((thread_id, text))
        return Run(thread_id, f"fake-send-{len(self.sent)}", "queued")

    def run_items(self, *items):
        return self.run_planner(self.recorded(reply(*items)), messages=self.messages)

    def advance(self, seconds=1800):
        self.now += seconds

    def draft(self, item):
        inputs = planner.replace(self.inputs(), now=self.now, plan_start=self.work.plan_start)
        draft, = planner.parse(reply(item), inputs)
        return draft

    def notices(self):
        return [prompt for _, prompt, _ in self.t3.starts if "ONLY NOTIFY THE OWNER" in prompt]

    def send_item(self):
        thread_id = self.thread().thread_id
        return proposal(basis(f"ledger:{thread_id}", "thread"), "thread.send",
                        action={"thread_id": thread_id, "message": "Please recheck the fixture."})


class Counterexamples(Scenario, unittest.TestCase):
    # Sol review r1 fix-now findings (triage 2026-12-06); deferred ones are kept outside the branch.
    def test_same_send_repeats_after_its_own_ledger_update(self):
        item = self.send_item()
        self.assertEqual(self.run_items(item).posted, 1)
        self.advance()
        self.run_items(item)
        self.assertEqual(len(self.sent), 1)

    def test_same_start_repeats_after_dedupe_expires(self):
        item = proposal(basis(f"ledger:{self.thread().thread_id}", "thread"), "thread.start")
        self.assertEqual(self.run_items(item).posted, 1)
        self.advance(31 * 86400)
        self.run_items(item)
        self.assertEqual(len(self.t3.starts) - len(self.notices()), 1)

    def test_notice_retry_keeps_original_copy_check_after_signal_is_consumed(self):
        copied = "The packet contains a duplicate entry in the quarterly fixture report."
        item = proposal(basis(self.signal(title=copied)), "thread.start", why_now=copied)
        with patch.object(self.messages, "send", return_value=Result("failed")) as first:
            self.assertEqual(self.run_items(item).posted, 1)
            self.assertNotIn(copied, first.call_args.args[0].body)
        self.advance()
        self.signal()
        self.run_items()
        notice, = self.notices()
        self.assertNotIn(copied, notice)


class Hardening(Scenario, unittest.TestCase):
    def test_started_notice_does_not_use_ordinary_message_slot(self):
        self.run_items(proposal(basis(self.signal()), "thread.start"))
        ordinary = Message("Fixture update", "The fixture checks have ended.", "demo")
        self.assertEqual(self.messages.send(ordinary).outcome, "sent")
        self.assertEqual(self.messages.send(ordinary).outcome, "refused")
        self.assertEqual(sorted(thread.uncapped for thread in self.ledger.threads() if thread.message), [False, True])
