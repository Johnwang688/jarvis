"""Codex as the manager, against a scripted app-server: its limits, its tools, and what happens when it breaks."""

import asyncio
from dataclasses import replace
import json
import logging
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from mcp.types import Tool

from jarvis.v4 import brain, codex
from jarvis.v4.records import TaskClock
from jarvis.v4.settings import Settings

FAKE = str(Path(__file__).with_name("fake_codex.py"))
MODEL, EFFORT = "gpt-fixture", "high"
PROMPT = "PROMPT-FIXTURE: you manage the work."
START = ("start_job", {"title": "Labels", "brief": "BRIEF-FIXTURE"})
LOOK = ("list_threads", {})
OVERLOADED = {"message": "busy", "codexErrorInfo": "serverOverloaded"}


def tool(name, **fields) -> Tool:
    return Tool.model_validate({"name": name, "description": f"{name} fixture",
                                "inputSchema": {"type": "object", "properties": {}}, **fields})


TOOLS = [tool("start_job"), tool("list_threads"), tool("look", annotations={"readOnlyHint": True})]


def answer(text="ok", **fields) -> dict:
    return {"content": [{"type": "text", "text": text}], **fields}


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="v4-codex-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.play_folder, owner = self.base / "play", self.base / "owner"
        self.play_folder.mkdir()
        owner.mkdir()
        self.auth = owner / "auth.json"
        self.auth.write_text("{}")
        environ = patch.dict(os.environ, {"CODEX_HOME": str(owner), "OPENAI_API_KEY": "fake-key"})
        environ.start()
        self.addCleanup(environ.stop)
        self.settings = Settings(data_dir=self.base / "v4", link_file=self.base / "link.json",
                                 output_timeout=5.0, interrupt_timeout=1.5, action_settle_s=1.5)
        self.used, self.replies, self.events = [], {}, []
        self.managers = []

    async def asyncTearDown(self):
        for manager in self.managers:
            await manager.close()
        self.assertEqual(self.alive(), [], "a Codex process was left behind")
        self.assertEqual([path.name for path in self.settings.data_dir.glob("codex-*")], [])

    def play(self, *turns, **script):
        (self.play_folder / "script.json").write_text(json.dumps({"turns": turns, **script}))

    def manager(self, *turns, **script):
        self.play(*turns, **script)
        manager = codex.CodexManager(self.settings, model=MODEL, effort=EFFORT, prompt=PROMPT, tools=TOOLS,
                                     call=self.call, argv=[sys.executable, FAKE, str(self.play_folder)])
        self.managers.append(manager)
        return manager

    async def call(self, turn, name, arguments):
        """What Hands.call does around a tool."""
        self.used.append((name, arguments))
        turn.tool_start()
        try:
            reply = self.replies.get(name, answer())
            return await reply(turn) if callable(reply) else reply
        finally:
            turn.tool_end()

    def turn(self, **fields):
        return brain.Turn(TaskClock(model=MODEL), lambda kind, **event: self.events.append((kind, event)),
                          self.settings, **fields)

    async def ask(self, manager, text="Do the work.", turn=None):
        return await asyncio.wait_for(manager.run(turn or self.turn(), text), 20)

    def log(self) -> list[dict]:
        path = self.play_folder / "log.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def got(self, method) -> list[dict]:
        return [row["got"]["params"] for row in self.log() if row.get("got", {}).get("method") == method]

    def replied(self) -> list[dict]:
        """Our answers to what the fake asked."""
        return [row["got"] for row in self.log() if "got" in row and "method" not in row["got"]]

    def asked(self) -> list[str]:
        return [row["input"][0]["text"] for row in self.got("turn/start")]

    def alive(self) -> list[int]:
        return [pid for pid in {row["pid"] for row in self.log()} if Path(f"/proc/{pid}").exists()]

    def words(self) -> str:
        return "".join(event["text"] for kind, event in self.events if kind == "text")

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.events]

    async def until(self, check, what, timeout=10):
        deadline = time.monotonic() + timeout
        while not (value := check()):
            if time.monotonic() > deadline:
                self.fail(f"timed out waiting for {what}")
            await asyncio.sleep(0.01)
        return value

    async def hanging(self):
        await self.until(lambda: any(row.get("hanging") for row in self.log()), "the turn to hang")


