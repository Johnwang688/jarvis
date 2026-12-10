"""Daily digests close: by the owner, by a newer digest, and once for the pile that built up."""

from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock

from jarvis.v3 import owner_routes, phone_routes
from jarvis.v3.messages import Message, MessageService
from jarvis.v3.t3_client import Run, T3
from jarvis.v3.work import Ledger, Registry, WorkError, WorkService
from jarvis.v3.work_watch import Watcher

DAY = 86_400.0
NOW = 1_800_000_000.0
SNAPSHOT = owner_routes.ROUTES["GET", "/v3/owner/work"]
CLOSE_KEY = ("POST", "/v3/owner/work/close")
HASH = "a" * 64


def fallback(ask):
    return {"kind": "digest", "rank": 3, "ask": ask, "why_now": "The items are listed in context.",
            "context": [{"label": "Fixture item", "ref": "fixture:item"}]}


class Digests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "work").mkdir(mode=0o700)
        self.now = NOW
        self.ledger = Ledger(self.root / "work" / "threads.jsonl")
        self.registry = Registry(self.root / "work" / "projects.json")
        self.n = 0

    def clock(self):
        return self.now

    def start(self, title, ask=None, *, at, message=True, notice_key=None):
        """Record one thread directly, as the delivery path would."""
        self.n += 1
        fields = {"message": True, **({"fallback": fallback(ask)} if ask else {})} if message else {}
        if notice_key:
            fields["notice_key"] = notice_key
        thread_id = f"fixture-thread-{self.n}"
        self.ledger.record_start(thread_id=thread_id, run_id=f"fixture-run-{self.n}", project="jarvis",
                                 title=title, branch=None, brief_sha256=HASH, at=at, **fields)
        return thread_id

    def morning(self, at):
        return self.start("Morning brief", "Morning brief · 3 items", at=at)

    def evening(self, at):
        return self.start("Evening wrap-up", "Evening wrap-up · 3 items", at=at)

    def open_ids(self):
        return {thread.thread_id for thread in self.ledger.threads() if not thread.closed}

    def snapshot(self):
        status, body = SNAPSHOT.run(None, None, get_work=lambda: (self.registry, self.ledger))
        self.assertEqual(status, 200)
        return body["threads"]


class Closing(Digests):
    def test_a_closed_digest_leaves_the_work_snapshot_but_not_the_ledger(self):
        old, new = self.morning(NOW - DAY), self.morning(NOW)
        self.ledger.record_close(old, at=NOW)
        self.assertEqual([row["thread_id"] for row in self.snapshot()], [new])
        self.assertEqual({thread.thread_id for thread in self.ledger.threads()}, {old, new})

    def test_snapshot_marks_digests_and_only_digests(self):
        digest = self.morning(NOW)
        plain = self.start("Check the build", at=NOW - 5, notice_key="b" * 64)
        marks = {row["thread_id"]: row["digest"] for row in self.snapshot()}
        self.assertEqual(marks, {digest: True, plain: False})

    def test_close_events_survive_a_reread_and_are_validated(self):
        thread = self.morning(NOW)
        self.ledger.record_close(thread, at=NOW)
        self.assertTrue(Ledger(self.ledger.path).get(thread).closed)
        with self.assertRaises(WorkError):
            self.ledger.record_close("not-a-recorded-thread", at=NOW)

    def test_a_snapshot_cap_counts_only_open_threads(self):
        for number in range(owner_routes.WORK_THREAD_CAP):
            self.ledger.record_close(self.morning(NOW + number + 1), at=NOW)
        open_one = self.morning(NOW - DAY)
        self.assertEqual([row["thread_id"] for row in self.snapshot()], [open_one])


class Route(Digests):
    def close(self, body):
        return owner_routes.ROUTES[CLOSE_KEY].run(body, None, get_work=lambda: (self.registry, self.ledger))

    def test_owner_closes_a_digest(self):
        thread = self.morning(NOW)
        self.assertEqual(self.close({"thread_id": thread}), (200, {"closed": True}))
        self.assertEqual(self.open_ids(), set())
        # A second tap on a row that was already closed is not an error.
        self.assertEqual(self.close({"thread_id": thread}), (200, {"closed": True}))

    def test_other_threads_and_bad_requests_are_refused(self):
        plain = self.start("Check the build", at=NOW, notice_key="b" * 64)
        work = self.start("Build the thing", at=NOW, message=False)
        self.assertEqual(self.close({"thread_id": plain})[0], 409)
        self.assertEqual(self.close({"thread_id": work})[0], 409)
        self.assertEqual(self.close({"thread_id": "unknown-thread"})[0], 404)
        for body in (None, {}, {"thread_id": 3}, {"thread_id": plain, "extra": 1}, [plain]):
            with self.subTest(body=body):
                self.assertEqual(self.close(body)[0], 400)
        self.assertEqual(self.open_ids(), {plain, work})

    def test_the_phone_can_close_a_digest_in_a_session(self):
        route = phone_routes.PHONE_ROUTES["POST", "/m/api/work/close"]
        self.assertIs(route.owner_route, owner_routes.ROUTES[CLOSE_KEY])
        self.assertEqual(route.tier({"thread_id": "x"}), "session")
        self.assertIsNone(route.project)


