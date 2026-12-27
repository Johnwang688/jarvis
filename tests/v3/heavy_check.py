"""Free checks for `jarvis heavy`: the rules as a table, then real small processes in a temporary queue.

Every process here uses JARVIS_HEAVY_DIR and JARVIS_HEAVY_FAKE, so nothing reads the PC, waits for a real render or
touches the real queue. Tests wait for states, not for fixed times."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from jarvis import rules
from jarvis.v3 import heavy, resources

ROOT = Path(__file__).resolve().parents[2]
PLENTY = {"windows_gib": 30, "linux_gib": 40, "disk_gib": 90, "vram_gib": 8}
GIB = 1024**3
# The real program with shorter waits: polls every 0.2 s, gives a stopped job 1 s instead of 10.
PROGRAM = "import sys\nfrom jarvis.v3 import heavy\nheavy.POLL_S, heavy.GRACE_S = 0.2, 1\nsys.exit(heavy.main(sys.argv[1:]))"


def room(windows=30, linux=40, disk=90, graphics=8, outside=""):
    return heavy.Readings(windows, linux, disk, graphics, outside)


def job(name, kind="build", seq=1, parents=(), stuck=False, **needs):
    made = heavy.make_job(kind, name, **needs)
    return heavy.replace(made, id=name, seq=seq, ancestors=list(parents), stuck=stuck)


def running(name, kind="build", parents=(), coming=None, **needs):
    made = job(name, kind, 0, parents, **needs)
    return heavy.replace(made, started=1.0, coming={**made.needs, **(coming or {})})


class Rules(unittest.TestCase):
    def judge(self, readings, live, *waiting):
        verdicts = heavy.decide(readings, live, waiting)
        return verdicts if len(waiting) > 1 else verdicts[waiting[0].id]

    def test_a_lone_job_goes_exactly_down_to_the_floor(self):
        for name, at in (("windows", 4.0), ("linux", 8.0), ("disk", 13.0)):
            with self.subTest(name=name):
                self.assertTrue(self.judge(room(**{name: at}), [], job("a")).go)
                verdict = self.judge(room(**{name: at - 0.1}), [], job("a"))
                self.assertFalse(verdict.go)
                self.assertIn(f"only {at - 0.1:.1f} GiB of {heavy.NAMES[name]} is free", verdict.reason)

    def test_an_unknown_reading_waits_only_for_the_kinds_that_need_it(self):
        for name, words in (("windows", "couldn't read free Windows memory"), ("linux", "couldn't read free Linux memory"),
                            ("disk", "couldn't read free space on C:")):
            verdict = self.judge(room(**{name: None}), [], job("a"))
            self.assertEqual((verdict.go, verdict.reason), (False, words))
            self.assertTrue(self.judge(room(**{name: None}), [], job("a", **{name: 0})).go)
        self.assertIn("couldn't read free graphics memory", self.judge(room(graphics=None), [], job("r", "render")).reason)
        self.assertTrue(self.judge(room(graphics=None), [], job("a")).go)
        self.assertTrue(self.judge(room(None, None, None, None), [], job("l", "light")).go)

    def test_two_jobs_run_together_only_when_there_is_plenty(self):
        live = [running("first")]
        self.assertTrue(self.judge(room(linux=14), live, job("a")).go)
        verdict = self.judge(room(linux=13.9), live, job("a"))
        self.assertFalse(verdict.go)
        self.assertIn('waiting for "first" (build)', verdict.reason)
        self.assertIn("Linux memory", verdict.reason)
        # The same amount is enough for a job that runs alone.
        self.assertTrue(self.judge(room(linux=13.9), [], job("a")).go)

    def test_the_reasons_say_how_much_would_be_enough_and_do_not_read_alike(self):
        verdicts = self.judge(room(windows=7.5, linux=13), [running("first")], job("big", seq=1),
                              job("small", "tests", 2, linux=1))
        self.assertIn('waiting for "first" (build): running next to it takes 14.0 GiB of free Linux memory, and 13.0 GiB '
                      'is free', verdicts["big"].reason)
        self.assertEqual(verdicts["small"].reason, 'waiting for "first" (build): running next to it takes 8.0 GiB of free '
                         'Windows memory, and 7.5 GiB is free; behind "big" (build) in the line for Linux memory')

    def test_memory_a_running_job_has_not_taken_yet_is_kept_for_it(self):
        self.assertFalse(self.judge(room(linux=13), [running("first")], job("a")).go)
        self.assertTrue(self.judge(room(linux=13), [running("first", coming={"linux": 0})], job("a")).go)

    def test_one_render_at_a_time_and_enough_graphics_memory(self):
        verdict = self.judge(room(), [running("film", "render")], job("r", "render"))
        self.assertIn('waiting for "film" (render)', verdict.reason)
        self.assertIn("graphics memory", self.judge(room(graphics=2.9), [], job("r", "render")).reason)
        self.assertIn("outside", self.judge(room(outside="a render started outside this queue"), [],
                                            job("r", "render")).reason)

    def test_the_line_is_first_come_first_served_per_resource(self):
        # The big job can't start; a small one that wants the same memory must not slip past it.
        big, small = job("big", seq=1, linux=30), job("small", "tests", seq=2)
        verdicts = self.judge(room(linux=20), [], small, big)
        self.assertFalse(verdicts["big"].go)
        self.assertFalse(verdicts["small"].go)
        self.assertIn('behind "big" (build) in the line for Linux memory', verdicts["small"].reason)
        # A render that waits only for the card holds up nobody but the next render.
        verdicts = self.judge(room(), [running("film", "render")], job("r1", "render", 1), job("t", "tests", 2),
                              job("r2", "render", 3))
        self.assertEqual({name: verdict.go for name, verdict in verdicts.items()}, {"r1": False, "t": True, "r2": False})

    def test_two_that_ask_at_once_do_not_both_go_when_one_fits(self):
        verdicts = self.judge(room(linux=12), [], job("a", seq=1), job("b", seq=2))
        self.assertEqual((verdicts["a"].go, verdicts["b"].go), (True, False))

    def test_a_waiting_job_that_stopped_asking_blocks_nobody(self):
        verdicts = self.judge(room(linux=20), [], job("big", seq=1, linux=30, stuck=True), job("small", "tests", seq=2))
        self.assertTrue(verdicts["small"].go)

    def test_a_nested_job_does_not_wait_for_its_own_parents(self):
        batch = running("batch", "agents")
        self.assertFalse(self.judge(room(linux=10), [batch], job("a")).go)
        self.assertTrue(self.judge(room(linux=10), [batch], job("a", parents=["batch"])).go)
        self.assertFalse(self.judge(room(linux=7.9), [batch], job("a", parents=["batch"])).go)

    def test_renders_inside_one_render_take_turns_and_need_graphics_memory(self):
        film, one, two = running("film", "render"), *(job(name, "render", seq, ["film"])
                                                      for seq, name in enumerate(("one", "two"), 1))
        self.assertTrue(self.judge(room(graphics=3), [film], one).go)
        verdicts = self.judge(room(), [film], one, two)
        self.assertEqual((verdicts["one"].go, verdicts["two"].go), (True, False))
        self.assertIn('waiting for "one" (render)', self.judge(room(), [film, running("one", "render", ["film"])],
                                                                two).reason)
        # The one that runs can start a render of its own, and that one waits for neither of them.
        inner = job("inner", "render", 3, ["one", "film"])
        self.assertTrue(self.judge(room(), [film, running("one", "render", ["film"])], inner).go)
        self.assertIn("only 2.9 GiB of graphics memory", self.judge(room(graphics=2.9), [film], one).reason)
        self.assertIn("couldn't read free graphics memory", self.judge(room(graphics=None), [film], one).reason)

    def test_a_nested_job_does_not_wait_behind_the_queue_its_parent_holds_up(self):
        verdicts = self.judge(room(linux=10), [running("batch", "agents")], job("queued", seq=1),
                              job("child", "tests", 2, ["batch"]))
        self.assertEqual((verdicts["queued"].go, verdicts["child"].go), (False, True))

    def test_two_batches_with_nested_jobs_never_wait_for_each_other(self):
        batches = [running("one", "agents"), running("two", "agents")]
        children = [job("child1", seq=1, parents=["one"]), job("child2", seq=2, parents=["two"])]
        for free in (8, 10, 13):    # enough for one child only, whatever the two batches still have coming
            verdicts = self.judge(room(linux=free), batches, *children)
            self.assertEqual((verdicts["child1"].go, verdicts["child2"].go), (True, False), free)
        # A job from outside still counts both batches.
        self.assertFalse(self.judge(room(linux=13), batches, job("other", seq=3), *children)["other"].go)
        # And a render in one batch still waits for the render in the other.
        batches = [running("one", "render"), running("two", "agents")]
        nested = self.judge(room(), batches, children[0], job("r", "render", 2, ["two"]))
        self.assertIn('waiting for "one" (render)', nested["r"].reason)


class Readings(unittest.TestCase):
    def fake(self, *answers):
        self.calls, answers = [], iter(answers)

        def run(argv, **kwargs):
            self.calls.append(argv)
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["timeout"], 10)
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return subprocess.CompletedProcess(argv, *answer)
        return run

    def test_windows_memory_falls_back_once_and_never_guesses(self):
        read = resources.windows_available_bytes
        self.assertEqual(read(run=self.fake((0, b"4194304\r\n"))), 4 * GIB)
        self.assertIn("-NonInteractive", self.calls[0])
        stalled = subprocess.TimeoutExpired("powershell.exe", 10)
        self.assertEqual(read(run=self.fake(stalled, (0, b"4294967296\r\n"))), 4 * GIB)
        for bad in ((1, b"4194304"), (0, b""), (0, b"-5"), (0, b"4,194"), (0, b"1\n2"), OSError("no such program")):
            with self.subTest(bad=bad):
                self.assertIsNone(read(run=self.fake(bad, bad)))
                self.assertEqual(len(self.calls), 2)

    def test_the_drive_must_be_a_mount(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(resources.drive_available_bytes(folder))
        self.assertIsNone(resources.drive_available_bytes("/no/such/place"))
        self.assertGreater(resources.drive_available_bytes("/"), 0)

    def test_the_totals(self):
        self.assertEqual(resources.windows_total_bytes(run=self.fake((0, b"4194304\r\n"))), 4 * GIB)
        self.assertIn("TotalVisibleMemorySize", self.calls[0][-1])
        self.assertEqual(resources.windows_total_bytes(run=self.fake((1, b""), (0, b"4294967296\r\n"))), 4 * GIB)
        self.assertGreater(resources.mem_total_bytes(), resources.mem_available_bytes())
        self.assertGreater(resources.drive_total_bytes("/"), resources.drive_available_bytes("/"))
        self.assertIsNone(resources.drive_total_bytes("/no/such/place"))

    def test_the_start_gate_wants_all_three_and_defers_on_unknown(self):
        ok = resources.Gate(True)
        for windows, drive, words in ((4 * GIB, 12 * GIB, ""), (4 * GIB - 1, 12 * GIB, "of Windows memory free, need 4.0 GiB"),
                                      (4 * GIB, 11 * GIB, "only 11.0 GiB of space on C: free, need 12.0 GiB"),
                                      (None, 12 * GIB, "couldn't read free Windows memory"),
                                      (4 * GIB, None, "couldn't read free space on C:")):
            with self.subTest(words=words), patch.object(resources, "memory_gate", return_value=ok):
                gate = resources.start_gate(windows=lambda: windows, drive=lambda: drive)
                self.assertEqual(gate.ok, not words)
                self.assertIn(words, gate.reason)
        low = resources.Gate(False, "low")
        with patch.object(resources, "memory_gate", return_value=low):
            self.assertIs(resources.start_gate(windows=self.fail, drive=self.fail), low)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="heavy-")))
        self.queue, self.fake = self.dir / "queue", self.dir / "readings.json"
        self.queue.mkdir(mode=0o700)
        self.log = self.dir / "log"
        self.readings()
        self.enterContext(patch.dict(os.environ, {
            "JARVIS_HEAVY_DIR": str(self.queue), "JARVIS_HEAVY_FAKE": str(self.fake), "PYTHONPATH": str(ROOT)}))
        os.environ.pop("JARVIS_HEAVY_JOB", None)
        self.started = []
        self.addCleanup(self.stop_all)

    def stop_all(self):
        for process in self.started:
            if process.poll() is None:
                process.terminate()
        for process in self.started:
            process.wait(20)
            process.stderr.close()

    def readings(self, **changes):
        new = self.fake.with_suffix(".new")
        new.write_text(json.dumps({**PLENTY, **changes}))
        new.replace(self.fake)

    def heavy(self, *args):
        return subprocess.run([sys.executable, "-c", PROGRAM, "heavy", *args], capture_output=True, text=True, timeout=30)

    def start(self, kind, script, *options, label=None):
        """Start `heavy run` on a shell script; its stderr is read at the end."""
        process = subprocess.Popen(
            [sys.executable, "-c", PROGRAM, "heavy", "run", "--kind", kind, "--label", label or kind, *options, "--",
             "sh", "-c", script], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.started.append(process)
        return process

    def until(self, check, what, seconds=15):
        end = time.monotonic() + seconds
        while not (found := check()):
            if time.monotonic() > end:
                self.fail(f"never happened: {what}; {self.status()}")
            time.sleep(0.05)
        return found

    def status(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(heavy.main(["heavy", "status", "--json"]), 0)
        return json.loads(out.getvalue())

    def is_running(self, label):
        return next((row for row in self.status()["running"] if row["label"] == label), None)

    def is_waiting(self, label):
        return next((row for row in self.status()["waiting"] if row["label"] == label), None)

    def lines(self):
        return self.log.read_text().split() if self.log.exists() else []

    def pid_from(self, name):
        path = self.dir / name
        return int(self.until(lambda: path.exists() and path.read_text().strip(), f"{name} written"))

    def gone(self, pid):
        return heavy._stat(pid) is None

    def assert_clean(self):
        self.until(lambda: not list(self.queue.glob("*.job")), "all records removed")


class Answers(Base):
    def test_check_says_go_or_wait_for_every_short_or_unknown_resource(self):
        done = self.heavy("check")
        self.assertEqual(done.returncode, 0, done)
        self.assertRegex(done.stdout, r"\AGO: TEST READINGS: ")
        for key, low, title in (("windows_gib", 3.9, "Windows memory"), ("linux_gib", 7, "Linux memory"),
                                ("disk_gib", 12, "space on C:")):
            for value, words in ((low, f"only {low:.1f} GiB of {title} is free"), (None, f"couldn't read free {title}"),
                                 ("lots", f"couldn't read free {title}")):
                with self.subTest(key=key, value=value):
                    self.readings(**{key: value})
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(heavy.main(["heavy", "check"]), 75)
                    first, *rest = out.getvalue().splitlines()
                    self.assertTrue(first.startswith("WAIT: "), first)
                    self.assertIn(words, first)
                    self.assertEqual(len(rest), 3)
            self.readings()
        self.fake.write_text("{")
        self.assertEqual(self.heavy("check").returncode, 75)
        self.assertEqual(self.heavy("check", "--kind", "light").returncode, 0)
        self.assertEqual(list(self.queue.glob("*.job")), [])

    def test_json_and_overrides(self):
        self.readings(linux_gib=10)
        row = json.loads(self.heavy("check", "--json", "--linux-gib", "7").stdout)
        self.assertEqual((row["go"], row["needs_gib"]["linux"], row["test_readings"]), (False, 7, True))
        self.assertEqual(row["limits_gib"]["must_stay_free"], {"windows": 3, "linux": 4, "disk": 11, "graphics": 3})
        for bad in ("nan", "-1", "inf", "x"):
            self.assertEqual(self.heavy("check", f"--linux-gib={bad}").returncode, 2)

    def test_a_bad_number_is_named_in_plain_words(self):
        for bad in ("abc", "-1"):
            done = self.heavy("check", f"--windows-gib={bad}")
            self.assertEqual(done.returncode, 2)
            self.assertNotIn("_number", done.stderr)
            self.assertIn(f"must be a number, 0 or more, not '{bad}'", done.stderr)

    def test_a_job_that_can_never_fit_is_refused_and_takes_no_place(self):
        self.readings(windows_total_gib=31.7, linux_total_gib=21.5, disk_total_gib=100)
        for option, amount, words in (
                ("linux", 100, "100.0 GiB of Linux memory and 4.0 GiB must stay free, but the PC has 21.5 GiB"),
                ("windows", 40, "40.0 GiB of Windows memory and 3.0 GiB must stay free, but the PC has 31.7 GiB"),
                ("disk", 90, "90.0 GiB of space on C: and 11.0 GiB must stay free, but C: has 100.0 GiB")):
            for action in (["check"], ["run", "--kind", "build"]):
                with self.subTest(option=option, action=action[0]):
                    command = ["--", "touch", str(self.log)] if action[0] == "run" else []
                    done = self.heavy(*action, f"--{option}-gib", str(amount), *command)
                    self.assertEqual((done.returncode, done.stdout), (2, ""), done)
                    self.assertIn(f"this job can never start here: it needs {words}", done.stderr)
        self.assertFalse(self.log.exists())
        self.assertEqual(list(self.queue.iterdir()), [])
        # One that fits an empty PC only has to wait, and so has one on a PC whose size is unknown.
        self.readings(linux_gib=8, linux_total_gib=21.5)
        self.assertEqual(self.heavy("check", "--linux-gib", "17.5").returncode, 75)
        self.readings(linux_gib=8)
        self.assertEqual(self.heavy("check", "--linux-gib", "100").returncode, 75)

    def test_the_help_tells_the_needs_the_limits_and_the_exit_codes(self):
        for action in ([], ["run"], ["check"]):
            shown = self.heavy(*action, "--help").stdout
            for kind, (_gpu, *needs) in heavy.KINDS.items():
                self.assertRegex(shown, rf"(?m)^ *{kind} .*" + (r"\s+".join(map(str, needs)) if any(needs)
                                                                else "no check"))
            for row in (heavy.FLOOR, heavy.ROOMY):
                self.assertRegex(shown, r"\s+".join(map(str, row.values())))
            for words in ("75", "60 minutes", "--kind build", "GiB", "Renders run one at a time",
                          "on top of what both jobs need", "full test sweep", "several agents", "lint", "seconds to end before",
                          "`heavy run` inside a job takes a turn of its own"):
                self.assertIn(words, " ".join(shown.split()))

    def test_test_readings_are_refused_with_the_real_folder(self):
        for folder in (None, f"/tmp/jarvis-heavy-{os.getuid()}", f"/tmp/../tmp/jarvis-heavy-{os.getuid()}"):
            with self.subTest(folder=folder):
                os.environ.pop("JARVIS_HEAVY_DIR", None)
                if folder:
                    os.environ["JARVIS_HEAVY_DIR"] = folder
                for args in (["check"], ["status"], ["run", "--kind", "light", "--", "true"]):
                    done = self.heavy(*args)
                    self.assertEqual((done.returncode, done.stdout), (2, ""))
                    self.assertIn("test readings", done.stderr)

    def test_an_unsafe_folder_is_refused(self):
        self.queue.chmod(0o755)
        self.assertIn("not a private folder", self.heavy("run", "--kind", "build", "--", "true").stderr)
        self.queue.chmod(0o700)
        link = self.dir / "link"
        link.symlink_to(self.queue)
        os.environ["JARVIS_HEAVY_DIR"] = str(link)
        self.assertEqual(self.heavy("check").returncode, 2)

    def test_the_real_program_passes_on_exit_status_input_and_arguments(self):
        run = [sys.executable, "-m", "jarvis", "heavy", "run", "--kind"]
        for kind in ("tests", "light"):
            done = subprocess.run([*run, kind, "--", "sh", "-c", 'cat; echo "$1"; exit 7', "sh", "--kind"], input="in ",
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual((done.returncode, done.stdout), (7, "in --kind\n"))
            self.assertEqual(self.heavy("run", "--kind", kind, "--", "/no/such/program").returncode, 127)
            self.assertEqual(self.heavy("run", "--kind", kind, "--", "/etc/hostname").returncode, 126)
        self.assertEqual(self.heavy("run", "--kind", "tests", "--", "sh", "-c", "kill -9 $$").returncode, 137)
        self.assert_clean()


class Turns(Base):
    SPAN = "echo in >> {log}; sleep {s}; echo out >> {log}"

    def span(self, seconds=0.5):
        return self.SPAN.format(log=self.log, s=seconds)

    def finish(self, *processes, code=0):
        for process in processes:
            self.assertEqual(process.wait(20), code)

    def test_two_builds_take_turns_when_linux_memory_is_short(self):
        self.readings(linux_gib=12)
        both = [self.start("build", self.span(), label=name) for name in ("one", "two")]
        self.until(lambda: len(self.lines()) == 1 and self.status()["waiting"], "one runs, one waits")
        (waiting,) = self.status()["waiting"]
        self.assertRegex(waiting["why"], r'waiting for "(one|two)" \(build\)|running jobs may still use')
        self.finish(*both)
        self.assertEqual(self.lines(), ["in", "out"] * 2)
        self.assert_clean()

    def test_two_builds_overlap_when_there_is_room(self):
        both = [self.start("build", f"echo in >> {self.log}; while [ ! -e {self.dir}/go ]; do sleep 0.05; done",
                           label=name) for name in ("one", "two")]
        self.until(lambda: len(self.lines()) == 2, "both run at once")
        (self.dir / "go").touch()
        self.finish(*both)

    def test_tests_and_light_jobs_pass_a_render_but_a_second_render_waits(self):
        film = self.start("render", "exec sleep 30", label="film")
        self.until(lambda: self.is_running("film"), "the first render runs")
        second = self.start("render", self.span(0), label="second")
        self.until(lambda: self.is_waiting("second"), "the second render waits")
        self.finish(self.start("tests", "true"), self.start("light", "true"))
        shown = self.heavy("status").stdout
        self.assertRegex(shown, r'"film" \(render\), runner pid \d+, since \d\d:\d\d \(\d+ min\), holds the graphics card, 1\.5 GiB')
        self.assertRegex(shown, r'1\. "second" \(render\), since .*: waiting for "film" \(render\)')
        film.terminate()
        self.finish(film, code=143)
        self.finish(second)
        self.assertIn('WAIT: waiting for "film"', second.stderr.read())

    def test_no_turn_in_time_means_not_started(self):
        self.readings(disk_gib=5)
        done = self.heavy("run", "--kind", "build", "--max-wait", "0", "--", "touch", str(self.log))
        self.assertEqual(done.returncode, 75)
        self.assertIn("only 5.0 GiB of space on C: is free", done.stderr)
        self.assertFalse(self.log.exists())
        self.assert_clean()

    def test_an_old_script_and_our_render_exclude_each_other(self):
        old = subprocess.Popen(["flock", str(self.queue / "gpu.lock"), "sleep", "30"])
        self.addCleanup(old.wait)
        self.addCleanup(old.kill)
        ours = self.start("render", f"echo in >> {self.log}; exec sleep 30", label="ours")
        self.assertIn("outside this queue", self.until(lambda: self.is_waiting("ours"), "ours waits")["why"])
        self.assertIn("outside this queue", self.status()["outside_render"])
        self.assertEqual(self.lines(), [])
        subprocess.run(["pkill", "-P", str(old.pid)], check=True)
        self.until(self.lines, "our render starts")
        self.assertIsNone(self.status()["outside_render"])
        busy = subprocess.run(["flock", "-n", "-E", "9", str(self.queue / "gpu.lock"), "true"])
        self.assertEqual(busy.returncode, 9)

    def test_a_lent_render_lock_is_taken_back_and_lent_again(self):
        lock = self.queue / "gpu.lock"
        ours = self.start("render", f"flock {lock} true; touch {self.dir}/lent; while [ ! -e {self.dir}/go ]; do "
                                    f"sleep 0.05; done; flock {lock} true", label="ours")
        self.until((self.dir / "lent").exists, "the script had the lock")
        self.until(lambda: subprocess.run(["flock", "-n", "-E", "9", str(lock), "true"]).returncode == 9,
                   "our render holds the lock again")
        (self.dir / "go").touch()
        self.finish(ours)

    def outside_locks(self):
        """A Place that is not in a test folder, with every path it may look at moved into this test's folder.
        It is never opened, so the real queue folder is not touched either."""
        for name in ("tmp", "c/films", "c/empty"):
            (self.dir / name).mkdir(parents=True)
        listed = self.dir / "render-locks"
        self.enterContext(patch.multiple(heavy, RENDER_LOCKS=(f"{self.dir}/tmp/*-blender.lock", f"{self.dir}/c/*/gpu.lock"),
                                         RENDER_LOCK_LIST=listed, LOCKS_MADE_IN=f"{self.dir}/tmp"))
        self.enterContext(patch.multiple(resources, mem_available_bytes=lambda: 40 * GIB, drive_available_bytes=lambda: None))
        with patch.dict(os.environ):
            del os.environ["JARVIS_HEAVY_DIR"], os.environ["JARVIS_HEAVY_FAKE"]
            return heavy.Place(), listed

    def look(self, place):
        """(why a render can't start, the lock files it holds in the order it took them)."""
        with place.now(room(), [job("r", "render")]) as (readings, fds):
            return readings.outside, [os.path.relpath(os.readlink(f"/proc/self/fd/{fd}"), self.dir) for fd in fds]

    def test_a_render_takes_every_lock_file_that_matches_or_is_listed(self):
        place, listed = self.outside_locks()
        self.assertEqual(self.look(place), ("", []))
        for name in ("tmp/b-blender.lock", "tmp/a-blender.lock", "tmp/other.lock", "c/films/gpu.lock", "kept.lock"):
            (self.dir / name).touch()
        (self.dir / "tmp/folder-blender.lock").mkdir()
        matching = ["c/films/gpu.lock", "tmp/a-blender.lock", "tmp/b-blender.lock"]
        self.assertEqual(self.look(place), ("", matching))
        os.link(self.dir / "kept.lock", self.dir / "same-file.lock")
        listed.write_text(f"# mine\n\n  {self.dir}/tmp/new.lock  \n{self.dir}/tmp/../tmp/a-blender.lock\n"
                          f"{self.dir}/missing.lock\n{self.dir}/kept.lock\n{self.dir}/same-file.lock\n")
        every = ["c/films/gpu.lock", "kept.lock", "same-file.lock", "tmp/a-blender.lock", "tmp/b-blender.lock",
                 "tmp/new.lock"]
        self.assertEqual(self.look(place), ("", every))
        self.assertTrue((self.dir / "tmp/new.lock").exists())
        self.assertFalse((self.dir / "missing.lock").exists())
        for name in every:
            with self.subTest(name=name), open(self.dir / name) as other:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)       # free again after each look
                self.assertIn("outside this queue", self.look(place)[0])
        # With a folder of its own the queue looks at nothing outside it, held or not.
        with open(self.dir / "tmp/a-blender.lock") as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.queue.mkdir(mode=0o700, exist_ok=True)
            self.assertEqual(self.look(heavy.Place()), ("", ["queue/gpu.lock"]))

    def test_a_render_waits_when_the_list_of_lock_files_is_no_good(self):
        place, listed = self.outside_locks()
        for content in (b"films/gpu.lock\n", b"~/gpu.lock\n", b"\xff\xfe\n", None):
            with self.subTest(content=content):
                listed.unlink(missing_ok=True)
                listed.mkdir() if content is None else listed.write_bytes(content)
                why, held = self.look(place)
                self.assertIn("couldn't read the list of render lock files", why)
                self.assertEqual(held, [])
                verdicts = heavy.decide(room(outside=why), [], [job("r", "render"), job("b", seq=2)])
                self.assertEqual((verdicts["r"].go, verdicts["b"].go), (False, True))
        listed.rmdir()
        listed.write_text(f"{self.dir}/tmp/no-such-folder/x.lock\n")
        self.assertIn("couldn't use the render lock file", self.look(place)[0])

    def test_a_script_that_takes_the_render_lock_itself_does_not_hang(self):
        (self.queue / "gpu-2.lock").touch()
        script = f"flock {self.queue}/gpu.lock flock {self.queue}/gpu-2.lock true"
        self.finish(self.start("render", script))
        # Also one level down, where the script is in another session.
        nested = f"{sys.executable} -c '{PROGRAM}' heavy run --kind render -- {script}"
        self.finish(self.start("render", nested))

    def test_a_killed_runner_takes_its_job_with_it_and_frees_the_turn(self):
        self.readings(linux_gib=12)
        first = self.start("build", f"trap '' TERM; echo $$ > {self.dir}/pid; sleep 60 & echo $! > {self.dir}/child; "
                                    "while :; do sleep 1; done", label="first")
        pids = [self.pid_from("pid"), self.pid_from("child")]
        second = self.start("build", self.span(0), label="second")
        self.until(lambda: self.is_waiting("second"), "the second waits")
        self.assertFalse(self.is_running("first")["being_stopped"])
        guardian = next(int(name) for name in os.listdir("/proc") if name.isdigit()
                        and (heavy._stat(name) or [0])[0] == first.pid
                        and Path(f"/proc/{name}/comm").read_text() == "turn-guardian\n")
        os.kill(guardian, signal.SIGSTOP)       # so the job is still there while we look
        self.addCleanup(lambda: self.gone(guardian) or os.kill(guardian, signal.SIGCONT))
        first.kill()
        first.wait()
        self.assertTrue(self.is_running("first")["being_stopped"])
        self.assertRegex(self.heavy("status").stdout, r'"first" \(build\), runner pid \d+ is dead: the job is being stopped, '
                                                      r"since .* holds")
        os.kill(guardian, signal.SIGCONT)
        self.finish(second)
        self.assertTrue(all(map(self.gone, pids)))
        self.assert_clean()

    def test_a_killed_command_frees_the_turn(self):
        self.readings(linux_gib=12)
        first = self.start("build", f"echo $$ > {self.dir}/pid; exec sleep 60", label="first")
        pid = self.pid_from("pid")
        second = self.start("build", self.span(0), label="second")
        self.until(lambda: self.is_waiting("second"), "the second waits")
        os.kill(pid, signal.SIGKILL)
        self.finish(first, code=137)
        self.finish(second)

    def test_what_a_command_killed_by_a_signal_leaves_behind_ends_before_the_turn(self):
        self.readings(linux_gib=12)
        first = self.start("build", f"(trap '' TERM; while :; do sleep 1; done) & echo $! > {self.dir}/child; "
                                    f"echo $$ > {self.dir}/pid; wait", label="first")
        pid, child = self.pid_from("pid"), self.pid_from("child")
        self.addCleanup(lambda: self.gone(child) or os.kill(child, signal.SIGKILL))
        second = self.start("build", self.span(), label="second")
        self.until(lambda: self.is_waiting("second"), "the second waits")
        os.kill(pid, signal.SIGKILL)
        self.until(self.lines, "the second starts")
        self.assertTrue(self.gone(child))
        self.finish(first, code=137)
        self.finish(second)

    def test_a_kill_by_command_line_misses_the_guardian(self):
        self.readings(linux_gib=12)
        label = f"job-{os.urandom(8).hex()}"
        first = self.start("build", f"trap '' TERM; echo $$ > {self.dir}/pid; sleep 60 & echo $! > {self.dir}/child; "
                                    "while :; do sleep 1; done", label=label)
        pids = [self.pid_from("pid"), self.pid_from("child")]
        self.addCleanup(lambda: [os.kill(pid, signal.SIGKILL) for pid in pids if not self.gone(pid)])
        family = [int(name) for name in os.listdir("/proc")
                  if name.isdigit() and (heavy._stat(name) or [0])[0] == first.pid]
        lines = [Path(f"/proc/{pid}/{name}").read_bytes()
                 for pid in family if pid not in pids for name in ("cmdline", "comm")]
        second = self.start("build", self.span(0), label="second")
        self.until(lambda: self.is_waiting("second"), "the second waits")
        subprocess.run(["pkill", "-9", "-f", label], check=True)
        self.assertEqual(second.wait(15), 0)
        self.assertTrue(all(map(self.gone, pids + family)))
        self.assertEqual((len(lines), lines[1:]), (2, [b"turn-guardian\n"]))
        self.assertNotRegex(lines[0], rb"python|jarvis|heavy|" + label.encode())
        self.assert_clean()

    def test_no_guardian_means_no_start(self):
        for program in ("/no/such/program", "/bin/true"):       # can't be started; ends without a word
            with self.subTest(program=program):
                broken = f"import sys\nsys.executable = {program!r}\n{PROGRAM}"
                done = subprocess.run([sys.executable, "-c", broken, "heavy", "run", "--kind", "build", "--", "touch",
                                       str(self.log)],
                                      capture_output=True, text=True, timeout=30)
                self.assertEqual(done.returncode, 2, done)
                self.assertIn("was not started", done.stderr)
                self.assertFalse(self.log.exists())
                self.assert_clean()

    def test_a_killed_waiter_leaves_the_line(self):
        self.readings(linux_gib=12)
        first = self.start("build", "exec sleep 60", label="first")
        self.until(lambda: self.is_running("first"), "the first runs")
        second = self.start("build", self.span(0), label="second")
        self.until(lambda: self.is_waiting("second"), "the second waits")
        third = self.start("build", self.span(0), label="third")
        self.until(lambda: self.is_waiting("third"), "the third waits")
        self.assertEqual([row["label"] for row in self.status()["waiting"]], ["second", "third"])
        second.kill()
        second.wait()
        first.terminate()
        self.finish(first, code=143)
        self.finish(third)
        self.assertEqual(self.lines(), ["in", "out"])
        self.assert_clean()

    def test_a_signal_reaches_the_whole_job(self):
        for number in heavy.SIGNALS:
            with self.subTest(signal=number.name):
                (self.dir / "pid").unlink(missing_ok=True)
                process = self.start("build", f"sleep 60 & echo $! > {self.dir}/pid; wait")
                pid = self.pid_from("pid")
                process.send_signal(number)
                self.finish(process, code=128 + number)
                self.assertTrue(self.gone(pid))
        self.assert_clean()

    def test_something_left_in_the_background_does_not_keep_the_turn(self):
        process = self.start("render", f"sleep 60 & echo $! > {self.dir}/pid")
        self.finish(process)
        pid = self.pid_from("pid")
        self.addCleanup(os.kill, pid, signal.SIGKILL)
        self.assertFalse(self.gone(pid))
        self.assert_clean()
        self.assertEqual(self.heavy("check", "--kind", "render").returncode, 0)

    def test_nested_jobs_in_two_batches_all_finish(self):
        self.readings(linux_gib=14)      # both batches fit side by side, one nested build at a time
        nested = (f"echo up >> {self.dir}/up; while [ $(wc -l < {self.dir}/up) -lt 2 ]; do sleep 0.05; done; "
                  f"{sys.executable} -c '{PROGRAM}' heavy run --kind build -- sh -c '{self.span(0.3)}'")
        batches = [self.start("agents", nested, label=name) for name in ("one", "two")]
        self.until(lambda: (self.dir / "up").exists() and len((self.dir / "up").read_text().split()) == 2, "both run")
        self.readings(linux_gib=9)
        self.finish(*batches)
        self.assertEqual(self.lines(), ["in", "out"] * 2)
        self.assert_clean()

    def test_the_queue_is_locked_while_deciding_and_free_while_probing(self):
        def locked():
            fd = os.open(self.queue, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False
            except BlockingIOError:
                return True
            finally:
                os.close(fd)

        seen = {}

        def watch(owner, name):
            real = getattr(owner, name)

            def call(*args):
                seen.setdefault(name, set()).add(locked())
                return real(*args)
            return patch.object(owner, name, call)
        with watch(heavy, "decide"), watch(heavy, "_nest"), watch(heavy.Turn, "_write"), watch(heavy.Place, "load"), \
                watch(heavy.Place, "readings"), heavy.turn("build", "one"):
            seen.setdefault("held turn", set()).add(locked())
            heavy.Place().check(heavy.make_job("tests", "two"))
            heavy.Place().status()
        self.assertEqual(seen, {**dict.fromkeys(("decide", "_nest", "_write", "load"), {True}),
                                "readings": {False}, "held turn": {False}})

    def test_eight_that_ask_at_the_same_moment_get_one_turn(self):
        self.readings(linux_gib=12)
        turns = [heavy.Turn(heavy.Place(), heavy.make_job("build", str(number))) for number in range(8)]
        together, decide = threading.Barrier(8), heavy.decide

        def slow(*args):
            time.sleep(0.05)        # room for the others to look at the same moment
            return decide(*args)

        def ask(turn):
            together.wait()
            return turn.attempt().go
        with patch.object(heavy, "decide", slow), ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(ask, turns)).count(True), 1)
        for turn in turns:
            turn.release()
        self.assert_clean()

    def test_the_time_limit_counts_joining_and_no_attempt_begins_after_it(self):
        load = heavy.Place.load
        for joining, poll in ((0.3, 0.01), (0, 5)):
            asked = []

            def attempt(_turn):
                asked.append(1)
                return heavy.Verdict(len(asked) > 1, "short")

            def slow(place):
                time.sleep(joining)
                return load(place)
            with self.subTest(joining=joining), patch.object(heavy.Turn, "attempt", attempt), \
                    patch.object(heavy.Place, "load", slow), patch.object(heavy, "POLL_S", poll), \
                    self.assertRaisesRegex(heavy.NoTurn, "short"), heavy.turn("build", "late", max_wait_s=0.2):
                self.fail("started after the limit")
            with self.subTest(joining=joining):
                self.assertEqual(len(asked), 1)

    def test_a_turn_inside_this_process(self):
        self.readings(linux_gib=12)
        with heavy.turn("tests", "scan"):
            self.assertTrue(self.is_running("scan"))
            with self.assertRaisesRegex(heavy.NoTurn, "scan"), heavy.turn("build", "other"):
                self.fail("ran beside it")
        with self.assertRaises(KeyError), heavy.turn("tests", "scan"):
            raise KeyError
        self.assert_clean()


