"""One domain, one immutable queue, four isolated calls per proposal."""

import os
import time

from . import browser, sandbox, schedule, storage
from .network import policy as search_policy
from .records import CAP, commit, dump, preflight, read, require, sha, usage, valid_target, writer


def score(domain, rows, answers):
    require(type(answers) is list and len(answers) == len(rows) > 0, "denominator")
    total = 0
    prefixes = [0] * 16 if domain == "code" else []
    for row, answer in zip(rows, answers, strict=True):
        gold = row["target"]
        require(valid_target(domain, answer), "answer format")
        if domain == "tensor":
            total += 1 / (1 + abs(answer - gold))
        elif domain == "qa":
            total += answer.strip().casefold() == gold.strip().casefold()
        else:
            total += answer == gold
            for i, (a, b) in enumerate(zip(answer.encode(), gold.encode(), strict=True)):
                if a != b:
                    break
                prefixes[i] += 1
    return {"n": len(rows), "sum": total, "mean": total / len(rows), "prefix_hits": prefixes}


def prepare(plan):
    require(
        set(plan) == {"domain", "policy", "jobs", "initial"}
        and plan["domain"] in ("code", "qa", "tensor"),
        "plan",
    )
    p = plan["policy"]
    limits = {"quota_mib": 32, "reserve_mib": 16384, "keep": 2, "rest_s": 45, "total_ms": 1}
    require(
        set(p) - {"search", "browser"} == set(limits) | {"caps", "pci", "render", "worker_sha256"}
        and all(type(p[k]) is int and p[k] >= v for k, v in limits.items()),
        "policy",
    )
    search_policy.parse(p)
    browser.parse(p)
    require(isinstance(plan["jobs"], list) and plan["jobs"], "queue")
    book = schedule.create(p["total_ms"], p["caps"])
    seen = {}
    for j in plan["jobs"]:
        require(
            set(j) == {"id", "lineage", "limit_ms", "train", "dev"}
            and 4 * p["rest_s"] * 1000 < j["limit_ms"] <= 600000,
            "job limits",
        )
        require(schedule.enqueue(book, j["id"], j["lineage"], 0, j["limit_ms"]), "duplicate job")
        for split in ("train", "dev"):
            rows = j[split]
            require(type(rows) is list and rows, "empty split")
            for row in rows:
                require(
                    set(row) == {"family", "prompt", "target"}
                    and all(type(row[k]) is str and row[k].strip() for k in ("family", "prompt"))
                    and valid_target(plan["domain"], row["target"]),
                    "case",
                )
                for k in ("family", "prompt"):
                    key = (k, row[k].strip())
                    require(seen.setdefault(key, split) == split, "cross-split reuse")
    require(len(dump(plan["initial"])) <= CAP, "initial cap")
    return {"schema": 1, "plan": sha(dump(plan)), "book": book, "history": {}, "receipts": {}}


def propose(plan, job, state, call):
    domain = plan["domain"]
    train = job["train"]
    dev = job["dev"]

    def invoke(phase, current, rows, **kw):
        req = dict(
            phase=phase, domain=domain, state=current, prompts=[r["prompt"] for r in rows], **kw
        )
        out = call(req)
        require(
            isinstance(out, dict) and set(out) == ({"state"} if phase == "learn" else {"answers"}),
            "fields",
        )
        dump(out)
        return out

    blind = invoke("blind", state, train)["answers"]
    train_score = score(domain, train, blind)
    candidate = invoke("learn", state, train, blind=blind, targets=[r["target"] for r in train])[
        "state"
    ]
    require(len(dump(candidate)) <= CAP, "candidate cap")

    def evaluate(current):
        return score(domain, dev, invoke("probe", current, dev)["answers"])

    parent = evaluate(state)
    child = evaluate(candidate)
    take = child["mean"] > parent["mean"]
    return candidate if take else state, {
        "train": train_score,
        "parent": parent,
        "child": child,
        "accepted": take,
        "blind_digest": sha(dump(blind)),
        "before": sha(dump(state)),
        "proposal": sha(dump(candidate)),
    }


def status(root):
    data = read(root / "book.json")
    for history in data["history"].values():
        for m in history:
            storage.load(root, m)
    return {
        "plan": data["plan"],
        "active": data["book"]["active"],
        "queued": len(data["book"]["queue"]),
        "disk_bytes": usage(root),
        **({"search_mode": data["search_mode"]} if "search_mode" in data else {}),
        **({"browser_runtime": data["browser_runtime"]} if "browser_runtime" in data else {}),
        "report": schedule.report(data["book"]),
    }


def recover(root, plan):
    with writer(root):
        path = root / "book.json"
        data = read(path)
        require(data["plan"] == sha(dump(plan)), "plan drift")
        status(root)
        book = data["book"]
        active = book["active"]
        require(active is not None, "no interrupted lease")
        schedule.settle(book, active["job"], {"failure": active["limit"]}, interrupted=True)
        commit(root, path, data, plan["policy"])
        return status(root)


