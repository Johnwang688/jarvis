"""Exercise the HUD's read routes against isolated stores and a fake T3 CLI."""

from hashlib import sha256
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from jarvis.v3.daemon import Daemon
from jarvis.v3.skill_store import SkillStore, StoreError, _Operation
from jarvis.v3.t3_client import State, T3, T3Error
from jarvis.v3.tools.skills import SkillTools
from jarvis.v3.vault import Vault, VaultError
from jarvis.v3.work import Ledger, Registry, WorkError, WorkService
from jarvis.v3.work_status import remember_drive_code


class OwnerReads(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = Registry(self.root / "work" / "projects.json")
        self.ledger = Ledger(self.root / "work" / "threads.jsonl")
        self.vault = Vault(self.root / "vault")
        self.skills = SkillStore(self.root / "skills", ledger=self.root / "skill-ledger",
                                 links=[], owner_roots=[])
        self.t3 = Mock(spec=T3)
        self.get_work_service = Mock(side_effect=lambda: WorkService(
            registry=self.registry, ledger=self.ledger, t3=self.t3))
        self.get_vault = Mock(return_value=self.vault)
        self.get_skills = Mock(return_value=self.skills)

    def start(self, *, default_work_service=False):
        daemon = Daemon(
            port=0, data_dir=self.root, hud_dir=self.root / "hud", jobs=[], phone_host=None,
            work_service=None if default_work_service else self.get_work_service,
            vault=self.get_vault, skills=self.get_skills,
        )
        daemon.start()
        self.addCleanup(daemon.stop)
        self.daemon = daemon

    def call(self, path, body=None):
        host = f"127.0.0.1:{self.daemon.port}"
        headers = {"Origin": f"http://{host}", "Sec-Fetch-Site": "same-origin"}
        method = "GET" if body is None else "POST"
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.daemon.port, timeout=12)
        try:
            conn.request(method, "/v3/owner/" + path, json.dumps(body) if body is not None else None, headers)
            response = conn.getresponse()
            raw = response.read()
        finally:
            conn.close()
        self.assertNotIn(os.fsencode(self.root), raw)
        return response.status, json.loads(raw)

    def record_thread(self, *, drive=False):
        fields = {"project": "demo"}
        if drive:
            fields = {"project": "jarvis-workspace", "drive": True, "delegated": True, "origin": "desk"}
        self.ledger.record_start(thread_id="thread-demo", run_id="run-demo", title="Example work",
                                 branch="jarvis/example", brief_sha256="a" * 64, at=10, **fields)

    def seed_skill(self, name, *, description="Sort notes.", body="Keep useful headings."):
        tools = SkillTools(self.skills, session="fixture", actor="foreground")
        result = tools.skill_manage("create", name, description=description, body=body)
        self.assertIn("Skill change saved.", result)
        return tools

    def test_skill_rows_use_counts_and_current_metadata(self):
        tools = self.seed_skill("zebra-notes")
        self.seed_skill("alpha-notes")
        self.seed_skill("beta-notes")
        tools.skill_view("zebra-notes")
        tools.skill_view("zebra-notes")
        self.skills.pin("zebra-notes", True)
        with self.skills._operation(readonly=True) as operation:
            usage = json.loads(operation.read_sidecar(".usage.json")[0])
        self.start()
        status, body = self.call("skills")
        self.assertEqual(status, 200)
        used_at = usage["zebra-notes"]["last_used"]
        self.assertEqual(body, {"skills": [
            {"name": "zebra-notes", "description": "Sort notes.", "uses": 2,
             "last_used": used_at, "status": "pinned"},
            {"name": "alpha-notes", "description": "Sort notes.", "uses": 0, "last_used": None, "status": "active"},
            {"name": "beta-notes", "description": "Sort notes.", "uses": 0, "last_used": None, "status": "active"},
        ]})
        self.assertEqual(self.call("skills/read", {"name": "zebra-notes"}), (200, {
            "name": "zebra-notes", "text": (self.skills.skill_dir("zebra-notes") / "SKILL.md").read_text(),
        }))
        self.assertEqual(self.call("skills")[1], body, "HUD reads must not increment use counts")
        self.assertEqual(self.call("skills/read", {"name": "zebra-notes/SKILL.md"})[0], 400)

    def test_credential_named_skill_is_hidden_before_access(self):
        self.seed_skill("example-notes")
        rows = self.skills.records(with_status=True)
        # Simulate a legacy receipt the current store's name validator would refuse to create.
        rows.append(dict(rows[0], id="a" * 32, skill="google_token.json"))
        self.start()
        with patch.object(self.skills, "records", return_value=rows), \
                patch.object(self.skills, "_view", wraps=self.skills._view) as view, \
                patch.object(_Operation, "learned", autospec=True, side_effect=_Operation.learned) as learned:
            status, body = self.call("skills")
            self.assertEqual(status, 200)
            self.assertEqual([skill["name"] for skill in body["skills"]], ["example-notes"])
            self.assertEqual([call.args[2] for call in learned.call_args_list], ["example-notes"])
            self.assertEqual(self.call("skills/read", {"name": "GOOGLE_TOKEN.JSON"})[0], 404)
            view.assert_not_called()

    def test_vault_lists_stored_and_synthetic_roots(self):
        initial = self.vault.read("USER")
        vault_entry, _ = self.vault.patch("USER", "", "Example profile.", {initial.location: initial.revision})
        self.start()
        status, body = self.call("vault")
        self.assertEqual(status, 200)
        self.assertEqual({row["ref"] for row in body["entries"] if row["readable"]}, {"USER", "commitments"})
        status, body = self.call("vault/read", {"ref": "USER"})
        self.assertEqual(status, 200)
        self.assertEqual(body["body"].strip(), "Example profile.")
        self.assertEqual(body["revision"], sha256(vault_entry.revision).hexdigest())
        status, body = self.call("vault/read", {"ref": "commitments"})
        self.assertEqual(status, 200)
        self.assertEqual(body["revision"], sha256(b"").hexdigest())

    def test_drive_code_is_blank_and_all_bidi_controls_are_removed(self):
        self.record_thread(drive=True)
        code = "fake-drive-code"
        remember_drive_code(code)
        bidi = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
        self.t3.show.return_value = State("thread-demo", "completed", False, 0, "Wrong title", "codex",
                                          "demo", [("user", "Run " + code + bidi), ("assistant", "Done.")])
        self.start()
        status, body = self.call("work/show", {"thread_id": "thread-demo"})
        self.assertEqual(status, 200)
        self.assertIs(body["drive"], True)
        self.assertEqual(body["title"], "Example work")
        self.assertEqual(body["messages"], [{"role": "user", "text": "Run [driving code]"},
                                            {"role": "assistant", "text": "Done."}])
        self.t3.show.assert_called_once_with("thread-demo", messages=6)

    def test_content_verbatim_and_error_details_withheld(self):
        # The owner's own memory, skills and thread text come back verbatim: the HUD edits
        # vault bodies it read, so rewriting them here would corrupt the entry on save.
        self.record_thread()
        path = str(self.root / "example")  # an internal path: errors must not echo it
        shown = "/srv/example-project/notes.md"  # a path inside owner content: kept verbatim
        self.t3.show.return_value = State("thread-demo", "completed", False, 0, "Example work", "codex",
                                         "demo", [("assistant", f"See {shown} or https://example.invalid/a/b")])
        self.vault.add("facts", "example", f"See {shown}", f"Open {shown}", f"From {shown}")
        self.seed_skill("example-notes", description=f"See {shown}", body=f"Open {shown}")
        self.start()
        self.assertEqual(self.call("work/show", {"thread_id": "thread-demo"})[1]["messages"][0]["text"],
                         f"See {shown} or https://example.invalid/a/b")
        self.assertEqual(self.call("vault/read", {"ref": "facts/example"})[1]["body"].strip(), f"Open {shown}")
        for route, body in (("vault", None), ("vault/read", {"ref": "facts/example"}),
                            ("skills", None), ("skills/read", {"name": "example-notes"})):
            self.assertEqual(self.call(route, body)[0], 200)

        self.t3.show.side_effect = T3Error("missing")
        self.assertEqual(self.call("work/show", {"thread_id": "thread-demo"}),
                         (503, {"error": "Service Unavailable"}))
        self.get_work_service.side_effect = WorkError(path)
        self.get_vault.side_effect = VaultError(path)
        self.get_skills.side_effect = StoreError(path)
        self.assertEqual(self.call("work/show", {"thread_id": "thread-demo"}), (502, {"error": "Bad Gateway"}))
        self.assertEqual(self.call("vault"), (503, {"error": "Service Unavailable"}))
        self.assertEqual(self.call("skills"), (503, {"error": "Service Unavailable"}))

    def test_default_work_show_deadline_kills_one_slow_cli(self):
        self.record_thread()
        binary = self.root / "fake-t3"
        calls = self.root / "calls.jsonl"
        binary.write_text(
            f"#!{sys.executable} -I\n"
            "import json, os, sys, time\n"
            f"with open({str(calls)!r}, 'a') as calls:\n"
            "    print(json.dumps([os.getpid(), sys.argv[1:]]), file=calls)\n"
            "time.sleep(30)\n"
        )
        binary.chmod(0o700)
        with patch.dict(os.environ, {"JARVIS_T3_BIN": str(binary)}):
            self.start(default_work_service=True)
            self.assertFalse(calls.exists())
            start = time.monotonic()
            self.assertEqual(self.call("work/show", {"thread_id": "thread-demo"}), (502, {"error": "Bad Gateway"}))
            elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 7.5)
        self.assertLess(elapsed, 10)
        line, = calls.read_text().splitlines()
        pid, argv = json.loads(line)
        self.assertEqual(argv, ["thread", "show", "--json", "--messages", "6", "thread-demo"])
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


if __name__ == "__main__":
    unittest.main()
