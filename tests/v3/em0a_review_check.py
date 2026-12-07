"""In-process EM-0a policy checks with a denied-card broker and fake tool dependencies."""

from contextlib import nullcontext
from importlib import import_module
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jarvis import config, tools
from jarvis.v3 import fastpath, pc, policy
from jarvis.v3.browser.desk import ResolvedLink
from r1a_chat_facts_check import CASES, PATCH
from r1a_policy_grid_check import baseline_policy
from w1b_acceptance_check import FakeWork, SEND, START


URL = "https://example.invalid/"
THREAD_CASES = {
    "work_start": START,
    "work_send": SEND,
    "delegate": {"task": "Check the fixture."},
    "screen_task": {"task": "Check the fixture."},
}
OTHER_CASES = {name: args for name, args, *_ in CASES if name not in THREAD_CASES} | {
    "vault_patch": PATCH, "app_open": {"name": "fixture"}, "folder_open": {"project": "sample-app"},
    "link_open": {"url": URL}, "group_post": {"text": "Fixture message."},
    "browser_open": {"url": URL}, "browser_read": {}, "browser_follow": {"number": 1},
    "browser_press": {"number": 1}, "browser_fill": {"number": 1, "text": "Fixture text."},
    "browser_sign_in": {"name": "fixture"},
}


class Hardening(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "policy.json"
        self.enterContext(patch.object(config, "V3_POLICY_FILE", self.path))

    def authorize(self, module, name, args, *, phone=False, tainted=True, driver=False,
                  count=0, owner_address=False):
        work = FakeWork()
        work.is_driver = Mock(return_value=driver)
        work.plan_delegate = work.plan_screen_task = Mock(return_value={})
        browser = Mock()
        browser.is_read_native_link.return_value = False
        browser.describe.return_value = {"kind": "button", "payment": False}
        browser.action_refusal.return_value = None
        browser.crosses_into_saved_site.return_value = False
        browser.resolve_follow.return_value = ResolvedLink(URL, URL, URL)
        browser.describe_login.return_value = {"name": "fixture"}
        computer = Mock()
        computer.status.return_value = {"enabled": True, "driving": True, "bridge": True}
        calendar, group = Mock(), Mock()
        calendar.write_preview.return_value = group.preview.return_value = {}
        turn = module._TurnTools(
            "fixture-session", "fixture-turn", self.root, self.root, lambda: 0,
            lambda: nullcontext(True), lambda: False, lambda: None, lambda: tainted,
            lambda: calendar, work=work, browser_desk=browser, group_desk=group, computer=computer,
            phone_input=lambda: phone, auto_count=count, owner_texts=lambda: (URL,) if owner_address else (),
        )
        broker = Mock()
        broker.ask.return_value = False
        broker.auto.return_value = ("fixture-id", "fixture-receipt")
        with (patch.object(module, "calendar_available", return_value=True),
              patch.object(module, "_pc_preview", return_value={}),
              patch.object(module, "_vault_preview", return_value={}),
              patch.object(module, "build_card", return_value={"title": "Fixture card", "rows": []}),
              patch.object(module, "card_target", return_value="Fixture target")):
            result = module.ChatApprover(broker, turn)(SimpleNamespace(name=name), args)
        if isinstance(result, tools.Refusal):
            self.assertNotEqual(result.reason, "The approval request could not be prepared.")
            self.assertIsNone(turn.grant)
            broker.ask.assert_not_called()
            broker.auto.assert_not_called()
            return ("refused", result.reason)
        if broker.ask.called:
            self.assertIs(result, False)
            self.assertIsNone(turn.grant)
            broker.auto.assert_not_called()
            kwargs = broker.ask.call_args.kwargs
            return ("card", kwargs["verdict"], kwargs["display_why"])
        self.assertIs(result, True)
        self.assertIsNotNone(turn.grant)
        return ("auto", broker.auto.call_args.kwargs["verdict"] if broker.auto.called else None)

    def test_unrelated_tools_match_main_at_approval(self):
        baseline_policy(self)
        main = import_module("p1_main.fastpath")
        self.assertEqual(OTHER_CASES.keys(), fastpath._ALL_GATED - THREAD_CASES.keys())
        for auto, phone, tainted, owner_address in product((False, True), repeat=4):
            policy.set_auto(self.path, auto)
            for name, args in OTHER_CASES.items():
                with self.subTest(name=name, auto=auto, phone=phone, tainted=tainted,
                                  owner_address=owner_address):
                    facts = dict(phone=phone, tainted=tainted, owner_address=owner_address)
                    self.assertEqual(self.authorize(fastpath, name, args, **facts),
                                     self.authorize(main, name, args, **facts))

    def test_all_thread_tools_ask_with_auto_off_or_missing(self):
        for explicit_off, phone, tainted in product((False, True), repeat=3):
            if explicit_off:
                policy.set_auto(self.path, False)
            for name, args in THREAD_CASES.items():
                if phone and name == "screen_task":
                    continue
                with self.subTest(name=name, explicit_off=explicit_off, phone=phone, tainted=tainted):
                    kind = fastpath._POLICY_KINDS[name]
                    self.assertEqual(self.authorize(fastpath, name, args, phone=phone, tainted=tainted),
                                     ("card", {"level": "L1", "why": f"default:{kind}"}, "auto-off"))

    def test_owner_rules_and_cap_win_in_tainted_phone_turn(self):
        for name in ("work_start", "work_send", "delegate"):
            with self.subTest(name=name):
                args = THREAD_CASES[name]
                kind = fastpath._POLICY_KINDS[name]
                self.path.unlink(missing_ok=True)
                policy.set_auto(self.path, True)
                self.assertEqual(self.authorize(fastpath, name, args, phone=True, count=6),
                                 ("card", {"level": "L1", "why": f"default:{kind}"}, "cap"))
                policy.set_rule(self.path, kind, "L2")
                self.assertEqual(self.authorize(fastpath, name, args, phone=True),
                                 ("card", {"level": "L2", "why": "file:0"}, None))
                policy.set_rule(self.path, kind, "L3")
                self.assertEqual(self.authorize(fastpath, name, args, phone=True),
                                 ("refused", "Policy blocks this action."))

    def test_phone_driver_send_and_screen_handoff_are_still_refused(self):
        policy.set_auto(self.path, True)
        for name in ("work_send", "screen_task"):
            with self.subTest(name=name):
                self.assertEqual(self.authorize(fastpath, name, THREAD_CASES[name], phone=True, driver=True),
                                 ("refused", pc.PHONE_REFUSAL))

    def test_money_requires_an_ask_even_for_tainted_thread_actions(self):
        policy.set_auto(self.path, True)
        for kind in ("thread.start", "thread.send"):
            with self.subTest(kind=kind):
                self.assertEqual(policy.Policy().explain_with_auto({"kind": kind, "money": True, "tainted": True}),
                                 ({"level": "L2", "why": "hard:money"}, True))
