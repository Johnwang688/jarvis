"""SM-1 acceptance, card B: dev sessions, the rolled-up brief, the wrap, the tools and the job.

Written by the orchestrator before the build. The builder may not edit this file.
Contract: docs/plans/2026-12-09-session-manager.md and task card B.
"""

from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from jarvis import config
from jarvis.v3 import chat, manager, t3_client
from jarvis.v3.manager import Board
from jarvis.v3.resources import Gate
from jarvis.v3.work import QueuedStart, StartQueued, Thread

from a6b1_acceptance_check import reply
from w1b_acceptance_check import APP, KNOWN, START, Base, FakeWork as W1bWork


T0 = 1_900_000_000.0
PR = "https://github.com/example/app/pull/7"
PR2 = "https://github.com/example/app/pull/9"


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


def th(tid, title, status="running", waiting=False, *, at=T0 + 10, project="sample-app", **extra):
    return Thread(tid, project, title, at, None, "0" * 64, status, waiting, at, **extra)


class Work:
    """The parts of WorkService a session reads."""

    def __init__(self, threads=(), messages=None, queued=(), failures=()):
        self.rows = list(threads)
        self.messages = dict(messages or {})
        self.queued, self.failures, self.shows = list(queued), list(failures), []
        self.drained = 0

    def threads(self, project=None):
        return [t for t in reversed(self.rows) if project is None or t.project == project]

    def set(self, tid, **changes):
        self.rows = [replace(t, **changes) if t.thread_id == tid else t for t in self.rows]

    def show(self, thread_id, *, messages=4):
        self.shows.append(thread_id)
        row = next(t for t in self.rows if t.thread_id == thread_id)
        return t3_client.State(thread_id, row.status, row.waiting_on_owner, 0, row.title, "codex", "m",
                               self.messages.get(thread_id, []))

    def queued_starts(self):
        return list(self.queued)

    def queue_failures(self):
        return list(self.failures)

    def drain_queue(self):
        self.drained += 1
        return None


class Writer:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    def __call__(self, prompt, schema):
        self.calls.append((prompt, schema))
        if self.error is not None:
            raise self.error
        return self.answer(prompt) if callable(self.answer) else self.answer


class FakeFeed:
    def __init__(self):
        self.calls, self.fail = [], False

    def supersede(self, old_id, fields, *, actor="jarvis"):
        if self.fail:
            raise OSError("feed busy")
        self.calls.append((old_id, dict(fields), actor))
        return dict(fields, id=f"b{len(self.calls)}")


class Fixture(unittest.TestCase):
    def setUp(self):
        from jarvis.v3 import sessions

        self.sessions = sessions
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = Clock()
        self.board = Board(self.dir / "manager" / "initiatives.json", clock=self.clock)
        self.store = sessions.SessionStore(self.dir / "manager" / "sessions.json", clock=self.clock)
        self.work = Work()
        self.writer = Writer()
        self.prs = {}
        self.feed = FakeFeed()

    def service(self, **kw):
        args = dict(work=self.work, board=self.board, store=self.store, feed=self.feed, clock=self.clock,
                    writer=self.writer, pr_state=lambda url: self.prs.get(url))
        args.update(kw)
        return self.sessions.SessionService(**args)


class Store(Fixture):
    def test_one_open_session_persisted_privately_and_ended_with_its_wrap(self):
        made = self.store.create("Ship the session manager", ("a" * 12,), ("t-1",))
        self.assertRegex(made.id, r"^[0-9a-f]{12}$")
        self.assertEqual((made.goal, made.started_at, made.ended_at, made.initiatives, made.threads, made.revision),
                         ("Ship the session manager", T0, None, ("a" * 12,), ("t-1",), 0))
        self.assertEqual(self.store.current(), made)
        with self.assertRaises(self.sessions.SessionError) as caught:
            self.store.create("Another goal")
        self.assertIn("Ship the session manager", str(caught.exception))
        path = self.dir / "manager" / "sessions.json"
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(path.parent).st_mode), 0o700)
        self.clock.now += 3600
        ended = self.store.end(made.id, "Wrap text.")
        self.assertEqual((ended.ended_at, ended.wrap), (T0 + 3600, "Wrap text."))
        self.assertIsNone(self.store.current())
        again = self.sessions.SessionStore(path, clock=self.clock)
        self.assertEqual(again.last_ended(), ended)
        self.assertEqual(again.create("Next goal").goal, "Next goal")

    def test_a_malformed_store_fails_closed_and_is_kept(self):
        path = self.dir / "manager" / "sessions.json"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text("[]")
        path.chmod(0o600)
        with self.assertRaises(self.sessions.SessionError):
            self.store.current()
        with self.assertRaises(self.sessions.SessionError):
            self.store.create("Goal")
        self.assertEqual(path.read_text(), "[]")

    def test_default_store_follows_config(self):
        with patch.object(config, "V3_DIR", self.dir):
            self.assertEqual(self.sessions.default_store().path, self.dir / "manager" / "sessions.json")


