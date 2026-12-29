"""Optional discovery exercise, fixed fixtures only."""

import json
import unittest
from pathlib import Path

from archweft_harness import harness, sandbox
from archweft_harness.network import broker, policy
from archweft_harness.network.practice import INTERFACES
from archweft_harness.network.provider import MockSearch
from archweft_harness.records import decode, dump


def action(session, line):
    return decode(session.handle(dump({"op": "practice", "line": line})))


class PracticeTests(unittest.TestCase):
    def test_rotation_is_reproducible_and_does_not_mutate_plan(self):
        plan = json.loads(
            (Path(__file__).resolve().parents[1] / "examples/plan.json").read_bytes()
        )
        cfg = plan["policy"]
        cfg["search"] = {"mode": "mock", "practice_seed": 3}
        fingerprint = harness.prepare(plan)["plan"]
        for ordinal in range(len(INTERFACES) * 2):
            current = policy.for_job(cfg, ordinal)
            expected = (3 + ordinal) % len(INTERFACES)
            self.assertEqual(policy.grant(current, "learn").practice_seed, expected)
            for phase in ("blind", "probe"):
                self.assertIsNone(policy.grant(current, phase))
        self.assertEqual(harness.prepare(plan)["plan"], fingerprint)
        for seed in (False, -1, "0", None, 2**31):
            cfg["search"]["practice_seed"] = seed
            with self.assertRaises(ValueError):
                harness.prepare(plan)

    def test_only_names_no_documentation_or_correction(self):
        session = broker.Broker(policy.Limits(practice_seed=0), MockSearch())
        self.assertEqual(action(session, "dir()"), {"names": ["catalog"]})
        self.assertEqual(action(session, "dir(catalog)"), {"names": ["find"]})
        for line, code in (
            ("help()", "unknown_tool"),
            ("help(catalog.find)", "unknown_tool"),
            ("dir(other)", "unknown_name"),
            ("catalog.find(", "invalid_syntax"),
            ("catalog.find()", "wrong_arguments"),
            ('catalog.find(q="Python")', "wrong_arguments"),
            ('catalog.find("Python", keywords="Python")', "wrong_arguments"),
            ('catalog.find(keywords="Python", keywords="Python")', "wrong_arguments"),
            ("catalog.find(limit=1)", "wrong_arguments"),
            ('catalog.find("Python", True)', "wrong_type"),
            ('catalog.find("Python", count=1)', "wrong_arguments"),
            ('catalog.find("Python", 1+1)', "literal_arguments_only"),
        ):
            with self.subTest(line=line):
                trial = broker.Broker(policy.Limits(practice_seed=0), MockSearch())
                self.assertEqual(action(trial, line), {"error": code})
                self.assertEqual(trial.stats["provider_calls"], 0)

    def test_only_explicit_tool_requests_are_interpreted(self):
        script = b"""import json, os, sys
request = json.load(sys.stdin)
if request["phase"] == "learn":
    from archweft_tools import web
    assert request["blind"] == ["dir()"]
    assert web.practice(request["blind"][0]) == {"names": ["catalog"]}
    print(json.dumps({"state": "dir()"}))
else:
    assert "ARCHWEFT_SEARCH_FD" not in os.environ
    print(json.dumps({"answers": ["dir()"]}))
"""
        cfg = {"search": {"mode": "mock", "practice_seed": 0}}
        calls = []

        def call(request):
            phase = request["phase"]
            payload, guard = sandbox._invoke(script, request, 10, search=policy.grant(cfg, phase))
            calls.append((phase, guard.get("search", {}).get("charged", 0)))
            return payload

        job = {
            "train": [{"prompt": "training", "target": "dir()"}],
            "dev": [{"prompt": "evaluation", "target": "dir()"}],
        }
        _, score = harness.propose({"domain": "qa"}, job, None, call)
        self.assertEqual(score["train"]["mean"], 1)
        self.assertEqual(calls, [("blind", 0), ("learn", 1), ("probe", 0), ("probe", 0)])

    def test_one_argument_search_and_empty_results(self):
        session = broker.Broker(policy.Limits(practice_seed=0), MockSearch())
        hit = action(session, 'catalog.find("Python")')
        self.assertEqual(len(hit["results"]), 1)
        self.assertEqual(action(session, 'catalog.find(keywords="Python")'), hit)
        self.assertEqual(len(action(session, 'catalog.find("Python", 2)')["results"]), 2)
        self.assertEqual(action(session, 'catalog.find("未收录的主题")'), {"results": []})

    def test_fixed_interface_not_accepted_in_exercise(self):
        session = broker.Broker(policy.Limits(practice_seed=1), MockSearch())
        fixed = dump({"op": "search", "query": "Python", "max_results": 1})
        self.assertEqual(decode(session.handle(fixed)), {"error": "invalid_request"})
        self.assertEqual(action(session, 'catalog.find("Python",1)'), {"error": "unknown_tool"})
        self.assertIn("results", action(session, 'library.lookup(count=1,term="Python")'))
        self.assertEqual(session.stats["first_success_at"], 2)
        self.assertNotIn("Python", json.dumps(session.audit()))
        regular = broker.Broker(policy.Limits(), MockSearch())
        self.assertEqual(action(regular, "dir()"), {"error": "invalid_request"})

    def test_discovery_and_attempts_share_the_same_limits(self):
        limits = policy.Limits(practice_seed=0, requests_per_job=4)
        session = broker.Broker(limits, MockSearch())
        action(session, "dir()")
        action(session, "dir(catalog)")
        self.assertEqual(
            action(session, 'catalog.find("token=synthetic",1)'), {"error": "query_denied"}
        )
        self.assertIn("results", action(session, 'catalog.find("Python",1)'))
        self.assertEqual(action(session, "dir()"), {"error": "budget_exhausted"})
        self.assertEqual(session.used, 4)
        self.assertEqual(session.stats["provider_calls"], 1)

    def test_real_offline_worker_sees_each_variant(self):
        for i, interface in enumerate(INTERFACES):
            with self.subTest(i=i):
                demo = sandbox.practice_selftest(i)
                self.assertFalse(demo["model_run"])
                self.assertEqual(demo["discovered"], interface.name)
                module, method = interface.name.split(".")
                self.assertEqual(
                    [row["expr"] for row in demo["trace"]],
                    [
                        "dir()",
                        f"dir({module})",
                        f'{interface.name}(q="Python")',
                        f'{interface.name}("Python")',
                    ],
                )
                self.assertEqual(
                    [row["reply"] for row in demo["trace"]],
                    [
                        {"names": [module]},
                        {"names": [method]},
                        {"error": "wrong_arguments"},
                        {"results": MockSearch().search("Python", 1)},
                    ],
                )
                self.assertNotIn("Python", json.dumps(demo["search"]))
                counts = demo["search"]["counts"]
                self.assertEqual(counts["observations"], 2)
                self.assertEqual(counts["first_success_at"], 2)
                self.assertEqual(counts["provider_calls"], 1)
