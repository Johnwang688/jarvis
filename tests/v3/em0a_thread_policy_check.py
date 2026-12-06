"""EM-0a: coding threads start and take messages without a card (owner decision 2026-12-06, D1).

Run the before/after grid with P1_MAIN_FILES set to an archived origin/main jarvis/v3 directory:
every verdict outside thread.start and thread.send must match main exactly.
"""

import unittest

from jarvis.v3 import fastpath, policy

from a6b1_acceptance_check import reply
from r1a_policy_grid_check import baseline_policy, fact_grid
from w1b_acceptance_check import Base, SEND, START

THREAD_KINDS = {"thread.start", "thread.send"}


def expected_thread_verdict(facts, auto_level="L1"):
    if facts.get("money", False) is not False:
        return {"level": "L2", "why": "hard:money"}
    return {"level": auto_level, "why": f"default:{facts['kind']}"}


class ThreadPolicy(unittest.TestCase):
    def test_thread_kinds_are_do_and_tell_and_exempt_from_outside_text(self):
        for kind in THREAD_KINDS:
            self.assertEqual(policy.DEFAULTS[kind], "L1")
            self.assertIn(kind, policy.TAINT_EXEMPT)
        self.assertEqual(fastpath._PHONE_AUTO, frozenset({"work_start", "work_send", "delegate"}))
        for name in ("work_start", "delegate", "screen_task"):
            self.assertEqual(fastpath._POLICY_KINDS[name], "thread.start")
        self.assertEqual(fastpath._POLICY_KINDS["work_send"], "thread.send")

    def test_thread_verdicts_for_every_fact_combination(self):
        judge = policy.Policy("/nonexistent/em0a-policy.json")
        for facts in fact_grid(sorted(THREAD_KINDS)):
            with self.subTest(facts=facts):
                self.assertEqual(judge.explain(facts), expected_thread_verdict(facts))

    def test_an_owner_rule_still_wins(self):
        with self.subTest("L3 blocks"):
            path = self.enterContext(_temp_policy())
            policy.set_rule(path, "thread.start", "L3")
            self.assertEqual(policy.Policy(path).explain({"kind": "thread.start", "tainted": True})["level"], "L3")
        with self.subTest("L2 asks"):
            path = self.enterContext(_temp_policy())
            policy.set_rule(path, "thread.send", "L2")
            self.assertEqual(policy.Policy(path).explain({"kind": "thread.send", "tainted": False})["level"], "L2")

    def test_only_thread_verdicts_differ_from_main(self):
        main = baseline_policy(self)
        kinds = sorted(policy.DEFAULTS.keys() | main.DEFAULTS.keys() | policy.NEVER | {
            "garden.water", "mail.forward", "share.doc",
        })
        for configured in (False, True):
            path = self.enterContext(_temp_policy())
            if configured:
                policy.set_rule(path, "calendar.event_change", "L2", when={"attendees": 1})
                policy.set_rule(path, "vault.update", "L1")
            after, before = policy.Policy(path), main.Policy(path)
            changed = 0
            for facts in fact_grid(kinds):
                new, old = after.explain(facts), before.explain(facts)
                if facts["kind"] in THREAD_KINDS:
                    self.assertEqual(new, expected_thread_verdict(facts), facts)
                    changed += new != old
                else:
                    self.assertEqual(new, old, (configured, facts))
            self.assertGreater(changed, 0)
            print(f"EM-0a grid (configured={configured}): {changed} thread cells changed, all others equal.",
                  flush=True)


class _temp_policy:
    def __enter__(self):
        from tempfile import TemporaryDirectory

        self._dir = TemporaryDirectory()
        from pathlib import Path

        return Path(self._dir.name) / "policy.json"

    def __exit__(self, *exc):
        self._dir.cleanup()


class ThreadChat(Base):
    def auto_tools(self, svc):
        return [event["tool"] for event in svc.events(0)["events"] if event["kind"] == "auto"]

    def test_after_outside_text_start_and_send_run_without_a_card(self):
        policy.set_auto(self.policy_file, True)
        svc = self.talk(reply(calls=[("work_threads", {})]), reply("Read them."),
                        reply(calls=[("work_start", START), ("work_send", SEND)]), reply("Started and sent."))
        svc.send("List the threads.")
        self.assertEqual(self.wait_idle(svc), "idle")
        self.assertIs(svc.snapshot()["outside_text"], True)
        svc.send("Start the fix and nudge the other one.")
        self.assertEqual(self.wait_idle(svc), "idle")
        self.assertEqual(self.broker.pending(), [])
        self.assertEqual(self.auto_tools(svc), ["work_start", "work_send"])
        self.assertEqual(len(self.work.start_calls), 1)
        self.assertEqual([call[0] for call in self.work.t3 if call[0] == "send"], ["send"])

    def test_phone_start_and_send_run_without_a_card(self):
        policy.set_auto(self.policy_file, True)
        svc = self.talk(reply(calls=[("work_start", START), ("work_send", SEND)]), reply("Done."))
        svc.send("Start it from the phone.", phone=True)
        self.assertEqual(self.wait_idle(svc), "idle")
        self.assertEqual(self.broker.pending(), [])
        self.assertEqual(self.auto_tools(svc), ["work_start", "work_send"])
        self.assertEqual(len(self.work.start_calls), 1)

    def test_auto_off_still_asks(self):
        policy.set_auto(self.policy_file, False)
        svc = self.talk(reply(calls=[("work_start", START)]), reply("Done."))
        svc.send("Start it.", phone=True)
        item = self.card_after()
        self.assertEqual((item["tool"], item["level"], item["why"]), ("work_start", "L1", "auto-off"))
        self.broker.answer(item["id"], item["digest"], "deny")
        self.assertEqual(self.wait_idle(svc), "idle")
        self.assertEqual(self.work.start_calls, [])

    def test_the_chat_prompt_says_to_tell_the_owner(self):
        self.assertIn("When you start or message a coding thread, tell the owner in one sentence "
                      "which thread and what it will do.", fastpath._CHAT_PROMPT)


if __name__ == "__main__":
    unittest.main()
