"""Acceptance checks for the owner-only voice log (VT-1). Written before the build; do not edit."""

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from jarvis import config
from jarvis.v3.voice import voice_log
from jarvis.v3.voice.voice_log import (
    MAX_TEXT, RETENTION_DAYS, TRUNCATED_MARK, VoiceLog, format_record, read_records,
)


def epoch(year, month, day, hour=12, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second).timestamp()


class VoiceLogCheck(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())) / "data"
        self.data.mkdir(mode=0o700)
        self.now = epoch(2026, 11, 29, 14, 5, 9)
        self.root = self.data / "voice" / "log"

    def make(self, **kwargs):
        log = VoiceLog(self.data, clock=lambda: self.now, **kwargs)
        self.addCleanup(log.close)
        return log

    def lines(self, day="2026-11-29"):
        path = self.root / f"{day}.jsonl"
        return [json.loads(line) for line in path.read_text("utf-8").splitlines()]

    def test_turn_record_lands_in_day_file_owner_only(self):
        log = self.make()
        log.write("turn", heard="open spotify", said=["Opening Spotify."], silence_ms=512)
        self.assertTrue(log.flush())
        [record] = self.lines()
        self.assertEqual(record["kind"], "turn")
        self.assertEqual(record["heard"], "open spotify")
        self.assertEqual(record["said"], ["Opening Spotify."])
        self.assertEqual(record["silence_ms"], 512)
        self.assertAlmostEqual(record["at"], self.now)
        self.assertEqual(stat.S_IMODE(os.stat(self.root).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.root / "2026-11-29.jsonl").st_mode), 0o600)

    def test_day_comes_from_clock_at_write_time(self):
        log = self.make()
        log.write("cutoff", cause="key")
        self.now = epoch(2026, 11, 30, 0, 0, 1)
        log.write("cutoff", cause="stop_word")
        self.assertTrue(log.flush())
        self.assertEqual([r["cause"] for r in self.lines("2026-11-29")], ["key"])
        self.assertEqual([r["cause"] for r in self.lines("2026-11-30")], ["stop_word"])

    def test_unknown_kind_is_dropped(self):
        log = self.make()
        log.write("audio", pcm="x")
        log.write("turn", heard="hi")
        self.assertTrue(log.flush())
        self.assertEqual([r["kind"] for r in self.lines()], ["turn"])

    def test_long_text_is_cut_everywhere(self):
        log = self.make()
        long = "a" * (MAX_TEXT + 500)
        log.write("turn", heard=long, said=[long], tools=[{"name": long}])
        self.assertTrue(log.flush())
        [record] = self.lines()
        for value in (record["heard"], record["said"][0], record["tools"][0]["name"]):
            self.assertEqual(len(value), MAX_TEXT)
            self.assertTrue(value.endswith(TRUNCATED_MARK))

    def test_unencodable_value_becomes_null(self):
        log = self.make()
        log.write("turn", heard="ok", weird=object(), nan=float("nan"))
        self.assertTrue(log.flush())
        [record] = self.lines()
        self.assertIsNone(record["weird"])
        self.assertIsNone(record["nan"])

    def test_write_does_not_block_on_disk(self):
        log = self.make()
        gate = threading.Event()
        real_open = os.open

        def slow_open(*args, **kwargs):
            gate.wait(5)
            return real_open(*args, **kwargs)

        with patch.object(voice_log.os, "open", side_effect=slow_open):
            started = threading.Event()
            done = threading.Event()

            def writer():
                started.set()
                log.write("turn", heard="hi")
                done.set()

            threading.Thread(target=writer, daemon=True).start()
            self.assertTrue(done.wait(1), "write blocked on the disk")
            gate.set()
            self.assertTrue(log.flush())

    def test_failures_never_raise(self):
        log = self.make()
        with patch.object(voice_log.os, "open", side_effect=OSError("disk gone")):
            log.write("turn", heard="hi")
            self.assertTrue(log.flush())
        log.write("turn", heard="after")
        self.assertTrue(log.flush())
        self.assertEqual([r["heard"] for r in self.lines()], ["after"])

    def test_symlinked_log_directory_is_not_followed(self):
        elsewhere = self.data / "elsewhere"
        elsewhere.mkdir()
        (self.data / "voice").mkdir(mode=0o700)
        os.symlink(elsewhere, self.root)
        log = self.make()
        log.write("turn", heard="secret words")
        self.assertTrue(log.flush())
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_symlinked_day_file_is_not_followed(self):
        self.root.mkdir(parents=True, mode=0o700)
        target = self.data / "target.txt"
        target.write_text("")
        os.symlink(target, self.root / "2026-11-29.jsonl")
        log = self.make()
        log.write("turn", heard="secret words")
        self.assertTrue(log.flush())
        self.assertEqual(target.read_text(), "")

    def test_prune_keeps_exactly_the_retention_window(self):
        self.root.mkdir(parents=True, mode=0o700)
        log = self.make()  # Created first: its own start-up prune must not take the count.
        today = datetime.fromtimestamp(self.now).date()
        kept_edge = today - timedelta(days=RETENTION_DAYS)
        gone = today - timedelta(days=RETENTION_DAYS + 1)
        for day in (today, kept_edge, gone):
            (self.root / f"{day.isoformat()}.jsonl").write_text("{}\n")
        (self.root / "notes.txt").write_text("keep")
        (self.root / "2020-01-01.json").write_text("keep")
        self.assertEqual(log.prune(), 1)
        names = sorted(p.name for p in self.root.iterdir())
        self.assertEqual(names, sorted([f"{today}.jsonl", f"{kept_edge}.jsonl", "notes.txt", "2020-01-01.json"]))

    def test_writer_prunes_on_first_write_of_the_day(self):
        self.root.mkdir(parents=True, mode=0o700)
        old = (datetime.fromtimestamp(self.now).date() - timedelta(days=RETENTION_DAYS + 5)).isoformat()
        (self.root / f"{old}.jsonl").write_text("{}\n")
        log = self.make()
        log.write("turn", heard="hi")
        self.assertTrue(log.flush())
        self.assertFalse((self.root / f"{old}.jsonl").exists())

    def test_close_flushes_and_later_writes_are_ignored(self):
        log = self.make()
        log.write("turn", heard="one")
        log.close()
        log.close()
        log.write("turn", heard="two")
        self.assertEqual([r["heard"] for r in self.lines()], ["one"])

    def test_read_records_newest_window_oldest_first(self):
        log = self.make()
        self.now = epoch(2026, 11, 28, 9)
        log.write("turn", heard="yesterday")
        self.now = epoch(2026, 11, 29, 9)
        log.write("turn", heard="first")
        log.write("cutoff", cause="key")
        self.assertTrue(log.flush())
        with open(self.root / "2026-11-29.jsonl", "a", encoding="utf-8") as stream:
            stream.write("not json\n[1, 2]\n")
        today = read_records(self.data, days=1, clock=lambda: self.now)
        self.assertEqual([r.get("heard", r.get("cause")) for r in today], ["first", "key"])
        both = read_records(self.data, days=2, clock=lambda: self.now)
        self.assertEqual([r.get("heard", r.get("cause")) for r in both], ["yesterday", "first", "key"])
        last = read_records(self.data, days=2, limit=1, clock=lambda: self.now)
        self.assertEqual([r.get("cause") for r in last], ["key"])
        self.assertEqual(read_records(self.data / "missing", clock=lambda: self.now), [])

    def test_format_lines(self):
        at = epoch(2026, 11, 29, 14, 5, 9)
        turn = format_record({"kind": "turn", "at": at, "heard": "open spotify", "said": ["Opening", "Spotify."],
                              "end_reason": "silence", "silence_ms": 512, "decode_ms": 180.4, "cut": True})
        self.assertTrue(turn.startswith("14:05:09"))
        for part in ("open spotify", "Opening", "Spotify.", "silence", "512"):
            self.assertIn(part, turn)
        self.assertIn("cut", turn.lower())
        cutoff = format_record({"kind": "cutoff", "at": at, "cause": "wake_request", "words": "jarvis what"})
        self.assertTrue(cutoff.startswith("14:05:09"))
        self.assertIn("cut", cutoff.lower())
        self.assertIn("wake_request", cutoff)
        self.assertIn('"jarvis what"', cutoff)


