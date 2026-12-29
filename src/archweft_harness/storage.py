"""Compressed content-addressed state with a bounded integrity-checked reader."""

import json
import re
import zlib

from .records import CAP, atomic, dump, input_bytes, preflight, require, sha, sync_directory

SLICE = CAP // 32


def inflate(encoded, limit):
    dec = zlib.decompressobj()
    try:
        data = dec.decompress(encoded, limit + 1)
    except zlib.error as exc:
        raise ValueError("invalid object compression") from exc
    require(len(data) <= limit and dec.eof and not dec.unused_data, "invalid block")
    return data


def block(root, key):
    require(isinstance(key, str) and re.fullmatch("[a-f0-9]{64}", key), "invalid object key")
    folder = root / "objects"
    path = folder / key
    require(not folder.is_symlink() and not path.is_symlink(), "linked object")
    return path


def load(root, manifest):
    chunks = manifest["chunks"]
    require(type(chunks) is list and 0 < len(chunks) <= 32, "object count")
    raw = bytearray()
    for key in chunks:
        path = block(root, key)
        require(
            path.is_file() and path.stat().st_size <= SLICE + 4096, "missing or oversized object"
        )
        data = input_bytes(path, SLICE + 4096)
        require(sha(data) == key, "object integrity")
        raw.extend(inflate(data, SLICE))
    require(sha(raw) == manifest["digest"], "manifest integrity")
    return json.loads(raw)


def save(root, state, cfg):
    raw = dump(state)
    require(len(raw) <= CAP, "state cap")
    folder = root / "objects"
    require(not folder.is_symlink(), "linked object store")
    chunks = []
    new = {}
    for pos in range(0, len(raw), SLICE):
        data = zlib.compress(raw[pos : pos + SLICE])
        key = sha(data)
        chunks.append(key)
        if not block(root, key).exists():
            new[key] = data
    unit = os_unit(root)
    preflight(
        root, sum(((len(v) + unit - 1) // unit) * unit for v in new.values()) + unit * 3, cfg
    )
    folder.mkdir(exist_ok=True)
    for key, data in new.items():
        atomic(root, block(root, key), data)
    manifest = {"chunks": chunks, "digest": sha(raw)}
    require(load(root, manifest) == state, "readback")
    return manifest


def os_unit(root):
    import os

    return os.statvfs(root).f_frsize


def collect(root, manifests):
    """Call under exclusive lock after the book containing all live pins is durable."""
    live = set()
    for m in manifests:
        load(root, m)
        live.update(m["chunks"])
    folder = root / "objects"
    if folder.exists():
        for path in folder.iterdir():
            if re.fullmatch("[0-9a-f]{64}", path.name) and path.name not in live:
                path.unlink()
        sync_directory(folder)