class Shared(Base):
    """The parts that need the real readings, with every probe replaced."""

    def setUp(self):
        super().setUp()
        del os.environ["JARVIS_HEAVY_FAKE"]

    def test_waiters_share_one_windows_reading_for_ten_seconds(self):
        place, calls = heavy.Place().open(), []

        def read():
            calls.append(1)
            return 5 * GIB
        self.assertEqual([place._shared("windows", read) for _ in range(3)], [5.0] * 3)
        self.assertEqual(len(calls), 1)
        for age in (11, -5):        # too old, or from the future
            (self.queue / "windows.reading").write_text(json.dumps([time.time() - age, 99]))
            self.assertEqual(place._shared("windows", read), 5.0)
        (self.queue / "windows.reading").write_text("garbage that is longer than a reading")
        self.assertEqual(place._shared("windows", lambda: None), None)
        self.assertEqual(place._shared("windows", self.fail), None)

    def test_no_second_probe_when_the_reading_is_locked_for_too_long(self):
        place = heavy.Place().open()
        with open(self.queue / "windows.reading", "w") as busy, patch.object(heavy, "LOCK_WAIT_S", 0.1):
            fcntl.flock(busy, fcntl.LOCK_EX)
            self.assertIsNone(place._shared("windows", self.fail))

    def test_the_drive_is_read_after_the_slow_probes(self):
        free = [90]

        def windows():
            free[0] = 12        # another job wrote its output meanwhile
            return 30 * GIB
        with patch.multiple(resources, windows_available_bytes=windows, mem_available_bytes=lambda: 40 * GIB,
                            drive_available_bytes=lambda: free[0] * GIB):
            turn = heavy.Turn(heavy.Place(), heavy.make_job("build", "b"))
            self.addCleanup(turn.release)
            self.assertIn("only 12.0 GiB of space on C:", turn.attempt().reason)

    def test_windows_is_asked_for_its_total_only_for_a_need_above_the_usual(self):
        asked = []

        def total():
            asked.append(1)
            return 32 * GIB
        with patch.multiple(resources, create=True, windows_total_bytes=total, mem_total_bytes=lambda: 22 * GIB,
                            drive_total_bytes=lambda: None):
            place = heavy.Place()
            for windows in (None, 0.5, 1):
                place.refuse_impossible(heavy.make_job("build", "b", windows=windows, disk=9999))
            self.assertEqual(asked, [])
            place.refuse_impossible(heavy.make_job("build", "b", windows=29))
            with self.assertRaisesRegex(heavy.HeavyError, "can never start here"):
                place.refuse_impossible(heavy.make_job("build", "b", windows=29.1))
            with self.assertRaisesRegex(heavy.HeavyError, "can never start here"):
                place.refuse_impossible(heavy.make_job("build", "b", linux=19))

    def test_a_running_job_is_counted_for_what_it_has_not_taken_yet(self):
        place = heavy.Place().open()
        holder = heavy.Turn(place, heavy.make_job("build", "b"))
        self.addCleanup(holder.release)
        holder.job = heavy.replace(holder.job, started=time.time(), sid=os.getsid(0))
        holder._write()
        with place.admission():
            ((job,), _) = place.load()
        self.assertEqual((job.coming["windows"], job.coming["disk"]), (1, 2))
        self.assertTrue(0 < job.coming["linux"] < 4, job.coming)
        holder.job = heavy.replace(holder.job, started=time.time() - 121, pid_space="another sandbox")
        holder._write()
        with place.admission():
            ((job,), _) = place.load()
        self.assertEqual(job.coming, {"windows": 0, "linux": 4, "disk": 2})

    def test_a_record_nobody_holds_is_removed_and_an_unreadable_live_one_counts_as_everything(self):
        dead, live = self.queue / "aaaaaaaaaaaa.job", self.queue / "bbbbbbbbbbbb.job"
        dead.write_text("{}")
        live.write_text("{}")
        with open(live) as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with (place := heavy.Place().open()).admission():
                live_jobs, waiting = place.load()
        self.assertEqual(([job.id for job in live_jobs], waiting, dead.exists()), (["bbbbbbbbbbbb"], [], False))
        self.assertFalse(heavy.decide(room(), live_jobs, [job("r", "render")])["r"].go)


