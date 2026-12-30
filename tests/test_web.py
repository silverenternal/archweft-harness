"""V2 reading tools: synthetic documents, independent broker sessions and real IPC."""

import json
import signal
import time
import unittest
from unittest.mock import patch

from archweft_harness import sandbox
from archweft_harness.network import broker, policy
from archweft_harness.network.practice import INTERFACES
from archweft_harness.network.provider import MockSearch
from archweft_harness.records import decode, dump


def session(**limits):
    return broker.Broker(policy.Limits(api_version=2, **limits), MockSearch())


def call(service, op, **params):
    return decode(service.handle(dump({"op": op, **params})))


def hits(service, count=2):
    return call(service, "search", query="Python", max_results=count)["results"]


class WebTests(unittest.TestCase):
    def test_policy_version_and_old_shape(self):
        old = broker.Broker(policy.parse({"search": {"mode": "mock"}}), MockSearch())
        self.assertNotIn("ref", hits(old)[0])
        self.assertEqual(call(old, "open", ref="x"), {"error": "invalid_request"})
        spec = {"mode": "mock", "api_version": 2, "max_batch_size": 2}
        self.assertIsNone(policy.grant({"search": spec}, "probe"))
        self.assertEqual(policy.grant({"search": spec}, "learn").max_batch_size, 2)
        for bad in (
            {"api_version": True},
            {"api_version": 1},
            {"api_version": 3},
            {"max_batch_size": 0},
            {"max_batch_size": 6},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                policy.parse({"search": {**spec, **bad}})

    def test_refs_bound_to_session_and_click_requires_visible_link(self):
        svc = session()
        first, second = hits(svc)
        self.assertEqual(hits(svc)[0], first)
        ref = first["ref"]
        other = session()
        self.assertNotEqual(hits(other)[0]["ref"], ref)
        for value in (ref, first["url"], "unknown"):
            self.assertEqual(call(other, "open", ref=value), {"error": "stale_ref"})
        self.assertFalse(other.stats["page_calls"])
        self.assertEqual(call(svc, "click", ref=ref, link_id=1), {"error": "invalid_link"})
        page = call(svc, "open", ref=ref)["page"]
        self.assertEqual(page["url"], first["url"])
        self.assertNotEqual(page["text"], first["summary"])
        for idx in (0, 3, True):
            self.assertEqual(call(svc, "click", ref=ref, link_id=idx), {"error": "invalid_link"})
        next_page = call(svc, "click", ref=ref, link_id=1)["page"]
        self.assertEqual(next_page["url"], second["url"])
        self.assertEqual(call(svc, "open", ref=next_page["ref"])["page"], next_page)
        self.assertNotIn(ref, json.dumps(svc.audit()))

    def test_find_and_batch_order(self):
        svc = session()
        a, b = [row["ref"] for row in hits(svc)]
        match = call(svc, "find", ref=a, text="基准")["matches"]
        self.assertEqual([m["line"] for m in match], [1, 3])
        self.assertEqual(call(svc, "find", ref=b, text="不存在"), {"matches": []})
        pages = call(svc, "batch_open", refs=[b, a])["pages"]
        self.assertEqual([p["ref"] for p in pages], [b, a])
        self.assertEqual(svc.used, 5)
        self.assertEqual(call(svc, "click", ref=b, link_id=1)["page"]["url"], pages[1]["url"])

    def test_bad_batch_never_reads_partial_data(self):
        svc = session(max_batch_size=2)
        a, b, c = [row["ref"] for row in hits(svc, 3)]
        for refs in ([], a, [a, a], [a, b, c], [a, 2], [a, ["x"]]):
            self.assertEqual(call(svc, "batch_open", refs=refs), {"error": "invalid_request"})
        self.assertEqual(call(svc, "batch_open", refs=[a, "stale"]), {"error": "stale_ref"})
        self.assertEqual(call(svc, "open", ref=a, url="x"), {"error": "invalid_request"})
        self.assertFalse(svc.stats["page_calls"])

    def test_budget_and_window_cover_all_pages(self):
        for option, code in (
            ("requests_per_job", "batch_budget"),
            ("requests_per_minute", "rate_limited"),
        ):
            svc = session(**{option: 3})
            refs = [r["ref"] for r in hits(svc, 3)]
            self.assertEqual(call(svc, "batch_open", refs=refs), {"error": code})
            self.assertEqual(svc.used, 2)
            self.assertFalse(svc.stats["page_calls"])
            self.assertIn("page", call(svc, "open", ref=refs[0]))

    def test_invalid_or_oversize_pages_do_not_publish_links(self):
        svc = session(max_response_bytes=1000)
        a, b = [r["ref"] for r in hits(svc)]
        for broken, code in (
            ({"text": 0, "links": []}, "invalid_response"),
            ({"text": "x", "links": [{}]}, "invalid_response"),
            ({"text": "x" * 1001, "links": []}, "response_too_large"),
            ({"text": "\ud800", "links": []}, "invalid_response"),
        ):
            with patch.object(svc.provider, "read", return_value=broken):
                self.assertEqual(call(svc, "open", ref=a), {"error": code})
        with patch.object(svc.provider, "read", return_value={"text": "x" * 400, "links": []}):
            self.assertEqual(call(svc, "batch_open", refs=[a, b]), {"error": "response_too_large"})
        self.assertFalse(svc.pages.links)

    def test_one_deadline_for_batch(self):
        svc = session(timeout_ms=100)
        refs = [r["ref"] for r in hits(svc)]
        start = signal.signal(signal.SIGALRM, broker._expired)
        self.addCleanup(signal.signal, signal.SIGALRM, start)

        def slow(url):
            time.sleep(0.065)
            return MockSearch().read(url)

        with patch.object(svc.provider, "read", side_effect=slow):
            self.assertEqual(call(svc, "batch_open", refs=refs), {"error": "timeout"})
        self.assertFalse(svc.pages.links)

    def test_discovery_only_literal_lists_in_batch(self):
        svc = session(practice_seed=0)

        def act(line):
            return call(svc, "practice", line=line)

        self.assertEqual(act("dir(catalog)")["names"], sorted(INTERFACES[0].tools(2)))
        self.assertEqual(call(svc, "open", ref="x"), {"error": "invalid_request"})
        for line in (
            "catalog.read_many([dir()])",
            "catalog.read_many([x for x in y])",
            "catalog.read_many([['x']])",
            "catalog.read_many([1])",
            'catalog.read(["a"])',
            "catalog.read_many(*args)",
            "catalog.read(**kwargs)",
        ):
            self.assertIn("error", act(line))
        self.assertFalse(svc.stats["page_calls"])

    def test_single_result_plan_can_still_open(self):
        svc = session(max_results=1)
        ref = hits(svc, 1)[0]["ref"]
        self.assertEqual(len(call(svc, "open", ref=ref)["page"]["links"]), 1)
        self.assertEqual(call(svc, "click", ref=ref, link_id=2), {"error": "invalid_link"})

    def test_real_bubblewrap_both_sdk_modes_and_all_variants(self):
        for seed in (None, *range(len(INTERFACES))):
            with self.subTest(seed=seed):
                result = sandbox.web_selftest(seed)
                self.assertFalse(result["model_run"])
                self.assertEqual(result["batch_size"], 2)
                self.assertEqual(result["search"]["charged"], 6 if seed is None else 8)
                self.assertEqual(result["search"]["counts"]["page_calls"], 5)
                self.assertNotIn("Python", json.dumps(result["search"]))