class Boundary(Case):
    async def test_every_limit_is_asked_for_and_nothing_of_the_owner_goes_in(self):
        manager = self.manager()
        self.assertIsNone(await manager.start())
        hello = self.got("initialize")[-1]
        self.assertIs(hello["capabilities"]["experimentalApi"], True)
        asked = self.got("thread/start")[0]
        wanted = {"sandbox": "read-only", "approvalPolicy": "never", "ephemeral": True, "environments": [],
                  "isolatedDynamicTools": True, "allowProviderModelFallback": False, "model": MODEL,
                  "developerInstructions": ""}
        self.assertEqual({key: asked[key] for key in wanted}, wanted)
        self.assertTrue(asked["baseInstructions"].startswith(PROMPT))
        self.assertEqual([row["name"] for row in asked["dynamicTools"]], ["start_job", "list_threads", "look"])
        self.assertEqual(asked["dynamicTools"][0]["inputSchema"], {"type": "object", "properties": {}})
        seen = next(row for row in self.log() if "files" in row)
        self.assertEqual(seen["files"], [])
        self.assertLessEqual(set(seen["env"]), {"HOME", "CODEX_HOME", "PATH", "LANG", "TMPDIR", "LC_CTYPE", "PWD"})
        self.assertTrue(Path(seen["cwd"]).is_relative_to(self.settings.data_dir.resolve()))
        self.assertTrue(Path(seen["home"]).is_relative_to(self.settings.data_dir.resolve()))
        self.assertEqual(self.auth.read_text(), "{}")

    async def test_a_limit_that_is_not_confirmed_means_no_manager(self):
        cases = {
            "wider sandbox": {"thread": {"sandbox": {"type": "workspaceWrite"}}},
            "network": {"thread": {"sandbox": {"networkAccess": True}}},
            "no sandbox": {"thread": {"sandbox": None}},
            "asks for approval": {"thread": {"approvalPolicy": "on-request"}},
            "its own tools": {"thread": {"isolatedDynamicTools": False}},
            "project docs": {"thread": {"instructionSources": ["/fixture/AGENTS.md"]}},
            "an environment": {"thread": {"thread": {"environments": [{"environmentId": "local"}]}}},
            "kept on disk": {"thread": {"thread": {"ephemeral": False}}},
            "another folder": {"thread": {"cwd": "/fixture"}},
            "MCP server": {"config": {"mcp_servers": {"fixture": {}}}},
            "web search": {"config": {"web_search": "live"}},
            "shell": {"config": {"features": {"shell_tool": True}}},
            "a feature that isn't mentioned": {"config": {"features": {"hooks": None}}},
            "agents": {"config": {"agents": {"enabled": True}}},
            "sandbox setting": {"config": {"sandbox_mode": "danger-full-access"}},
        }
        for name, script in cases.items():
            with self.subTest(name):
                manager = self.manager([["say", "I ran anyway."]], **script)
                self.assertEqual(await manager.start(), codex.MESSAGES["limits"])
                result = await self.ask(manager)
                self.assertEqual((result.outcome, result.message), ("failed", codex.MESSAGES["limits"]))
        self.assertEqual(self.got("turn/start"), [])

    async def test_another_model_or_a_paid_key_is_refused(self):
        for script, reason in (({"thread": {"model": "gpt-other"}}, "model_missing"),
                               ({"thread": {"reasoningEffort": "low"}}, "model_missing"),
                               ({"account": {"type": "apiKey"}}, "not_signed_in"), ({"auth": None}, "not_signed_in"),
                               ({"refuse": ["thread/start"]}, "connect_failed")):
            with self.subTest(reason, script=script):
                self.assertEqual(await self.manager(**script).start(), codex.MESSAGES[reason])

    async def test_missing_sign_in_or_command_is_said_plainly(self):
        self.auth.unlink()
        self.assertEqual(await self.manager().start(), codex.MESSAGES["not_signed_in"])
        manager = self.manager()
        manager.argv = None
        with patch.object(codex.codex_cli, "resolve", return_value=(None, "/fixture/secret/path")):
            self.assertEqual(await manager.start(), codex.MESSAGES["cli_missing"])
        manager.argv = ["/nonexistent/codex"]
        self.assertEqual(await manager.start(), codex.MESSAGES["connect_failed"])

    async def test_a_silent_start_ends(self):
        self.settings = replace(self.settings, connect_timeout=0.5)
        self.assertEqual(await self.manager(mute=["thread/start"]).start(), codex.MESSAGES["connect_timeout"])

    async def test_other_requests_are_refused_and_the_turn_goes_on(self):
        job = {"tool": "start_job", "arguments": {}}
        manager = self.manager([
            ["ask", "item/commandExecution/requestApproval", {"command": "true"}],
            ["ask", "item/permissions/requestApproval", {}], ["ask", "made/up", {}],
            ["ask", "item/tool/call", {"threadId": "thread-other", "callId": "a", **job}],
            ["ask", "item/tool/call", {"turnId": "turn-old", "callId": "b", **job}],
            ["call", ["shell", {}], ["start_job", {}, {"namespace": "other"}], ["start_job", "text"]],
            ["say", "Done."]])
        result = await self.ask(manager)
        self.assertEqual((result.outcome, result.text), ("done", "Done."))
        self.assertEqual(self.used, [])
        replies = self.replied()
        self.assertEqual(len(replies), 8)
        self.assertTrue(all("error" in row for row in replies[:5]), replies)
        self.assertTrue(all(row["result"]["success"] is False for row in replies[5:]), replies)

    async def test_a_tool_of_its_own_ends_the_session(self):
        for kind in ("commandExecution", "fileChange", "mcpToolCall", "webSearch", "somethingNew"):
            with self.subTest(kind):
                manager = self.manager(*[[["item", kind], ["say", "I ran anyway."]]] * 20)
                result = await self.ask(manager)
                self.assertEqual((result.outcome, result.message), ("failed", codex.MESSAGES["foreign_tool"]))
        self.assertEqual(len(self.got("turn/start")), 5, "it was tried again")

    async def test_another_model_does_not_answer_for_the_chosen_one(self):
        result = await self.ask(self.manager([["note", "model/rerouted", {"toModel": "gpt-other"}], ["say", "Hi."]]))
        self.assertEqual(result.reason, "model_missing")


