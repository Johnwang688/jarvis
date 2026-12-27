"""The small rules the socket tests don't reach: speed defaults, labels, the recap and the thread watch."""

import asyncio
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from fake_claude import FakeClaude, result
from fake_connector import TOOLS, text
from jarvis.v4 import records
from jarvis.v4.brain import Brain, Turn, _why
from jarvis.v4.connector import ConnectorError
from jarvis.v4.hands import Hands, kind_of
from jarvis.v4.settings import Settings
from jarvis.v4.threads import Watcher

SETTINGS = Settings(data_dir=Path("/nonexistent"), link_file=Path("/nonexistent"), settle_ms=111,
                    wait_s=1, wait_retry_s=0.01)
THREAD = {"id": "t-1", "title": "Work", "link": None, "at": "2030-01-08T10:00:00.000Z"}


def change(reason, status="completed"):
    return text({"timedOut": False, "checkedAt": "2030-01-08T10:00:05.000Z", "changed": [{
        "threadId": "t-1", "reason": reason, "status": status, "title": "Work", "link": None,
        "lastAssistantMessage": "x"}]})


class Rules(unittest.TestCase):
    def test_what_a_request_was_comes_from_the_tools_that_ran(self):
        self.assertEqual(kind_of([]), "chat")
        self.assertEqual(kind_of([("list_projects", True)]), "chat")
        self.assertEqual(kind_of([("click", True), ("dictate", True)]), "dictation")
        self.assertEqual(kind_of([("click", True), ("start_thread", True)]), "thread")
        self.assertEqual(kind_of([("start_thread", False)]), "chat")
        self.assertEqual(kind_of([("start_thread", False), ("screenshot", True)]), "computer")

    def test_speed_defaults_only_where_a_picture_comes_back(self):
        hands = Hands(None, SETTINGS, TOOLS)
        self.assertEqual(hands._speedy("screenshot", {}), {"fastShot": True})
        region = {"x": 0, "y": 0, "width": 9, "height": 9}
        self.assertEqual(hands._speedy("screenshot", {"region": region}), {"region": region})
        self.assertEqual(hands._speedy("click", {"x": 1, "y": 2}), {"x": 1, "y": 2, "settleMs": 111, "fastShot": True})
        self.assertEqual(hands._speedy("click", {"x": 1, "y": 2, "screenshot": False}),
                         {"x": 1, "y": 2, "screenshot": False})
        self.assertEqual(hands._speedy("wait", {"seconds": 1}), {"seconds": 1})

    def test_the_model_sees_no_hidden_tool_and_no_quiz_field(self):
        hands = Hands(None, SETTINGS, TOOLS)
        self.assertFalse(set(hands.names) & {"await_approval", "wait_for_threads", "get_logs"})
        self.assertIn("dictate", hands.names)
        self.assertTrue(hands.has_pc)
        self.assertFalse(Hands(None, SETTINGS, [t for t in TOOLS if t["name"] == "start_thread"]).has_pc)
        for tool in hands.tools.values():
            self.assertNotIn("quiz", json.dumps(tool.model_dump(mode="json")))

    def test_failures_are_told_apart(self):
        self.assertEqual(_why("Not logged in · Please run /login"), "not_signed_in")
        self.assertEqual(_why("", 401), "not_signed_in")
        self.assertEqual(_why("Claude usage limit reached"), "usage_limit")
        self.assertEqual(_why("", 429), "usage_limit")
        self.assertEqual(_why("boom"), "process_failed")

    def test_the_recap_is_short_and_says_what_already_ran(self):
        brain = Brain(replace(SETTINGS, recap_chars=10, recap_turns=2))
        for number in range(3):
            brain.remember(f"ask {number} " + "x" * 50, f"answer {number} " + "y" * 50)
        session = SimpleNamespace(fresh=True)
        turn = SimpleNamespace(ran=[("click", True), ("type_text", False), ("scroll", None)], report=False)
        message = brain._message(session, turn, "now this")
        self.assertNotIn("ask 0", message)
        self.assertNotIn("x" * 11, message)
        self.assertIn("click (ok), type_text (failed), scroll (may have run)", message)
        self.assertTrue(message.endswith("now this"))
        self.assertEqual(brain._message(session, turn, "again"), "again")      # only the first message


