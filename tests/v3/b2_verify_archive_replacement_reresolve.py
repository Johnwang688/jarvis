"""The archive must use the replacement location the route validated."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jarvis.v3.owner_routes import ROUTES
from jarvis.v3.vault import Vault


class ArchiveReplacement(unittest.TestCase):
    def test_bare_replacement_cannot_switch_folders_after_validation(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        vault = Vault(root / "vault")
        vault.add("facts", "old", "Original fact", "The event is indoors.", "fixture")
        vault.add("facts", "current", "Current fact", "The event is outdoors.", "fixture")
        entry = vault.read("facts/old")
        archive = vault.archive

        def archive_after_other_writes(*args, **kwargs):
            archive("facts/current")
            vault.add("projects", "current", "Current project", "Build a model.", "fixture")
            return archive(*args, **kwargs)

        route = ROUTES["POST", "/v3/owner/vault/archive"]
        with patch.object(vault, "archive", side_effect=archive_after_other_writes):
            status, _ = route.run({"ref": entry.location.ref,
                                   "revision": sha256(entry.revision).hexdigest(),
                                   "replaced_by": "current"},
                                  get_feed=None, get_vault=lambda: vault)

        archives = sorted(path.name.split(".")[0]
                          for path in (vault.root / "facts" / ".archive").glob("*.md"))
        self.assertEqual((status == 200, archives), (False, ["current"]))
        self.assertEqual(vault.read("facts/old"), entry)


if __name__ == "__main__":
    unittest.main()