class Talking(Case):
    async def test_the_words_stream_and_the_last_message_is_the_answer(self):
        manager = self.manager([["early"], ["say", "Let me look."], ["think"], ["say", "Two jobs run."]],
                               [["say", "Still two."]])
        self.assertIsNone(await manager.start())
        first = self.turn()
        result = await self.ask(manager, "What runs?", first)
        self.assertEqual((result.outcome, result.text, result.message), ("done", "Two jobs run.", ""))
        self.assertEqual(self.words(), "Let me look.\nTwo jobs run.")
        self.assertIsNone(first.on_note)
        self.assertEqual((await self.ask(manager, "And now?")).text, "Still two.")
        self.assertEqual(self.asked(), ["What runs?", "And now?"])
        self.assertEqual(len(self.got("thread/start")), 1, "the session wasn't kept")

    async def test_the_recap_goes_in_front_of_a_new_session_once(self):
        manager = self.manager([["say", "One."]], [["say", "Two."]], [["die"]], [["say", "Three."]])
        manager.recap("RECAP-FIXTURE")
        await self.ask(manager, "First.")
        await self.ask(manager, "Second.")
        self.assertEqual((await self.ask(manager, "Third.")).text, "Three.")
        first, second, third, again = self.asked()
        self.assertTrue(first.startswith("RECAP-FIXTURE") and first.endswith("First."), first)
        self.assertEqual((second, third), ("Second.", "Third."))
        self.assertNotIn("RECAP-FIXTURE", again)
        self.assertIn("Owner: Second.\nJarvis: Two.", again)
        self.assertTrue(again.endswith("Third."))

    async def test_tokens_and_steps_are_counted_once(self):
        manager = self.manager([["think"], ["call", LOOK], ["usage", 100, 40, 10],
                                ["say", "Hi."], ["usage", 200, 150, 5]],
                               [["say", "Hi."], ["usage", 10, 0, 1]])
        first, second = self.turn(), self.turn()
        await self.ask(manager, turn=first)
        await self.ask(manager, turn=second)
        record = first.clock.finish(kind="thread", outcome="done")
        self.assertEqual([record[key] for key in ("inputTokens", "cachedTokens", "outputTokens", "modelSteps")],
                         [110, 190, 15, 2])
        self.assertIn("modelFirstMs", record)
        self.assertEqual((second.clock.tokens["inputTokens"], second.clock.model_steps), (10, 1))

    async def test_the_limits_of_the_request_hold(self):
        self.settings = replace(self.settings, max_steps=1)
        result = await self.ask(self.manager([["usage", 1, 0, 1], ["usage", 1, 0, 1], ["hang"]]))
        self.assertEqual((result.outcome, result.reason), ("timeout", "step_limit"))
        (self.play_folder / "taken").unlink()
        turn = self.turn()
        asyncio.get_running_loop().call_later(0.5, turn.end, "time_limit")
        result = await self.ask(self.manager([["hang"]]), turn=turn)
        self.assertEqual((result.outcome, result.message), ("timeout", codex.MESSAGES["time_limit"]))

    async def test_nothing_said_reaches_the_logs_or_an_error(self):
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage() + str(record.exc_info or ""))
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(lambda: (root.removeHandler(handler), root.setLevel(level)))

        async def broken(_turn):
            raise RuntimeError("SECRET-FIXTURE")
        self.replies["list_threads"] = broken
        manager = self.manager([["call", LOOK], ["fail", {"message": "SECRET-FIXTURE in the server's words"}]],
                               [["call", LOOK], ["fail", {"message": "SECRET-FIXTURE in the server's words"}]])
        result = await self.ask(manager, "SECRET-FIXTURE asked")
        self.assertEqual(result.reason, "process_failed")
        self.assertNotIn("SECRET-FIXTURE", repr(result) + result.message + repr(self.replied()))
        self.assertFalse([line for line in records if "FIXTURE" in line])


