"""A fixed profile cannot be stored in the archive's replacement slug field."""

from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jarvis.v3.daemon import Daemon
from jarvis.v3.vault import Vault


class ProfileReplacement(unittest.TestCase):
    def test_archive_refuses_profile_replacement_and_keeps_entry_active(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        vault = Vault(root / "vault")
        ref = "people/example"
        vault.add("people", "example", "Example contact", "Met at an event.", "fixture")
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
        status, _ = post("archive", {"ref": ref, "revision": entry["revision"], "replaced_by": "USER"})
        self.assertEqual((status, post("read", {"ref": ref})[0]), (400, 200))


if __name__ == "__main__":
    unittest.main()
