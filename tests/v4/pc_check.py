"""PC control on a slow PC, after Esc, and what Jarvis is shown before it says how something went. A made-up PC, loopback only."""

import asyncio
from dataclasses import replace
import json
from threading import Event
import time
import unittest

from fake_claude import crash, result, say, use
from fake_connector import done, held, text
from jarvis.v4 import awareness, hands
from jarvis.v4.connector import ConnectorError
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

    async def test_all_who_wait_share_the_next_check(self):
        gate = Event()
        gate.result = windows(NOTEPAD)
        answers = [gate]
        self.fake.replies["list_windows"] = lambda _args: answers.pop() if answers else windows(NOTEPAD)
        await self.start()
        pc = self.service.pc
        pc.look()
        await self.until(self.count, "a check on its way")
        waiting = [asyncio.create_task(pc.fresh()) for _ in range(4)]
        await asyncio.sleep(0.05)
        gate.set()
        self.assertTrue(all(await asyncio.gather(*waiting)))
        self.assertEqual(self.count(), 2)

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
        self.assertIn("only if he asks for it again", second)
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
        self.assertIn("If he only asks whether it is on", asked)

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


    async def test_an_answer_the_pc_gives_while_paused_does_not_lift_the_pause(self):
        self.fake.replies["get_screen_info"] = lambda _args: text({"locked": False, "paused": "paused by John"})
        await self.start([use(ENTER), say("Off.")], [use(("get_screen_info", {})), say("Still off.")], [say("Hello.")])
        self.off = PAUSED
        for _ in range(3):
            await self.say()
        self.assertEqual((bool(self.service.pc.off), self.service.pc.lifts), (True, 0))
        self.assertIn("try it before you say it is off", self.claude.queries[-1])

    async def test_a_refused_batch_still_says_what_ran(self):
        await self.start()
        ran = "Batch: 2 of 5 steps ran; step 3 may have partly run and the rest were not tried."
        told = self.service.pc.heard(text(f"{PAUSED} {ran}", isError=True))["content"][0]["text"]
        self.assertIn(ran, told)
        self.assertIn("Resume Claude on the approvals page", told)

    async def test_a_new_session_hears_nothing_of_an_old_stop(self):
        await self.start([use(ENTER), say("Off.")], [say("One.")], [say("Two.")], [say("Hello.")])
        await self.warm()
        self.off = ESC + REST
        await self.say("press enter")
        self.off = ""
        self.service.brain.history = type(self.service.brain.history)(maxlen=1)     # so that talk is soon forgotten
        await self.say("one")
        await self.say("two")
        next(session for session in self.service.brain.sessions if session.used).busy = True
        await self.say("hello")
        self.assertIn("new session", self.claude.queries[-1])
        self.assertNotIn("PC control", self.claude.queries[-1])

    async def test_esc_while_an_approval_waits_is_a_stop_and_frees_the_pc(self):
        self.settings = replace(self.settings, pc_wait_s=0.5)
        self.fake.replies["click"] = held()
        gate = self.fake.replies["await_approval"] = Event()
        gate.result = text(ESC + REST, isError=True)
        await self.start([use(("click", {"x": 1, "y": 2})), say("Off.")], [use(ENTER), say("Done.")])
        asked = asyncio.create_task(self.say("delete it"))
        await self.until(lambda: self.fake.named("await_approval"), "the wait for him")
        self.off = ESC + REST
        gate.set()
        await asked
        self.assertIn("Resume Claude on the approvals page", self.results()[0])
        self.assertIn("If he had already approved", self.results()[0])
        self.assertEqual(self.count("cancel_approval"), 0, "the stop closed it")
        self.off = ""
        await self.say("press enter")
        self.assertIn('"status": "done"', self.results()[-1], "the PC is not kept for it")

    async def test_a_stop_while_it_looks_for_a_resume_sends_nothing(self):
        await self.start([use(ENTER), say("Off.")], [say("Hello.")])
        self.off = ESC + REST
        await self.say("press enter")
        self.fake.replies["list_windows"] = Event()
        before = self.count()
        asked = asyncio.create_task(self.say("hello"))
        await self.until(lambda: self.count() > before, "the look")
        await self.ask(op="stop")
        await asked
        self.assertEqual(len(self.claude.queries), 1)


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
        self.fake.replies["list_windows"] = lambda _args: windows({**NOTEPAD, "hwnd": next(ticks)})
        await self.start([use(ENTER), say("One.")], [say("Two.")], [say("Three.")], [say("Four.")])
        self.assertEqual(self.one(await self.say(), "reply")["text"], "Three.")

    def opens_late(self, *, then=None, answer="Notepad didn't open."):
        """One request whose window comes after the look that followed the action."""
        self.rows = [POPUP]

        async def script(client, _prompt):
            await client.call(*ENTER)
            self.rows = [POPUP, NOTEPAD]
            if then is not None:
                then()
            yield result(answer)

        return script

    def heard_it_all(self, query):
        for part in ("open Notepad please", "Notepad didn't open.", "Untitled - Notepad", "never a request"):
            self.assertIn(part, query)

    async def test_the_second_look_keeps_his_request_when_the_first_session_is_gone(self):
        await self.start(self.opens_late(), [say("Notepad is open.")])
        await self.warm()
        brain = self.service.brain
        release = brain._release

        def rotates(session):
            session.context = 10 ** 6
            release(session)

        brain._release = rotates
        await self.say("open Notepad please")
        self.assertEqual(sum(bool(client.queries) for client in self.claude.clients), 2)
        self.heard_it_all(self.claude.queries[1])

    async def test_the_second_look_keeps_his_request_when_its_session_dies(self):
        await self.start(self.opens_late(), [crash()], [say("Notepad is open.")])
        await self.warm()
        await self.say("open Notepad please")
        self.heard_it_all(self.claude.queries[-1])

    async def test_words_he_added_reach_whoever_takes_the_second_look(self):
        blue = lambda: self.service.desk.running[0].turn.note("and make it blue")

        async def dies(client, _prompt):
            raise RuntimeError("died")
            yield

        await self.start(self.opens_late(then=blue), dies, [say("Done.")])
        await self.warm()
        await self.say("open Notepad please")
        self.assertEqual([query.count("and make it blue") for query in self.claude.queries], [0, 1, 1])

    async def test_a_stop_during_the_second_look_is_the_end(self):
        stuck = lambda: self.fake.replies.update(list_windows=Event())
        await self.start(self.opens_late(then=stuck))
        asked = asyncio.create_task(self.say())
        await self.until(lambda: self.count() == 2, "the second look")
        await self.ask(op="stop")
        self.assertEqual([event for event in await asked if event["event"] == "reply"], [])

    async def test_its_own_later_look_counts(self):
        for tool in ("list_windows", "screenshot"):
            with self.subTest(tool=tool):
                async def looks(client, _prompt):
                    await client.call(*ENTER)
                    self.rows = [POPUP, NOTEPAD]
                    await client.call(tool, {})
                    yield result("Notepad is open.")

                self.rows = [POPUP]
                await self.start(looks, [say("Again.")])
                await self.say()
                self.assertEqual(len(self.claude.queries), 1)
                await self.service.close()

    async def test_only_windows_and_the_front_title_count_as_a_change(self):
        front = {**NOTEPAD, "front": True}
        for last, rounds in (([front, {"app": "Spotify", "title": "next song", "hwnd": 9}], 1),
                             ([{**front, "title": "(3) Untitled - Notepad"}, {"app": "Spotify", "title": "song", "hwnd": 9}], 1),
                             ([{**front, "title": "letter.txt - Notepad"}, {"app": "Spotify", "title": "song", "hwnd": 9}], 2),
                             ([NOTEPAD, {"app": "Spotify", "title": "song", "hwnd": 9, "front": True}], 2),
                             ([front], 2)):
            with self.subTest(last=last):
                async def script(client, _prompt):
                    await client.call(*ENTER)
                    self.rows = last
                    yield result("One.")

                self.rows = [front, {"app": "Spotify", "title": "song", "hwnd": 9}]
                await self.start(script, [say("Two.")])
                await self.say()
                self.assertEqual(len(self.claude.queries), rounds)
                await self.service.close()

    async def test_his_words_are_typed_before_anything_is_looked_at(self):
        await self.start([use(("click", {"x": 1, "y": 2, "screenshot": False}), ("dictate", {"text": "hi"})), say("Done.")])
        await self.say()
        self.assertEqual([call["name"] for call in self.fake.calls][:3], ["click", "type_text", "list_windows"])
        self.assertIn("Untitled", self.results()[1])

    async def test_a_call_that_never_arrives_does_not_hide_the_last_action(self):
        await self.start([use(("no_such_tool", {}), BLIND), say("Done.")])
        await self.say()
        self.assertIn("<picture>", self.results()[-1])
        self.assertIn("Untitled", self.results()[-1])

    async def test_an_action_nobody_looked_after_is_looked_at_before_the_answer(self):
        await self.start([use(BLIND, ("press_keys", {"wrong": 1})), say("Done.")], [say("Notepad is open.")])
        call = self.service.brain.hands.call

        async def refuses(turn, name, arguments):       # as the CLI does with arguments that don't fit
            return await call(turn, name, arguments) if "keys" in arguments else text("bad arguments", isError=True)

        self.service.brain.hands.call = refuses
        await self.say()
        self.assertIn('"Untitled - Notepad"', self.claude.queries[1])

    async def test_what_came_with_his_words_reaches_whoever_takes_the_second_look(self):
        async def answers_early(client, _prompt):
            await client.call(*ENTER)
            self.rows = [POPUP, NOTEPAD]
            yield result("It didn't open.")

        self.rows = [POPUP]
        await self.start(answers_early, [say("Closed.")])
        await self.warm()
        brain = self.service.brain
        release = brain._release

        def rotates(session):
            session.context = 10 ** 6
            release(session)

        brain._release = rotates
        await self.service.desk.submit("close this", context='Front window: Code, "plan.py"').done
        self.assertIn('Front window: Code, "plan.py"', self.claude.queries[-1])

    async def test_an_old_stop_is_not_held_against_a_request_that_another_session_takes_over(self):
        async def dies(client, _prompt):
            await client.call(*ENTER)
            raise RuntimeError("died")
            yield

        await self.start([say("Hi.")], dies, [say("Pressed.")])
        await self.warm()
        self.service.pc.lifts = self.service.brain._lifts = 1       # he stopped it once, long ago
        await self.say("hello")
        await self.say("press enter")
        took_over = next(query for query in self.claude.queries if "press_keys (ok)" in query)
        self.assertNotIn("PC control is back on", took_over)

    async def test_a_session_that_takes_over_after_a_stop_hears_of_it(self):
        async def dies(client, _prompt):
            self.off = ESC + REST
            await client.call(*ENTER)
            self.off = ""           # he resumes, and then this session dies
            raise RuntimeError("died")
            yield

        await self.start(dies, [say("It was off for a moment. Shall I press it now?")])
        await self.warm()
        await self.say("press enter")
        took_over = next(query for query in self.claude.queries if "press_keys (failed)" in query)
        self.assertIn("PC control is back on", took_over)

    async def test_a_stop_in_the_second_look_names_an_action_that_may_still_run(self):
        async def script(client, _prompt):
            await client.call(*ENTER)
            self.fake.replies["list_windows"] = Event()
            yield result("I think it worked.")

        await self.start(script)
        call = self.service.connector.call

        async def lost(name, *args, **kwargs):
            if name == "press_keys":
                raise ConnectorError("unreachable", "broke", ran=None)
            return await call(name, *args, **kwargs)

        self.service.connector.call = lost
        asked = asyncio.create_task(self.say())
        await self.until(lambda: self.count() == 2, "the second look")
        await self.ask(op="stop")
        self.assertIn("may still go through", (await asked)[-2]["message"])
        self.assertTrue(self.service.brain.unsettled)

    async def test_a_list_that_came_too_late_is_asked_for_again_before_the_answer(self):
        self.addCleanup(setattr, hands, "CHECK_S", hands.CHECK_S)
        hands.CHECK_S = 0.2
        slow = Event()
        slow.result = windows(POPUP)

        async def script(client, _prompt):
            self.fake.replies["list_windows"] = slow
            await client.call(*ENTER)
            self.fake.replies["list_windows"] = lambda _args: windows(*self.rows)
            slow.set()
            self.rows = [POPUP]
            await client.call("list_windows", {})
            self.rows = [POPUP, NOTEPAD]
            yield result("Notepad didn't open.")

        await self.start(script, [say("Notepad is open.")])
        self.assertEqual(self.one(await self.say(), "reply")["text"], "Notepad is open.")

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
