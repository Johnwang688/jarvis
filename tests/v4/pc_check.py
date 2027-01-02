"""PC control on a slow PC, after Esc, and what Jarvis is shown before it says how something went. A made-up PC, loopback only."""

import asyncio
import json
from threading import Event
import time
import unittest

from fake_claude import result, say, use
from fake_connector import done, text
from jarvis.v4 import awareness
from service_check import Case

# Word for word what the computer connector answers while it is stopped.
ESC = "John stopped computer use by pressing Esc. "
LOST = "Computer use is stopped: the helper that watches for John's Esc key quit, so a press may have been missed. "
PARTLY = "Some or all of this call's input may already have happened on the PC; nothing was undone. "
REST = ("Everything that was waiting is dropped. Tell John, end your turn and don't retry. He can resume at "
        "https://pc.example.invalid/approvals, or here: when he writes 'continue' in this chat, call continue_after_stop.")
PAUSED = ("Paused: paused by John from the approvals page. John can resume it at https://pc.example.invalid/approvals. "
          "Don't retry until he says so.")
INSTRUCTIONS = ("Start with screenshot. Don't try to get around a held or refused action another way. If John pauses "
                "Claude, stop until he says to go on. Use run_actions when the next few actions don't depend on seeing the "
                "result. \"John stopped computer use\" means he pressed Esc (or a press may have been missed): everything "
                "waiting was dropped. Tell him, end your turn and don't retry. Call continue_after_stop only after he himself "
                "writes in this chat that you should continue.")
ENTER = ("press_keys", {"keys": "enter"})
BLIND = ("press_keys", {"keys": "enter", "screenshot": False})
NOTEPAD = {"app": "Notepad", "title": "Untitled - Notepad", "hwnd": 7}
POPUP = {"app": "Notepad", "title": "The system cannot find the path specified", "hwnd": 8, "front": True}


def windows(*rows):
    return text(list(rows))


class Pc(Case):
    """`self.off` is what the PC refuses with, or "" while it works."""

    async def asyncSetUp(self):
        self.off, self.rows = "", [POPUP, NOTEPAD]
        for name, answer in {"list_windows": lambda _args: windows(*self.rows), "screenshot": lambda _args: done(),
                             "press_keys": lambda args: done(picture=args.get("screenshot") is not False)}.items():
            self.fake.replies[name] = lambda args, answer=answer: (
                text(self.off, isError=True) if self.off else answer(args))

    def results(self):
        return [" ".join(part.get("text", "<picture>") for part in row["content"])
                for client in self.claude.clients for row in client.results]

    def count(self, name="list_windows"):
        return len(self.fake.named(name))


