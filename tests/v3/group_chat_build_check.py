"""Group channel checks for preview redaction, reads, and voice wiring."""

from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import patch

from a6b1_acceptance_check import Model, reply
from a6c1_acceptance_check import Base
from group_chat_check import CHANNEL, FakeClient, GUILD, POSTED, Requests, Response, SETTING
from voice_brain_check import Factory, PREFIX, Recorder, script

from jarvis import config
from jarvis.tools import discord, secrets
from jarvis.v3 import chat, claude_jobs, fastpath, group, policy
from jarvis.v3.voice.claude_brain import ClaudeVoiceBrain, _VOICE_PROMPT


GROUP_TOOLS = {"group_read", "group_post"}
FAKE_TOKEN = "ghp" + "_" + "Qx7v" * 9


class GroupBuildCheck(Base):
    def setUp(self):
        super().setUp()
        setting_path = self.tmp / "config" / "discord_group.json"
        self.enterContext(patch.object(config, "DISCORD_GROUP_PATH", setting_path))
        self.enterContext(patch.object(secrets, "secret_values", return_value=[]))
        self.discord = self.enterContext(patch.object(discord, "_api", side_effect=AssertionError("use fake Discord")))
        self.client = FakeClient()
        self.desk = group.Desk(client_factory=lambda setting: self.client)
        group.save(SETTING)

    def test_card_and_post_use_the_redacted_preview(self):
        policy.set_auto(self.policy_file, False)
        text = f"Planning notes\nPlease review {FAKE_TOKEN}."
        preview = self.desk.preview(text)
        self.assertNotIn(FAKE_TOKEN, preview["text"])
        self.assertEqual(preview["parts"], 1)
        self.model = Model(reply(calls=[("group_post", {"text": text})]), reply("Done."))
        svc = self.service(self.model, approvals=self.broker, group_desk=self.desk)
        svc.send("Forward the notes to the group.")
        item = self.next_card()
        self.assertEqual(item["card"]["rows"], [{"label": "Message", "value": preview["text"]}])
        self.assertEqual(self.client.posts, [])
        self.broker.answer(item["id"], item["digest"], "approve")
        self.assertEqual(self.wait_idle(svc), "idle")
        self.assertEqual(self.client.posts, [preview["text"]])
        self.assertNotIn(FAKE_TOKEN, self.log.read_text())
        self.assertEqual(self.results(), [POSTED])

    def test_read_normalizes_and_caps_each_field(self):
        self.client.messages = [
            group.Message("a" * 38 + "\x00\t\u200b" + "b" * 3, True,
                          "x" * 498 + "\x01\r\n\u200b" + "y" * 3),
            group.Message("Avery", False, "Next line"),
        ]
        result = self.desk.read()
        _, line, second, _ = result.splitlines()
        self.assertEqual(line, "a" * 38 + " b (bot): " + "x" * 498 + " y")
        self.assertEqual(second, "Avery: Next line")

    def test_default_client_uses_the_existing_discord_api_at_call_time(self):
        client = group.Client(SETTING)
        requests = Requests(Response(200, {"guild_id": GUILD}), Response(201), Response(200, []))
        with patch.object(discord, "_api", requests):
            client.check()
            self.assertEqual(client.post("Hello"), 1)
            self.assertEqual(client.recent(), [])
        self.assertEqual(requests.calls, [
            ("GET", f"/channels/{CHANNEL}", {}),
            ("POST", f"/channels/{CHANNEL}/messages",
             {"json": {"content": "Hello", "allowed_mentions": {"parse": []}}}),
            ("GET", f"/channels/{CHANNEL}/messages", {"params": {"limit": group.READ_COUNT}}),
        ])
        self.discord.assert_not_called()

    def test_default_client_reports_discord_setup_errors(self):
        self.discord.side_effect = discord.DiscordError("Connect Discord first.")
        with self.assertRaisesRegex(group.GroupError, r"^Connect Discord first\.$"):
            group.Client(SETTING).check()

    def test_installed_cli_parser_includes_group(self):
        from jarvis import __main__ as entrypoint

        group.clear()
        out = StringIO()
        with patch.object(entrypoint.sys, "argv", ["jarvis", "group", "status"]), redirect_stdout(out):
            self.assertEqual(entrypoint.main(), 0)
        self.assertEqual(out.getvalue(), "No group channel is set.\n")
        self.discord.assert_not_called()

    def test_voice_offers_configured_group_tools_and_uses_chat_receipts(self):
        policy.set_auto(self.policy_file, True)
        self.enterContext(patch.object(claude_jobs, "resolve_native_cli", return_value="/example/bin/claude"))
        self.enterContext(patch.object(claude_jobs, "cli_version_status", return_value="ok"))
        self.client.messages = [group.Message("Avery", False, "Found the plans.")]
        for setting, broker, expected in (
            (True, self.broker, GROUP_TOOLS),
            (True, None, {"group_read"}),
            (False, self.broker, set()),
        ):
            with self.subTest(configured=setting, gated=broker is not None):
                if not setting:
                    group.clear()
                factory, events = Factory(), Recorder()
                brain = ClaudeVoiceBrain(self.v3 / "voice", approvals=broker, client_factory=factory,
                                         group_desk=self.desk)
                self.addCleanup(brain.close)
                brain.subscribe(events)
                calls = [("group_read", {}), ("group_post", {"text": "Found them too."})]
                factory.scripts.append(script(("", [call for call in calls if call[0] in expected])))
                turn = brain.send("Let the group know.", steer=False, input_id="fixture", fresh_after=0)
                events.wait("reply", turn=turn)
                client = factory.clients[-1]
                offered = set(client.options.allowed_tools) & {PREFIX + name for name in GROUP_TOOLS}
                self.assertEqual(offered, {PREFIX + name for name in expected})
                self.assertEqual(config.V3_GROUP_PARAGRAPH in client.options.system_prompt, expected == GROUP_TOOLS)
                if "group_read" in expected:
                    self.assertIn("Avery: Found the plans.", client.results[0][1])
                if "group_post" in expected:
                    self.assertEqual(client.results[1][1], POSTED)
                brain.close()
        self.assertEqual(self.client.posts, ["Found them too."])
        self.assertEqual(self.states(None), ["auto"])

    def test_voice_refreshes_its_tool_list_after_group_setting_changes(self):
        self.enterContext(patch.object(claude_jobs, "resolve_native_cli", return_value="/example/bin/claude"))
        self.enterContext(patch.object(claude_jobs, "cli_version_status", return_value="ok"))
        factory, events = Factory(), Recorder()
        brain = ClaudeVoiceBrain(self.v3 / "voice", approvals=self.broker, client_factory=factory,
                                 group_desk=self.desk)
        self.addCleanup(brain.close)
        brain.subscribe(events)

        group.clear()
        self.assertTrue(brain.warm())
        self.assertNotIn(PREFIX + "group_read", factory.clients[-1].options.allowed_tools)
        for available in (True, False):
            if available:
                group.save(SETTING)
            else:
                group.clear()
            factory.scripts.append(script(("", [])))
            turn = brain.send("Hello.", steer=False, input_id="fixture", fresh_after=600)
            events.wait("reply", turn=turn)
            names = factory.clients[-1].options.allowed_tools
            self.assertEqual(PREFIX + "group_read" in names, available)
            self.assertEqual(PREFIX + "group_post" in names, available)
        self.assertEqual(len(factory.clients), 3)

    def test_group_paragraph_is_present_only_when_both_tools_are_held(self):
        for prompt in (fastpath._CHAT_PROMPT, _VOICE_PROMPT):
            for desk, gated, expected in ((self.desk, True, True), (self.desk, False, False), (None, True, False)):
                with self.subTest(prompt=prompt[:60], has_desk=desk is not None, gated=gated):
                    names = chat.available_tools(gated=gated, group_desk=desk)
                    narrowed = config.narrow_prompt(config.SYSTEM_PROMPT + prompt, names)
                    self.assertEqual(narrowed.count(config.V3_GROUP_PARAGRAPH), int(expected))
            for missing in GROUP_TOOLS:
                narrowed = config.narrow_prompt(config.SYSTEM_PROMPT + prompt, GROUP_TOOLS - {missing})
                self.assertNotIn(config.V3_GROUP_PARAGRAPH, narrowed)


if __name__ == "__main__":
    unittest.main()
