"""D07. Local synthetic fixtures only, without models, credentials or GPU devices."""

import os
import select
import subprocess
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from archweft_harness import resources, runtime, sandbox
from archweft_harness.records import Hold, decode, input_bytes, writer


class Files(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.binary = self.root / "usr/bin/python3"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_bytes(b"test")

    def test_runtime_pin_and_drift(self):
        (self.root / "lib").symlink_to("usr/bin")
        approval = runtime.inventory(self.root)
        with patch.dict(
            os.environ,
            ARCHWEFT_RUNTIME=str(self.root),
            ARCHWEFT_RUNTIME_SHA256=approval["sha256"],
        ):
            self.assertIn(str(self.root / "usr"), runtime.approved_mounts())
            self.binary.write_bytes(b"edit")
            with self.assertRaisesRegex(ValueError, "drift"):
                runtime.approved_mounts()
            self.binary.write_bytes(b"test")
            (self.root / "usr/extra").touch()
            with self.assertRaisesRegex(ValueError, "drift"):
                runtime.approved_mounts()

    def test_unapproved_runtime_entries(self):
        link = self.root / "usr/linked"
        link.symlink_to("../../")
        with self.assertRaises(ValueError):
            runtime.inventory(self.root)
        link.unlink()
        link.hardlink_to(self.binary)
        with self.assertRaises(ValueError):
            runtime.inventory(self.root)
        with self.assertRaises(ValueError), writer(self.root):
            self.fail()
        link.unlink()
        os.mkfifo(link)
        with self.assertRaises(ValueError):
            runtime.inventory(self.root)
        with self.assertRaises(ValueError):
            input_bytes(link, 4)

    def test_file_size_and_parent_link(self):
        self.assertEqual(input_bytes(self.binary, 4), b"test")
        with self.assertRaises(ValueError):
            input_bytes(self.binary, 3)
        alias = self.root / "alias"
        alias.symlink_to(self.binary.parent)
        with self.assertRaises(OSError):
            input_bytes(alias / "python3", 4)
        with self.assertRaises(ValueError), writer(alias / "pool"):
            self.fail()


class Protocol(unittest.TestCase):
    def test_invalid_numbers_and_duplicate_keys(self):
        for raw in (b'{"a":1,"a":2}', b'{"deep":{"x":1,"x":2}}', b"NaN", b"1e999", b"Infinity"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                decode(raw)

    def test_request_by_phase(self):
        req = {"phase": "probe", "domain": "qa", "prompts": ["q"], "state": {}}
        sandbox.validate_request(req)
        learn = dict(req, phase="learn", blind=["a"], targets=["b"])
        sandbox.validate_request(learn)
        for bad in [
            dict(learn, blind=[]),
            dict(learn, targets=[True]),
            dict(req, targets=["answer"]),
            dict(req, phase="unknown"),
            dict(req, prompts="q"),
            dict(req, extra=1),
        ]:
            with self.assertRaises(ValueError):
                sandbox.validate_request(bad)

    def test_strict_receipt(self):
        ring = {"matrices": 1, "bonds": {"4": 1}, "bytes": 2, "fp16": 8, "correction_bytes": 0}
        receipt = {
            "hip": "test",
            "device": "test",
            "backend": "cuda",
            "ring": ring,
            "dense_masters": 0,
            "peak": 12,
            "device_total": 100,
        }
        guard = {"samples": 1, "device_peak_used": 8, "kfd_peak_rss": 8}
        sandbox.verify_device(receipt, guard)
        for bad in (
            dict(receipt, score=1),
            dict(receipt, ring=dict(ring, extra=1)),
            dict(receipt, device_total=True),
            dict(receipt, peak=True),
            dict(receipt, ring=dict(ring, correction_bytes=False)),
            dict(receipt, ring=dict(ring, bonds=[])),
            dict(receipt, device="a" * 65536),
        ):
            with self.assertRaises(ValueError):
                sandbox.verify_device(bad, guard)


class Limits(unittest.TestCase):
    def test_no_unified_hierarchy_no_start(self):
        with (
            TemporaryDirectory() as folder,
            patch.object(resources, "BASE", Path(folder)),
            patch.object(runtime, "approved_mounts", return_value=[]),
            patch("subprocess.Popen") as spawn,
            self.assertRaisesRegex(ValueError, "cgroup v2"),
        ):
            sandbox.selftest({"render": "renderD128"})
        spawn.assert_not_called()

    def test_existing_group_is_never_touched(self):
        with TemporaryDirectory() as folder, patch.object(resources, "BASE", Path(folder)):
            root = Path(folder)
            (root / "cgroup.controllers").touch()
            leaf = root / "test/archweft-renderD128"
            leaf.mkdir(parents=True)
            with (
                patch.dict(
                    os.environ,
                    ARCHWEFT_CGROUP=str(leaf.parent),
                    ARCHWEFT_MEMORY_MIB="128",
                    ARCHWEFT_PIDS="16",
                ),
                self.assertRaises(Hold),
                resources.group("renderD128"),
            ):
                self.fail()
            self.assertTrue(leaf.exists())

    def test_limit_events_and_cleanup_timeout(self):
        with TemporaryDirectory() as folder:
            leaf = Path(folder)
            (leaf / "memory.events").write_text("max 0\noom_kill 0\n")
            (leaf / "pids.events").write_text("max 1\n")
            with self.assertRaisesRegex(Hold, "pids"):
                resources.sample(leaf)
            (leaf / "pids.events").write_text("max 0\n")
            (leaf / "memory.peak").write_text("1234")
            self.assertEqual(resources.sample(leaf), {"memory_peak": 1234})
            (leaf / "cgroup.events").write_text("populated 1\n")
            with patch.object(resources, "CLEANUP_SECONDS", 0), self.assertRaises(Hold):
                resources.drain(leaf)
            self.assertEqual((leaf / "cgroup.kill").read_text(), "1")


class RealBubblewrap(unittest.TestCase):
    def test_staged_smoke_with_simulated_controllers(self):
        # Real launch shim and Bubblewrap, but neither a real cgroup nor a GPU.
        with TemporaryDirectory() as folder:
            leaf = Path(folder)
            (leaf / "memory.events").write_text("max 0\noom_kill 0\n")
            (leaf / "pids.events").write_text("max 0\n")
            (leaf / "cgroup.events").write_text("populated 0\n")
            with (
                patch.object(resources, "group", return_value=nullcontext(leaf)),
                patch.object(runtime, "approved_mounts", side_effect=runtime.smoke_mounts),
            ):
                result = sandbox.selftest({"render": "renderD128"})
            self.assertEqual((leaf / "cgroup.procs").read_text(), "0")
            self.assertEqual(result, {"isolation": "passed", "model_run": False})

    def test_duplicate_response_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate JSON field"):
            sandbox._invoke(b"""print('{"payload":1,"payload":2}')""", {}, 10)

    def test_private_files_and_environment(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, GH_TOKEN="synthetic"):
            markers = [Path(folder) / kind for kind in ("test", "credentials", "scorer", "limits")]
            for p in markers:
                p.write_bytes(b"private")
            script = b"""import os,sys,json
req=json.load(sys.stdin)
assert req['allowed']=='ok'
assert 'GH_TOKEN' not in os.environ
assert not any(os.path.exists(p) for p in req['private'])
assert not os.path.exists('/usr/bin/sh')
assert not os.path.exists('/dev/kfd')
assert os.statvfs('/worker.py').f_flag & os.ST_RDONLY
assert os.statvfs('/usr/bin/python3').f_flag & os.ST_RDONLY
assert not os.path.exists('/tmp/marker')
open('/tmp/marker','w').close()
print(json.dumps({'ok':True}))
"""
            request = {"private": [str(p) for p in markers], "allowed": "ok"}
            for _ in range(2):
                self.assertEqual(sandbox._invoke(script, request, 10)[0], {"ok": True})
            self.assertTrue(all(p.read_bytes() == b"private" for p in markers))

    def test_timeout_reaps_forked_child(self):
        # Observe only this fixture's process tree, using pidfds to avoid PID reuse.
        spawn = subprocess.Popen
        observed = []

        def observe(args, **kwargs):
            proc = spawn(args, **kwargs)
            if "/usr/bin/bwrap" not in args:
                return proc
            deadline = time.monotonic() + 0.6
            while time.monotonic() < deadline:
                pid = proc.pid
                try:
                    children = []
                    while True:
                        path = Path(f"/proc/{pid}/task/{pid}/children")
                        row = path.read_text().split()
                        if not row:
                            break
                        pid = int(row[0])
                        children.append(pid)
                    workers = [
                        c
                        for c in children
                        if Path(f"/proc/{c}/comm").read_text().startswith("python")
                    ]
                    if len(workers) >= 2:
                        observed.extend(os.pidfd_open(child) for child in children)
                        break
                except (FileNotFoundError, ProcessLookupError):
                    break
                time.sleep(0.01)
            return proc

        try:
            with (
                patch("subprocess.Popen", side_effect=observe),
                self.assertRaisesRegex(Hold, "worker timeout"),
            ):
                sandbox._invoke(b"import os,time\nos.fork()\ntime.sleep(6)", {}, 1)
            self.assertGreaterEqual(len(observed), 3)
            for fd in observed:
                self.assertTrue(select.select([fd], [], [], 1)[0])
        finally:
            for fd in observed:
                os.close(fd)
