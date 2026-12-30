"""Integer credit admission shared by the durable single-slot host and event replay."""

import tomllib
from dataclasses import dataclass
from fractions import Fraction

from . import allocation
from .records import MIB, dump, input_bytes, require, sha


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def unit(value):
    return type(value) in (int, float) and 0 <= value <= 1


def validate(cfg):
    sections = {
        "credit": "total_credit credit_per_ms reclaim_ratio redistribute_below_ratio",
        "allocation": "ability_weight potential_weight minimum_weight maximum_weight",
        "lineage": "max_children_per_model keep_top_n ranking_evaluations initial_potential",
        "retirement": "minimum_evaluations baseline_source baseline_statistic parent_evaluations consecutive_below_baseline auto_retire",
        "scheduler": "slots quantum_ms max_yields_per_job max_switch_overhead_ms max_ready_wait_ms group_by_root",
    }
    require(
        type(cfg) is dict
        and cfg.keys() == set(sections) | {"version"}
        and type(cfg["version"]) is int
        and cfg["version"] == 1,
        "policy version or sections",
    )
    for name, keys in sections.items():
        require(
            type(cfg[name]) is dict and cfg[name].keys() == set(keys.split()), name + " fields"
        )
    c, l, r, s = (cfg[k] for k in ("credit", "lineage", "retirement", "scheduler"))
    require(
        integer(c["total_credit"], 1)
        and integer(c["credit_per_ms"], 1)
        and unit(c["reclaim_ratio"])
        and unit(c["redistribute_below_ratio"])
        and 0 < c["redistribute_below_ratio"] < 1,
        "credit parameters",
    )
    weights(cfg, {})
    require(
        integer(l["max_children_per_model"])
        and integer(l["keep_top_n"], 1)
        and unit(l["initial_potential"]),
        "lineage parameters",
    )
    require(
        r["baseline_source"] == "parent_ability_at_birth"
        and r["baseline_statistic"] == "median"
        and type(r["auto_retire"]) is bool
        and integer(r["minimum_evaluations"], 1)
        and integer(r["consecutive_below_baseline"], 1)
        and r["consecutive_below_baseline"] <= r["minimum_evaluations"]
        and all(
            integer(x, 1) and x % 2 for x in (l["ranking_evaluations"], r["parent_evaluations"])
        )
        and l["ranking_evaluations"] <= r["minimum_evaluations"],
        "evaluation windows",
    )
    require(
        type(s["group_by_root"]) is bool
        and integer(s["slots"], 1)
        and s["slots"] <= 64
        and all(
            integer(s[k])
            for k in (
                "quantum_ms",
                "max_yields_per_job",
                "max_switch_overhead_ms",
                "max_ready_wait_ms",
            )
        ),
        "scheduler parameters",
    )
    return cfg


def load(path):
    return validate(tomllib.loads(input_bytes(path, MIB).decode()))


def weights(cfg, scores):
    require(type(scores) is dict and all(type(m) is str and m for m in scores), "scores")
    parsed = allocation.parse({"allocation": cfg["allocation"], "scores": scores}, scores)
    return {key: round(Fraction(str(value)) * 1_000_000) for key, value in parsed.weights.items()}


@dataclass(frozen=True)
class Policy:
    config: dict
    units: dict
    digest: str
    scores_digest: str


def bind(cfg, scores, caps):
    validate(cfg)
    require(type(scores) is dict and scores.keys() == caps.keys(), "scores must match caps")
    require(len(scores) <= cfg["lineage"]["keep_top_n"], "too many roots")
    return Policy(cfg, weights(cfg, scores), sha(dump(cfg)), sha(dump(scores)))


def create(cfg, models):
    c = cfg["credit"]
    return {
        "total": c["total_credit"],
        "rate": c["credit_per_ms"],
        "public": c["total_credit"],
        "balance": dict.fromkeys(models, 0),
        "held": {},
        "epoch": 0,
        "rescues": 0,
        "policy_sha256": sha(dump(cfg)),
    }