class Service(Fixture):
    def test_start_refuses_a_second_session_and_unknown_initiatives(self):
        svc = self.service()
        with self.assertRaises((self.sessions.SessionError, manager.ManagerError)):
            svc.start("Goal", ["0" * 12])
        self.assertIsNone(self.store.current())
        self.assertTrue(svc.start("Fix the HUD tabs").startswith("Started session "))
        with self.assertRaises(self.sessions.SessionError):
            svc.start("Something else")
        fresh = self.service(store=self.sessions.SessionStore(self.dir / "other" / "sessions.json"))
        with self.assertRaises(self.sessions.SessionError):
            fresh.status()

    def test_threads_join_by_time_initiative_or_name_and_messages_stay_out(self):
        old_linked = th("t-old-linked", "Old but linked", at=T0 - 500)
        old_named = th("t-old-named", "Old but named", at=T0 - 400)
        old_new_init = th("t-old-init", "Old in a new initiative", at=T0 - 300)
        self.work.rows = [
            th("t-before", "Before the session", at=T0 - 100),
            old_linked, old_named, old_new_init,
            th("t-new", "Started in the session"),
            th("t-msg", "Morning brief", message=True),
            th("t-drive", "Screen driver", drive=True),
        ]
        init = self.board.create("Old work", "sample-app", "Keep going.")
        self.board.link(init.id, "t-old-linked", "build")
        svc = self.service()
        svc.start("Finish the tabs", [init.id])
        session = self.store.current()
        self.store.save(replace(session, threads=("t-old-named",)))
        self.clock.now += 5
        later = self.board.create("New initiative", "sample-app", "Do it.")
        self.board.link(later.id, "t-old-init", "build")
        text = svc.status()
        for title in ("Started in the session", "Old but linked", "Old but named", "Old in a new initiative"):
            self.assertIn(title, text)
        for title in ("Before the session", "Morning brief", "Screen driver"):
            self.assertNotIn(title, text)
        owns = {t.thread_id: svc.owns(t) for t in self.work.rows}
        self.assertEqual(owns, {"t-before": False, "t-old-linked": True, "t-old-named": True, "t-old-init": True,
                                "t-new": True, "t-msg": False, "t-drive": False})

    def neon_session(self):
        self.work.rows = [
            th("t-run", "Build the queue"),
            th("t-wait", "Pick a model", "waiting", True),
            th("t-done", "Fix login", "completed"),
        ]
        self.work.messages = {"t-done": [("assistant", f"Opened {PR} with the fix.")],
                              "t-wait": [("assistant", "Should I use Opus or Sonnet?")]}
        self.prs = {PR: "open"}
        svc = self.service()
        svc.start("Ship the queue and the login fix")
        return svc

    def test_status_uses_neon_lines_and_renders_the_facts_itself(self):
        svc = self.neon_session()
        self.writer.answer = {"headline": "Queue building, one question for you",
                              "next": [{"thread_id": "t-wait", "step": "Tell it Sonnet."},
                                       {"thread_id": "t-nope", "step": "Ignore me."}]}
        text = svc.status()
        (prompt, schema), = self.writer.calls
        self.assertIn("headline", json.dumps(schema))
        for fact in ("Build the queue", "Pick a model", "Fix login", PR, "Should I use Opus or Sonnet?"):
            self.assertIn(fact, prompt)
        self.assertTrue(text.startswith("Session: Ship the queue and the login fix"), text)
        self.assertIn("Queue building, one question for you", text)
        self.assertIn("Running: Build the queue (sample-app)", text)
        self.assertIn(f"Finished: Fix login - PR {PR} open", text)
        self.assertIn("Waiting on you: Pick a model (sample-app)", text)
        self.assertIn("- Pick a model: Tell it Sonnet.", text)
        self.assertIn("- Fix login: Review and merge PR #7.", text)
        self.assertIn("- Build the queue: Let it run.", text)
        self.assertNotIn("Ignore me.", text)
        self.assertEqual(self.store.current().brief, text)

    def test_status_falls_back_when_neon_fails_or_answers_badly(self):
        for answer, error in ((None, None), (None, RuntimeError("agy crashed")), ({"headline": 5, "next": "x"}, None)):
            with self.subTest(answer=answer, error=error):
                self.setUp()
                svc = self.neon_session()
                self.writer.answer, self.writer.error = answer, error
                text = svc.status()
                self.assertIn("1 running, 1 waiting on you, 1 finished", text)
                self.assertIn("- Pick a model: Answer it in T3.", text)
                self.assertIn("- Fix login: Review and merge PR #7.", text)
                self.assertIn("Next:", text)

    def test_merged_and_stopped_threads_and_an_empty_session(self):
        svc = self.service()
        svc.start("Quiet session")
        self.assertIn("- Nothing running yet.", svc.status())
        self.work.rows = [th("t-a", "Merged thing", "completed"), th("t-b", "Broken thing", "failed")]
        self.work.messages = {"t-a": [("assistant", f"Done: {PR2}")]}
        self.prs = {PR2: "merged"}
        text = svc.status()
        self.assertIn(f"Finished: Merged thing - PR {PR2} merged", text)
        self.assertIn("Stopped: Broken thing (failed)", text)
        self.assertIn("- Merged thing: Done: PR #9 merged.", text)
        self.assertIn("- Broken thing: Check why it stopped in T3.", text)

    def test_queued_and_failed_starts_are_in_the_brief(self):
        queued = QueuedStart("a" * 12, "start", "Fix login", "sample-app", T0 + 20,
                             "only 3.1 GiB of memory free, need 6.0 GiB")
        failed = QueuedStart("b" * 12, "start", "Old work", "sample-app", T0 + 5, "low")
        stale = QueuedStart("c" * 12, "start", "Before session", "sample-app", T0 - 900, "low")
        self.work.queued = [queued]
        self.work.failures = [(stale, "gone", T0 - 800), (failed, "Unknown project.", T0 + 30)]
        svc = self.service()
        svc.start("Session with a queue")
        text = svc.status()
        self.assertIn("Queued (low memory or disk): Fix login (sample-app) - only 3.1 GiB of memory free, need 6.0 GiB", text)
        self.assertIn("Failed to start: Old work - Unknown project.", text)
        self.assertNotIn("Before session", text)

    def test_no_open_session(self):
        with self.assertRaises(self.sessions.SessionError):
            self.service().status()
        with self.assertRaises(self.sessions.SessionError):
            self.service().end()
        self.assertEqual(self.service().tick(), "idle")
        self.assertFalse(self.service().owns(th("t-x", "X")))

    def test_tick_posts_one_item_batches_changes_and_replaces_it(self):
        self.work.rows = [th("t-run", "Build the queue")]
        svc = self.service()
        svc.start("Ship the queue")
        self.assertEqual(svc.tick(), "posted")
        (old, fields, actor), = self.feed.calls
        session = self.store.current()
        self.assertEqual((old, actor, fields["kind"], fields["rank"]), (None, "jarvis", "news", 4))
        self.assertTrue(fields["ask"].startswith("Session: Ship the queue"), fields["ask"])
        self.assertLessEqual(len(fields["ask"]), 120)
        self.assertEqual(fields["idempotency_key"], f"session:{session.id}:1")
        self.assertIn({"label": "Build the queue: Let it run.", "ref": "t-run"}, fields["context"])
        self.assertEqual((session.feed_id, session.revision), ("b1", 1))
        writes = len(self.writer.calls)

        self.clock.now += 60
        self.assertEqual(svc.tick(), "unchanged")
        self.assertEqual((len(self.feed.calls), len(self.writer.calls)), (1, writes))

        self.work.set("t-run", status="waiting", waiting_on_owner=True)
        self.clock.now += 30
        self.assertEqual(svc.tick(), "waiting")
        self.assertEqual(len(self.feed.calls), 1)
        self.clock.now += 200
        self.assertEqual(svc.tick(), "posted")
        old, fields, _ = self.feed.calls[-1]
        self.assertEqual((old, fields["rank"], fields["idempotency_key"]), ("b1", 2, f"session:{session.id}:2"))
        self.assertIn("Build the queue", fields["why_now"])
        self.assertEqual(self.store.current().feed_id, "b2")

    def test_a_feed_failure_does_not_raise_and_the_next_tick_retries(self):
        self.work.rows = [th("t-run", "Build the queue")]
        svc = self.service()
        svc.start("Ship the queue")
        self.feed.fail = True
        svc.tick()
        self.feed.fail = False
        self.assertEqual(svc.tick(), "posted")
        self.assertIsNone(self.feed.calls[0][0])

    def test_end_writes_the_wrap_saves_it_to_the_board_and_replaces_the_item(self):
        init = self.board.create("Queue work", "sample-app", "Build it.")
        self.work.rows = [th("t-a", "Merged thing", "completed"), th("t-b", "Pick a model", "waiting", True),
                          th("t-c", "Still running")]
        self.work.messages = {"t-a": [("assistant", f"Merged {PR2}")]}
        self.prs = {PR2: "merged"}
        svc = self.service()
        svc.start("Queue session", [init.id])
        svc.tick()
        self.writer.answer = lambda prompt: ({"headline": "Good session", "pickup": "Answer the model question first.",
                                              "next": []} if "pick up" in prompt.lower() else None)
        self.clock.now += 3600
        wrap = svc.end()
        self.assertTrue(wrap.startswith("Session wrap: Queue session"), wrap)
        self.assertIn(f"Merged: Merged thing - PR {PR2}", wrap)
        self.assertIn("Waiting on you: Pick a model", wrap)
        self.assertIn("Still open:", wrap)
        self.assertIn("Pick up next time: Answer the model question first.", wrap)
        self.assertIsNone(self.store.current())
        self.assertEqual(self.store.last_ended().wrap, wrap)
        notes = [n.text for n in self.board.get(init.id).notes]
        self.assertEqual(notes, ["Session wrap: Answer the model question first."])
        old, fields, _ = self.feed.calls[-1]
        session = self.store.last_ended()
        self.assertEqual((old, fields["idempotency_key"], fields["rank"]), ("b1", f"session:{session.id}:wrap", 4))
        self.assertTrue(fields["ask"].startswith("Session wrap: Queue session"))
        self.assertEqual(svc.tick(), "idle")
        with self.assertRaises(self.sessions.SessionError):
            svc.end()

        again = svc.start("Next session")
        self.assertIn("Last session's wrap (Queue session):", again)
        self.assertIn("Answer the model question first.", again)

    def test_the_wrap_falls_back_without_neon(self):
        self.work.rows = [th("t-b", "Pick a model", "waiting", True)]
        svc = self.service()
        svc.start("Fallback session")
        wrap = svc.end()
        self.assertIn("Pick up next time:", wrap)
        self.assertIn("Pick a model", wrap.split("Pick up next time:")[1])

    def test_a_tick_racing_end_never_reopens_the_session(self):
        self.work.rows = [th("t-run", "Build the queue")]
        first = self.service()
        first.start("Race")
        first.tick()
        self.service().end()
        self.work.set("t-run", status="completed")
        self.clock.now += 500
        self.assertEqual(first.tick(), "idle")
        self.assertIsNone(self.store.current())
        self.assertIsNotNone(self.store.last_ended().wrap)

    def test_owns_is_false_on_a_broken_store(self):
        path = self.dir / "broken" / "sessions.json"
        path.parent.mkdir(mode=0o700)
        path.write_text("{bad")
        path.chmod(0o600)
        svc = self.service(store=self.sessions.SessionStore(path))
        self.assertFalse(svc.owns(th("t-x", "X")))

    def test_run_tick_drains_then_ticks(self):
        self.assertEqual(self.sessions.run_tick(work=self.work, feed=self.feed, clock=self.clock), "idle")
        self.assertEqual(self.work.drained, 1)