class Superseding(Digests):
    def setUp(self):
        super().setUp()
        self.t3 = Mock(spec=T3)
        self.count = 0
        self.t3.start.side_effect = self.start_thread
        folder = self.root / "mail-project"
        folder.mkdir()
        self.t3.project_at.side_effect = lambda path: path
        self.work = WorkService(registry=self.registry, ledger=self.ledger, t3=self.t3, clock=self.clock)
        self.messages = MessageService(self.work, clock=self.clock, cap_per_day=50)

    def start_thread(self, project, prompt, **options):
        self.count += 1
        return Run(f"sent-thread-{self.count}", f"sent-run-{self.count}", "queued")

    def send(self, subject, ask, **kwargs):
        result = self.messages.send(Message(subject, "A fixture paragraph."), fallback=fallback(ask), **kwargs)
        self.assertEqual(result.outcome, "sent")
        return result.thread.thread_id

    def test_a_new_digest_closes_the_older_digests_of_its_kind_only(self):
        old_morning, old_evening = self.morning(NOW - 2 * DAY), self.evening(NOW - 2 * DAY)
        learning = self.start("What I learned today", "Learning digest · 2 items", at=NOW - 2 * DAY)
        plain = self.start("Check the build", at=NOW - 2 * DAY, notice_key="b" * 64)
        new_morning = self.send("Morning brief", "Morning brief · 4 items")
        self.assertEqual(self.open_ids(), {old_evening, learning, plain, new_morning})
        self.assertTrue(self.ledger.get(old_morning).closed)

    def test_a_digest_with_no_older_one_changes_nothing(self):
        first = self.send("Morning brief", "Morning brief · 1 item")
        self.assertEqual(self.open_ids(), {first})
        second = self.send("Morning brief", "Morning brief · 2 items")
        self.assertEqual(self.open_ids(), {second})

    def test_other_messages_do_not_close_digests(self):
        digest = self.morning(NOW - DAY)
        self.messages.send(Message("Check the build", "A fixture paragraph."), notice_key="c" * 64)
        self.assertEqual(self.open_ids() & {digest}, {digest})

    def test_a_failure_to_close_does_not_turn_a_sent_message_into_a_failure(self):
        self.morning(NOW - DAY)
        self.work.close_superseded_digests = Mock(side_effect=WorkError("fixture"))
        self.assertEqual(self.messages.send(Message("Morning brief", "A fixture paragraph."),
                                            fallback=fallback("Morning brief · 4 items")).outcome, "sent")

    def test_closing_older_digests_keeps_the_daily_cap_and_the_notice_key(self):
        capped = MessageService(self.work, clock=self.clock, cap_per_day=1)
        first = capped.send(Message("Morning brief", "A fixture paragraph."), fallback=fallback("Morning brief · 1 item"))
        self.assertEqual(first.outcome, "sent")
        again = capped.send(Message("Evening wrap-up", "A fixture paragraph."),
                            fallback=fallback("Evening wrap-up · 1 item"))
        self.assertEqual(again.outcome, "refused")


