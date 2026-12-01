from contextlib import closing
import http.client
import json
from pathlib import Path
import tempfile
import unittest

from jarvis.v3.daemon import Daemon
from jarvis.v3.skill_store import SkillStore
from jarvis.v3.tools.skills import SkillTools


class MissingSkillMarkdown(unittest.TestCase):
    def test_missing_markdown_returns_an_error_instead_of_an_empty_inventory(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = SkillStore(root / "skills", ledger=root / "skill-ledger",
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
            with closing(http.client.HTTPConnection("127.0.0.1", daemon.port, timeout=5)) as conn:
                conn.request("GET", "/v3/owner/skills",
                             headers={"Sec-Fetch-Site": "same-origin"})
                response = conn.getresponse()
                return response.status, json.load(response)

        status, body = inventory()
        self.assertEqual(status, 200)
        self.assertEqual([row["name"] for row in body["skills"]], ["alpha-notes", "beta-notes"])
        (store.skill_dir("beta-notes") / "SKILL.md").unlink()
        # Lead rewrite (same intent): a damaged skill must not make the list claim every skill
        # is gone. The intact skill still lists; the damaged one is left out.
        status, body = inventory()
        self.assertEqual(status, 200)
        self.assertEqual([row["name"] for row in body["skills"]], ["alpha-notes"])


if __name__ == "__main__":
    unittest.main()
