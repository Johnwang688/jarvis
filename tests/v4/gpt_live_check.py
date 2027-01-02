"""GPT-Live as the owner uses it: one command each way, the talk key, what it costs, and what ends it. All on loopback."""

import asyncio
import json
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

import numpy as np

from fake_live import KEY, VOICES as OFFERED, _Handler
from jarvis.v4 import prefs, service
from jarvis.v4.brain import Result
from jarvis.v4.prefs import write_key
from jarvis.v4.voice import live as engine_module, timing
from jarvis.v4.voice.live import (ASK_AGAIN, BEFORE_FRAMES, DROPPED, FRESH_S, HOLD_S, RUNNING, SAY_AGAIN, SLEPT_S, SPOKE_S, START_S,
                                  STILL_RUNS, TAIL_FRAMES, TOO_LONG)
from voice_unit_check import Cloud, Quiet

GPT = {"cloudAllowed": True, "talkKey": "left-ctrl-alt"}


def frame(value):
    return np.full(320, value, dtype=np.int16)


class Home(Quiet):
    """A local voice that keeps what it was given to say and to show."""

    awake = True

    def __init__(self, host):
        super().__init__(host)
        self.said, self.shown = [], []

    def start(self):
        self.host.helper(True)

    def announce(self, title, kind, text):
        self.said.append(text)

    def event(self, kind, **fields):
        self.shown.append((kind, fields))


class Live(Cloud):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.homes = []

        def build(host, *, clock):
            self.homes.append(Home(host))
            return self.homes[-1]

        self.voice = self.mode(local_factory=build)

    async def on(self, **more):
        self.prefs.update(**{**GPT, **more})
        write_key(self.settings, KEY)
        self.assertIsNone(await self.voice.start("cloud"))

    def engine(self):
        return self.service.hub.get("voice")["engine"]

    def feed(self, *values):
        for value in values:
            self.link.session.feed(frame(value), None)

    def heard(self, peer):
        """The values of the sound that arrived, one for each frame."""
        return [int(value) for value in np.frombuffer(peer.audio, dtype="<i2")[::320]]

    async def ready(self, count=1):
        await self.until(lambda: len(self.live.peers) == count and self.voice._engine._up(), "the connection")
        return self.live.peer


class Switching(Live):
    def do(self, **fields):
        """The service's own command, over this voice."""
        host = SimpleNamespace(_voice=lambda: self.voice, _settings_row=lambda: None, _read_projects=lambda: None,
                               prefs=self.prefs, hub=self.service.hub)
        return service.Service._do_voice(host, True, **fields)

    async def test_one_command_each_way_and_the_choice_stays(self):
        self.prefs.update(**GPT)
        write_key(self.settings, KEY)
        self.assertIn("the local voice", await self.do())           # nobody chose GPT-Live, whatever is allowed
        self.assertIn("GPT-Live", await self.do(engine="cloud"))
        self.assertEqual((self.engine(), self.prefs.get()["voiceEngine"]), ("cloud", "cloud"))
        await self.voice.stop()
        self.assertIn("GPT-Live", await self.do())
        self.assertIn("the local voice", await self.do(engine="local"))
        self.assertEqual((self.engine(), self.prefs.get()["voiceEngine"]), ("local", "local"))
        self.assertEqual(self.live.peers, [])                       # switching alone costs nothing

    async def test_without_a_key_or_a_yes_the_local_voice_works_on(self):
        await self.do(engine="local")
        for prepare, words in ((lambda: None, "your yes"), (lambda: self.prefs.update(**GPT), "voice key")):
            prepare()
            with self.assertRaises(service.Refused) as refused:
                await self.do(engine="cloud")
            self.assertIn(words, str(refused.exception))
            self.assertIn("stays on the local voice", str(refused.exception))
            self.assertEqual((self.engine(), len(self.homes)), ("local", 1))
        await self.voice.stop()
        with self.assertRaises(service.Refused) as refused:         # and it comes on when nothing ran
            await self.do(engine="cloud")
        self.assertIn("local voice is on instead", str(refused.exception))
        self.assertEqual((self.engine(), self.prefs.get()["voiceEngine"]), ("local", "local"))

    async def test_a_chosen_gpt_live_that_cannot_start_says_so_everywhere(self):
        self.prefs.update(**GPT, voiceEngine="cloud")               # chosen before, and the key file is gone
        self.assertIn("voice key", await self.do())                 # the terminal
        await self.until(lambda: self.homes[0].shown, "the reason")
        self.assertEqual(self.homes[0].shown, [("notice", {"title": "Stopped", "text":
                                                "GPT-Live needs an OpenAI key. The local voice is on."})])
        self.assertIn("voice key", self.service.hub.get("transcript")[-1]["text"])      # the page
        self.assertEqual(self.engine(), "local")

    async def test_an_off_during_the_start_turns_nothing_else_on(self):
        self.prefs.update(**GPT)
        write_key(self.settings, KEY)
        build, going = self.voice._build, asyncio.Event()

        async def slow(kind):
            going.set()
            await asyncio.sleep(0.2)
            return await build(kind)

        with patch.object(self.voice, "_build", slow):
            start = asyncio.ensure_future(self.do(engine="cloud"))
            await going.wait()
            await self.voice.stop()
            with self.assertRaises(service.Refused) as refused:
                await start
        self.assertIn("turned off", str(refused.exception))
        self.assertEqual((self.service.hub.get("voice")["on"], self.homes), (False, []))

    async def test_a_switch_either_way_keeps_what_he_asked(self):
        await self.on()
        self.link.session.key(True)
        peer = await self.ready()
        self.link.session.key(False)
        task = await self.ask(peer, "Fill in the form.")
        self.assertIsNone(await self.voice.start("local"))
        task.done.set_result(Result("done", "The form is filled in."))
        await self.until(lambda: self.homes[-1].said, "the answer")
        self.assertEqual(self.homes[-1].said, ["The form is filled in."])

        later = asyncio.get_running_loop().create_future()
        self.homes[-1].unfinished = lambda: ([], [SimpleNamespace(done=later)])
        self.assertIsNone(await self.voice.start("cloud"))
        self.link.session.key(True)
        peer = await self.ready(2)
        self.link.session.key(False)
        later.set_result(Result("done", "Said to the local voice."))
        lines = lambda: [row["text"] for row in self.service.hub.get("transcript")]
        await self.until(lambda: "Said to the local voice." in lines(), "the answer on the page")
        await asyncio.sleep(0.1)
        self.assertNotIn("Said to the local voice.", str(peer.events))      # OpenAI never gets that one