def simulate(plan, *, allocation=None, paused=(), steps=20, credits=None):
    """Replay a fresh queue at full job cost without starting a Worker or writing a pool."""
    require(type(steps) is int and 1 <= steps <= 100, "simulate steps must be 1..100")
    book = prepare(plan)["book"]
    order = []
    for _ in range(steps):
        active = schedule.lease(
            book, sum(book["spent"].values()), paused, allocation=allocation, credits=credits
        )
        if active is None:
            break
        order.append(active["job"])
        schedule.settle(book, active["job"], {"host": active["limit"]})
    return {
        "model_run": False,
        "assumed_cost": "limit_ms",
        **({"credit": book["credit"]} if "credit" in book else {}),
        "order": order,
        "spent_ms": book["spent"],
        "queued": len(book["queue"]),
        **({"weights": allocation.weights} if allocation else {}),
    }


def step(root, plan, script, *, paused=(), allocation=None, credits=None):
    started = time.monotonic_ns()
    fresh = prepare(plan)
    if credits is not None:
        require(credits.config["scheduler"]["slots"] == 1, "multi-slot is replay only")
        fresh["schema"] = 2
    cfg = plan["policy"]
    require(sha(script) == cfg["worker_sha256"], "worker drift")
    with writer(root):
        path = root / "book.json"
        require(path.exists() or not any(root.iterdir()), "new pool must be empty")
        data = read(path) if path.exists() else fresh
        require(data["plan"] == fresh["plan"] and data["schema"] == fresh["schema"], "plan drift")
        book = data["book"]
        require(book["active"] is None, "recover interrupted job first")
        if path.exists():
            status(root)
        active = schedule.lease(
            book, sum(book["spent"].values()), paused, allocation=allocation, credits=credits
        )
        if active is None:
            return {"admitted": False, "queued": len(book["queue"])}
        branch = active["lineage"]
        history = data["history"].setdefault(branch, [])
        state = storage.load(root, history[-1]) if history else plan["initial"]
        job = next(j for j in plan["jobs"] if j["id"] == active["job"])
        cfg = search_policy.for_job(cfg, len(book["done"]))
        # Simultaneous space for old book, lease, replacement and new state.
        preflight(root, 3 * CAP + 1024**2, cfg)
        require(len(dump(data)) < CAP - 65536, "book full")
        # The lease is still private until commit. Failed isolation never charges a job.
        runtime_id = sandbox.preflight(script, cfg)
        if path.exists():
            require(data.get("runtime_sha256") == runtime_id, "pool runtime drift or unpinned")
        data["runtime_sha256"] = runtime_id
        if "search" in cfg:
            data["search_mode"] = cfg["search"]["mode"]
        if "browser" in cfg:
            browser_id = os.environ[browser.RUNTIME + "_SHA256"]
            if path.exists():
                require(data.get("browser_runtime") == browser_id, "browser runtime drift")
            data["browser_runtime"] = browser_id
        commit(root, path, data, cfg)
        clock = schedule.JobClock(active["limit"])
        rest_ms = cfg["rest_s"] * 1000
        guards = []
        tool_audit = {}

        def call(req):
            # The last two calls both use "probe" on the Worker wire.
            index = len(guards)
            phase = schedule.CALL_PHASES[index]
            future_rest = (len(schedule.CALL_PHASES) - index - 1) * rest_ms
            clock.mark("host" if guards else "startup")
            if guards or book["done"]:
                clock.remaining(rest_ms + future_rest)
                time.sleep(cfg["rest_s"])
                clock.mark("cooldown")
            left = clock.remaining(future_rest)
            payload, guard = sandbox.run(script, req, left, cfg)
            clock.mark(phase)
            if req["phase"] == "learn" and "search" in cfg:
                audit = guard["guard"]["search"]
                require(audit.get("mode") == "mock", "missing mock search evidence")
                tool_audit["search"] = audit
            if req["phase"] == "learn" and "browser" in cfg:
                audit = guard["guard"]["browser"]
                require(
                    audit.get("mode") == cfg["browser"]["mode"]
                    and audit.get("runtime_sha256") == browser_id,
                    "browser evidence mismatch",
                )
                tool_audit["browser"] = audit
            guards.append(guard)
            return payload

        # After any exception the durable active lease blocks reuse. Recovery charges the cap.
        new, receipt = propose(plan, job, state, call)
        clock.mark("host")
        clock.remaining(0)
        manifest = storage.save(root, new, cfg)
        clock.mark("compress", minimum_ms=1)
        costs = clock.costs
        elapsed = sum(costs.values())
        history.append(manifest)
        del history[: -cfg["keep"]]
        data["receipts"][job["id"]] = dict(receipt, device=guards, after=manifest["digest"])
        schedule.settle(book, job["id"], costs, effective=receipt["accepted"])
        commit(root, path, data, cfg)
        cleanup = time.monotonic_ns()
        storage.collect(root, [m for seq in data["history"].values() for m in seq])
        finished = time.monotonic_ns()
        wall = max(1, schedule.milliseconds(finished - started))
        summary = {
            "admitted": True,
            "job": job["id"],
            "score": receipt,
            "charged_ms": elapsed,
            "phases_ms": costs,
            "wall_ms": wall,
            "uncharged_ms": wall - elapsed,
            "cleanup_ms": schedule.milliseconds(finished - cleanup),
        }
        summary.update(tool_audit)
        if credits is not None:
            summary.update(credit=book["credit"], credit_epoch=active["credit_epoch"])
        if allocation is not None:
            summary.update(
                lineage=branch, weight=active["weight"], allocation_sha256=allocation.digest
            )
        return summary
