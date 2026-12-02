"""Exercise playback pacing with fake engines and local, authenticated helpers."""

from contextlib import ExitStack
from pathlib import Path
import socket
import tempfile
from threading import Event, Thread, current_thread
import time
import unittest
from unittest.mock import Mock, patch

import numpy as np

from jarvis.v3.voice import link as transport, session as voice, wire
from jarvis.v3.voice.turns import VoiceTurns
from voice_link_check import Helper, KEY_TEXT, until
from voice_session_check import Brain, CANCELLED, Detector, RAW, Rows, Transcriber


RATE = 8000
CHUNK_S = wire.CHUNK_MS / 1000
HELPER_CAP_S = 4.0
# Both the daemon and the simulated playback use this accelerated monotonic clock.
# PCM durations and both queue caps are the same as in normal playback.
CLOCK_SPEED = 6
REPLY = "A pebble rolled. A twig snapped. The pond rippled. The wind rose. The clouds passed."


class Clock:
    def __init__(self, speed):
        self.anchor = (0.0, time.monotonic(), speed)

    def __call__(self):
        offset, started, speed = self.anchor
        return offset + (time.monotonic() - started) * speed

    def start(self):
        self.anchor = (self(), time.monotonic(), CLOCK_SPEED)

    def advance(self, seconds):
        offset, started, speed = self.anchor
        self.anchor = (offset + seconds, started, speed)


class SilentVoice:
    def __init__(self, seconds):
        self.seconds = seconds

    def synthesize(self, _text):
        return np.zeros(round(self.seconds * RATE), dtype=np.int16), RATE


class PlaybackHelper(Helper):
    def play_reply(self, clock, sentences):
        # Drain the socket as fast as possible. The simulated speaker drains PCM
        # at the sample rate, leaving idle gaps when the queue runs empty.
        ends_at = peak = dropped = total = 0.0
        ids, receipts, dropped_sentences = {}, [], set()
        finished = 0

        def send_due(now):
            while receipts and receipts[0][0] <= now:
                _, ident = receipts.pop(0)
                self.send(wire.PLAYED, {"id": ident})

        while finished < sentences:
            kind, frame = self.read()
            now = clock()
            send_due(now)
            if kind == wire.EVENT and frame["kind"] == "say":
                ids[frame["n"]] = frame["id"]
            if kind != wire.AUDIO_OUT:
                continue
            index, flags, rate, pcm = frame
            seconds = len(pcm) / (2 * rate)
            queued = max(0, ends_at - now) + seconds
            peak = max(peak, queued)
            if queued > HELPER_CAP_S:
                dropped += seconds
                dropped_sentences.add(index)
            else:
                total += seconds
                ends_at = now + queued
            if flags & wire.LAST:
                if index not in dropped_sentences:
                    receipts.append((ends_at, ids[index]))
                finished += 1
        until(lambda: clock() >= ends_at)
        send_due(clock())
        return peak, dropped, total


