"""Green policy, disposable browser sessions and optional real Chromium tests."""

import json
import os
import socket
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from archweft_harness import browser, harness, sandbox
from archweft_harness.records import decode
from archweft_tools import browser as adapter

PLAN = Path(__file__).parents[1] / "examples/plan.json"


class BrowserTests(unittest.TestCase):
    def test_blue_green_is_exclusive_and_pinned_to_plan(self):
        plan = json.loads(PLAN.read_bytes())
        p = plan["policy"]
        self.assertIsNone(browser.parse(p))
        p["search"] = {"mode": "mock", "api_version": 2}
        blue = harness.prepare(plan)["plan"]
        p["browser"] = {"mode": "offline"}
        with self.assertRaisesRegex(ValueError, "exactly one"):
            harness.prepare(plan)
        del p["search"]
        self.assertNotEqual(blue, harness.prepare(plan)["plan"])
        for bad in (
            {"mode": "live"},
            {"url": "foo"},
            {"max_runs": True},
            {"max_runs": 17},
            {"timeout_ms": 0},
            {"timeout_ms": 60001},
        ):
            p["browser"] = {"mode": "offline", **bad}
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                harness.prepare(plan)

    def test_explicit_https_hosts_and_plan_identity(self):
        plan = json.loads((PLAN.parent / "browser-https-plan.json").read_bytes())
        p = plan["policy"]
        limits = browser.parse(p)
        self.assertEqual(limits.mode, "https")
        self.assertEqual(limits.allowed_hosts, ("www.python.org", "docs.python.org"))
        previous = harness.prepare(plan)["plan"]
        p["browser"]["allowed_hosts"].pop()
        self.assertNotEqual(previous, harness.prepare(plan)["plan"])
        for hosts in (
            None,
            [],
            "site.org",
            [0],
            ["site.org"] * 2,
            ["*.org"],
            ["site.org:443"],
            ["127.0.0.1"],
            ["a.local"],
            ["SITE.org"],
        ):
            p["browser"]["allowed_hosts"] = hosts
            with self.subTest(hosts=hosts), self.assertRaises(ValueError):
                browser.parse(p)
        with self.assertRaises(ValueError):
            browser.parse({"browser": {"mode": "offline", "allowed_hosts": ["site.org"]}})
        with self.assertRaises(ValueError):
            browser.parse({"browser": {"mode": "https"}})

    def test_no_browser_outside_learning_or_without_isolation(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(adapter.run("print(1)"), {"error": "disabled"})
        for phase in ("blind", "probe"):
            with self.assertRaisesRegex(ValueError, "outside learning"):
                sandbox._invoke(
                    b"pass", {"phase": phase}, 1, probe=True, browser_limits=browser.Limits()
                )
        with self.assertRaisesRegex(ValueError, "delegated"):
            sandbox._invoke(b"pass", {"phase": "learn"}, 1, browser_limits=browser.Limits())
        with patch.dict(os.environ, {browser.RUNTIME + "_SHA256": "a" * 64}):
            session = browser.Session(None, browser.Limits(), [], None)
            with self.assertRaisesRegex(ValueError, "delegated"):
                session._launch(b"print(1)")

    def test_no_device_profile_or_shared_network(self):
        args = browser.command(9, [])
        self.assertIn("--unshare-all", args)
        self.assertIn("--clearenv", args)
        self.assertIn("--die-with-parent", args)
        self.assertNotIn("--share-net", args)
        self.assertNotIn("--dev-bind", args)
        self.assertNotIn("--no-sandbox", args)
        self.assertNotIn("/home", args)

    def test_bad_frames_and_limits_never_start_a_process(self):
        client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with client, server, patch.dict(os.environ, {browser.RUNTIME + "_SHA256": "a" * 64}):
            client.settimeout(1)
            session = browser.Session(server, browser.Limits(max_runs=2), [], None)
            for payload, code in (
                (b"\xff", "invalid_script"),
                (b"x" * 65537, "invalid_script"),
                (b"pass", "budget_exhausted"),
            ):
                client.sendall(payload)
                session.poll()
                self.assertEqual(decode(client.recv(4096)), {"error": code})
            self.assertEqual(session.audit["started"], 0)
            session._reply(output="\x01" * 65536)
            self.assertEqual(decode(client.recv(4096)), {"error": "output_too_large"})


@unittest.skipUnless(os.environ.get(browser.RUNTIME), "dedicated Playwright runtime required")
class ChromiumTests(unittest.TestCase):
    def test_real_chromium_isolated_sessions(self):
        result = sandbox.browser_selftest()
        self.assertEqual(result["result"], "ArchWeft:42")
        self.assertEqual(result["browser"]["started"], 1)
        self.assertNotIn("egress", result["browser"])
        self.assertEqual(result["browser"]["completed"], 2)
        self.assertEqual(result["browser"]["requests"], 3)
        self.assertNotIn("ArchWeft:42", json.dumps(result["browser"]))

    def test_new_phase_discards_state_and_python_errors_are_recoverable(self):
        def submit(source):
            client.sendall(source)
            runner.poll()
            end = time.monotonic() + 25
            while runner.pending and time.monotonic() < end:
                time.sleep(0.02)
                runner.poll()
            return decode(client.recv(65537))

        for _ in range(2):
            with browser.session(browser.Limits(), None) as (client, runner):
                client.settimeout(1)
                self.assertEqual(submit(browser.FOLLOWUP)["error"], "script_failed")
                self.assertIn("chromium", submit(browser.PROBE)["output"])
                self.assertIn("ArchWeft:42", submit(browser.FOLLOWUP)["output"])
                self.assertEqual(runner.audit["started"], 1)
                proc = runner.proc
            self.assertIsNotNone(proc.poll())

    def test_chromium_cannot_load_an_unlisted_domain(self):
        limits = browser.Limits(allowed_hosts=("docs.python.org",))
        with browser.session(limits, None) as (client, runner):
            client.settimeout(1)
            client.sendall(browser.ONLINE_PROBE)
            runner.poll()
            gateway = runner.gateway
            end = time.monotonic() + 25
            while runner.pending and time.monotonic() < end:
                time.sleep(0.02)
                runner.poll()
            self.assertEqual(decode(client.recv(65537))["error"], "script_failed")
        self.assertIsNotNone(gateway.poll())
        self.assertEqual(
            runner.audit["egress"],
            {
                "requests": 1,
                "responses": 0,
                "bytes": 0,
                "failures": 1,
            },
        )

    def test_timeout_reaps_browser(self):
        with browser.session(browser.Limits(timeout_ms=150), None) as (client, runner):
            client.settimeout(2)
            client.sendall(browser.PROBE)
            runner.poll()
            proc = runner.proc
            end = time.monotonic() + 4
            while runner.proc and time.monotonic() < end:
                time.sleep(0.02)
                runner.poll()
            self.assertIsNone(runner.proc)
            self.assertIsNotNone(proc.poll())
            self.assertEqual(decode(client.recv(4096)), {"error": "timeout"})
            client.sendall(browser.PROBE)
            runner.poll()
            self.assertEqual(decode(client.recv(4096)), {"error": "unavailable"})
            self.assertEqual(runner.audit["started"], 1)

    def test_bad_browser_digest_stops_before_launch(self):
        with (
            patch.dict(os.environ, {browser.RUNTIME + "_SHA256": "0" * 64}),
            self.assertRaisesRegex(ValueError, "runtime drift"),
            browser.session(browser.Limits(), None),
        ):
            self.fail("unapproved runtime accepted")
