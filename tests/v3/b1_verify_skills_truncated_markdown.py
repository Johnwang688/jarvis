from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jarvis.v3.daemon import Daemon
from jarvis.v3.skill_store import SkillStore
from jarvis.v3.tools.skills import SkillTools


class TruncatedSkillMarkdown(unittest.TestCase):
    def test_truncated_skill_is_skipped(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = SkillStore(root / "skills", ledger=root / "ledger",
                           links=[], owner_roots=[])
        tools = SkillTools(store, session="fixture", actor="foreground")
        for name in ("alpha-notes", "beta-notes"):
            result = tools.skill_manage("create", name, description="Review notes.",
                                        body="Check the headings.")
            self.assertIn("Skill change saved.", result)

        daemon = Daemon(port=0, data_dir=root / "daemon", jobs=[], phone_host=None,
                        skills=lambda: store)
        daemon.start()
        self.addCleanup(daemon.stop)

        def inventory():
            with closing(HTTPConnection("127.0.0.1", daemon.port, timeout=5)) as conn:
                conn.request("GET", "/v3/owner/skills",
                             headers={"Sec-Fetch-Site": "same-origin"})
                response = conn.getresponse()
                return response.status, json.load(response)

        status, body = inventory()
        self.assertEqual(status, 200)
        self.assertEqual([row["name"] for row in body["skills"]], ["alpha-notes", "beta-notes"])
        (store.skill_dir("beta-notes") / "SKILL.md").write_text("---\n", encoding="utf-8")

        status, body = inventory()
        self.assertEqual(status, 200, body)
        self.assertEqual([row["name"] for row in body["skills"]], ["alpha-notes"])


if __name__ == "__main__":
    unittest.main()
