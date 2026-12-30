"""Synthetic scores and deterministic dispatch. No model, device or experiment pool."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from archweft_harness import allocation, harness, schedule
from archweft_harness.records import get

ROOT = Path(__file__).resolve().parents[1]


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.plan = get(ROOT / "examples/allocation-plan.json")
        self.caps = self.plan["policy"]["caps"]
        self.config = get(ROOT / "config/allocation.json")

    def test_preview_and_manual_agree(self):
        original = json.dumps(self.plan)
        weights = allocation.parse(self.config, self.caps)
        self.assertEqual(weights.weights, {"A": 0.4, "B": 0.8})
        with patch("subprocess.Popen", side_effect=AssertionError("no Worker in preview")):
            base = harness.simulate(self.plan)
            weighted = harness.simulate(self.plan, allocation=weights)
        self.assertEqual(base["order"], ["A1", "B1", "A2", "B2", "A3", "B3"])
        self.assertEqual(weighted["order"], ["A1", "B1", "B2", "A2", "B3", "B4"])
        self.assertEqual(weighted["spent_ms"], {"A": 480000, "B": 960000})
        self.assertEqual(weighted["queued"], 4)
        self.assertEqual(json.dumps(self.plan), original)

    def test_clamping_and_zero_coefficient(self):
        self.config["allocation"].update(
            ability_weight=0, potential_weight=1, minimum_weight=0.2, maximum_weight=0.7
        )
        weights = allocation.parse(self.config, self.caps)
        self.assertEqual(weights.weights, {"A": 0.2, "B": 0.7})

    def test_invalid_scores_and_policy_rejected(self):
        for value in (None, "1", True, -0.01, 1.01, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bad = {**self.config["scores"]["A"], "potential": value}
                config = dict(self.config, scores={**self.config["scores"], "A": bad})
                allocation.parse(config, self.caps)
        for change in (
            {"ability_weight": 0, "potential_weight": 0},
            {"ability_weight": -1},
            {"maximum_weight": 0.01},
            {"minimum_weight": 0},
            {"minimum_weight": True},
            {"bonus": 1},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                config = dict(self.config, allocation={**self.config["allocation"], **change})
                allocation.parse(config, self.caps)
        for caps in ({"A": 1}, {"A": 1, "B": 1, "C": 1}):
            with self.assertRaisesRegex(ValueError, "match caps"):
                allocation.parse(self.config, caps)

    def test_weight_does_not_expand_caps_or_bypass_pause(self):
        self.caps["B"] = 240000
        weights = allocation.parse(self.config, self.caps)
        result = harness.simulate(self.plan, allocation=weights)
        self.assertEqual(result["spent_ms"], {"A": 1200000, "B": 240000})
        paused = harness.simulate(self.plan, allocation=weights, paused=["A"])
        self.assertEqual(paused["order"], ["B1"])
        with self.assertRaises(ValueError):
            harness.simulate(self.plan, steps=0)

    def test_updating_weights_preserves_prior_service(self):
        book = harness.prepare(self.plan)["book"]
        first = allocation.parse(self.config, self.caps)
        schedule.lease(book, 0, allocation=first)
        schedule.settle(book, "A1", {"learn": 100})
        self.config["scores"]["A"] = {"ability": 1, "potential": 1}
        second = allocation.parse(self.config, self.caps)
        self.assertNotEqual(first.digest, second.digest)
        schedule.lease(book, 100, allocation=second)
        schedule.settle(book, "B1", {"learn": 160})
        self.assertEqual(book["virtual_ns"], {"A": 250_000_000, "B": 200_000_000})
        self.assertEqual(schedule.lease(book, 260, allocation=second)["job"], "B2")
        schedule.settle(book, "B2", {"probe": 80})
        active = schedule.lease(book, 340, allocation=second)
        self.assertEqual(active["weight"], 1)
        self.assertEqual(active["allocation_sha256"], second.digest)
        schedule.settle(book, "A2", {"learn": 100})
        self.assertFalse(schedule.settle(book, "A2", {"learn": 100}))
        self.assertEqual(book["virtual_ns"]["A"], 350_000_000)

    def test_cannot_change_mode_after_ordinary_lease(self):
        book = harness.prepare(self.plan)["book"]
        schedule.lease(book, 0)
        schedule.settle(book, "A1", {"learn": 10})
        weights = allocation.parse(self.config, self.caps)
        with self.assertRaisesRegex(ValueError, "allocation mode"):
            schedule.lease(book, 10, allocation=weights)
        self.assertIsNone(book["active"])
        self.assertNotIn("virtual_ns", book)
