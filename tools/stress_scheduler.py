"""Reproducible, offline liveness and accounting checks for the scheduler."""

import argparse
import json
import random
from collections import Counter
from copy import deepcopy
from pathlib import Path

from archweft_harness import harness
from archweft_harness.credit import bind, load
from archweft_harness.records import get
from archweft_harness.replay import Replay

ROOT = Path(__file__).resolve().parents[1]


def generate(cfg, rng):
    policy = deepcopy(cfg)
    slots = rng.randint(1, 4)
    policy["scheduler"].update(
        slots=slots,
        quantum_ms=rng.choice([0, 10, 30, 80]),
        max_yields_per_job=rng.randint(0, 4),
        max_ready_wait_ms=rng.choice([10, 150, 5000]),
        group_by_root=rng.choice([False, True]),
        max_switch_overhead_ms=rng.choice([0, 30]),
    )
    policy["credit"].update(
        total_credit=rng.randint(1, 2400),
        credit_per_ms=rng.randint(1, 3),
        reclaim_ratio=rng.choice([0, 0.5, 1]),
        redistribute_below_ratio=rng.choice([0.1, 0.2, 0.6]),
    )
    models = [str(n) for n in range(rng.randint(1, 8))]
    jobs = []
    for n in range(rng.randint(1, 16)):
        j = {
            "id": str(n),
            "model": rng.choice(models),
            "limit_ms": rng.randint(60, 300),
            "learn_ms": rng.randint(1, 160),
            "arrival_ms": rng.choice([0, 0, 0, 25, 200, 550]),
            "resumable": rng.random() < 0.85,
            "fail_segment": rng.choice([0, 0, 0, 0, 0, 1, 2]),
            "devices": [i for i in range(slots) if rng.random() < 0.85],
        }
        jobs.append(j)
    return policy, {
        "total_ms": rng.randint(50, 2500),
        "caps": {m: rng.randint(80, 1200) for m in models},
        "scores": {m: {"ability": rng.random(), "potential": rng.random()} for m in models},
        "deadline_ms": rng.choice([None, None, 500]),
        "tools": rng.choice(["off"] * 8 + ["green", "blue"]),
        "costs": {"rest": 5, "blind": 2, "probe": 3, "write": 1, "save": 3, "load": 4},
        "offline_slots": [i for i in range(slots) if rng.random() < 0.05],
        "jobs": jobs,
    }


def verify(cfg, case, result):
    jobs = {j["id"]: j for j in case["jobs"]}
    done = result["done"]
    blocked = result["blocked"]
    assert set(jobs) == done.keys() | blocked.keys() and done.keys().isdisjoint(blocked)
    assert set(blocked.values()) <= {
        "family_budget",
        "pool_budget",
        "credit_capacity_exceeded",
        "no_device",
        "deadline",
        "job_budget",
    }
    state = result["credit"]
    assert not state["held"] and state["public"] + sum(state["balance"].values()) == state["total"]
    assert min(state["public"], *state["balance"].values()) >= 0
    charges = Counter()
    last = {}
    executions = Counter()
    seen = set()
    for e in result["trace"]:
        j = jobs[e["job"]]
        assert e["slot"] in j["devices"] and e["slot"] not in case["offline_slots"]
        assert e["start_ms"] >= j["arrival_ms"] and e["end_ms"] > e["start_ms"]
        assert case["deadline_ms"] is None or e["end_ms"] <= case["deadline_ms"]
        for key in (("slot", e["slot"]), ("model", e["model"])):
            assert e["start_ms"] >= last.get(key, 0)
            last[key] = e["end_ms"]
        assert e["job"] not in seen
        if e["result"] != "yield":
            seen.add(e["job"])
        else:
            assert case["tools"] == "off" and j["resumable"]
        executions[e["job"]] += 1
        charges[e["job"]] += e["end_ms"] - e["start_ms"]
    assert (
        seen == done.keys()
        and sum(charges.values()) == sum(result["spent_ms"].values()) <= case["total_ms"]
    )
    for m, used in result["spent_ms"].items():
        assert used == sum(d for k, d in charges.items() if jobs[k]["model"] == m)
        assert used <= case["caps"][m]
    for k, d in charges.items():
        assert executions[k] <= 1 + cfg["scheduler"]["max_yields_per_job"]
        assert d <= jobs[k]["limit_ms"]
        if done[k] == "interrupted":
            assert d == jobs[k]["limit_ms"]
    # Independent terminal check. Even fragmented balances must never strand a feasible job.
    costs = case["costs"]
    for k in blocked:
        j = jobs[k]
        limit = j["limit_ms"]
        m = j["model"]
        if (
            sum(charges.values()) + limit > case["total_ms"]
            or result["spent_ms"][m] + limit > case["caps"][m]
            or limit * state["rate"] > state["total"]
            or (
                case["deadline_ms"] is not None
                and max(result["wall_ms"], j["arrival_ms"]) + limit > case["deadline_ms"]
            )
        ):
            continue
        for i in set(j["devices"]) - set(case["offline_slots"]):
            cost = j["learn_ms"] + costs["blind"] + 2 * costs["probe"] + costs["write"]
            assert cost + (3 + int(("slot", i) in last)) * costs["rest"] > limit, (
                "feasible job left behind"
            )


def sweep(cfg):
    """Vary issuance only, keeping work, caps and scores fixed."""
    scores = get(ROOT / "examples/credit-scores.json")
    plan = get(ROOT / "examples/allocation-plan.json")
    base = {job["lineage"]: job for job in plan["jobs"]}
    plan["jobs"] = [{**base[m], "id": f"{m}{i:03d}"} for m in scores for i in range(100)]
    caps = dict.fromkeys(scores, 24_000_000)
    plan["policy"].update(caps=caps, total_ms=14_400_000)
    for total in (240000, 720000, 1200000, 2400000, 10000000, 100000000):
        cfg["credit"]["total_credit"] = total
        result = harness.simulate(plan, credits=bind(cfg, scores, caps), steps=100)
        state = result["credit"]
        assert len(result["order"]) == 60 and not state["held"]
        print(
            json.dumps(
                {
                    "total": total,
                    "jobs": Counter(job[0] for job in result["order"]),
                    "epochs": state["epoch"],
                    "rescues": state["rescues"],
                }
            )
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--runs", type=int, default=10000)
    parser.add_argument(
        "--sweep", action="store_true", help="compare issuance for two fixed lineages"
    )
    args = parser.parse_args()
    if not __debug__ or args.runs < 1:
        parser.error("require assertions and a positive run count")
    cfg = load(ROOT / "config/harness.toml")
    if args.sweep:
        sweep(cfg)
        return
    rng = random.Random(args.seed)
    totals, blocked = Counter(), Counter()
    for index in range(args.runs):
        policy, case = generate(cfg, rng)
        try:
            result = Replay(policy, case).run()
            verify(policy, case, result)
        except (AssertionError, RuntimeError, ValueError):
            print(json.dumps({"seed": args.seed, "index": index, "policy": policy, "case": case}))
            raise
        totals.update(result["done"].values())
        totals["yields"] += sum(t["result"] == "yield" for t in result["trace"])
        totals["rescues"] += result["credit"]["rescues"]
        blocked.update(result["blocked"].values())
    print(
        json.dumps(
            {"seed": args.seed, "runs": args.runs, "totals": totals, "blocked": blocked},
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
