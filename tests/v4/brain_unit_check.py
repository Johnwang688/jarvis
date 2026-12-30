"""The small rules the socket tests don't reach: speed defaults, labels, the recap and the thread watch."""

import asyncio
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fake_claude import FakeClaude, result
from fake_connector import TOOLS, text
from jarvis.v4 import records, threads
from jarvis.v4.brain import Brain, Turn, _Session, _why
from jarvis.v4.connector import ConnectorError
from jarvis.v4.hands import Hands, kind_of
from jarvis.v4.jobs import Book, Job, Jobs
from jarvis.v4.settings import Settings

SETTINGS = Settings(data_dir=Path("/nonexistent"), link_file=Path("/nonexistent"), settle_ms=111,
                    wait_s=1, wait_retry_s=0.01)
AT = "2030-01-08T10:00:00.000Z"


def change(reason, status="completed"):
    return text({"timedOut": False, "checkedAt": "2030-01-08T10:00:05.000Z", "changed": [{
        "threadId": "t-1", "reason": reason, "status": status, "title": "Work", "link": None,
        "lastAssistantMessage": "x"}]})


class Rules(unittest.TestCase):
    def test_what_a_request_was_comes_from_the_tools_that_ran(self):
        self.assertEqual(kind_of([]), "chat")
        self.assertEqual(kind_of([("list_projects", True)]), "chat")
        self.assertEqual(kind_of([("click", True), ("dictate", True)]), "dictation")
        self.assertEqual(kind_of([("hand_to_manager", True)]), "chat")
        self.assertEqual(kind_of([("hand_to_manager", True), ("screenshot", True)]), "computer")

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

    def test_a_tool_v4_does_not_know_is_not_offered(self):
        extra = [{**TOOLS[0], "name": name} for name in ("approve_computer_action", "continue_after_stop", "new_tool")]
        batch = {**TOOLS[0], "name": "run_actions"}
        before, after = Hands(None, SETTINGS, TOOLS), Hands(None, SETTINGS, [*TOOLS, *extra, batch])
        self.assertEqual(set(after.names) - set(before.names), {"run_actions"})
        self.assertLessEqual({"screenshot", "click", "type_text", "focus_window", "wait"}, set(after.names))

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
        session = _Session(1, None, spare=False)
        turn = Turn(records.TaskClock(model="m"), None, SETTINGS)
        turn.ran = [("click", True), ("type_text", False), ("scroll", None)]
        message = brain._message(session, turn, "now this")
        self.assertNotIn("ask 0", message)
        self.assertNotIn("x" * 11, message)
        self.assertIn("click (ok), type_text (failed), scroll (may have run)", message)
        self.assertTrue(message.endswith("now this"))
        turn.seat = session.number
        self.assertEqual(brain._message(session, turn, "again"), "again")      # only the first message

    def test_a_session_hears_only_what_other_sessions_said_since_its_last_request(self):
        brain = Brain(SETTINGS)
        session, turn = _Session(1, None, spare=False), Turn(records.TaskClock(model="m"), None, SETTINGS)
        brain.remember("mine", "yes", by=1)
        brain._message(session, turn, "first")
        brain.remember("mine too", "yes", by=1)
        self.assertEqual(brain._message(session, turn, "second"), "second")
        brain.remember("the other one", "blue", by=2)
        told = brain._message(session, turn, "third")
        self.assertIn("the other one", told)
        self.assertNotIn("mine", told)
        self.assertEqual(brain._message(session, turn, "fourth"), "fourth")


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
    """The shared wait, over a real book. A hand-over's record and its limit are in jobs_check."""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.book = Book(Path(folder.name) / "jobs.json")
        self.enterContext(patch.object(threads, "GIVE_UP_S", 0))

    def watch(self, answers, *ids):
        self.calls, self.news = [], []

        async def call(name, arguments, **_kw):
            self.calls.append(arguments)
            answer = answers[min(len(self.calls), len(answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return await answer() if callable(answer) else answer

        for number, thread in enumerate(ids or ("t-1",), start=1):
            id = f"J{number}"
            self.book.jobs[id] = Job(id, "Work", "fixture", "running", 0.0, thread=thread, since=AT, moved=AT)
        connector = SimpleNamespace(call=call)
        jobs = Jobs(connector, SETTINGS, self.book, changed=lambda _job: None,
                    news=lambda _job, row, _change: self.news.append(row["kind"]))
        self.watcher = threads.Watcher(connector, SETTINGS, jobs)
        self.task = asyncio.create_task(self.watcher.run())
        self.addAsyncCleanup(self._stop)
        return self.book.jobs["J1"]

    async def _stop(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def until(self, check):
        async with asyncio.timeout(5):
            while not check():
                await asyncio.sleep(0.01)

    async def test_a_thread_that_stays_unreadable_ends_failed(self):
        job = self.watch([change("unreadable")])
        await self.until(lambda: job.state == "failed")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[0]["since"], AT)
        self.assertEqual(self.calls[1]["since"], "2030-01-08T10:00:05.000Z")
        self.assertEqual(self.watcher.count, 0)

    async def test_t3_may_be_away_for_a_while_before_a_job_is_given_up(self):
        self.enterContext(patch.object(threads, "GIVE_UP_S", 60))
        job = self.watch([change("unreadable")])
        await self.until(lambda: len(self.calls) > 5)
        self.assertEqual(job.state, "running")

    async def test_one_unreadable_read_is_forgiven(self):
        quiet = text({"timedOut": True, "changed": [], "checkedAt": "2030-01-08T10:00:06.000Z"})
        job = self.watch([change("unreadable"), quiet, change("unreadable"), quiet, change("finished")])
        await self.until(lambda: job.ended)
        self.assertEqual(job.state, "finished")

    async def test_a_connector_that_is_down_is_waited_out(self):
        job = self.watch([ConnectorError("unreachable", "down", ran=False), change("failed", "failed")])
        await self.until(lambda: job.ended)
        self.assertEqual((job.state, len(self.calls)), ("failed", 2))

    async def test_a_status_change_to_an_end_ends_the_thread_and_another_status_is_ignored(self):
        job = self.watch([change("status-changed", "running"), change("status-changed", "completed")])
        await self.until(lambda: job.ended)
        self.assertEqual((len(self.calls), job.state, self.news), (2, "finished", ["finished"]))

    async def test_more_jobs_than_one_call_takes_are_asked_for_in_turns(self):
        ids = [f"t-{number}" for number in range(45)]
        quiet = text({"timedOut": True, "changed": [], "checkedAt": "2030-01-08T10:00:06.000Z"})

        async def slowly():
            await asyncio.sleep(0.01)
            return quiet

        self.watch([slowly], *ids)
        await self.until(lambda: len(self.calls) >= 6)
        self.assertEqual({len(call["threadIds"]) for call in self.calls}, {20})
        self.assertEqual({thread for call in self.calls[:3] for thread in call["threadIds"]}, set(ids))


if __name__ == "__main__":
    unittest.main()
