"""Discrete-event GPU scheduling. No device, process, browser or real clock is used."""

from dataclasses import dataclass, field

from . import credit
from .population import Population
from .records import require


@dataclass
class Job:
    id: str
    model: str
    limit_ms: int
    learn_ms: int
    arrival_ms: int = 0
    resumable: bool = True
    devices: list | None = None
    fail_segment: int = 0
    evaluation: dict | None = None
    cuts: int = field(init=False, default=0)
    slot: int | None = field(init=False, default=None)
    ready: int | None = field(init=False, default=None)


@dataclass
class Slice:
    job: Job
    start: int
    end: int
    work: int
    result: str
    handoff: str | None


def _name(value):
    return type(value) is str and bool(value.strip())


class Replay:
    def __init__(self, cfg, case):
        self.cfg = credit.validate(cfg)
        self.s = cfg["scheduler"]
        required = {"scores", "caps", "total_ms", "jobs"}
        require(
            type(case) is dict
            and required
            <= case.keys()
            <= required
            | {"histories", "births", "deadline_ms", "tools", "costs", "offline_slots"},
            "scenario fields",
        )
        caps = case["caps"]
        require(
            type(caps) is dict
            and type(case["scores"]) is dict
            and caps.keys() == case["scores"].keys()
            and all(_name(k) and credit.integer(v, 1) for k, v in caps.items())
            and credit.integer(case["total_ms"], 1),
            "family or pool budget",
        )
        self.caps = caps
        self.total = case["total_ms"]
        self.deadline = case.get("deadline_ms")
        require(self.deadline is None or credit.integer(self.deadline, 1), "deadline")
        self.cost = {
            "rest": 45000,
            "blind": 10000,
            "probe": 10000,
            "write": 5000,
            "save": 5000,
            "load": 5000,
        }
        overrides = case.get("costs", {})
        require(
            type(overrides) is dict
            and overrides.keys() <= self.cost.keys()
            and all(credit.integer(v) for v in overrides.values()),
            "costs",
        )
        self.cost.update(overrides)
        self.tools = case.get("tools", "off")
        require(self.tools in ("off", "blue", "green"), "tool mode")
        self.pop = Population(cfg, case["scores"], case.get("histories"))
        self.ledger = credit.create(cfg, caps)
        self.devices = set(range(self.s["slots"]))
        offline = case.get("offline_slots", [])
        require(self._devices(offline), "offline slots")
        self.devices.difference_update(offline)
        self.queue = {}
        require(type(case["jobs"]) is list and 0 < len(case["jobs"]) <= 1000, "job count")
        for row in case["jobs"]:
            try:
                job = Job(**row)
            except TypeError as exc:
                raise ValueError("job fields") from exc
            require(
                _name(job.id)
                and job.id not in self.queue
                and _name(job.model)
                and credit.integer(job.arrival_ms)
                and credit.integer(job.limit_ms, 1)
                and job.limit_ms <= 600000
                and credit.integer(job.learn_ms, 1)
                and credit.integer(job.fail_segment)
                and type(job.resumable) is bool
                and (job.devices is None or self._devices(job.devices)),
                "invalid job",
            )
            ev = job.evaluation
            if ev is not None:
                require(
                    type(ev) is dict
                    and {"ability"} <= ev.keys() <= {"ability", "potential"}
                    and all(credit.unit(v) for v in ev.values()),
                    "invalid evaluation",
                )
            self.queue[job.id] = job
        births = case.get("births", {})
        require(
            type(births) is dict and all(_name(m) and _name(p) for m, p in births.items()),
            "births",
        )
        for m, parent in sorted(births.items()):
            require(
                parent in caps
                and m not in caps
                and any(j.model == m for j in self.queue.values()),
                "birth slot",
            )
            self.pop.birth(m, parent)
            self.ledger["balance"][m] = 0
        require(all(j.model in self.pop.nodes for j in self.queue.values()), "unknown model")
        # Reject pathological offline traces before allocating per-slice records.
        q = self.s["quantum_ms"]
        max_cuts = self.s["max_yields_per_job"]
        if q:
            require(
                sum(1 + min(max_cuts, (j.learn_ms - 1) // q) for j in self.queue.values())
                <= 50000,
                "replay too large, reduce jobs or increase quantum",
            )
        self.now = 0
        self.spent = dict.fromkeys(caps, 0)
        self.service = dict.fromkeys(self.pop.nodes, 0)
        self.running = {}
        self.warm = set()
        self.done = {}
        self.trace = []
        self.rounds = []
        self.changes = []
        self.draining = False
        self.membership = False
        self.arrived = set()
        self.held = self.ledger["held"]
        self.unused = {}
        self._budget()

    def _devices(self, ids):
        return type(ids) is list and all(type(i) is int and 0 <= i < self.s["slots"] for i in ids)

    def root(self, model):
        return self.pop.nodes[model]["root"]

    def _budget(self):
        credit.check(self.ledger)
        self.unused = dict(self.caps)
        for root, ms in self.spent.items():
            self.unused[root] -= ms
        self.free = self.total - sum(self.spent.values())
        self.owner = {}
        for job, row in self.held.items():
            m = row["model"]
            require(
                job in self.queue and m == self.queue[job].model and m not in self.owner,
                "lease conflict",
            )
            self.owner[m] = job
            self.free -= row["left_ms"]
            self.unused[self.root(m)] -= row["left_ms"]
        require(self.free >= 0 and min(self.unused.values()) >= 0, "time overcommit")
        require(sum(self.spent.values()) == sum(self.service.values()), "service accounting")

    def compatible(self, j):
        if j.slot is not None:
            return {j.slot}
        return self.devices if j.devices is None else self.devices.intersection(j.devices)

    def head(self, j, slot):
        c = self.cost
        return (c["rest"] if slot in self.warm else 0) + (
            c["load"] if j.cuts else c["blind"] + c["rest"]
        )

    def tail(self):
        return 2 * (self.cost["rest"] + self.cost["probe"]) + self.cost["write"]

    def reason(self, j, *, funded=True):
        if self.deadline is not None and j.arrival_ms >= self.deadline:
            return "deadline"
        if j.arrival_ms > self.now:
            return "future"
        m = j.model
        if not self.pop.eligible(m):
            return self.pop.nodes[m]["status"]
        if m in self.owner and self.owner[m] != j.id:
            return "model_busy"
        slots = self.compatible(j)
        if not slots:
            return "no_device"
        if j.id in self.held:
            return None
        if j.limit_ms > self.free:
            return "pool_budget"
        if j.limit_ms > self.unused[self.root(m)]:
            return "family_budget"
        if self.deadline is not None and self.now + j.limit_ms > self.deadline:
            return "deadline"
        if all(self.head(j, i) + j.learn_ms + self.tail() > j.limit_ms for i in slots):
            return "job_budget"
        need = j.limit_ms * self.ledger["rate"]
        if need > self.ledger["total"]:
            return "credit_capacity_exceeded"
        if funded and self.ledger["balance"][m] < need:
            return "credit"
        return None

    def rank(self, j):
        since = self.now if j.ready is None else j.ready
        if self.now - since >= self.s["max_ready_wait_ms"]:
            return (0, since, j.id)
        root = self.root(j.model)
        inflight = [
            self.now - e.start for e in self.running.values() if self.root(e.job.model) == root
        ]
        group = (
            (self.spent[root] + sum(inflight), len(inflight)) if self.s["group_by_root"] else ()
        )
        return (1, group, self.service[j.model], since, j.id)

    def reclaim(self):
        for m in self.pop.nodes:
            if not self.pop.eligible(m):
                require(m not in self.owner, "cannot revoke a live lease")
                self.ledger["public"] += self.ledger["balance"][m]
                self.ledger["balance"][m] = 0
        credit.check(self.ledger)

    def boundary(self):
        arrivals = {j.model for j in self.queue.values() if j.arrival_ms <= self.now}
        if arrivals - self.arrived:
            self.membership = True
            self.arrived.update(arrivals)
        if not self.held:
            selected = self.pop.select()
            if selected:
                self.changes.append(selected)
                self.membership = True
            self.reclaim()
        candidates = [
            j
            for j in self.queue.values()
            if j.id not in self.held and self.reason(j, funded=False) is None
        ]
        members = {j.model for j in candidates}
        if self.held:
            # Drain new admissions, never prevent a funded continuation.
            self.draining |= self.membership or credit.low(
                self.ledger, self.cfg, members | self.owner.keys()
            )
            return
        self.draining = False
        if not candidates:
            return
        ranked = [(j.id, j.model, j.limit_ms) for j in sorted(candidates, key=self.rank)]
        scores = {m: self.pop.scores[m] for m in sorted(members)}
        event = credit.fund(
            self.ledger,
            self.cfg,
            credit.weights(self.cfg, scores),
            ranked,
            membership=self.membership,
        )
        self.membership = False
        if event:
            self.rounds.append({"at": self.now, **event})

    def ready(self):
        jobs = []
        for j in self.queue.values():
            if (
                j.id in self.busy
                or (self.draining and j.id not in self.held)
                or self.reason(j) is not None
            ):
                j.ready = None
                continue
            if j.ready is None:
                j.ready = self.now
            jobs.append(j)
        return jobs

    def fits(self, j, slot):
        left = self.held[j.id]["left_ms"] if j.id in self.held else j.limit_ms
        return slot in self.compatible(j) and self.head(j, slot) + j.learn_ms + self.tail() <= left

    def dispatch(self):
        self.busy = {e.job.id for e in self.running.values()}
        new = {}
        idle = self.devices - self.running.keys()
        while idle:
            ready = self.ready()
            choices = {i: [j for j in ready if self.fits(j, i)] for i in idle}
            viable = [i for i in choices if choices[i]]
            if not viable:
                break
            slot = min(viable, key=lambda i: (len(choices[i]), i))
            job = min(choices[slot], key=self.rank)
            if job.id not in self.held:
                credit.reserve(self.ledger, job.id, job.model, job.limit_ms)
                self._budget()
            job.slot = slot
            self.busy.add(job.id)
            self.running[slot] = Slice(job, self.now, self.now, 0, "", None)
            new[slot] = self.now - job.ready
            idle.remove(slot)
        waiting = sorted(self.ready(), key=self.rank)
        claimed = {e.handoff for e in self.running.values()}
        for slot, wait in new.items():
            e = self.running[slot]
            j = e.job
            head = self.head(j, slot)
            self.warm.add(slot)
            # A waiting job invalidated by this slot's first cooldown cannot take over.
            other = next((w for w in waiting if w.id not in claimed and self.fits(w, slot)), None)
            left = self.held[j.id]["left_ms"]
            extra = self.cost["save"] + self.cost["rest"] + self.cost["load"]
            estimate = head + j.learn_ms + self.tail() + extra
            q = self.s["quantum_ms"]
            can_cut = (
                other is not None
                and j.resumable
                and self.tools == "off"
                and 0 < q < j.learn_ms
                and j.cuts < self.s["max_yields_per_job"]
                and extra <= self.s["max_switch_overhead_ms"]
                and estimate <= left
            )
            if can_cut and other.id not in self.held:
                # Do not checkpoint solely for a new lease that the next drain will forbid.
                members = {
                    w.model for w in self.queue.values() if self.reason(w, funded=False) is None
                }
                can_cut = not credit.low(
                    self.ledger, self.cfg, members, projected_ms=head + q + self.cost["save"]
                )
            if can_cut and self.deadline is not None:
                # Bound every possible intervening job, including future arrivals.
                delay = sum(w.limit_ms for w in self.queue.values() if w.id != j.id)
                can_cut = self.now + delay + left <= self.deadline
            if j.fail_segment == j.cuts + 1:
                e.result = "interrupted"
                e.end = self.now + left
            elif can_cut:
                e.result = "yield"
                e.handoff = other.id
                claimed.add(other.id)
                e.work = q
                e.end = self.now + head + q + self.cost["save"]
            else:
                e.result = "finished"
                e.work = j.learn_ms
                e.end = self.now + head + j.learn_ms + self.tail()
            require(
                self.now < e.end <= self.now + left
                and (self.deadline is None or e.end <= self.deadline),
                "invalid slice",
            )
            self.trace.append(
                {
                    "job": j.id,
                    "model": j.model,
                    "slot": slot,
                    "start_ms": self.now,
                    "end_ms": e.end,
                    "wait_ms": wait,
                    "result": e.result,
                    "handoff": e.handoff,
                }
            )
        self.ready()

    def complete(self):
        for slot, e in sorted(self.running.items()):
            if e.end != self.now:
                continue
            del self.running[slot]
            j = e.job
            elapsed = e.end - e.start
            self.service[j.model] += elapsed
            self.spent[self.root(j.model)] += elapsed
            credit.charge(self.ledger, j.id, elapsed, final=e.result != "yield")
            j.learn_ms -= e.work
            if e.result == "yield":
                j.cuts += 1
                j.ready = self.now
            else:
                del self.queue[j.id]
                self.done[j.id] = e.result
                if j.evaluation is not None and e.result == "finished":
                    old = self.pop.nodes[j.model]["status"]
                    self.pop.evaluate(j.id, j.model, **j.evaluation)
                    status = self.pop.nodes[j.model]["status"]
                    if old != status:
                        self.membership = True
                        self.changes.append({"model": j.model, "from": old, "to": status})
            self._budget()

    def run(self):
        # Every advance consumes a distinct arrival or a strictly positive slice.
        max_events = 1 + len(self.queue) * (2 + self.s["max_yields_per_job"])
        for _ in range(max_events):
            self.complete()
            self.boundary()
            self.dispatch()
            events = [e.end for e in self.running.values()]
            events.extend(
                j.arrival_ms
                for j in self.queue.values()
                if j.arrival_ms > self.now
                and (self.deadline is None or j.arrival_ms < self.deadline)
            )
            if not events:
                break
            next_time = min(events)
            require(next_time > self.now, "scheduler failed to advance")
            self.now = next_time
        else:
            raise RuntimeError("event bound exceeded")
        require(not self.held and not self.running, "stranded reservation")
        blocked = {j.id: self.reason(j) for j in self.queue.values()}
        require(
            all(reason and reason != "credit" for reason in blocked.values()),
            "runnable work stranded",
        )
        selected = self.pop.select(final=True)
        if selected:
            self.changes.append(selected)
            self.reclaim()
        require(
            sum(e["end_ms"] - e["start_ms"] for e in self.trace) == sum(self.spent.values()),
            "unaccounted card time",
        )
        return {
            "model_run": False,
            "wall_ms": self.now,
            "spent_ms": self.spent,
            "service_ms": self.service,
            "done": self.done,
            "blocked": blocked,
            "credit": self.ledger,
            "trace": self.trace,
            "rounds": self.rounds,
            "population": self.pop.nodes,
            "changes": self.changes,
        }
