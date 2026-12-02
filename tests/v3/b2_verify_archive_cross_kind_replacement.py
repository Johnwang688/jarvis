"""An archive cannot represent a replacement in another vault folder."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jarvis.v3.owner_routes import ROUTES
from jarvis.v3.vault import Vault


class ArchiveReplacement(unittest.TestCase):
    def test_archive_rejects_cross_kind_replacement_with_same_slug(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        vault = Vault(root / "vault")
        vault.add("facts", "old", "Original fact", "The event is indoors.", "fixture")
        vault.add("facts", "current", "Current fact", "The event is outdoors.", "fixture")
        vault.add("projects", "current", "Current project", "Build a model.", "fixture")
        entry = vault.read("facts/old")

        route = ROUTES["POST", "/v3/owner/vault/archive"]
        status, _ = route.run({"ref": entry.location.ref,
                               "revision": sha256(entry.revision).hexdigest(),
                               "replaced_by": "projects/current"},
                              get_feed=None, get_vault=lambda: vault)

        archives = (vault.root / "facts" / ".archive").glob("*.md")
        replacements = [line for path in archives for line in path.read_text().splitlines()
                        if line.startswith("replaced_by: ")]
        self.assertEqual((status, replacements), (400, []))
        self.assertEqual(vault.read("facts/old"), entry)


if __name__ == "__main__":
    unittest.main()