class Holding(Live):
    async def test_the_first_words_are_whole_while_it_connects(self):
        await self.on()
        self.live.slow = 0.4
        self.feed(*[5] * 100, *range(100, 100 + BEFORE_FRAMES))     # only the last of these is from just before
        await asyncio.sleep(0.1)
        self.assertEqual(self.live.peers, [])
        self.link.session.key(True)
        self.feed(*range(1000, 1100))
        self.assertEqual(self.live.peers, [])
        await self.until(lambda: self.state() == "listening", "a sign that it listens already")
        self.feed(*range(1100, 1150))
        self.link.session.key(False)
        self.feed(*[7] * 200)                                       # nobody holds the key: this stays here
        peer = await self.ready()
        words = [*range(100, 100 + BEFORE_FRAMES), *range(1000, 1150)]
        await self.until(lambda: len(self.heard(peer)) >= len(words) + TAIL_FRAMES, "the sound")
        self.assertEqual(self.heard(peer), words + [0] * TAIL_FRAMES)
        self.feed(*[7] * 30)
        await self.until(lambda: len(self.heard(peer)) == len(words) + TAIL_FRAMES + 30, "silence as it comes")
        self.assertNotIn(7, self.heard(peer))

    async def test_thirty_seconds_fit_while_it_connects(self):
        await self.on()
        self.live.slow = 0.3
        self.link.session.key(True)
        self.feed(*range(1, 1451))
        self.link.session.key(False)
        peer = await self.ready()
        await self.until(lambda: len(self.heard(peer)) >= 1450, "the sound")
        self.assertEqual(self.heard(peer)[:1450], list(range(1, 1451)))

    async def test_a_muted_microphone_still_ends_his_sentence(self):
        await self.on()
        await asyncio.to_thread(self.link.session.set_mute, True, False)
        self.link.session.key(True)
        self.feed(1, 2, 3)
        self.link.session.key(False)        # a muted pop-up sends nothing from here on
        peer = await self.ready()
        await self.until(lambda: len(self.heard(peer)) == 3 + TAIL_FRAMES, "the silence after it")
        self.assertEqual(self.heard(peer)[:4], [1, 2, 3, 0])

    async def test_a_tap_opens_nothing_and_its_sound_stays_here(self):
        await self.on(talkKey="right-ctrl")         # a single key is reported as soon as it goes down
        for _ in range(2):                          # a double tap, which opens the window
            self.link.session.key(True)
            self.feed(9, 9)
            await asyncio.sleep(0.05)
            self.link.session.key(False)
            await asyncio.sleep(0.05)
        await asyncio.sleep(HOLD_S + 0.2)
        self.assertEqual((self.live.peers, len(self.voice._engine.outlet._items)), ([], 0))
        self.link.session.key(True)
        self.feed(1, 2)
        peer = await self.ready()
        self.link.session.key(False)
        await self.until(lambda: self.heard(peer)[:2] == [1, 2], "the words of a real hold")
        self.assertNotIn(9, self.heard(peer))

    async def test_sound_from_before_a_break_of_the_microphone_stays_here(self):
        await self.on()
        self.feed(*[9] * 10)
        await asyncio.sleep(FRESH_S + 0.1)          # muted, or the pop-up started anew
        self.feed(1)
        self.link.session.key(True)
        self.feed(2)
        peer = await self.ready()
        self.link.session.key(False)
        await self.until(lambda: self.heard(peer)[:2] == [1, 2], "the sound")
        self.assertNotIn(9, self.heard(peer))

    async def test_a_tap_is_not_timed(self):
        await self.on(talkKey="right-ctrl")
        self.link.session.key(True)
        self.link.session.key(False)
        await asyncio.sleep(0.05)
        self.voice.timing.sound(self.clock())       # a report that is read aloud
        self.assertEqual(timing.read(self.settings.voice_times_file), [])

    async def test_a_shortcut_takes_back_a_connection_that_is_not_there_yet(self):
        await self.on()
        self.live.slow = 0.5
        self.link.session.key(True)
        self.feed(9, 9)
        await asyncio.sleep(0.05)
        await asyncio.to_thread(self.link.session.action, "forget", "key")
        self.link.session.key(False)
        await asyncio.sleep(0.9)
        self.assertEqual([self.heard(peer) for peer in self.live.peers if peer.audio], [])
        self.assertEqual([peer for peer in self.live.peers if peer.open], [])

    async def test_the_time_to_the_first_sound_is_written_down_without_a_word(self):
        await self.on()
        self.live.slow = 0.2
        self.link.session.key(True)
        await asyncio.sleep(0.4)
        peer = await self.ready()
        self.link.session.key(False)
        peer.heard("What is the secret plan?")
        await asyncio.sleep(0.3)
        peer.says("It is the blue one.", start=2000)
        rows = await self.until(lambda: timing.read(self.settings.voice_times_file), "the time")
        row = rows[0]
        self.assertEqual((len(rows), row["new"]), (1, True))
        self.assertGreaterEqual(row["connected"], HOLD_S + 0.19)
        self.assertGreater(row["sound"], row["answer"])
        self.assertTrue(0.3 <= row["answer"] < 1.5, row)
        text = self.settings.voice_times_file.read_text()
        self.assertEqual(set(json.loads(text)), {"at", "new", "connected", "sound", "answer"})
        self.assertEqual(self.settings.voice_times_file.stat().st_mode & 0o777, 0o600)
        self.assertIn("From a closed connection: first sound", timing.summary(rows)[0])


