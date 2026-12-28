"""Coding threads Jarvis starts run on Claude Opus 5.5 at high effort and carry the workflow preamble.

Acceptance tests for the 2026-12-09 owner request. Fake T3, temporary HOME and state only.
"""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import messages_check as delivery_fixture

from jarvis import config, untrusted
from jarvis.v3 import approval_card, cli, fastpath, t3_client, work
from jarvis.v3.messages import Message, proposal_message, proposal_prompt
from jarvis.v3.t3_client import T3, T3Error
from jarvis.v3.voice.turns import _approval_sentence
from jarvis.v3.work import DELEGATE_PROMPT, Ledger, Registry, WorkError, WorkService

OPUS = {"provider": "claudeAgent", "model": "claude-opus-5-5"}
HIGH = {"effort": "high"}
OLD_PROJECT_KEYS = {"path", "provider", "model", "base"}
START = dict(project="example", title="Review the failure", why_now="The checks just finished",
             because="The report can guide the fix", tainted=False, brief="Read the test report.")
NOTICE = hashlib.sha256(b"proposal:fake-proposal").hexdigest()
DIRECTIVE = "***ONLY NOTIFY THE OWNER. DO NOT TAKE ANY ACTIONS UNTIL OWNER RESPONDS***"


class Fixture(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = root / "home"
        self.home.mkdir()
        self.v3 = root / "state"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "JARVIS_V3_DIR": str(self.v3)}))
        self.enterContext(patch.object(config, "V3_DIR", self.v3))
        self.folder = root / "project"
        self.folder.mkdir()
        self.other = root / "other"
        self.other.mkdir()
        self.registry_path = self.v3 / "work" / "projects.json"
        self.registry = Registry(self.registry_path)
        self.ledger = Ledger(self.v3 / "work" / "threads.jsonl")
        self.t3 = Mock(spec=t3_client.T3)
        self.t3.start.return_value = t3_client.Run("thread-1", "run-1", "queued")
        self.t3.project_at.return_value = "project-workspace"
        self.work = WorkService(registry=self.registry, ledger=self.ledger, t3=self.t3,
                                clock=lambda: 12.5, token=lambda _: "abcd")

    def add(self, name="demo", path=None, **fields):
        return self.registry.add(name, self.folder if path is None else path,
                                 **{"provider": "claudeAgent", "model": "claude-opus-5-5", "base": "origin/main",
                                    **fields})

    def started(self):
        self.t3.start.assert_called_once()
        return self.t3.start.call_args


class T3Options(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "T3CODE_HOME": str(self.home)}))
        os.environ.pop("JARVIS_T3_BIN", None)
        binary = self.home / ".t3" / "wsl-runtime" / "fake" / "t3"
        binary.parent.mkdir(parents=True)
        self.argv = self.home / "argv.json"
        binary.write_text(
            f"#!{sys.executable} -I\nimport json, sys\n"
            f"open({str(self.argv)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
            "sys.stdin.read()\n"
            "print(json.dumps(dict(threadId='t:1', runId='r:1')))\n", encoding="utf-8")
        binary.chmod(0o700)

    def test_start_passes_each_option_as_repeated_flag(self):
        T3().start(".", "hello", provider="claudeAgent", model="claude-opus-5-5", title="Fix it",
                   options={"effort": "high"})
        argv = json.loads(self.argv.read_text())
        self.assertEqual(argv[:9], ["thread", "start", "--json", "--provider", "claudeAgent",
                                    "--model", "claude-opus-5-5", "--option", "effort=high"])
        T3().start(".", "hello", provider="codex", model="gpt-6.2-sol",
                   options={"reasoningEffort": "high", "fastMode": "true"})
        argv = json.loads(self.argv.read_text())
        self.assertEqual(argv[7:11], ["--option", "reasoningEffort=high", "--option", "fastMode=true"])

    def test_start_without_options_sends_no_option_flag(self):
        T3().start(".", "hello", provider="codex", model="gpt-6.2-sol")
        self.assertNotIn("--option", json.loads(self.argv.read_text()))
        T3().start(".", "hello", provider="codex", model="gpt-6.2-sol", options={})
        self.assertNotIn("--option", json.loads(self.argv.read_text()))

    def test_bad_option_ids_and_values_are_refused_before_launch(self):
        for options in ({"": "high"}, {"-x": "high"}, {"a=b": "high"}, {"effort": ""}, {"effort": "-high"},
                        {"effort": "hi\ngh"}, {"eff ort": "high"}, {"effort": 3}, {3: "high"}):
            with self.subTest(options=options), self.assertRaises(T3Error) as caught:
                T3().start(".", "hello", provider="claudeAgent", model="claude-opus-5-5", options=options)
            self.assertEqual(caught.exception.kind, "arguments")
        self.assertFalse(self.argv.exists())


