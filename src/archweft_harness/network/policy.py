"""Host-owned policy. One learning invocation equals one budget and cache lifetime."""

from dataclasses import dataclass, fields

from ..records import require
from .practice import INTERFACES


@dataclass(frozen=True)
class Limits:
    requests_per_job: int = 50
    requests_per_minute: int = 10
    max_results: int = 5
    max_query_length: int = 256
    max_response_bytes: int = 65536
    timeout_ms: int = 10000
    max_retries: int = 2
    cache_ttl_seconds: int = 3600
    practice_seed: int | None = None
    api_version: int = 1
    max_batch_size: int = 5


def parse(policy):
    if "search" not in policy:
        return None
    spec = policy["search"]
    require(type(spec) is dict and spec.get("mode") == "mock", "only mock search is supported")
    options = {k: v for k, v in spec.items() if k != "mode"}
    names = {f.name: f.default for f in fields(Limits)}
    require(options.keys() <= names.keys(), "unknown search option")
    for key, value in options.items():
        if key == "api_version":
            require(type(value) is int and value in (1, 2), "search API version")
            continue
        if key == "max_batch_size":
            require(options.get("api_version") == 2, "batch requires search API v2")
        if key == "practice_seed":
            require(type(value) is int and 0 <= value < 2**31, "practice seed")
            continue
        minimum = 0 if key in ("max_retries", "cache_ttl_seconds") else 1
        if key == "max_response_bytes":
            minimum = 128
        require(type(value) is int and minimum <= value <= names[key], "search limit")
    return Limits(**options)


def for_job(policy, ordinal):
    """Rotate only between jobs. Never mutate the plan that was hashed by the host."""
    search = policy.get("search", {})
    if "practice_seed" not in search:
        return policy
    index = (search["practice_seed"] + ordinal) % len(INTERFACES)
    return {**policy, "search": {**search, "practice_seed": index}}


def grant(policy, phase):
    limits = parse(policy)
    return limits if phase == "learn" else None