class Sounding(Live):
    async def test_the_calm_british_voice_is_the_default_and_each_choice_is_one_of_openais(self):
        self.assertEqual((prefs.DEFAULTS["voice"], tuple(prefs.VOICES)), ("vesper", OFFERED))
        for count, name in enumerate(prefs.VOICES, 1):
            await self.on(**({} if name == "vesper" else {"voice": name}))
            self.link.session.key(True)
            peer = await self.ready(count)
            self.link.session.key(False)
            self.assertEqual(peer.of("session.start")[0]["session"]["audio"]["output"], {"voice": name})
            await self.voice.stop()

    async def test_no_other_model_of_openai_is_asked_for_anything(self):
        await self.on()
        self.link.session.key(True)
        session = (await self.ready()).of("session.start")[0]["session"]
        self.link.session.key(False)
        self.assertEqual((session["model"], session["delegation"]["type"], session["store"]),
                         ("gpt-live-1.2", "client", False))
        self.assertEqual(set(session), {"model", "instructions", "input", "store", "audio", "delegation"})


class Open(Live):
    def cost(self):
        voice = self.service.hub.get("voice")
        return voice["secondsSession"], voice["usdSession"], voice["secondsToday"], voice["usdToday"]

    async def open(self, count=1):
        self.link.session.key(True)
        peer = await self.ready(count)
        self.link.session.key(False)
        await asyncio.sleep(0.02)           # before a test moves the clock
        return peer

    async def rest(self, peer):
        self.clock.ahead += self.prefs.get()["idleSeconds"] + 1
        await self.until(lambda: not peer.open, "the end")


