"""Voice 2.0's HUD server and window awareness: who may talk to it, and when it may look."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import urllib.error
import urllib.request

from fake_connector import text
from jarvis.v4.awareness import Awareness
from jarvis.v4.pc import Pc
from jarvis.v4.settings import Settings
from jarvis.v4.state import Hub
from jarvis.v4.web import Web

WINDOWS = [{"hwnd": 1, "title": "Behind", "app": "notepad", "minimized": False, "front": False},
           {"hwnd": 2, "title": "chart.py - fixture-app - Code", "app": "Code", "minimized": False, "front": True}]


class Serving(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hub, self.asked = Hub(), []

        async def command(op, **fields):
            self.asked.append((op, fields))
            return {"ok": True, "message": "Done."}

        temp = TemporaryDirectory(prefix="v4-web-")
        self.addCleanup(temp.cleanup)
        service = SimpleNamespace(hub=self.hub, command=command, s=Settings(Path(temp.name), Path(temp.name) / "link", hud_port=0))
        self.web = Web(service)
        self.assertTrue(await self.web.start())
        self.addAsyncCleanup(self.web.close)
        self.base, _, self.key = self.web.url.partition("/#k=")

    async def http(self, path, body=None, *, key=True, headers=None):
        request = urllib.request.Request(self.base + path, None if body is None else json.dumps(body).encode(),
                                         {"Content-Type": "application/json", **(headers or {})})
        if key:
            request.add_header("Authorization", "Bearer " + (self.key if key is True else key))

        def go():
            try:
                with urllib.request.urlopen(request, timeout=30) as reply:
                    return reply.status, dict(reply.headers), reply.read()
            except urllib.error.HTTPError as error:
                return error.code, dict(error.headers), error.read()

        return await asyncio.to_thread(go)

    async def test_the_page_is_open_and_holds_no_key(self):
        for path in ("/", "/hud.js", "/hud.css"):
            status, headers, body = await self.http(path, key=False)
            self.assertEqual(status, 200, path)
            self.assertNotIn(self.key.encode(), body)
            policy = headers["Content-Security-Policy"]
            self.assertIn("frame-ancestors 'none'", policy)
            self.assertNotIn("unsafe-inline", policy)
        for path in ("/../service.py", "/hud/../../service.py", "/service.py", "/.env"):
            self.assertEqual((await self.http(path, key=False))[0], 404, path)

    async def test_only_the_key_gets_in(self):
        self.assertGreaterEqual(len(self.key), 32)
        for key in (False, "wrong", ""):
            self.assertIn((await self.http("/api/state?rev=-1", key=key))[0], (401, 403))
            self.assertIn((await self.http("/api/do", {"op": "stop"}, key=key))[0], (401, 403))
        self.assertEqual(self.asked, [])

    async def test_other_sites_and_names_are_refused(self):
        for headers in ({"Origin": "https://example.invalid"}, {"Origin": "null"}, {"Host": "example.invalid"},
                        {"Host": "jarvis.localhost"}):
            self.assertEqual((await self.http("/api/do", {"op": "stop"}, headers=headers))[0], 403, headers)
        self.assertEqual(self.asked, [])
        self.assertEqual((await self.http("/api/do", {"op": "stop"}, headers={"Origin": self.base}))[0], 200)

    async def test_commands_go_through_and_a_few_do_not(self):
        status, _, body = await self.http("/api/do", {"op": "steer", "id": "J1", "text": "Keep the font."})
        self.assertEqual((status, json.loads(body)["ok"]), (200, True))
        self.assertEqual(self.asked, [("steer", {"id": "J1", "text": "Keep the font."})])
        for bad in ({"op": "hud"}, {"op": "shutdown"}, {}, [], {"op": 5}, "x"):
            self.assertIn((await self.http("/api/do", bad))[0], (400, 403), bad)
        self.assertEqual(len(self.asked), 1)

    async def test_state_waits_for_something_new(self):
        first = json.loads((await self.http("/api/state?rev=-1"))[2])
        waiting = asyncio.create_task(self.http(f"/api/state?rev={first['rev']}&boot={first['boot']}"))
        await asyncio.sleep(0.2)
        self.assertFalse(waiting.done())
        self.hub.line("you", "hello")
        status, _, body = await asyncio.wait_for(waiting, 2)
        self.assertEqual((status, json.loads(body)["transcript"][0]["text"]), (200, "hello"))

    async def test_closing_does_not_wait_for_a_page_that_is_waiting(self):
        first = json.loads((await self.http("/api/state?rev=-1"))[2])
        waiting = asyncio.create_task(self.http(f"/api/state?rev={first['rev']}&boot={first['boot']}"))
        await asyncio.sleep(0.2)
        await asyncio.wait_for(self.web.close(), 3)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


class Looking(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls, self.now, self.gate = [], 100.0, None
        self.hub = Hub()

        async def call(name, arguments, **_more):
            self.calls.append(name)
            if self.gate is not None:
                await self.gate.wait()
            return text(WINDOWS)

        self.eyes = Awareness(Pc(SimpleNamespace(call=call)), self.hub, projects=lambda: ["fixture-app", "other"], clock=lambda: self.now)
        self.addCleanup(self.eyes.stop)

    async def test_it_never_looks_while_voice_is_off(self):
        self.eyes.look()
        self.assertEqual(await self.eyes.line(), "")
        self.eyes.start()
        await self.eyes.line()
        self.eyes.stop()
        seen = len(self.calls)
        self.eyes.look()
        self.assertEqual(await self.eyes.line(), "")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.calls), seen)
        self.assertEqual(self.hub.get("desktop"), {"watching": False})

    async def test_it_knows_the_front_window_and_project_and_takes_no_picture(self):
        self.eyes.start()
        line = await self.eyes.line()
        self.assertIn("chart.py", line)
        self.assertIn("fixture-app", line)
        self.assertNotIn("Behind", line)
        self.assertEqual(self.hub.get("desktop")["project"], "fixture-app")
        self.assertEqual(set(self.calls), {"list_windows"})

    async def test_an_answer_that_comes_after_the_end_is_dropped(self):
        self.gate = asyncio.Event()
        self.eyes.start()
        self.eyes.look()
        await asyncio.sleep(0.02)
        self.eyes.stop()
        self.gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(self.hub.get("desktop"), {"watching": False})
        self.eyes.start()       # and an old answer never fills a new session
        self.assertNotIn("title", self.hub.get("desktop"))

    async def test_old_news_is_not_used(self):
        self.eyes.start()
        self.assertTrue(await self.eyes.line())
        self.gate = asyncio.Event()
        self.now += 60
        self.assertEqual(await self.eyes.line(wait_s=0.05), "")
        self.gate.set()


if __name__ == "__main__":
    unittest.main()
