"""The HUD server beyond its acceptance test, the page's standing promises, and the demo behind the user check."""

import asyncio
import http.client
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit

from jarvis.v4 import web as web_module
from jarvis.v4.settings import Settings
from jarvis.v4.state import Hub
from jarvis.v4.web import Web

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from v4_hud_demo import Demo  # noqa: E402

PAGE = ROOT / "jarvis/v4/hud"


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory(prefix="v4-web-")
        self.addCleanup(temp.cleanup)
        self.settings = Settings(Path(temp.name), Path(temp.name) / "link", hud_port=0)
        self.hub, self.asked, self.gate = Hub(), [], asyncio.Event()
        self.gate.set()

        async def command(op, **fields):
            self.asked.append((op, fields))
            await self.gate.wait()
            if fields.get("id") == "boom":
                raise RuntimeError("secret words")
            return {"ok": True, "message": "Done."}

        self.web = await self.serve(SimpleNamespace(hub=self.hub, command=command, s=self.settings))

    async def serve(self, service):
        web = Web(service)
        self.assertTrue(await web.start())
        self.addAsyncCleanup(web.close)
        parts = urlsplit(web.url)
        self.port, self.key = parts.port, parts.fragment[2:]
        return web

    async def raw(self, method, path, body=b"", headers=None, *, key=True):
        def go():
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            sent = {"Authorization": f"Bearer {self.key}"} if key else {}
            connection.request(method, path, body or None, {**sent, **(headers or {})})
            reply = connection.getresponse()
            result = reply.status, dict(reply.headers), reply.read()
            connection.close()
            return result

        return await asyncio.to_thread(go)

    async def do(self, body):
        status, _, raw = await self.raw("POST", "/api/do", json.dumps(body).encode())
        return status, json.loads(raw)


class Server(Base):
    async def test_every_answer_carries_the_guard_headers(self):
        for method, path in (("GET", "/"), ("GET", "/nothing"), ("GET", "/api/state?rev=-1"), ("POST", "/api/do")):
            _, headers, _ = await self.raw(method, path, b"{}" if method == "POST" else b"")
            self.assertEqual(headers["Cache-Control"], "no-store", path)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff", path)
            self.assertEqual(headers["Referrer-Policy"], "no-referrer", path)
            self.assertNotIn("Access-Control-Allow-Origin", headers)

    async def test_a_large_body_is_refused_and_nothing_runs(self):
        body = json.dumps({"op": "say", "text": "x" * web_module.BODY_LIMIT}).encode()
        self.assertEqual((await self.raw("POST", "/api/do", body))[0], 413)
        self.assertEqual(self.asked, [])

    async def test_a_cross_site_request_is_refused(self):
        headers = {"Sec-Fetch-Site": "cross-site"}
        self.assertEqual((await self.raw("GET", "/api/state?rev=-1", headers=headers))[0], 403)
        self.assertEqual((await self.raw("POST", "/api/do", b'{"op":"stop"}', headers))[0], 403)
        self.assertEqual(self.asked, [])

    async def test_fields_the_page_never_sends_are_refused(self):
        for body in ({"op": "stop", "self": 1}, {"op": "say", "text": "a", "via": "voice"}, {"op": "approve"}):
            self.assertIn((await self.do(body))[0], (400, 403), body)
        self.assertEqual(self.asked, [])
        self.assertEqual((await self.raw("POST", "/api/do", b"[" * 20000))[0], 400)

    async def test_a_command_that_fails_says_nothing_about_why(self):
        status, answer = await self.do({"op": "read", "id": "boom"})
        self.assertEqual((status, answer["ok"]), (500, False))
        self.assertNotIn("secret", answer["message"])

    async def test_a_slow_command_is_answered_and_left_running(self):
        self.gate.clear()
        old, web_module.COMMAND_S = web_module.COMMAND_S, 0.3
        self.addCleanup(setattr, web_module, "COMMAND_S", old)
        status, answer = await self.do({"op": "hush"})
        self.assertEqual((status, answer["ok"]), (200, False))
        self.assertIn("No answer yet", answer["message"])
        self.gate.set()

    async def test_closing_does_not_wait_for_a_command(self):
        self.gate.clear()
        waiting = asyncio.create_task(self.do({"op": "hush"}))
        while not self.asked:
            await asyncio.sleep(0.01)
        await asyncio.wait_for(self.web.close(), 3)
        status, answer = await asyncio.wait_for(waiting, 3)
        self.assertEqual((status, answer["ok"]), (200, False))
        self.gate.set()
        await self.web.close()      # twice is fine

    async def test_nothing_new_is_204_and_another_boot_is_answered_at_once(self):
        old, web_module.POLL_S = web_module.POLL_S, 0.3
        self.addCleanup(setattr, web_module, "POLL_S", old)
        first = json.loads((await self.raw("GET", "/api/state?rev=-1"))[2])
        self.assertEqual((await self.raw("GET", f"/api/state?rev={first['rev']}&boot={first['boot']}"))[0], 204)
        status, _, body = await self.raw("GET", f"/api/state?rev={first['rev']}&boot=old")
        self.assertEqual((status, json.loads(body)["boot"]), (200, self.hub.boot))

    async def test_a_taken_port_is_reported(self):
        self.assertFalse(await Web(self.web.service, port=self.port).start())


