"""All workers here are in-memory protocol fixtures. No model is loaded."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from archweft_harness import allocation, credit, sandbox, schedule, storage
from archweft_harness import harness as h
from archweft_harness.records import Hold, preflight, read, sha, writer

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "plan.json"


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.plan = json.loads(EXAMPLE.read_text())
        self.script = b"fixture"
        self.policy = self.plan["policy"]
        self.policy["worker_sha256"] = sha(self.script)
        self.job = self.plan["jobs"][0]
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = []
        probe = patch.object(sandbox, "preflight", return_value="a" * 64)
        self.preflight = probe.start()
        self.addCleanup(probe.stop)
        disk = patch("archweft_harness.records.shutil.disk_usage")
        disk.start().return_value.free = 2**40
        self.addCleanup(disk.stop)
        rest = patch("archweft_harness.harness.time.sleep")
        self.sleep = rest.start()
        self.addCleanup(rest.stop)

    def worker(self, req):
        self.calls.append(req)
        if req["phase"] == "learn":
            return {"state": {"revision": 1}}
        return {"answers": [self.job["dev"][0]["target"] if req["state"] else "z" * 16]}

    def step(self):
        def execute(script, req, seconds, policy):
            return self.worker(req), {"fixture": True}

        with patch.object(sandbox, "run", side_effect=execute):
            return h.step(self.root, self.plan, self.script)

    def test_feedback_order_and_score(self):
        self.assertTrue(self.step()["score"]["accepted"])
        self.assertEqual([x["phase"] for x in self.calls], ["blind", "learn", "probe", "probe"])
        for req in self.calls:
            self.assertEqual("targets" in req, req["phase"] == "learn")
            self.assertNotIn(self.job["dev"][0]["target"], json.dumps(req))
        self.assertFalse(self.step()["admitted"])
        self.assertEqual(h.status(self.root)["report"]["jobs"], 1)
        self.assertEqual(len(self.calls), 4)

    def test_persistent_credit_step_and_recovery(self):
        cfg = credit.load(EXAMPLE.parents[1] / "config/harness.toml")
        scores = {"seed": {"ability": 0.7, "potential": 0.5}}
        policy = credit.bind(cfg, scores, self.policy["caps"])
        self.policy["total_ms"] *= 2
        self.policy["caps"]["seed"] *= 2
        self.plan["jobs"].append(dict(self.job, id="trial2"))
        with patch.object(
            sandbox, "run", side_effect=lambda script, req, seconds, policy: (self.worker(req), {})
        ):
            result = h.step(self.root, self.plan, self.script, credits=policy)
        self.assertEqual(result["credit"]["public"], result["charged_ms"])
        with self.assertRaisesRegex(ValueError, "plan drift"):
            self.step()
        with (
            patch.object(sandbox, "run", side_effect=Hold("fixture failure")),
            self.assertRaises(Hold),
        ):
            h.step(self.root, self.plan, self.script, credits=policy)
        state = h.status(self.root)["report"]["credit"]
        self.assertEqual(state["held"]["trial2"]["left_ms"], self.job["limit_ms"])
        state = h.recover(self.root, self.plan)["report"]["credit"]
        self.assertFalse(state["held"])
        self.assertEqual(state["public"], result["charged_ms"] + self.job["limit_ms"])
        with self.assertRaisesRegex(ValueError, "no interrupted lease"):
            h.recover(self.root, self.plan)

    def test_credit_preflight_failure_leaves_no_lease(self):
        cfg = credit.load(EXAMPLE.parents[1] / "config/harness.toml")
        policy = credit.bind(
            cfg, {"seed": {"ability": 0.5, "potential": 0.5}}, self.policy["caps"]
        )
        self.preflight.side_effect = Hold("no device")
        with self.assertRaises(Hold):
            h.step(self.root, self.plan, self.script, credits=policy)
        self.assertFalse((self.root / "book.json").exists())

    def test_mock_search_step_records_only_learning_audit(self):
        self.policy["search"] = {"mode": "mock"}
        audit = {"mode": "mock", "counts": {"requests": 1}, "charged": 1}

        def execute(script, req, seconds, cfg):
            guard = {"search": audit} if req["phase"] == "learn" else {}
            return self.worker(req), {"guard": guard}

        with patch.object(sandbox, "run", side_effect=execute):
            result = h.step(self.root, self.plan, self.script)
        self.assertEqual(result["search"], audit)
        self.assertEqual(h.status(self.root)["search_mode"], "mock")
        record = read(self.root / "book.json")["receipts"][self.job["id"]]
        self.assertEqual([bool(s["guard"]) for s in record["device"]], [False, True, False, False])

    def test_blocking_search_wait_is_part_of_learning_once(self):
        self.policy["search"] = {"mode": "mock"}
        audit = {"mode": "mock", "counts": {"requests": 1}, "charged": 1}
        with patch("time.monotonic_ns", return_value=0) as clock:

            def execute(script, req, seconds, cfg):
                if req["phase"] == "learn":
                    clock.return_value += 8_000_000_000
                    return self.worker(req), {"guard": {"search": audit}}
                return self.worker(req), {}

            with patch.object(sandbox, "run", side_effect=execute):
                result = h.step(self.root, self.plan, self.script)
        self.assertEqual(result["phases_ms"]["learn"], 8000)
        self.assertEqual(result["charged_ms"], 8000)
        self.assertEqual(len(self.calls), 4)

    def test_browser_route_pins_runtime_and_only_reports_learning(self):
        self.policy["browser"] = {"mode": "offline"}
        digest = "b" * 64
        audit = {"mode": "offline", "runtime_sha256": digest, "completed": 1}

        def execute(script, req, seconds, cfg):
            guard = {"browser": audit} if req["phase"] == "learn" else {}
            return self.worker(req), {"guard": guard}

        with (
            patch.object(sandbox, "run", side_effect=execute),
            patch.dict(os.environ, {"ARCHWEFT_BROWSER_RUNTIME_SHA256": digest}),
        ):
            result = h.step(self.root, self.plan, self.script)
        self.assertEqual(result["browser"], audit)
        self.assertNotIn("search", result)
        self.assertEqual(h.status(self.root)["browser_runtime"], digest)
        self.policy.pop("browser")
        self.policy["search"] = {"mode": "mock"}
        with self.assertRaisesRegex(ValueError, "plan drift"):
            self.step()

    def test_step_reserves_rest_and_charges_each_interval_once(self):
        self.plan["jobs"].append(dict(self.job, id="trial2"))
        self.policy["total_ms"] *= 2
        self.policy["caps"]["seed"] *= 2
        now = 0
        timeouts = []

        def advance(seconds):
            nonlocal now
            now += seconds * 1_000_000_000

        def execute(script, req, seconds, cfg):
            timeouts.append(seconds)
            advance((len(timeouts) - 1) % 4 + 1)
            return self.worker(req), {}

        save = storage.save
        collect = storage.collect

        def save_state(*args):
            advance(5)
            return save(*args)

        def collect_state(*args):
            advance(2)
            return collect(*args)

        def preflight_worker(*args):
            advance(7)
            return "a" * 64

        self.sleep.side_effect = advance
        self.preflight.side_effect = preflight_worker
        with (
            patch("time.monotonic_ns", side_effect=lambda: now),
            patch.object(sandbox, "run", side_effect=execute),
            patch.object(storage, "save", side_effect=save_state),
            patch.object(storage, "collect", side_effect=collect_state),
        ):
            first = h.step(self.root, self.plan, self.script)
            second = h.step(self.root, self.plan, self.script)
        self.assertEqual(timeouts, [345, 344, 342, 339, 300, 299, 297, 294])
        for result, cooldown in [(first, 135000), (second, 180000)]:
            self.assertEqual(result["charged_ms"], cooldown + 15000)
            self.assertEqual(
                result["phases_ms"],
                {
                    "startup": 0,
                    "host": 0,
                    "cooldown": cooldown,
                    "blind": 1000,
                    "learn": 2000,
                    "probe": 3000,
                    "candidate_probe": 4000,
                    "compress": 5000,
                },
            )
            self.assertEqual(result["uncharged_ms"], 9000)
            self.assertEqual(result["cleanup_ms"], 2000)
            self.assertEqual(result["wall_ms"], result["charged_ms"] + 9000)
        report = h.status(self.root)["report"]
        self.assertEqual(report["spent_ms"], {"seed": 345000})
        self.assertEqual(sum(report["phases_ms"].values()), 345000)
        self.assertEqual(report["wait_p95_ms"], {"seed": 150000})

    def test_no_more_cooldowns_or_workers_when_budget_cannot_cover_rest(self):
        with (
            patch("time.monotonic_ns", return_value=0) as clock,
            patch.object(sandbox, "run") as run,
        ):

            def late_result(script, req, seconds, cfg):
                clock.return_value = 345_000_000_000
                return self.worker(req), {}

            run.side_effect = late_result
            with self.assertRaisesRegex(ValueError, "job expired"):
                h.step(self.root, self.plan, self.script)
        run.assert_called_once()
        self.sleep.assert_not_called()
        self.assertFalse((self.root / "objects").exists())
        report = h.recover(self.root, self.plan)["report"]
        self.assertEqual(report["phases_ms"]["failure"], self.job["limit_ms"])
        self.assertEqual(sum(report["phases_ms"].values()), self.job["limit_ms"])

    def test_pause_is_local_to_one_step_and_does_not_consume_a_lease(self):
        with self.assertRaisesRegex(ValueError, "unknown paused lineage"):
            h.step(self.root, self.plan, self.script, paused=["typo"])
        result = h.step(self.root, self.plan, self.script, paused=["seed"])
        self.assertEqual(result, {"admitted": False, "queued": 1})
        self.preflight.assert_not_called()
        self.assertFalse(list(self.root.iterdir()))
        self.assertTrue(self.step()["admitted"])

    def test_weighted_recovery_uses_pinned_weight_without_config(self):
        config = json.loads((EXAMPLE.parents[1] / "config/allocation.json").read_text())
        config["scores"] = {"seed": config["scores"]["A"]}
        weights = allocation.parse(config, self.policy["caps"])
        with patch.object(sandbox, "run", side_effect=Hold("stop")), self.assertRaises(Hold):
            h.step(self.root, self.plan, self.script, allocation=weights)
        active = h.status(self.root)["active"]
        self.assertEqual(active["weight"], 0.4)
        self.assertEqual(active["allocation_sha256"], weights.digest)
        report = h.recover(self.root, self.plan)["report"]
        self.assertEqual(report["virtual_ns"], {"seed": 1_200_000_000_000})
        self.assertEqual(report["spent_ms"], self.policy["caps"])
        with self.assertRaisesRegex(ValueError, "allocation mode"):
            self.step()
        with self.assertRaisesRegex(ValueError, "no interrupted lease"):
            h.recover(self.root, self.plan)

    def test_step_uses_weights_without_exposing_scores_to_worker(self):
        config = json.loads((EXAMPLE.parents[1] / "config/allocation.json").read_text())
        config["scores"] = {"seed": config["scores"]["B"]}
        weights = allocation.parse(config, self.policy["caps"])

        def execute(script, req, seconds, cfg):
            sandbox.validate_request(req)
            self.assertNotIn("allocation", cfg)
            self.assertNotIn("scores", cfg)
            return self.worker(req), {}

        with patch.object(sandbox, "run", side_effect=execute):
            result = h.step(self.root, self.plan, self.script, allocation=weights)
        self.assertEqual(result["weight"], 0.8)
        self.assertEqual(result["allocation_sha256"], weights.digest)
        report = h.status(self.root)["report"]
        self.assertEqual(report["virtual_ns"]["seed"], result["charged_ms"] * 1_250_000)

    def test_late_snapshot_cannot_publish_candidate(self):
        save = storage.save
        with patch("time.monotonic_ns", return_value=0) as clock:

            def late_save(*args):
                manifest = save(*args)
                clock.return_value = self.job["limit_ms"] * 1_000_000 + 1
                return manifest

            with (
                patch.object(storage, "save", side_effect=late_save),
                self.assertRaisesRegex(ValueError, "job expired"),
            ):
                self.step()
        data = read(self.root / "book.json")
        self.assertEqual(data["history"]["seed"], [])
        self.assertEqual(data["receipts"], {})
        self.assertEqual(data["book"]["active"]["job"], self.job["id"])
        self.assertEqual(
            h.recover(self.root, self.plan)["report"]["spent_ms"], self.policy["caps"]
        )

    def test_interrupt_at_each_worker_boundary_and_recover_once(self):
        for stop in range(4):
            with self.subTest(stop=stop), TemporaryDirectory() as folder:
                root = Path(folder)
                self.calls.clear()

                def execute(script, request, seconds, cfg, stop=stop):
                    if len(self.calls) == stop:
                        raise Hold("interrupted")
                    return self.worker(request), {}

                with patch.object(sandbox, "run", side_effect=execute):
                    with self.assertRaises(Hold):
                        h.step(root, self.plan, self.script)
                    with self.assertRaisesRegex(ValueError, "recover"):
                        h.step(root, self.plan, self.script)
                report = h.recover(root, self.plan)["report"]
                self.assertEqual(report["spent_ms"], self.policy["caps"])
                self.assertEqual(sum(report["phases_ms"].values()), self.job["limit_ms"])
                self.assertEqual(len(self.calls), stop)
                with self.assertRaisesRegex(ValueError, "no interrupted lease"):
                    h.recover(root, self.plan)

    def test_preflight_failure_does_not_publish_a_lease(self):
        self.preflight.side_effect = Hold("preflight")
        with self.assertRaises(Hold):
            self.step()
        self.assertFalse(list(self.root.iterdir()))
        self.assertFalse(self.calls)

    def test_pool_rejects_a_different_approved_runtime(self):
        second = dict(self.job, id="second")
        self.plan["jobs"].append(second)
        self.policy["total_ms"] *= 2
        self.policy["caps"][self.job["lineage"]] *= 2
        self.step()
        book = self.root / "book.json"
        before = book.read_bytes()
        self.preflight.return_value = "b" * 64
        with self.assertRaisesRegex(ValueError, "pool runtime drift"):
            self.step()
        self.assertEqual(before, book.read_bytes())
        self.assertEqual(len(self.calls), 4)

    def test_management_never_starts_worker_or_service(self):
        with (
            patch.object(sandbox, "run", side_effect=Hold("interrupted")),
            self.assertRaises(Hold),
        ):
            h.step(self.root, self.plan, self.script)
        with patch("subprocess.Popen", side_effect=AssertionError("spawn")):
            h.prepare(self.plan)
            h.status(self.root)
            h.recover(self.root, self.plan)
            with self.assertRaises(ValueError):
                h.recover(self.root, self.plan)

    def test_refuse_extra_score_field(self):
        with self.assertRaises(ValueError):
            h.propose(self.plan, self.job, {}, lambda r: {"answers": ["z" * 16], "score": 1})

    def test_interruption_is_charged_once(self):
        with (
            patch.object(sandbox, "run", side_effect=Hold("injected")),
            self.assertRaises(Hold),
        ):
            h.step(self.root, self.plan, self.script)
        with self.assertRaises(ValueError):
            self.step()
        self.assertEqual(
            h.recover(self.root, self.plan)["report"]["spent_ms"], self.policy["caps"]
        )
        with self.assertRaises(ValueError):
            h.recover(self.root, self.plan)
        self.assertFalse(self.step()["admitted"])

    def test_drift(self):
        self.step()
        self.job["train"][0]["prompt"] = "changed"
        with self.assertRaises(ValueError):
            self.step()

    def test_integrity(self):
        self.step()
        next((self.root / "objects").iterdir()).write_bytes(b"x")
        with self.assertRaises(ValueError):
            h.status(self.root)

    def test_link_and_lock(self):
        with writer(self.root), self.assertRaises(Hold):
            self.step()
        (self.root / "objects").symlink_to(self.root.parent)
        with self.assertRaises(ValueError):
            self.step()

    def test_budget_and_foreign_directory(self):
        with self.assertRaises(Hold):
            preflight(self.root, 256 * 1024**2, self.policy)
        (self.root / ".pending").write_bytes(b"keep")
        with self.assertRaises(ValueError):
            self.step()
        self.assertEqual((self.root / ".pending").read_bytes(), b"keep")

    def test_partition(self):
        for field in ("family", "prompt"):
            saved = self.job["dev"][0].copy()
            self.job["dev"][0][field] = self.job["train"][0][field]
            with self.assertRaises(ValueError):
                h.prepare(self.plan)
            self.job["dev"][0] = saved

    def test_metrics(self):
        results = h.score("code", [{"target": "a" * 16}], ["a" * 4 + "b" * 12])
        self.assertEqual(results["prefix_hits"], [1] * 4 + [0] * 12)
        self.assertEqual(h.score("qa", [{"target": "A"}], [" a "])["mean"], 1)
        self.assertEqual(h.score("tensor", [{"target": 0}], [1])["mean"], 0.5)
        with self.assertRaises(ValueError):
            h.score("tensor", [{"target": 1}], [float("nan")])

    def test_dedup(self):
        a = storage.save(self.root, {"value": "a" * 500000}, self.policy)
        b = storage.save(self.root, {"value": "a" * 500001}, self.policy)
        self.assertEqual(a["chunks"][0], b["chunks"][0])
        storage.collect(self.root, [b])
        self.assertEqual(storage.load(self.root, b)["value"], "a" * 500001)

    def test_scheduler(self):
        book = schedule.create(20, {"a": 10, "b": 10})
        for i in ("a1", "a2", "b1", "b2"):
            schedule.enqueue(book, i, i[0], 0, 10)
        for j in ("a1", "b1"):
            self.assertEqual(schedule.lease(book, 0)["job"], j)
            self.assertTrue(schedule.settle(book, j, {"learn": 10}))
            self.assertFalse(schedule.settle(book, j, {"learn": 10}))
        self.assertIsNone(schedule.lease(book, 0))

    def test_receipts(self):
        r = {
            "hip": "fixture",
            "device": "fixture",
            "backend": "cuda",
            "ring": {
                "matrices": 2,
                "bonds": {"4": 2},
                "bytes": 4,
                "fp16": 8,
                "correction_bytes": 0,
            },
            "dense_masters": 0,
            "peak": 1,
            "device_total": 10,
        }
        g = {"samples": 1, "device_peak_used": 3, "kfd_peak_rss": 3}
        sandbox.verify_device(r, g)
        for key, value in [("hip", None), ("dense_masters", 1), ("backend", "cpu"), ("peak", 2)]:
            with self.assertRaises(ValueError):
                sandbox.verify_device(dict(r, **{key: value}), g)

    def test_book_digest(self):
        self.step()
        file = self.root / "book.json"
        obj = json.loads(file.read_text())
        obj["state"]["history"] = {}
        file.write_text(json.dumps(obj))
        with self.assertRaises(ValueError):
            read(file)


class PlanTests(unittest.TestCase):
    def test_development_plan(self):
        root = EXAMPLE.parents[1]
        plan = json.loads((root / "todo.json").read_text())
        tasks = {x["id"]: x for x in plan["tasks"]}
        self.assertEqual(len(tasks), len(plan["tasks"]))
        self.assertEqual(plan["start"], [i for i, t in tasks.items() if not t["depends_on"]])
        done = set()
        while len(done) < len(tasks):
            ready = {i for i, t in tasks.items() if set(t["depends_on"]) <= done} - done
            self.assertTrue(ready, "cycle or unknown dependency")
            done.update(ready)
        for t in tasks.values():
            self.assertIn(t["status"], plan["status_legend"])
            self.assertTrue(t["acceptance"] and t["required_evidence"])
            self.assertTrue(all((root / path).is_file() for path in t["code_refs"]))
            if t["status"] == "verified":
                self.assertTrue(t["evidence"])
