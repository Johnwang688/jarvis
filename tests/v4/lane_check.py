"""Who has the PC: one action at a time, and nothing new after a stop, a dead session or a cancelled call."""

import asyncio
from contextlib import redirect_stderr
from dataclasses import replace
from io import StringIO
from threading import Event
import time
import unittest
from unittest.mock import patch

from fake_claude import frame, hang, result, say, use
from fake_connector import held, text
from jarvis.v4 import cli, connector as connector_module, link
from service_check import CLICK, HAND_OVER, JOB, Case

TYPE = ("type_text", {"text": "Fixture"})
KEYS = ("press_keys", {"keys": "tab"})
RUNNING = ("whats_running", {})
APPROVED = text({"status": "approved"})
APPROVAL_BUSY = text("The PC is blocked by an open approval.", isError=True)
OFFLINE = text("The Windows computer connector isn't reachable right now, so cancel_approval didn't run.", isError=True)


async def click_until_stopped(client, _prompt):
    """Claude clicks and answers the interrupt at once, whatever the click is doing."""
    call = asyncio.create_task(client.call("click", CLICK))
    await client.interrupted.wait()
    yield result()
    await asyncio.gather(call, return_exceptions=True)


class Found(Case):
    """The independent review's own tests for the three findings."""

    async def test_mcp_cancel_keeps_the_dispatched_action_serialized(self):
        release = Event()
        self.addCleanup(release.set)
        self.fake.replies["click"] = lambda _args: release

        async def cancel_first_call(client, _prompt):
            first = asyncio.create_task(client.bridge.handle({
                "jsonrpc": "2.0", "id": "first-click", "method": "tools/call",
                "params": {"name": "click", "arguments": CLICK},
            }))
            try:
                await self.until(lambda: self.fake.named("click"), "first action at the connector")
                await client.bridge.handle({
                    "jsonrpc": "2.0", "method": "notifications/cancelled",
                    "params": {"requestId": "first-click", "reason": "fixture cancellation"},
                })
                second = asyncio.create_task(client.call("press_keys", {"keys": "tab"}))
                await asyncio.wait({second}, timeout=0.25)
                parallel = bool(self.fake.named("press_keys"))
                release.set()
                await second
                yield result("overlapped" if parallel else "serialized")
            finally:
                release.set()
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)

        await self.start(cancel_first_call)
        self.assertEqual(self.one(await self.say(), "reply")["text"], "serialized")

    async def test_queued_old_tool_does_not_escape_into_the_retry(self):
        first_release, queued_release = Event(), Event()
        disconnect_release = asyncio.Event()
        self.addCleanup(first_release.set)
        self.addCleanup(queued_release.set)
        self.fake.replies.update(click=lambda _args: first_release, press_keys=lambda _args: queued_release)

        async def connect(client):
            if client.number == 1:
                disconnect = client.disconnect

                async def delayed_disconnect():
                    await disconnect_release.wait()
                    await disconnect()

                client.disconnect = delayed_disconnect

        calls = []

        async def crash_with_queued_tool(client, _prompt):
            calls.append(asyncio.create_task(client.call("click", CLICK)))
            await self.until(lambda: self.fake.named("click"), "first action at the connector")
            calls.append(asyncio.create_task(client.call("press_keys", {"keys": "tab"})))
            await self.until(lambda: self.service.desk.running[0].turn.busy == 2, "second MCP handler waiting for the lock")
            raise RuntimeError("Claude disconnected with one queued tool")
            yield

        await self.start(crash_with_queued_tool, [use(("type_text", {"text": "retry"})), say("Retried.")], connect=connect)
        await self.warm()
        answer = asyncio.create_task(self.say())
        try:
            await self.until(lambda: self.fake.named("click") and self.service.brain.active.turn is None, "the failed attempt to settle")
            first_release.set()
            await self.until(lambda: len(self.claude.queries) == 2, "the replacement query")
            await asyncio.wait({answer}, timeout=0.35)
            self.assertEqual(len(self.fake.named("press_keys")), 0, "the lost attempt sent its queued key during takeover")
        finally:
            first_release.set()
            queued_release.set()
            disconnect_release.set()
            await answer
            for call in calls:
                call.cancel()
            await asyncio.gather(*calls, return_exceptions=True)

    async def test_refresh_cannot_send_a_new_action_after_stop(self):
        refreshing, resumed = asyncio.Event(), asyncio.Event()

        async def interruptible(client, _prompt):
            call = asyncio.create_task(client.call("click", CLICK))
            try:
                await client.interrupted.wait()
                yield result()
            finally:
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)

        await self.start(interruptible)
        connector = self.service.connector
        refresh = connector._refresh

        async def delayed_refresh(data):
            updated = await refresh(data)
            refreshing.set()
            await resumed.wait()
            return updated

        # Force the real 401/retry path. The first POST is refused before any tool runs.
        self.fake.refuse_next = 1
        with patch.object(connector, "_refresh", delayed_refresh):
            reader = await self.open(op="say", text="Click once.")
            try:
                await asyncio.wait_for(refreshing.wait(), 2)
                stop = asyncio.create_task(self.ask(op="stop"))
                await self.until(lambda: self.claude.clients[0].interrupts, "the stop to reach Claude")
            finally:
                resumed.set()
            self.assertTrue(self.one(await stop, "stopped")["was"])
            self.assertEqual(self.one(await self.events(reader), "error")["outcome"], "stopped")
        self.assertEqual(len(self.fake.named("click")), 0, "the connector retried the unsent action after Stop")

    async def test_next_pc_action_waits_for_an_approval_withdrawal_already_in_flight(self):
        withdraw = Event()
        withdraw.result = text({"status": "cancelled"})
        poll = Event()
        self.addCleanup(withdraw.set)
        self.addCleanup(poll.set)
        self.settings = replace(self.settings, action_settle_s=0.15, interrupt_timeout=0.1)
        self.fake.replies.update(click=held(), await_approval=lambda _args: poll,
                                 cancel_approval=lambda _args: withdraw)

        async def interruptible(client, _prompt):
            call = asyncio.create_task(client.call("click", CLICK))
            try:
                await asyncio.Future()   # no result: the stopped session will be replaced
                yield
            finally:
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)

        await self.start(interruptible, [use(("type_text", {"text": "new work"})), say("Typed.")])
        old = await self.open(op="say", text="Click with approval.")
        self.one(await self.events(old, until="approval"), "approval")
        await self.until(lambda: self.fake.named("await_approval"), "the original approval poll")
        await self.stopping()
        new = asyncio.create_task(self.say("Type instead."))
        try:
            await self.until(lambda: self.fake.named("cancel_approval"), "withdrawal reaching the PC")
            await asyncio.wait({new}, timeout=0.5)
            self.assertEqual(len(self.fake.named("type_text")), 0, "new PC work reached an approval still being withdrawn")
        finally:
            withdraw.set()
            poll.set()
            await new
            await self.events(old)


