"""Regression probes for the group setting and multipart delivery."""

import unittest
from unittest.mock import patch

from a6b1_acceptance_check import Model, reply
from a6c1_acceptance_check import Base
from group_chat_check import Requests, Response, SETTING

from jarvis import config
from jarvis.v3 import group, policy


class GroupReview(Base):
    def setUp(self):
        super().setUp()
        self.setting_path = self.tmp / "fixture" / "discord_group.json"
        self.enterContext(patch.object(config, "DISCORD_GROUP_PATH", self.setting_path))

    def test_linked_setting_is_unavailable(self):
        target = self.setting_path.with_name("other.json")
        group.save(SETTING, target)
        self.setting_path.symlink_to(target)

        self.assertFalse(group.configured(), "A linked setting was accepted as configured.")
        with self.assertRaises(group.GroupError):
            group.load()

    def test_failed_second_part_reports_the_first_part_was_sent(self):
        policy.set_auto(self.policy_file, True)
        group.save(SETTING)
        requests = Requests(Response(201), Response(429))
        desk = group.Desk(client_factory=lambda setting: group.Client(setting, request=requests))
        text = "x" * 4500
        self.model = Model(reply(calls=[("group_post", {"text": text})]), reply("Done."))
        svc = self.service(self.model, approvals=self.broker, group_desk=desk)
        svc.send("Forward the draft to the group.")
        self.assertEqual(self.wait_idle(svc), "idle")
        self.assertEqual([len(kwargs["json"]["content"]) for _, _, kwargs in requests.calls], [2000, 2000])
        [result] = self.results()
        self.assertIn("rate limiting", result)
        self.assertRegex(result, r"(?i)(?:1|one) (?:of 3 )?(?:messages?|parts?)",
                         "One part was sent before Discord rejected part two.")


if __name__ == "__main__":
    unittest.main()
