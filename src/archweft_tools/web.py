"""Synchronous Worker SDK. No network fallback, URL retrieval or credentials."""

import json
import os
import socket
from threading import Lock
from typing import NamedTuple


class Result(NamedTuple):
    title: str
    summary: str
    url: str
    source: str


class Hit(NamedTuple):
    title: str
    summary: str
    url: str
    source: str
    ref: str


class Link(NamedTuple):
    link_id: int
    title: str


class Page(NamedTuple):
    ref: str
    title: str
    url: str
    source: str
    text: str
    links: list[Link]


class Match(NamedTuple):
    line: int
    text: str


class SearchError(RuntimeError):
    @property
    def code(self):
        return str(self)


_lock = Lock()
_channel = None
_closed = None


def search(query: str, max_results: int | None = None) -> list[Result | Hit]:
    """Return local fixture matches or raise SearchError with a stable code."""
    if "ARCHWEFT_SEARCH_FD" not in os.environ:
        raise SearchError("disabled")
    if max_results is None:
        max_results = int(os.environ["ARCHWEFT_SEARCH_MAX_RESULTS"])
    if (
        type(query) is not str
        or len(query) > 256
        or type(max_results) is not int
        or not 1 <= max_results <= 5
    ):
        raise SearchError("invalid_request")
    reply = _exchange({"op": "search", "query": query, "max_results": max_results})
    return [Hit(**item) if "ref" in item else Result(**item) for item in reply["results"]]


def _page(item):
    return Page(**{**item, "links": [Link(**link) for link in item["links"]]})


def open(ref: str) -> Page:
    return _page(_exchange({"op": "open", "ref": ref})["page"])


def find(ref: str, text: str) -> list[Match]:
    reply = _exchange({"op": "find", "ref": ref, "text": text})
    return [Match(**match) for match in reply["matches"]]


def click(ref: str, link_id: int) -> Page:
    return _page(_exchange({"op": "click", "ref": ref, "link_id": link_id})["page"])


def batch_open(refs: list[str]) -> list[Page]:
    if type(refs) is not list or not 1 <= len(refs) <= 5:
        raise SearchError("invalid_request")
    return [_page(item) for item in _exchange({"op": "batch_open", "refs": refs})["pages"]]


def practice(line: str) -> dict:
    """Return a single observation for the adapter to show to the model."""
    if type(line) is not str or len(line) > 512:
        return {"error": "invalid_line"}
    try:
        return _exchange({"op": "practice", "line": line})
    except SearchError as exc:
        return {"error": exc.code}


def _exchange(request):
    global _channel, _closed
    if "ARCHWEFT_SEARCH_FD" not in os.environ:
        raise SearchError("disabled")
    try:
        packet = json.dumps(request, allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError) as exc:
        raise SearchError("invalid_request") from exc
    if len(packet) > 4096:
        raise SearchError("invalid_request")
    with _lock:
        if _closed:
            raise SearchError(_closed)
        try:
            if _channel is None:
                _channel = socket.socket(fileno=int(os.environ["ARCHWEFT_SEARCH_FD"]))
                _channel.set_inheritable(False)
                _channel.settimeout(12)
            _channel.sendall(packet)
            raw = _channel.recv(65537)
            if not raw or len(raw) > 65536:
                raise ValueError
            reply = json.loads(raw)
            if "error" in reply:
                if reply["error"] == "budget_exhausted":
                    _closed = reply["error"]
                    _channel.close()
                raise SearchError(reply["error"])
            return reply
        except (OSError, ValueError, TypeError, KeyError) as exc:
            # A late reply must never be interpreted as the next query's result.
            _closed = "unavailable"
            if _channel is not None:
                _channel.close()
            raise SearchError("unavailable") from exc