class Stuck(Case):
    """An action or an approval that never resolves is said plainly, in a set time, and blocks nothing but the PC."""

    overrides = {"action_settle_s": 0.1, "pc_wait_s": 0.5, "approval_retry_s": 0.05}

    def gate(self):
        gate = Event()
        self.addCleanup(gate.set)
        return gate

    async def stop_a_click(self):
        """Ask for a click, stop once it is at the connector, and return what both sides were told."""
        reader = await self.open(op="say", text="Click.")
        await self.until(lambda: self.fake.named("click"), "the click")
        stopped = self.one(await self.ask(op="stop"), "stopped")
        return stopped["message"], self.one(await self.events(reader), "error")["message"]

    async def test_a_click_that_never_answers(self):
        gate = self.gate()
        self.fake.replies["click"] = lambda _args: gate
        await self.start(click_until_stopped, [use(TYPE, ("press_keys", {"keys": "tab"})), use(TYPE), use(TYPE), say("It's busy.")],
                         [use(RUNNING), say("Nothing else.")], [use(TYPE), say("Typed.")])
        for message in await self.stop_a_click():
            self.assertIn("(click) had already been sent, so it may still go through", message)
        began = time.monotonic()
        events = await self.say("Type.")
        self.assertLess(time.monotonic() - began, 0.95)      # one wait of 0.5 s for the request, not one for each try
        self.assertIn("still busy", self.one(events, "blocked")["message"])     # said by code, whatever the model says
        self.assertEqual(self.fake.named("type_text") + self.fake.named("press_keys"), [])
        self.assertIn("nothing new was sent", self.claude.clients[0].results[0]["content"][0]["text"])
        await self.say("What are you doing?")
        self.assertIn('"requests"', self.claude.clients[0].results[-1]["content"][0]["text"])      # only the PC is taken
        gate.set()
        await self.until(lambda: self.service.lane.holder is None, "the click's answer")
        self.assertNotIn("blocked", [event["event"] for event in await self.say("Type.")])
        self.assertEqual(len(self.fake.named("type_text")), 1)
        self.assertEqual(len(self.claude.clients[0].queries), 4)       # the stopped session kept its tools

    async def test_a_click_that_ended_before_the_stop_was_answered_is_just_stopped(self):
        self.settings = replace(self.settings, action_settle_s=2.0)
        gate = self.gate()
        self.fake.replies["click"] = lambda _args: gate
        await self.start(click_until_stopped)
        asyncio.get_running_loop().call_later(0.4, gate.set)
        self.assertEqual(await self.stop_a_click(), ("Stopped.", "Stopped."))

    async def test_a_click_whose_answer_was_lost_is_not_called_stopped(self):
        self.settings = replace(self.settings, call_timeout=0.2, action_settle_s=2.0)
        gate = self.gate()
        self.fake.replies["click"] = lambda _args: gate
        await self.start(click_until_stopped, [say("Looking.")])
        self.assertIn("may still go through", (await self.stop_a_click())[0])
        await self.say("Go on.")
        self.assertIn("An earlier action may still be finishing", self.claude.queries[-1])

    async def test_a_thread_start_whose_answer_was_lost_is_not_called_stopped(self):
        self.settings = replace(self.settings, call_timeout=0.2, action_settle_s=2.0)
        gate = self.gate()
        self.fake.replies["start_thread"] = lambda _args: gate
        await self.start(HAND_OVER, manager=[[use(("start_job", JOB)), hang()]])
        await self.open(op="say", text="Have a thread do it.")
        await self.until(lambda: self.fake.named("start_thread"), "the thread start")
        self.assertIn("Its jobs go on: J1", self.one(await self.ask(op="stop", id="M1"), "answer")["message"])
        self.assertEqual(self.service.hub.get("jobs")[0]["state"], "unknown")

    async def test_ctrl_c_says_the_action_may_still_run(self):
        gate = self.gate()
        self.fake.replies["click"] = lambda _args: gate
        await self.start(click_until_stopped)
        reader = await self.open(op="say", text="Click.")
        ident = self.one(await self.events(reader, until="started"), "started")["id"]
        await self.until(lambda: self.fake.named("click"), "the click")
        with redirect_stderr(StringIO()) as shown:
            await asyncio.to_thread(cli._interrupted, self.settings, ident)
        self.assertIn("may still go through", shown.getvalue())

    async def test_an_approval_that_cannot_be_closed_keeps_the_pc_until_it_is(self):
        gate = self.gate()
        for answer, name in ((OFFLINE, "the PC can't be reached"), (text({"status": "approved"}), "it is running now")):
            with self.subTest(name):
                self.fake.calls.clear()
                self.fake.replies.update(click=held(), await_approval=lambda _args: gate, cancel_approval=answer)
                await self.start(click_until_stopped, [use(TYPE), say("It's busy.")], [use(TYPE), say("Typed.")])
                reader = await self.open(op="say", text="Delete it.")
                await self.events(reader, until="approval")
                await self.ask(op="stop")
                rest = await self.events(reader)
                self.assertEqual(self.one(rest, "approval_settled")["status"], "unknown")
                self.assertIn("may still go through", self.one(rest, "error")["message"])
                self.one(await self.say("Type."), "blocked")
                self.assertEqual(self.fake.named("type_text"), [])
                self.fake.replies["cancel_approval"] = text({"status": "cancelled"})
                await self.until(lambda: self.service.lane.holder is None, "the approval to close")
                await self.say("Type.")
                self.assertEqual(len(self.fake.named("type_text")), 1)
                await self.service.close()

    async def test_an_approval_the_pc_forgot_or_let_expire_frees_it(self):
        gate = self.gate()
        for answer, limit in ((text("no such approval", isError=True), 60), (OFFLINE, 0.2)):
            with self.subTest(limit=limit):
                self.fake.calls.clear()
                self.settings = replace(self.settings, approval_limit_s=limit)
                self.fake.replies.update(click=held(), await_approval=lambda _args: gate, cancel_approval=answer)
                await self.start(click_until_stopped, [use(TYPE), say("Typed.")])
                reader = await self.open(op="say", text="Delete it.")
                await self.events(reader, until="approval")
                await self.ask(op="stop")
                self.assertIn("may still go through", self.one(await self.events(reader), "error")["message"])
                await self.until(lambda: self.service.lane.holder is None, "the PC to be free")
                await self.say("Type.")
                self.assertEqual(len(self.fake.named("type_text")), 1)
                await self.service.close()

    async def test_a_session_that_dies_on_a_stuck_click_does_not_stall_its_replacement(self):
        gate, gone, calls = self.gate(), asyncio.Event(), []
        self.fake.replies["click"] = lambda _args: gate

        async def dies(client, _prompt):
            calls.append(asyncio.create_task(client.call("click", CLICK)))
            await self.until(lambda: self.fake.named("click"), "the click")
            raise RuntimeError("the CLI process died")
            yield

        async def connect(client):
            if client.number == 1:      # its process is slow to go, and its call with it
                client.disconnect = gone.wait

        await self.start(dies, [use(TYPE), say("It's busy.")], connect=connect)
        await self.warm()
        events = await self.say("Click, then type.")
        self.one(events, "blocked")
        self.one(events, "reply")
        self.assertEqual(self.fake.named("type_text"), [])
        self.assertTrue(calls[0].done())
        gone.set()

    async def test_a_stop_while_waiting_for_the_pc_shows_no_action(self):
        self.settings = replace(self.settings, pc_wait_s=5.0)
        gate = self.gate()
        self.fake.replies["click"] = lambda _args: gate

        async def types(client, _prompt):
            await client.call(*TYPE)
            await client.interrupted.wait()
            yield result()

        await self.start(click_until_stopped, types)
        await self.stop_a_click()
        reader = await self.open(op="say", text="Type.")
        await self.events(reader, until="started")
        await self.until(lambda: self.claude.queries[1:], "the second request")
        await asyncio.sleep(0.1)
        self.assertEqual(self.one(await self.ask(op="stop"), "stopped")["message"], "Stopped.")     # nothing of it was sent
        self.assertEqual([event["event"] for event in await self.events(reader)], ["error", "end"])

    async def test_new_tools_do_not_forget_who_has_the_pc(self):
        gate = self.gate()
        self.fake.replies["click"] = lambda _args: gate
        await self.start(click_until_stopped, [use(TYPE), say("It's busy.")])
        await self.stop_a_click()
        _, hands = await self.service._load()
        self.service.brain.replace(hands, "")
        self.one(await self.say("Type."), "blocked")
        self.assertEqual(self.fake.named("type_text"), [])

    async def test_the_service_stops_in_time_with_the_pc_taken(self):
        gate = self.gate()
        self.fake.replies.update(click=held(), await_approval=lambda _args: gate, cancel_approval=OFFLINE)
        await self.start(click_until_stopped)
        reader = await self.open(op="say", text="Delete it.")
        await self.events(reader, until="approval")
        await self.ask(op="stop")
        async with asyncio.timeout(3):
            await self.service.close()
        self.assertIsNone(self.service.lane.holder)
        tries = len(self.fake.named("cancel_approval"))
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.fake.named("cancel_approval")), tries)