class Costing(Open):
    async def test_this_session_and_today_with_openais_fifteen_seconds(self):
        await self.on()
        self.assertEqual(self.cost(), (0, 0, 0, 0))
        peer = await self.open()
        await self.until(lambda: self.cost() == (15, 0.0125, 15, 0.0125), "the fifteen seconds")
        peer.usage(8)
        await asyncio.sleep(0.1)
        self.assertEqual(self.cost()[0], 15)            # they are credited, not added
        peer.usage(60)
        await self.until(lambda: self.cost() == (60, 0.05, 60, 0.05), "a minute")
        peer.seconds = 60.0
        await self.rest(peer)
        await self.open(2)
        await self.until(lambda: self.cost() == (15, 0.0125, 75, 0.0625), "the next one")

    async def test_the_cost_runs_on_between_openais_totals(self):
        await self.on()
        await self.open()
        self.clock.ahead += 8
        await asyncio.sleep(0.1)
        self.clock.ahead += 8
        await asyncio.sleep(0.1)
        self.clock.ahead += 8
        await self.until(lambda: 24 <= self.cost()[0] < 30 and self.cost()[0] == self.cost()[2], "the running cost")

    async def test_it_closes_after_the_quiet_seconds_and_knows_what_was_said(self):
        await self.on(idleSeconds=10)
        peer = await self.open()
        peer.heard("Remember the word Northwind.")
        peer.says("Northwind. Got it.", start=3000)
        await self.until(lambda: len(self.service.hub.get("transcript")) == 2, "the words")
        await self.until(lambda: self.link.audio and not self.voice._engine.player.active, "the end of the speech")
        await asyncio.sleep(0.02)
        self.clock.ahead += 8
        await asyncio.sleep(0.3)
        self.assertTrue(peer.open)
        self.clock.ahead += 3
        await self.until(lambda: not peer.open, "the end")
        self.assertTrue(peer.of("session.close"))
        self.assertIn("costs nothing", self.note())
        self.feed(*[3] * 50)
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.live.peers), 1)
        peer = await self.open(2)
        said = [row["content"][0]["text"] for row in peer.of("session.start")[0]["session"]["input"]]
        self.assertEqual(said[1:], ["Remember the word Northwind.", "Northwind. Got it."])

    async def test_it_never_closes_while_jarvis_speaks_or_he_holds_the_key(self):
        await self.on(idleSeconds=10)
        peer = await self.open()
        peer.says("A long story.", samples=16000 * 3)
        await self.until(lambda: self.voice._engine.player.active, "speech")
        for _ in range(4):
            self.clock.ahead += 0.4         # less than it takes to lose the receipt of a burst
            await asyncio.sleep(0.15)
            self.voice._engine._active_at -= 60
            await asyncio.sleep(0.12)
            self.assertTrue(peer.open)
        self.link.session.key(True)
        self.clock.ahead += 40
        await asyncio.sleep(0.3)
        self.assertTrue(peer.open)
        self.link.session.key(False)

    async def test_the_cap_holds_before_a_connection_and_during_it(self):
        await self.on(usdLimit=0.10)                    # two minutes
        peer = await self.open()
        self.clock.ahead += 110
        self.voice._engine._active_at = self.clock()
        await asyncio.sleep(0.3)
        self.assertTrue(peer.open)
        peer.seconds = 118.0
        self.clock.ahead += 8                           # with the seconds that an ending can take
        await self.until(lambda: not peer.open, "the end")
        await self.until(lambda: self.engine() == "local", "the local voice")
        self.assertLessEqual(self.cost()[3], 0.10)
        self.assertIn("limit", await self.voice.start("cloud"))
        self.prefs.update(usdLimit=0.11)                # a cent is left, and a session costs more than that
        self.assertIn("limit", await self.voice.start("cloud"))
        self.prefs.update(usdLimit=0.50)
        self.assertIsNone(await self.voice.start("cloud"))
        self.prefs.update(usdLimit=0.11)
        self.link.session.key(True)                     # and it is looked at again before each connection
        await self.until(lambda: self.engine() == "local", "the local voice")
        self.assertEqual(len(self.live.peers), 1)

    async def test_an_answer_that_is_never_heard_opens_nothing(self):
        await self.on()
        peer = await self.open()
        task = await self.ask(peer, "Fill in the form.")
        await self.rest(peer)
        await self.voice.mute(speaker=True)
        task.done.set_result(Result("done", "The form is filled in."))
        await self.until(lambda: self.service.hub.get("transcript")[-1]["text"] == "The form is filled in.", "the words")
        self.assertEqual(len(self.live.peers), 1)


