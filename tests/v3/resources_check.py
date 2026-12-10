"""Free checks for the shared resource gate (memory, usage, systemd scope)."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from jarvis.v3 import resources

GIB = 1024**3
NOW = datetime(2030, 1, 16, 12, 0, tzinfo=timezone.utc).timestamp()
FUTURE = "2030-01-16T18:00:00Z"
PAST = "2030-01-16T06:00:00Z"


def window(percent, resets_at=FUTURE, name="5h"):
    return {"name": name, "used_percent": percent, "resets_at": resets_at}


class Constants(unittest.TestCase):
    def test_limits(self):
        self.assertEqual(resources.MIN_AVAILABLE_BYTES, 6 * GIB)
        self.assertEqual(resources.SCOPE_MEMORY_MAX, "4G")
        self.assertEqual(resources.SCAN_USAGE_LIMIT, 60.0)

    def test_gate_is_a_frozen_value(self):
        gate = resources.Gate(True)
        self.assertEqual((gate.ok, gate.reason), (True, ""))
        with self.assertRaises(Exception):
            gate.ok = False


class MemoryGate(unittest.TestCase):
    def test_five_gib_is_not_enough(self):
        gate = resources.memory_gate(read=lambda: 5 * GIB)
        self.assertFalse(gate.ok)
        self.assertIn("GiB", gate.reason)
        self.assertIn("5", gate.reason)
        self.assertIn("6", gate.reason)

    def test_seven_gib_is_enough(self):
        self.assertTrue(resources.memory_gate(read=lambda: 7 * GIB).ok)

    def test_exactly_the_minimum_is_enough(self):
        self.assertTrue(resources.memory_gate(read=lambda: 6 * GIB).ok)

    def test_unknown_defers(self):
        gate = resources.memory_gate(read=lambda: None)
        self.assertFalse(gate.ok)
        self.assertTrue(gate.reason)

    def test_custom_minimum(self):
        self.assertTrue(resources.memory_gate(min_bytes=GIB, read=lambda: 2 * GIB).ok)
        self.assertFalse(resources.memory_gate(min_bytes=3 * GIB, read=lambda: 2 * GIB).ok)


class MemInfo(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write(self, text):
        path = self.dir / "meminfo"
        path.write_text(text)
        return str(path)

    def test_parses_mem_available_in_bytes(self):
        path = self.write("MemTotal:       16384000 kB\nMemFree:         1000000 kB\n"
                          "MemAvailable:    7340032 kB\nBuffers:           10 kB\n")
        self.assertEqual(resources.mem_available_bytes(path), 7340032 * 1024)

    def test_garbled_value_is_none(self):
        self.assertIsNone(resources.mem_available_bytes(self.write("MemAvailable:    lots kB\n")))

    def test_missing_line_is_none(self):
        self.assertIsNone(resources.mem_available_bytes(self.write("MemTotal: 100 kB\n")))

    def test_unreadable_file_is_none(self):
        self.assertIsNone(resources.mem_available_bytes(str(self.dir / "absent")))

    def test_empty_file_is_none(self):
        self.assertIsNone(resources.mem_available_bytes(self.write("")))


class UsageGate(unittest.TestCase):
    def gate(self, usage, **kw):
        return resources.usage_gate(usage=usage, now=lambda: NOW, **kw)

    def test_unknown_defers(self):
        self.assertFalse(self.gate(lambda: None).ok)

    def test_raising_reader_defers(self):
        def boom():
            raise OSError("no network")

        self.assertFalse(self.gate(boom).ok)

    def test_sixty_percent_defers(self):
        self.assertFalse(self.gate(lambda: [window(60.0)]).ok)
        self.assertFalse(self.gate(lambda: [window(10.0), window(75.5, name="week")]).ok)

    def test_fifty_nine_percent_passes(self):
        self.assertTrue(self.gate(lambda: [window(59.0)]).ok)

    def test_expired_window_is_ignored(self):
        self.assertTrue(self.gate(lambda: [window(99.0, PAST), window(10.0, FUTURE, "week")]).ok)

    def test_custom_limit(self):
        self.assertFalse(self.gate(lambda: [window(30.0)], limit=25.0).ok)
        self.assertTrue(self.gate(lambda: [window(20.0)], limit=25.0).ok)

    def test_reason_never_empty_when_not_ok(self):
        self.assertTrue(self.gate(lambda: [window(80.0)]).reason)
        self.assertTrue(self.gate(lambda: None).reason)


class ScopeArgv(unittest.TestCase):
    PREFIX = ["systemd-run", "--user", "--scope", "-q", "-p", "MemoryMax=4G", "-p", "MemorySwapMax=0"]

    def test_exact_prefix(self):
        self.assertEqual(resources.scope_argv(["echo", "hi"]), [*self.PREFIX, "echo", "hi"])

    def test_timeout_is_an_integer_after_the_prefix(self):
        self.assertEqual(resources.scope_argv(["echo"], timeout_s=30.9), [*self.PREFIX, "timeout", "30", "echo"])

    def test_no_timeout_when_zero_or_none(self):
        self.assertEqual(resources.scope_argv(["x"], timeout_s=None), [*self.PREFIX, "x"])
        self.assertEqual(resources.scope_argv(["x"], timeout_s=0), [*self.PREFIX, "x"])

    def test_memory_max_is_configurable_and_swap_stays_zero(self):
        argv = resources.scope_argv(["x"], memory_max="2G")
        self.assertIn("MemoryMax=2G", argv)
        self.assertIn("MemorySwapMax=0", argv)

    def test_argument_list_is_not_aliased(self):
        original = ["echo", "hi"]
        resources.scope_argv(original)
        self.assertEqual(original, ["echo", "hi"])


if __name__ == "__main__":
    unittest.main()
