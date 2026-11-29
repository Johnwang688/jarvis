"""Trace voice turns and playback cutoffs using local engine doubles."""

from threading import Event
import unittest
from unittest.mock import patch

from jarvis.v3.voice.hearing import FRAME_MS, Hearing, MAX_UTTERANCE_MS
from jarvis.v3.voice.session import VoiceSession
from jarvis.v3.voice.turns import VoiceTurns
from voice_session_check import Brain, CANCELLED, Detector, QUIET, RAW, Rows, Transcriber, Voice, WAIT
from voice_speech_check import FakeTranscriber


class VoiceLog(Rows):
    def __init__(self):
        super().__init__()
        self.fail = False
        self.check_unlocked = None
        self.lock_checks = []

    def write(self, kind, **fields):
        if self.check_unlocked is not None:
            unlocked = self.check_unlocked()
            self.lock_checks.append(unlocked)
            assert unlocked, "record written under the voice turns lock"
        self.add((kind, fields))
        if self.fail:
            raise OSError("fixture log failure")

    def records(self, kind):
        return [fields for name, fields in self.rows if name == kind]

    def record(self, kind, count=1):
        self.wait(lambda rows: sum(name == kind for name, _ in rows) >= count)
        return self.records(kind)[count - 1]


class VoiceLogWiringCheck(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.log = VoiceLog()
        self.brain, self.asr, self.cpu = Brain(), Transcriber(), Voice("fixture")
        self.events, self.last_chunks = Rows(), Rows()
        self.turns = VoiceTurns(self.brain, clock=lambda: self.now, on_event=lambda *_a, **_kw: None,
                                log=self.log)
        self.addCleanup(self.turns.close)

    def open(self):
        self.session = VoiceSession(
            self.turns, transcriber=self.asr, voices=(self.cpu, None), names=lambda: (),
            on_event=lambda kind, **fields: self.events.add((kind, fields)), on_audio=self.chunk,
            clock=lambda: self.now, detector=Detector(), end_silence_ms=500, quiet=lambda: False, log=self.log,
        )
        self.addCleanup(self.session.close)
        self.session.start()
        self.asr.warmed.wait(bool)

    def chunk(self, id, _pcm, _rate, _first, last):
        if last:
            self.last_chunks.add(id)

    def utterance(self, text, *, cancelled=CANCELLED):
        self.asr.lines.append(text)
        silence = None if cancelled is None else QUIET
        for count, raw, paired in ((8, RAW, cancelled), (25, QUIET, silence)):
            for _ in range(count):
                self.now += FRAME_MS / 1000
                self.session.feed(raw, paired)

    def begin_turn(self, text="Check the fixture."):
        self.utterance(f"Jarvis {text}")
        self.brain.inputs.wait(lambda rows: text in rows)
        return self.brain.turn

    def event(self, kind, count=1):
        self.events.wait(lambda rows: sum(name == kind for name, _ in rows) >= count)
        return [fields for name, fields in self.events.rows if name == kind][count - 1]

    def begin_reply(self):
        turn = self.begin_turn()
        self.brain.emit("reply", text="The fixture answer is ready.")
        self.last_chunks.wait(bool)
        return turn

    def fence(self):
        complete = Event()
        handle = self.session._handle

        def observe(action, *args):
            if action == "fixture_fence":
                complete.set()
            else:
                handle(action, *args)

        with patch.object(self.session, "_handle", side_effect=observe):
            self.session._post("fixture_fence")
            self.assertTrue(complete.wait(WAIT))

    def test_completed_reply_records_sentences_receipts_tools_and_hearing_metadata(self):
        self.open()
        with patch.object(self.session, "_final", wraps=self.session._final) as final:
            turn_id = self.begin_turn()
        heard = final.call_args.args[1]
        self.brain.emit("tool_start")
        self.brain.emit("tool_end", name="fixture_lookup", outcome="ok", changes_state=False)
        sentences = ["The fixture answer is ready.", "Everything is in order."]
        self.brain.emit("reply", text=" ".join(sentences))
        self.last_chunks.wait(lambda rows: len(rows) == len(sentences))
        self.session.played(self.last_chunks.rows[0])
        self.fence()
        self.assertEqual(self.log.records("turn"), [])
        self.session.played(self.last_chunks.rows[1])
        record = self.log.record("turn")
        self.assertEqual(self.log.records("turn"), [record])
        self.assertEqual(record["turn_id"], turn_id)
        self.assertEqual(record["heard"], "Check the fixture.")
        self.assertEqual(record["said"], sentences)
        self.assertEqual(record["played"], len(sentences))
        self.assertEqual(record["outcome"], "reply")
        self.assertIs(record["cut"], False)
        self.assertEqual(record["end_reason"], "silence")
        self.assertEqual(record["silence_ms"], 500)
        self.assertEqual(record["decode_ms"], heard["decode_ms"])
        self.assertEqual(record["audio_ms"], heard["audio_ms"])
        self.assertIsNotNone(record["first_audio_ms"])
        self.assertIsNotNone(record["first_ack_s"])
        self.assertIsNotNone(record["first_say_s"])
        self.assertIsNotNone(record["end_s"])
        self.assertEqual(record["tools"], [{"name": "fixture_lookup", "outcome": "ok"}])
        self.assertIs(record["approval_asked"], False)
        self.assertNotIn("error", record)

    def test_key_interrupt_records_one_cutoff_and_one_cut_turn(self):
        self.open()
        turn = self.begin_reply()
        self.session.key(True)
        record = self.log.record("turn")
        self.fence()
        self.assertEqual(self.log.records("cutoff"),
                         [{"cause": "key", "sentences": 1, "what": ["reply"], "turn_id": turn}])
        self.assertIs(record["cut"], True)
        self.assertEqual(record["outcome"], "interrupted")
        self.assertEqual(record["played"], 0)

    def check_capture_cutoff(self, words, cause, *, cancelled):
        self.open()
        turn = self.begin_reply()
        self.utterance(words, cancelled=cancelled)
        record = self.log.record("cutoff")
        self.assertEqual(record, {"cause": cause, "sentences": 1, "what": ["reply"], "turn_id": turn,
                                  "words": words, "echo": True, "uncancelled_echo": cancelled is None})

    def test_wake_stop_records_decoded_words(self):
        self.check_capture_cutoff("Jarvis stop", "stop_word", cancelled=CANCELLED)

    def test_wake_request_records_decoded_words(self):
        self.check_capture_cutoff("Jarvis what time is it", "wake_request", cancelled=None)

    def test_superseded_playback_is_logged_only_once_across_close(self):
        self.open()
        old = self.begin_reply()
        self.turns.heard("Send another fixture request.")
        new = self.brain.turn
        self.assertEqual(self.log.record("cutoff"),
                         {"cause": "new_turn", "sentences": 1, "what": ["reply"], "turn_id": old})
        self.turns.close()
        self.turns.close()
        self.fence()
        records = self.log.records("turn")
        self.assertEqual([(r["turn_id"], r["outcome"], r["cut"]) for r in records],
                         [(old, "superseded", True), (new, "closed", False)])
        self.assertEqual(len(self.log.records("cutoff")), 1)

    def test_approval_flush_excludes_prompt_and_counts_only_played_sentences(self):
        self.open()
        turn = self.begin_turn()
        self.brain.emit("step_end", has_tools=False, text="The fixture has a preliminary result.")
        self.last_chunks.wait(bool)
        self.brain.pending = [{"id": "fake-card", "digest": "fake-digest", "tool": "vault_add",
                               "expires_in": 100, "card": {"title": "Write a fixture note", "rows": []}}]
        self.brain.emit("approval_pending")
        self.assertEqual(self.log.record("cutoff"),
                         {"cause": "approval", "sentences": 1, "what": ["reply"], "turn_id": turn})
        self.event("asking")
        self.brain.pending.clear()
        self.brain.emit("reply", text="")
        record = self.log.record("turn")
        self.assertIs(record["approval_asked"], True)
        self.assertEqual(record["said"], ["The fixture has a preliminary result."])
        self.assertEqual(record["played"], 0)

    def test_synthesis_failure_records_one_dropped_item(self):
        self.cpu.fail = True
        self.open()
        turn = self.begin_turn()
        self.brain.emit("reply", text="This fixture sentence will fail.")
        self.assertEqual(self.log.record("cutoff"),
                         {"cause": "speech_failed", "sentences": 1, "what": ["reply"], "turn_id": turn})
        self.assertEqual(self.log.record("turn")["played"], 0)

    def test_playback_deadline_records_one_dropped_item(self):
        self.open()
        delivered = Rows()
        notify = self.session._speaking._on_done

        def done(id):
            notify(id)
            delivered.add(id)

        with patch.object(self.session._speaking, "_on_done", side_effect=done):
            turn = self.begin_reply()
            delivered.wait(bool)
        self.now += 3
        self.fence()
        self.assertEqual(self.log.records("cutoff"),
                         [{"cause": "playback_timeout", "sentences": 1, "what": ["reply"], "turn_id": turn}])
        self.assertEqual(self.log.record("turn")["played"], 0)

    def test_forced_empty_flush_writes_no_cutoff(self):
        self.open()
        self.begin_turn()
        self.session.key(True)
        self.event("flush")
        self.fence()
        self.assertEqual(self.log.records("cutoff"), [])

    def test_log_failure_does_not_interrupt_session_or_turns(self):
        self.log.fail = True
        self.open()
        self.begin_reply()
        self.session.key(True)
        self.log.record("cutoff")
        self.log.record("turn")

        self.asr.lines.append("Another fixture request.")
        self.session.feed(RAW, CANCELLED)
        self.session.key(False)
        self.brain.inputs.wait(lambda rows: "Another fixture request." in rows)
        self.brain.emit("reply", text="The second fixture reply is ready.")
        self.last_chunks.wait(lambda rows: len(rows) == 2)
        self.session.played(self.last_chunks.rows[-1])
        self.assertEqual(self.log.record("turn", 2)["played"], 1)

    def test_turn_records_are_written_outside_lock_and_include_code_built_speech(self):
        self.log.check_unlocked = lambda: not self.turns._lock.locked()
        speech = Rows()
        self.addCleanup(self.turns.subscribe(lambda kind, **fields: speech.add(fields) if kind == "say" else None))
        self.turns.heard("Check the fixture.")
        self.brain.emit("error", reason="connect_timeout")
        [sentence] = speech.rows
        self.turns.spoken(sentence["id"])
        record = self.log.record("turn")
        self.assertEqual(self.log.lock_checks, [True])
        self.assertEqual(record["outcome"], "error")
        self.assertEqual(record["error"], "connect_timeout")
        self.assertEqual(record["said"], [sentence["text"]])
        self.assertEqual(record["played"], 1)


class HearingEndReasonCheck(unittest.TestCase):
    def final(self, reason):
        events = Rows()
        hearing = Hearing(FakeTranscriber(), on_event=lambda kind, **fields: events.add((kind, fields)),
                          detector=Detector(), end_silence_ms=500)
        self.addCleanup(hearing.close)
        if reason == "key":
            hearing.key(True)
            hearing.feed(RAW)
            hearing.key(False)
        elif reason == "silence":
            for _ in range(8):
                hearing.feed(RAW)
            for _ in range(25):
                hearing.feed(QUIET)
        else:
            for _ in range(MAX_UTTERANCE_MS // FRAME_MS):
                hearing.feed(RAW)
        events.wait(lambda rows: any(kind == "final" for kind, _ in rows))
        return next(fields for kind, fields in events.rows if kind == "final")

    def test_silence_end(self):
        self.assertEqual(self.final("silence")["end_reason"], "silence")

    def test_key_release(self):
        self.assertEqual(self.final("key")["end_reason"], "key")

    def test_max_length(self):
        self.assertEqual(self.final("max_length")["end_reason"], "max_length")


if __name__ == "__main__":
    unittest.main()
