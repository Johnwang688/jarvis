"""Voice 2.0's voice: GPT-Live's contract, interruption, reports, spending, and silence when it is off. All on loopback."""

import asyncio
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest

import numpy as np

from fake_live import KEY, FakeLive
from jarvis.v4.brain import Result
from jarvis.v4.prefs import Prefs, write_key
from jarvis.v4.settings import Settings
from jarvis.v4.state import Hub
from jarvis.v4.voice.mode import VoiceMode

FRAME = np.full(320, 900, dtype=np.int16)


class Reports:
    def __init__(self):
        self.rows, self.given = [], set()

    def add(self, text, id=None):
        self.rows.append({"id": id or f"R{len(self.rows) + 1}", "job": "J1", "kind": "finished", "text": text, "heard": False})

    def awaited(self):
        return any(row["job"] is None for row in self.unread())

    def unread(self):
        return [row for row in self.rows if not row["heard"]]

    def heard(self, id):
        next(row for row in self.rows if row["id"] == id)["heard"] = True

    async def next(self):
        while True:
            for row in self.unread():
                if row["id"] not in self.given:
                    self.given.add(row["id"])
                    return row
            await asyncio.sleep(0.01)

    def rewind(self):
        self.given.clear()


class Desk:
    def __init__(self):
        self.asked, self.stopped = [], []

    def submit(self, text, *, via="typed", context=""):
        task = SimpleNamespace(id=f"T{len(self.asked) + 1}", text=text, via=via, context=context,
                               done=asyncio.get_running_loop().create_future())
        self.asked.append(task)
        return task

    async def stop(self, id=None):
        self.stopped.append(id)
        return [id] if id else [task.id for task in self.asked if not task.done.done()]


class Awareness:
    def __init__(self):
        self.on, self.looks = False, 0

    def start(self):
        self.on = True

    def stop(self):
        self.on = False

    def look(self):
        self.looks += 1

    async def line(self, wait_s=0.4):
        return 'Front window: Fixture, "Chart" (project fixture)' if self.on else ""


class Link:
    """The pop-up's side: it makes a session as the real link does, and keeps what is sent to it."""

    def __init__(self, session_factory):
        self.factory, self.events, self.audio, self.launched, self.closed = session_factory, [], [], 0, False
        self.session = None

    def start(self):
        return True

    def launch_helper(self):
        self.launched += 1
        self.session = self.factory(on_event=lambda kind, **fields: self.events.append((kind, fields)),
                                    on_audio=lambda id, pcm, rate, first, last=None: self.audio.append(
                                        (id, np.asarray(pcm), rate, first, last)))
        self.session.start()
        return True

    def request_quit(self):
        return True

    def status(self):
        return {"listening": not self.closed, "connected": self.session is not None}

    def close(self):
        if self.session is not None:
            self.session.stop()
            self.session.detach()
        self.closed = True

    def of(self, kind):
        return [fields for name, fields in self.events if name == kind]


class Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory(prefix="v4-voice-")
        self.addCleanup(temp.cleanup)
        self.live = FakeLive().__enter__()
        self.addCleanup(self.live.__exit__)
        base = Path(temp.name)
        self.settings = replace(Settings(data_dir=base, link_file=base / "link.json"), openai_key_file=base / "live.key",
                                live_url=self.live.url, voice_port=0, hud_port=0)
        self.prefs = Prefs(self.settings.prefs_file)
        self.links, self.commands = [], []

        async def command(op, **fields):
            self.commands.append((op, fields))
            return {"ok": True, "message": ""}

        self.service = SimpleNamespace(hub=Hub(), prefs=self.prefs, s=self.settings, desk=Desk(), awareness=Awareness(),
                                       office=SimpleNamespace(reports=Reports(), brief=lambda: "J1 Chart labels: running"),
                                       command=command)

        def link_factory(session_factory):
            self.links.append(Link(session_factory))
            return self.links[-1]

        self.voice = VoiceMode(self.service, link_factory=link_factory)
        self.addAsyncCleanup(self.voice.close)

    async def until(self, check, what, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if value := check():
                return value
            await asyncio.sleep(0.01)
        self.fail(f"timed out waiting for {what}")

    async def go(self, **prefs):
        """An open connection, as after a hold of the talk key. Most tests speak without holding it again."""
        self.prefs.update(**{"cloudAllowed": True, "openMic": True, "talkKey": "left-ctrl-alt", **prefs})
        write_key(self.settings, KEY)
        self.assertIsNone(await self.voice.start("cloud"))
        await self.hold()
        return self.live.peer

    async def hold(self):
        """He holds the talk key until the connection is there."""
        before = len(self.live.peers)
        self.press(True)
        await self.until(lambda: len(self.live.peers) > before and self.live.peer.of("session.start"), "the session")
        await self.until(lambda: self.voice._engine._up(), "the connection")
        self.press(False)
        await self.until(lambda: self.service.hub.get("voice")["state"] == "ready", "a ready voice")

    def press(self, down):
        self.link.session.key(down)

    @property
    def link(self):
        return self.links[-1]


class Off(Case):
    async def test_nothing_runs_until_the_owner_turns_it_on(self):
        await asyncio.sleep(0.2)
        self.assertEqual((self.live.peers, self.links, self.service.awareness.on), ([], [], False))

    async def test_cloud_voice_needs_its_own_yes_and_a_key(self):
        said = await self.voice.start("cloud")
        self.assertIn("gpt-live needs your yes", said.lower())
        self.prefs.update(cloudAllowed=True)
        said = await self.voice.start("cloud")
        self.assertIn("key", said.lower())
        self.assertEqual((self.live.peers, self.links, self.service.awareness.on), ([], [], False))
        self.assertFalse(self.service.hub.get("voice")["on"])

    async def test_local_never_becomes_cloud(self):
        self.prefs.update(cloudAllowed=True)
        write_key(self.settings, KEY)

        def broken(*_args, **_fields):
            raise RuntimeError("no engine")

        voice = VoiceMode(self.service, link_factory=lambda factory: Link(factory), local_factory=broken)
        self.addAsyncCleanup(voice.close)
        self.assertTrue(await voice.start("local"))
        await asyncio.sleep(0.2)
        self.assertEqual(self.live.peers, [])

    async def test_turning_it_off_stops_everything(self):
        peer = await self.go()
        self.assertTrue(self.service.awareness.on)
        self.service.hub.line("you", "hello")
        await self.voice.stop()
        await self.until(lambda: peer.of("session.close"), "a proper close")
        await self.until(lambda: not peer.open, "the socket to close")
        self.assertTrue(self.link.closed)
        self.assertFalse(self.service.awareness.on)
        voice = self.service.hub.get("voice")
        self.assertEqual((voice["on"], voice["state"]), (False, "off"))
        sent = len(peer.events)
        await asyncio.sleep(0.2)
        self.assertEqual(len(peer.events), sent)


class Talking(Case):
    async def test_the_session_is_set_up_as_documented(self):
        peer = await self.go(voiceId="voice_fixture1", voiceDescription="Calm, dry and quick.")
        session = peer.of("session.start")[0]["session"]
        self.assertEqual(session["delegation"]["type"], "client")
        self.assertEqual(session["audio"]["format"], {"type": "audio/pcm", "rate": 16000})
        self.assertEqual(session["audio"]["output"]["voice"], {"id": "voice_fixture1"})
        self.assertIs(session["store"], False)
        self.assertIn("Calm, dry and quick.", session["instructions"])

    async def test_the_microphone_goes_out_unless_muted(self):
        peer = await self.go()
        for _ in range(10):
            self.link.session.feed(FRAME, None)
        await self.until(lambda: len(peer.audio) == 6400, "the audio")
        await self.voice.mute(mic=True)
        for _ in range(10):
            self.link.session.feed(FRAME, None)
        await asyncio.sleep(0.2)
        self.assertEqual(len(peer.audio), 6400)
        self.assertTrue(self.service.hub.get("voice")["micMuted"])

    async def test_a_request_is_built_from_the_words_and_waits_for_the_last_one(self):
        peer = await self.go()
        peer.heard("Zoom in on the")
        peer.delegate()
        await asyncio.sleep(0.1)
        peer.heard(" chart", start=900)
        task = await self.until(lambda: self.service.desk.asked and self.service.desk.asked[0], "the request")
        self.assertIn("Zoom in on the chart", task.text)
        self.assertEqual(task.via, "voice")
        self.assertIn("Fixture", task.context)
        task.done.set_result(Result("done", "Zoomed in."))
        answer = await self.until(lambda: peer.of("session.commentary.append"), "the answer")
        self.assertEqual((answer[0]["delegation_id"], answer[0]["content"]), ("item_1", "Zoomed in."))

    async def test_two_requests_keep_their_own_answers(self):
        peer = await self.go()
        peer.heard("Zoom in.")
        peer.delegate("item_1")
        await self.until(lambda: len(self.service.desk.asked) == 1, "one")
        peer.heard("What day is it?", start=5000)
        peer.delegate("item_2", offset=6000)
        await self.until(lambda: len(self.service.desk.asked) == 2, "two")
        first, second = self.service.desk.asked
        self.assertIn("What day is it?", second.text)
        self.assertNotIn("Zoom in.", second.text)       # already handed over; it may be in the context
        second.done.set_result(Result("done", "Tuesday."))
        first.done.set_result(Result("done", "Zoomed."))
        rows = await self.until(lambda: len(rows := peer.of("session.commentary.append")) == 2 and rows, "both answers")
        self.assertEqual({row["delegation_id"]: row["content"] for row in rows}, {"item_1": "Zoomed.", "item_2": "Tuesday."})

    async def test_a_delegation_without_words_asks_for_them(self):
        peer = await self.go()
        peer.delegate()
        await self.until(lambda: peer.of("session.commentary.append"), "a question")
        self.assertEqual(self.service.desk.asked, [])

    async def test_a_result_is_never_claimed_early(self):
        peer = await self.go()
        peer.heard("Delete the file.")
        peer.delegate()
        await self.until(lambda: self.service.desk.asked, "the request")
        await asyncio.sleep(0.2)
        self.assertEqual(peer.of("session.commentary.append"), [])

    async def test_the_transcript_shows_both_sides(self):
        peer = await self.go()
        peer.heard("Hello there")
        peer.says("Hi. What's up?")
        rows = await self.until(lambda: len(rows := self.service.hub.get("transcript")) >= 2 and rows, "the transcript")
        self.assertEqual([(row["who"], row["text"]) for row in rows[:2]],
                         [("you", "Hello there"), ("jarvis", "Hi. What's up?")])


class Interrupting(Case):
    async def test_the_talk_key_cuts_speech_at_once_and_stops_no_work(self):
        peer = await self.go()
        peer.heard("Do something long.")
        peer.delegate()
        await self.until(lambda: self.service.desk.asked, "the request")
        peer.says("Let me tell you a long story.", samples=16000)
        await self.until(lambda: self.link.audio, "speech")
        before = len(self.link.of("flush"))
        at = time.monotonic()
        self.link.session.key(True)
        await self.until(lambda: len(self.link.of("flush")) > before, "the cut")
        self.assertLess(time.monotonic() - at, 0.1)
        self.assertEqual(self.service.desk.stopped, [])
        count = len(self.link.audio)
        peer.says("", samples=1600)       # the rest of what was cut, still arriving
        await asyncio.sleep(0.15)
        self.assertEqual(len(self.link.audio), count)
        self.link.session.key(False)

    async def test_hush_stops_speech_and_the_next_answer_is_heard(self):
        peer = await self.go()
        peer.says("A long story.", samples=16000)
        await self.until(lambda: self.link.audio, "speech")
        await self.voice.hush()
        await self.until(lambda: self.link.of("flush"), "the cut")
        count = len(self.link.audio)
        await asyncio.sleep(0.6)
        peer.heard("And what about Tuesday?", start=9000)
        peer.says("Tuesday is free.", start=12000)
        await self.until(lambda: len(self.link.audio) > count, "the next answer")

    async def test_speaker_mute_keeps_the_words(self):
        peer = await self.go()
        await self.voice.mute(speaker=True)
        peer.says("The labels are done.")
        await self.until(lambda: any(row["text"] == "The labels are done." for row in self.service.hub.get("transcript")), "words")
        self.assertEqual(self.link.audio, [])


class Telling(Case):
    async def test_a_report_is_spoken_at_a_pause_and_counts_as_heard_after_playback(self):
        peer = await self.go()
        self.link.session.key(True)
        self.service.office.reports.add("The labels are fixed.")
        await asyncio.sleep(0.4)
        self.assertEqual(peer.of("session.commentary.append"), [])      # he is talking
        self.link.session.key(False)
        rows = await self.until(lambda: peer.of("session.commentary.append"), "the report")
        self.assertIsNone(rows[0]["delegation_id"])
        self.assertIn("The labels are fixed.", rows[0]["content"])
        self.assertEqual(len(self.service.office.reports.unread()), 1)
        peer.says("Your labels are fixed.")
        first = await self.until(lambda: self.link.audio and self.link.audio[0], "speech")
        await self.until(lambda: any(row[4] for row in self.link.audio), "the end of the burst")
        self.link.session.played(first[0])
        await self.until(lambda: not self.service.office.reports.unread(), "the report to be heard")

    async def test_a_report_that_was_cut_off_stays_unread(self):
        peer = await self.go()
        self.service.office.reports.add("The labels are fixed.")
        await self.until(lambda: peer.of("session.commentary.append"), "the report")
        peer.says("Your labels", samples=16000)
        await self.until(lambda: self.link.audio, "speech")
        self.link.session.key(True)
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.service.office.reports.unread()), 1)
        self.link.session.key(False)


