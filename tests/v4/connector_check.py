"""Sign-in, the connector client and the timing queue against a loopback fake."""

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

import httpx

from fake_connector import PASSWORD, PICTURE, FakeConnector, _Handler, done
from jarvis.v4 import link, records
from jarvis.v4.connector import Connector, ConnectorError
from jarvis.v4.outbox import Outbox


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="v4-connector-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.file = self.base / "config" / "v4_connector.json"
        self.fake = FakeConnector()
        self.fake.__enter__()
        self.addCleanup(self.fake.__exit__)

    def sign_in(self):
        link.sign_in(self.fake.url, PASSWORD, self.file)
        connector = Connector(self.fake.url, self.file)
        self.addAsyncCleanup(connector.aclose)
        return connector


class SignIn(Case):
    def test_sign_in_stays_on_this_machine_and_saves_a_private_file(self):
        link.sign_in(self.fake.url, PASSWORD, self.file)
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.file.parent.stat().st_mode), 0o700)
        saved = self.file.read_text()
        self.assertNotIn(PASSWORD, saved)
        self.assertEqual([path.name for path in self.file.parent.iterdir()], [self.file.name])
        (client,) = self.fake.clients.values()
        self.assertEqual(client["token_endpoint_auth_method"], "none")

    def test_a_wrong_password_saves_nothing(self):
        with self.assertRaises(link.LinkError) as caught:
            link.sign_in(self.fake.url, "wrong-fake-password", self.file)
        self.assertIn("password", str(caught.exception).lower())
        self.assertNotIn("wrong-fake-password", str(caught.exception))
        self.assertFalse(self.file.exists())

    def test_the_password_only_goes_to_this_machine(self):
        for url in ("http://connector.example.invalid", "https://connector.example.invalid", "http://192.0.2.1:8787",
                    "http://127.0.0.1.example.invalid", "ftp://127.0.0.1"):
            with self.subTest(url=url), self.assertRaises(link.LinkError):
                link.sign_in(url, PASSWORD, self.file)
        self.assertEqual(self.fake.password_tries, 0)

    def test_signing_in_again_keeps_the_old_link_until_the_new_one_works(self):
        link.sign_in(self.fake.url, PASSWORD, self.file)
        before = self.file.read_text()
        with self.assertRaises(link.LinkError):
            link.sign_in(self.fake.url, "wrong-fake-password", self.file)
        self.assertEqual(self.file.read_text(), before)

    def test_a_dead_connector_is_a_plain_error(self):
        self.fake.server.shutdown()
        self.fake.server.server_close()
        with self.assertRaises(link.LinkError):
            link.sign_in(self.fake.url, PASSWORD, self.file)


class Calls(Case):
    async def test_a_call_carries_the_task_id_and_returns_the_picture_untouched(self):
        connector = self.sign_in()
        instructions, tools = await connector.tools()
        self.assertIn("Fixture instructions", instructions)
        self.assertIn("click", {tool["name"] for tool in tools})
        task = records.new_id()
        answer = await connector.call("click", {"x": 1, "y": 2}, task=task)
        self.assertEqual(answer["content"][1]["data"], PICTURE)
        (call,) = self.fake.calls
        self.assertEqual(call["meta"], {"jarvis/task": task})
        self.assertEqual(call["arguments"], {"x": 1, "y": 2})

    async def test_no_task_no_tag(self):
        connector = self.sign_in()
        await connector.call("list_projects", {})
        self.assertFalse(self.fake.calls[0]["meta"])

    async def test_an_expired_token_is_refreshed_once_and_saved_before_use(self):
        connector = self.sign_in()
        self.fake.revoke_access()
        await asyncio.gather(*(connector.call("screenshot", {}) for _ in range(4)))
        self.assertEqual(self.fake.refreshes, 1)
        self.assertEqual(len(self.fake.named("screenshot")), 4)
        again = Connector(self.fake.url, self.file)     # a new process reads the rotated pair
        self.addAsyncCleanup(again.aclose)
        self.fake.revoke_access()
        await again.call("screenshot", {})
        self.assertEqual(self.fake.refreshes, 2)
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)

    async def test_an_action_never_runs_twice(self):
        connector = self.sign_in()
        await connector.call("screenshot", {})
        gate = Event()
        self.fake.replies["click"] = lambda _args: gate
        with self.assertRaises(ConnectorError) as caught:
            await connector.call("click", {"x": 1, "y": 2}, timeout=0.3)
        self.assertNotEqual(caught.exception.ran, False)    # it may have happened
        self.assertEqual(len(self.fake.named("click")), 1)
        gate.set()

    async def test_a_lost_link_says_how_to_fix_it(self):
        connector = self.sign_in()
        self.fake.revoke_access()
        self.fake.refresh.clear()
        with self.assertRaises(ConnectorError) as caught:
            await connector.call("click", {"x": 1, "y": 2})
        self.assertEqual((caught.exception.code, caught.exception.ran), ("not_linked", False))
        self.assertIn("jarvis v4 link", str(caught.exception))
        self.assertEqual(self.fake.calls, [])

    async def test_a_new_sign_in_is_picked_up_without_a_restart(self):
        connector = self.sign_in()
        self.fake.revoke_access()
        self.fake.refresh.clear()
        with self.assertRaises(ConnectorError):
            await connector.call("screenshot", {})
        await asyncio.to_thread(link.sign_in, self.fake.url, PASSWORD, self.file)
        await connector.call("screenshot", {})

    async def test_never_linked(self):
        connector = Connector(self.fake.url, self.base / "absent.json")
        self.addAsyncCleanup(connector.aclose)
        self.assertFalse(connector.linked())
        with self.assertRaises(ConnectorError) as caught:
            await connector.tools()
        self.assertEqual(caught.exception.code, "not_linked")

    async def test_down_means_it_did_not_run(self):
        connector = self.sign_in()
        self.fake.server.shutdown()
        self.fake.server.server_close()
        with self.assertRaises(ConnectorError) as caught:
            await connector.call("click", {"x": 1, "y": 2})
        self.assertEqual((caught.exception.code, caught.exception.ran), ("unreachable", False))
        for secret in json.loads(self.file.read_text()).values():
            if isinstance(secret, str) and len(secret) > 20 and not secret.startswith("http"):
                self.assertNotIn(secret, str(caught.exception))

    async def test_cancelling_a_call_hangs_up(self):
        connector = self.sign_in()
        self.fake.replies["wait_for_threads"] = lambda _args: Event()
        waiting = asyncio.create_task(connector.call("wait_for_threads", {}))
        while not self.fake.calls:
            await asyncio.sleep(0.01)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        deadline = time.monotonic() + 5
        while not self.fake.aborted and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        self.assertEqual(self.fake.aborted, ["wait_for_threads"])

    async def test_a_large_picture_comes_through(self):
        connector = self.sign_in()
        big = done()
        big["content"][1]["data"] = "QUJD" * 500_000
        self.fake.replies["screenshot"] = big
        answer = await connector.call("screenshot", {})
        self.assertEqual(len(answer["content"][1]["data"]), 2_000_000)


