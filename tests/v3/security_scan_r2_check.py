"""Round-2 verifier: counterexamples to the round-1 fixes (3.40.1). Offline; throwaway git repos in a temp dir."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jarvis.v3 import security_scan as ss
from tests.v3.security_scan_review_check import GIT_ENV, SHORT_PASSWORD, _git


class _HistoryRepo(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {**GIT_ENV, "HOME": str(self.tmp)}))
        self.snapshot = self.tmp / "scan-x"
        self.history = ss.history_dir(self.snapshot)
        self.history.mkdir()
        _git(self.history, "init", "-q", "-b", "main")

    def _commit(self, msg):
        _git(self.history, "add", "-A")
        _git(self.history, "commit", "-q", "-m", msg)
        return _git(self.history, "rev-parse", "HEAD")


class DiffPatchStillHasTheDiff(_HistoryRepo):
    """`git diff` has no --pathspec-from-file (only add/checkout/commit/reset/restore/rm/stash do): it exits 129
    with a usage message, so diff_patch now always returns "" and incremental scans lose diff.patch entirely.
    The round-1 tests only assert the secret is absent, which an always-empty patch satisfies."""

    def test_ordinary_change_reaches_the_patch(self):
        (self.history / "app.py").write_text("print('one')\n")
        old = self._commit("one")
        (self.history / "app.py").write_text("print('two')\n")
        (self.history / ".env").write_text(SHORT_PASSWORD + "\n")
        new = self._commit("two")
        text = ss.Git().diff_patch(self.snapshot, old, new)
        self.assertIn("+print('two')", text)
        self.assertNotIn("hunter2", text)


class DiffPatchPathspecIsAPrefix(_HistoryRepo):
    """Guard for whoever fixes the call above (passes today only because the patch is empty): a literal pathspec
    `app` also matches everything under `app/`, so when a changed path flips between file and folder the kept name
    `app` drags the filtered `app/.env` back in. Verified by hand: `git --literal-pathspecs diff A B -- app`
    prints app/.env's hunk."""

    def test_file_becomes_folder_with_env(self):
        (self.history / "app").write_text("plain file\n")
        old = self._commit("one")
        (self.history / "app").unlink()
        (self.history / "app").mkdir()
        (self.history / "app" / ".env").write_text(SHORT_PASSWORD + "\n")
        new = self._commit("two")
        self.assertIn("app/.env", ss.Git().changed_files(self.snapshot, old, new))
        self.assertNotIn("hunter2", ss.scrub(ss.Git().diff_patch(self.snapshot, old, new)))

    def test_folder_with_env_becomes_file(self):
        (self.history / "app").mkdir()
        (self.history / "app" / ".env").write_text(SHORT_PASSWORD + "\n")
        old = self._commit("one")
        (self.history / "app" / ".env").unlink()
        (self.history / "app").rmdir()
        (self.history / "app").write_text("plain file\n")
        new = self._commit("two")
        self.assertNotIn("hunter2", ss.scrub(ss.Git().diff_patch(self.snapshot, old, new)))


if __name__ == "__main__":
    unittest.main()
