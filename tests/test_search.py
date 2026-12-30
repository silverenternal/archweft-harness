"""Local search policy, failure handling, and real Bubblewrap IPC without Internet access."""

import json
import os
import signal
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from archweft_harness import harness, sandbox
from archweft_harness.network import broker, channel, policy
from archweft_harness.network.provider import MockSearch
from archweft_harness.records import decode, dump
from archweft_tools import web

PLAN = Path(__file__).resolve().parents[1] / "examples/plan.json"
REQUEST = {"op": "search", "query": "Python", "max_results": 2}


def ask(service, **options):
    return decode(service.handle(dump({**REQUEST, **options})))


class SearchPolicyTests(unittest.TestCase):
    def test_default_off_and_host_phase_only(self):
        plan = json.loads(PLAN.read_bytes())
        original = harness.prepare(plan)["plan"]
        p = plan["policy"]
        self.assertIsNone(policy.grant(p, "learn"))
        p["search"] = {"mode": "mock", "requests_per_job": 3}
        self.assertNotEqual(harness.prepare(plan)["plan"], original)
        self.assertEqual(policy.grant(p, "learn").requests_per_job, 3)
        for phase in ("probe", "blind", "unknown"):
            self.assertIsNone(policy.grant(p, phase))
            with self.assertRaisesRegex(ValueError, "outside learning"):
                sandbox._invoke(b"pass", {"phase": phase}, 1, search=policy.Limits())

    def test_no_custom_provider_destinations_or_invalid_limits(self):
        plan = json.loads(PLAN.read_bytes())
        for option in (
            {"mode": "live"},
            {"url": "https://mock.invalid"},
            {"provider": "custom"},
            {"max_results": True},
            {"requests_per_job": 0},
            {"timeout_ms": 10001},
            {"max_retries": 3},
            {"max_response_bytes": 16},
            {"cache_ttl_seconds": -1},
        ):
            plan["policy"]["search"] = {"mode": "mock", **option}
            with self.subTest(option=option), self.assertRaises(ValueError):
                harness.prepare(plan)

    def test_sdk_without_grant(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(web.SearchError) as err:
            web.search("Python")
        self.assertEqual(err.exception.code, "disabled")


class BrokerTests(unittest.TestCase):
    def test_cache_expires_and_never_crosses_sessions(self):
        limits = policy.Limits(cache_ttl_seconds=5)
        service = broker.Broker(limits, MockSearch())
        with patch.object(broker.time, "monotonic", return_value=10) as clock:
            rows = ask(service)["results"]
            self.assertEqual(len(rows), 2)
            self.assertEqual(ask(service)["results"], rows)
            self.assertEqual(len(ask(service, max_results=1)["results"]), 1)
            clock.return_value += 5
            self.assertEqual(ask(service)["results"], rows)
        self.assertEqual(service.stats["provider_calls"], 3)
        self.assertEqual(service.stats["cache_hits"], 1)
        fresh = broker.Broker(limits, MockSearch())
        ask(fresh)
        self.assertEqual(fresh.stats["cache_hits"], 0)
        self.assertEqual(ask(fresh, query="no such entry"), {"results": []})

    def test_invalid_packets_do_not_reach_provider(self):
        provider = Mock()
        service = broker.Broker(policy.Limits(), provider)
        for raw in (
            b"[]",
            b"x" * 4097,
            b"\xff",
            b'{"op":1,"op":2}',
            dump({**REQUEST, "url": "https://mock.invalid"}),
            dump({**REQUEST, "query": "q" * 257}),
            dump({**REQUEST, "op": "read"}),
            dump({**REQUEST, "max_results": True}),
            dump({**REQUEST, "query": "\ud800"}),
            dump({**REQUEST, "query": ""}),
        ):
            self.assertEqual(decode(service.handle(raw)), {"error": "invalid_request"})
        provider.search.assert_not_called()

    def test_text_is_forwarded_verbatim_without_logging_or_content_filtering(self):
        provider = Mock()
        row = {
            "title": "示例",
            "summary": "第一行\n第二行\t原文",
            "url": "https://example.invalid/path?q=1",
            "source": "sample",
        }
        provider.search.return_value = [row]
        service = broker.Broker(policy.Limits(), provider)
        queries = (
            "https://mock.invalid",
            "token=synthetic",
            "name@example.invalid",
            "localhost",
            "Python",
            "  Python  ",
            "Ｐｙｔｈｏｎ",
            "a\nb",
        )
        for q in queries:
            self.assertEqual(ask(service, query=q), {"results": [row]})
            provider.search.assert_called_with(q, 2)
            self.assertNotIn(q, json.dumps(service.audit()))
        self.assertEqual(provider.search.call_count, len(queries))
        self.assertNotIn(row["url"], json.dumps(service.audit()))

    def test_rate_window_and_budget_include_cache_hits(self):
        limits = policy.Limits(requests_per_minute=1, requests_per_job=3)
        service = broker.Broker(limits, MockSearch())
        with patch.object(broker.time, "monotonic", return_value=2) as clock:
            ask(service)
            self.assertEqual(ask(service)["error"], "rate_limited")
            clock.return_value += 60
            self.assertIn("results", ask(service))
            self.assertEqual(ask(service)["error"], "budget_exhausted")
        self.assertEqual(service.stats["provider_calls"], 1)
        self.assertEqual(service.used, 3)

    def test_transient_retry_and_budget(self):
        provider = Mock()
        provider.search.side_effect = [ConnectionError(), []]
        service = broker.Broker(policy.Limits(), provider)
        self.assertEqual(ask(service), {"results": []})
        self.assertEqual(service.stats["retries"], 1)
        self.assertEqual(service.used, 2)
        provider.search.side_effect = ConnectionError()
        limited = broker.Broker(policy.Limits(requests_per_job=1), provider)
        self.assertEqual(ask(limited)["error"], "budget_exhausted")
        self.assertEqual(limited.stats["provider_calls"], 1)
        down = broker.Broker(policy.Limits(), provider)
        self.assertEqual(ask(down)["error"], "unavailable")
        self.assertEqual(down.stats["provider_calls"], 3)

    def test_deadline_interrupts_slow_fixture(self):
        provider = Mock()
        provider.search.side_effect = lambda *_: time.sleep(2)
        service = broker.Broker(policy.Limits(timeout_ms=40), provider)
        old = signal.signal(signal.SIGALRM, broker._expired)
        self.addCleanup(signal.signal, signal.SIGALRM, old)
        start = time.monotonic()
        self.assertEqual(ask(service), {"error": "timeout"})
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(service.stats["provider_calls"], 1)

    def test_bad_provider_output_and_exception(self):
        provider = Mock()
        service = broker.Broker(policy.Limits(max_response_bytes=128), provider)
        provider.search.return_value = [{"title": "missing source"}]
        self.assertEqual(ask(service)["error"], "invalid_response")
        row = {"title": "", "summary": "", "url": "", "source": ""}
        for invalid in (None, 42, "\udfff"):
            provider.search.return_value = [{**row, "summary": invalid}]
            self.assertEqual(ask(service)["error"], "invalid_response")
        for oversized in ("x" * 129, "字" * 30):
            provider.search.return_value = [{**row, "summary": oversized}]
            self.assertEqual(ask(service)["error"], "response_too_large")
        provider.search.return_value = MockSearch().search("Python", 2)
        self.assertEqual(ask(service)["error"], "response_too_large")
        provider.search.side_effect = RuntimeError("sensitive detail")
        self.assertEqual(ask(service), {"error": "provider_error"})
        self.assertNotIn("sensitive detail", json.dumps(service.audit()))
        self.assertFalse(service.cache)


class SearchIntegrationTests(unittest.TestCase):
    def test_network_isolation_with_and_without_mock_search(self):
        # Inspect only the fixture's own kernel state. No outbound connection attempts.
        script = b"""import json,os,socket,stat
from pathlib import Path
interfaces = sorted(name for _, name in socket.if_nameindex())
routes4 = Path('/proc/net/route').read_text().splitlines()[1:]
v6 = Path('/proc/net/ipv6_route')
routes6 = v6.read_text().splitlines() if v6.exists() else []
channels = []
for name in os.listdir('/proc/self/fd'):
    fd = int(name)
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        continue
    if stat.S_ISSOCK(mode):
        with socket.socket(fileno=os.dup(fd)) as s:
            channels.append(
                str(fd) == os.getenv('ARCHWEFT_SEARCH_FD')
                and s.family == socket.AF_UNIX and s.type == socket.SOCK_SEQPACKET
            )
print(json.dumps({
    'namespace': os.stat('/proc/self/ns/net').st_ino,
    'interfaces': interfaces,
    'external_v4': sum(r.split()[0] != 'lo' for r in routes4 if r.strip()),
    'external_v6': sum(r.split()[-1] != 'lo' for r in routes6 if r.strip()),
    'channels': channels,
}))
"""
        parent = os.stat("/proc/self/ns/net").st_ino
        for phase, enabled in (
            ("blind", True),
            ("probe", True),
            ("learn", False),
            ("learn", True),
        ):
            with self.subTest(phase=phase, enabled=enabled):
                cfg = {"search": {"mode": "mock"}} if enabled else {}
                state, _ = sandbox._invoke(
                    script, {"phase": phase}, 10, search=policy.grant(cfg, phase)
                )
                self.assertNotEqual(state["namespace"], parent)
                self.assertEqual(state["interfaces"], ["lo"])
                self.assertEqual((state["external_v4"], state["external_v6"]), (0, 0))
                expected = [True] if phase == "learn" and enabled else []
                self.assertEqual(state["channels"], expected)

    def test_worker_and_broker_are_separate_from_normal_output(self):
        result = sandbox.search_selftest()
        self.assertFalse(result["model_run"])
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(result["search"]["counts"]["cache_hits"], 1)
        self.assertNotIn("Python", json.dumps(result["search"]))

    def test_no_capability_by_default(self):
        script = b"""import os
assert 'ARCHWEFT_SEARCH_FD' not in os.environ
assert not os.path.exists('/sdk')
print('{}')
"""
        for phase in ("blind", "probe", "learn"):
            _, guard = sandbox._invoke(script, {"phase": phase}, 10)
            self.assertNotIn("search", guard)

    def test_real_ipc_limits_and_errors(self):
        script = b"""from archweft_tools import web
import json
errors=[]
for query in ['token=synthetic', 'Python', 'Python']:
    try:
        web.search(query)
    except web.SearchError as exc:
        errors.append(exc.code)
print(json.dumps(errors))
"""
        result, guard = sandbox._invoke(
            script, {"phase": "learn"}, 10, search=policy.Limits(requests_per_job=2)
        )
        self.assertEqual(result, ["budget_exhausted"])
        self.assertEqual(guard["search"]["counts"]["success"], 2)
        self.assertEqual(guard["search"]["charged"], 2)
        self.assertNotIn("synthetic", json.dumps(guard))

    def test_broker_failure_cannot_fall_back(self):
        with channel.session(policy.Limits()) as (client, proc):
            client.settimeout(2)
            proc.kill()
            proc.wait(timeout=2)
            with self.assertRaisesRegex(ValueError, "search broker failed"):
                channel.finish(proc)
            self.assertEqual(client.recv(128), b"")

    def test_configured_result_limit_and_read_only_sdk(self):
        script = b"""import json,os
from archweft_tools import web
assert os.statvfs(web.__file__).f_flag & os.ST_RDONLY
assert not os.path.exists('/app/archweft_harness')
print(json.dumps(len(web.search('Python'))))
"""
        result, _ = sandbox._invoke(
            script, {"phase": "learn"}, 10, search=policy.Limits(max_results=1)
        )
        self.assertEqual(result, 1)

    def test_worker_failure_reaps_broker(self):
        with patch.object(channel, "finish", wraps=channel.finish) as finish:
            with self.assertRaisesRegex(ValueError, "worker failed"):
                sandbox._invoke(
                    b"raise RuntimeError", {"phase": "learn"}, 10, search=policy.Limits()
                )
            self.assertEqual(finish.call_args.args[0].returncode, 0)