def check(state):
    require(integer(state["total"], 1) and integer(state["rate"], 1), "invalid issuance")
    amounts = [state["public"], *state["balance"].values()]
    for row in state["held"].values():
        require(
            row["model"] in state["balance"] and integer(row["left_ms"], 1), "invalid reservation"
        )
        amounts.append(row["left_ms"] * state["rate"])
    require(
        all(integer(x) for x in amounts) and sum(amounts) == state["total"], "credit conservation"
    )


def low(state, cfg, models, *, projected_ms=0):
    upper = sum(state["balance"][m] for m in models)
    upper += sum(row["left_ms"] * state["rate"] for row in state["held"].values())
    return upper - projected_ms * state["rate"] <= state["total"] * Fraction(
        str(cfg["credit"]["redistribute_below_ratio"])
    )


def _concentrate(state, model, need):
    balances = state["balance"]
    gap = need - balances[model]
    pool = min(gap, state["public"])
    gap -= pool
    donors = {m: b for m, b in balances.items() if m != model and b}
    total = sum(donors.values())
    require(gap <= total, "insufficient transferable credit")
    debits = {}
    if gap:
        parts = {m: divmod(gap * b, total) for m, b in donors.items()}
        extra = gap - sum(q for q, _ in parts.values())
        order = sorted(parts, key=lambda m: (-parts[m][1], m))
        for index, m in enumerate(order):
            debits[m] = parts[m][0] + int(index < extra)
            balances[m] -= debits[m]
    state["public"] -= pool
    balances[model] = need
    state["rescues"] += 1
    return {"beneficiary": model, "pool": pool, "donors": debits}


def fund(state, cfg, units, ranked, *, membership=False):
    """One quiescent boundary. ranked contains (job, model, max_ms) before credit filtering."""
    check(state)
    require(
        not state["held"] and state["policy_sha256"] == sha(dump(cfg)),
        "credit policy or lease drift",
    )
    balances = state["balance"]
    rate = state["rate"]
    require(
        ranked
        and all(
            m in units and integer(ms, 1) and ms * rate <= state["total"] for _, m, ms in ranked
        )
        and units.keys() <= balances.keys()
        and all(integer(w, 1) for w in units.values()),
        "ineligible credit request",
    )

    def affordable():
        return any(balances[m] >= ms * rate for _, m, ms in ranked)

    reasons = []
    if not state["epoch"]:
        reasons.append("initial")
    else:
        if membership:
            reasons.append("membership")
        if low(state, cfg, units):
            reasons.append("low")
        if not affordable():
            reasons.append("fragmented")
    if not reasons:
        return None
    ratio = Fraction(str(cfg["credit"]["reclaim_ratio"]))
    for model, b in balances.items():
        returned = int(b * ratio) if model in units else b
        balances[model] -= returned
        state["public"] += returned
    pool = state["public"]
    total = sum(units.values())
    for m, w in units.items():
        delta = pool * w // total
        balances[m] += delta
        state["public"] -= delta
    state["epoch"] += 1
    event = {
        "epoch": state["epoch"],
        "reasons": reasons,
        "units": units,
        "pool_before_grants": pool,
    }
    if not affordable():
        job, m, ms = ranked[0]
        event["rescue"] = {"job": job, **_concentrate(state, m, ms * rate)}
    check(state)
    return event


def reserve(state, job, model, limit_ms):
    check(state)
    require(
        integer(limit_ms, 1)
        and job not in state["held"]
        and all(row["model"] != model for row in state["held"].values()),
        "duplicate or invalid lease",
    )
    debit = limit_ms * state["rate"]
    require(state["balance"][model] >= debit, "insufficient credit")
    state["balance"][model] -= debit
    state["held"][job] = {"model": model, "left_ms": limit_ms}
    check(state)


def charge(state, job, elapsed, *, final):
    check(state)
    row = state["held"].get(job)
    require(
        row is not None
        and integer(elapsed, 1)
        and elapsed <= row["left_ms"]
        and (final or elapsed < row["left_ms"]),
        "credit overrun or missing lease",
    )
    row["left_ms"] -= elapsed
    state["public"] += elapsed * state["rate"]
    if final:
        state["balance"][row["model"]] += row["left_ms"] * state["rate"]
        del state["held"][job]
    check(state)