class Tools(Case):
    async def test_calls_that_come_together_run_one_after_another(self):
        running, most, order = 0, 0, []

        async def slow(_turn):
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.05)
            running -= 1
            order.append(len(self.used))
            return answer(f"answer {len(order)}")
        self.replies = {"start_job": slow, "list_threads": slow}
        result = await self.ask(self.manager([["call", START, LOOK, START], ["say", "Done."]]))
        self.assertEqual(result.text, "Done.")
        self.assertEqual([name for name, _ in self.used], ["start_job", "list_threads", "start_job"])
        self.assertEqual((most, order), (1, [1, 2, 3]))
        self.assertEqual([(row["id"].rsplit("-", 1)[1], row["result"]) for row in self.replied()],
                         [(str(n), {"contentItems": [{"type": "inputText", "text": f"answer {n}"}], "success": True})
                          for n in (1, 2, 3)])

    async def test_results_go_back_as_text(self):
        long = "x" * (codex.RESULT_CHARS + 10)
        self.replies = {
            "start_job": {"content": [{"type": "image", "data": "aGk=", "mimeType": "image/png"},
                                      {"type": "text", "text": "No."},
                                      {"type": "text", "text": "The owner adds: hurry."}],
                          "isError": True},
            "list_threads": {"content": [{"type": "text", "text": long},
                                         {"type": "text", "text": "The owner's note."}]},
            "look": {"content": []}}
        await self.ask(self.manager([["call", START, LOOK, ["look", None]], ["say", "Done."]]))
        first, second, third = (row["result"] for row in self.replied())
        self.assertEqual(first, {"success": False, "contentItems": [
            {"type": "inputText", "text": "No."}, {"type": "inputText", "text": "The owner adds: hurry."}]})
        self.assertLess(len(second["contentItems"][0]["text"]), codex.RESULT_CHARS)
        self.assertEqual(second["contentItems"][1]["text"], "The owner's note.")
        self.assertEqual((third["success"], third["contentItems"][0]["text"]), (True, codex.EMPTY))
        self.assertEqual(self.used[2], ("look", {}))

    async def test_the_same_call_twice_runs_once(self):
        same = {"callId": "same"}
        await self.ask(self.manager([["call", [*START, same], [*START, same]], ["say", "Done."]]))
        self.assertEqual(len(self.used), 1)
        self.assertEqual(sorted(row["result"]["success"] for row in self.replied()), [False, True])

    async def test_a_failed_step_does_not_block_the_next_one(self):
        skipped = []

        async def fails(turn):
            skipped.append(turn.skip)
            turn.skip = True        # what Hands does when a call fails
            return answer("No.", isError=True)
        self.replies = {"start_job": fails}
        await self.ask(self.manager([["call", START, START], ["usage", 1, 0, 1], ["call", START], ["say", "Done."]]))
        self.assertEqual(skipped, [False, True, False])
        skipped.clear()
        self.replies = {"list_threads": fails}
        (self.play_folder / "taken").unlink()
        await self.ask(self.manager([["call", LOOK], ["die"]], [["call", LOOK], ["say", "Done."]]))
        self.assertEqual(skipped, [False, False])


