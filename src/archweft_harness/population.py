"""Host-side model identities and independent, comparable evaluation events."""

from statistics import median

from .credit import unit, weights
from .records import require


class Population:
    """One population per assessment protocol. Call select only after draining leases."""

    def __init__(self, config, scores, histories=None):
        self.cfg = config
        self.lineage = config["lineage"]
        self.rules = config["retirement"]
        weights(config, scores)
        self.scores = {m: dict(row) for m, row in scores.items()}
        require(0 < len(scores) <= self.lineage["keep_top_n"], "invalid number of roots")
        histories = {} if histories is None else histories
        require(type(histories) is dict and histories.keys() <= scores.keys(), "unknown history")
        self.nodes = {}
        self.events = {}
        self.trial = None
        self.serial = 0
        for m in sorted(scores):
            history = histories.get(m, [])
            require(
                type(history) is list
                and all(unit(v) for v in history)
                and (not history or history[-1] == scores[m]["ability"]),
                "inconsistent history",
            )
            self.nodes[m] = {
                "parent": None,
                "root": m,
                "baseline": None,
                "status": "active",
                "children": 0,
                "history": list(history),
                "admitted": 0,
            }

    def eligible(self, m):
        return self.nodes[m]["status"] in ("active", "new", "trial")

    def _seats(self):
        return [m for m, n in self.nodes.items() if n["status"] in ("new", "active", "frozen")]

    def birth(self, m, parent):
        if m in self.nodes:
            require(self.nodes[m]["parent"] == parent and parent is not None, "birth conflict")
            return False
        require(
            parent in self.nodes and self.nodes[parent]["status"] == "active", "inactive parent"
        )
        p = self.nodes[parent]
        require(p["children"] < self.lineage["max_children_per_model"], "child limit")
        trial = len(self._seats()) >= self.lineage["keep_top_n"]
        require(not trial or self.trial is None, "trial already in progress")
        count = self.rules["parent_evaluations"]
        baseline = median(p["history"][-count:]) if len(p["history"]) >= count else None
        self.serial += 1
        self.nodes[m] = {
            "parent": parent,
            "root": p["root"],
            "history": [],
            "baseline": baseline,
            "children": 0,
            "status": "trial" if trial else "new",
            "admitted": self.serial,
        }
        self.scores[m] = {
            "ability": self.scores[parent]["ability"],
            "potential": self.lineage["initial_potential"],
        }
        p["children"] += 1
        if trial:
            self.trial = m
        return True

    def evaluate(self, event_id, m, ability, potential=None, *, retest=False):
        payload = (m, ability, potential, retest)
        if event_id in self.events:
            require(self.events[event_id] == payload, "conflicting evaluation")
            return False
        require(unit(ability) and (potential is None or unit(potential)), "invalid evaluation")
        node = self.nodes[m]
        require(
            node["status"] == "frozen" if retest else self.eligible(m), "ineligible evaluation"
        )
        self.events[event_id] = payload
        self.scores[m]["ability"] = ability
        if potential is not None:
            self.scores[m]["potential"] = potential
        history = node["history"]
        history.append(ability)
        baseline = node["baseline"]
        n = self.rules["consecutive_below_baseline"]
        if retest:
            if ability >= baseline:
                node["status"] = "active"
            elif self.rules["auto_retire"]:
                node["status"] = "retired"
        elif (
            baseline is not None
            and len(history) >= self.rules["minimum_evaluations"]
            and all(x < baseline for x in history[-n:])
        ):
            if m == self.trial:
                node["status"] = "archived"
                self.trial = None
            else:
                node["status"] = "frozen"
        elif node["status"] == "new":
            node["status"] = "active"
        return True

    def select(self, *, final=False):
        trial = self.trial
        if trial is None:
            return None
        seats = self._seats()
        if any(
            len(self.nodes[m]["history"]) < self.rules["minimum_evaluations"]
            for m in [*seats, trial]
        ):
            if not final:
                return None
            self.trial = None
            self.nodes[trial]["status"] = "archived"
            return {"archived": trial, "reason": "insufficient_samples"}
        k = self.lineage["ranking_evaluations"]

        def score(m):
            return median(self.nodes[m]["history"][-k:])

        loser = trial
        if len(seats) < self.lineage["keep_top_n"]:
            loser = None
        else:
            last = max(seats, key=lambda m: (-score(m), self.nodes[m]["admitted"], m))
            if score(trial) > score(last):
                loser = last
        self.trial = None
        if loser is not None:
            self.nodes[loser]["status"] = "archived"
        if loser != trial:
            self.serial += 1
            self.nodes[trial].update(status="active", admitted=self.serial)
        return {"candidate": trial, "archived": loser, "reason": "selection"}