class Queue(Case):
    def record(self):
        return records.TaskClock(model="claude-haiku-5-5").finish(kind="chat", outcome="done")

    def outbox(self, connector, **kw):
        return Outbox(self.base / "state" / "timings", connector.post_task, **kw)

    async def test_a_record_is_sent_once_and_leaves_the_queue(self):
        connector = self.sign_in()
        box = self.outbox(connector)
        record = self.record()
        box.put(record)
        self.assertEqual(box.pending(), [record])
        files = list((self.base / "state" / "timings").glob("*.json"))
        self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in files], [0o600])
        await box.flush()
        self.assertEqual(self.fake.tasks, {record["id"]: record})
        self.assertEqual(box.pending(), [])
        await box.flush()
        self.assertEqual(self.fake.task_posts, 1)

    async def test_the_queue_waits_for_a_connector_without_the_endpoint(self):
        connector = self.sign_in()
        self.fake.task_endpoint = False
        rows = [self.record() for _ in range(3)]
        for row in rows:
            self.outbox(connector).put(row)
        await self.outbox(connector).flush()
        self.assertEqual(self.fake.task_posts, 0)
        self.fake.task_endpoint = True
        await self.outbox(connector).flush()        # a later process sends what an earlier one kept
        self.assertEqual(set(self.fake.tasks), {row["id"] for row in rows})

    async def test_what_is_kept_and_what_is_dropped(self):
        connector = self.sign_in()
        for status, kept in ((503, True), (500, True), (429, True), (401, True), (404, True),
                             (400, False), (409, False), (413, False)):
            with self.subTest(status=status):
                box = self.outbox(connector)
                self.fake.tasks_answer = (status, {"error": "fixture", "fields": ["kind"]})
                row = self.record()
                box.put(row)
                await box.flush()
                self.assertEqual([item["id"] for item in box.pending()], [row["id"]] if kept else [])
                self.fake.tasks_answer = None
                await box.flush()
                self.assertEqual(row["id"] in self.fake.tasks, kept)

    async def test_one_refused_record_does_not_hold_up_the_rest(self):
        connector = self.sign_in()
        box = self.outbox(connector)
        first, second = self.record(), self.record()
        self.fake.tasks[first["id"]] = {"different": True}      # 409 for this one
        box.put(first)
        box.put(second)
        await box.flush()
        self.assertEqual(box.pending(), [])
        self.assertIn(second["id"], self.fake.tasks)

    async def test_a_bad_record_never_reaches_the_queue(self):
        connector = self.sign_in()
        box = self.outbox(connector)
        with self.assertRaises(ValueError):
            box.put({**self.record(), "text": "what he said"})
        self.assertEqual(box.pending(), [])

    async def test_the_queue_is_bounded_and_survives_junk(self):
        connector = self.sign_in()
        box = self.outbox(connector, limit=3)
        rows = [self.record() for _ in range(5)]
        for row in rows:
            box.put(row)
            time.sleep(0.002)
        self.assertEqual([row["id"] for row in box.pending()], [row["id"] for row in rows[2:]])
        (self.base / "state" / "timings" / "junk.json").write_text("{not json")
        await box.flush()
        self.assertEqual(set(self.fake.tasks), {row["id"] for row in rows[2:]})