class Unsent(Case):
    """What hasn't left when the call ends never leaves: it is not held back for later."""

    def sent(self):
        """Every call but the window list that follows an action by itself."""
        return [call for call in self.fake.calls if call["name"] != "list_windows"]

    async def renewing(self, script, *more):
        """Start a request whose first action waits on a sign-in renewal before it can be sent at all."""
        await self.start(script, *more)
        data = link.read_link(self.settings.link_file)
        link.write_link(self.settings.link_file, {**data, "accessExpiresAt": 0})
        connector, waiting, resume = self.service.connector, asyncio.Event(), asyncio.Event()
        refresh = connector._refresh

        async def slow(data):
            waiting.set()
            await resume.wait()
            return await refresh(data)

        self.enterContext(patch.object(connector, "_refresh", slow))
        reader = await self.open(op="say", text="Click.")
        await asyncio.wait_for(waiting.wait(), 2)
        return reader, resume

    async def test_a_stop_ends_an_unsent_action_at_once_and_says_nothing_ran(self):
        reader, resume = await self.renewing(click_until_stopped, [use(TYPE), say("Typed.")])
        began = time.monotonic()
        self.assertEqual(self.one(await self.ask(op="stop"), "stopped")["message"], "Stopped.")
        self.assertLess(time.monotonic() - began, 1)        # not held up by the renewal
        self.assertIsNone(self.service.lane.holder)
        resume.set()
        await self.events(reader)
        self.one(await self.say("Type."), "reply")
        self.assertEqual([call["name"] for call in self.sent()], ["type_text"])

    async def test_a_call_claude_cancelled_before_it_left(self):
        async def cancels(client, _prompt):
            first = asyncio.create_task(client.bridge.handle({
                "jsonrpc": "2.0", "id": "first", "method": "tools/call", "params": {"name": "click", "arguments": CLICK}}))
            await client.go.wait()
            await client.bridge.handle({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                        "params": {"requestId": "first"}})
            await asyncio.gather(first, return_exceptions=True)
            yield frame("message_start", message={})
            await client.call(*TYPE)
            yield result("Typed instead.")

        async def connect(client):
            client.go = asyncio.Event()

        start = self.start
        self.start = lambda *turns: start(*turns, connect=connect)
        reader, resume = await self.renewing(cancels)
        self.claude.clients[0].go.set()
        await asyncio.sleep(0.05)
        resume.set()
        self.one(await self.events(reader), "reply")
        self.assertEqual([call["name"] for call in self.sent()], ["type_text"])

    async def test_cancelling_a_queued_call_leaves_the_one_before_it_alone(self):
        release = Event()
        self.addCleanup(release.set)
        self.fake.replies["click"] = lambda _args: release

        async def cancels_the_second(client, _prompt):
            first = asyncio.create_task(client.call("click", CLICK))
            await self.until(lambda: self.fake.named("click"), "the click")
            second = asyncio.create_task(client.bridge.handle({
                "jsonrpc": "2.0", "id": "second", "method": "tools/call", "params": {"name": TYPE[0], "arguments": TYPE[1]}}))
            await self.until(lambda: self.service.brain.active.turn.busy == 2, "the queued call")
            await client.bridge.handle({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                        "params": {"requestId": "second"}})
            await asyncio.gather(second, return_exceptions=True)
            release.set()
            yield result("ending" if "ending" in (await first)["content"][0]["text"] else "answered")

        await self.start(cancels_the_second)
        self.assertEqual(self.one(await self.say(), "reply")["text"], "answered")
        self.assertEqual([call["name"] for call in self.sent()], ["click"])