def frame(kind, **fields):
    return {"type": kind, **fields}


class Steps(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.sent = []
        self.clock = records.TaskClock(model="m", clock=lambda: self.now)
        self.turn = Turn(self.clock, lambda event, **fields: self.sent.append((event, fields)), SETTINGS)
        self.session = SimpleNamespace(context=0)
        self.brain = Brain(SETTINGS)

    def feed(self, at, *events):
        self.now = at
        for event in events:
            self.brain._frame(self.session, self.turn, event)

    def test_a_step_is_timed_from_its_own_start_even_if_a_tool_finishes_inside_it(self):
        self.feed(1, frame("message_start", message={"usage": {"input_tokens": 1}}))
        self.now = 2
        self.turn.tool_start()      # the tool call came early in the step: it finishes before the step is over
        self.turn.tool_end()
        self.feed(5, frame("message_stop"))
        self.feed(6, frame("message_start", message={"usage": {}}))     # the next step began at the last result, t=2
        self.feed(9, frame("message_stop"))
        record = self.clock.finish(kind="chat", outcome="done", at=10)
        self.assertEqual((record["modelSteps"], record["modelMs"]), (2, 12000))     # 0 to 5, then 2 to 9, summed

    def test_words_of_different_steps_do_not_run_together(self):
        def words(text):
            return frame("content_block_delta", delta={"type": "text_delta", "text": text})

        self.feed(1, frame("message_start", message={}), words("117 is second."), words(" More."), frame("message_stop"))
        self.feed(2, frame("message_start", message={}), words("264 is first."))
        self.assertEqual([fields["text"] for _, fields in self.sent], ["117 is second.", " More.", "\n", "264 is first."])


class Calls(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.turn = Turn(records.TaskClock(model="m"), lambda *_args, **_fields: True, SETTINGS)

    async def test_calls_sent_together_run_one_after_another(self):
        running = most = 0

        async def call(*_args, **_kw):
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.02)
            running -= 1
            return text({"status": "done"})

        hands = Hands(SimpleNamespace(call=call), SETTINGS, TOOLS)
        await asyncio.gather(*(hands._run(self.turn, "click", {"x": 1, "y": 2}) for _ in range(3)))
        self.assertEqual(most, 1)

    async def test_a_call_that_may_have_run_says_so_and_a_refused_one_says_it_did_not(self):
        for ran, said, ok in ((None, "may have run", None), (False, "didn't run", False)):
            async def call(*_args, ran=ran, **_kw):
                raise ConnectorError("unreachable", "The connection broke.", ran=ran)

            with self.subTest(ran=ran):
                turn = Turn(records.TaskClock(model="m"), lambda *_args, **_fields: True, SETTINGS)
                answer = await Hands(SimpleNamespace(call=call), SETTINGS, TOOLS)._run(turn, "click", {"x": 1, "y": 2})
                message = answer["content"][0]["text"]
                self.assertTrue(answer["isError"])
                self.assertIn(said, message)
                self.assertNotIn("didn't run" if ran is None else "may have run", message)
                self.assertEqual(turn.ran, [("click", ok)])


class Sessions(unittest.IsolatedAsyncioTestCase):
    async def test_a_session_that_ignores_an_interrupt_is_replaced(self):
        async def stuck(_client, _text):
            await asyncio.sleep(60)
            yield result("")

        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = replace(SETTINGS, data_dir=Path(folder.name), interrupt_timeout=0.1)
        claude = FakeClaude(stuck)
        brain = Brain(settings, claude)
        await brain.start("claude", {}, Hands(None, settings, []), "")
        self.addAsyncCleanup(brain.close)
        turn = Turn(records.TaskClock(model="m"), lambda *_args, **_fields: True, settings)
        run = asyncio.create_task(brain.run(turn, "hello"))
        while not claude.queries:
            await asyncio.sleep(0.01)
        turn.end("stopped")
        self.assertEqual((await asyncio.wait_for(run, 3)).outcome, "stopped")
        await asyncio.gather(*brain._retiring)
        self.assertTrue(claude.clients[0].disconnected)
        self.assertIsNot(brain.active, claude.clients[0])


class Watching(unittest.IsolatedAsyncioTestCase):
    def watcher(self, answers, **overrides):
        self.calls, self.reports, self.finished, self.ended = [], [], [], []

        async def call(name, arguments, **_kw):
            self.calls.append(arguments)
            answer = answers[min(len(self.calls), len(answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return await answer() if callable(answer) else answer

        watcher = Watcher(SimpleNamespace(call=call), replace(SETTINGS, **overrides),
                          report=lambda _watch, item: self.reports.append(item),
                          ended=self.ended.append, record=self.finished.append)
        self.task = asyncio.create_task(watcher.run())
        self.addAsyncCleanup(self._stop)
        return watcher

    async def _stop(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def until(self, check):
        async with asyncio.timeout(5):
            while not check():
                await asyncio.sleep(0.01)

    async def test_a_thread_that_stays_unreadable_ends_failed(self):
        watcher = self.watcher([change("unreadable")])
        watcher.add(records.TaskClock(model="m"), object(), [THREAD])
        await self.until(lambda: self.finished)
        self.assertEqual(self.finished[0]["outcome"], "failed")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[0]["since"], THREAD["at"])
        self.assertEqual(self.calls[1]["since"], "2030-01-08T10:00:05.000Z")

    async def test_one_unreadable_read_is_forgiven(self):
        quiet = text({"timedOut": True, "changed": [], "checkedAt": "2030-01-08T10:00:06.000Z"})
        watcher = self.watcher([change("unreadable"), quiet, change("unreadable"), quiet, change("finished")])
        watcher.add(records.TaskClock(model="m"), object(), [THREAD])
        await self.until(lambda: self.finished)
        self.assertEqual(self.finished[0]["outcome"], "done")

    async def test_a_connector_that_is_down_is_waited_out(self):
        watcher = self.watcher([ConnectorError("unreachable", "down", ran=False), change("failed", "failed")])
        watcher.add(records.TaskClock(model="m"), object(), [THREAD])
        await self.until(lambda: self.finished)
        self.assertEqual(self.finished[0]["outcome"], "failed")

    async def test_the_record_waits_for_the_last_of_two_threads(self):
        def finished(thread):
            return text({"timedOut": False, "checkedAt": "2030-01-08T10:00:05.000Z", "changed": [{
                "threadId": thread, "reason": "finished", "status": "completed", "title": "Work", "link": None,
                "lastAssistantMessage": "x"}]})

        second = asyncio.Event()

        async def later():
            await second.wait()
            return finished("t-2")

        watcher = self.watcher([finished("t-1"), later])
        watcher.add(records.TaskClock(model="m"), object(), [THREAD, {**THREAD, "id": "t-2"}])
        await self.until(lambda: len(self.calls) >= 2)
        self.assertEqual(self.finished, [])
        second.set()
        await self.until(lambda: self.finished)
        self.assertEqual([record["outcome"] for record in self.finished], ["done"])

    async def test_a_status_change_to_an_end_ends_the_thread_and_another_status_is_ignored(self):
        def moved(status):
            return text({"timedOut": False, "checkedAt": "2030-01-08T10:00:05.000Z", "changed": [{
                "threadId": "t-1", "reason": "status-changed", "status": status, "title": "Work", "link": None,
                "lastAssistantMessage": "x"}]})

        watcher = self.watcher([moved("running"), moved("completed")])
        watcher.add(records.TaskClock(model="m"), object(), [THREAD])
        await self.until(lambda: self.finished)
        self.assertEqual((len(self.calls), self.finished[0]["outcome"], self.reports[0]["reason"]), (2, "done", "finished"))

    async def test_the_watch_has_a_limit(self):
        async def forever():
            await asyncio.sleep(60)

        watcher = self.watcher([forever], watch_limit_s=0.2)
        watcher.add(records.TaskClock(model="m"), object(), [THREAD])
        await self.until(lambda: self.finished)
        self.assertEqual(self.finished[0]["outcome"], "timeout")
        self.assertEqual(watcher.count, 0)

    async def test_stopping_ends_the_records_as_stopped(self):
        async def forever():
            await asyncio.sleep(60)

        watcher = self.watcher([forever])
        watcher.add(records.TaskClock(model="m"), object(), [THREAD])
        await asyncio.sleep(0.05)
        await watcher.stop()
        self.assertEqual([r["outcome"] for r in self.finished], ["stopped"])
        self.assertEqual(len(self.ended), 1)


if __name__ == "__main__":
    unittest.main()