class Breaking(Case):
    async def test_a_death_before_any_change_is_tried_again_once(self):
        for steps in ([["words", "Half a"], ["die"]], [["call", LOOK], ["die"]], [["call", ["look", {}]], ["die"]],
                      [["fail", {"message": "?"}]],
                      [["say", "Half."], ["fail", {"message": "?", "codexErrorInfo": "other"}]]):
            with self.subTest(steps):
                self.events.clear()
                (self.play_folder / "taken").unlink(missing_ok=True)
                result = await self.ask(self.manager(steps, [["say", "Done."]]))
                self.assertEqual((result.outcome, result.text), ("done", "Done."))
                self.assertEqual("restart" in self.kinds(), steps[0][0] in ("words", "say"))
                self.assertEqual(self.kinds().count("started"), 1)

    async def test_a_death_after_a_change_is_not_tried_again(self):
        result = await self.ask(self.manager([["call", START], ["die"]], [["say", "I did it again."]]))
        self.assertEqual((result.outcome, result.message), ("failed", codex.MESSAGES["changed"]))
        self.assertEqual(self.used, [START])
        self.assertEqual(len(self.got("turn/start")), 1)

    async def test_a_death_while_a_change_runs_is_not_tried_again(self):
        async def slow(_turn):
            (pid,) = self.alive()
            os.kill(pid, 9)
            await asyncio.sleep(0.3)
            return answer()
        self.replies = {"start_job": slow}
        result = await self.ask(self.manager([["call", START, LOOK], ["hang"]], [["say", "I did it again."]]))
        self.assertEqual(result.reason, "changed")
        self.assertEqual(self.used, [START], "the call behind it still ran")

    async def test_two_deaths_are_a_failure_and_the_next_request_starts_fresh(self):
        manager = self.manager([["die"]], [["die"]], [["say", "Back."]])
        result = await self.ask(manager)
        self.assertEqual((result.outcome, result.message), ("failed", codex.MESSAGES["process_failed"]))
        self.assertEqual((await self.ask(manager)).text, "Back.")

    async def test_a_session_that_died_between_requests_is_not_a_try(self):
        manager = self.manager([["say", "One."]], [["die"]], [["say", "Two."]])
        await self.ask(manager)
        (pid,) = self.alive()
        os.kill(pid, 9)
        self.assertEqual((await self.ask(manager)).text, "Two.")

    async def test_limits_and_missing_models_are_not_tried_again(self):
        for error, reason, kept in (
                ({"message": "?", "codexErrorInfo": "usageLimitExceeded"}, "usage_limit", True),
                ({"message": "You've hit your usage limit."}, "usage_limit", True),
                (OVERLOADED, "overloaded", True),
                ({"message": "?", "codexErrorInfo": "modelNotFound"}, "model_missing", False),
                ({"message": "The 'gpt-fixture' model is not supported here."}, "model_missing", False),
                ({"message": "?", "codexErrorInfo": "unauthorized"}, "not_signed_in", False),
                ({"message": "?", "codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": 401}}},
                 "not_signed_in", False)):
            with self.subTest(error):
                (self.play_folder / "taken").unlink(missing_ok=True)
                (self.play_folder / "log.jsonl").unlink(missing_ok=True)
                manager = self.manager([["fail", error]], [["say", "Back."]])
                result = await self.ask(manager)
                self.assertEqual((result.outcome, result.message), ("failed", codex.MESSAGES[reason]))
                self.assertEqual(len(self.got("turn/start")), 1)
                self.assertEqual((await self.ask(manager)).text, "Back.")
                self.assertEqual(len(self.got("thread/start")), 1 if kept else 2)
                await manager.close()

    async def test_silence_ends_the_session_but_not_while_a_tool_runs(self):
        self.settings = replace(self.settings, output_timeout=0.4)

        async def slow(_turn):
            await asyncio.sleep(0.9)
            return answer()
        self.replies = {"list_threads": slow}
        result = await self.ask(self.manager([["call", LOOK], ["say", "Done."]], [["say", "Too soon."]]))
        self.assertEqual(result.text, "Done.")
        (self.play_folder / "taken").unlink()
        result = await self.ask(self.manager([["think"], ["deaf"]], [["say", "Back."]]))
        self.assertEqual(result.text, "Back.")

    async def test_signs_of_life_move_the_silence_limit(self):
        self.settings = replace(self.settings, output_timeout=1.0)
        steps = [["think"], ["pause", 0.6]] * 3
        manager = self.manager([*steps, ["say", "Done."]], [["say", "Too soon."]])
        self.assertEqual((await self.ask(manager)).text, "Done.")

    async def test_a_sign_in_that_ran_out_is_renewed_in_the_turn(self):
        renew = ["ask", "account/chatgptAuthTokens/refresh", {"reason": "unauthorized"}, "bare"]
        manager = self.manager([renew, ["say", "Done."]])
        self.assertEqual((await self.ask(manager)).text, "Done.")
        self.assertEqual([row["refreshToken"] for row in self.got("getAuthStatus")], [False, False, True])
        lent = self.got("account/login/start")[0]["accessToken"]
        self.assertNotEqual(self.replied()[0]["result"]["accessToken"], lent)
        (self.play_folder / "taken").unlink()
        result = await self.ask(self.manager([renew], [["say", "Too late."]], lapsed=True))
        self.assertEqual((result.outcome, result.message), ("failed", codex.MESSAGES["not_signed_in"]))


