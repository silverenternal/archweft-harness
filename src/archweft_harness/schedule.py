"""Serializable single-device admission. All time amounts are integer milliseconds."""

import time
from copy import deepcopy
from fractions import Fraction
from math import ceil

from . import credit
from .allocation import Allocation, virtual_ns
from .records import require

CALL_PHASES = ("blind", "learn", "probe", "candidate_probe")
PHASES = ("startup", "cooldown", *CALL_PHASES, "host", "compress", "failure", "retest", "cleanup")
NS_PER_MS = 1_000_000


def milliseconds(ns):
    return (ns + NS_PER_MS - 1) // NS_PER_MS


class JobClock:
    """One monotonic deadline for all calls, cooldowns and state publication work."""

    def __init__(self, limit_ms):
        self.start = time.monotonic_ns()
        self.deadline = self.start + limit_ms * NS_PER_MS
        self.costs = {}
        self.elapsed = 0

    def remaining(self, reserve_ms):
        left = self.deadline - time.monotonic_ns() - reserve_ms * NS_PER_MS
        require(left > 0, "job expired")
        return left / 1_000_000_000

    def mark(self, phase, *, minimum_ms=0):
        # Round cumulative time, never each interval: the sum must match the charge.
        now = time.monotonic_ns()
        require(now <= self.deadline, "job expired")
        elapsed = max(minimum_ms, milliseconds(now - self.start))
        self.costs[phase] = self.costs.get(phase, 0) + elapsed - self.elapsed
        self.elapsed = elapsed


def create(total, caps):
    require(caps and all(type(x) is int and x > 0 for x in [total, *caps.values()]), "budget")
    return {
        "total": total,
        "caps": dict(caps),
        "spent": dict.fromkeys(caps, 0),
        "queue": {},
        "active": None,
        "done": {},
    }


def enqueue(book, job, lineage, arrival, limit):
    require(lineage in book["caps"] and isinstance(job, str) and job, "unknown branch")
    require(type(arrival) is int and arrival >= 0 and type(limit) is int and limit > 0, "job")
    task = {"job": job, "lineage": lineage, "arrival": arrival, "limit": limit}
    prior = book["done"].get(job) or book["queue"].get(job)
    if prior:
        require(all(prior[k] == v for k, v in task.items()), "id collision")
        return False
    book["queue"][job] = task
    return True


def _credit_lease(book, now, paused, policy):
    state = (
        deepcopy(book.get("credit"))
        if "credit" in book
        else credit.create(policy.config, book["caps"])
    )
    require(
        policy.digest == state["policy_sha256"] and policy.units.keys() == book["caps"].keys(),
        "credit policy drift",
    )
    budget = book["total"] - sum(book["spent"].values())
    candidates = []
    for item in book["queue"].values():
        m = item["lineage"]
        if item["arrival"] <= now and item["limit"] <= min(
            budget, book["caps"][m] - book["spent"][m]
        ):
            candidates.append(item)
    if not candidates:
        return None
    candidates = [j for j in candidates if j["limit"] * state["rate"] <= state["total"]]
    require(candidates, "credit_capacity_exceeded")
    candidates.sort(key=lambda j: (book["spent"][j["lineage"]], j["arrival"], j["job"]))
    if all(j["lineage"] in paused for j in candidates):
        return None
    ranked = [(j["job"], j["lineage"], j["limit"]) for j in candidates]
    # Paused accounts participate in the affordability check, never win a rescue.
    ranked.sort(key=lambda row: row[1] in paused)
    units = {m: policy.units[m] for _, m, _ in ranked}
    event = credit.fund(state, policy.config, units, ranked)
    if event:
        state["scores_sha256"] = policy.scores_digest
    for job, m, limit in ranked:
        if m in paused or state["balance"][m] < limit * state["rate"]:
            continue
        credit.reserve(state, job, m, limit)
        item = book["queue"][job]
        active = dict(
            item,
            start=now,
            wait=now - item["arrival"],
            credit_epoch=state["epoch"],
            scores_sha256=state["scores_sha256"],
        )
        if event:
            active["distribution"] = event
        book.update(credit=state, active=active)
        return active.copy()
    return None