class Neon(unittest.TestCase):
    def setUp(self):
        from jarvis.v3 import sessions

        self.sessions = sessions
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.agy = self.dir / "agy"
        self.agy.write_text("#!/bin/sh\nexit 1\n")
        self.agy.chmod(0o700)
        self.seen = []

    def run_with(self, stdout="", code=0, error=None):
        def run(argv, **kw):
            self.seen.append((argv, kw))
            self.cwd_existed = Path(kw["cwd"]).is_dir()
            if error is not None:
                raise error
            return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr="")
        return run

    def test_runs_agy_print_mode_capped_and_parses_the_answer(self):
        answer = {"headline": "H", "next": []}
        out = json.dumps({"status": "SUCCESS", "response": json.dumps(answer)})
        writer = self.sessions.NeonWriter(agy=str(self.agy), run=self.run_with(out))
        schema = {"type": "object"}
        self.assertEqual(writer("Write the brief.", schema), answer)
        (argv, kw), = self.seen
        self.assertEqual(argv[0], "systemd-run")
        self.assertIn("MemorySwapMax=0", argv)
        i = argv.index(str(self.agy))
        tail = argv[i:]
        self.assertEqual(tail[1:3], ["-p", "Write the brief."])
        for flag in ("--sandbox", "--disable-slash-commands"):
            self.assertIn(flag, tail)
        self.assertEqual(tail[tail.index("--model") + 1], "gemini-4-neon")
        self.assertEqual(tail[tail.index("--output-format") + 1], "json")
        self.assertEqual(json.loads(tail[tail.index("--json-schema") + 1]), schema)
        self.assertEqual(kw.get("stdin"), subprocess.DEVNULL)
        self.assertTrue(kw.get("timeout"))
        self.assertTrue(self.cwd_existed)
        self.assertFalse(Path(kw["cwd"]).exists(), "the private work directory is removed")

    def test_every_failure_is_none(self):
        bad = [
            dict(stdout=json.dumps({"status": "SUCCESS", "response": "{}"}), code=1),
            dict(stdout=json.dumps({"status": "ERROR", "response": "{}"})),
            dict(stdout=json.dumps({"status": "SUCCESS", "response": "not json"})),
            dict(stdout="garbage"),
            dict(error=subprocess.TimeoutExpired("agy", 80)),
            dict(error=OSError("exec failed")),
        ]
        for case in bad:
            with self.subTest(case=case):
                writer = self.sessions.NeonWriter(agy=str(self.agy), run=self.run_with(**case))
                self.assertIsNone(writer("p", {"type": "object"}))
        missing = self.sessions.NeonWriter(agy=str(self.dir / "absent"), run=self.run_with("{}"))
        self.assertIsNone(missing("p", {"type": "object"}))

    def test_default_pr_state_maps_gh_and_never_raises(self):
        gh = self.dir / "gh"
        gh.write_text("#!/bin/sh\nexit 1\n")
        gh.chmod(0o700)
        with patch.object(self.sessions.shutil, "which", return_value=str(gh)):
            for raw, want in (('{"state":"MERGED"}', "merged"), ('{"state":"OPEN"}', "open"),
                              ('{"state":"CLOSED"}', "closed"), ('{"state":"WEIRD"}', None), ("oops", None)):
                with self.subTest(raw=raw), patch.object(self.sessions.subprocess, "run",
                                                         return_value=subprocess.CompletedProcess([], 0, raw, "")):
                    self.assertEqual(self.sessions.default_pr_state(PR), want)
            with patch.object(self.sessions.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 15)):
                self.assertIsNone(self.sessions.default_pr_state(PR))


