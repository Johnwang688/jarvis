"""Cloud voice's parts and the moments that can collide: threads, a second click, a late answer, the daily limit."""

import asyncio
import base64
import json
import logging
import os
from pathlib import Path
from queue import Queue
import random
import secrets
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from fake_live import KEY
from jarvis.v3.voice.link import VoiceLink
from jarvis.v4.brain import Result
from jarvis.v4.prefs import write_key
from jarvis.v4.voice.live import (ASK_AGAIN, CLOSE_S, CUT, DROPPED, GAP_S, LINE_S, MIC_FRAMES, PAUSE_S, RATE, START_S, Outlet,
                                  Player, _refusal, fit)
from jarvis.v4.voice.mode import VoiceMode
from jarvis.v4.voice.usage import RESERVE_S, Usage
from voice2_live_check import FRAME, Case, Link
from windows import v3voice_client as client

TALK = np.full(RATE // 10, 700, dtype=np.int16)


class Clock:
    """The real clock, plus whatever a test skips."""

    def __init__(self):
        self.ahead = 0.0

    def __call__(self):
        return time.monotonic() + self.ahead


class Sink:
    """A link's session side that only keeps what it is given."""

    def __init__(self):
        self.lock, self.events, self.audio = Lock(), [], []

    def on_event(self, kind, **fields):
        with self.lock:
            self.events.append((time.monotonic(), kind, fields))

    def on_audio(self, ident, pcm, rate, first, last):
        with self.lock:
            self.audio.append((time.monotonic(), ident, len(pcm), first, last))


def wait(check, timeout=5):
    end = time.monotonic() + timeout
    while not (value := check()):
        if time.monotonic() > end:
            raise AssertionError("timed out")
        time.sleep(0.005)
    return value


class Parts(unittest.TestCase):
    def outlet(self):
        outlet, owner = Outlet(open_mic=True), object()
        outlet.begin(owner)
        return outlet, owner

    def drain(self, outlet, owner):
        rows = []
        while outlet._items:
            rows.append(outlet.take(owner)["type"].removeprefix("session."))
        return rows

    def test_a_full_microphone_queue_drops_its_oldest_frame(self):
        outlet, owner = self.outlet()
        for n in range(MIC_FRAMES + 5):
            outlet.feed(bytes([n % 256]) * 4)
        self.assertEqual((outlet.dropped, len(outlet._items)), (5, MIC_FRAMES))
        self.assertEqual(outlet._items[0][1], bytes([5]) * 4)
        self.assertEqual(self.drain(outlet, owner), ["input_audio.append"] * (MIC_FRAMES // 10))
        self.assertEqual(outlet._frames, 0)

    def test_mute_keeps_back_what_was_not_sent_yet(self):
        outlet, owner = self.outlet()
        outlet.feed(b"ab")
        outlet.mute(True)
        outlet.feed(b"cd")
        self.assertEqual(self.drain(outlet, owner), ["input_audio.mute"])

    def test_the_talk_key_opens_a_muted_microphone_in_order(self):
        outlet, owner = self.outlet()
        outlet.mute(True)
        outlet.hold(True)
        outlet.feed(b"ab")
        outlet.hold(False)
        outlet.feed(b"cd")
        self.assertEqual(self.drain(outlet, owner),
                         ["input_audio.mute", "input_audio.unmute", "input_audio.append", "input_audio.mute"])

    def test_a_new_connection_gets_the_kept_words_and_no_old_command(self):
        outlet, old = self.outlet()
        outlet.send(old, "session.commentary.append", content="old")
        outlet.feed(b"ab")
        new = object()
        outlet.begin(new)
        self.assertFalse(outlet.send(old, "session.commentary.append", content="late"))
        self.assertIsNone(outlet.take(old))
        self.assertEqual(self.drain(outlet, new), ["input_audio.append"])

    def test_a_new_connection_hears_that_the_microphone_is_muted(self):
        outlet, _old = self.outlet()
        outlet.mute(True)
        new = object()
        outlet.begin(new)
        self.assertEqual(self.drain(outlet, new), ["input_audio.mute"])

    def test_nothing_is_kept_while_no_connection_is_wanted(self):
        outlet, _owner = self.outlet()
        outlet.rest()
        outlet.feed(b"ab")
        self.assertEqual((len(outlet._items), outlet._frames), (0, 0))

    def test_refusals_worth_another_try_are_the_unknown_ones(self):
        for status, code, reason in ((401, "", "key"), (None, "invalid_api_key", "key"), (403, "", "key"),
                                     (429, "insufficient_quota", "money"), (402, "", "money"), (404, "", "model"),
                                     (None, "invalid_model", "model"), (400, "", "setup"), (500, "", "lost"),
                                     (429, "rate_limit_exceeded", "lost"), (None, "", "lost")):
            with self.subTest(status=status, code=code):
                self.assertEqual(_refusal(status, code), reason)

    def test_long_text_ends_with_a_sentence(self):
        self.assertEqual(fit("Short."), "Short.")
        long = "This is one sentence of the answer. " * 200
        self.assertTrue(fit(long).endswith("answer."))
        self.assertLessEqual(len(fit(long)), 1250)
        self.assertTrue(fit("word " * 2000).endswith(" …"))
        self.assertLessEqual(len(fit("好" * 2000)), 340)


class Playing(unittest.TestCase):
    def setUp(self):
        self.told, self.sink, self.source = [], Sink(), object()
        self.player = Player(lambda kind, burst: self.told.append((kind, burst)))
        self.addCleanup(self.player.close)
        self.player.attach(self.sink)
        self.player.begin(self.source)

    def test_speech_is_paced_and_its_end_is_marked_on_audio(self):
        began = time.monotonic()
        self.player.words(self.source, "Three seconds.", 0, 3000)
        for _ in range(30):
            self.player.put(self.source, TALK)
        wait(lambda: self.sink.audio and self.sink.audio[-1][4])
        rows, sent = self.sink.audio, 0
        for at, _ident, size, _first, _last in rows:
            self.assertLess(sent / RATE - (at - began), 1.3)        # the link gives up at 2 s
            sent += size
        self.assertEqual(sum(size for _at, _ident, size, _first, _last in rows[:-1]), 30 * len(TALK))
        self.assertGreater(rows[-1][2], 0)
        self.assertEqual([row[3] for row in rows], [True] + [False] * (len(rows) - 1))
        self.assertEqual({row[1] for row in rows}, {rows[0][1]})
        say = [fields for _at, kind, fields in self.sink.events if kind == "say"]
        self.assertEqual(say, [{"id": rows[0][1], "text": "Three seconds."}])
        self.player.played(rows[0][1])
        self.assertEqual([kind for kind, _burst in self.told], ["began", "played"])
        self.assertFalse(self.player.active)

    def test_a_pause_makes_a_new_burst_with_its_own_id(self):
        self.player.put(self.source, TALK)
        wait(lambda: self.sink.audio and self.sink.audio[-1][4])
        self.player.put(self.source, TALK)
        wait(lambda: len([row for row in self.sink.audio if row[4]]) == 2)
        self.assertEqual(len({row[1] for row in self.sink.audio}), 2)

    def test_nothing_plays_after_a_cut_returns_whatever_arrives_at_that_moment(self):
        for _ in range(20):
            self.player.begin(self.source)      # opens it again after the last round's cut
            began, over = len(self.sink.audio), Event()

            def feed():
                while not over.is_set():
                    self.player.put(self.source, TALK[:160])
                    time.sleep(0.0002)

            feeder = Thread(target=feed)
            feeder.start()
            try:
                wait(lambda: len(self.sink.audio) > began)
                self.player.cut()
                count = len(self.sink.audio)
                time.sleep(0.03)
                self.assertEqual(len(self.sink.audio), count)
                self.assertFalse(self.player.active)
            finally:
                over.set()
                feeder.join()

    def test_cut_speech_stays_cut_until_an_answer_to_something_new_begins(self):
        def says(start, end):
            self.player.words(self.source, "Words.", start, end)
            self.player.put(self.source, TALK)
            return self.player.active

        self.assertTrue(says(1000, 2000))
        self.assertTrue(self.player.cut())
        time.sleep(GAP_S + 0.05)
        self.assertFalse(says(2000, 2500))      # the rest of it, after a pause on the way
        self.assertFalse(says(2700, 3000))      # its next sentence
        self.player.new(self.source, 2900)      # he speaks, and it runs on for a moment
        self.assertFalse(says(3000, 3300))
        self.assertTrue(says(4000, 4500))       # the answer

    def test_an_answer_that_began_before_his_words_were_written_down_is_heard(self):
        self.player.words(self.source, "Old.", 0, 900)
        self.player.put(self.source, TALK)
        self.player.cut()
        self.player.words(self.source, "It is", 3000, 3200)
        self.player.new(self.source, 2000)
        self.player.words(self.source, " Tuesday.", 3200, 3500)
        self.player.put(self.source, TALK)
        self.assertTrue(self.player.active)

    def test_a_second_cut_drops_the_answer_he_was_waiting_for(self):
        def says(start):
            self.player.words(self.source, "Words.", start, start + 500)
            self.player.put(self.source, TALK)
            return self.player.active

        self.assertTrue(says(1000))
        self.assertTrue(self.player.cut())
        self.player.new(self.source, 2000)
        self.assertTrue(self.player.cut())      # before the answer to that began: it is the one he cut
        self.assertFalse(says(3000))
        self.assertFalse(self.player.cut())
        self.player.new(self.source, 4000)
        self.assertTrue(says(5000))

    def test_words_that_the_cut_answer_was_for_do_not_bring_it_back(self):
        self.player.words(self.source, "The answer.", 2000, 2500)
        self.player.put(self.source, TALK)
        self.player.cut()
        self.player.new(self.source, 1000)      # his transcript came late
        self.player.words(self.source, "Its next sentence.", 2700, 3200)
        self.player.put(self.source, TALK)
        self.assertFalse(self.player.active)

    def test_a_result_opens_speech_for_itself_and_not_for_what_was_cut(self):
        self.player.words(self.source, "Old.", 1000, 1500)
        self.player.put(self.source, TALK)
        self.player.cut()
        self.player.words(self.source, "Its next sentence.", 1700, 2200)
        self.player.new(self.source, None)
        self.player.put(self.source, TALK)
        self.assertFalse(self.player.active)
        self.player.words(self.source, "The result.", 2600, 3000)
        self.player.put(self.source, TALK)
        self.assertTrue(self.player.active)

    def test_the_talk_key_between_a_question_and_its_answer_costs_him_nothing(self):
        for _tap in range(2):
            self.player.cut()
        self.player.new(self.source, 1000)
        for _tap in range(2):       # a double tap opens the HUD
            self.assertFalse(self.player.cut())
        self.player.words(self.source, "The answer.", 2000, 2500)
        self.player.put(self.source, TALK)
        self.assertTrue(self.player.active)

    def test_a_cut_before_the_first_sound_of_an_answer_drops_it(self):
        self.player.new(self.source, 1000)
        self.player.words(self.source, "The answer.", 2000, 2500)
        self.player.cut()
        self.player.put(self.source, TALK)
        self.assertFalse(self.player.active)

    def test_an_unmuted_speaker_starts_with_the_next_thing_said(self):
        self.player.words(self.source, "One", 0, 500)
        self.player.put(self.source, TALK)
        self.player.mute(True)
        self.player.words(self.source, " two", 700, 900)
        self.player.mute(False)
        self.player.words(self.source, " three.", 900, 1200)
        self.player.put(self.source, TALK)
        self.assertFalse(self.player.active)
        self.player.words(self.source, "Next.", 1500, 1900)
        self.player.put(self.source, TALK)
        self.assertTrue(self.player.active)

    def test_a_connection_that_was_replaced_is_not_heard(self):
        self.player.begin(object())
        self.player.put(self.source, TALK)
        self.assertFalse(self.player.active)

    def test_a_receipt_that_never_comes_does_not_count_as_playing_for_ever(self):
        clock = Clock()
        player = Player(lambda *_args: None, clock)
        self.addCleanup(player.close)
        player.attach(self.sink)
        player.begin(self.source)
        player.put(self.source, TALK)
        wait(lambda: self.sink.audio and self.sink.audio[-1][4])
        self.assertTrue(player.active)
        clock.ahead += 4
        self.assertFalse(player.active)


class Counting(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="v4-usage-")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "voice" / "usage.json"

    def test_each_day_counts_for_itself_and_survives_a_restart(self):
        day = ["2026-01-01"]
        usage = Usage(self.path, today=lambda: day[0])
        usage.add(60)
        usage.add(30.5)
        self.assertAlmostEqual(usage.usd(), 90.5 * 0.05 / 60)
        self.assertAlmostEqual(Usage(self.path, today=lambda: day[0]).seconds, 90.5)
        day[0] = "2026-01-02"
        self.assertEqual(usage.seconds, 0)
        usage.add(1)
        self.assertEqual(json.loads(self.path.read_text()), {"2026-01-01": 90.5, "2026-01-02": 1})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def usage(self, day="2026-01-05"):
        return Usage(self.path, today=lambda: day)

    def test_a_first_run_counts_from_zero(self):
        usage = self.usage()
        self.assertEqual((usage.seconds, usage.problem()), (0, None))

    def test_a_damaged_file_is_kept_aside_and_closes_the_day_across_restarts(self):
        self.path.parent.mkdir()
        for n, text in enumerate(("", "[]", "{", '{"note": 5}', "[" * 100_000, '{"2026-01-05": -5, "2026-01-02": 7}',
                                  '{"2026-01-05": NaN}'), 1):
            self.path.write_text(text)
            for _start in range(2):
                self.assertIn("damaged", self.usage().problem())
            kept = [path.read_text() for path in self.path.parent.glob("usage.damaged-*.json")]
            self.assertEqual((len(kept), text in kept), (n, True))
            self.assertIsNone(self.usage("2026-01-06").problem())       # a new day counts from zero
        self.path.write_text('{"2026-01-01": -5, "2026-01-02": 7, "2026-01-05": 9}')
        self.assertEqual((self.usage().seconds, self.usage().problem()), (9, None))     # today's own row is fine

    def test_a_damaged_day_that_he_mended_counts_as_mended(self):
        self.path.parent.mkdir()
        self.path.write_text("{")
        usage = self.usage()
        self.assertIn("damaged", usage.problem())
        self.path.unlink()
        self.path.mkdir()               # a file that can't be read, for a moment
        self.assertIsNotNone(usage.problem())
        self.path.rmdir()
        self.path.write_text('{"2026-01-05": 30}')
        self.assertEqual((usage.problem(), usage.seconds), (None, 30))

    def test_the_owner_can_open_a_damaged_day_by_deleting_the_file(self):
        self.path.parent.mkdir()
        self.path.write_text("{")
        usage = self.usage()
        self.assertIn(self.path.name, usage.problem())
        self.path.unlink()
        self.assertIsNone(usage.problem())

    def test_a_file_that_cannot_be_read_is_a_problem_until_it_can(self):
        self.path.mkdir(parents=True)
        usage = self.usage()
        self.assertIn("read", usage.problem())
        usage.add(5)
        self.path.rmdir()
        self.path.write_text('{"2026-01-05": 60}')
        self.assertIsNone(usage.problem())
        self.assertEqual(usage.seconds, 65)

    def test_a_charge_that_cannot_be_saved_is_a_problem_until_it_is(self):
        usage = self.usage()
        usage.add(5)
        with patch("jarvis.v4.voice.usage.os.replace", side_effect=OSError(28, "full")):
            usage.add(7)
            self.assertIn("write", usage.problem())
            self.assertIn("write", self.usage().problem())       # a new start finds out before it costs anything
        self.assertIsNone(usage.problem())
        self.assertEqual(self.usage().seconds, 12)


    def on_disk(self):
        return json.loads(self.path.read_text())

    def test_what_a_connection_may_use_is_on_disk_before_and_corrected_after(self):
        usage, line = self.usage(), object()
        usage.hold(line, 0)
        self.assertEqual((usage.seconds, self.usage().seconds), (0, RESERVE_S))
        for used in range(60):
            usage.hold(line, used)
            self.assertGreaterEqual(self.usage().seconds, used + CLOSE_S)       # it may need that long to end
            self.assertLessEqual(self.usage().seconds, used + RESERVE_S)
        usage.add(58, line, uncounted=2)
        self.assertEqual((usage.seconds, self.usage().seconds), (58, 60 + RESERVE_S))
        usage.settle(line)
        self.assertEqual(self.on_disk(), {"2026-01-05": 58})

    def test_two_connections_hold_their_own_time(self):
        usage = self.usage()
        usage.hold("old", 4)
        usage.hold("new", 0)
        self.assertEqual(self.usage().seconds, 4 + 2 * RESERVE_S)
        usage.settle("old")
        usage.settle("old")
        self.assertEqual(self.usage().seconds, RESERVE_S)

    def test_a_restart_after_a_failed_save_does_not_forget_what_was_used(self):
        usage = self.usage()
        usage.hold("line", 0)
        with patch("jarvis.v4.voice.usage.os.replace", side_effect=OSError(28, "full")):
            usage.add(5, "line")
            self.assertIn("write", usage.problem())
            usage.settle("line")
        self.assertGreaterEqual(self.usage().seconds, 5)        # and the disk has space again

    def test_time_held_over_midnight_moves_to_the_new_day(self):
        day = ["2026-01-05"]
        usage = Usage(self.path, today=lambda: day[0])
        usage.hold("line", 0)
        day[0] = "2026-01-06"
        usage.hold("line", 1)
        self.assertEqual(self.on_disk(), {"2026-01-06": 1 + RESERVE_S})

    def test_a_damaged_day_stays_damaged_whatever_is_held(self):
        self.path.parent.mkdir()
        self.path.write_text("{")
        usage = self.usage()
        usage.hold("line", 0)
        self.assertIn("damaged", usage.problem())
        self.assertEqual(self.on_disk(), {"2026-01-05": None})


class Cloud(Case):
    """`Case` with a clock that can jump ahead."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = Clock()
        self.voice = self.mode()

    def mode(self, **options):
        voice = VoiceMode(self.service, clock=self.clock,
                          **{"link_factory": self.voice._link_factory, **options})
        self.addAsyncCleanup(voice.close)
        return voice

    def note(self):
        return self.service.hub.get("voice")["note"]

    def state(self):
        return self.service.hub.get("voice")["state"]

    def notes_to(self, peer, kind="commentary"):
        return [event["content"] for event in peer.of(f"session.{kind}.append") if event["content"]]

    async def ask(self, peer, words, ident="item_1", start=0):
        count = len(self.service.desk.asked)
        peer.heard(words, start=start)
        peer.delegate(ident)
        await self.until(lambda: len(self.service.desk.asked) > count, "the request")
        return self.service.desk.asked[-1]


class SlowLink(Link):
    """A link that takes a moment to come up."""

    def start(self):
        time.sleep(0.3)
        return True


class Switching(Cloud):
    def allow(self):
        self.prefs.update(cloudAllowed=True)
        write_key(self.settings, KEY)

    def slow(self):
        def factory(session_factory):
            self.links.append(SlowLink(session_factory))
            return self.links[-1]

        self.allow()
        self.voice = self.mode(link_factory=factory)

    async def test_a_stop_during_a_start_wins(self):
        self.slow()
        starting = asyncio.ensure_future(self.voice.start("cloud"))
        await self.until(lambda: self.links, "the start to be on its way")
        await self.voice.stop()
        self.assertIn("turned off", await starting)
        voice = self.service.hub.get("voice")
        self.assertEqual((voice["on"], voice["state"], self.service.awareness.on), (False, "off", False))
        self.assertTrue(self.link.closed)
        await asyncio.sleep(0.2)
        self.assertEqual([peer for peer in self.live.peers if peer.open], [])

    async def test_a_start_after_that_stop_works(self):
        self.slow()
        first = asyncio.ensure_future(self.voice.start("cloud"))
        await self.until(lambda: self.links, "the start to be on its way")
        _, again = await asyncio.gather(self.voice.stop(), self.voice.start("cloud"))
        self.assertIsNone(again)
        self.assertIn("turned off", await first)
        await self.until(lambda: self.state() == "ready", "voice")
        self.assertEqual([link.closed for link in self.links], [True, False])

    async def test_two_starts_make_one_voice(self):
        self.slow()
        self.assertEqual(await asyncio.gather(*(self.voice.start("cloud") for _ in range(3))), [None] * 3)
        await self.until(lambda: self.state() == "ready", "voice")
        await self.hold()
        self.assertEqual((len(self.links), len(self.live.peers)), (1, 1))

    async def test_two_starts_load_the_local_engines_once(self):
        made = []

        def build(host, *, clock):
            made.append(host)
            time.sleep(0.2)
            return Quiet(host)

        self.voice = self.mode(local_factory=build)
        self.assertEqual(await asyncio.gather(*(self.voice.start("local") for _ in range(3))), [None] * 3)
        self.assertEqual((len(made), len(self.links)), (1, 1))

    async def test_closing_during_a_start_leaves_nothing_and_stays_closed(self):
        self.slow()
        starting = asyncio.ensure_future(self.voice.start("cloud"))
        await self.until(lambda: self.links, "the start to be on its way")
        await asyncio.gather(self.voice.close(), self.voice.stop())
        self.assertTrue(await starting)
        self.assertTrue(await self.voice.start("cloud"))
        self.assertEqual((len(self.links), self.link.closed), (1, True))

    async def test_a_link_that_cannot_open_is_a_plain_sentence(self):
        class Shut(Link):
            def start(self):
                return False

            def status(self):
                return {"listening": False, "connected": False, "reason": "key_missing"}

        self.allow()
        voice = self.mode(link_factory=Shut)
        self.assertIn("jarvis voice setup", await voice.start("cloud"))
        self.assertEqual((self.state(), self.live.peers), ("off", []))

    async def test_both_sides_can_mute_at_once_and_the_page_shows_what_is_true(self):
        await self.go()
        session = self.link.session
        muter = Thread(target=session.set_mute, args=(False, True))
        muter.start()
        await self.voice.mute(mic=True)
        muter.join()
        muted = lambda: tuple(self.service.hub.get("voice")[key] for key in ("micMuted", "speakerMuted"))
        await self.until(lambda: muted() == (True, True), "both")
        session.set_mute(True, True)        # the pop-up mutes the microphone as well, then unmutes it
        session.set_mute(False, True)
        await self.until(lambda: muted() == (False, True), "the pop-up's unmute")
        await self.voice.mute(speaker=False)
        self.assertEqual(muted(), (False, True))        # the window drops the sound itself, so only it can undo that
        session.set_mute(False, False)
        await self.until(lambda: muted() == (False, False), "the last switch")

    def muted(self):
        return tuple(self.service.hub.get("voice")[key] for key in ("micMuted", "speakerMuted"))

    async def test_a_mute_outlives_a_switch_of_engine_and_ends_with_his_own_off(self):
        made = []

        def build(host, *, clock):
            made.append(Quiet(host))
            return made[-1]

        self.voice = self.mode(local_factory=build)
        peer = await self.go(usdLimit=0.10)
        await self.voice.mute(mic=True)
        await asyncio.to_thread(self.link.session.set_mute, False, True)     # and the speaker, in the pop-up
        await self.until(lambda: self.muted() == (True, True), "both")
        peer.usage(130)
        await self.until(lambda: made and self.service.hub.get("voice")["engine"] == "local", "the local voice")
        await asyncio.sleep(0.05)
        self.assertEqual((made[0].mutes[0], made[0].mutes[-1], self.muted()), ((True, True),) * 3)
        self.prefs.update(usdLimit=1.0)
        self.assertIsNone(await self.voice.start("cloud"))      # a switch he asks for is no unmute either
        await self.hold()
        await self.until(lambda: self.live.peer.of("session.input_audio.mute"), "the mute at the other end")
        self.assertEqual(self.muted(), (True, True))
        await self.voice.stop()
        self.assertEqual(self.muted(), (False, False))
        self.assertIsNone(await self.voice.start("local"))
        self.assertEqual((made[-1].mutes[-1], self.muted()), ((False, False), (False, False)))

    async def test_a_popup_that_goes_away_takes_no_mute_with_it(self):
        peer = await self.go()
        session = self.link.session
        await asyncio.to_thread(session.set_mute, True, False)
        await self.until(lambda: self.muted() == (True, False), "the mute")
        await asyncio.to_thread(session.stop)
        await self.until(lambda: not peer.open, "the rest")
        self.assertEqual(self.muted(), (True, False))
        await asyncio.to_thread(self.link.launch_helper)
        await self.hold()
        self.assertEqual(len(self.live.peers), 2)
        self.link.session.feed(FRAME, None)
        await asyncio.sleep(0.1)
        self.assertEqual((self.live.peer.audio, self.muted()), (b"", (True, False)))

    async def test_rows_go_to_the_popup_and_its_buttons_to_the_service(self):
        await self.go()
        hub = self.service.hub
        hub.set("jobs", [{"id": "J1", "title": "Chart labels", "state": "running"},
                         {"id": "J2", "title": "Done already", "state": "finished"},
                         {"id": "J3", "title": "Which colour", "state": "needs-you"}])
        hub.set("approvals", [{"id": "A1", "summary": "Send the form"}])
        rows = await self.until(lambda: next((row for row in self.link.of("panel") if row["approvals"]), None), "rows")
        self.assertEqual([row["id"] for row in rows["jobs"]], ["J3", "J1"])
        self.assertEqual(rows["approvals"], [{"id": "A1", "summary": "Send the form"}])
        for do in ("open", "approve", "withdraw", "stop"):
            await asyncio.to_thread(self.link.session.action, do, "J1")
        await self.until(lambda: len(self.commands) == 3, "the commands")
        self.assertEqual([do for do, _fields in self.commands], ["open", "withdraw", "stop"])


class Asking(Cloud):
    async def test_two_hand_overs_at_once_are_one_request(self):
        peer = await self.go()
        peer.heard("Zoom in on the chart.")
        peer.delegate("item_1")
        peer.delegate("item_2")
        await self.until(lambda: self.service.desk.asked, "the request")
        await asyncio.sleep(0.5)
        self.assertEqual(len(self.service.desk.asked), 1)
        self.assertEqual(self.notes_to(peer), [])

    async def test_the_words_that_come_with_an_answer_are_not_handed_over_twice(self):
        peer = await self.go()
        task = await self.ask(peer, "Zoom in.")
        task.done.set_result(Result("done", "Zoomed."))
        await self.until(lambda: self.notes_to(peer) == ["Zoomed."], "the answer")
        peer.delegate("item_2")
        await self.until(lambda: len(self.notes_to(peer)) == 2, "a question")
        self.assertEqual(len(self.service.desk.asked), 1)

    async def test_bare_stop_stops_the_desk_and_is_no_request(self):
        peer = await self.go()
        await self.ask(peer, "Fill in the form.")
        peer.heard("Jarvis, stop.", start=5000)
        peer.delegate("item_2")
        await self.until(lambda: self.service.desk.stopped, "the stop")
        await asyncio.sleep(1.2)
        self.assertEqual((self.service.desk.stopped, len(self.service.desk.asked)), (["T1"], 1))
        self.assertIn("said stop", " ".join(self.notes_to(peer, "thinking")))

    async def test_bare_stop_needs_no_model_to_agree(self):
        peer = await self.go()
        await self.ask(peer, "Fill in the form.")
        peer.heard("Cancel that.", start=5000)
        at = time.monotonic()
        await self.until(lambda: self.service.desk.stopped, "the stop")
        self.assertLess(time.monotonic() - at, 0.8)

    async def test_stop_with_only_jobs_running_stops_none(self):
        peer = await self.go()
        self.service.hub.set("jobs", [{"id": "J1", "title": "Chart labels", "state": "running"}])
        peer.heard("Stop.")
        await asyncio.sleep(0.8)
        self.assertEqual((self.service.desk.stopped, self.commands), ([], []))

    def rows(self, *ids):
        asked = [{"id": id, "kind": "desk", "text": "A request", "state": "working"} for id in ids]
        self.service.hub.set("tasks", asked + [{"id": "M1", "kind": "manager", "text": "A job", "state": "working"},
                                               {"id": "T90", "kind": "desk", "text": "Over", "state": "done"}])

    async def test_stop_ends_only_his_newest_spoken_request(self):
        peer = await self.go()
        self.rows("T70", "T71")     # typed
        await self.ask(peer, "Fill in the form.")
        await self.ask(peer, "Zoom in.", "item_2")
        newest = await self.ask(peer, "Read this.", "item_3")
        newest.done.set_result(Result("done", "Read."))
        await self.until(lambda: self.notes_to(peer), "the answer")
        peer.heard("Stop.", start=9000)
        await self.until(lambda: self.service.desk.stopped, "the stop")
        self.clock.ahead += 1
        peer.heard("Stop.", start=11000)        # said twice, meant once
        await asyncio.sleep(0.8)
        self.assertEqual((self.service.desk.stopped, len(self.service.desk.asked)), (["T2"], 3))

    async def test_stop_ends_the_only_typed_request(self):
        peer = await self.go()
        self.rows("T70")
        peer.heard("Stop.")
        await self.until(lambda: self.service.desk.stopped, "the stop")
        self.assertEqual((self.service.desk.stopped, self.service.desk.asked), (["T70"], []))

    async def test_stop_that_could_mean_two_typed_requests_is_a_question_for_the_desk(self):
        peer = await self.go()
        self.rows("T70", "T71")
        peer.heard("Stop.")
        task = await self.until(lambda: self.service.desk.asked and self.service.desk.asked[0], "the request")
        peer.delegate("item_1")
        await asyncio.sleep(0.6)
        self.assertEqual((task.text, self.service.desk.stopped, len(self.service.desk.asked)), ("Stop.", [], 1))
        self.assertIn("which", task.context)
        task.done.set_result(Result("done", "The form or the chart?"))
        await self.until(lambda: self.notes_to(peer) == ["The form or the chart?"], "the question")

    async def test_stop_before_a_request_reached_the_desk_drops_that_one(self):
        peer = await self.go()
        self.rows("T70")
        slow = asyncio.Event()

        async def line(wait_s=0.4):
            await slow.wait()
            return ""

        self.service.awareness.line = line
        peer.heard("Fill in the form.")
        peer.delegate("item_1")
        peer.says("On it.", start=1000)
        await self.until(lambda: len(self.service.hub.get("transcript")) == 2, "both lines")
        peer.heard("Stop.", start=2000)
        await asyncio.sleep(0.6)
        slow.set()
        await asyncio.sleep(0.6)
        self.assertEqual((self.service.desk.asked, self.service.desk.stopped, self.notes_to(peer)), ([], [], []))

    async def test_a_bare_stop_cuts_speech_without_waiting_for_more_words(self):
        peer = await self.go()
        peer.says("Let me tell you a long story.", samples=5 * RATE, start=1000)
        await self.until(lambda: self.link.audio, "speech")
        flushes, at = len(self.link.of("flush")), time.monotonic()
        peer.heard("Stop.", start=1400)
        await self.until(lambda: len(self.link.of("flush")) > flushes, "the cut")
        self.assertLess(time.monotonic() - at, 0.2)
        count = len(self.link.audio)
        peer.says("And then", start=2000)
        await asyncio.sleep(0.5)
        self.assertEqual((len(self.link.audio), self.service.desk.stopped), (count, []))

    async def test_words_that_were_answered_are_no_request_later(self):
        peer = await self.go()
        peer.heard("Delete the old file.")
        peer.says("I would keep it.", start=1000)
        await self.until(lambda: len(self.service.hub.get("transcript")) == 2, "both lines")
        self.clock.ahead += LINE_S
        peer.delegate("item_1")
        await self.until(lambda: self.notes_to(peer), "a question")
        self.assertEqual((self.notes_to(peer), self.service.desk.asked), ([ASK_AGAIN], []))
        peer.heard("Delete the new one.", start=5000)
        peer.says("Not that one either.", start=6000)
        await self.until(lambda: len(self.service.hub.get("transcript")) == 4, "the next lines")
        self.clock.ahead += LINE_S
        self.assertEqual((await self.ask(peer, "Zoom in.")).text, "Zoom in.")

    async def lines(self, count):
        await self.until(lambda: len(self.service.hub.get("transcript")) >= count, f"line {count}")

    async def test_a_new_request_right_after_a_short_reply_leaves_the_answered_question_out(self):
        peer = await self.go()
        peer.heard("Is it raining?")
        peer.says("No.", start=700)
        await self.lines(2)
        task = await self.ask(peer, "Zoom in.", start=1300)
        self.assertEqual(task.text, "Zoom in.")
        self.assertIn("already dealt with", task.context)
        self.assertIn("Owner: Is it raining?\nJarvis: No.\nOwner: Zoom in.", task.context)

    async def test_words_after_a_short_on_it_are_the_request_and_the_earlier_ones_its_context(self):
        peer = await self.go()
        peer.heard("Open the chart.")
        peer.says("On it.", start=500)
        await self.lines(2)
        task = await self.ask(peer, "And zoom in.", start=1100)
        self.assertEqual(task.text, "And zoom in.")
        self.assertIn("Owner: Open the chart.", task.context)

    async def test_the_last_words_of_a_sentence_can_come_after_the_reply_to_it(self):
        peer = await self.go()
        peer.heard("Is it")
        peer.says("No.", start=700)
        await self.lines(2)
        peer.heard(" raining?", start=200)      # before the reply on the timeline, after it on the wire
        await self.lines(3)
        self.assertEqual((await self.ask(peer, "Zoom in.", start=1300)).text, "Zoom in.")
        peer.heard("Open the", start=5000)
        peer.says("Sure.", start=5600)
        await self.lines(4)
        self.assertEqual((await self.ask(peer, " chart.", "item_2", start=5200)).text, "Open the chart.")

    async def test_each_of_two_answered_requests_goes_alone(self):
        peer = await self.go()
        peer.heard("Is it raining?")
        peer.says("No.", start=700)
        peer.heard("Zoom in.", start=1300)
        peer.says("On it.", start=1800)
        await self.lines(4)
        peer.delegate("item_1")
        await self.until(lambda: self.service.desk.asked, "the request")
        self.assertEqual(self.service.desk.asked[0].text, "Zoom in.")

    async def test_an_on_it_after_the_delegation_takes_no_words_from_it(self):
        peer = await self.go()
        peer.heard("Open the chart.")
        peer.delegate("item_1")
        await self.until(lambda: self.voice._engine._handing, "the hand-over")
        peer.says("On it.", start=500)
        peer.heard("And zoom in.", start=1100)
        await self.until(lambda: self.service.desk.asked, "the request")
        self.assertEqual(self.service.desk.asked[0].text, "Open the chart. And zoom in.")

    async def test_an_acknowledgment_before_the_delegation_does_not_use_up_the_words(self):
        peer = await self.go()
        peer.heard("Zoom in.")
        peer.says("On it.", start=1000)
        await self.until(lambda: len(self.service.hub.get("transcript")) == 2, "both lines")
        peer.delegate("item_1")
        await self.until(lambda: self.service.desk.asked, "the request")
        self.assertEqual(self.service.desk.asked[0].text, "Zoom in.")

    async def test_a_murmur_in_the_middle_does_not_cut_his_sentence_in_half(self):
        peer = await self.go()
        peer.heard("Open the chart")
        peer.says("Mm-hmm.", start=300)
        await self.until(lambda: len(self.service.hub.get("transcript")) == 2, "both lines")
        self.assertEqual((await self.ask(peer, " and zoom in.")).text, "Open the chart and zoom in.")

    async def test_words_from_a_lost_connection_are_no_request_on_the_next(self):
        peer = await self.go()
        peer.heard("Delete the")
        await self.until(lambda: self.service.hub.get("transcript"), "the words")
        peer.drop()
        await self.until(lambda: len(self.live.peers) == 2 and self.state() == "ready", "a new connection")
        peer = self.live.peer
        peer.delegate("item_2")
        await self.until(lambda: len(self.notes_to(peer)) == 2, "a question")
        self.assertEqual((self.notes_to(peer), self.service.desk.asked), ([DROPPED, ASK_AGAIN], []))

    async def test_a_connection_lost_during_a_hand_over_asks_again_instead_of_acting(self):
        peer = await self.go()
        peer.heard("Delete the")
        peer.delegate("item_1")
        await self.until(lambda: self.voice._engine._handing, "the hand-over")
        peer.drop()
        await self.until(lambda: len(self.live.peers) == 2 and self.notes_to(self.live.peer), "a question")
        self.assertEqual((self.notes_to(self.live.peer), self.service.desk.asked), ([ASK_AGAIN], []))

    async def test_a_lost_hand_over_leaves_the_words_said_since_alone(self):
        peer, gate, window = await self.go(), asyncio.Event(), self.voice.window

        async def slow():
            await gate.wait()
            return await window()

        with patch.object(self.voice, "window", slow):
            peer.heard("Delete the")
            peer.delegate("item_1")
            await self.until(lambda: self.voice._engine._handing, "the hand-over")
            peer.drop()
            await self.until(lambda: len(self.live.peers) == 2 and self.voice._engine._up(), "a new connection")
            peer = self.live.peer
            peer.heard("Open the chart.")
            await self.until(lambda: self.voice._engine._fresh, "the new words")
            gate.set()
            await self.until(lambda: self.notes_to(peer) == [ASK_AGAIN], "a question")
        peer.delegate("item_2")
        await self.until(lambda: self.service.desk.asked, "the request")
        self.assertEqual([task.text for task in self.service.desk.asked], ["Open the chart."])

    async def test_a_sentence_with_stop_in_it_is_a_request(self):
        peer = await self.go()
        await self.ask(peer, "Fill in the form.")
        task = await self.ask(peer, "Stop the music in the other window.", "item_2")
        self.assertIn("music", task.text)
        self.assertEqual(self.service.desk.stopped, [])

    async def test_an_answer_after_a_reconnect_belongs_to_no_delegation(self):
        peer = await self.go()
        task = await self.ask(peer, "Fill in the form.")
        peer.drop()
        await self.until(lambda: len(self.live.peers) == 2 and self.state() in ("ready", "working"), "a new connection")
        task.done.set_result(Result("failed", reason="process_failed"))
        rows = await self.until(lambda: self.live.peer.of("session.commentary.append"), "the answer")
        self.assertEqual((rows[0]["delegation_id"], rows[0]["content"]),
                         (None, "Claude stopped working twice. Try again."))

    async def test_an_answer_during_the_gap_waits_for_the_new_connection(self):
        peer = await self.go()
        task = await self.ask(peer, "Fill in the form.")
        peer.drop()
        await self.until(lambda: self.state() == "starting", "the loss")
        task.done.set_result(Result("done", "It is filled in."))
        await self.until(lambda: len(self.live.peers) == 2 and self.notes_to(self.live.peer), "the answer")
        self.assertEqual(self.notes_to(self.live.peer), ["It is filled in."])

    async def test_failed_and_stopped_work_is_told(self):
        peer = await self.go()
        for n, (end, said) in enumerate(((Result("failed", reason="time_limit"), "That took too long, so I stopped."),
                                         (Result("stopped", reason="stopped"), "Stopped."),
                                         (RuntimeError("private detail"), "ended without an answer")), 1):
            task = await self.ask(peer, f"Request number {n}.", f"item_{n}")
            task.done.set_exception(end) if isinstance(end, Exception) else task.done.set_result(end)
            await self.until(lambda: len(self.notes_to(peer)) == n, "the answer")
            self.assertIn(said, self.notes_to(peer)[-1])
        self.assertNotIn("private detail", str(peer.events))

    async def test_running_work_is_told_silently_and_only_when_it_changed(self):
        peer = await self.go()
        self.service.hub.set("jobs", [{"id": "J1", "title": "Chart labels", "state": "running"}])
        await self.until(lambda: self.notes_to(peer, "thinking"), "the news")
        for n in range(20):
            self.service.hub.set("jobs", [{"id": "J1", "title": f"Chart labels {n}", "state": "running"}])
            await asyncio.sleep(0.02)
        self.assertEqual(len(self.notes_to(peer, "thinking")), 1)
        self.clock.ahead += 2
        await self.until(lambda: len(self.notes_to(peer, "thinking")) == 2, "the latest")
        self.assertIn("labels 19", self.notes_to(peer, "thinking")[-1])
        self.assertEqual(self.notes_to(peer), [])


class Losing(Cloud):
    async def test_it_gives_up_after_its_tries_and_the_talk_key_starts_again(self):
        peer = await self.go()
        attempts = []

        def refuse(*_args, **_fields):
            attempts.append(self.clock())
            raise ConnectionRefusedError

        engine = self.voice._engine
        engine._connect, works = refuse, engine._connect
        loop = asyncio.get_running_loop()
        real, delays = loop.call_later, []

        def soon(delay, work, *args):       # the retries, without their seconds
            if getattr(work, "__name__", "") == "again":
                delays.append(delay)
                delay = 0.01
            return real(delay, work, *args)

        loop.call_later = soon
        self.addCleanup(setattr, loop, "call_later", real)
        peer.drop()
        await self.until(lambda: self.state() == "error", "the end of trying")
        self.assertEqual((delays, len(attempts)), ([0.5, 1], 2))
        self.assertIn("can't be reached", self.note())
        self.assertFalse(self.service.awareness.on)
        engine._connect = works
        self.link.session.key(True)
        await self.until(lambda: engine._sock is not None, "an attempt")
        self.link.session.feed(FRAME, None)     # said while the connection is on its way
        self.link.session.key(False)
        await self.until(lambda: len(self.live.peers) == 2 and self.live.peer.audio, "the words")
        await self.until(lambda: self.state() == "ready", "voice")
        self.assertEqual(self.note(), "")
        self.assertTrue(self.service.awareness.on)

    async def test_a_refused_setup_is_told_once_and_not_tried_again(self):
        self.prefs.update(cloudAllowed=True)
        write_key(self.settings, KEY)
        for kind, code, word in (("invalid_request_error", "invalid_model", "model"),
                                 ("invalid_request_error", "bad_voice", "settings"),
                                 ("insufficient_quota", "insufficient_quota", "credit")):
            self.live.start_error = {"type": kind, "code": code, "message": "secret text"}
            count = len(self.live.peers)
            self.assertIsNone(await self.voice.start("cloud"))
            self.link.session.key(True)
            await self.until(lambda: word in self.note(), word)
            self.link.session.key(False)
            await asyncio.sleep(0.8)
            self.assertEqual((len(self.live.peers), self.state()), (count + 1, "error"))
            self.assertNotIn("secret text", str(self.service.hub.snapshot()))

    async def test_a_new_connection_knows_the_conversation_and_the_work(self):
        peer = await self.go()
        peer.heard("Hello there")
        peer.says("Hi.")
        await self.until(lambda: len(self.service.hub.get("transcript")) == 2, "the lines")
        peer.drop()
        await self.until(lambda: len(self.live.peers) == 2 and self.live.peer.of("session.start"), "a new connection")
        rows = self.live.peer.of("session.start")[0]["session"]["input"]
        self.assertEqual([(row["role"], row["content"][0]["type"]) for row in rows],
                         [("developer", "input_text"), ("user", "input_text"), ("assistant", "output_text")])
        self.assertIn("Chart labels", rows[0]["content"][0]["text"])
        self.assertEqual(rows[1]["content"][0]["text"], "Hello there")

    async def test_an_idle_connection_closes_and_the_talk_key_opens_it(self):
        peer = await self.go()
        self.clock.ahead += self.prefs.get()["idleSeconds"] + 1
        await self.until(lambda: not peer.open, "the rest")
        self.assertIn("costs nothing", self.note())
        self.link.session.feed(FRAME, None)
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.live.peers), 1)       # an open microphone alone opens nothing
        self.link.session.key(True)
        for _ in range(5):
            self.link.session.feed(FRAME, None)
        await self.until(lambda: len(self.live.peers) == 2 and len(self.live.peer.audio) == 5 * 640, "the kept words")
        self.link.session.key(False)

    async def test_running_work_keeps_no_connection_open_and_its_answer_opens_one(self):
        peer = await self.go()
        task = await self.ask(peer, "Fill in the form.")
        self.clock.ahead += self.prefs.get()["idleSeconds"] + 1
        await self.until(lambda: not peer.open, "the rest")
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.live.peers), 1)
        task.done.set_result(Result("done", "The form is filled in."))
        await self.until(lambda: len(self.live.peers) == 2 and self.notes_to(self.live.peer), "the answer")
        self.assertEqual(self.notes_to(self.live.peer), ["The form is filled in."])


class Spending(Cloud):
    async def test_its_own_clock_holds_the_limit_when_no_totals_come(self):
        peer = await self.go(usdLimit=0.10)
        self.clock.ahead += 121
        await self.until(lambda: not peer.open, "the end")
        self.assertIn("limit", self.note().lower())

    async def test_time_on_a_dropped_connection_is_counted_and_totals_are_not_added_up(self):
        peer = await self.go()
        peer.usage(10)
        peer.usage(20)
        peer.usage(20)
        seconds = lambda: self.service.hub.get("voice")["secondsToday"]
        await self.until(lambda: seconds() == 20, "the total")
        self.clock.ahead += 50
        peer.drop()
        await self.until(lambda: seconds() >= 50, "the rest of it")
        self.assertLess(seconds(), 60)

    async def test_the_last_total_counts_after_stop(self):
        peer = await self.go()
        peer.seconds = 42.0         # told only in the goodbye
        await self.voice.stop()
        self.assertEqual(self.service.hub.get("voice")["secondsToday"], 42)
        self.assertEqual(sum(json.loads(self.settings.usage_file.read_text()).values()), 42)

    async def test_cloud_voice_does_not_start_on_a_count_it_cannot_trust(self):
        self.prefs.update(cloudAllowed=True)
        write_key(self.settings, KEY)
        self.settings.usage_file.write_text("{")
        self.voice = self.mode()
        self.assertIn("damaged", await self.voice.start("cloud"))
        self.assertEqual((self.live.peers, self.links), ([], []))

    async def test_a_charge_that_cannot_be_saved_ends_cloud_voice(self):
        peer = await self.go()
        with patch("jarvis.v4.voice.usage.os.replace", side_effect=OSError(28, "full")):
            peer.usage(25)
            await self.until(lambda: not peer.open, "the end")
            self.assertIn("write", self.note())
            self.assertIn("write", await self.voice.start("cloud"))
        self.assertEqual(len(self.live.peers), 1)

    def on_disk(self):
        return sum(json.loads(self.settings.usage_file.read_text()).values())

    async def test_a_crash_at_any_moment_leaves_no_time_out_of_the_file(self):
        await self.go()
        for _ in range(12):         # and no total comes from the other side
            self.clock.ahead += 1
            used = self.clock() - self.voice._engine._sock.started_at
            await asyncio.sleep(0.15)
            self.assertGreaterEqual(self.on_disk(), used)
            self.assertLess(self.on_disk(), max(used, START_S) + RESERVE_S + 2)
        await self.voice.stop()

    async def test_a_restart_after_a_failed_save_still_knows_the_last_charges(self):
        peer = await self.go(usdLimit=1.0)
        peer.usage(40)
        await self.until(lambda: self.service.hub.get("voice")["secondsToday"] == 40, "the count")
        with patch("jarvis.v4.voice.usage.os.replace", side_effect=OSError(28, "full")):
            peer.usage(44)
            await self.until(lambda: not peer.open, "the end")
            await self.voice.close()
        self.voice = self.mode()
        self.assertGreaterEqual(self.voice.usage.seconds, 44)

    async def test_no_connection_opens_when_its_time_cannot_be_written_down_first(self):
        peer = await self.go()
        with patch("jarvis.v4.voice.usage.os.replace", side_effect=OSError(28, "full")):
            peer.drop()
            await self.until(lambda: "write" in self.note(), "the reason")
        self.assertEqual(len(self.live.peers), 1)

    async def test_a_higher_limit_lets_it_run_again(self):
        peer = await self.go(usdLimit=0.10)
        peer.usage(130)
        await self.until(lambda: not peer.open, "the end")
        self.prefs.update(usdLimit=1.0)
        self.assertIsNone(await self.voice.start("cloud"))
        await self.hold()
        await self.until(lambda: self.state() == "ready" and not self.note(), "voice")

    def local(self, made):
        """A local engine that only says that it runs."""
        def build(host, *, clock):
            made.append(host)
            engine = Quiet(host)
            return engine
        return build

    async def test_the_local_voice_takes_over_at_the_limit(self):
        made = []
        self.voice = self.mode(local_factory=self.local(made))
        peer = await self.go(usdLimit=0.10)
        peer.usage(130)
        await self.until(lambda: made and self.service.hub.get("voice")["engine"] == "local", "the local voice")
        self.assertTrue(any("limit" in row["text"] for row in self.service.hub.get("transcript")))
        await self.until(lambda: not peer.open, "the end")

    async def test_a_stop_wins_over_the_take_over(self):
        made = []
        self.voice = self.mode(local_factory=self.local(made))
        peer = await self.go(usdLimit=0.10)
        self.voice.spent(130)
        engine = self.voice._engine
        await self.until(lambda: engine._ended, "the limit")
        await self.voice.stop()
        await asyncio.sleep(0.3)
        voice = self.service.hub.get("voice")
        self.assertEqual((voice["on"], voice["engine"], peer.open), (False, None, False))


class Quiet:
    name = "local"

    def __init__(self, host):
        self.host, self.mutes = host, []

    def set_mute(self, *mutes):
        self.mutes.append(mutes)

    def session(self, *, on_event, on_audio):
        return self

    async def close(self):
        pass

    def can_tell(self, *, asked=False):
        return False

    def unfinished(self):
        return [], []

    def _nothing(self, *_args, **_fields):
        pass

    start = stop = detach = event = wake = silence = hush = _nothing


class Reporting(Cloud):
    def report(self, text="The labels are fixed."):
        self.service.office.reports.add(text)

    def heard(self):
        return [row["heard"] for row in self.service.office.reports.rows]

    async def speak(self, peer, words, samples=1600, start=0):
        """Speech, up to its last piece. Returns its id."""
        done = len([row for row in self.link.audio if row[4]])
        peer.says(words, samples=samples, start=start)
        await self.until(lambda: len([row for row in self.link.audio if row[4]]) > done, "the last piece")
        return self.link.audio[-1][0]

    async def test_a_cut_report_waits_for_his_next_words(self):
        peer = await self.go()
        self.report()
        await self.until(lambda: len(self.notes_to(peer)) == 1, "the report")
        peer.says("The labels are", samples=16000)
        await self.until(lambda: self.link.audio, "speech")
        self.link.session.key(True)
        self.link.session.key(False)
        await self.until(lambda: CUT in self.notes_to(peer, "instructions"), "the cut")
        await asyncio.sleep(1.3)
        self.assertEqual((len(self.notes_to(peer)), self.heard()), (1, [False]))
        peer.heard("Sorry, go on.", start=9000)
        await self.until(lambda: len(self.notes_to(peer)) == 2, "the report again")
        self.link.session.played(await self.speak(peer, "The labels are fixed.", start=10000))
        await self.until(lambda: self.heard() == [True], "the receipt")

    async def test_a_report_cut_in_its_second_part_stays_unread(self):
        peer = await self.go()
        self.report()
        await self.until(lambda: self.notes_to(peer), "the report")
        self.link.session.played(await self.speak(peer, "The labels are fixed."))
        peer.says("But one test still fails.", samples=RATE, start=1500)
        await self.until(lambda: len(self.link.of("say")) == 2, "the second part")
        self.link.session.key(True)
        await self.until(lambda: CUT in self.notes_to(peer, "instructions"), "the cut")
        self.clock.ahead += PAUSE_S
        await asyncio.sleep(0.3)
        self.assertEqual(self.heard(), [False])
        self.link.session.key(False)

    async def test_a_cut_between_two_parts_drops_the_second(self):
        for cut in ("key", "mute"):
            with self.subTest(cut=cut):
                peer = await self.go()
                self.report()
                await self.until(lambda: self.notes_to(peer), "the report")
                self.link.session.played(await self.speak(peer, "The labels are fixed."))
                self.link.session.key(True) if cut == "key" else self.link.session.set_mute(False, True)
                count = len(self.link.audio)
                peer.says("But one test still fails.", samples=RATE, start=1500)
                await asyncio.sleep(0.3)
                self.link.session.key(False)
                self.clock.ahead += PAUSE_S
                await asyncio.sleep(0.3)
                self.assertEqual((self.heard()[-1], len(self.link.audio)), (False, count))
                self.service.office.reports.rows.clear()
                await self.voice.stop()

    async def test_sound_from_a_cut_answer_never_comes_back(self):
        peer = await self.go()
        peer.says("A long story", samples=RATE, start=1000)
        await self.until(lambda: self.link.audio, "speech")
        self.link.session.key(True)
        self.link.session.key(False)
        count = len(self.link.audio)
        self.clock.ahead += 5
        peer.says(" that goes on", start=1500)
        await asyncio.sleep(0.2)
        self.clock.ahead += 5
        peer.says("and on.", start=2300)
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.link.audio), count)
        peer.heard("What about Tuesday?", start=9000)
        peer.says("Tuesday is free.", start=10000)
        await self.until(lambda: len(self.link.audio) > count, "the answer")
        self.assertEqual(self.link.of("say")[-1]["text"], "Tuesday is free.")

    async def test_one_report_at_a_time(self):
        peer = await self.go()
        self.report("First.")
        self.report("Second.")
        await self.until(lambda: self.notes_to(peer), "the first")
        burst = await self.speak(peer, "First.")
        await asyncio.sleep(1.0)
        self.assertEqual(len(self.notes_to(peer)), 1)
        self.link.session.played(burst)
        await self.until(lambda: len(self.notes_to(peer)) == 2, "the second")
        self.assertEqual(self.heard(), [True, False])

    async def test_a_report_nobody_spoke_stays_unread(self):
        peer = await self.go()
        self.report()
        await self.until(lambda: self.notes_to(peer), "the report")
        self.clock.ahead += 13
        await asyncio.sleep(0.4)
        self.assertEqual((self.heard(), len(self.notes_to(peer))), ([False], 1))

    async def test_a_muted_speaker_holds_reports_back(self):
        peer = await self.go()
        await self.voice.mute(speaker=True)
        self.report()
        await asyncio.sleep(1.2)
        self.assertEqual(self.notes_to(peer), [])
        await self.voice.mute(speaker=False)
        await self.until(lambda: self.notes_to(peer), "the report")

    async def test_a_report_read_on_the_page_is_not_spoken(self):
        peer = await self.go()
        self.link.session.key(True)
        self.report()
        await asyncio.sleep(0.2)
        self.service.office.reports.heard("R1")
        self.link.session.key(False)
        await asyncio.sleep(1.1)
        self.assertEqual(self.notes_to(peer), [])

    async def test_only_an_answer_he_waits_for_opens_a_closed_connection(self):
        peer = await self.go()
        self.clock.ahead += self.prefs.get()["idleSeconds"] + 1
        await self.until(lambda: not peer.open, "the rest")
        self.report()                                           # news of a job: it costs nothing until he talks
        await asyncio.sleep(0.6)
        self.assertEqual(len(self.live.peers), 1)
        self.service.office.reports.add("It is the blue one.")
        self.service.office.reports.rows[-1]["job"] = None      # what he asked the manager
        await self.until(lambda: len(self.live.peers) == 2 and self.notes_to(self.live.peer), "a report")


class Wire:
    """GPT-Live's end of one connection, in memory. The test puts in what it says, so nothing depends on a network."""

    def __init__(self, clock):
        self.clock, self.inbox, self.began, self.over = clock, Queue(), clock(), None

    @property
    def used(self):
        return (self.clock() if self.over is None else self.over) - self.began

    @property
    def billed(self):
        return max(START_S, self.used)

    def end(self):
        self.over = self.clock() if self.over is None else self.over

    def send(self, text):
        kind = json.loads(text)["type"]
        if kind == "session.start":
            self.inbox.put({"type": "session.started"})
        elif kind == "session.close":
            self.end()
            self.inbox.put({"type": "session.closed", "usage": {"type": "duration", "seconds": self.used}})

    def recv_data(self, control_frame):
        event = self.inbox.get()
        if event is None:
            raise ConnectionError
        return 1, json.dumps(event)

    def abort(self):
        self.inbox.put(None)

    def shutdown(self):
        self.end()

    def settimeout(self, _seconds):
        pass


class Popup(Link):
    """It keeps which answer each piece of sound was from, and is gone as soon as it is told to quit."""

    def launch_helper(self):
        super().launch_helper()
        self.session.on_audio = lambda _id, pcm, _rate, _first, _last=None: self.audio.append(int(pcm[0]))

    def request_quit(self):
        return False


class Shuffled(Case):
    """Whatever the order: words, speech, sound that comes late, the key, results, lost connections, a full disk, a
    crash. After every step each request has only his newest words, no sound of a cut answer is played, and the usage
    file covers what was used."""

    STEPS = 45

    async def test_any_order_keeps_the_rules(self):
        await self.rounds(range(1, 13))

    async def test_any_order_keeps_the_rules_in_other_orders(self):
        await self.rounds((*range(13, 25), 129, 405))       # the last two found late words that reopened a cut answer

    async def rounds(self, seeds):
        loop, self.now, self.voice = asyncio.get_running_loop(), 1000.0, None
        loop.set_debug(False)
        loop.slow_callback_duration = float("inf")
        real = loop.time
        loop.time = self.clock = lambda: self.now
        self.full = False
        replace_file = os.replace

        def on_disk(*paths):
            if self.full:
                raise OSError(28, "full")
            replace_file(*paths)

        self.prefs.update(cloudAllowed=True, usdLimit=50.0, openMic=True)
        write_key(self.settings, KEY)
        logging.getLogger("jarvis.v4.voice").setLevel(logging.CRITICAL)
        self.addCleanup(logging.getLogger("jarvis.v4.voice").setLevel, logging.NOTSET)
        with patch("jarvis.v4.voice.usage.os.replace", on_disk), patch("jarvis.v4.voice.usage.os.fsync"):
            try:
                for seed in seeds:
                    self.steps = []
                    try:
                        await self.round(random.Random(seed))
                    except Exception as error:
                        raise AssertionError(f"seed {seed}, after: {' | '.join(self.steps)}\n{error!r}") from error
                    finally:
                        self.full = False
                        await self.wait_for(self.voice.close())
            finally:
                loop.time = real

    async def round(self, rng):
        self.rng = rng
        self.settings.usage_file.unlink(missing_ok=True)
        self.used, self.crashes, self.wrong, self.tasks = 0.0, 0, [], []
        self.answer, self.dead, self.word, self.handed = 0, set(), 0, set()
        self.service.desk = self
        self.begin()
        steps = {"he speaks": 6, "he speaks late": 2, "late words": 2, "Jarvis speaks": 7, "late sound": 3,
                 "key down": 2, "key up": 2, "hush": 1, "delegation": 5, "result": 3, "total": 2, "time": 3,
                 "lost": 0.7, "full disk": 0.4, "crash": 0.4}
        for _step in range(self.STEPS):
            if self.engine._sock is None or not self.engine._up():
                await self.connect()
            name = rng.choices(list(steps), list(steps.values()))[0]
            self.steps.append(name)
            await getattr(self, "do_" + name.replace(" ", "_"))()
            await self.settle()

    # --- the service, a connection and time ------------------------------------------------------------------

    def begin(self):
        self.wires, self.full = [], False

        def connect(_url, **_options):
            self.wires.append(Wire(self.clock))
            return self.wires[-1]

        self.voice = VoiceMode(self.service, clock=self.clock, live_connect=connect, link_factory=self.popup)

    def popup(self, session_factory):
        self.links.append(Popup(session_factory))
        return self.links[-1]

    @property
    def engine(self):
        return self.voice._engine or SimpleNamespace(_sock=None)

    async def connect(self):
        """Do what he would until there is a connection again, and start its timeline."""
        self.full = False
        if self.voice._engine is None:
            self.assertIsNone(await self.wait_for(self.voice.start("cloud")))
        while not self.engine._up():
            if self.engine._sock is None and self.engine._retry is None:
                self.link.session.key(True)
                await self.time(0.3)        # long enough to be a hold
                self.link.session.key(False)
            await self.time(0.1)
            await self.until_real(lambda: self.engine._sock is None or self.engine._up())
        self.sock, self.wire = self.engine._sock, self.wires[-1]
        self.said, self.late, self.sounds, self.replies = [], [], [], []
        self.spoken_to, self.prompt, self.costly, self.speaking = -1, None, False, False

    async def until_real(self, check):
        end = time.monotonic() + 5
        while not check():
            self.assertLess(time.monotonic(), end, "stuck")
            await asyncio.to_thread(time.sleep, 0.0005)

    async def wait_for(self, work):
        """Threads need real time and timers this clock's, so give both until it is done."""
        job = asyncio.ensure_future(work)
        while not job.done():
            await asyncio.to_thread(time.sleep, 0.0005)
            self.now += 0.01
        return job.result()

    async def time(self, seconds):
        for _ in range(max(1, round(seconds / 0.05))):
            self.now += 0.05
            await self.settle()

    async def settle(self):
        """Let everything that was put in arrive, then look at the rules."""
        player = getattr(self.engine, "player", None)
        if player is not None:
            with player._changed:
                player._changed.notify_all()
        for _ in range(6):
            await asyncio.sleep(0)
        if self.engine._sock is None and self.wires:        # the goodbye goes through two threads
            await self.until_real(lambda: self.wires[-1].over is not None)
        self.check()

    def check(self):
        self.listen()
        if self.wrong:
            raise AssertionError(self.wrong[0])
        if self.settings.usage_file.exists():
            written = sum(json.loads(self.settings.usage_file.read_text()).values())
            used = self.used + sum(wire.billed for wire in self.wires)
            if written < used - 1e-6:
                raise AssertionError(f"the file says {written:.2f} s, and {used:.2f} s were used")
            if written > used + RESERVE_S * (self.crashes + 1) + 0.5:
                raise AssertionError(f"the file says {written:.2f} s, and only {used:.2f} s were used")

    def listen(self):
        """What was played since the last look."""
        played, self.link.audio[:] = list(self.link.audio), []
        if self.dead & set(played):
            self.wrong.append(f"sound of answer {min(self.dead & set(played))}, which was cut")

    # --- what can happen -------------------------------------------------------------------------------------

    def ms(self):
        return round((self.now - self.wire.began) * 1000)

    def send(self, kind, **fields):
        self.engine._event(self.sock, "session." + kind, {"type": "session." + kind, **fields})

    async def do_he_speaks(self, late=False):
        self.hear()     # his own words come in order
        start, count = self.ms(), self.rng.randint(1, 3)
        words = [(f"w{self.word + n}", start + 100 * n, self.sock) for n in range(1, count + 1)]
        self.word += count
        before = self.prompt        # an answer to these words is also one to what he waits for already
        waits = before is not None and not before.begun and not before.cut and (before.known or before.waits)
        self.prompt = SimpleNamespace(known=False, cut=False, begun=False, waits=waits)
        self.late = [(words, self.prompt)]
        if not late:
            self.hear()
        await self.time(0.1 * count + self.rng.choice((0.1, 0.15, 0.4, 0.9, 1.5)))

    async def do_he_speaks_late(self):
        await self.do_he_speaks(late=True)

    async def do_late_words(self):
        self.hear()

    def hear(self):
        for words, prompt in self.late:
            for word, start, _sock in words:
                self.send("input_transcript.delta", delta=" " + word, start_ms=start, end_ms=start + 90)
            self.said.append(words)
            prompt.known = True
            if prompt.begun and not prompt.cut:
                self.costly = False
        self.late = []

    async def do_Jarvis_speaks(self):
        while self.ms() <= self.spoken_to:      # one stretch at a time, and none begins in the future
            await self.time(0.05)
        start, fresh = self.ms(), self.prompt is not None and not self.prompt.begun
        if fresh:       # a new answer. The sound of the last one was sent before it
            while self.sounds:
                await self.do_late_sound()
            self.answer, self.prompt.begun, self.speaking = self.answer + 1, True, True
            if self.prompt.cut:
                self.dead.add(self.answer)
            elif self.prompt.known or self.prompt.waits:
                self.costly = False
        elif not self.speaking:
            return
        self.replies.append(start)
        self.spoken_to = start + 500
        self.send("output_transcript.delta", delta=f"Answer {self.answer}.", start_ms=start, end_ms=start + 500)
        self.sounds += [self.answer] * self.rng.randint(1, 3)
        if self.rng.random() < 0.7:
            await self.do_late_sound()
            if fresh and self.prompt.known and not self.prompt.cut and not self.engine.player.active:
                raise AssertionError(f"answer {self.answer} is not heard")
        await self.time(self.rng.choice((0.05, 0.3, 0.9)))

    async def do_late_sound(self):
        if self.sounds:
            pcm = np.full(RATE // 4, self.sounds.pop(0), dtype="<i2")
            self.send("output_audio.delta", delta=base64.b64encode(pcm.tobytes()).decode())

    def cut(self, how):
        player, prompt = self.engine.player, self.prompt
        with player._changed:       # nothing can be played between this look and the cut
            self.listen()
            waits = prompt is not None and prompt.known and not prompt.begun
            costs = not player.over or (self.costly and waits)
            how()
        self.dead |= set(range(1, self.answer + 1))
        self.costly = self.costly or costs
        if costs and prompt is not None:
            prompt.waits = False
        for asked in (prompt, *(late for _words, late in self.late)):
            if asked is not None and (asked.begun or (waits and costs and asked is prompt)):
                asked.cut = True

    async def do_key_down(self):
        self.cut(lambda: self.link.session.key(True))

    async def do_key_up(self):
        self.link.session.key(False)

    async def do_hush(self):
        self.cut(self.engine.hush)

    async def do_delegation(self):
        if self.engine._handing is None:
            self.before = list(self.replies)
        self.send("delegation.created", delegation={"id": f"item_{len(self.steps)}"})
        await self.time(self.rng.choice((0.05, 0.4)))

    def submit(self, text, *, via, context):
        """The desk. The request must be all he said since the last answer that began before the delegation, if that is
        anything, and never both what he said before an answer and after it."""
        words = text.split()
        ends = {word: said[-1][1] for said in self.said for word, *_ in said}
        old = [word for word in words if word not in ends or word in self.handed]
        split = [reply for reply in self.before if len({ends.get(word, 0) > reply for word in words}) > 1]
        newest = [word for word, end in ends.items()
                  if self.before and end > self.before[-1] and word not in self.handed]
        if old or split or self.engine._sock is not self.sock or (newest and words != newest):
            self.wrong.append(f"the request {words}: old {old}, answered at {split}, the newest words are {newest}")
        self.handed |= set(words)
        task = SimpleNamespace(id=f"T{self.word}", done=asyncio.get_running_loop().create_future())
        self.tasks.append(task)
        return task

    async def do_result(self):
        if self.tasks and self.tasks[-1].id in self.engine._following:
            self.tasks.pop().done.set_result(Result("done", "Done."))
            await self.settle()
            self.send("commentary.appended")
            self.prompt = SimpleNamespace(known=True, cut=False, begun=False, waits=False)

    async def do_total(self):
        self.send("usage.updated", usage={"seconds": self.wire.used * self.rng.choice((0.7, 1))})

    async def do_time(self):
        await self.time(self.rng.choice((0.5, 1.2, 4, 8)))

    async def do_lost(self):
        old = self.sock
        self.wire.end()
        self.wire.inbox.put(None)
        await self.until_real(lambda: self.engine._sock is not old)
        self.hear()             # what was still on its way belongs to nothing now

    async def do_full_disk(self):
        self.full = True

    async def do_crash(self):
        """The service dies: nothing is written any more, and the next one has only the file."""
        kept = self.settings.usage_file.read_bytes()
        for wire in self.wires:
            wire.end()
        self.used, self.crashes = self.used + sum(wire.billed for wire in self.wires), self.crashes + 1
        await self.wait_for(self.voice.close())
        self.settings.usage_file.write_bytes(kept)
        self.begin()


class RealLink(Cloud):
    """The pop-up's own client over the real link."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        key = Path(self.enterContext(TemporaryDirectory(prefix="v4-link-"))) / "voice-link.key"
        key.write_bytes(secrets.token_hex(32).encode() + b"\n")
        key.chmod(0o600)
        self.key, self.events, self.audio, self.helpers = key, [], [], []
        test = self

        class RealVoiceLink(VoiceLink):
            def launch_helper(self):
                test.popup(self.port)
                return True

        def factory(session_factory):
            self.links.append(RealVoiceLink(session_factory, port=0, key_path=key, panel=True))
            return self.links[-1]

        self.voice = self.mode(link_factory=factory)

    def popup(self, port):
        helper = client.Client("127.0.0.1", port, self.key, canceller=True, on_connect=lambda: None,
                               on_disconnect=lambda _why: None, on_event=self.take,
                               on_audio=lambda *args: self.audio.append(args), on_state=lambda _state: None)
        run = Thread(target=helper.run, daemon=True)
        run.start()
        self.addCleanup(run.join, 3)
        self.addCleanup(helper.close)
        self.helpers.append(helper)

    async def hold(self):
        await self.until(lambda: self.voice._joined, "the pop-up")
        await super().hold()

    def press(self, down):
        self.helpers[-1].send(client.wire.KEY, down)

    def take(self, event):
        self.events.append(event)
        if event["kind"] == "quit":
            self.helpers[-1].close()

    def of(self, kind):
        return [event for event in self.events if event["kind"] == kind]

    async def test_a_conversation_over_the_real_link(self):
        wire = client.wire
        peer = await self.go()
        helper = self.helpers[-1]
        for _ in range(5):
            helper.send_audio(FRAME, FRAME)
        await self.until(lambda: len(peer.audio) == 5 * 640, "the microphone")

        peer.says("Three seconds of speech.", samples=3 * RATE)
        await self.until(lambda: self.audio and self.audio[-1][1] & wire.LAST, "all of the speech", timeout=8)
        self.assertEqual(sum(len(row[3]) for row in self.audio) // 2, 3 * RATE + RATE // 50)
        say = self.of("say")[-1]
        self.assertEqual(say["text"], "Three seconds of speech.")
        helper.send(wire.PLAYED, {"id": say["id"]})
        await self.until(lambda: not self.voice._engine.player.active, "the receipt")

        peer.says("And a long story.", samples=3 * RATE)
        await self.until(lambda: len(self.of("say")) == 2, "more speech")
        helper.send(wire.KEY, True)
        await self.until(lambda: self.of("flush"), "the cut")
        helper.send(wire.KEY, False)

        self.service.hub.set("jobs", [{"id": "J1", "title": "Chart labels", "state": "running"}])
        await self.until(lambda: any(row["jobs"] for row in self.of("panel")), "the rows")
        self.assertEqual(self.of("panel")[-1]["hint"], "GPT-Live is open. Hold left Ctrl+Alt to talk")
        helper.send(wire.ACTION, {"do": "stop", "id": "J1"})
        await self.until(lambda: self.commands == [("stop", {"id": "J1"})], "the button")

        await self.until(lambda: self.of("mute_supported"), "the switches")
        helper.send(wire.MUTE, (True, False))
        await self.until(lambda: self.service.hub.get("voice")["micMuted"], "the mute")
        await self.until(lambda: peer.of("session.input_audio.mute"), "the mute at the other end")

    async def test_closing_while_the_popup_presses_buttons_does_not_hang(self):
        await self.go()
        helper, over = self.helpers[-1], Event()

        def press():
            while not over.is_set():
                helper.send(client.wire.ACTION, {"do": "open", "id": "J1"})
                helper.send(client.wire.KEY, True)
                helper.send(client.wire.KEY, False)
                time.sleep(0.002)

        presser = Thread(target=press)
        presser.start()
        try:
            await asyncio.sleep(0.2)
            await asyncio.wait_for(self.voice.stop(), 8)
        finally:
            over.set()
            presser.join()
        self.assertEqual(self.state(), "off")
        self.assertTrue(self.of("quit"))

    async def test_a_popup_that_comes_back_finds_voice_again(self):
        peer = await self.go()
        self.helpers[-1].close()
        await self.until(lambda: not peer.open, "the rest")     # nobody could hear it
        self.assertFalse(self.service.hub.get("voice")["helper"])
        self.popup(self.link.port)
        await self.until(lambda: self.service.hub.get("voice")["helper"], "the pop-up")
        await self.hold()
        self.assertEqual(len(self.live.peers), 2)


if __name__ == "__main__":
    unittest.main()
