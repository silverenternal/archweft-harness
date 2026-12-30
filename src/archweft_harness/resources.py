"""One delegated cgroup v2 leaf per active device, never the host's own group."""

import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

from .records import MIB, Hold, require

BASE = Path("/sys/fs/cgroup")
CLEANUP_SECONDS = 5


def _limit(key):
    value = os.environ.get(key, "")
    require(value.isascii() and value.isdecimal() and int(value) > 0, f"invalid {key}")
    return int(value)


def _empty(leaf):
    return "populated 0" in (leaf / "cgroup.events").read_text().splitlines()


def drain(leaf):
    if not _empty(leaf):
        (leaf / "cgroup.kill").write_text("1")
        deadline = time.monotonic() + CLEANUP_SECONDS
        while not _empty(leaf):
            if time.monotonic() >= deadline:
                raise Hold("worker group still populated")
            time.sleep(0.05)


@contextmanager
def group(render, *, browser=False):
    require(re.fullmatch(r"renderD[0-9]+", render), "render node")
    require((BASE / "cgroup.controllers").is_file(), "unified cgroup v2 required")
    parent = Path(os.environ.get("ARCHWEFT_CGROUP", ""))
    require(
        parent.is_relative_to(BASE) and parent != BASE and parent.resolve(strict=True) == parent,
        "delegated cgroup required",
    )
    prefix = "ARCHWEFT_BROWSER_" if browser else "ARCHWEFT_"
    limits = {
        "memory.max": _limit(prefix + "MEMORY_MIB") * MIB,
        "pids.max": _limit(prefix + "PIDS"),
    }
    leaf = parent / (("archweft-browser-" if browser else "archweft-") + render)
    # A stale leaf blocks admission after a host crash. Never kill an existing group.
    try:
        leaf.mkdir()
    except FileExistsError as exc:
        raise Hold("device group busy or pending inspection") from exc
    try:
        for key, value in limits.items():
            control = leaf / key
            require(control.is_file(), f"missing {key} controller")
            control.write_text(str(value))
            require(int(control.read_text()) == value, f"unapplied {key}")
        require(os.access(leaf / "cgroup.kill", os.W_OK), "cgroup.kill required")
        yield leaf
    finally:
        drain(leaf)
        leaf.rmdir()


def launch_args(leaf, args):
    # A tiny trusted launcher joins before exec. No preexec_fn or post-spawn migration race.
    join = (
        "import os,sys\n"
        "with open(sys.argv[1], 'w') as f: f.write('0')\n"
        "os.execv(sys.argv[2], sys.argv[2:])\n"
    )
    return ["/usr/bin/python3", "-ISB", "-c", join, str(leaf / "cgroup.procs"), *args]


def sample(leaf):
    result = {}
    for kind in ("memory", "pids"):
        peak = leaf / (kind + ".peak")
        if peak.exists():
            result[kind + "_peak"] = int(peak.read_text())
        events = (leaf / (kind + ".events")).read_text().splitlines()
        counters = dict(row.split() for row in events)
        if int(counters.get("oom_kill", "0")) or int(counters.get("max", "0")):
            raise Hold(f"worker {kind} limit reached")
    return result
