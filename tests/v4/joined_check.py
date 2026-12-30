"""What the independent review found when the two halves met: stops, lost replies, dead sessions, threads."""

import argparse
import asyncio
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from io import StringIO
import json
import logging
import os
import signal
import sys
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from claude_agent_sdk._internal.query import Query
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport, _parse_stdout_line

from fake_claude import crash, frame, result, say, use
from fake_connector import done, held, text
from jarvis.v4 import cli, hands
from jarvis.v4.connector import ConnectorError
from service_check import CLICK, HAND_OVER, JOB, QUIET, THREAD, Case, changed


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Actions(Case):
    async def test_takeover_accounts_for_an_action_whose_reply_was_lost(self):
        applied, release = Event(), Event()
        self.addCleanup(release.set)

        def click(_args):
            applied.set()
            return release

        async def disconnected(client, _prompt):
            call = asyncio.create_task(client.call("click", CLICK))
            try:
                await self.until(applied.is_set, "the first click to apply")
                raise RuntimeError("Claude disconnected before the tool result")
                yield
            finally:
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)

        async def recover(client, prompt):
            if "click" not in prompt.split("The owner now says:")[0]:
                await client.call("click", CLICK)
            yield result("Finished.")

        self.fake.replies["click"] = click
        await self.start(disconnected, recover)
        await self.warm()
        reader = await self.open(op="say", text="Open the selected item.")
        answer = asyncio.create_task(self.events(reader))
        try:
            await self.until(lambda: len(self.claude.queries) == 2 or answer.done(), "retry or a terminal answer")
        finally:
            release.set()
            await answer
        self.assertEqual(len(self.fake.named("click")), 1, "recovery repeated a click with an unknown result")

    async def test_stop_drains_a_dispatched_action_before_new_pc_work(self):
        release, applied = Event(), Event()
        self.addCleanup(release.set)
        order = []

        def old_click(_args):
            release.wait(4)
            order.append("old click applied")
            applied.set()
            return done()

        def new_typing(_args):
            order.append("new typing applied")
            return done()

        async def interruptible(client, _prompt):
            call = asyncio.create_task(client.call("click", CLICK))
            self.addCleanup(call.cancel)
            await client.interrupted.wait()
            yield result()

        self.fake.replies.update(click=old_click, type_text=new_typing)
        await self.start(interruptible, [use(("type_text", {"text": "Fixture"})), say("Typed.")])
        await self.warm()
        old = await self.open(op="say", text="Switch to the other window.")
        await self.until(lambda: self.fake.named("click"), "the old click to reach the connector")
        await self.stopping()
        new = await self.open(op="say", text="Type Fixture.")
        await self.until(lambda: self.claude.clients[0].interrupts, "the first turn's interrupt")
        try:
            async with asyncio.timeout(0.15):
                await self.until(lambda: self.fake.named("type_text"), "new typing to reach the connector")
        except TimeoutError:
            pass
        finally:
            release.set()
        await self.until(applied.is_set, "the old click to settle")
        self.one(await self.events(old), "error")
        self.one(await self.events(new), "reply")
        self.assertEqual(order, ["old click applied", "new typing applied"])

    async def test_stop_during_step_frame_grace_does_not_dispatch(self):
        grace, frame_read, release = (asyncio.Event() for _ in range(3))

        async def deferred_frame(delay):
            self.assertEqual(delay, 0.05)
            grace.set()
            await release.wait()

        async def next_step(client, _prompt):
            await client.call("click", CLICK)
            key = asyncio.create_task(client.call("press_keys", {"keys": "tab"}))
            try:
                await grace.wait()
                yield frame("message_start")
                frame_read.set()
                await key
                yield result()
            finally:
                key.cancel()
                await asyncio.gather(key, return_exceptions=True)

        self.fake.replies["click"] = text("Click failed.", isError=True)
        await self.start(next_step)
        with patch.object(hands, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": deferred_frame})):
            reader = await self.open(op="say", text="Click, then recover.")
            await asyncio.wait_for(frame_read.wait(), 2)
            stop = asyncio.create_task(self.ask(op="stop"))
            try:
                await self.until(lambda: self.claude.clients[0].interrupts, "the stop")
            finally:
                release.set()
                await stop
            self.one(await self.events(reader), "error")
        self.assertEqual(self.fake.named("press_keys"), [], "the recovery key was sent after Stop")


class Approvals(Case):
    async def test_poll_error_withdraws_the_still_open_card(self):
        self.fake.replies.update(click=held(), await_approval=text("The PC connection broke.", isError=True),
                                 cancel_approval=text({"status": "cancelled"}))
        await self.start([use(("click", CLICK)), say("Unable to confirm.")])
        events = await self.say()
        self.one(events, "approval")
        self.assertEqual(len(self.fake.named("cancel_approval")), 1, "an MCP poll error left the approval open")

    async def test_lost_poll_reply_does_not_claim_the_action_never_ran(self):
        applied = Event()

        # Model a dropped HTTP response without making the fixture server print a traceback.
        async def lost_reply(name, args, **kwargs):
            if name == "await_approval":
                applied.set()
                raise ConnectorError("unreachable", "The connection broke.", ran=None)
            return await call(name, args, **kwargs)

        self.fake.replies.update(click=held(), cancel_approval=text({"status": "executed"}))
        await self.start([use(("click", CLICK)), say("I checked.")])
        call = self.service.connector.call
        with patch.object(self.service.connector, "call", lost_reply):
            events = await self.say()
        self.assertTrue(applied.is_set())
        self.one(events, "approval_settled")
        tool_result = self.claude.clients[0].results[0]["content"][0]["text"]
        self.assertNotIn("Nothing was done", tool_result)

    async def test_session_loss_withdraws_an_approval_before_retry(self):
        gate = Event()
        self.addCleanup(gate.set)
        self.fake.replies.update(click=held(), await_approval=lambda _args: gate,
                                 cancel_approval=text({"status": "cancelled"}))

        async def lose_session(client, _prompt):
            call = asyncio.create_task(client.call("click", CLICK))
            self.addCleanup(call.cancel)
            await self.until(lambda: self.fake.named("await_approval"), "the open approval")
            raise RuntimeError("Claude disconnected during the approval")
            yield

        await self.start(lose_session, [say("Recovered.")])
        await self.warm()
        self.one(await self.say(), "reply")
        self.assertEqual(len(self.fake.named("cancel_approval")), 1, "the dead session left a blocking card")


class Sessions(Case):
    async def test_shutdown_during_tools_refresh_disconnects_the_previous_active_session(self):
        spare_connecting, spare_cancelling, release = (asyncio.Event() for _ in range(3))
        self.fake.pc_online = False

        async def connect(client):
            if client.number == 2:
                spare_connecting.set()
                try:
                    await asyncio.Future()
                finally:
                    spare_cancelling.set()
                    await release.wait()

        await self.start(connect=connect)
        await asyncio.wait_for(spare_connecting.wait(), 2)
        self.fake.pc_online = True
        await asyncio.wait_for(spare_cancelling.wait(), 2)
        previous_active = self.claude.clients[0]
        try:
            await asyncio.wait_for(self.service.close(), 4)
            self.assertTrue(previous_active.disconnected, "refresh lost ownership of the previous active session")
        finally:
            release.set()
            await previous_active.disconnect()

    async def test_stop_during_cold_connect_reports_stopped(self):
        connecting, fail_connect = asyncio.Event(), asyncio.Event()

        async def connect(client):
            if client.number != 1:
                connecting.set()
                await fail_connect.wait()
            raise RuntimeError("Claude not available")

        await self.start(connect=connect)
        await asyncio.wait_for(connecting.wait(), 2)
        reader = await self.open(op="say", text="Hello.")
        await self.until(lambda: self.service.desk.running, "the say to be connecting")
        self.assertTrue(self.one(await self.ask(op="stop"), "stopped")["was"])     # it doesn't wait for the connect
        fail_connect.set()
        event = self.one(await self.events(reader), "error")
        await self.until(lambda: self.fake.tasks, "the cold request record")
        self.assertEqual((event["outcome"], next(iter(self.fake.tasks.values()))["outcome"]), ("stopped", "stopped"))

    async def test_shutdown_owns_the_connect_borrowed_by_a_request(self):
        connecting, release = asyncio.Event(), asyncio.Event()
        self.settings = replace(self.settings, interrupt_timeout=0.05)

        async def connect(client):
            if client.number == 1:
                raise RuntimeError("Claude not available yet")
            connecting.set()
            await release.wait()

        await self.start(connect=connect)
        await asyncio.wait_for(connecting.wait(), 2)
        await self.open(op="say", text="Hello.")
        await self.until(lambda: self.service.desk.running, "the request to acquire the connection")
        try:
            await asyncio.wait_for(self.service.close(), 5)
            records = [*self.fake.tasks.values(), *self.service.outbox.pending()]
            self.assertEqual([row["outcome"] for row in records], ["stopped"])
        finally:
            release.set()
            await asyncio.gather(*self.service.desk._serving, return_exceptions=True)
            # Contain a broken implementation in this test's temporary directory.
            await self.service.brain.close()

    async def test_transport_reaps_an_unresponsive_retired_child(self):
        class Child:
            returncode = None

            async def wait(self):
                if self.returncode is None:
                    # Represent a child that ignores EOF until the transport's grace expires.
                    await asyncio.sleep(0.2)
                    raise TimeoutError
                return self.returncode

            def terminate(self):
                self.returncode = -15

            kill = terminate

        async def connect(client):
            if client.number != 1:
                return
            transport = SubprocessCLITransport("", client.options)
            transport._process = child
            disconnect = client.disconnect

            async def close():
                await disconnect()
                await transport.close()

            client.disconnect = close

        child = Child()
        self.settings = replace(self.settings, interrupt_timeout=0.1)
        await self.start([crash()], [say("Recovered.")], connect=connect)
        await self.warm()
        self.one(await self.say(), "reply")
        await asyncio.sleep(0.25)
        self.assertIsNotNone(child.returncode, "discard cancelled the SDK's terminate/reap path")

    async def test_tools_refresh_keeps_the_recap_when_pc_appears(self):
        self.fake.pc_online = False
        await self.start([say("The folder is Blue.")], [say("Blue.")])
        await self.warm()
        await self.say("Remember the folder is Blue.")
        self.fake.pc_online = True
        await self.until(lambda: self.service.brain.hands.has_pc, "the sessions with PC tools")
        await self.say("Which folder did I name?")
        self.assertIn("Remember the folder is Blue.", self.claude.queries[-1])

    async def test_both_dead_warm_sessions_reconnect_on_first_say(self):
        await self.start([say("Here.")])
        await self.warm()
        for client in self.claude.clients[:2]:
            await client.disconnect()
        events = await self.say("Are you there?")
        self.assertIn("reply", [row["event"] for row in events], "the spare was dead too; a new session was available")


class Threads(Case):
    async def test_first_wait_covers_a_thread_that_finishes_before_start_reply(self):
        finished = []

        def start(_args):
            time.sleep(0.02)
            finished.append(utc_now())
            time.sleep(0.06)
            return text(THREAD)

        def wait(args):
            # wait.js only reports a terminal baseline row if updatedAt > since.
            if args.get("since", "") < finished[0]:
                return changed(updatedAt=finished[0])
            time.sleep(0.02)
            return QUIET

        self.settings = replace(self.settings, watch_limit_s=2)
        self.fake.replies.update(start_thread=start, wait_for_threads=wait)
        await self.start(HAND_OVER, manager=[[use(("start_job", JOB)), say("Started.")], [say("Finished.")]])
        await self.say()
        record = await self.thread_record()
        self.assertEqual(record["outcome"], "done", "a thread already finished before its start reply")

    async def test_two_threads_close_one_record_when_one_finishes_between_scans(self):
        second = "thread-fixture-2"

        def wait(_args):
            asked = [call["arguments"]["threadIds"] for call in self.fake.named("wait_for_threads")]
            call_count = sum(any(second in ids for ids in asked[:end]) for end in range(1, len(asked) + 1))
            first = json.loads(changed("needs-you", "waiting")["content"][0]["text"])["changed"][0]
            other = {**first, "threadId": second, "reason": "finished", "status": "completed", "needsYou": False}
            if call_count == 1:     # the first call that asks for both
                return text({"checkedAt": utc_now(), "changed": [first, other]})
            if call_count == 2:
                # A waiting -> completed transition can skip the active snapshot.
                return text({"checkedAt": utc_now(), "changed": [
                    {**first, "reason": "status-changed", "status": "completed", "needsYou": False}]})
            time.sleep(0.02)
            return QUIET

        self.settings = replace(self.settings, watch_limit_s=2)
        self.fake.replies.update(
            start_thread=lambda args: text({**THREAD, "threadId": args["title"]}), wait_for_threads=wait)
        await self.start(HAND_OVER, manager=[[use(
            ("start_job", {**JOB, "title": THREAD["threadId"]}), ("start_job", {**JOB, "title": second})),
            say("Started.")]])
        await self.say()
        record = await self.thread_record()
        await self.until(lambda: self.fake.task_posts == 2, "the request's own record")
        kinds = [row["kind"] for row in self.fake.tasks.values()]
        self.assertEqual((record["outcome"], kinds.count("thread")), ("done", 1))

    async def test_report_turn_uses_a_warm_session_without_relabelling_thread_text(self):
        self.settings = replace(self.settings, rotate_tokens=1000)
        self.fake.replies.update(start_thread=text(THREAD), wait_for_threads=changed())
        await self.start(HAND_OVER, manager=[[use(("start_job", JOB)), say("Started.", cache_read_input_tokens=5000)],
                                             [say("It finished.")]])
        await self.warm()
        self.report(await self.say(), "finished")
        self.assertEqual(len(self.manager.clients), 2)      # the long session made room for another
        report_prompt = self.manager.queries[-1]
        self.assertNotIn("The owner now says:", report_prompt, "the spare labels the internal report as owner speech")


class Integration(Case):
    async def test_ctrl_c_on_an_old_say_does_not_stop_its_replacement(self):
        draining, release = asyncio.Event(), asyncio.Event()
        self.settings = replace(self.settings, interrupt_timeout=2)

        async def old_turn(client, _prompt):
            await client.interrupted.wait()
            draining.set()
            await release.wait()
            yield result()

        async def new_turn(_client, _prompt):
            await release.wait()
            yield result("New request completed.")

        await self.start(old_turn, new_turn)
        await self.warm()
        old = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "jarvis", "v4", "say", "Old request.",
            env={**os.environ, "JARVIS_V4_DIR": str(self.settings.data_dir)},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            await self.until(lambda: self.claude.queries, "the old CLI request")
            new = await self.open(op="say", text="New request.")
            await self.until(lambda: len(self.claude.queries) == 2, "the new request beside it")
            old.send_signal(signal.SIGINT)
            await asyncio.wait_for(draining.wait(), 5)
            # Wait until the old CLI's second socket is accepted while its turn drains.
            try:
                await self.until(lambda: len(self.service._handlers) >= 3, "the CLI stop request", timeout=0.3)
            except AssertionError:
                pass
            release.set()
            await asyncio.wait_for(old.communicate(), 3)
            self.assertEqual(old.returncode, 130)
            events = await self.events(new)
            self.assertIn("reply", [row["event"] for row in events], "Ctrl-C in the old terminal stopped the new say")
        finally:
            release.set()
            if old.returncode is None:
                old.kill()
                await old.wait()

    async def test_cli_displays_the_successful_reply_after_partial_output_then_retry(self):
        async def interrupted_output(_client, _prompt):
            yield frame("message_start")
            yield frame("content_block_delta", delta={"type": "text_delta", "text": "An unfinished thought."})
            raise RuntimeError("Claude disconnected while streaming")

        async def answer_without_deltas(_client, _prompt):
            yield result("The final answer.")

        await self.start(interrupted_output, answer_without_deltas)
        await self.warm()
        stdout = StringIO()
        with patch.object(cli.cfg, "from_env", return_value=self.settings), redirect_stdout(stdout):
            code = await asyncio.to_thread(cli.say, argparse.Namespace(words=["What now?"], no_wait=False))
        self.assertEqual(code, 0)
        self.assertIn("The final answer.", stdout.getvalue())

    async def test_sdk_transport_failure_keeps_partial_request_text_out_of_log(self):
        marker = "PRIVATE-FIXTURE-REQUEST"

        async def malformed_frame(_client, prompt):
            class Transport:
                async def read_messages(self):
                    # A truncated CLI echo lacks the final object delimiter.
                    yield _parse_stdout_line(json.dumps({"type": "user", "message": prompt})[:-1])

            query = Query(transport=Transport(), is_streaming_mode=True)
            await query._read_messages()
            query.close_receive_stream()
            yield result(is_error=True)

        await self.start(malformed_frame, [say("Recovered.")])
        await self.warm()
        log_text = StringIO()
        logger = logging.getLogger("claude_agent_sdk")
        handler = logging.StreamHandler(log_text)
        logger.addHandler(handler)
        try:
            self.one(await self.say(marker), "reply")
        finally:
            logger.removeHandler(handler)
        self.assertNotIn(marker, log_text.getvalue())


if __name__ == "__main__":
    unittest.main()