class Again(Case):
    """The second review's tests, of the fix itself."""

    def gate(self, answer=None):
        gate = Event()
        self.addCleanup(gate.set)
        if answer is not None:
            gate.result = answer
        return gate

    def expire_sign_in(self):
        data = link.read_link(self.settings.link_file)
        link.write_link(self.settings.link_file, {**data, "accessExpiresAt": 0})

    async def test_stop_between_renewal_check_and_post(self):
        await self.start(click_until_stopped)
        self.expire_sign_in()
        stop_tasks = []

        def stop():
            stop_tasks.append(asyncio.create_task(self.service.desk.stop()))

        class ConnectorLoop:
            def __getattr__(self, name):
                return getattr(asyncio, name)

            async def gather(self, *tasks, **options):
                # This is the real gather in _token_unless. Schedule the same
                # handler as the socket stop before its cleanup wait resumes.
                if not stop_tasks:
                    stop()
                return await asyncio.gather(*tasks, **options)

        self.enterContext(patch.object(connector_module, "asyncio", ConnectorLoop()))

        events = await self.say("Click after renewing the sign-in.")
        await asyncio.gather(*stop_tasks)
        self.assertTrue(stop_tasks)
        self.assertEqual(self.fake.refreshes, 1)
        self.assertEqual(self.one(events, "error")["outcome"], "stopped")
        self.assertEqual(self.fake.named("click"), [], "the click reached the connector after stop")

    async def test_cancelling_an_action_discards_already_queued_calls(self):
        release = self.gate()
        self.fake.replies["click"] = lambda _args: release

        async def cancel_with_queue(client, _prompt):
            first = asyncio.create_task(client.bridge.handle({
                "jsonrpc": "2.0", "id": "first", "method": "tools/call",
                "params": {"name": "click", "arguments": CLICK},
            }))
            queued = []
            try:
                await self.until(lambda: self.fake.named("click"), "the dispatched click")
                queued = [asyncio.create_task(client.call(*call)) for call in (KEYS, TYPE)]
                await self.until(lambda: self.service.brain.active.turn.busy == 3, "both queued MCP calls")
                await client.bridge.handle({
                    "jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "first"},
                })
                await asyncio.gather(first, return_exceptions=True)
                release.set()
                await asyncio.gather(*queued)
                yield frame("message_start", message={})
                await client.call("screenshot", {})
                yield result("Looked again.")
            finally:
                release.set()
                await asyncio.gather(first, *queued, return_exceptions=True)

        await self.start(cancel_with_queue)
        self.one(await self.say(), "reply")
        self.assertEqual(len(self.fake.named("screenshot")), 1)
        self.assertEqual([call["name"] for call in self.fake.calls], ["click", "screenshot", "list_windows", "list_windows"])

    async def test_pc_busy_timeout_disallows_a_later_step_in_that_request(self):
        self.settings = replace(self.settings, action_settle_s=0.1, pc_wait_s=0.2)
        release = self.gate()
        self.fake.replies["click"] = lambda _args: release

        async def retry_after_busy(client, _prompt):
            first = await client.call(*TYPE)
            client.results.append(first)
            release.set()
            if "PC is still busy" in first["content"][0]["text"]:
                await self.until(lambda: self.service.lane.holder is None, "the earlier action to finish")
                yield frame("message_start", message={})
                client.results.append(await client.call(*KEYS))
            yield result("Finished.")

        await self.start(click_until_stopped, retry_after_busy)
        old = await self.open(op="say", text="Click.")
        await self.until(lambda: self.fake.named("click"), "the earlier action at the connector")
        await self.stopping()
        events = await self.say("Type and press Tab.")
        self.one(await self.events(old), "error")
        self.one(events, "reply")
        self.one(events, "blocked")
        self.assertEqual(self.fake.named("press_keys"), [], "the timed-out request later sent the keypress")

    async def test_initial_withdrawal_exception_does_not_free_an_open_approval(self):
        self.settings = replace(self.settings, action_settle_s=0.1, pc_wait_s=0.2)
        poll = self.gate()
        withdraw = self.gate()
        withdraw.result = None  # valid JSON-RPC envelope, unusable tool result
        self.fake.replies.update(click=held(), await_approval=lambda _args: poll,
                                 cancel_approval=lambda _args: withdraw, type_text=APPROVAL_BUSY)
        await self.start(click_until_stopped, [use(TYPE), say("Second.")])
        old = await self.open(op="say", text="Click with approval.")
        await self.events(old, until="approval")
        await self.until(lambda: self.fake.named("await_approval"), "the pending approval poll")
        await self.stopping()
        new = asyncio.create_task(self.say("Type next."))
        try:
            await self.until(lambda: self.fake.named("cancel_approval"), "the withdrawal")
            await self.events(old)
            self.fake.replies["cancel_approval"] = APPROVED
            withdraw.set()
            self.one(await new, "reply")
            self.assertEqual(self.fake.named("type_text"), [], "a withdrawal exception released a still-open approval")
        finally:
            withdraw.set()
            await new

    async def test_approval_retry_exception_does_not_free_an_open_approval(self):
        poll = self.gate()
        retry_answer = Event()

        def cancel(_args):
            if len(self.fake.named("cancel_approval")) == 2:
                retry_answer.set()
                return None
            return APPROVED

        self.fake.replies.update(click=held(), await_approval=lambda _args: poll, cancel_approval=cancel,
                                 type_text=APPROVAL_BUSY)
        self.settings = replace(self.settings, action_settle_s=0.1, pc_wait_s=0.2, approval_retry_s=0.05)
        await self.start(click_until_stopped, [use(TYPE), say("Second.")])
        old = await self.open(op="say", text="Click with approval.")
        await self.events(old, until="approval")
        await self.until(lambda: self.fake.named("await_approval"), "the pending approval poll")
        await self.ask(op="stop")
        await self.events(old)
        await self.until(retry_answer.is_set, "the approval retry's unusable answer")
        await self.say("Type next.")
        self.assertEqual(self.fake.named("type_text"), [], "a retry exception released a still-open approval")

    async def test_stop_warns_about_open_approval_after_a_successful_call_of_jarvis_itself(self):
        looked = asyncio.Event()
        self.fake.replies.update(click=held(), await_approval=text("Poll failed.", isError=True),
                                 cancel_approval=APPROVED)

        async def look_what_runs(client, _prompt):
            await client.call("click", CLICK)
            yield frame("message_start", message={})
            await client.call(*RUNNING)
            looked.set()
            await client.interrupted.wait()
            yield result()

        await self.start(look_what_runs)
        old = await self.open(op="say", text="Click, then look what is running.")
        await asyncio.wait_for(looked.wait(), 5)
        stop = self.one(await self.ask(op="stop"), "stopped")
        self.one(await self.events(old), "error")
        self.assertTrue(self.fake.named("cancel_approval"))
        self.assertIn("may still go through", stop.get("message", "Stopped."))

    async def test_stop_during_session_failure_uses_one_settle_budget(self):
        release = self.gate()
        failed = asyncio.Event()
        self.fake.replies["click"] = lambda _args: release
        self.settings = replace(self.settings, action_settle_s=0.45, interrupt_timeout=0.1)
        calls = []

        async def dies(client, _prompt):
            calls.append(asyncio.create_task(client.call("click", CLICK)))
            await self.until(lambda: self.fake.named("click"), "the click at the connector")
            failed.set()
            raise RuntimeError("The Claude process exited.")
            yield

        await self.start(dies)
        await self.warm()
        old = await self.open(op="say", text="Click.")
        try:
            await asyncio.wait_for(failed.wait(), 5)
            began = time.monotonic()
            self.one(await self.ask(op="stop"), "stopped")
            elapsed = time.monotonic() - began
            self.assertEqual(self.one(await self.events(old), "error")["outcome"], "stopped")
            self.assertLess(elapsed, 0.72, "stop waited through two 0.45 s action settle windows")
        finally:
            release.set()
            await asyncio.gather(*calls, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