class Ending(Open):
    """What closes a session that nobody closed."""

    async def test_a_lock_or_sleep_of_the_pc_closes_it_until_he_holds_the_key_again(self):
        await self.on()
        peer = await self.open()
        task = await self.ask(peer, "Fill in the form.")
        await asyncio.to_thread(self.link.session.action, "away", "pc")
        await self.until(lambda: not peer.open, "the end")
        self.assertTrue(peer.of("session.close"))
        task.done.set_result(Result("done", "The form is filled in."))
        await asyncio.sleep(0.5)
        self.assertEqual(len(self.live.peers), 1)       # nobody is there to hear it
        peer = await self.open(2)
        await self.until(lambda: self.notes_to(peer) == ["The form is filled in."], "the answer, when he is back")

    async def test_a_jump_of_the_clock_closes_it(self):
        await self.on()
        peer = await self.open()
        engine = self.voice._engine
        engine._wall = lambda: time.time() + SLEPT_S + 1
        await self.until(lambda: not peer.open, "the end")
        self.assertTrue(engine._asleep)

    async def test_the_longest_session(self):
        await self.on(maxMinutes=3)
        peer = await self.open()
        self.link.session.key(True)                     # not even a key that is stuck keeps it open
        self.clock.ahead += 3 * 60 + 1
        await self.until(lambda: not peer.open, "the end")
        await self.until(lambda: self.link.of("notice"), "the reason")
        self.assertEqual(self.link.of("notice")[-1]["text"], TOO_LONG.format(3))
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.live.peers), 1)

    async def test_it_closes_by_itself_when_the_service_hangs(self):
        await self.on()
        peer = await self.open()
        self.enterContext(patch.object(engine_module, "LEASE_S", 0.5))
        time.sleep(2.5)                                 # the event loop does nothing at all
        self.assertFalse(peer.open)
        self.assertTrue(peer.of("session.close"))

    async def test_a_session_that_was_asked_for_and_never_began_counts(self):
        await self.on()
        self.link.session.key(True)
        self.enterContext(patch.object(_Handler, "_take", lambda _handler, peer, _event: peer.drop()))
        await self.until(lambda: self.cost()[2] >= START_S, "the count")
        self.link.session.key(False)


