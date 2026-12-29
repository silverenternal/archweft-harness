"""Host-owned, bounded JSON receipts and durable replacement."""

import fcntl
import hashlib
import json
import math
import os
import shutil
import stat
from contextlib import contextmanager

MIB = 1024**2
CAP = 8 * MIB


class Hold(Exception):
    pass


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def valid_target(domain, target):
    if domain == "tensor":
        if type(target) not in (int, float):
            return False
        try:
            return math.isfinite(target)
        except OverflowError:
            return False
    return type(target) is str and (
        len(target.encode()) == 16 if domain == "code" else bool(target.strip())
    )


def dump(v):
    return json.dumps(v, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def decode(raw):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "duplicate JSON field")
        return obj

    def invalid(_):
        raise ValueError("non-finite JSON number")

    def finite(token):
        number = float(token)
        require(math.isfinite(number), "non-finite JSON number")
        return number

    return json.loads(
        raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid, parse_float=finite
    )


def unlinked(path):
    require(not any(p.is_symlink() for p in (path, *path.parents)), "linked path")


def input_bytes(path, limit):
    # Pin every directory during descent, including the parent of the final file.
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor or ".", flags)
    try:
        for name in path.parent.parts:
            if name == path.anchor:
                continue
            child = os.open(name, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        require(stat.S_ISREG(os.lstat(path.name, dir_fd=directory).st_mode), "invalid file")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "invalid input file")
        require(0 < info.st_size <= limit, "input size")
        data = f.read(info.st_size + 1)
        require(len(data) == info.st_size, "input changed")
        return data


def get(p):
    return decode(input_bytes(p, 2 * CAP))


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
    unlinked(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Hold("another pool writer") from exc
        for p in root.rglob("*"):
            info = p.lstat()
            require(
                stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
                "linked or special state",
            )
        yield
    finally:
        os.close(fd)


def commit(root, path, state, cfg):
    raw = dump({"state": state, "digest": sha(dump(state))})
    require(len(raw) <= CAP, "record cap")
    preflight(root, len(raw), cfg)
    atomic(root, path, raw)


def read(path):
    row = decode(input_bytes(path, CAP))
    require(row["digest"] == sha(dump(row["state"])), "receipt integrity")
    return row["state"]