class Stopping(Case):
    async def stop_when(self, manager, ready, turn=None):
        turn = turn or self.turn()
        task = asyncio.create_task(manager.run(turn, "Do the work."))
        await ready()
        began = time.monotonic()
        turn.end("stopped")
        result = await asyncio.wait_for(task, 10)
        self.assertEqual((result.outcome, result.message), ("stopped", codex.MESSAGES["stopped"]))
        return time.monotonic() - began

    async def test_an_interrupt_ends_the_turn_and_keeps_the_session(self):
        manager = self.manager([["words", "I will"], ["hang"]], [["say", "Next."]])
        self.assertLess(await self.stop_when(manager, self.hanging), 1.0)
        self.assertEqual(len(self.got("turn/interrupt")), 1)
        self.assertEqual((await self.ask(manager)).text, "Next.")
        self.assertEqual(len(self.got("thread/start")), 1)

    async def test_an_ignored_interrupt_ends_in_time_and_the_process_is_replaced(self):
        manager = self.manager([["deaf"]], [["say", "Next."]], stubborn=True)
        self.assertLess(await self.stop_when(manager, self.hanging), self.settings.interrupt_timeout + 1.0)
        await self.until(lambda: not self.alive(), "the old process to end")
        self.assertEqual((await self.ask(manager)).text, "Next.")
        self.assertEqual(len(self.got("thread/start")), 2)

    async def test_a_stop_while_a_tool_hangs_ends_in_time(self):
        over = asyncio.Event()

        async def hangs(_turn):
            try:
                await asyncio.Event().wait()
            finally:
                over.set()
        self.replies = {"start_job": hangs}
        manager = self.manager([["call", START, LOOK], ["say", "Done."]])

        async def called():
            await self.until(lambda: self.used, "the call")
        self.assertLess(await self.stop_when(manager, called), self.settings.interrupt_timeout + 1.0)
        self.assertTrue(over.is_set())
        self.assertEqual(self.used, [START])

    async def test_a_stop_before_the_session_is_ready_does_not_start_the_turn(self):
        manager = self.manager([["say", "Next."]])

        async def connecting():
            await self.until(lambda: manager._peer, "a session")
        await self.stop_when(manager, connecting)
        self.assertEqual(self.got("turn/start"), [])
        self.assertEqual((await self.ask(manager)).text, "Next.")
        self.assertEqual(len(self.got("thread/start")), 1)

    async def test_a_stop_before_codex_names_the_turn(self):
        manager = self.manager(mute=["turn/start"])

        async def sent():
            await self.until(lambda: self.got("turn/start"), "the request")
        self.assertLess(await self.stop_when(manager, sent), self.settings.interrupt_timeout + 1.0)

    async def test_close_during_a_turn(self):
        manager = self.manager([["call", LOOK], ["deaf"]], stubborn=True)
        task = asyncio.create_task(manager.run(self.turn(), "Do the work."))
        await self.hanging()
        await asyncio.wait_for(manager.close(), 5)
        self.assertEqual(self.alive(), [])
        self.assertEqual((await task).outcome, "stopped")
        self.assertEqual((await self.ask(manager)).outcome, "stopped")
        self.assertEqual(await manager.start(), codex.MESSAGES["stopped"])
        self.assertEqual(len(self.got("turn/start")), 1)

    async def test_close_during_a_start_and_twice(self):
        manager = self.manager(mute=["thread/start"])
        task = asyncio.create_task(manager.start())
        await self.until(lambda: self.got("thread/start"), "the start")
        await asyncio.wait_for(asyncio.gather(manager.close(), manager.close()), 5)
        self.assertEqual(self.alive(), [])
        self.assertEqual(await task, codex.MESSAGES["stopped"])

    async def test_start_and_run_together_share_one_session(self):
        manager = self.manager([["say", "One."]], [["say", "Two."]])
        why, *results = await asyncio.gather(manager.start(), self.ask(manager), self.ask(manager))
        self.assertIsNone(why)
        self.assertEqual([result.text for result in results], ["One.", "Two."])
        self.assertEqual(len(self.got("thread/start")), 1)

    async def test_a_cancelled_run_leaves_no_turn_running(self):
        manager = self.manager([["hang"]], [["say", "Next."]])
        task = asyncio.create_task(manager.run(self.turn(), "Do the work."))
        await self.hanging()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self.until(lambda: not self.alive(), "the process to end")
        self.assertEqual((await self.ask(manager)).text, "Next.")


