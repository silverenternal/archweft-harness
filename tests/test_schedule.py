"""Replay fixed queues with unequal caps and deterministic elapsed times."""

import unittest
from unittest.mock import patch

from archweft_harness import schedule


class ScheduleTests(unittest.TestCase):
    def test_unequal_caps_do_not_hide_an_unserved_lineage(self):
        book = schedule.create(2100, {"a": 1000, "b": 100, "c": 1000})
        for job in ("c1", "b2", "a2", "b1", "a1"):
            schedule.enqueue(book, job, job[0], 0, 100 if job[0] != "b" else 20)
        now = 0
        for job, cost in [("a1", 100), ("b1", 20), ("c1", 50), ("a2", 100), ("b2", 20)]:
            active = schedule.lease(book, now)
            self.assertEqual(active["job"], job)
            self.assertEqual(active["wait"], now)
            with self.assertRaisesRegex(ValueError, "busy"):
                schedule.lease(book, now)
            schedule.settle(book, job, {"learn": cost})
            now += cost
        self.assertEqual(book["spent"], {"a": 200, "b": 40, "c": 50})

    def test_paused_future_and_unaffordable_jobs_stay_queued(self):
        book = schedule.create(100, {"a": 90, "b": 100})
        schedule.enqueue(book, "a1", "a", 0, 91)
        schedule.enqueue(book, "a2", "a", 10, 50)
        schedule.enqueue(book, "b1", "b", 0, 60)
        self.assertIsNone(schedule.lease(book, 0, paused=["b"]))
        self.assertEqual(schedule.lease(book, 10, paused=["b"])["job"], "a2")
        schedule.settle(book, "a2", {"failure": 50}, interrupted=True)
        self.assertIsNone(schedule.lease(book, 60))
        self.assertEqual(set(book["queue"]), {"a1", "b1"})
        self.assertEqual(book["spent"], {"a": 50, "b": 0})

    def test_only_round_the_total_up_and_guard_exact_deadline(self):
        with patch("time.monotonic_ns", return_value=0) as now:
            clock = schedule.JobClock(2)
            for phase in schedule.CALL_PHASES:
                now.return_value += 400_000
                clock.mark(phase)
            self.assertEqual(sum(clock.costs.values()), 2)
            self.assertAlmostEqual(clock.remaining(0), 0.0004)
            now.return_value = 2_000_000
            clock.mark("compress")
            self.assertEqual(sum(clock.costs.values()), 2)
            with self.assertRaisesRegex(ValueError, "job expired"):
                clock.remaining(0)
            now.return_value += 1
            with self.assertRaisesRegex(ValueError, "job expired"):
                clock.mark("host")
