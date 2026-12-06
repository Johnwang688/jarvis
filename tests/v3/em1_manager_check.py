"""EM-1 acceptance: the manager board store and its chat tools.

Written by the orchestrator before the build. The builder may not edit this file.
Contract: docs/plans/2026-12-06-jarvis-engineering-manager-plan.md §4.2 and the EM-1 task card.
"""

import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from jarvis import config
from jarvis.v3 import chat, manager
from jarvis.v3.manager import Board, ManagerError

from a6b1_acceptance_check import reply
from w1b_acceptance_check import Base


class Clock:
    def __init__(self):
        self.now = 1_900_000_000.0

    def __call__(self):
        self.now += 1
        return self.now


class Store(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.dir / "manager" / "initiatives.json"
        self.clock = Clock()
        self.board = Board(self.path, clock=self.clock)

    def test_create_get_and_list_newest_updated_first(self):
        first = self.board.create("Voice standup", "jarvis", "Tell me where everything is at.")
        second = self.board.create("Editor tabs", "jarvis", "Tabs should remember their scroll.")
        self.assertRegex(first.id, r"^[0-9a-f]{12}$")
        self.assertNotEqual(first.id, second.id)
        self.assertEqual((first.state, first.doc, first.threads, first.questions, first.notes),
                         ("scoping", None, (), (), ()))
        self.assertEqual(self.board.get(first.id), first)
        self.assertEqual([row.id for row in self.board.list()], [second.id, first.id])
        self.board.update(first.id, note="Owner wants it short.")
        self.assertEqual([row.id for row in self.board.list()], [first.id, second.id])

    def test_persists_across_instances_with_private_modes(self):
        made = self.board.create("Voice standup", "jarvis", "Request text.")
        again = Board(self.path, clock=self.clock)
        self.assertEqual(again.get(made.id), made)
        self.assertEqual(stat.S_IMODE(os.stat(self.path.parent).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        data = json.loads(self.path.read_text())
        self.assertEqual(data["version"], 1)

    def test_update_state_doc_and_notes(self):
        made = self.board.create("T", "jarvis", "R")
        for state in manager.STATES:
            self.assertEqual(self.board.update(made.id, state=state).state, state)
        with self.assertRaises(ManagerError):
            self.board.update(made.id, state="shipping")
        updated = self.board.update(made.id, doc="docs/plans/example.md, PR #1", note="First decision.")
        self.assertEqual(updated.doc, "docs/plans/example.md, PR #1")
        self.assertEqual([n.text for n in updated.notes], ["First decision."])
        self.assertGreater(updated.updated_at, made.updated_at)

    def test_closed_initiatives_are_hidden_unless_asked(self):
        a = self.board.create("A", "jarvis", "R")
        b = self.board.create("B", "jarvis", "R")
        self.board.update(a.id, state="done")
        self.assertEqual([row.id for row in self.board.list()], [b.id])
        self.assertEqual({row.id for row in self.board.list(include_closed=True)}, {a.id, b.id})
        self.assertEqual(manager.OPEN_STATES, ("scoping", "building", "review", "waiting"))

    def test_link_is_idempotent_per_thread_and_updates_role(self):
        made = self.board.create("T", "jarvis", "R")
        self.board.link(made.id, "thread-1", "scope")
        self.board.link(made.id, "thread-2", "build")
        linked = self.board.link(made.id, "thread-1", "fix")
        self.assertEqual([(l.thread_id, l.role) for l in linked.threads], [("thread-1", "fix"), ("thread-2", "build")])
        self.assertEqual(self.board.for_thread("thread-2").id, made.id)
        self.assertIsNone(self.board.for_thread("thread-9"))
        with self.assertRaises(ManagerError):
            self.board.link(made.id, "thread-3", "manager")

    def test_ask_and_answer_questions(self):
        made = self.board.create("T", "jarvis", "R")
        q1 = self.board.ask(made.id, "Which model for scoping?", thread_id="thread-1")
        q2 = self.board.ask(made.id, "Ship on Friday?")
        self.assertEqual((q1.id, q2.id), ("q1", "q2"))
        self.assertEqual((q1.thread_id, q2.thread_id), ("thread-1", None))
        self.assertEqual([q.id for q in self.board.get(made.id).open_questions], ["q1", "q2"])
        answered = self.board.record_answer(made.id, "q1", "Opus 5.5.")
        self.assertEqual(answered.reply, "Opus 5.5.")
        self.assertIsNotNone(answered.answered_at)
        self.assertEqual([q.id for q in self.board.get(made.id).open_questions], ["q2"])
        with self.assertRaises(ManagerError):
            self.board.record_answer(made.id, "q1", "Again.")
        with self.assertRaises(ManagerError):
            self.board.record_answer(made.id, "q7", "Missing.")

    def test_bad_input_is_refused(self):
        made = self.board.create("T", "jarvis", "R")
        cases = (
            lambda: self.board.create("", "jarvis", "R"),
            lambda: self.board.create("   ", "jarvis", "R"),
            lambda: self.board.create("x" * (manager.TITLE_LIMIT + 1), "jarvis", "R"),
            lambda: self.board.create("T", "jarvis", "x" * (manager.REQUEST_LIMIT + 1)),
            lambda: self.board.create("T\x00", "jarvis", "R"),
            lambda: self.board.update(made.id, note="x" * (manager.NOTE_LIMIT + 1)),
            lambda: self.board.ask(made.id, ""),
            lambda: self.board.get("not-an-id"),
            lambda: self.board.get("0" * 12),
        )
        for index, case in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(ManagerError):
                case()

    def test_a_malformed_file_fails_closed_and_is_never_overwritten(self):
        self.board.create("T", "jarvis", "R")
        self.path.write_text("{not json")
        for call in (self.board.list, lambda: self.board.create("U", "jarvis", "R")):
            with self.assertRaises(ManagerError):
                call()
        self.assertEqual(self.path.read_text(), "{not json")

    def test_a_symlinked_file_is_refused(self):
        self.board.create("T", "jarvis", "R")
        target = self.dir / "elsewhere.json"
        target.write_text(self.path.read_text())
        self.path.unlink()
        self.path.symlink_to(target)
        with self.assertRaises(ManagerError):
            self.board.list()

    def test_concurrent_writers_lose_nothing(self):
        made = self.board.create("T", "jarvis", "R")
        errors = []

        def write(n):
            try:
                for i in range(10):
                    Board(self.path).update(made.id, note=f"writer {n} note {i}")
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        workers = [Thread(target=write, args=(n,)) for n in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.board.get(made.id).notes), 40)

    def test_default_board_follows_config(self):
        with patch.object(config, "V3_DIR", self.dir):
            board = manager.default_board()
        self.assertEqual(board.path, self.dir / "manager" / "initiatives.json")


class Tools(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(config, "V3_DIR", self.v3))

    def results_text(self):
        return "\n".join(self.results())

    def test_manager_tools_are_offered_with_the_work_tools_on_every_surface(self):
        self.assertEqual(chat.MANAGER_TOOLS, frozenset({
            "initiatives", "initiative_show", "initiative_start", "initiative_update",
            "initiative_ask", "initiative_answer",
        }))
        self.assertEqual(chat.MANAGER_TOOLS & chat.CLEAN_RESULT_TOOLS,
                         {"initiative_start", "initiative_update", "initiative_ask", "initiative_answer"})
        from w1b_acceptance_check import FakeWork

        with patch.object(chat, "_t3_available", return_value=True):
            for phone in (False, True):
                names = chat.available_tools(gated=True, work=FakeWork(), phone=phone)
                self.assertTrue(chat.MANAGER_TOOLS <= set(names), phone)
            self.assertFalse(chat.MANAGER_TOOLS & set(chat.available_tools(gated=True, work=None)))

    def test_start_update_ask_answer_and_show_through_the_chat(self):
        svc = self.talk(
            reply(calls=[("initiative_start", {"title": "Voice standup", "project": "sample-app",
                                               "request": "Tell me where everything is at."})]),
            reply("Started."),
        )
        svc.send("Track the standup work.")
        self.assertEqual(self.wait_idle(svc), "idle")
        (row,) = manager.default_board().list()
        self.assertEqual((row.title, row.project, row.state), ("Voice standup", "sample-app", "scoping"))
        self.assertIn(row.id, self.results()[-1])
        self.assertEqual(self.broker.pending(), [])

        self.model.steps.extend((
            reply(calls=[
                ("initiative_update", {"initiative_id": row.id, "state": "building", "thread_id": "t-known",
                                       "role": "build", "note": "Owner said keep going."}),
                ("initiative_ask", {"initiative_id": row.id, "question": "Which model?", "thread_id": "t-known"}),
            ]),
            reply(calls=[("initiative_answer", {"initiative_id": row.id, "question_id": "q1",
                                                "answer": "Opus 5.5."})]),
            reply(calls=[("initiative_show", {"initiative_id": row.id}), ("initiatives", {})]),
            reply("Done."),
        ))
        svc.send("Update it.")
        self.assertEqual(self.wait_idle(svc), "idle")
        saved = manager.default_board().get(row.id)
        self.assertEqual(saved.state, "building")
        self.assertEqual([(l.thread_id, l.role) for l in saved.threads], [("t-known", "build")])
        self.assertEqual([n.text for n in saved.notes], ["Owner said keep going."])
        self.assertEqual([(q.text, q.reply) for q in saved.questions], [("Which model?", "Opus 5.5.")])
        shown = self.results_text()
        for text in ("Voice standup", "building", "t-known", "Which model?", "Opus 5.5.",
                     "Tell me where everything is at.", "Owner said keep going."):
            self.assertIn(text, shown)
        self.assertIs(svc.snapshot()["outside_text"], True, "board reads carry text from earlier turns")
        self.assertEqual(self.broker.pending(), [])

    def test_unknown_projects_threads_and_initiatives_are_refused_as_text(self):
        svc = self.talk(
            reply(calls=[
                ("initiative_start", {"title": "T", "project": "no-such-project", "request": "R"}),
                ("initiative_show", {"initiative_id": "0" * 12}),
            ]),
            reply("Checked."),
        )
        svc.send("Try.")
        self.assertEqual(self.wait_idle(svc), "idle")
        results = self.results()
        self.assertTrue(all(text.startswith("Error:") for text in results[-2:]), results[-2:])
        self.assertEqual(manager.default_board().list(include_closed=True), [])

        made = manager.default_board().create("T", "sample-app", "R")
        self.model.steps.extend((
            reply(calls=[
                ("initiative_update", {"initiative_id": made.id, "thread_id": "t-unknown", "role": "build"}),
                ("initiative_ask", {"initiative_id": made.id, "question": "Q?", "thread_id": "t-unknown"}),
                ("initiative_update", {"initiative_id": made.id, "thread_id": "t-known", "role": "boss"}),
            ]),
            reply("Checked."),
        ))
        svc.send("Try again.")
        self.assertEqual(self.wait_idle(svc), "idle")
        self.assertTrue(all(text.startswith("Error:") for text in self.results()[-3:]), self.results()[-3:])
        saved = manager.default_board().get(made.id)
        self.assertEqual((saved.threads, saved.questions), ((), ()))


if __name__ == "__main__":
    unittest.main()