class Delegations(Fixture):
    def test_general_workspace_delegation_runs_on_opus_at_high_effort(self):
        plan = self.work.plan_delegate("Fix the flaky timer test.")
        self.work.start_delegate(plan, origin="desk")
        args, kwargs = self.started()
        self.assertEqual(args[0], "project-workspace")
        self.assertEqual({key: kwargs[key] for key in ("provider", "model")}, OPUS)
        self.assertEqual(kwargs["options"], HIGH)

    def test_named_delegation_runs_in_a_new_worktree_on_opus(self):
        self.add("fps", base="origin/main")
        plan = self.work.plan_delegate("Fix the frame counter.", "fps")
        self.work.start_delegate(plan, origin="phone")
        args, kwargs = self.started()
        self.assertEqual(args[0], str(self.folder))
        self.assertEqual({key: kwargs[key] for key in ("provider", "model")}, OPUS)
        self.assertEqual(kwargs["options"], HIGH)
        self.assertEqual(kwargs["worktree"], "origin/main")
        self.assertRegex(kwargs["branch"], r"^jarvis/fix-the-frame-counter-abcd$")

    def test_named_delegation_overrides_a_codex_project(self):
        self.add("old", provider="codex", model="gpt-6.2-sol", effort="xhigh")
        self.work.start_delegate(self.work.plan_delegate("Fix the bug.", "old"), origin="voice")
        _, kwargs = self.started()
        self.assertEqual({key: kwargs[key] for key in ("provider", "model")}, OPUS)
        # The codex effort belongs to the project's own model, not the hand-off's.
        self.assertEqual(kwargs["options"], HIGH)

    def test_named_delegation_keeps_a_claude_projects_effort(self):
        self.add("big", effort="max")
        self.work.start_delegate(self.work.plan_delegate("Fix the bug.", "big"), origin="desk")
        self.assertEqual(self.started()[1]["options"], {"effort": "max"})

    def test_named_delegation_never_runs_in_the_owners_checkout(self):
        self.add("bare", base=None)
        with self.assertRaises(WorkError) as caught:
            self.work.plan_delegate("Fix the bug.", "bare")
        self.assertIn("bare", str(caught.exception))
        self.t3.start.assert_not_called()

    def test_unknown_project_lists_registered_names(self):
        self.add("fps")
        self.add("duskbot", self.other)
        with self.assertRaises(WorkError) as caught:
            self.work.plan_delegate("Fix the FPS Training bug.", "fps-training")
        self.assertIn("Registered projects: duskbot, fps", str(caught.exception))
        with self.assertRaises(WorkError) as caught:
            self.work.plan_start("fps-training", "Fix it", "Fix the bug.")
        self.assertIn("Registered projects: duskbot, fps", str(caught.exception))
        self.t3.start.assert_not_called()


class ProjectStarts(Fixture):
    def start(self, name, brief="Fix the bug."):
        self.work.start(self.work.plan_start(name, "Fix it", brief))
        return self.started()

    def test_claude_project_start_passes_high_effort_by_default(self):
        self.add("fps")
        args, kwargs = self.start("fps")
        self.assertEqual({key: kwargs[key] for key in ("provider", "model")}, OPUS)
        self.assertEqual(kwargs["options"], HIGH)
        self.assertEqual((kwargs["worktree"], kwargs["branch"]), ("origin/main", "jarvis/fix-it-abcd"))

    def test_project_effort_overrides_the_default(self):
        self.add("fps", effort="max")
        self.assertEqual(self.start("fps")[1]["options"], {"effort": "max"})

    def test_codex_project_effort_uses_reasoning_effort(self):
        self.add("sol", provider="codex", model="gpt-6.2-sol", effort="xhigh")
        self.assertEqual(self.start("sol")[1]["options"], {"reasoningEffort": "xhigh", "serviceTier": "ultrafast"})

    def test_codex_project_without_effort_sends_only_the_speed_tier(self):
        self.add("sol", provider="codex", model="gpt-6.2-sol")
        self.assertEqual(self.start("sol")[1]["options"], {"serviceTier": "ultrafast"})

    def test_a_codex_model_without_ultrafast_starts_on_priority(self):
        for model in ("gpt-6.3-astra", "gpt-6.1-terra", "gpt-6-luna"):
            name = model.rsplit("-", 1)[1]
            self.t3.start.reset_mock()
            self.t3.start.return_value = t3_client.Run(f"thread-{name}", "run-1", "queued")
            self.add(name, provider="codex", model=model)
            self.assertEqual(self.start(name)[1]["options"], {"serviceTier": "priority"}, model)

    def test_plan_versus_registry_check_still_refuses_a_changed_project(self):
        self.add("fps")
        plan = self.work.plan_start("fps", "Fix it", "Fix the bug.")
        self.registry.remove("fps")
        self.add("fps", model="claude-sonnet-5-5")
        with self.assertRaises(WorkError):
            self.work.start(plan)
        self.t3.start.assert_not_called()


