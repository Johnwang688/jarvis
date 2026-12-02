"""An archive must not silently link to a newly created replacement entry."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jarvis.v3.owner_routes import ROUTES
from jarvis.v3.vault import Vault


class ArchiveReplacement(unittest.TestCase):
    def test_replacement_recreated_at_same_ref_conflicts(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        vault = Vault(root / "vault")
        vault.add("facts", "old", "Old schedule", "The event is on Monday.", "fixture")
        vault.add("facts", "current", "New schedule", "The event is on Tuesday.", "fixture")
        source = vault.read("facts/old")
        archive = vault.archive
        concurrent = Vault(vault.root)

        def archive_after_recreation(*args, **kwargs):
            concurrent.archive("facts/current")
            concurrent.add("facts", "current", "Venue", "The venue is indoors.", "fixture")
            return archive(*args, **kwargs)

        route = ROUTES["POST", "/v3/owner/vault/archive"]
        with patch.object(vault, "archive", side_effect=archive_after_recreation):
            status, payload = route.run({"ref": source.location.ref,
                                         "revision": sha256(source.revision).hexdigest(),
                                         "replaced_by": "facts/current"},
                                        get_feed=None, get_vault=lambda: vault)

        self.assertEqual(status, 409, payload)
        self.assertEqual(vault.read("facts/old"), source)


if __name__ == "__main__":
    unittest.main()