class QueuedWork(W1bWork):
    def start(self, plan, *, guard=None):
        entry = QueuedStart("d" * 12, "start", plan["title"], plan["project"], T0, "only 2.0 GiB of memory free, need 6.0 GiB")
        raise StartQueued(f'Queued: {entry.reason}. Jarvis will start "{plan["title"]}" when memory frees up.', entry)


class Tools(Base):
    def setUp(self):
        super().setUp()
        from jarvis.v3 import sessions

        self.sessions = sessions
        self.enterContext(patch.object(config, "V3_DIR", self.v3))
        self.writer = Writer()
        self.enterContext(patch.object(sessions, "default_writer", lambda: self.writer))
        self.enterContext(patch.object(sessions, "default_pr_state", lambda url: None))

    def test_session_tools_ride_with_the_work_tools_and_are_not_clean(self):
        self.assertEqual(chat.SESSION_TOOLS, frozenset({"session_start", "session_status", "session_end"}))
        self.assertFalse(chat.SESSION_TOOLS & (chat.MANAGER_TOOLS | chat.CLEAN_RESULT_TOOLS))
        with patch.object(chat, "_t3_available", return_value=True):
            for phone in (False, True):
                names = chat.available_tools(gated=True, work=W1bWork(), phone=phone)
                self.assertTrue(chat.SESSION_TOOLS <= set(names), phone)
            self.assertFalse(chat.SESSION_TOOLS & set(chat.available_tools(gated=True, work=None)))

    def test_start_status_and_end_through_the_chat(self):
        svc = self.talk(reply(calls=[("session_start", {"goal": "Fix the sync retry tonight."})]), reply("Started."))
        svc.send("Tonight I want to fix the sync retry.")
        self.assertEqual(self.wait_idle(svc), "idle")
        self.assertIn("Started session", self.results()[-1])
        system = self.model.seen[0]["messages"][0]["content"]
        self.assertIn("session_status", system)
        current = self.sessions.default_store().current()
        self.assertEqual(current.goal, "Fix the sync retry tonight.")

        self.model.steps.extend((reply(calls=[("session_status", {})]), reply("Here you go."),
                                 reply(calls=[("session_end", {})]), reply("Wrapped.")))
        svc.send("Where are we?")
        self.assertEqual(self.wait_idle(svc), "idle")
        self.assertIn("Session: Fix the sync retry tonight.", self.results()[-1])
        svc.send("I'm done for tonight.")
        self.assertEqual(self.wait_idle(svc), "idle")
        self.assertIn("Session wrap: Fix the sync retry tonight.", self.results()[-1])
        self.assertIsNone(self.sessions.default_store().current())
        self.assertEqual(self.broker.pending(), [])

    def test_status_without_a_session_is_an_error_text(self):
        svc = self.talk(reply(calls=[("session_status", {})]), reply("None."))
        svc.send("Brief me.")
        self.assertEqual(self.wait_idle(svc), "idle")
        self.assertTrue(self.results()[-1].startswith("Error:"), self.results()[-1])

    def test_a_queued_start_is_reported_as_queued_not_as_an_error(self):
        svc = self.talk(reply(calls=[("work_start", START)]), reply("Queued."), work=QueuedWork())
        svc.send("Start a thread to fix the login page.")
        item = self.card_after()
        self.assertEqual(self.broker.answer(item["id"], item["digest"], "approve"), "approved")
        self.assertEqual(self.wait_idle(svc), "idle")
        result = self.results()[-1]
        self.assertTrue(result.startswith("Queued: only 2.0 GiB"), result)


class Wiring(unittest.TestCase):
    def test_the_session_job_runs_every_minute(self):
        from jarvis.v3.jobs import default_jobs

        jobs = {job.name: job for job in default_jobs()}
        self.assertIn("session", jobs)
        self.assertEqual(jobs["session"].every_s, 60)

    def test_the_session_paragraph_is_a_prompt_rule(self):
        self.assertIn("session_start", config.V3_SESSION_PARAGRAPH)
        rule = config.prompt_rule(config.V3_SESSION_PARAGRAPH)
        self.assertIsNotNone(rule)
        self.assertEqual(set(rule[0][0]), {"session_start", "session_status", "session_end"})
        from jarvis.v3.voice import claude_brain

        self.assertIn(config.V3_SESSION_PARAGRAPH, claude_brain._VOICE_PROMPT)


if __name__ == "__main__":
    unittest.main()