class Preamble(Fixture):
    def test_preamble_says_what_the_owner_asked(self):
        text = work.WORKFLOW_PREAMBLE
        for words in ("/claude-workflows", "orchestrator", "task card", "cheapest", "model", "Sol", "high effort",
                      "AGENTS.md", "CLAUDE.md", "branch", "main", "commit", "push", "gh pr create", "PR URL",
                      "production", "credential", "32 GB", "22 GB", "systemd-run --user --scope",
                      "MemoryMax=5G", "MemorySwapMax=0", "two", "worktree", "summary"):
            with self.subTest(words=words):
                self.assertIn(words, text)
        self.assertLess(len(text), 2400)
        self.assertEqual(untrusted.strip_invisible(text), text)
        self.assertTrue(text.isascii())

    def test_registered_start_begins_with_preamble_and_hashes_the_brief(self):
        self.add("fps")
        brief = "Fix the frame counter."
        thread = self.work.start(self.work.plan_start("fps", "Fix it", brief))
        args, _ = self.started()
        self.assertEqual(args[1], f"{work.WORKFLOW_PREAMBLE}\n\n{brief}")
        # The executor's recovery matches a started thread by the sha256 of its plan brief.
        self.assertEqual(thread.brief_sha256, hashlib.sha256(brief.encode()).hexdigest())
        self.assertEqual(self.ledger.get(thread.thread_id).brief_sha256, thread.brief_sha256)

    def test_full_size_brief_still_starts(self):
        self.add("fps")
        brief = "Read the report. " * 941 + "End"
        self.assertEqual(len(brief), 16000)
        self.work.start(self.work.plan_start("fps", "Fix it", brief))
        self.assertTrue(self.started()[0][1].endswith(brief))

    def test_delegations_begin_with_preamble_then_the_delegate_prompt(self):
        task = "Fix the flaky timer test."
        self.work.start_delegate(self.work.plan_delegate(task), origin="desk")
        self.assertEqual(self.started()[0][1], f"{work.WORKFLOW_PREAMBLE}\n\n{DELEGATE_PROMPT}\n\n{task}")

    def test_approval_card_shows_the_brief_without_the_preamble(self):
        self.add("fps")
        plan = self.work.plan_start("fps", "Fix it", "Fix the bug.")
        rows = {row["label"]: row["value"] for row in approval_card.build_card("work_start", {}, plan)["rows"]}
        self.assertEqual(rows["Brief"], "Fix the bug.")
        self.assertNotIn(work.WORKFLOW_PREAMBLE, json.dumps(plan))


class ProposalAndMessageStarts(unittest.TestCase):
    def setUp(self):
        self.fx = delivery_fixture.Delivery()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()

    def test_proposal_start_keeps_the_directive_first_and_adds_the_workflow(self):
        fx = self.fx
        folder = fx.register("example")
        message = proposal_message(**START)
        plan = fx.work.plan_start("example", START["title"], START["brief"])
        fx.work.start_proposal(message, plan, at=fx.clock(), notice_key=NOTICE)
        fx.t3.start.assert_called_once()
        args, kwargs = fx.t3.start.call_args
        self.assertEqual(args[0], folder)
        wire = args[1]
        # The owner-notify directive stays the first line; the workflow rules follow the proposed work.
        self.assertTrue(wire.startswith(DIRECTIVE))
        base = proposal_prompt(message, plan["brief"])
        self.assertTrue(wire.startswith(base + "\n\n"))
        self.assertIn(work.WORKFLOW_RULES, wire[len(base):])

    def test_message_threads_get_no_preamble_and_only_the_speed_tier(self):
        fx = self.fx
        fx.register("example")
        fx.work.start_message(Message("A short update", "The build passed.", "example"), at=fx.clock())
        fx.t3.start.assert_called_once()
        args, kwargs = fx.t3.start.call_args
        self.assertNotIn(work.WORKFLOW_RULES, args[1])
        self.assertNotIn("/claude-workflows", args[1])
        self.assertEqual(kwargs["options"], {"serviceTier": "ultrafast"})
        self.assertEqual((kwargs["provider"], kwargs["model"]), ("codex", "gpt-6.2-sol"))

    def test_message_threads_ignore_a_registered_effort(self):
        fx = self.fx
        folder = fx.root / "project-effort"
        folder.mkdir()
        fx.registry.add("effort", folder, provider="claudeAgent", model="claude-opus-5-5", base="main",
                        effort="max")
        fx.projects.add(str(folder))
        fx.work.start_message(Message("A short update", "The build passed.", "effort"), at=fx.clock())
        args, kwargs = fx.t3.start.call_args
        self.assertEqual(kwargs["options"], {"serviceTier": "ultrafast"})
        self.assertEqual((kwargs["provider"], kwargs["model"]), ("codex", "gpt-6.2-sol"))


