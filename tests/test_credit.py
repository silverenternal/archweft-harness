"""Shared accounting, model selection and scheduler progress regressions."""

import json
import unittest
from copy import deepcopy
from pathlib import Path

from archweft_harness import credit, schedule
from archweft_harness.population import Population
from archweft_harness.replay import Replay

ROOT = Path(__file__).resolve().parents[1]


class CreditTests(unittest.TestCase):
    def setUp(self):
        self.cfg = credit.load(ROOT / "config/harness.toml")
        self.cfg["credit"]["total_credit"] = 1200000
        self.case = json.loads((ROOT / "examples/credit-replay.json").read_bytes())

    def replay(self):
        return Replay(self.cfg, self.case).run()

    def test_policy_validation(self):
        for section, key, value in [
            ("credit", "reclaim_ratio", -1),
            ("scheduler", "slots", True),
            ("retirement", "minimum_evaluations", 1),
            ("lineage", "ranking_evaluations", 2),
            ("scheduler", "unknown", 0),
            ("allocation", "ability_weight", float("inf")),
            ("credit", "credit_per_ms", False),
        ]:
            cfg = deepcopy(self.cfg)
            cfg[section][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                credit.validate(cfg)

    def test_rounding_fragmentation_and_recovery(self):
        self.cfg["credit"]["total_credit"] = 101
        s = credit.create(self.cfg, "ABC")
        ranked = [(m, m, 10) for m in "ABC"]
        credit.fund(s, self.cfg, {"A": 2, "B": 3, "C": 5}, ranked)
        self.assertEqual(s["balance"], {"A": 20, "B": 30, "C": 50})
        self.assertEqual(s["public"], 1)
        self.assertIsNone(credit.fund(s, self.cfg, {"A": 2, "B": 3, "C": 5}, ranked))
        credit.reserve(s, "A", "A", 20)
        with self.assertRaises(ValueError):
            credit.fund(s, self.cfg, {"A": 2, "B": 3, "C": 5}, ranked)
        credit.charge(s, "A", 12, final=False)
        with self.assertRaises(ValueError):
            credit.charge(s, "A", 9, final=True)
        credit.charge(s, "A", 8, final=True)
        self.assertEqual(s["public"], 21)
        with self.assertRaises(ValueError):
            credit.charge(s, "A", 8, final=True)

    def test_threshold_and_odd_transfer(self):
        self.cfg["credit"]["total_credit"] = 1000
        s = credit.create(self.cfg, "ABC")
        s.update(public=799, balance={"A": 0, "B": 0, "C": 201}, epoch=1)
        ranked = [(m, m, 10) for m in "ABC"]
        self.assertIsNone(credit.fund(s, self.cfg, {"A": 2, "B": 3, "C": 5}, ranked))
        s.update(public=800, balance={"A": 0, "B": 0, "C": 200})
        credit.fund(s, self.cfg, {"A": 2, "B": 3, "C": 5}, ranked)
        self.assertEqual(s["balance"], {"A": 180, "B": 270, "C": 550})
        self.cfg["credit"]["total_credit"] = 91
        s = credit.create(self.cfg, "ABC")
        event = credit.fund(s, self.cfg, dict.fromkeys("ABC", 1), [(m, m, 40) for m in "ABC"])
        self.assertEqual(event["rescue"]["donors"], {"B": 5, "C": 4})
        self.assertEqual(s["balance"], {"A": 40, "B": 25, "C": 26})

    def test_duplicate_and_pause_do_not_change_existing_lease(self):
        cfg = self.cfg
        cfg["credit"]["total_credit"] = 100
        policy = credit.bind(cfg, self.case["scores"], self.case["caps"])
        book = schedule.create(200, {"A": 100, "B": 100})
        for m in "AB":
            schedule.enqueue(book, m, m, 0, 50)
        before = deepcopy(book)
        self.assertIsNone(schedule.lease(book, 0, paused=["A"], credits=policy))
        self.assertEqual(before, book)
        schedule.lease(book, 0, credits=policy)
        schedule.settle(book, "A", {"learn": 40})
        self.assertFalse(schedule.settle(book, "A", {"learn": 40}))
        with self.assertRaises(ValueError):
            schedule.lease(book, 40)
        self.assertEqual(book["credit"]["public"], 41)

    def test_all_small_two_account_states_make_progress(self):
        # All partitions (A, B, public) and demands up to total, including zero balances.
        cfg = self.cfg
        for total in range(1, 9):
            cfg["credit"]["total_credit"] = total
            for a in range(total + 1):
                for b in range(total + 1 - a):
                    for need in range(1, total + 1):
                        state = credit.create(cfg, "AB")
                        state.update(epoch=1, balance={"A": a, "B": b}, public=total - a - b)
                        ranked = [("a", "A", need), ("b", "B", need)]
                        credit.fund(state, cfg, {"A": 2, "B": 1}, ranked)
                        winner = max(state["balance"], key=state["balance"].get)
                        self.assertGreaterEqual(state["balance"][winner], need)
                        credit.reserve(state, "winner", winner, need)
                        credit.charge(state, "winner", 1, final=True)
                        credit.check(state)

    def test_release_before_rebalance_and_pinned_config(self):
        cfg = self.cfg
        policy = credit.bind(cfg, self.case["scores"], self.case["caps"])
        book = schedule.create(900000, self.case["caps"])
        schedule.enqueue(book, "a", "A", 0, 600000)
        schedule.enqueue(book, "b", "B", 0, 300000)
        schedule.lease(book, 0, credits=policy)
        schedule.settle(book, "a", {"learn": 230000})
        previous = deepcopy(book)
        changed = deepcopy(cfg)
        changed["credit"]["credit_per_ms"] = 2
        other = credit.bind(changed, self.case["scores"], self.case["caps"])
        with self.assertRaisesRegex(ValueError, "drift"):
            schedule.lease(book, 230000, credits=other)
        self.assertEqual(previous, book)

    def test_auto_retirement_needs_independent_retest(self):
        self.cfg["retirement"]["auto_retire"] = True
        pop = Population(self.cfg, self.case["scores"], {"A": [0.78, 0.8, 0.95]})
        pop.birth("C", "A")
        for i in range(5):
            pop.evaluate(i, "C", 0.7)
        self.assertEqual(pop.nodes["C"]["status"], "frozen")
        pop.evaluate("retest", "C", 0.7, retest=True)
        self.assertEqual(pop.nodes["C"]["status"], "retired")
        self.assertTrue(pop.eligible("A"))

    def test_reference_timeline_and_bounds(self):
        row = self.replay()
        self.assertEqual(row["spent_ms"], {"A": 465000, "B": 235000})
        self.assertEqual(row["credit"]["balance"], {"A": 335000, "B": 165000})
        self.assertEqual(row["wall_ms"], 700000)
        self.assertEqual(row["trace"][2]["wait_ms"], 235000)
        for field, value in [
            ("tools", "blue"),
            ("tools", "green"),
            ("total_ms", 800000),
            ("deadline_ms", 750000),
        ]:
            self.case[field] = value
            self.assertEqual(self.replay()["wall_ms"], 645000)
            self.case.pop(field)
            self.case["total_ms"] = 900000
        self.cfg["scheduler"]["slots"] = 2
        row = self.replay()
        self.assertEqual(row["wall_ms"], 410000)
        self.assertEqual(sum(row["spent_ms"].values()), 600000)

    def test_blocked_jobs_are_classified(self):
        self.case["offline_slots"] = [0]
        self.assertEqual(set(self.replay()["blocked"].values()), {"no_device"})
        self.cfg["scheduler"]["slots"] = 2
        self.case["jobs"][0]["devices"] = [0, 1]
        self.assertEqual(self.replay()["trace"][0]["slot"], 1)
        self.cfg["credit"]["total_credit"] = 1
        self.assertEqual(set(self.replay()["blocked"].values()), {"credit_capacity_exceeded"})

    def test_partial_interruption_does_not_double_charge(self):
        self.case["jobs"][0]["fail_segment"] = 2
        row = self.replay()
        self.assertEqual(row["done"]["A1"], "interrupted")
        self.assertEqual(row["spent_ms"]["A"], 600000)
        self.assertEqual(row["credit"]["held"], {})

    def test_avoid_yield_when_redistribution_would_block_handoff(self):
        self.cfg["credit"]["redistribute_below_ratio"] = 0.9
        row = self.replay()
        self.assertEqual(row["done"], {"A1": "finished", "B1": "finished"})
        self.assertEqual(row["credit"]["held"], {})
        self.assertEqual(row["wall_ms"], 645000)

    def test_join_during_slice_does_not_strand_a_reservation(self):
        self.case["caps"]["C"] = 300000
        self.case["scores"]["C"] = {"ability": 0.3, "potential": 0.6}
        self.case["jobs"].append(
            {"id": "C1", "model": "C", "arrival_ms": 1000, "limit_ms": 300000, "learn_ms": 15000}
        )
        self.case["total_ms"] = 1200000
        self.cfg["credit"]["total_credit"] = 10000000
        row = self.replay()
        self.assertEqual([s["job"] for s in row["trace"]][:2], ["A1", "A1"])
        self.assertEqual(len(row["done"]), 3)
        self.assertFalse(row["credit"]["held"])
        self.assertIn("membership", row["rounds"][1]["reasons"])

    def test_no_cyclic_wait_over_last_budget(self):
        self.cfg["scheduler"]["slots"] = 2
        self.case["total_ms"] = 600000
        row = self.replay()
        self.assertEqual(row["done"], {"A1": "finished"})
        self.assertEqual(row["blocked"], {"B1": "pool_budget"})
        self.assertEqual(row["credit"]["held"], {})

    def test_contested_slots_and_late_job(self):
        self.cfg["scheduler"]["slots"] = 2
        self.case["jobs"][1]["devices"] = [0]
        row = self.replay()
        self.assertEqual({j["job"]: j["slot"] for j in row["trace"]}, {"B1": 0, "A1": 1})
        self.case["deadline_ms"] = 700000
        self.case["jobs"][1]["arrival_ms"] = 800000
        row = self.replay()
        self.assertEqual(row["blocked"], {"B1": "deadline"})
        self.assertLessEqual(row["wall_ms"], 700000)

    def test_repeatable_concentrated_grant_and_spend(self):
        self.cfg["credit"]["total_credit"] = 900000
        self.case["scores"]["B"] = self.case["scores"]["A"]
        self.case["jobs"][1]["limit_ms"] = 600000
        self.case["caps"]["B"] = 600000
        self.case["total_ms"] = 1200000
        row = self.replay()
        self.assertEqual(row, self.replay())
        self.assertEqual(row["rounds"][0]["rescue"]["donors"], {"B": 150000})
        self.assertEqual(len(row["done"]), 2)
        self.assertFalse(row["credit"]["held"])

    def test_birth_baseline_and_retest(self):
        cfg = self.cfg
        cfg["lineage"]["max_children_per_model"] = 1
        pop = Population(cfg, self.case["scores"], {"A": [0.78, 0.8, 0.95]})
        pop.birth("C", "A")
        self.assertFalse(pop.birth("C", "A"))
        self.assertEqual(pop.nodes["C"]["baseline"], 0.8)
        self.assertEqual(pop.scores["C"], {"ability": 0.95, "potential": 0.5})
        with self.assertRaises(ValueError):
            pop.birth("D", "A")
        for i in range(5):
            pop.evaluate(i, "C", 0.7)
        self.assertFalse(pop.eligible("C"))
        self.assertFalse(pop.evaluate(4, "C", 0.7))
        with self.assertRaises(ValueError):
            pop.evaluate(4, "C", 0.6)
        pop.evaluate(5, "C", 0.8, retest=True)
        self.assertTrue(pop.eligible("C"))
        self.assertEqual(pop.nodes["A"]["children"], 1)

    def test_top_n_ties_protect_incumbent(self):
        self.cfg["lineage"]["keep_top_n"] = 2
        for ability, loser in [(0.25, "C"), (0.26, "B")]:
            pop = Population(self.cfg, self.case["scores"], {"A": [0.95] * 5, "B": [0.25] * 5})
            pop.birth("C", "B")
            for i in range(5):
                pop.evaluate(i, "C", ability)
            self.assertEqual(pop.select()["archived"], loser)
            self.assertIsNone(pop.select())

    def test_children_share_family_budget(self):
        self.cfg["credit"]["total_credit"] = 10000000
        self.case["total_ms"] = 1200000
        self.case["births"] = {"C": "A"}
        self.case["jobs"].append({"id": "C1", "model": "C", "limit_ms": 300000, "learn_ms": 20000})
        self.cfg["scheduler"]["slots"] = 3
        row = self.replay()
        self.assertEqual(row["blocked"], {"C1": "family_budget"})
        self.assertEqual(row["population"]["C"]["root"], "A")