class PlaybackPacingCheck(unittest.TestCase):
    def open(self, seconds, *, speed=0, linked=False, approving=None):
        self.clock = Clock(speed)
        self.brain, self.asr, self.engine = Brain(), Transcriber(), SilentVoice(seconds)
        self.chunks, self.events = Rows(), Rows()
        self.turns = VoiceTurns(self.brain, clock=self.clock, on_event=lambda *_a, **_kw: None)
        self.addCleanup(self.turns.close)
        self.session = voice.VoiceSession(
            self.turns, transcriber=self.asr, voices=(self.engine, None), names=tuple,
            clock=self.clock, detector=Detector(), quiet=lambda: False, approving=approving,
            on_event=lambda kind, **fields: self.events.add((kind, fields)),
            on_audio=lambda ident, pcm, rate, first, last: self.chunks.add(
                (ident, len(pcm) / rate, first, last, self.clock())),
        )
        self.addCleanup(self.session.close)
        if linked:
            self.stack = self.enterContext(ExitStack())
            key = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fake-pairing"
            key.touch(mode=0o600)
            key.write_bytes(KEY_TEXT)

            def attach(*, on_event, on_audio):
                self.session.attach(on_event, on_audio)
                return self.session

            self.link = transport.VoiceLink(attach, port=0, key_path=key)
            self.addCleanup(self.link.close)
            self.assertTrue(self.link.start())
            self.helper = self.connect()
        else:
            self.session.start()
        self.asr.warmed.wait(bool)

    def connect(self):
        helper = PlaybackHelper(self.stack, self.link.address).authenticate()
        until(lambda: self.link.status()["connected"])
        return helper

    def advance(self, seconds):
        with self.session._changed:
            self.clock.advance(seconds)
            self.session._changed.notify_all()

    def key_request(self, text, *, already_down=False):
        if not already_down:
            self.session.key(True)
        self.asr.lines.append(text)
        for _ in range(8):
            self.clock.advance(0.02)
            self.session.feed(RAW, CANCELLED)
        self.session.key(False)
        self.brain.inputs.wait(lambda rows: text in rows)

    def reply(self, text=REPLY):
        self.key_request("Describe the fixture.")
        self.brain.emit("reply", text=text)

    def watch_wait(self, *, freeze=False):
        waiting = Event()
        wait = self.session._changed.wait
        delivery = self.session._speaking._workers[1]

        def observe(timeout=None):
            if current_thread() is delivery and timeout is not None:
                waiting.set()
                if freeze:
                    # The fake clock stays still. Only a condition notification
                    # can end this wait, so a timeout cannot mask a missing wake.
                    timeout = None
            return wait(timeout)

        self.enterContext(patch.object(self.session._changed, "wait", observe))
        return waiting

    def handoff_returned(self):
        speaking = self.session._speaking
        with speaking._changed:
            returned = speaking._changed.wait_for(lambda: speaking._handing_off is None, timeout=1)
        self.assertTrue(returned, "The canceled hand-off is still waiting")

    def close_promptly(self):
        workers = self.session._speaking._workers
        closer = Thread(target=self.session.close, daemon=True)
        closer.start()
        closer.join(1)
        self.assertFalse(closer.is_alive(), "Session close left a worker blocked")
        self.assertFalse(any(worker.is_alive() for worker in workers))

    def counter(self, name):
        return self.session.status()["counters"][name]

    def test_1_five_long_sentences_fit_the_helper_queue(self):
        self.assertEqual(voice.PLAYBACK_LEAD_S, 1.0)
        self.open(5, speed=CLOCK_SPEED, linked=True)
        self.reply()
        try:
            peak, dropped, total = self.helper.play_reply(self.clock, 5)
        except (OSError, EOFError, wire.ProtocolError) as exc:
            self.fail(f"The helper could not receive the entire reply: {type(exc).__name__}")
        self.assertTrue(self.link.status()["connected"])
        self.assertEqual(dropped, 0)
        self.assertAlmostEqual(total, 25.0)
        self.assertLessEqual(peak, voice.PLAYBACK_LEAD_S + CHUNK_S + 0.25)
        until(lambda: self.counter("played") == 5)
        self.assertEqual(self.counter("playback_timeouts"), 0)

    def test_2_five_long_sentences_fit_the_daemon_queue(self):
        self.open(5, linked=True)
        peer = self.link._active
        waiting = self.watch_wait()
        held, release = Event(), Event()
        send, audio = peer.send, peer.audio
        offered = []

        def hold_first_audio(data, deadline=None):
            if data[0] == wire.AUDIO_OUT and not held.is_set():
                held.set()
                if not release.wait(3):
                    raise TimeoutError()
            return send(data, deadline)

        def measure(ident, pcm, rate, first, last):
            with peer._changed:
                # Count the offered chunk too. An overflow aborts before it
                # changes _audio_s, so sampling only accepted chunks misses it.
                offered.append(peer._audio_s + len(pcm) / rate)
                audio(ident, pcm, rate, first, last)
            if first and len(offered) == 1:
                held.wait(2)

        with patch.object(peer, "send", hold_first_audio), patch.object(peer, "audio", measure):
            try:
                self.reply()
                self.assertTrue(held.wait(2))
                until(lambda: waiting.is_set() or peer.closed.is_set())
                self.assertLessEqual(max(offered), wire.MAX_QUEUED_AUDIO_S + 1e-12)
                self.assertFalse(peer.closed.is_set())
                self.clock.start()
            finally:
                release.set()
            _, dropped, total = self.helper.play_reply(self.clock, 5)
            self.assertEqual(dropped, 0)
            self.assertAlmostEqual(total, 25.0)
            self.assertLessEqual(max(offered), wire.MAX_QUEUED_AUDIO_S + 1e-12)
            self.assertFalse(peer.closed.is_set())

    def test_3_first_chunk_needs_no_clock_advance_or_pacing_wait(self):
        self.open(5)
        waiting = self.watch_wait()
        self.reply("A pebble rolled.")
        self.chunks.wait(bool)
        self.assertTrue(waiting.wait(1))
        _, _, first, last, sent_at = self.chunks.rows[0]
        self.assertTrue(first)
        self.assertFalse(last)
        self.assertEqual(sent_at, self.clock())

    def test_4_key_flush_wakes_handoff_and_next_turn_is_heard(self):
        self.open(5)
        waiting = self.watch_wait(freeze=True)
        start_flush = Event()
        flush_entered, release_flush = Event(), Event()
        event, handle = self.session._event, self.session._handle

        def hold_key(action, *args):
            if action == "key" and args[0]:
                start_flush.wait(3)
            handle(action, *args)

        def hold_flush(kind, **fields):
            event(kind, **fields)
            if kind == "flush":
                flush_entered.set()
                release_flush.wait(3)

        self.reply("A pebble rolled.")
        self.assertTrue(waiting.wait(1))
        before = self.chunks.rows.copy()
        # Stop the worker before it can publish any other events that might
        # accidentally wake the hand-off if the flush notification is missing.
        with (patch.object(self.session, "_event", hold_flush),
              patch.object(self.session, "_handle", hold_key)):
            try:
                waiting.clear()
                self.session.key(True)
                self.assertTrue(waiting.wait(1))  # The key's mailbox notification has been consumed.
                start_flush.set()
                self.assertTrue(flush_entered.wait(1))
                self.handoff_returned()
            finally:
                start_flush.set()
                release_flush.set()
        self.key_request("Describe the next fixture.", already_down=True)
        self.assertEqual(self.chunks.rows, before)
        self.close_promptly()

    def test_5_disconnect_wakes_handoff_and_replacement_can_speak(self):
        self.open(5, linked=True)
        waiting = self.watch_wait(freeze=True)
        self.reply("A pebble rolled.")
        self.assertTrue(waiting.wait(1))
        with patch.object(self.session, "_send_audio", wraps=self.session._send_audio) as send:
            self.helper.sock.shutdown(socket.SHUT_RDWR)
            until(lambda: not self.link.status()["connected"])
            self.handoff_returned()
            send.assert_not_called()

        replacement = self.connect()
        waiting.clear()
        self.key_request("Describe the next fixture.")
        self.brain.emit("reply", text="A twig snapped.")
        index = None
        while True:
            kind, frame = replacement.read()
            if kind == wire.EVENT and frame["kind"] == "say":
                self.assertEqual(frame["text"], "A twig snapped.")
                index = frame["n"]
            if kind == wire.AUDIO_OUT:
                self.assertEqual(frame[:2], (index, wire.FIRST))
                break
        self.assertTrue(waiting.wait(1))
        self.close_promptly()

    def test_6_second_sentence_waits_for_first_and_preserves_boundaries(self):
        self.open(1.2)
        waiting = self.watch_wait(freeze=True)
        self.reply("A pebble rolled. A twig snapped.")
        self.assertTrue(waiting.wait(1))
        first = self.chunks.rows.copy()
        self.assertEqual(len(first), 6)
        self.assertEqual([(row[2], row[3]) for row in first],
                         [(True, False)] + [(False, False)] * 4 + [(False, True)])
        waiting.clear()
        self.advance(0.1)
        self.assertTrue(waiting.wait(1))
        self.assertEqual(self.chunks.rows, first)
        self.advance(0.11)
        self.chunks.wait(lambda rows: len(rows) > 6)
        second_id, _, starts, ends, starts_at = self.chunks.rows[6]
        self.assertNotEqual(second_id, first[0][0])
        self.assertEqual((starts, ends), (True, False))
        self.assertGreaterEqual(starts_at - first[0][-1], 1.2 - voice.PLAYBACK_LEAD_S)
        self.advance(1.2)
        self.chunks.wait(lambda rows: len(rows) == 12)
        second = self.chunks.rows[6:]
        self.assertTrue(all(row[0] == second_id for row in second))
        self.assertEqual([(row[2], row[3]) for row in second], [(row[2], row[3]) for row in first])

    def test_7_approval_prompt_waits_and_only_the_receipt_opens_the_answer_window(self):
        approving = Mock()
        approving.ask.return_value = True
        approving.pending.return_value = {"expires_in": 60}
        approving.status.return_value = {}
        self.open(2, approving=approving)
        waiting = self.watch_wait()
        self.key_request("Check the fixture request.")
        self.brain.pending = [{"id": "fake-card", "digest": "fake-digest", "tool": "vault_add",
                               "card": {"title": "Add the fixture note", "rows": []}}]
        self.brain.emit("approval_pending")
        self.assertTrue(waiting.wait(1))
        self.assertFalse(any(row[3] for row in self.chunks.rows))
        self.assertIsNone(self.session._answer_until)
        with self.session._changed:
            self.clock.start()
            self.session._changed.notify_all()
        self.chunks.wait(lambda rows: any(row[3] for row in rows))
        end = self.session._playback["fake-card"].ends_at
        until(lambda: self.clock() >= end)
        approving.prompt_finished.assert_not_called()
        self.assertIsNone(self.session._answer_until)

        self.session.played("fake-card")
        self.events.wait(lambda rows: any(kind == "asking" and not fields["voice_waiting"]
                                          for kind, fields in rows))
        approving.prompt_finished.assert_called_once()
        ident, at = approving.prompt_finished.call_args.args
        self.assertEqual(ident, "fake-card")
        self.assertGreaterEqual(at, end)
        self.assertAlmostEqual(self.session._answer_until, at + voice.ANSWER_WINDOW_S)
        self.assertAlmostEqual(self.session._answer_after, at + voice.ECHO_TAIL_S)
        self.assertEqual(self.counter("played"), 1)


if __name__ == "__main__":
    unittest.main()