class Slow(Pc):
    """One window check at a time, however long the PC takes."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.addCleanup(setattr, awareness, "READ_TIMEOUT_S", awareness.READ_TIMEOUT_S)
        awareness.READ_TIMEOUT_S = 0.05

    async def watch(self):
        await self.start()
        self.eyes = self.service.awareness
        self.eyes.every_s = self.eyes.min_gap_s = 0.02
        self.eyes.start()

    async def test_no_new_window_check_while_one_is_unanswered(self):
        gate = self.fake.replies["list_windows"] = Event()
        gate.result = windows({**NOTEPAD, "front": True})
        await self.watch()
        await self.until(self.count, "the first check")
        await asyncio.sleep(0.4)
        self.assertEqual(self.count(), 1, "20 more were due")
        self.eyes.stop()        # voice rests and wakes: the PC is still at it
        self.eyes.start()
        await self.eyes.line()
        await asyncio.sleep(0.2)
        self.assertEqual(self.count(), 1)
        gate.set()
        await self.until(lambda: self.count() > 1, "the next check")
        await self.until(lambda: self.service.hub.get("desktop").get("app") == "Notepad", "the window")

    async def test_jarvis_asking_for_the_windows_waits_its_turn_too(self):
        gate = self.fake.replies["list_windows"] = Event()
        gate.result = windows({"app": "Code", "title": "old list", "front": True})
        await self.start([use(("list_windows", {})), say("Notepad.")])
        self.service.awareness.start()
        await self.until(self.count, "a check on its way")
        asked = asyncio.create_task(self.say())
        await asyncio.sleep(0.3)
        self.assertEqual(self.count(), 1)
        self.service.awareness.stop()
        self.fake.replies["list_windows"] = lambda _args: windows(NOTEPAD)
        gate.set()
        await asked
        self.assertEqual(self.count(), 2)
        self.assertIn('"hwnd": 7', self.results()[0])

    async def test_it_slows_down_while_pc_control_is_stopped_and_sees_it_come_back(self):
        await self.watch()
        self.assertGreaterEqual(self.eyes.off_every_s, 10)
        self.eyes.off_every_s = 0.3
        await self.until(lambda: self.count() >= 5, "the usual rhythm")
        self.off = ESC + REST
        await self.until(lambda: self.service.pc.off, "the stop")
        before = self.count()
        await asyncio.sleep(0.75)
        self.assertLessEqual(self.count() - before, 3, "37 at the usual rhythm")
        self.off = ""
        await self.until(lambda: not self.service.pc.off, "the resume")
        before = self.count()
        await self.until(lambda: self.count() >= before + 5, "the usual rhythm again", timeout=1)


class Stopped(Pc):
    async def test_a_refusal_names_the_way_back_and_never_continue(self):
        for refusal in (ESC + REST, ESC + PARTLY + REST, LOST + REST, PAUSED):
            with self.subTest(refusal=refusal[:40]):
                self.off = refusal
                await self.start([use(ENTER), say("It is off.")])
                await self.say()
                (told,) = self.results()
                self.assertIn("Resume Claude on the approvals page", told)
                self.assertNotIn("continue", told)
                self.assertEqual("may already have happened" in told, PARTLY in refusal)
                self.assertEqual(self.count(), 0, "nothing is looked at after a refusal")
                await self.service.close()

    async def test_after_a_resume_the_next_request_knows_and_uses_the_pc(self):
        await self.start([use(ENTER), say("It is off.")], [use(ENTER), say("Done.")], [say("Hello.")])
        self.off = ESC + REST
        await self.say("press enter")
        self.off = ""       # he taps Resume Claude; nobody tells Jarvis
        await self.say("press enter again")
        first, second = self.claude.queries
        self.assertNotIn("PC control", first)
        self.assertIn("PC control is back on", second)
        self.assertTrue(second.endswith("press enter again"))
        self.assertIn('"status": "done"', self.results()[-1])
        await self.say("hello")
        self.assertNotIn("PC control", self.claude.queries[-1], "it is told once")

    async def test_while_it_is_off_each_request_says_to_try_first(self):
        await self.start([use(ENTER), say("It is off.")], [say("Still off.")])
        self.off = ESC + REST
        await self.say("press enter")
        before = self.count()
        await self.say("continue")
        self.assertEqual(self.count(), before + 1, "Jarvis looked for itself")
        asked = self.claude.queries[-1]
        self.assertIn("try it before you say it is off", asked)
        self.assertIn("Resume Claude on the approvals page", asked)

    async def test_every_session_is_told(self):
        await self.start([use(ENTER), say("It is off.")], [say("One.")], [say("Two.")])
        await self.warm()
        self.off = ESC + REST
        await self.say("press enter")
        self.off = ""
        await self.say("one")
        used = next(client for client in self.claude.clients if client.queries)
        session = next(session for session in self.service.brain.sessions if session.client is used)
        session.busy = True         # so the next request goes to the other one
        await self.say("two")
        other = next(client for client in self.claude.clients if client is not used and client.queries)
        self.assertIn("PC control is back on", other.queries[0])

    async def test_a_pc_that_does_not_answer_holds_no_request_up(self):
        await self.start([use(ENTER), say("It is off.")], [say("Hello.")])
        self.off = ESC + REST
        await self.say("press enter")
        self.fake.replies["list_windows"] = Event()
        began = time.monotonic()
        await self.say("hello")
        self.assertLess(time.monotonic() - began, 4)
        self.assertIn("try it before you say it is off", self.claude.queries[-1])

    async def test_an_answer_from_before_the_stop_does_not_lift_it(self):
        await self.start()
        pc = self.service.pc
        pc.clock = lambda: 5.0
        pc.heard(text(ESC + REST, isError=True), 1.0)
        pc.heard(windows(NOTEPAD), 4.0)
        self.assertEqual((bool(pc.off), pc.lifts), (True, 0))
        pc.heard(text("The list failed.", isError=True), 6.0)
        self.assertTrue(pc.off)
        pc.heard(windows(NOTEPAD), 6.0)
        self.assertEqual((pc.off, pc.lifts), ("", 1))

    async def test_the_connectors_notes_lose_the_way_back_that_is_not_here(self):
        await self.start()
        brain = self.service.brain
        brain.instructions = INSTRUCTIONS
        prompt = brain._system_prompt("mark")
        self.assertNotIn("continue_after_stop", prompt)
        self.assertNotIn("until he says to go on", prompt)
        for kept in ("Start with screenshot.", "another way.", "Use run_actions when", "end your turn and don't retry."):
            self.assertIn(kept, prompt)


class Shown(Pc):
    """What really happened is in front of the model before it can say how it went."""

    async def test_the_last_action_of_a_step_always_comes_back_with_a_picture_and_the_windows(self):
        await self.start([use(("press_keys", {"keys": "win", "screenshot": False}), BLIND), say("Notepad is open.")])
        await self.say("open Notepad")
        first, last = self.results()
        self.assertEqual([call["arguments"].get("screenshot") for call in self.fake.named("press_keys")], [False, None])
        self.assertNotIn("Untitled", first)
        self.assertIn("<picture>", last)
        self.assertIn('- Notepad, "The system cannot find the path specified" (in front)', last)
        self.assertIn('- Notepad, "Untitled - Notepad"', last)
        self.assertEqual(self.count(), 2, "after the step, and right before the answer")

    async def test_a_look_of_its_own_in_the_same_step_changes_nothing(self):
        await self.start([use(BLIND, ("list_windows", {})), say("Done.")])
        await self.say()
        self.assertIn("<picture>", self.results()[0])
        self.assertIn('"Untitled - Notepad"', self.results()[0])
        self.assertEqual(self.count(), 3, "after the action, its own, and right before the answer")

    async def test_each_step_is_looked_at(self):
        await self.start([use(BLIND), use(BLIND), say("Done.")])
        await self.say()
        self.assertEqual(self.count(), 3)
        self.assertTrue(all("<picture>" in result and "Untitled" in result for result in self.results()))

    async def test_an_action_that_failed_shows_the_windows_too(self):
        self.fake.replies["press_keys"] = lambda _args: text("desktop helper timed out on keys", isError=True)
        await self.start([use(ENTER, ENTER), say("I can't tell.")])
        await self.say()
        first, second = self.results()
        self.assertIn("timed out on keys", first)
        self.assertIn('"Untitled - Notepad"', first)
        self.assertIn("Skipped", second)

    async def test_the_windows_are_read_after_the_action(self):
        """A check that was already on its way shows the time before it."""
        gate = Event()
        gate.result = windows({"app": "Code", "title": "old list", "front": True})
        answers = [gate]
        self.fake.replies["list_windows"] = lambda _args: answers.pop() if answers else windows(NOTEPAD)
        await self.start([use(ENTER), say("Done.")])
        self.service.awareness.start()
        await self.until(self.count, "a check on its way")
        asked = asyncio.create_task(self.say())
        await self.until(lambda: self.fake.named("press_keys"), "the action")
        await asyncio.sleep(0.1)
        gate.set()
        await asked
        self.assertIn("Untitled", self.results()[0])
        self.assertNotIn("old list", self.results()[0])

    async def test_when_the_windows_cannot_be_read_it_is_told_to_look(self):
        self.fake.replies["list_windows"] = text("desktop helper timed out on windows", isError=True)
        await self.start([use(ENTER), say("I can't tell.")])
        await self.say()
        self.assertIn("couldn't be checked. Look with list_windows or a screenshot before you say", self.results()[0])

    async def test_a_stuck_pc_holds_an_answer_up_for_a_few_seconds_at_most(self):
        self.fake.replies["list_windows"] = Event()
        await self.start([use(ENTER), say("I can't tell.")])
        began = time.monotonic()
        await self.say()
        self.assertLess(time.monotonic() - began, 5)
        self.assertIn("couldn't be checked", self.results()[0])

    async def test_a_window_that_opens_late_is_seen_before_he_hears_the_answer(self):
        self.rows = [POPUP]

        async def opens(client, _prompt):
            await client.call(*ENTER)
            self.rows = [POPUP, NOTEPAD]        # a second later than the look that followed the action
            yield result("Notepad didn't open.")

        await self.start(opens, [say("Notepad is open, next to an error about another file.")], [say("Hello.")])
        events = await self.say("open Notepad")
        self.assertEqual(self.one(events, "reply")["text"], "Notepad is open, next to an error about another file.")
        self.assertIn('"Untitled - Notepad"', self.claude.queries[1])
        self.assertIn("He hasn't heard that answer yet", self.claude.queries[1])
        self.assertEqual([row[2:] for row in self.service.brain.history],
                         [("open Notepad", "Notepad is open, next to an error about another file.")])
        await self.say("hello")
        self.assertEqual((len(self.claude.queries), self.count()), (3, 3), "nothing more to check")

    async def test_windows_that_never_stop_changing_do_not_hold_an_answer_up(self):
        ticks = iter(range(1000))
        self.fake.replies["list_windows"] = lambda _args: windows({**NOTEPAD, "title": f"{next(ticks)} seconds left"})
        await self.start([use(ENTER), say("One.")], [say("Two.")], [say("Three.")], [say("Four.")])
        self.assertEqual(self.one(await self.say(), "reply")["text"], "Three.")

    async def test_an_answer_stands_when_the_last_check_fails(self):
        async def then_stuck(client, _prompt):
            await client.call(*ENTER)
            self.fake.replies["list_windows"] = Event()
            yield result("Done.")

        await self.start(then_stuck)
        self.assertEqual(self.one(await self.say(), "reply")["text"], "Done.")

    async def test_looking_dictating_and_chatting_read_no_windows(self):
        await self.start([use(("screenshot", {}), ("dictate", {"text": "hello"})), say("Typed.")], [say("Hi.")])
        await self.say()
        await self.say()
        self.assertEqual(self.count(), 0)

    async def test_titles_are_cleaned_and_few(self):
        self.rows = [{"app": "x", "title": 'a"b\u202e\nc' + "d" * 500, "front": True},
                     *({"app": "many", "title": str(number)} for number in range(200))]
        await self.start([use(ENTER), say("Done.")])
        await self.say()
        told = self.results()[0]
        self.assertIn("- x, \"a'b cddd", told)
        self.assertLess(len(told), 2500)
        self.assertEqual(json.dumps(told).count("\\u202e"), 0)


if __name__ == "__main__":
    unittest.main()
