"""Host-owned, bounded JSON receipts and durable replacement."""

import json
import os
import hashlib
import shutil
import fcntl
from contextlib import contextmanager

MIB = 1024**2
CAP = 8 * MIB


class Hold(Exception):
    pass


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def dump(v):
    return json.dumps(v, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def get(p):
    return json.loads(p.read_bytes())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def usage(root):
    return root.stat().st_blocks * 512 + sum(p.lstat().st_blocks * 512 for p in root.rglob("*"))


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(root, path, raw):
    require(
        path.parent.resolve().is_relative_to(root.resolve()) and not path.is_symlink(),
        "cross-root write",
    )
    tmp = root / ".pending"
    tmp.unlink(missing_ok=True)
    with tmp.open("xb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    for d in {root, path.parent}:
        sync_directory(d)


def preflight(root, cost, cfg):
    require(type(cost) is int and cost >= 0, "reservation")
    if usage(root) + cost + 65536 > cfg["quota_mib"] * MIB:
        raise Hold("disk quota")
    if shutil.disk_usage(root).free < cfg["reserve_mib"] * MIB + cost + 65536:
        raise Hold("disk reserve")


@contextmanager
def writer(root):
    require(not root.is_symlink(), "linked pool")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Hold("another pool writer") from exc
        require(not any(p.is_symlink() for p in root.rglob("*")), "linked state")
        yield
    finally:
        os.close(fd)


def commit(root, path, state, cfg):
    raw = dump(dict(state=state, digest=sha(dump(state))))
    require(len(raw) <= CAP, "record cap")
    preflight(root, len(raw), cfg)
    atomic(root, path, raw)


def read(path):
    require(not path.is_symlink() and path.is_file() and path.stat().st_size <= CAP, "record")
    row = get(path)
    require(row["digest"] == sha(dump(row["state"])), "receipt integrity")
    return row["state"]
