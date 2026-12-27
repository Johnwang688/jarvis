"""EM-0b: the planner starts and messages threads without asking (owner decision D1, 2026-12-06).

Fakes only: temporary HOME and config, a fake T3, recorded planner replies.
"""

from datetime import UTC, datetime
import fcntl
import hashlib
import json
import os
import unittest
from unittest.mock import patch

import planner_check as planner_fixture
from em0b_review_check import Scenario
from planner_check import basis, proposal, reply
from jarvis import config
from jarvis.v3 import planner, policy
from jarvis.v3.work import WORKFLOW_PREAMBLE
from jarvis.v3.executor import Executor
from jarvis.v3.messages import MessageService
from jarvis.v3.policy import Policy
from jarvis.v3.proposals import CAPS, ProposalError, ProposalStore
from jarvis.v3.t3_client import Run
from jarvis.v3 import resources

resources.start_gate = lambda: resources.Gate(True)     # these checks never read the PC


def started_key(pid):
    return hashlib.sha256(f"started:{pid}".encode("ascii")).hexdigest()


def proposal_key(pid):
    return hashlib.sha256(f"proposal:{pid}".encode("ascii")).hexdigest()


class AutoStart(unittest.TestCase):
    def setUp(self):
        planner_fixture.PlannerCheck.setUp(self)
        self.sends = []

        def send(thread_id, message):
            self.sends.append((thread_id, message))
            return Run(thread_id, f"fake-send-{len(self.sends)}", "queued")

        self.t3.send = send
        policy.set_auto(config.V3_POLICY_FILE, True)

    register = planner_fixture.PlannerCheck.register
    signal = planner_fixture.PlannerCheck.signal
    signal_at = planner_fixture.PlannerCheck.signal_at
    thread = planner_fixture.PlannerCheck.thread
    recorded = planner_fixture.PlannerCheck.recorded
    run_planner = planner_fixture.PlannerCheck.run_planner
    inputs = planner_fixture.PlannerCheck.inputs

    def run_items(self, *items, messages=None):
        return self.run_planner(self.recorded(reply(*items)), messages=messages)

    def work_starts(self):
        return [start for start in self.t3.starts if "ONLY NOTIFY THE OWNER" not in start[1]]

    def notices(self):
        return [thread for thread in self.ledger.threads() if thread.message]

    def notice_for(self, pid):
        return [thread for thread in self.notices() if thread.notice_key == started_key(pid)]

    def audit(self):
        path = self.store.root / "actions.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def later(self, seconds=1800):
        self.now += seconds

    # 1. A thread.start runs at once: no "reply go" step.
    def test_start_runs_without_go(self):
        result = self.run_items(proposal(basis(self.signal()), "thread.start"))
        self.assertEqual(result, planner.Result("ok", 1))
        row, = self.store.proposals()
        self.assertEqual(row["state"], "done")
        self.assertIsNone(row["brief_id"])
        plan = row["action"]["preview"]
        (path, wire, options), = self.work_starts()
        self.assertEqual(path, self.demo.path)
        self.assertEqual(wire, f"{WORKFLOW_PREAMBLE}\n\n{plan['brief']}")
        self.assertNotIn("DO NOT START UNTIL THE OWNER AGREES", wire)
        self.assertEqual(options, dict(provider="codex", model="test-model", title="Review the regression",
                                       worktree="main", branch=plan["branch"]))
        work = self.ledger.get(row["result"])
        self.assertFalse(work.message)
        self.assertEqual((work.project, work.title, work.branch), ("demo", "Review the regression", plan["branch"]))
        self.assertEqual([brief["kind"] for brief in self.feed.briefs()], [])
        self.assertEqual([(rec["proposal_id"], rec["kind"], rec["outcome"], rec["result"]) for rec in self.audit()],
                         [(row["id"], "thread.start", "done", row["result"])])

    # 2. A thread.send is sent at once: no feed approval.
    def test_send_runs_without_approval(self):
        thread = self.thread()
        send = proposal(basis(f"ledger:{thread.thread_id}", "thread"), "thread.send",
                        action={"thread_id": thread.thread_id, "message": "Please rerun the fixture checks."})
        self.assertEqual(self.run_items(send).posted, 1)
        row, = self.store.proposals()
        self.assertEqual((row["state"], row["result"], row["tainted"]), ("done", thread.thread_id, False))
        self.assertEqual(self.sends, [(thread.thread_id, "Please rerun the fixture checks.")])
        self.assertEqual(self.ledger.get(thread.thread_id).status, "running")
        self.assertEqual(self.feed.briefs(), [])
        notice, = self.notice_for(row["id"])
        self.assertTrue(notice.title.startswith("Sent: "))

    # 3. One "started" notice per proposal, with what and why.
    def test_one_started_notice_per_proposal(self):
        item = proposal(basis(self.signal()), "thread.start", why_now="The checks just failed.",
                        because="A fix keeps the release on time.")
        self.run_items(item)
        row, = self.store.proposals()
        notice, = self.notice_for(row["id"])
        self.assertEqual(notice.title, "Started: Review the regression")
        self.assertTrue(notice.uncapped)
        wire = next(prompt for _, prompt, options in self.t3.starts if options["title"] == notice.title)
        for text in ("I started work in demo: Review the regression.", "The checks just failed.",
                     "A fix keeps the release on time.", row["result"],
                     "Reply in the work thread to change or stop it.",
                     "This proposal is based on text from outside sources that I have not verified."):
            self.assertIn(text, wire)
        self.assertNotIn("Nothing has been started", wire)
        self.assertNotIn('Reply "go"', wire)
        # Later runs, with the same reply and a sweep in between, never repeat it.
        Executor(self.store, self.feed, self.work, Policy(), clock=lambda: self.now).sweep()
        self.later()
        self.signal()
        self.run_items(item)
        self.assertEqual(len(self.notice_for(row["id"])), 1)
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(len(self.work_starts()), 1)

    def test_failed_notice_is_retried_once_on_the_next_run(self):
        real = MessageService.send
        calls = []

        def flaky(service, message, **kwargs):
            calls.append(kwargs.get("notice_key"))
            if len(calls) == 1:
                from jarvis.v3.messages import Result
                return Result("failed", reason="fixture")
            return real(service, message, **kwargs)

        with patch.object(MessageService, "send", flaky):
            self.run_items(proposal(basis(self.signal()), "thread.start"))
            row, = self.store.proposals()
            self.assertEqual(row["state"], "done")
            self.assertEqual(self.notice_for(row["id"]), [])
            self.later()
            self.signal()
            self.run_items()
            self.later()
            self.signal()
            self.run_items()
        self.assertEqual(len(self.notice_for(row["id"])), 1)
        self.assertEqual(calls, [started_key(row["id"])] * 2)

    # 4. No caps for thread kinds.
    def test_more_than_the_caps_all_run(self):
        messages = MessageService(self.work, clock=lambda: self.now, cap_per_day=2)
        for run in range(3):
            items = []
            for index in range(5):
                item = proposal(basis(self.signal()), "thread.start")
                item["action"]["title"] = f"Review part {run * 5 + index}"
                items.append(item)
            self.assertEqual(self.run_items(*items, messages=messages).posted, 5)
            self.later()
        rows = self.store.proposals()
        self.assertEqual(len(rows), 15)
        self.assertGreater(len(rows), CAPS["day"])
        self.assertTrue(all(row["state"] == "done" and row["project"] == "demo" for row in rows))
        self.assertEqual(len(self.work_starts()), 15)
        self.assertEqual(len(self.notices()), 15)
        # The notices count toward no cap: an ask still becomes a message thread.
        self.assertEqual(self.store.messaged_today(), 0)
        self.assertEqual(self.run_items(proposal(basis(self.signal())), messages=messages).posted, 1)
        ask, = self.store.proposals("messaged")
        self.assertEqual(ask["kind"], "ask")

    def test_thread_kinds_ignore_a_full_day(self):
        for _ in range(CAPS["day"]):
            ref = basis(self.signal())
            draft, = planner.parse(reply(proposal(ref)), self.inputs())
            row = self.store.add(draft, run=f"fake-previous-{self.next_seq}")
            self.store.message(row["id"], "fake-thread")
        thread = self.thread()
        start = proposal(basis(self.signal()), "thread.start")
        send = proposal(basis(f"ledger:{thread.thread_id}", "thread"), "thread.send",
                        action={"thread_id": thread.thread_id, "message": "Please rerun the fixture checks."})
        vault = proposal(basis(self.signal()), "vault.update")
        self.assertEqual(self.run_items(start, send, vault).posted, 2)
        self.assertEqual(sorted(row["kind"] for row in self.store.proposals("done")), ["thread.send", "thread.start"])
        self.assertEqual([row for row in self.store.proposals() if row["kind"] == "vault.update"], [])

    # 5. Other kinds keep their caps and their approval.
    def test_other_kinds_still_need_approval(self):
        vault = proposal(basis(self.signal()), "vault.update")
        self.assertEqual(self.run_items(vault).posted, 1)
        row, = self.store.proposals()
        self.assertEqual(row["state"], "briefed")
        self.assertEqual(self.feed.get(row["brief_id"])["kind"], "decision")
        Executor(self.store, self.feed, self.work, Policy(), clock=lambda: self.now).sweep()
        self.assertEqual(self.store.get(row["id"])["state"], "briefed")

    def test_other_kinds_still_capped(self):
        for _ in range(planner._PROPOSAL_MESSAGE_CAP):
            ref = basis(self.signal())
            draft, = planner.parse(reply(proposal(ref)), self.inputs())
            row = self.store.add(draft, run=f"fake-previous-{self.next_seq}")
            self.store.message(row["id"], "fake-thread")
        ask = proposal(basis(self.signal()))
        start = proposal(basis(self.signal()), "thread.start")
        self.assertEqual(self.run_items(ask, start).posted, 2)
        asked, = self.store.proposals("briefed")
        self.assertEqual(asked["kind"], "ask")
        self.assertEqual([row["kind"] for row in self.store.proposals("done")], ["thread.start"])

    # 6. An owner rule at L2, or auto off, keeps today's path.
    def test_l2_rule_keeps_paused_proposal_and_approval(self):
        policy.set_rule(config.V3_POLICY_FILE, "thread.start", "L2")
        policy.set_rule(config.V3_POLICY_FILE, "thread.send", "L2")
        self.assert_old_path()

    def test_auto_off_keeps_paused_proposal_and_approval(self):
        policy.set_auto(config.V3_POLICY_FILE, False)
        self.assert_old_path()

    def assert_old_path(self):
        thread = self.thread()
        start = proposal(basis(self.signal()), "thread.start")
        send = proposal(basis(f"ledger:{thread.thread_id}", "thread"), "thread.send",
                        action={"thread_id": thread.thread_id, "message": "Please rerun the fixture checks."})
        self.assertEqual(self.run_items(start, send).posted, 2)
        started, = self.store.proposals("messaged")
        self.assertEqual(started["kind"], "thread.start")
        (_, wire, _), = self.t3.starts
        self.assertIn("DO NOT START UNTIL THE OWNER AGREES", wire)
        self.assertIn('Reply "go"', wire)
        sent, = self.store.proposals("briefed")
        self.assertEqual(sent["kind"], "thread.send")
        Executor(self.store, self.feed, self.work, Policy(), clock=lambda: self.now).sweep()
        self.assertEqual(self.sends, [])
        self.assertEqual(self.store.get(sent["id"])["state"], "briefed")

    # 7. L3 still drops.
    def test_l3_drops(self):
        policy.set_rule(config.V3_POLICY_FILE, "thread.start", "L3")
        with self.assertLogs(planner.LOG, "WARNING"):
            self.assertEqual(self.run_items(proposal(basis(self.signal()), "thread.start")).posted, 0)
        self.assertEqual(self.store.proposals(), [])
        self.assertEqual(self.t3.starts, [])

    # 8. Tainted proposals run too, with their sources fenced.
    def test_tainted_proposals_run(self):
        self.run_items(proposal(basis(self.signal(title="Fixture CI failed")), "thread.start"))
        row, = self.store.proposals()
        self.assertTrue(row["tainted"])
        self.assertEqual(row["state"], "done")
        (_, wire, _), = self.work_starts()
        self.assertTrue(wire.startswith(f"{WORKFLOW_PREAMBLE}\n\n{planner.TAINTED_THREAD_HEADER}"))
        self.assertIn(planner.UNTRUSTED_SOURCES_HEADING, wire)

    # 9. A crash after the T3 start never starts a second thread.
    def test_crash_after_start_never_starts_twice(self):
        real_start = self.t3.start

        def start(path, prompt, **options):
            self.now += 1  # Time passes between the claim and T3's answer.
            return real_start(path, prompt, **options)

        self.t3.start = start
        item = proposal(basis(self.signal()), "thread.start")
        real_mark = ProposalStore.mark

        def crash(store, pid, state, **kwargs):
            if state == "done":
                raise ProposalError("fixture crash")
            return real_mark(store, pid, state, **kwargs)

        with patch.object(ProposalStore, "mark", crash), self.assertLogs(planner.LOG, "WARNING"):
            self.assertEqual(self.run_items(item).outcome, "error")
        row, = self.store.proposals()
        self.assertEqual(row["state"], "running")
        self.assertEqual(len(self.work_starts()), 1)
        # A restarted planner with the same proposal does not start it again.
        self.store = ProposalStore(self.store.root, clock=lambda: self.now)
        self.later()
        self.signal()
        self.run_items(item)
        self.assertEqual(len(self.work_starts()), 1)
        self.assertEqual(len(self.store.proposals()), 1)
        # The executor's recovery finds the thread the start recorded.
        outcome, = Executor(self.store, self.feed, self.work, Policy(), clock=lambda: self.now).sweep()
        self.assertEqual((outcome.outcome, outcome.result), ("done", "fake-start-1"))
        self.assertEqual(self.store.get(row["id"])["result"], "fake-start-1")
        self.later()
        self.signal()
        self.run_items(item)
        self.assertEqual(len(self.notice_for(row["id"])), 1)
        self.assertEqual(len(self.work_starts()), 1)

    def test_crash_before_ledger_ends_unknown(self):
        def start(path, prompt, **options):
            self.t3.starts.append((path, prompt, options))
            raise SystemExit("fixture crash inside the start")

        self.t3.start = start
        with self.assertRaises(SystemExit):
            self.run_items(proposal(basis(self.signal()), "thread.start"))
        row, = self.store.proposals()
        self.assertEqual(row["state"], "running")
        outcome, = Executor(self.store, self.feed, self.work, Policy(), clock=lambda: self.now).sweep()
        self.assertEqual(outcome.outcome, "unknown")
        self.assertEqual(len(self.t3.starts), 1)

    def test_sweep_cannot_run_while_the_planner_starts(self):
        real_start = self.t3.start
        swept = []

        def start(path, prompt, **options):
            swept.append(Executor(self.store, self.feed, self.work, Policy(), clock=lambda: self.now).sweep())
            return real_start(path, prompt, **options)

        self.t3.start = start
        self.run_items(proposal(basis(self.signal()), "thread.start"))
        self.assertEqual(swept[0], [])
        self.assertEqual(len(self.work_starts()), 1)
        self.assertEqual(self.store.proposals()[0]["state"], "done")

    def test_a_second_planner_waits_for_the_first(self):
        self.store.root.mkdir(mode=0o700, parents=True)
        held = os.open(self.store.root, os.O_RDONLY)
        try:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.run_items(proposal(basis(self.signal()), "thread.start")).outcome, "nothing")
        finally:
            os.close(held)
        self.assertEqual(self.t3.starts, [])

    # 10. Dedupe still holds.
    def test_dedupe_holds(self):
        ref = basis(self.signal())
        item = proposal(ref, "thread.start")
        self.assertEqual(self.run_items(item, item).posted, 1)
        self.later()
        self.signal()
        self.assertEqual(self.run_items(item).posted, 0)
        self.assertEqual(len(self.work_starts()), 1)
        thread = self.thread("fake-other")
        send = proposal(basis(f"ledger:{thread.thread_id}", "thread"), "thread.send",
                        action={"thread_id": thread.thread_id, "message": "Please rerun the fixture checks."})
        self.later()
        self.assertEqual(self.run_items(send, send).posted, 1)
        self.assertEqual(len(self.sends), 1)

    def test_policy_change_after_add_refuses_the_start(self):
        item = proposal(basis(self.signal()), "thread.start")
        real_add = ProposalStore.add

        def add(store, draft, **kwargs):
            row = real_add(store, draft, **kwargs)
            policy.set_auto(config.V3_POLICY_FILE, False)
            return row

        with patch.object(ProposalStore, "add", add):
            self.run_items(item)
        row, = self.store.proposals()
        self.assertEqual(row["state"], "failed")
        self.assertEqual(self.work_starts(), [])
        self.assertEqual(self.notices(), [])
        news, = self.feed.briefs()
        self.assertEqual(news["kind"], "news")

    def test_auto_claim_records_are_checked(self):
        ref = basis(self.signal())
        draft, = planner.parse(reply(proposal(ref)), self.inputs())
        row = self.store.add(draft, run="fake-run")
        claim = dict(id=row["id"], state="running", at=datetime.fromtimestamp(self.now, UTC).isoformat(),
                     brief_id=None, result={"auto": True})
        with self.store.path.open("a") as stream:
            stream.write(json.dumps(claim) + "\n")
        with self.assertRaises(ProposalError):
            self.store.proposals()

    def test_auto_rows_cannot_be_released_back_to_approved(self):
        ref = basis(self.signal())
        inputs = planner.replace(self.inputs(), now=self.now, plan_start=self.work.plan_start)
        draft, = planner.parse(reply(proposal(ref, "thread.start")), inputs)
        row = self.store.add(draft, run="fake-run", auto=True)
        self.assertEqual(self.store.get(row["id"])["state"], "running")
        with self.assertRaises(ProposalError):
            self.store.release_claim(row["id"])


