"""Voice 2.0's preferences and key file, window awareness, link opening and custom voices."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest import mock

from fake_connector import text
from jarvis.v4 import opening, prefs, voices
from jarvis.v4.awareness import Awareness
from jarvis.v4.pc import Pc
from jarvis.v4.state import Hub


class Folder(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="v4-shell-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)


class Preferences(Folder):
    def test_defaults_then_saved_privately_and_read_again(self):
        path = self.base / "data" / "prefs.json"
        first = prefs.Prefs(path)
        self.assertEqual(first.get(), prefs.DEFAULTS)
        self.assertEqual((first.get()["cloudAllowed"], first.get()["managerModel"]), (False, "claude-opus-5-6"))
        self.assertFalse(path.exists())
        first.update(managerProvider="codex", managerModel="gpt-6.2-sol", usdLimit=3, voiceId="voice_1")
        self.assertEqual((path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777), (0o600, 0o700))
        self.assertEqual(prefs.Prefs(path).get(), first.get())
        first.get()["usdLimit"] = 50
        self.assertEqual(first.get()["usdLimit"], 3.0)

    def test_bad_values_are_refused_and_change_nothing(self):
        kept = prefs.Prefs(self.base / "prefs.json")
        for fields in ({"managerProvider": "other"}, {"managerProvider": ["claude"]}, {"managerProvider": "codex"},
                       {"managerModel": "gpt-6.2-sol"}, {"managerEffort": "max"}, {"cloudAllowed": 1},
                       {"voiceId": "a b"}, {"voiceId": "a" * 129}, {"voiceDescription": "a\nb"},
                       {"voiceDescription": "a" * 601}, {"usdLimit": -1}, {"usdLimit": 51}, {"usdLimit": True},
                       {"usdLimit": float("nan")}, {"idleSeconds": 9}, {"idleSeconds": 601},
                       {"idleSeconds": 30.5}, {"maxMinutes": 0}, {"maxMinutes": 61}, {"openMic": 1},
                       {"voiceEngine": "other"}, {"voiceEngine": None}, {"voice": "marin"}, {"voice": []}, {"talkKey": "left-alt"}, {"talkKey": None}, {"talkKey": []},
                       {"nothing": 1}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                kept.update(**fields)
        self.assertEqual(kept.get(), prefs.DEFAULTS)
        self.assertFalse(kept.path.exists())

    def test_the_old_default_limit_becomes_the_new_one_and_a_chosen_limit_stays(self):
        path = self.base / "prefs.json"
        old = {key: value for key, value in prefs.DEFAULTS.items() if key not in ("voiceEngine", "voice", "idleSeconds")}
        for limit, now in ((2.0, 1.0), (3.5, 3.5), (0.0, 0.0)):
            path.write_text(json.dumps({**old, "idleMinutes": 5, "usdLimit": limit, "talkKey": "left-ctrl-alt"}))
            read = prefs.Prefs(path).get()
            self.assertEqual((read["usdLimit"], read["talkKey"], read["voiceEngine"]), (now, "left-ctrl-alt", "local"))
        prefs.Prefs(path).update(usdLimit=2.0)      # chosen now, so it stays
        self.assertEqual(prefs.Prefs(path).get()["usdLimit"], 2.0)

    def test_a_bad_file_means_the_defaults(self):
        path = self.base / "prefs.json"
        for content in ("{", "[]", "5", "null", "true", json.dumps({"cloudAllowed": True, "usdLimit": 900}), "\xff"):
            path.write_text(content)
            self.assertEqual(prefs.Prefs(path).get(), prefs.DEFAULTS, content)


class Key(Folder):
    def setUp(self):
        super().setUp()
        self.settings = SimpleNamespace(openai_key_file=self.base / "keys" / "openai.key")

    def test_written_private_and_read_back(self):
        self.assertIsNone(prefs.read_key(self.settings))
        prefs.write_key(self.settings, " fake-token-123456\n")
        path = self.settings.openai_key_file
        self.assertEqual((path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777), (0o600, 0o700))
        self.assertEqual(prefs.read_key(self.settings), "fake-token-123456")
        path.chmod(0o644)
        self.assertIsNone(prefs.read_key(self.settings))

    def test_bad_keys_and_links_are_refused(self):
        for key in ("", "short", "a" * 401, "fake-token\nsecond-line", "fake-tökén-123"):
            with self.subTest(key=key), self.assertRaises(ValueError) as refused:
                prefs.write_key(self.settings, key)
            if key:
                self.assertNotIn(key, str(refused.exception))
        other = self.base / "other"
        other.write_text("fake-token-123456\n")
        other.chmod(0o600)
        self.settings.openai_key_file.parent.mkdir(mode=0o700)
        self.settings.openai_key_file.symlink_to(other)
        self.assertIsNone(prefs.read_key(self.settings))
        with self.assertRaises(ValueError):
            prefs.write_key(self.settings, "fake-token-abcdefgh")
        self.assertEqual(other.read_text(), "fake-token-123456\n")
        linked = self.base / "linked"
        linked.symlink_to(self.base)
        self.assertIsNone(prefs.read_key(SimpleNamespace(openai_key_file=linked / "other")))

    def test_something_that_is_not_a_file_does_not_hang(self):
        self.settings.openai_key_file.parent.mkdir(mode=0o700)
        os.mkfifo(self.settings.openai_key_file, 0o600)
        self.assertIsNone(prefs.read_key(self.settings))
        self.assertIsNone(prefs.read_key(SimpleNamespace(openai_key_file=None)))


class Looking(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls, self.now, self.gate = 0, 100.0, None
        self.answer = text([{"title": "Plan\u202e \"x\"\x1b\n" + "a" * 200, "app": "Code", "front": True}])
        self.hub = Hub()

        async def call(name, arguments, **more):
            self.calls += 1
            if self.gate is not None:
                await self.gate.wait()
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        self.eyes = Awareness(Pc(SimpleNamespace(call=call)), self.hub, projects=lambda: ["Plan", "Plan \"x", "Pla"],
                              clock=lambda: self.now)
        self.eyes.start()
        self.addCleanup(self.eyes.stop)

    async def test_titles_are_cleaned_cut_and_matched_on_whole_words(self):
        line = await self.eyes.line()
        desktop = self.hub.get("desktop")
        self.assertEqual(len(desktop["title"]), 120)
        self.assertTrue(desktop["title"].startswith('Plan "x" aaa'), desktop["title"])
        self.assertEqual(desktop["project"], 'Plan "x')
        self.assertIn("Front window: Code, \"Plan 'x' aaa", line)

    async def test_one_read_at_a_time_and_no_more_than_one_a_gap(self):
        await self.eyes.line()      # `start` reads once by itself: let that one end
        self.now += 5
        before = self.calls
        self.gate = asyncio.Event()
        for _ in range(3):
            self.eyes.look()
            self.now += 5
        await asyncio.sleep(0.02)
        self.assertEqual(self.calls, before + 1)
        self.gate.set()
        await self.eyes.line()      # waits for the read in flight
        await self.eyes.line()      # long enough after it was sent, so one more
        seen = self.calls
        for _ in range(3):
            await self.eyes.line()
            self.now += 0.2
        self.assertEqual(self.calls, seen)

    async def test_a_failed_read_clears_what_was_known(self):
        for bad in (RuntimeError("down"), text("not json"), text([], isError=True), text({"a": 1}), text([])):
            self.answer = text([{"title": "Notes", "app": "notepad", "front": True}])
            self.now += 5
            self.assertTrue(await self.eyes.line())
            self.answer = bad
            self.now += 5
            self.assertEqual(await self.eyes.line(), "", bad)
            self.assertEqual(self.hub.get("desktop"), {"watching": True})


class Opening(unittest.TestCase):
    def test_a_clean_link_goes_to_windows_as_one_argument(self):
        url = "http://localhost:9/#k=fake-token&a=%20"
        with mock.patch.object(opening.pc, "_launch") as launch:
            self.assertTrue(opening.open_link(url))
        launch.assert_called_once_with(("rundll32.exe", "url.dll,FileProtocolHandler", url))

    def test_anything_else_is_refused(self):
        with mock.patch.object(opening.pc, "_launch") as launch:
            for url in ("file:///C:/x", "javascript:alert(1)", "https://", "ftp://example.invalid", "calc.exe",
                        "https://user@example.invalid/", "https://example.invalid/a b", 'https://example.invalid/"x',
                        "https://example.invalid/\\x", "https://example.invalid/\n", "https://example.invalid:x/",
                        "https://example.invalid/%00", "https://[bad/", "https://example.invalid/" + "a" * 2000, None):
                self.assertFalse(opening.open_link(url), url)
        launch.assert_not_called()

    def test_a_launcher_that_fails_is_false(self):
        for error in (OSError(), subprocess.TimeoutExpired("x", 3), subprocess.CalledProcessError(1, "x")):
            with mock.patch.object(opening.pc, "_launch", side_effect=error):
                self.assertFalse(opening.open_link("https://example.invalid/"))

    def test_the_hud_gets_a_window_of_its_own_and_keeps_its_key(self):
        url = "http://localhost:18411/#k=fake-key"
        with mock.patch("jarvis.face.server.launch_window") as window, mock.patch("jarvis.v4.opening.open_link") as link:
            self.assertTrue(opening.open_hud(url))
            self.assertEqual(window.call_args.args[0], url)
            self.assertFalse(opening.open_hud("file:///etc/hosts"))
            window.side_effect = OSError
            self.assertTrue(opening.open_hud(url))
            link.assert_called_once_with(url)


class Voices(unittest.TestCase):
    def setUp(self):
        self.seen, self.reply = [], (200, {"id": "voice_123"})
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.seen.append((self.path, self.headers["Authorization"], body))
                status, answer = test.reply
                raw = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def make(self, description="A calm adult voice", **more):
        return voices.create_voice("fake-token-123456", description, base_url=self.base, **more)

    def test_the_request_and_the_id(self):
        self.assertEqual(self.make(name="Test"), "voice_123")
        self.assertEqual(self.seen, [("/v1/audio/voices", "Bearer fake-token-123456",
                                      {"type": "prompt", "name": "Test", "prompt": "A calm adult voice",
                                       "model": "auto"})])

    def test_errors_are_plain_and_never_quote_the_key(self):
        for reply in ((401, {"error": {"message": "Incorrect key fake-token-123456"}}), (500, {}), (200, {}),
                      (200, {"id": "a b"}), (200, [])):
            self.reply = reply
            with self.subTest(reply=reply), self.assertRaises(voices.VoiceError) as failed:
                self.make()
            self.assertNotIn("fake-token", str(failed.exception))
            self.assertIsNone(failed.exception.__cause__)

    def test_nothing_is_sent_elsewhere_or_for_a_bad_description(self):
        for base in ("https://example.invalid", "http://192.0.2.1", "http://api.openai.com"):
            with self.assertRaises(voices.VoiceError):
                voices.create_voice("fake-token-123456", "calm", base_url=base)
        for description in ("", "  ", "a\nb", "a" * 601):
            with self.assertRaises(voices.VoiceError):
                self.make(description)
        self.assertEqual(self.seen, [])


if __name__ == "__main__":
    unittest.main()