class Renewal(Case):
    def expire(self):
        data = link.read_link(self.file)
        data["accessExpiresAt"] = 0
        link.write_link(self.file, data)
        return data

    @contextmanager
    def pause_refresh(self, *, after_rotation):
        waiting, release = Event(), Event()
        original = _Handler._token

        def pause():
            waiting.set()
            release.wait(5)

        def handle(handler, body):
            if body.get("grant_type") == "refresh_token" and not waiting.is_set():
                if after_rotation:
                    send = handler._send

                    def paused_send(*args, **kwargs):
                        pause()
                        send(*args, **kwargs)

                    handler._send = paused_send
                else:
                    pause()
            try:
                return original(handler, body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        with patch.object(_Handler, "_token", handle):
            try:
                yield waiting, release
            finally:
                release.set()

    async def test_sign_in_for_another_url_is_not_used(self):
        link.sign_in(self.fake.url, PASSWORD, self.file)
        requests = []

        def respond(request):
            requests.append("authenticated" if "Authorization" in request.headers else "anonymous")
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

        connector = Connector("http://connector.example.invalid", self.file)
        self.addAsyncCleanup(connector.aclose)
        await connector._http.aclose()
        connector._http = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)
        try:
            await connector.call("screenshot", {})
        except ConnectorError as exc:
            self.assertEqual((exc.code, exc.ran), ("not_linked", False))
        self.assertEqual(requests, [], "a request used a saved sign-in at a different URL")

    async def test_refresh_does_not_overwrite_a_new_sign_in(self):
        connector = self.sign_in()
        self.expire()
        with self.pause_refresh(after_rotation=True) as (waiting, release):
            call = asyncio.create_task(connector.call("screenshot", {}, timeout=5))
            try:
                self.assertTrue(await asyncio.to_thread(waiting.wait, 2))
                relink = await asyncio.create_subprocess_exec(
                    sys.executable, "-c",
                    "from pathlib import Path; import sys; from fake_connector import PASSWORD; "
                    "from jarvis.v4.link import sign_in; sign_in(sys.argv[1], PASSWORD, Path(sys.argv[2]))",
                    self.fake.url, str(self.file), env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                                                        "PYTHONPATH": os.pathsep.join(filter(None, sys.path))})
                try:
                    self.assertEqual(await asyncio.wait_for(relink.wait(), 3), 0)
                finally:
                    if relink.returncode is None:
                        relink.kill()
                        await relink.wait()
                new_client = link.read_link(self.file)["clientId"]
            finally:
                release.set()
                await call
        self.assertTrue(link.read_link(self.file)["clientId"] == new_client,
                        "a refresh restored the previous sign-in over a successful relink")

    async def test_close_saves_a_refresh_after_its_caller_is_cancelled(self):
        connector = self.sign_in()
        original = self.expire()
        with self.pause_refresh(after_rotation=True) as (waiting, release):
            call = asyncio.create_task(connector.call("screenshot", {}, timeout=5))
            self.assertTrue(await asyncio.to_thread(waiting.wait, 2))
            call.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await call
            close = asyncio.create_task(connector.aclose())
            await asyncio.sleep(0)
            release.set()
            await asyncio.wait_for(close, 3)
        saved = link.read_link(self.file)
        self.assertTrue(saved["refreshToken"] != original["refreshToken"],
                        "close left only the already-consumed refresh token on disk")

    async def test_a_stalled_token_exchange_does_not_block_later_calls(self):
        connector = self.sign_in()
        self.expire()
        loop = asyncio.get_running_loop()
        real_time = loop.time
        offset = 0
        with patch.object(loop, "time", side_effect=lambda: real_time() + offset):
            with self.pause_refresh(after_rotation=False) as (waiting, release):
                call = asyncio.create_task(connector.call("screenshot", {}, timeout=30))
                try:
                    self.assertTrue(await asyncio.to_thread(waiting.wait, 2))
                    offset = 300
                    with self.assertRaises(ConnectorError):
                        await call
                    await asyncio.wait({connector._refreshing}, timeout=1)      # both deadlines passed at once
                    try:
                        await connector.call("screenshot", {}, timeout=1)
                    except ConnectorError as exc:
                        self.fail(f"the next call still waited on the stalled exchange: {exc}")
                finally:
                    release.set()

    async def test_a_sign_in_about_to_expire_is_renewed_first(self):
        connector = self.sign_in()
        data = link.read_link(self.file)
        link.write_link(self.file, {**data, "accessExpiresAt": time.time() + link.REFRESH_BEFORE_S - 5})
        await connector.call("screenshot", {})      # the old token still works, so only the clock can say so
        self.assertEqual(self.fake.refreshes, 1)


if __name__ == "__main__":
    unittest.main()