class Registry_(Fixture):
    def test_old_registry_without_effort_loads(self):
        self.registry_path.parent.mkdir(mode=0o700, parents=True)
        self.registry_path.write_text(json.dumps({"v": 1, "projects": {"fps": {
            "path": str(self.folder), "provider": "claudeAgent", "model": "claude-opus-5-5",
            "base": "origin/main"}}}) + "\n")
        self.registry_path.chmod(0o600)
        project, = self.registry.list()
        self.assertEqual(project.name, "fps")
        self.assertIsNone(project.effort)
        self.work.start(self.work.plan_start("fps", "Fix it", "Fix the bug."))
        self.assertEqual(self.started()[1]["options"], HIGH)

    def test_projects_without_effort_are_written_in_the_old_shape(self):
        self.add("plain")
        self.add("tuned", self.other, effort="max")
        rows = json.loads(self.registry_path.read_text())["projects"]
        self.assertEqual(rows["plain"].keys(), OLD_PROJECT_KEYS)
        self.assertEqual(rows["tuned"].keys(), OLD_PROJECT_KEYS | {"effort"})
        self.assertEqual(rows["tuned"]["effort"], "max")
        self.assertEqual(Registry(self.registry_path).get("tuned").effort, "max")

    def test_bad_effort_is_refused(self):
        for effort in ("turbo", "", "-high", "HIGH", 5):
            with self.subTest(effort=effort), self.assertRaises(WorkError):
                self.add("bad", effort=effort)
        self.assertFalse(self.registry_path.exists())
        self.registry_path.parent.mkdir(mode=0o700, parents=True)
        self.registry_path.write_text(json.dumps({"v": 1, "projects": {"fps": {
            "path": str(self.folder), "provider": "claudeAgent", "model": "claude-opus-5-5",
            "base": None, "effort": "turbo"}}}) + "\n")
        self.registry_path.chmod(0o600)
        with self.assertRaises(WorkError) as caught:
            self.registry.list()
        self.assertEqual(str(caught.exception), "Project registry is malformed.")

    def test_cli_add_takes_effort(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(t3_client, "T3", return_value=self.t3),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            code = cli.main(["work", "add", "fps", str(self.folder), "--provider", "claudeAgent",
                             "--model", "claude-opus-5-5", "--base", "origin/main", "--effort", "xhigh", "--no-t3"])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(self.registry.get("fps").effort, "xhigh")
        with (patch.object(t3_client, "T3", return_value=self.t3),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            code = cli.main(["work", "add", "bad", str(self.other), "--provider", "claudeAgent",
                             "--model", "claude-opus-5-5", "--effort", "turbo", "--no-t3"])
        self.assertEqual(code, 1)


class Wording(unittest.TestCase):
    def test_owner_and_model_facing_text_no_longer_says_sol(self):
        self.assertEqual(work.DELEGATE_MODEL_LABEL, "Claude Opus 5.5")
        texts = {
            "card title": approval_card._TITLES["delegate"],
            "prompt paragraph": config.V3_DELEGATE_PARAGRAPH,
            "tool docstring": fastpath.delegate.__doc__ or "",
        }
        for where, text in texts.items():
            with self.subTest(where=where):
                self.assertNotIn("Sol", text)
                self.assertNotIn("GPT", text)
        card = {"title": approval_card._TITLES["delegate"],
                "rows": [{"label": "Project", "value": "fps"}]}
        for value in ("fps", work.GENERAL_WORKSPACE):
            card["rows"][0]["value"] = value
            sentence = _approval_sentence({"tool": "delegate", "card": card})
            with self.subTest(value=value):
                self.assertNotIn("Sol", sentence)
                self.assertIn("Claude", sentence)

    def test_hud_mirror_matches_the_card_title(self):
        source = (Path(config.REPO_ROOT) / "hud3/src/components/approvals/ApprovalPanel.tsx").read_text()
        self.assertIn(f'["delegate", {{ title: "{approval_card._TITLES["delegate"]}"', source)


if __name__ == "__main__":
    unittest.main()
