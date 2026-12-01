"""Acceptance checks for HUD rework B1: owner read routes for work detail, vault and skills.

Written by the lead before the build (plan docs/plans/2026-12-01-hud3-rework-plan.md,
P3/P5/P7 read routes). The implementer may not edit this file.
"""

import http.client
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from jarvis.v3 import owner_routes, phone_routes, t3_client
from jarvis.v3.daemon import Daemon
from jarvis.v3.skill_store import SkillStore
from jarvis.v3.vault import Vault
from jarvis.v3.work import Ledger, Registry, WorkService

NEW_ROUTES = [
    ("POST", "/v3/owner/work/show"),
    ("GET", "/v3/owner/vault"),
    ("POST", "/v3/owner/vault/read"),
    ("GET", "/v3/owner/skills"),
    ("POST", "/v3/owner/skills/read"),
]


class B1Routes(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        work = self.root / "v3" / "work"
        checkout = self.root / "checkout"
        checkout.mkdir()
        self.registry = Registry(work / "projects.json")
        self.registry.add("demo", checkout, provider="fixture-provider", model="fixture-model")
        self.ledger = Ledger(work / "threads.jsonl")
        self.ledger.record_start(thread_id="thread-1", run_id="run-1", project="demo", title="Fixture thread",
                                 branch="jarvis/fixture", brief_sha256="a" * 64, at=10)
        self.t3 = Mock()
        self.t3.show.return_value = t3_client.State(
            "thread-1", "completed", True, 1, "Fixture thread", "codex", "fixture-model",
            [("user", "Please fix it​"), ("assistant", "x" * 10_000 + "‮")],
            settled_at=20.0, run_count=3)
        self.vault = Vault(self.root / "vault")
        self.vault.add("preferences", "short-answers", "Short answers, plain words",
                       "Lead with the answer.", "fixture")
        self.skills = SkillStore(self.root / "skills")
        self.daemon = Daemon(
            port=0, data_dir=self.root / "v3", hud_dir=self.root / "hud", jobs=[],
            work=lambda: (self.registry, self.ledger),
            work_service=lambda: WorkService(registry=self.registry, ledger=self.ledger, t3=self.t3),
            vault=lambda: self.vault, skills=lambda: self.skills)
        self.daemon.start()
        self.addCleanup(self.daemon.stop)

    def call(self, method, path, body=None, *, origin=True, site="same-origin"):
        host = f"127.0.0.1:{self.daemon.port}"
        headers = {"Host": host}
        if site:
            headers["Sec-Fetch-Site"] = site
        if origin:
            headers["Origin"] = origin if isinstance(origin, str) else f"http://{host}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.daemon.port, timeout=10)
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        finally:
            conn.close()
        self.assertNotIn(str(self.root).encode(), raw, "a filesystem path leaked")
        return response.status, (json.loads(raw) if raw else None)

    # Routes exist, are owner-only and window-only.

    def test_routes_registered_on_the_window(self):
        for key in NEW_ROUTES:
            self.assertIn(key, owner_routes.ROUTES, key)

    def test_routes_absent_from_the_phone(self):
        for (_, path), route in phone_routes.PHONE_ROUTES.items():
            for word in ("work/show", "vault", "skills"):
                self.assertNotIn(word, path)
            target = getattr(route, "key", None) or (route[0] if isinstance(route, tuple) else None)
            if target:
                self.assertNotIn(target, NEW_ROUTES)

    def test_non_owner_requests_refused(self):
        for method, path in NEW_ROUTES:
            body = {} if method == "POST" else None
            status, _ = self.call(method, path, body, origin="http://example.invalid")
            self.assertEqual(status, 403, (method, path))
        status, _ = self.call("GET", "/v3/owner/vault", origin=False, site=None)
        self.assertEqual(status, 403)

    # Work detail.

    def test_work_show_shape(self):
        status, payload = self.call("POST", "/v3/owner/work/show", {"thread_id": "thread-1"})
        self.assertEqual(status, 200)
        self.assertEqual(set(payload), {
            "thread_id", "status", "waiting_on_owner", "pending_requests", "provider", "model", "run_count",
            "settled_at", "branch", "started_at", "title", "project", "drive", "messages"})
        self.assertEqual((payload["status"], payload["waiting_on_owner"], payload["pending_requests"]),
                         ("completed", True, 1))
        self.assertEqual((payload["branch"], payload["project"], payload["run_count"]), ("jarvis/fixture", "demo", 3))
        self.assertIs(payload["drive"], False)
        self.t3.show.assert_called_once()
        self.assertEqual(self.t3.show.call_args.kwargs.get("messages"), 6)
        first, second = payload["messages"]
        self.assertEqual(first, {"role": "user", "text": "Please fix it"})
        self.assertEqual(second["role"], "assistant")
        self.assertTrue(second["text"].startswith("xxx"))
        self.assertLessEqual(len(second["text"]), 4096)
        self.assertNotIn("‮", second["text"])

    def test_work_show_refusals(self):
        for body in ({}, {"thread_id": 5}, {"thread_id": "thread-1", "extra": 1}):
            self.assertEqual(self.call("POST", "/v3/owner/work/show", body)[0], 400, body)
        self.assertEqual(self.call("POST", "/v3/owner/work/show", {"thread_id": "nope"})[0], 404)
        self.t3.show.side_effect = t3_client.T3Error("missing")
        status, payload = self.call("POST", "/v3/owner/work/show", {"thread_id": "thread-1"})
        self.assertIn(status, (502, 503))
        self.assertIn("error", payload)

    # Vault.

    def test_vault_list_and_read(self):
        status, payload = self.call("GET", "/v3/owner/vault")
        self.assertEqual(status, 200)
        rows = [row for row in payload["entries"] if row.get("name") == "short-answers"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(set(row), {"ref", "kind", "name", "description", "updated", "status", "readable"})
        self.assertEqual((row["kind"], row["description"], row["readable"]),
                         ("preference", "Short answers, plain words", True))
        status, entry = self.call("POST", "/v3/owner/vault/read", {"ref": row["ref"]})
        self.assertEqual(status, 200)
        self.assertEqual(set(entry), {"ref", "kind", "name", "description", "source", "updated", "status",
                                      "replaced_by", "body", "revision"})
        self.assertEqual(entry["body"].strip(), "Lead with the answer.")
        self.assertRegex(entry["revision"], r"^[0-9a-f]{64}$")

    def test_vault_unreadable_row(self):
        broken = self.root / "vault" / "preferences" / "broken.md"
        fd = os.open(broken, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, b"not a vault entry\n")
        os.close(fd)
        status, payload = self.call("GET", "/v3/owner/vault")
        self.assertEqual(status, 200)
        rows = [row for row in payload["entries"] if row.get("name") == "broken"]
        self.assertEqual(rows, [{"ref": rows[0]["ref"], "kind": "preference", "name": "broken", "readable": False}])

    def test_vault_read_refusals(self):
        for body in ({}, {"ref": 3}, {"ref": "preferences/short-answers", "x": 1}):
            self.assertEqual(self.call("POST", "/v3/owner/vault/read", body)[0], 400, body)
        for ref in ("preferences/missing", "../etc/passwd", "/etc/passwd"):
            self.assertIn(self.call("POST", "/v3/owner/vault/read", {"ref": ref})[0], (400, 404), ref)

    # Skills.

    def test_skills_empty_store(self):
        status, payload = self.call("GET", "/v3/owner/skills")
        self.assertEqual((status, payload), (200, {"skills": []}))
        self.assertEqual(self.call("POST", "/v3/owner/skills/read", {"name": "no-such-skill"})[0], 404)
        self.assertEqual(self.call("POST", "/v3/owner/skills/read", {})[0], 400)


if __name__ == "__main__":
    unittest.main()
