"""An archive initiated from a stale tab should report a revision conflict."""

from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jarvis.v3.daemon import Daemon
from jarvis.v3.vault import Vault


class ConcurrentArchive(unittest.TestCase):
    def test_archive_conflicts_when_another_tab_archives_after_read(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        vault = Vault(root / "vault")
        ref = "facts/example"
        vault.add("facts", "example", "Example fact", "The event is indoors.", "fixture")
        daemon = Daemon(port=0, data_dir=root / "data", hud_dir=root / "hud", jobs=[],
                        phone_host=None, vault=lambda: vault)
        daemon.start()
        self.addCleanup(daemon.stop)
        host = f"127.0.0.1:{daemon.port}"

        def post(route, body):
            conn = HTTPConnection(*daemon.address, timeout=5)
            try:
                conn.request("POST", f"/v3/owner/vault/{route}", json.dumps(body),
                             {"Host": host, "Origin": f"http://{host}",
                              "Content-Type": "application/json"})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        status, entry = post("read", {"ref": ref})
        self.assertEqual(status, 200)
        archive = vault.archive
        payload = {"ref": ref, "revision": entry["revision"]}

        def second_tab_wins(*args, **kwargs):
            with patch.object(vault, "archive", archive):
                self.assertEqual(post("archive", payload), (200, {"archived": ref}))
            return archive(*args, **kwargs)

        with patch.object(vault, "archive", side_effect=second_tab_wins):
            result = post("archive", payload)
        self.assertEqual(result, (409, {"error": "Memory changed. Reload it before saving."}))


if __name__ == "__main__":
    unittest.main()