class PermissionRules(unittest.TestCase):
    """What is refused behind `timeout 5` is refused behind `jarvis heavy run --`; nothing becomes allowed."""

    def test_the_command_that_waits_is_judged(self):
        refused = ("jarvis agent restart", "jarvis hud install", "pkill -f daemon2", "sudo true", "tee .env.production",
                   "sh -c 'jarvis restart'", "timeout 5 jarvis agent stop", "pkill -f 'daemo.{0,1}2'")
        for prefix in ("jarvis heavy run --kind build -- ", "jarvis heavy run --max-wait 5 --label x --kind tests ",
                       "~/.local/bin/jarvis heavy run --kind build --linux-gib=2 -- ", "uv run jarvis heavy run --kind build -- "):
            for command in refused:
                with self.subTest(prefix=prefix, command=command):
                    self.assertEqual(rules.decide("timeout 5 " + command).decision, rules.DENY)
                    self.assertEqual(rules.decide(prefix + command).decision, rules.DENY)
            for command in ("ls", "npm run build", "python tests/v3/heavy_check.py", "rm -rf build"):
                self.assertEqual(rules.decide(prefix + command).decision, rules.ASK, prefix + command)
        for command in ("python -m jarvis heavy run --kind build -- jarvis agent restart",
                        "J=jarvis; $J heavy run --kind build -- jarvis agent restart"):
            self.assertEqual(rules.decide(command).decision, rules.DENY, command)
        for command in ("jarvis heavy check", "jarvis heavy status", "jarvis heavy check --label 'jarvis agent restart'"):
            self.assertEqual(rules.decide(command).decision, rules.ASK, command)

    def test_other_jarvis_commands_are_still_no_runner(self):
        self.assertIsNone(rules.starts(["jarvis", "chat", "rm"]))
        self.assertFalse(rules.known_program("jarvis"))


if __name__ == "__main__":
    unittest.main()
