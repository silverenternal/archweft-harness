"""Single-use broker process. stdin is an anonymous Unix packet socket; stdout is audit only."""

import re
import signal
import socket
import sys
import time
import unicodedata
from collections import Counter, deque

from ..records import decode, dump
from .policy import Limits
from .practice import INTERFACES, interpret
from .provider import MockSearch, Provider

MAX_PACKET = 4096
SENSITIVE = re.compile(
    r"(?i)(?:://|file:|www\.|localhost|(?:\d{1,3}\.){3}\d{1,3}|"
    r"bearer\s+|(?:api[_ -]?key|password|secret|token)\s*[:=]|"
    r"-----BEGIN |sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9]+|[\w.+-]+@[\w.-]+\.\w+)"
)


def _expired(signum, frame):
    raise TimeoutError


def _valid_result(item):
    return (
        type(item) is dict
        and set(item) == {"title", "summary", "url", "source"}
        and all(type(v) is str and v.isprintable() and v.strip() for v in item.values())
        and item["source"] == "mock.invalid"
        and re.fullmatch(r"https://mock\.invalid/[a-z0-9-]+", item["url"])
    )


class Broker:
    def __init__(self, limits: Limits, provider: Provider):
        self.limits = limits
        self.provider = provider
        self.cache = {}
        self.window = deque()
        self.used = 0
        self.stats = Counter()
        seed = limits.practice_seed
        self.interface = INTERFACES[seed % len(INTERFACES)] if seed is not None else None

    def audit(self):
        report = {"mode": "mock", "charged": self.used, "counts": dict(self.stats)}
        if self.interface:
            report["interface"] = self.interface.name
        return report

    def reject(self, code):
        self.stats[code] += 1
        return dump({"error": code})

    def charge(self):
        now = time.monotonic()
        while self.window and now - self.window[0] >= 60:
            self.window.popleft()
        if self.used >= self.limits.requests_per_job:
            return "budget_exhausted"
        self.used += 1
        if len(self.window) >= self.limits.requests_per_minute:
            return "rate_limited"
        self.window.append(now)
        return None

    def handle(self, packet):
        self.stats["requests"] += 1
        error = self.charge()
        if error is None:
            try:
                if len(packet) > MAX_PACKET:
                    raise ValueError
                req = decode(packet)
                if self.interface:
                    if (
                        type(req) is not dict
                        or set(req) != {"op", "line"}
                        or req["op"] != "practice"
                    ):
                        return self.reject("invalid_request")
                    req = interpret(req["line"], self.interface)
                    if "names" in req:
                        self.stats["observations"] += 1
                        return dump(req)
                    self.stats["attempts"] += 1
                    if "error" in req:
                        return self.reject(req["error"])
                if (
                    type(req) is not dict
                    or set(req) != {"op", "query", "max_results"}
                    or req["op"] != "search"
                    or type(req["query"]) is not str
                    or not req["query"].isprintable()
                    or not 1 <= len(req["query"]) <= self.limits.max_query_length
                    or type(req["max_results"]) is not int
                    or not 1 <= req["max_results"] <= self.limits.max_results
                ):
                    raise ValueError
                query = " ".join(unicodedata.normalize("NFKC", req["query"]).split())
                if not query or len(query) > self.limits.max_query_length:
                    raise ValueError
            except (ValueError, RecursionError):
                error = "invalid_request"
            else:
                if SENSITIVE.search(query):
                    error = "query_denied"
                else:
                    error, response = self.lookup(query, req["max_results"])
                    if error is None:
                        if self.interface and not self.stats["success"]:
                            self.stats["first_success_at"] = self.stats["attempts"]
                        self.stats["success"] += 1
                        return response
        return self.reject(error)

    def lookup(self, query, limit):
        key = (query, limit)
        now = time.monotonic()
        if key in self.cache and self.cache[key][0] > now:
            self.stats["cache_hits"] += 1
            return None, self.cache[key][1]
        deadline = now + self.limits.timeout_ms / 1000
        for attempt in range(self.limits.max_retries + 1):
            if attempt:
                error = self.charge()
                if error:
                    return error, None
                self.stats["retries"] += 1
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", None
            self.stats["provider_calls"] += 1
            try:
                # This timer exists only in the dedicated single-threaded broker.
                if signal.getsignal(signal.SIGALRM) is _expired:
                    signal.setitimer(signal.ITIMER_REAL, remaining)
                rows = self.provider.search(query, limit)
            except (TimeoutError, ConnectionError) as exc:
                if attempt == self.limits.max_retries or time.monotonic() >= deadline:
                    return ("timeout" if isinstance(exc, TimeoutError) else "unavailable"), None
                continue
            except (ValueError, RuntimeError, OSError):
                return "provider_error", None
            finally:
                if signal.getsignal(signal.SIGALRM) is _expired:
                    signal.setitimer(signal.ITIMER_REAL, 0)
            if time.monotonic() >= deadline:
                return "timeout", None
            if type(rows) is not list or len(rows) > limit or not all(map(_valid_result, rows)):
                return "invalid_response", None
            response = dump({"results": rows})
            if len(response) > self.limits.max_response_bytes:
                return "response_too_large", None
            if self.limits.cache_ttl_seconds:
                self.cache[key] = (now + self.limits.cache_ttl_seconds, response)
            return None, response


def serve():
    signal.signal(signal.SIGALRM, _expired)
    broker = Broker(Limits(**decode(sys.argv[1].encode())), MockSearch())
    with socket.socket(fileno=0) as channel:
        while packet := channel.recv(MAX_PACKET + 1):
            response = broker.handle(packet)
            try:
                channel.sendall(response)
            except (ConnectionResetError, BrokenPipeError):
                break
            if broker.stats["budget_exhausted"]:
                break
    sys.stdout.buffer.write(dump(broker.audit()))
