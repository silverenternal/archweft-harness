"""Offline scheduling examples. No Worker, device, clock, persistent pool or network."""

import json
from dataclasses import dataclass
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[1] / "config" / "timeslice.example.json"
# Synthetic durations, in ms. Every process after the first on a device needs REST.
REST, BLIND, PROBE, WRITE, SAVE, LOAD = 45000, 10000, 10000, 5000, 5000, 5000
TAIL = 2 * (REST + PROBE) + WRITE
EXTRA = REST + SAVE + LOAD


@dataclass
class Job:
    name: str
    root: str
    learn: int
    cap: int
    ready: int | None = 0
    spent: int = 0
    cuts: int = 0
    start: int | None = None
    end: int | None = None
    resumable: bool = True


def replay(jobs, total, cfg):
    """One synthetic job per model, all ready at t=0, exact duration hints.

    Pre-funded model accounts, nonbinding family caps, no redistribution.
    Root grouping changes rank only. Events are (completion, slot) ordered.
    """
    assert cfg["slots"] >= 1 and len({j.name for j in jobs}) == len(jobs)
    assert all(0 < j.learn and REST + BLIND + REST + j.learn + TAIL <= j.cap for j in jobs)
    active = {}
    # A job waiting for service should trigger at most one outstanding switch.
    handoffs = {}
    warm = set()
    trace = []
    now = 0
    while True:
        for slot in sorted(active):
            end, start, j, work = active[slot]
            if end != now:
                continue
            del active[slot]
            handoffs.pop(slot, None)
            j.spent += end - start
            j.learn -= work
            assert j.spent <= j.cap
            if j.learn:
                j.cuts += 1
                j.ready = now
            else:
                j.end = now
        # Running and yielded jobs retain their unused reservations.
        free = total - sum(
            j.spent if j.end is not None else j.cap if j.start is not None else 0 for j in jobs
        )
        assert free >= 0
        busy = {j.name for _, _, j, _ in active.values()}

        def ready(j, available, running):
            return (
                j.end is None
                and j.name not in running
                and (j.start is not None or j.cap <= available)
            )

        def rank(j, now=now):
            if now - j.ready >= cfg["max_ready_wait_ms"]:
                return (0, j.ready, j.name)
            family = [k for k in jobs if k.root == j.root]
            inflight = [now - start for _, start, k, _ in active.values() if k.root == j.root]
            group = (sum(k.spent for k in family) + sum(inflight), len(inflight))
            return (1, group if cfg["group_by_root"] else (), j.spent, j.ready, j.name)

        for slot in range(cfg["slots"]):
            if slot in active:
                continue
            eligible = [j for j in jobs if ready(j, free, busy)]
            for j in eligible:
                if j.ready is None:
                    j.ready = now
            if not eligible:
                break

            job = min(eligible, key=rank)
            if job.start is None:
                job.start = now
                free -= job.cap
            busy.add(job.name)
            assert free >= 0 and len(busy) == len(active) + 1
            active[slot] = (None, now, job, 0)
        # Only request a checkpoint for a competitor that can actually be admitted.
        for j in jobs:
            if j.end is None and j.name not in busy and not ready(j, free, busy):
                j.ready = None
        waiting = sorted(
            [j for j in jobs if ready(j, free, busy) and j.name not in handoffs.values()], key=rank
        )
        for slot in sorted(active):
            end, start, j, _ = active[slot]
            if end is not None:
                continue
            head = (REST if slot in warm else 0) + (LOAD if j.cuts else BLIND + REST)
            warm.add(slot)
            q = cfg["quantum_ms"]
            cut = (
                waiting
                and j.resumable
                and 0 < q < j.learn
                and j.cuts < cfg["max_yields_per_job"]
                and EXTRA <= cfg["max_switch_overhead_ms"]
                and j.spent + head + j.learn + TAIL + EXTRA <= j.cap
            )
            work = q if cut else j.learn
            if cut:
                handoffs[slot] = waiting.pop(0).name
            end = now + head + work + (SAVE if cut else TAIL)
            active[slot] = (end, now, j, work)
            trace.append((slot, j.name, now, end, "yield" if cut else "finish"))
        if not active:
            break
        now = min(end for end, *_ in active.values())
    return trace, now


def check():
    # Pin the reference comparison even when trying other configuration values.
    cfg = {
        "slots": 1,
        "quantum_ms": 120000,
        "max_yields_per_job": 2,
        "max_switch_overhead_ms": 60000,
        "max_ready_wait_ms": 600000,
        "group_by_root": False,
    }
    for label, slots, q, cap, budget, can_save, expected in [
        ("whole", 1, 0, 600, 900, True, (410, 645, 645)),
        ("sliced", 1, 120, 600, 900, True, (180, 415, 700)),
        ("two cards", 2, 120, 600, 900, True, (0, 190, 410)),
        ("tight cap", 1, 120, 460, 900, True, (410, 645, 645)),
        ("cannot save", 1, 120, 600, 900, False, (410, 645, 645)),
        ("tight pool", 1, 120, 600, 800, True, (410, 645, 645)),
    ]:
        jobs = [
            Job("A", "a", 240000, cap * 1000, resumable=can_save),
            Job("B", "b", 20000, 300000),
        ]
        trace, wall = replay(jobs, budget * 1000, dict(cfg, slots=slots, quantum_ms=q * 1000))
        b = jobs[1]
        assert (b.start, b.end, wall) == tuple(t * 1000 for t in expected)
        assert sum(x.spent for x in jobs) == sum(t[3] - t[2] for t in trace)
        print(label, expected, trace)
    family = [Job(name, root, 20000, 300000) for name, root in zip("ABC", "aab", strict=True)]
    trace, _ = replay(family, 900000, dict(cfg, slots=2, group_by_root=True))
    assert [x[1] for x in trace[:2]] == ["A", "C"]
    print("grouped", trace)
    jobs = [
        Job("A", "a", 240000, 600000),
        Job("B", "b", 240000, 600000),
        Job("C", "c", 20000, 300000),
    ]
    trace, _ = replay(jobs, 1500000, dict(cfg, slots=2))
    assert sum(t[-1] == "yield" for t in trace) == 1
    assert jobs[2].start == 180000
    # Overdue B and C tie by arrival, then ID, even though C's family has run less.
    for wait, order in [(600000, "ACB"), (100000, "ABC")]:
        jobs = [Job(name, root, 20000, 300000) for name, root in zip("ABC", "aab", strict=True)]
        trace, _ = replay(jobs, 900000, dict(cfg, max_ready_wait_ms=wait, group_by_root=True))
        assert "".join(x[1] for x in trace) == order


if __name__ == "__main__":
    check()
    params = json.loads(CONFIG.read_text(encoding="utf-8"))
    demo = [Job("A", "a", 240000, 600000), Job("B", "b", 20000, 300000)]
    print("configured (ms)", replay(demo, 900000, params))
