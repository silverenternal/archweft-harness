"""All workers here are in-memory protocol fixtures. No model is loaded."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from archweft_harness import harness as h, schedule, storage, sandbox
from archweft_harness.records import sha, read, preflight, Hold, writer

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
        disk = patch("archweft_harness.records.shutil.disk_usage")
        disk.start().return_value.free = 2**40
        self.addCleanup(disk.stop)
        rest = patch("archweft_harness.harness.time.sleep")
        rest.start()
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

    def test_refuse_extra_score_field(self):
        with self.assertRaises(ValueError):
            h.propose(self.plan, self.job, {}, lambda r: dict(answers=["z" * 16], score=1))

    def test_interruption_is_charged_once(self):
        with patch.object(sandbox, "run", side_effect=Hold("injected")):
            with self.assertRaises(Hold):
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
        with writer(self.root):
            with self.assertRaises(Hold):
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
        r = dict(
            hip="fixture",
            device="fixture",
            backend="cuda",
            ring=dict(matrices=2, bonds={"4": 2}, bytes=4, fp16=8, correction_bytes=0),
            dense_masters=0,
            peak=1,
            device_total=10,
        )
        g = dict(samples=1, device_peak_used=3, kfd_peak_rss=3)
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
