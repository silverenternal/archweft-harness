"""Single-use broker process. stdin is an anonymous Unix packet socket; stdout is audit only."""

import signal
import socket
import sys
import time
from collections import Counter, deque

from ..records import decode, dump
from .pages import Pages
from .policy import Limits
from .practice import INTERFACES, interpret
from .provider import MockSearch, Provider

MAX_PACKET = 4096


def _expired(signum, frame):
    raise TimeoutError


def _valid_result(item):
    # All four fields are inert text. Neither URL nor source grants network access.
    return (
        type(item) is dict
        and set(item) == {"title", "summary", "url", "source"}
        and all(type(v) is str for v in item.values())
    )


class Broker:
    def __init__(self, limits: Limits, provider: Provider):
        self.limits = limits
        self.provider = provider
        self.pages = Pages(provider, limits) if limits.api_version == 2 else None
        self.cache = {}
        self.window = deque()
        self.used = 0
        self.stats = Counter()
        seed = limits.practice_seed
        self.interface = INTERFACES[seed % len(INTERFACES)] if seed is not None else None

    def audit(self):
        report = {"mode": "mock", "charged": self.used, "counts": dict(self.stats)}
        if self.pages:
            report["api_version"] = 2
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

    def _read_pages(self, req):
        error, targets = self.pages.resolve(req)
        if error:
            return self.reject(error)
        # Ingress paid for the first operation. Reserve remaining pages together.
        extra = len(targets) - 1
        if self.used + extra > self.limits.requests_per_job:
            return self.reject("batch_budget")
        if len(self.window) + extra > self.limits.requests_per_minute:
            return self.reject("rate_limited")
        self.used += extra
        self.window.extend([time.monotonic()] * extra)
        error, data = self.pages.read(
            req, targets, self.stats, signal.getsignal(signal.SIGALRM) is _expired
        )
        if error:
            return self.reject(error)
        self.stats[req["op"]] += 1
        self.stats["success"] += 1
        return data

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
                    req = interpret(req["line"], self.interface, self.limits.api_version)
                    if "names" in req:
                        self.stats["observations"] += 1
                        return dump(req)
                    self.stats["attempts"] += 1
                    if "error" in req:
                        return self.reject(req["error"])
                if self.pages and type(req) is dict and "op" in req and req["op"] != "search":
                    return self._read_pages(req)
                if (
                    type(req) is not dict
                    or set(req) != {"op", "query", "max_results"}
                    or req["op"] != "search"
                    or type(req["query"]) is not str
                    or not 1 <= len(req["query"]) <= self.limits.max_query_length
                    or type(req["max_results"]) is not int
                    or not 1 <= req["max_results"] <= self.limits.max_results
                ):
                    raise ValueError
                query = req["query"]
                query.encode("utf-8")  # Reject unpaired surrogates from JSON escapes.
            except (ValueError, RecursionError):
                error = "invalid_request"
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
            # Bound serialization work before constructing a potentially large JSON packet.
            if sum(len(v) for row in rows for v in row.values()) > self.limits.max_response_bytes:
                return "response_too_large", None
            try:
                for row in rows:
                    for value in row.values():
                        value.encode("utf-8")
            except UnicodeEncodeError:
                return "invalid_response", None
            response = dump({"results": rows})
            if len(response) > self.limits.max_response_bytes:
                return "response_too_large", None
            if self.pages:
                error, response = self.pages.publish(rows)
                if error:
                    return error, None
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