class VoiceLogCommandCheck(unittest.TestCase):
    def test_voice_log_command_reads_the_v3_dir(self):
        from jarvis.v3 import cli

        data = Path(self.enterContext(tempfile.TemporaryDirectory())) / "v3"
        data.mkdir(mode=0o700)
        log = VoiceLog(data)
        log.write("turn", heard="what time is it", said=["It is two."])
        log.write("cutoff", cause="key")
        log.close()
        parser = argparse.ArgumentParser()
        cli.add_commands(parser.add_subparsers(dest="command", required=True))
        args = parser.parse_args(["voice", "log", "--days", "2", "--limit", "10"])
        out = io.StringIO()
        with patch.object(config, "V3_DIR", data), redirect_stdout(out):
            code = args.func(args)
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("what time is it", text)
        self.assertIn("It is two.", text)
        self.assertIn("key", text)

    def test_empty_log_says_so(self):
        from jarvis.v3 import cli

        data = Path(self.enterContext(tempfile.TemporaryDirectory())) / "v3"
        parser = argparse.ArgumentParser()
        cli.add_commands(parser.add_subparsers(dest="command", required=True))
        args = parser.parse_args(["voice", "log"])
        out = io.StringIO()
        with patch.object(config, "V3_DIR", data), redirect_stdout(out):
            code = args.func(args)
        self.assertEqual(code, 0)
        self.assertTrue(out.getvalue().strip())


if __name__ == "__main__":
    unittest.main()
