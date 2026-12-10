"""SM-1 r1 counterexample for Neon process cleanup on timeout."""

import os
from pathlib import Path
import select
import signal
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jarvis.v3.sessions import NeonWriter


class NeonCounterexamples(unittest.TestCase):
    def test_timeout_reaps_a_writer_that_does_not_exit_on_sigterm(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        pid_path = root / "writer.pid"
        fake_writer = root / "fake-writer"
        fake_writer.write_text(
            "#!/usr/bin/python3\n"
            "import os, signal\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "with open(os.environ['SM1_FAKE_WRITER_PID'], 'w') as stream:\n"
            "    stream.write(str(os.getpid()))\n"
            "while True:\n"
            "    signal.pause()\n"
        )
        fake_writer.chmod(0o700)
        self.enterContext(patch.dict(os.environ, {"SM1_FAKE_WRITER_PID": str(pid_path)}))

        def run_with_short_deadlines(argv, **kwargs):
            # Keep the real scope and timeout command, only shorten the two deadlines.
            argv = list(argv)
            deadline = argv.index(str(fake_writer)) - 1
            argv[deadline] = "2"
            kwargs["timeout"] = 5
            return subprocess.run(argv, **kwargs)

        result = NeonWriter(agy=str(fake_writer), run=run_with_short_deadlines)("Fixture", {})
        pid = int(pid_path.read_text())
        try:
            pidfd = os.pidfd_open(pid)
        except ProcessLookupError:
            exited = True
        else:
            try:
                exited = bool(select.select([pidfd], [], [], 0)[0])
                if not exited:
                    try:
                        signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    self.assertTrue(select.select([pidfd], [], [], 5)[0])
            finally:
                os.close(pidfd)

        self.assertIsNone(result)
        self.assertTrue(exited, "The fake writer was still running when NeonWriter returned.")


if __name__ == "__main__":
    unittest.main()