class Steering(Case):
    async def steered(self, *turns):
        manager, turn = self.manager(*turns), self.turn()
        self.assertIsNone(turn.on_note)
        task = asyncio.create_task(manager.run(turn, "Do the work."))
        await self.until(lambda: turn.on_note, "a turn to steer")
        self.assertIs(turn.note("And the titles."), True)
        return await asyncio.wait_for(task, 10), turn

    async def test_words_reach_the_running_turn(self):
        result, turn = await self.steered([["steer"], ["say", "Both done."]])
        self.assertEqual((result.text, turn.notes, turn.on_note), ("Both done.", [], None))
        sent = self.got("turn/steer")[0]
        self.assertEqual(sent["expectedTurnId"], "turn-1")
        self.assertEqual(sent["input"], [{"type": "text", "text": "And the titles."}])

    async def test_refused_words_go_back_to_the_office(self):
        result, turn = await self.steered([["no_steer"], ["say", "Done."]])
        self.assertEqual((result.text, turn.notes), ("Done.", ["And the titles."]))

    async def test_words_sent_as_the_turn_ends_are_not_lost(self):
        manager, turn = self.manager([["say", "Done."]]), self.turn()

        def emit(kind, **event):
            if kind == "text" and turn.on_note and not sent:
                sent.append(turn.note("And the titles."))
        sent, turn.emit = [], emit
        self.assertEqual((await self.ask(manager, turn=turn)).text, "Done.")
        self.assertEqual((sent, turn.notes), ([True], ["And the titles."]))

    async def test_a_new_session_hears_them_again(self):
        result, turn = await self.steered([["steer"], ["die"]], [["say", "Both done."]])
        self.assertEqual((result.text, turn.notes), ("Both done.", []))
        self.assertTrue(self.asked()[1].endswith(f"Do the work.\n\n{codex.ADDED}And the titles."), self.asked()[1])

    async def test_words_added_before_codex_is_ready_go_with_the_request(self):
        manager, turn = self.manager([["say", "Both done."]]), self.turn()
        task = asyncio.create_task(manager.run(turn, "Do the work."))
        await self.until(lambda: manager._peer, "a session")
        self.assertIs(turn.note("And the titles."), True)
        await asyncio.wait_for(task, 10)
        self.assertEqual((self.asked(), turn.notes), ([f"Do the work.\n\n{codex.ADDED}And the titles."], []))

    async def test_words_that_come_too_late_are_a_follow_up_of_the_same_request(self):
        manager, turn = self.manager([["no_steer"], ["say", "Done."]], [["say", "Both done."]]), self.turn(ask="Work.")
        task = asyncio.create_task(brain.answer(manager.run, turn, "Do the work."))
        await self.until(lambda: turn.on_note, "a turn to steer")
        turn.note("And the titles.")
        self.assertEqual((await asyncio.wait_for(task, 10)).text, "Both done.")
        self.assertIn("And the titles.", self.asked()[1])
        self.assertEqual(self.kinds().count("started"), 1)
        self.assertIn(turn.mark, self.got("thread/start")[0]["baseInstructions"])
        self.assertTrue(turn.mark)

    async def test_a_stopped_turn_takes_no_words(self):
        manager, turn = self.manager([["deaf"]]), self.turn()
        task = asyncio.create_task(manager.run(turn, "Do the work."))
        await self.until(lambda: turn.on_note, "a turn to steer")
        turn.end("stopped")
        self.assertIs(turn.note("And the titles."), False)
        await task


if __name__ == "__main__":
    unittest.main()