class Page(unittest.TestCase):
    def test_it_is_light_and_asks_nothing_from_elsewhere(self):
        files = [PAGE / name for name in ("index.html", "hud.js", "hud.css")]
        self.assertLess(sum(f.stat().st_size for f in files), 40_000)
        for f in files:
            text = f.read_text()
            self.assertNotRegex(text, r"(https?:)?//[a-z0-9.-]+\.[a-z]{2,}", f.name)
            self.assertNotIn("innerHTML", text)
            self.assertNotIn("insertAdjacentHTML", text)
        html = (PAGE / "index.html").read_text()
        self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)|<style|\sstyle=|\son[a-z]+=")

    def test_it_never_offers_to_approve(self):
        script = (PAGE / "hud.js").read_text()
        self.assertNotRegex(script, r"op: \"approve")
        self.assertNotRegex(script + (PAGE / "index.html").read_text(), r">Approve<|\"Approve\"")

    def test_every_element_the_script_asks_for_is_on_the_page(self):
        import re
        html = (PAGE / "index.html").read_text()
        for name in re.findall(r"\$\(\"([\w-]+)\"\)", (PAGE / "hud.js").read_text()):
            self.assertIn(f'id="{name}"', html, name)


class Behaviour(unittest.TestCase):
    """Promises about what the page shows, read from its source like the checks above."""

    def setUp(self):
        self.js, self.css = (PAGE / "hud.js").read_text(), (PAGE / "hud.css").read_text()

    def test_muting_keeps_saying_what_jarvis_is_doing(self):
        self.assertIn('words + " · mic muted"', self.js)
        self.assertIn('"Mic muted. Nothing is heard."', self.js)

    def test_old_news_never_looks_live(self):
        self.assertIn("if (!state || !online) return;", self.js)
        self.assertIn("Showing what was last received at", self.js)
        for field in ("note", "sees"):
            self.assertIn(f'put($("{field}"), "");', self.js)
        self.assertRegex(self.css, r"\.offline main \{ opacity: \.55; --muted: var\(--text\)")
        self.assertIn(".offline .countdown, .offline .line.partial { display: none; }", self.css)

    def test_a_job_that_asks_is_shown_once_and_can_be_stopped_there(self):
        self.assertIn("state.jobs.filter(asking)", self.js)
        self.assertIn("if (isJob && asking(item) &&", self.js)
        self.assertIn("card.contains(document.activeElement) || inUse(card)", self.js)
        self.assertIn("stopper(id, out, true)", self.js)

    def test_reports_are_news_and_not_counted_as_decisions(self):
        self.assertIn("state.approvals.length + state.jobs.filter(asking).length", self.js)
        self.assertIn('"New reports" : "Needs you"', self.js)
        self.assertIn(".needs .card.report { border-color: var(--edge); background: none; }", self.css)

    def test_the_voice_buttons_report_only_failures(self):
        self.assertIn("send(body(), $(id), $(out), true)", self.js)
        self.assertIn("if (quiet && answer.ok)", self.js)

    def test_voice_controls_hide_when_off_and_show_disabled_out_of_touch(self):
        self.assertIn("$(id).hidden = !voice.on;", self.js)
        self.assertIn("for (const id of VOICE_ONLY) $(id).hidden = false;", self.js)


class Demonstration(Base):
    """The demo goes through the real server, so the user check tries what the page would really send."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.demo = Demo(self.settings, pace=0.02)
        await self.serve(self.demo)
        self.demo.start()

    def row(self, section, ident):
        return next(r for r in self.demo.hub.get(section) if r["id"] == ident)

    async def until(self, met):
        async with asyncio.timeout(10):
            while not met():
                await asyncio.sleep(0.01)

    async def test_a_job_asks_is_answered_and_finishes(self):
        await self.until(lambda: self.row("jobs", "J1")["state"] == "needs-you")
        self.assertTrue((await self.do({"op": "steer", "id": "J1", "text": "Keep it."}))[1]["ok"])
        await self.until(lambda: self.row("jobs", "J1")["state"] == "finished")
        self.assertEqual(self.row("jobs", "J2")["state"], "running")
        self.assertTrue(any(r["job"] == "J1" and not r["heard"] for r in self.demo.hub.get("reports")))

    async def test_a_stop_is_asked_and_then_done(self):
        await self.do({"op": "stop", "id": "J3"})
        self.assertTrue(self.row("jobs", "J3")["stopAsked"])
        await self.until(lambda: self.row("jobs", "J3")["state"] == "stopped")

    async def test_voice_typing_and_the_small_controls_change_something(self):
        await self.do({"op": "voice", "on": True})
        await self.until(lambda: self.demo.hub.get("desktop")["watching"])
        await self.do({"op": "mute", "mic": True})
        self.assertTrue(self.demo.hub.get("voice")["micMuted"])
        ident = (await self.do({"op": "say", "text": "Please fix the legend"}))[1]["id"]
        await self.until(lambda: self.row("tasks", ident)["state"] == "done")
        await self.until(lambda: any("manager" in line["text"] for line in self.demo.hub.get("transcript")))
        for body in ({"op": "read", "id": "R1"}, {"op": "withdraw", "id": "A1"}, {"op": "open", "id": "J1"},
                     {"op": "hush"}, {"op": "settings", "cloudAllowed": True, "usdLimit": 3.5},
                     {"op": "manager", "provider": "codex", "model": "gpt-6.2-sol", "effort": "low"}):
            status, answer = await self.do(body)
            self.assertEqual((status, answer["ok"]), (200, True), body)
            self.assertTrue(answer["message"])
        self.assertEqual(self.demo.hub.get("approvals"), [])
        self.assertTrue(self.demo.hub.get("settings")["cloudAllowed"])
        await self.do({"op": "voice", "on": False})
        self.assertEqual(self.demo.hub.get("desktop"), {"watching": False})


if __name__ == "__main__":
    unittest.main()
