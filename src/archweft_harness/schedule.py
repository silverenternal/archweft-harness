"""Serializable single-device admission. All time amounts are integer milliseconds."""

from math import ceil

from .records import require

PHASES = ("startup", "learn", "probe", "retest", "compress", "failure", "cleanup")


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


def lease(book, now, paused=()):
    require(type(now) is int and now >= 0 and book["active"] is None, "busy")
    budget = book["total"] - sum(book["spent"].values())
    ready = []
    for job, item in book["queue"].items():
        k = item["lineage"]
        if k in paused or item["arrival"] > now:
            continue
        if item["limit"] > min(budget, book["caps"][k] - book["spent"][k]):
            continue
        # Charge actual service. Waiting a full branch budget offsets a full share.
        debt = (book["spent"][k] - (now - item["arrival"])) / book["caps"][k]
        ready.append((debt, item["arrival"], job))
    if not ready:
        return None
    item = book["queue"][min(ready)[-1]]
    book["active"] = dict(item, start=now, wait=now - item["arrival"])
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
        "spent_ms": dict(book["spent"]),
        "wait_p95_ms": wait,
        "phases_ms": {k: sum(r["costs"].get(k, 0) for r in rows) for k in PHASES},
        "jobs_per_busy_second": 1000 * len(rows) / total if total else None,
        "ms_per_effective": total / effective if effective else None,
        "expired": sum(r["interrupted"] and r["costs"].get("failure") == r["limit"] for r in rows)
        / len(rows)
        if rows
        else None,
    }