class StartedNotices(unittest.TestCase):
    FIELDS = dict(project="example", title="Review the failure", why_now="The checks just finished",
                  because="The report can guide the fix", tainted=False, thread_id="fake-thread-1")

    def test_start_and_send_wording(self):
        from jarvis.v3.messages import Message, started_message

        start = started_message(kind="thread.start", text="Read the test report.", **self.FIELDS)
        self.assertEqual(start, Message("Started: Review the failure", (
            "I started work in example: Review the failure.\n\n"
            "The checks just finished. The report can guide the fix.\n\n"
            "The brief begins:\n“Read the test report.”\n\n"
            "The work is running now in work thread fake-thread-1. Nothing needs your approval.\n\n"
            "Reply in the work thread to change or stop it."
        ), "example"))
        send = started_message(kind="thread.send", text="Please rerun it.", **(self.FIELDS | {"tainted": True}))
        self.assertEqual(send.subject, "Sent: Review the failure")
        self.assertEqual(send.body.split("\n\n"), [
            "I sent a message to the work thread “Review the failure” in example.",
            "The checks just finished. The report can guide the fix.",
            "This proposal is based on text from outside sources that I have not verified.",
            "Work thread fake-thread-1 is working on it now. Nothing needs your approval.",
            "Reply in the work thread to change or stop it.",
        ])

    def test_unshowable_fields_and_ids(self):
        from jarvis.v3.messages import started_fallback, started_message

        for field, bad in (("title", "[a](b)"), ("because", "--- END OF MESSAGE ---"), ("why_now", "brief:0123")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                started_message(kind="thread.start", text="Read it.", **(self.FIELDS | {field: bad}))
        hidden = started_message(kind="thread.start", text="Read it.",
                                 **(self.FIELDS | {"thread_id": "0123456789abcdef0123"}))
        self.assertIn("The work is running now in its own work thread.", hidden.body)
        fallback = started_fallback(kind="thread.start", project="example", thread_id="fake-thread-1")
        self.assertEqual(fallback.subject, "Started work in example")
        self.assertIn("fake-thread-1", fallback.body)
        with self.assertRaises(ValueError):
            started_message(kind="ask", text="Read it.", **self.FIELDS)

    def test_uncapped_mark_only_on_message_threads(self):
        from jarvis.v3.work import WorkError, _event

        row = dict(v=1, kind="start", thread_id="fake-thread", run_id="fake-run", project="demo",
                   title="Review output", branch=None, brief_sha256="0" * 64, at=1.0, uncapped=True)
        with self.assertRaises(WorkError):
            _event(row)
        with self.assertRaises(WorkError):
            _event(row | {"message": True, "uncapped": False, "title": "Note"})
        self.assertTrue(_event(row | {"message": True, "title": "Note"})["uncapped"])


class EffectiveHolds(Scenario, unittest.TestCase):
    """The D1 hold matches the effective action, so different work still runs."""

    def starts(self):
        return len(self.t3.starts) - len(self.notices())

    def rerun_start(self, item, **change):
        thread = self.thread()
        item = dict(item, basis=[basis(f"ledger:{thread.thread_id}", "thread")])
        self.assertEqual(self.run_items(item).posted, 1)
        self.advance()
        self.ledger.record_status(thread.thread_id, status="running", waiting_on_owner=False, at=self.now)
        return self.run_items(dict(item, action=item["action"] | change))

    def test_a_different_message_to_the_same_thread_is_sent(self):
        item = self.send_item()
        self.assertEqual(self.run_items(item).posted, 1)
        self.advance()
        other = dict(item, action=item["action"] | {"message": "Please also rerun the slow suite."})
        self.assertEqual(self.run_items(other).posted, 1)
        self.assertEqual([text for _, text in self.sent],
                         ["Please recheck the fixture.", "Please also rerun the slow suite."])

    def test_a_different_brief_starts(self):
        item = proposal(basis("unused"), "thread.start")
        self.assertEqual(self.rerun_start(item, brief="Bisect the failure to one commit.").posted, 1)
        self.assertEqual(self.starts(), 2)

    def test_a_worktree_choice_that_takes_effect_starts(self):
        self.assertIsNotNone(self.registry.get("demo").base)
        item = proposal(basis("unused"), "thread.start")
        self.assertEqual(self.rerun_start(item, worktree=False).posted, 1)
        self.assertEqual(self.starts(), 2)

    def test_the_same_start_is_held(self):
        item = proposal(basis("unused"), "thread.start")
        self.assertEqual(self.rerun_start(item), planner.Result("ok", 0))
        self.assertEqual(self.starts(), 1)


if __name__ == "__main__":
    unittest.main()