class Keeping(Case):
    async def test_a_dropped_connection_comes_back_with_the_conversation_and_the_jobs(self):
        peer = await self.go()
        peer.heard("My chart is called Northwind.")
        await self.until(lambda: self.service.hub.get("transcript"), "the words")
        peer.drop()
        await self.until(lambda: len(self.live.peers) == 2 and self.live.peer.of("session.start"), "a new session", timeout=8)
        start = str(self.live.peer.of("session.start")[0])
        self.assertIn("Northwind", start)
        self.assertIn("J1 Chart labels: running", start)

    async def test_it_does_not_reconnect_after_it_was_turned_off(self):
        peer = await self.go()
        peer.drop()
        await self.voice.stop()
        await asyncio.sleep(1.0)
        self.assertLessEqual(len([p for p in self.live.peers if p.open]), 0)

    async def test_the_daily_limit_ends_the_session(self):
        peer = await self.go(usdLimit=0.10)
        peer.usage(30)
        await self.until(lambda: self.service.hub.get("voice")["secondsToday"] == 30, "the count")
        self.assertAlmostEqual(self.service.hub.get("voice")["usdToday"], 0.025, places=3)
        peer.usage(130)
        await self.until(lambda: not peer.open, "the session to end")
        self.assertIn("limit", self.service.hub.get("voice")["note"].lower())
        self.assertTrue(await self.voice.start("cloud"))        # and it won't start again today
        self.assertEqual(len(self.live.peers), 1)

    async def test_a_refused_key_is_plain_words_and_no_loop(self):
        self.prefs.update(cloudAllowed=True)
        write_key(self.settings, "fake-wrong-key")
        await self.voice.start("cloud")
        self.link.session.key(True)
        await self.until(lambda: "key" in self.service.hub.get("voice")["note"].lower(), "the reason")
        refused = self.live.refused
        await asyncio.sleep(1.0)
        self.assertEqual((self.live.refused, refused), (1, 1))
        self.assertNotIn("fake-wrong-key", str(self.service.hub.snapshot()))


if __name__ == "__main__":
    unittest.main()
