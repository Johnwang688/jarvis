"""The timing record: stage arithmetic and the contract's limits."""

from datetime import datetime, timezone
import unittest

from jarvis.v4 import records

WALL = datetime(2030, 1, 8, 10, 0, tzinfo=timezone.utc)


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


def task(**fields):
    clock = Clock()
    return records.TaskClock(model="claude-haiku-5-5", clock=clock, wall=lambda: WALL, **fields), clock


class Records(unittest.TestCase):
    def test_overlapping_stages_count_once_in_the_unexplained_part(self):
        clock, now = task()
        clock.model_step(100.0, 101.0)
        clock.mark_first("model", 100.4)
        clock.span("actions", 100.8, 101.5)     # the CLI runs the first call before the step ends
        clock.model_step(101.6, 102.0)
        now.now = 102.5
        record = clock.finish(kind="computer", outcome="done")
        self.assertEqual(record["totalMs"], 2500)
        self.assertEqual((record["modelMs"], record["actionsMs"], record["modelSteps"]), (1400, 700, 2))
        self.assertEqual(record["modelFirstMs"], 400)
        self.assertEqual(record["unexplainedMs"], 600)      # 101.5-101.6 and 102.0-102.5
        self.assertEqual(records.problems(record), [])

    def test_a_contained_stage_does_not_hide_the_longer_one(self):
        clock, now = task()
        clock.span("model", 100.0, 104.0)
        clock.span("actions", 101.0, 102.0)
        now.now = 104.0
        self.assertEqual(clock.finish(kind="chat", outcome="done")["unexplainedMs"], 0)

    def test_stages_outside_the_request_are_cut(self):
        clock, now = task()
        clock.span("actions", 99.0, 100.5)
        clock.span("model", 100.5, 109.0)
        now.now = 101.0
        record = clock.finish(kind="chat", outcome="stopped")
        self.assertEqual((record["actionsMs"], record["modelMs"], record["unexplainedMs"]), (500, 500, 0))

    def test_an_action_still_running_at_the_end_is_timed_up_to_it(self):
        clock, now = task()
        with clock.action():
            now.now = 101.0
            record = clock.finish(kind="computer", outcome="stopped")
        self.assertEqual((record["actionsMs"], record["unexplainedMs"]), (1000, 0))

    def test_what_did_not_happen_is_absent(self):
        clock, now = task()
        now.now = 100.2
        record = clock.finish(kind="chat", outcome="failed")
        self.assertEqual(set(record), {"id", "startedAt", "kind", "input", "model", "session", "outcome", "totalMs",
                                       "unexplainedMs", "actions"})
        self.assertEqual(record["unexplainedMs"], 200)

    def test_a_day_is_the_most_a_time_can_be(self):
        clock, now = task()
        now.now += 90_000
        record = clock.finish(kind="thread", outcome="timeout")
        self.assertEqual(record["totalMs"], 86_400_000)
        self.assertEqual(records.problems(record), [])

    def test_an_action_is_timed_even_when_it_fails(self):
        clock, now = task()
        now.now = 100.3
        with self.assertRaises(RuntimeError), clock.action():
            now.now = 100.8
            raise RuntimeError
        record = clock.finish(kind="computer", outcome="failed")
        self.assertEqual((record["firstActionMs"], record["actions"], record["actionsMs"]), (300, 1, 500))

    def test_the_contract_is_strict(self):
        clock, _ = task()
        good = clock.finish(kind="chat", outcome="done")
        self.assertRegex(good["id"], r"\Avt_[A-Za-z0-9_-]{22}\Z")
        for key, value in (("text", "hello"), ("id", "vt_short"), ("kind", "talk"), ("totalMs", 1.5),
                           ("totalMs", -1), ("totalMs", 86_400_001), ("actions", True), ("model", "Bad Model"),
                           ("startedAt", "2030-01-08T10:00:00"), ("inputTokens", 100_000_001)):
            with self.subTest(key=key, value=value):
                self.assertEqual(records.problems({**good, key: value}), [key])
        self.assertEqual(records.problems({k: v for k, v in good.items() if k != "session"}), ["session"])
        self.assertEqual(records.problems({**good, "speechMs": None}), [])

    def test_the_slowest_stage(self):
        self.assertEqual(records.slowest({"modelMs": 5, "actionsMs": 9, "unexplainedMs": 2}), "actionsMs")
        self.assertEqual(records.slowest({"modelMs": 5, "unexplainedMs": 20}), "unexplainedMs")
        self.assertIsNone(records.slowest({"modelMs": 0}))


if __name__ == "__main__":
    unittest.main()