class Cleanup(Digests):
    def backups(self):
        return sorted(path for path in (self.root / "work").iterdir() if path.name.startswith("threads.jsonl.bak"))

    def pile(self):
        """Eight real days of digests plus the future-dated ones a test run once left behind."""
        self.real = [self.morning(NOW - (8 - day) * DAY) for day in range(8)]
        self.real_evening = [self.evening(NOW - (8 - day) * DAY + 3600) for day in range(8)]
        self.ghosts = [self.morning(NOW + 3 * 365 * DAY) for _ in range(3)] + [
            self.evening(NOW + 3 * 365 * DAY) for _ in range(3)]
        self.other = [self.start("Check the build", at=NOW - DAY, notice_key="b" * 64),
                      self.start("Build the thing", at=NOW - DAY, message=False)]

    def test_cleanup_leaves_the_newest_real_digest_of_each_kind_and_touches_nothing_else(self):
        self.pile()
        self.assertEqual(self.ledger.close_stale_digests(at=NOW), 7 + 7 + 6)
        self.assertEqual(self.open_ids(), {self.real[-1], self.real_evening[-1], *self.other})

    def test_cleanup_backs_up_the_ledger_first_and_privately(self):
        self.pile()
        before = self.ledger.path.read_bytes()
        self.ledger.close_stale_digests(at=NOW)
        (backup,) = self.backups()
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    def test_cleanup_is_idempotent_and_makes_no_second_backup(self):
        self.pile()
        self.ledger.close_stale_digests(at=NOW)
        settled = self.ledger.path.read_bytes()
        self.assertEqual(self.ledger.close_stale_digests(at=NOW + 60), 0)
        self.assertEqual(self.ledger.path.read_bytes(), settled)
        self.assertEqual(len(self.backups()), 1)

    def test_nothing_to_close_means_no_backup(self):
        self.morning(NOW)
        self.assertEqual(self.ledger.close_stale_digests(at=NOW), 0)
        self.assertEqual(self.backups(), [])

    def test_a_kind_with_only_future_dated_digests_is_closed_entirely(self):
        ghost = self.morning(NOW + 3 * 365 * DAY)
        self.assertEqual(self.ledger.close_stale_digests(at=NOW), 1)
        self.assertNotIn(ghost, self.open_ids())

    def test_a_failed_backup_closes_nothing(self):
        self.pile()
        (self.root / "work" / "threads.jsonl.bak-blocked").mkdir()
        os.chmod(self.root / "work", 0o500)
        self.addCleanup(os.chmod, self.root / "work", 0o700)
        with self.assertRaises(WorkError):
            self.ledger.close_stale_digests(at=NOW)
        os.chmod(self.root / "work", 0o700)
        self.assertEqual(len(self.open_ids()), 8 + 8 + 6 + 2)

    def test_the_watcher_runs_the_cleanup_once_when_it_starts(self):
        self.pile()
        t3 = Mock(spec=T3)
        watcher = Watcher(ledger=self.ledger, t3=t3, feed=Mock(), clock=self.clock)
        watcher.run()
        self.assertEqual(self.open_ids(), {self.real[-1], self.real_evening[-1], *self.other})
        self.assertEqual(len(self.backups()), 1)
        late = self.morning(NOW + 10)
        watcher.run()
        # The one-time cleanup does not run again: the newer digest is left to its own send.
        self.assertIn(self.real[-1], self.open_ids())
        self.assertIn(late, self.open_ids())

    def test_a_cleanup_that_fails_never_stops_the_watcher(self):
        ledger = Mock(wraps=self.ledger)
        ledger.close_stale_digests.side_effect = WorkError("fixture")
        result = Watcher(ledger=ledger, t3=Mock(spec=T3), feed=Mock(), clock=self.clock).run()
        self.assertEqual(result.outcome, "ok")


class FutureStarts(Digests):
    def test_a_message_cannot_be_recorded_far_in_the_future(self):
        t3 = Mock(spec=T3)
        t3.project_at.side_effect = lambda path: path
        work = WorkService(registry=self.registry, ledger=self.ledger, t3=t3, clock=self.clock)
        for offset, ok in ((DAY - 60, True), (DAY + 60, False), (3 * 365 * DAY, False)):
            with self.subTest(offset=offset):
                t3.start.reset_mock()
                t3.start.return_value = Run(f"future-{offset}", f"future-run-{offset}", "queued")
                attempt = lambda: work.start_message(Message("Morning brief", "A fixture paragraph."),
                                                     at=NOW + offset)
                if ok:
                    attempt()
                else:
                    with self.assertRaises(WorkError):
                        attempt()
                    t3.start.assert_not_called()


class Tests(unittest.TestCase):
    def test_no_direct_brief_run_in_the_suite_reaches_the_real_ledger(self):
        import ast
        problems = []
        for path in sorted(Path(__file__).parent.glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text())):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "run"
                        and isinstance(node.func.value, ast.Name) and node.func.value.id in ("briefs", "daily_briefs")):
                    names = {keyword.arg for keyword in node.keywords}
                    if "messages" not in names and None not in names:
                        problems.append(f"{path.name}:{node.lineno}")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