class Falling(Open):
    """Whatever goes wrong at OpenAI, the local voice works on and says why."""

    def told(self):
        return [fields["text"] for home in self.homes for kind, fields in home.shown if kind == "notice"]

    def page(self):
        return self.service.hub.get("transcript")[-1]["text"]

    async def test_every_refusal_is_plain_words_and_one_try(self):
        for status, code, words in ((401, "invalid_api_key", "refused the key"), (403, "", "refused the key"),
                                    (429, "credit_balance_exhausted", "out of credit"),
                                    (429, "insufficient_quota", "out of credit"),
                                    (429, "project_spend_limit_exceeded", "spending limit"),
                                    (429, "organization_usage_limit_exceeded", "spending limit"),
                                    (404, "model_not_found", "can't use")):
            with self.subTest(code=code or status):
                self.homes.clear()
                self.live.no, self.live.refused = (status, code), 0
                await self.on()
                self.link.session.key(True)
                await self.until(lambda: self.engine() == "local" and self.told(), "the local voice")
                self.assertIn(words, self.page())
                self.assertIn("The local voice took over.", self.page())
                self.assertEqual(len(self.told()), 1)
                self.assertLessEqual(len(self.told()[0]), 75)           # the pop-up has two lines
                self.assertIn("The local voice is on.", self.told()[0])
                await asyncio.sleep(0.1)
                self.assertEqual((self.live.refused, self.cost()[2]), (1, 0))
                self.assertNotIn("secret text", str(self.service.hub.snapshot()))
                self.assertNotIn(KEY, str(self.service.hub.snapshot()))

    async def test_no_way_to_openai(self):
        self.live.no = (503, "")
        await self.on()
        self.link.session.key(True)
        await self.until(lambda: self.engine() == "local" and self.told(), "the local voice", timeout=8)
        self.assertEqual(self.live.refused, 3)
        self.assertEqual(self.told()[0], "GPT-Live can't be reached. Say that again. The local voice is on.")
        self.assertIn("voice gpt-live", self.page())

    async def test_credit_that_runs_out_in_the_middle_loses_no_answer(self):
        await self.on()
        peer = await self.open()
        task = await self.ask(peer, "Fill in the form.")
        peer.send("error", error={"type": "billing_error", "code": "credit_balance_exhausted", "message": "secret text"})
        peer.drop()
        await self.until(lambda: self.engine() == "local", "the local voice")
        task.done.set_result(Result("done", "The form is filled in."))
        await self.until(lambda: self.homes and self.homes[-1].said, "the answer")
        self.assertEqual(self.homes[-1].said, ["The form is filled in."])
        self.assertEqual(self.service.desk.stopped, [])

    async def test_a_line_lost_while_nobody_talks_is_not_opened_again(self):
        await self.on()
        peer = await self.open()
        peer.says("Good morning.")
        await self.until(lambda: self.link.audio and not self.voice._engine.player.active, "the end of the speech")
        await asyncio.sleep(0.3)            # before the clock moves, so that its last sound is in the past
        self.clock.ahead += 8
        await asyncio.sleep(0.15)
        peer.drop()
        await self.until(lambda: self.voice._engine._sock is None, "the loss")
        await asyncio.sleep(1)
        self.assertEqual((len(self.live.peers), self.engine(), self.state()), (1, "cloud", "ready"))
        await self.open(2)

    async def test_a_question_lost_with_the_line_is_not_lost_in_silence(self):
        await self.on()
        peer = await self.open()
        peer.heard("What is on my screen?")
        await self.until(lambda: self.service.hub.get("transcript"), "the words")
        await asyncio.sleep(0.05)
        self.clock.ahead += 8                   # longer than a pause, and nobody took it on
        await asyncio.sleep(0.15)
        peer.drop()
        peer = await self.ready(2)
        await self.until(lambda: self.notes_to(peer), "the note")
        self.assertEqual(self.notes_to(peer), [DROPPED])
        peer.says("The line dropped. Say it again, please.")
        await self.until(lambda: self.link.audio and not self.voice._engine.player.active, "the end of the speech")
        peer.drop()
        peer = await self.ready(3)
        await asyncio.sleep(0.1)
        self.assertEqual(self.notes_to(peer), [])

    async def test_an_answer_on_a_dying_line_is_told_on_the_next(self):
        await self.on()
        self.live.deaf = True                   # it confirms nothing, like a line that is already dead
        peer = await self.open()
        task = await self.ask(peer, "Fill in the form.")
        task.done.set_result(Result("done", "The form is filled in."))
        await self.until(lambda: self.notes_to(peer), "the answer")
        self.live.deaf = False
        peer.drop()
        peer = await self.ready(2)
        await self.until(lambda: self.notes_to(peer), "the answer again")
        self.assertEqual(self.notes_to(peer), ["The form is filled in."])
        await asyncio.sleep(0.1)
        peer.drop()                             # OpenAI has it now, but nobody has said it
        peer = await self.ready(3)
        await self.until(lambda: self.notes_to(peer), "the answer once more")
        self.assertEqual(self.notes_to(peer), ["The form is filled in."])
        await asyncio.sleep(0.1)
        peer.says("It is filled in.", start=5000)
        await self.until(lambda: not self.voice._engine._sent, "the end of it")
        await self.voice.start("local")
        self.assertEqual(self.homes[-1].said, [])           # heard, so not twice

    async def test_an_answer_that_was_not_said_yet_survives_a_switch_by_hand(self):
        await self.on()
        peer = await self.open()
        task = await self.ask(peer, "Fill in the form.")
        peer.says("On it.", start=3000)
        await self.until(lambda: self.link.audio and self.voice._engine.player.over, "the end of the speech")
        task.done.set_result(Result("done", "The form is filled in."))
        await self.until(lambda: self.notes_to(peer), "the answer")
        await asyncio.sleep(0.05)
        self.assertIsNone(await self.voice.start("local"))
        self.assertEqual(self.homes[-1].said, ["The form is filled in."])

    async def test_voice_off_leaves_the_answers_on_the_page(self):
        await self.on()
        peer = await self.open()
        first = await self.ask(peer, "Fill in the form.")
        second = await self.ask(peer, "Open the chart.", "item_2", 9000)
        first.done.set_result(Result("done", "The form is filled in."))
        await self.until(lambda: self.notes_to(peer), "the answer")
        await self.voice.stop()
        second.done.set_result(Result("done", "The chart is open."))
        await self.until(lambda: self.page() == "The chart is open.", "the page")
        self.assertEqual(str(self.service.hub.get("transcript")).count("The form is filled in."), 1)

    async def test_a_short_question_on_a_dead_line_is_noted(self):
        await self.on()
        self.link.session.key(True)
        await self.ready()
        await asyncio.sleep(SPOKE_S)
        self.link.session.key(False)
        await asyncio.sleep(0.02)
        self.clock.ahead += 8
        await asyncio.sleep(0.15)
        self.live.peer.drop()
        peer = await self.ready(2)
        await self.until(lambda: self.notes_to(peer) == [DROPPED], "the note")

    async def test_an_answer_that_is_never_said_is_on_the_page(self):
        await self.on(idleSeconds=10)
        peer = await self.open()
        task = await self.ask(peer, "Fill in the form.")
        task.done.set_result(Result("done", "The form is filled in."))
        await self.until(lambda: self.notes_to(peer), "the answer")
        await asyncio.sleep(0.1)
        self.clock.ahead += 12
        await asyncio.sleep(0.15)
        self.assertNotIn("The form is filled in.", str(self.service.hub.get("transcript")))
        self.clock.ahead += 4
        await self.until(lambda: self.page() == "The form is filled in.", "the page")
        self.assertEqual(self.voice._engine._sent, {})

    async def test_a_hold_that_loses_its_line_is_heard_whole_by_the_next(self):
        await self.on()
        self.link.session.key(True)
        peer = await self.ready()
        self.feed(*range(100, 150))
        await self.until(lambda: len(self.heard(peer)) >= 50, "the first half")
        peer.drop()
        self.feed(*range(150, 160))
        peer = await self.ready(2)
        self.feed(*range(160, 200))
        self.link.session.key(False)
        await self.until(lambda: len(self.heard(peer)) >= 100, "all of it")
        self.assertEqual(self.heard(peer)[:100], list(range(100, 200)))
        self.assertEqual(self.notes_to(peer), [])

    async def test_a_request_that_runs_is_not_heard_again_after_a_lost_line(self):
        await self.on()
        self.link.session.key(True)
        peer = await self.ready()
        self.feed(*range(100, 150))
        await self.ask(peer, "Delete the draft.")       # he still holds the key
        self.feed(*range(150, 160))
        await self.until(lambda: len(self.heard(peer)) >= 60, "the sound")
        peer.drop()
        peer = await self.ready(2)
        self.feed(200)
        await self.until(lambda: 200 in self.heard(peer), "the sound")
        self.assertEqual(self.heard(peer), [*range(150, 160), 200])
        self.assertEqual(len(self.service.desk.asked), 1)

    async def test_a_press_without_words_is_no_reason_for_another_connection(self):
        await self.on()
        await self.open()
        self.clock.ahead += 8
        await asyncio.sleep(0.15)
        self.live.peer.drop()
        await asyncio.sleep(1)
        self.assertEqual(len(self.live.peers), 1)

    async def test_one_lost_question_opens_one_connection_and_no_chain_of_them(self):
        await self.on(idleSeconds=120)
        peer = await self.open()
        peer.heard("What is on my screen?")
        await self.until(lambda: self.service.hub.get("transcript"), "the words")
        await asyncio.sleep(0.05)
        self.clock.ahead += 20
        await asyncio.sleep(0.15)
        peer.drop()
        peer = await self.ready(2)
        await self.until(lambda: self.notes_to(peer), "the note")
        self.clock.ahead += 8
        await asyncio.sleep(0.15)
        peer.drop()
        await asyncio.sleep(1.2)
        self.assertEqual(len(self.live.peers), 2)

    async def test_a_question_is_asked_for_again_while_another_request_runs(self):
        await self.on()
        peer = await self.open()
        await self.ask(peer, "Fill in the form.")
        self.service.hub.set("tasks", [{"id": self.service.desk.asked[0].id, "state": "working", "text": "Fill in the form."}])
        peer.heard("And what is on my screen?", start=9000)
        await self.until(lambda: "screen" in str(self.service.hub.get("transcript")), "the words")
        peer.drop()
        peer = await self.ready(2)
        await self.until(lambda: self.notes_to(peer), "the note")
        self.assertEqual(self.notes_to(peer), [f"{DROPPED} {RUNNING}"])
        self.assertIn("Fill in the form.", self.notes_to(peer, "thinking")[0])      # so that it isn't asked for again

    async def test_a_running_request_is_never_asked_for_again(self):
        await self.on()
        peer = await self.open()
        await self.ask(peer, "Send the mail.")
        self.service.hub.set("tasks", [{"id": self.service.desk.asked[0].id, "state": "working", "text": "Send the mail."}])
        peer.says("On it.", samples=16000 * 2, start=3000)
        await self.until(lambda: self.voice._engine.player.active, "speech")
        peer.drop()
        peer = await self.ready(2)
        await self.until(lambda: self.notes_to(peer, "thinking"), "what runs")
        self.assertIn("Send the mail.", self.notes_to(peer, "thinking")[0])
        self.assertEqual(self.notes_to(peer), [])
        peer.heard("Thanks.", start=9000)
        await self.until(lambda: "Thanks" in str(self.service.hub.get("transcript")), "the word")
        self.assertIsNone(await self.voice.start("local"))
        self.assertEqual(self.homes[-1].said, [STILL_RUNS])

    async def test_a_hand_over_that_is_heard_again_is_not_asked_for_too(self):
        await self.on()
        self.link.session.key(True)
        peer, gate, window = await self.ready(), asyncio.Event(), self.voice.window

        async def slow():
            await gate.wait()
            return await window()

        with patch.object(self.voice, "window", slow):
            self.feed(*range(100, 120))
            peer.heard("Delete the")
            peer.delegate("item_1")
            await self.until(lambda: self.voice._engine._handing and len(self.heard(peer)) >= 20, "the hand-over")
            peer.drop()
            peer = await self.ready(2)
            gate.set()
            await self.until(lambda: len(self.heard(peer)) >= 20, "the sound")
        await asyncio.sleep(0.2)
        self.assertEqual((self.notes_to(peer), self.service.desk.asked), ([], []))

    async def test_a_hand_over_from_the_hold_before_is_asked_for(self):
        await self.on()
        peer, gate, window = await self.open(), asyncio.Event(), self.voice.window

        async def slow():
            await gate.wait()
            return await window()

        with patch.object(self.voice, "window", slow):
            peer.heard("Send the mail.")
            peer.delegate("item_1")
            await self.until(lambda: self.voice._engine._handing, "the hand-over")
            await asyncio.sleep(HOLD_S + 0.05)
            self.link.session.key(True)         # a new hold, and only this one is sent again
            self.feed(*range(100, 110))
            await self.until(lambda: 109 in self.heard(peer), "the sound")
            peer.drop()
            peer = await self.ready(2)
            gate.set()
            await self.until(lambda: self.notes_to(peer) == [ASK_AGAIN], "the question")
        self.assertEqual(self.service.desk.asked, [])

    async def test_with_the_speaker_off_a_lost_line_opens_nothing(self):
        await self.on()
        peer = await self.open()
        await asyncio.to_thread(self.link.session.set_mute, False, True)
        peer.heard("What is on my screen?")
        await self.until(lambda: self.service.hub.get("transcript"), "the words")
        await asyncio.sleep(0.05)
        peer.drop()
        await self.until(lambda: self.page() == SAY_AGAIN, "the page")
        await asyncio.sleep(0.9)
        self.assertEqual(len(self.live.peers), 1)

    async def test_an_old_loss_takes_no_try_from_the_next_talk(self):
        await self.on()
        peer = await self.open()
        peer.drop()
        peer = await self.ready(2)
        await self.rest(peer)
        self.clock.ahead += 3600
        self.live.no = (503, "")
        self.link.session.key(True)
        await self.until(lambda: self.live.refused == 1, "a refusal")
        self.live.no = None
        await self.ready(3)
        self.link.session.key(False)
        self.assertEqual(self.engine(), "cloud")

    async def test_his_permission_taken_back_ends_it_also_while_it_is_closed(self):
        await self.on()
        await self.rest(await self.open())
        self.prefs.update(cloudAllowed=False)
        await self.until(lambda: self.engine() == "local", "the local voice")
        self.assertIn("needs your yes", self.page())

    async def test_a_server_that_takes_the_call_and_says_nothing(self):
        await self.on()
        self.live.dumb = True
        with patch.object(engine_module, "STARTED_S", 0.3):        # it is 8 s, which the clock here adds
            self.link.session.key(True)
            await self.until(lambda: self.live.peers, "a connection")
            self.link.session.key(False)
            for count in (1, 2):
                await self.until(lambda: len(self.live.peers) == count, "a try")
                self.clock.ahead += 8
            await self.until(lambda: self.engine() == "local", "the local voice")
        self.assertEqual(len(self.live.peers), 2)

    async def test_half_a_hand_over_is_told_to_him_and_not_to_a_model(self):
        await self.on()
        peer, gate, window = await self.open(), asyncio.Event(), self.voice.window

        async def slow():
            await gate.wait()
            return await window()

        with patch.object(self.voice, "window", slow):
            peer.heard("Delete the")
            peer.delegate("item_1")
            await self.until(lambda: self.voice._engine._handing, "the hand-over")
            self.assertIsNone(await self.voice.start("local"))
            gate.set()
        self.assertEqual((self.homes[-1].said, self.service.desk.asked), ([SAY_AGAIN], []))

    async def test_words_he_typed_go_to_no_one_else(self):
        await self.on()
        peer = await self.open()
        await self.ask(peer, "Open the chart.")
        self.service.hub.set("tasks", [*self.service.hub.get("tasks"),
                                       {"id": "T98", "state": "working", "text": "Open the chart."},
                                       {"id": "T99", "state": "working", "text": "A typed secret."}])
        self.clock.ahead += 6
        notes = await self.until(lambda: " ".join(self.notes_to(peer, "thinking")), "the work")
        self.assertIn("T99 another request", notes)
        self.assertNotIn("typed secret", str(peer.events))

    async def test_a_lock_also_ends_the_trying(self):
        await self.on()
        peer = await self.open()
        peer.heard("What is on my screen?")
        await self.until(lambda: self.service.hub.get("transcript"), "the words")
        peer.drop()
        await self.until(lambda: self.voice._engine._retry is not None, "the next try")
        self.voice.action("away", "")
        await self.until(lambda: self.voice._engine._retry is None, "the end")
        await asyncio.sleep(0.8)
        self.assertEqual((len(self.live.peers), self.service.awareness.on), (1, False))


if __name__ == "__main__":
    unittest.main()