def lease(book, now, paused=(), *, allocation: Allocation | None = None, credits=None):
    require(type(now) is int and now >= 0 and book["active"] is None, "busy")
    paused = set(paused)
    require(paused <= book["caps"].keys(), "unknown paused lineage")
    require(credits is None or allocation is None, "choose one allocation mode")
    if book["done"] or "credit" in book:
        require((credits is not None) == ("credit" in book), "credit mode changed, use a new pool")
    if credits is not None:
        return _credit_lease(book, now, paused, credits)
    weighted = allocation is not None
    if book["done"]:
        require(weighted == ("virtual_ns" in book), "allocation mode changed, use a new pool")
    if weighted:
        require(allocation.weights.keys() == book["caps"].keys(), "allocation lineage mismatch")
    virtual = book.get("virtual_ns")
    if weighted and virtual is not None:
        require(virtual.keys() == book["caps"].keys(), "incomplete virtual time ledger")
    budget = book["total"] - sum(book["spent"].values())
    ready = []
    for job, item in book["queue"].items():
        k = item["lineage"]
        if k in paused or item["arrival"] > now:
            continue
        if item["limit"] > min(budget, book["caps"][k] - book["spent"][k]):
            continue
        # In weighted mode caps only constrain admission. Do not apply them twice.
        if weighted:
            share = virtual[k] if virtual is not None else 0
        else:
            share = Fraction(book["spent"][k], book["caps"][k])
        ready.append((share, item["arrival"], job))
    if not ready:
        return None
    item = book["queue"][min(ready)[-1]]
    book["active"] = dict(item, start=now, wait=now - item["arrival"])
    if weighted:
        if "virtual_ns" not in book:
            book["virtual_ns"] = dict.fromkeys(book["caps"], 0)
        book["active"].update(
            weight=allocation.weights[item["lineage"]], allocation_sha256=allocation.digest
        )
    return book["active"].copy()


def settle(book, job, costs, *, effective=False, interrupted=False):
    require(
        set(costs) <= set(PHASES) and all(type(v) is int and v >= 0 for v in costs.values()),
        "charge",
    )
    if job in book["done"]:
        old = book["done"][job]
        require(
            (old["costs"], old["effective"], old["interrupted"])
            == (costs, effective, interrupted),
            "conflicting settlement",
        )
        return False
    task = book["active"]
    require(task and task["job"] == job and not (interrupted and effective), "lease")
    elapsed = sum(costs.values())
    require(0 < elapsed <= task["limit"], "overrun")
    if "credit" in book:
        state = book["credit"]
        require(
            state["held"] == {job: {"model": task["lineage"], "left_ms": task["limit"]}},
            "lease drift",
        )
        credit.charge(state, job, elapsed, final=True)
    if "virtual_ns" in book:
        book["virtual_ns"][task["lineage"]] += virtual_ns(elapsed, task["weight"])
    book["spent"][task["lineage"]] += elapsed
    book["done"][job] = dict(task, costs=dict(costs), effective=effective, interrupted=interrupted)
    book["active"] = None
    del book["queue"][job]
    return True


def report(book):
    rows = list(book["done"].values())
    total = sum(book["spent"].values())
    effective = sum(int(r["effective"]) for r in rows)
    wait = {}
    for key in book["caps"]:
        values = sorted(r["wait"] for r in rows if r["lineage"] == key)
        wait[key] = values[ceil(0.95 * len(values)) - 1] if values else None
    return {
        "jobs": len(rows),
        **({"credit": book["credit"]} if "credit" in book else {}),
        "spent_ms": dict(book["spent"]),
        **({"virtual_ns": dict(book["virtual_ns"])} if "virtual_ns" in book else {}),
        "wait_p95_ms": wait,
        "phases_ms": {k: sum(r["costs"].get(k, 0) for r in rows) for k in PHASES},
        "jobs_per_busy_second": 1000 * len(rows) / total if total else None,
        "ms_per_effective": total / effective if effective else None,
        "expired": sum(r["interrupted"] and r["costs"].get("failure") == r["limit"] for r in rows)
        / len(rows)
        if rows
        else None,
    }
