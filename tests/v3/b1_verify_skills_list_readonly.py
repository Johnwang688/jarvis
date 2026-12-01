import http.client
import json
from pathlib import Path
import tempfile
import unittest

from jarvis.v3.daemon import Daemon
from jarvis.v3.skill_store import SkillStore
from jarvis.v3.tools.skills import SkillTools


class SkillsListReadOnly(unittest.TestCase):
    def test_inventory_does_not_install_provider_links(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        learned = root / "skills"
        ledger = root / "skill-ledger"
        consumer = root / "provider-skills"
        seed = SkillStore(learned, ledger=ledger, links=[], owner_roots=[])
        tools = SkillTools(seed, session="fixture", actor="foreground")
        result = tools.skill_manage("create", "review-notes", description="Review notes.",
                                    body="Check the headings.")
        self.assertIn("Skill change saved.", result)
        store = SkillStore(learned, ledger=ledger, links=[consumer], owner_roots=[])
        daemon = Daemon(port=0, data_dir=root / "daemon", jobs=[], phone_host=None,
                        skills=lambda: store)
        daemon.start()
        self.addCleanup(daemon.stop)
        self.assertFalse(consumer.exists())
        conn = http.client.HTTPConnection("127.0.0.1", daemon.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/v3/owner/skills", headers={"Sec-Fetch-Site": "same-origin"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual([row["name"] for row in json.load(response)["skills"]], ["review-notes"])
        self.assertFalse((consumer / "review-notes").is_symlink(), "GET /skills installed a provider skill link")


if __name__ == "__main__":
    unittest.main()
