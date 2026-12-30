"""Host-supplied evaluations affect service order, never the spending limits."""

from dataclasses import dataclass
from fractions import Fraction
from math import ceil

from .records import dump, require, sha


@dataclass(frozen=True)
class Allocation:
    weights: dict[str, float]
    digest: str


def _number(value, name, upper):
    require(type(value) in (int, float) and 0 <= value <= upper, f"invalid {name}")
    return Fraction(str(value))


def parse(config, caps):
    """Validate all lineages before selection, including temporarily paused ones."""
    require(type(config) is dict and set(config) == {"allocation", "scores"}, "allocation file")
    settings = config["allocation"]
    fields = {"ability_weight", "potential_weight", "minimum_weight", "maximum_weight"}
    require(type(settings) is dict and set(settings) == fields, "allocation settings")
    values = {k: _number(v, k, 1_000_000) for k, v in settings.items()}
    ability = values["ability_weight"]
    potential = values["potential_weight"]
    low, high = values["minimum_weight"], values["maximum_weight"]
    require(ability + potential > 0, "both allocation coefficients are zero")
    require(Fraction(1, 1_000_000) <= low <= high, "allocation weight bounds")
    scores = config["scores"]
    require(type(scores) is dict and scores.keys() == caps.keys(), "scores must match caps")
    weights = {}
    for lineage, row in scores.items():
        require(type(row) is dict and set(row) == {"ability", "potential"}, "allocation scores")
        score = ability * _number(row["ability"], "ability", 1)
        score += potential * _number(row["potential"], "potential", 1)
        weights[lineage] = float(round(max(low, min(score, high)), 6))
    return Allocation(weights, sha(dump(config)))


def virtual_ns(elapsed_ms, weight):
    """Charge a completed lease using its original weight, rounded up to one ns."""
    return ceil(elapsed_ms * 1_000_000 / Fraction(str(weight)))
