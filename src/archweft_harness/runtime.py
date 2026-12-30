"""Read-only mounts for the fixed smoke test and the operator's staged runtime."""

import hashlib
import os
import re
import stat
import subprocess
from pathlib import Path

from .records import dump, require


def smoke_mounts():
    """Use only the trusted system interpreter, its stdlib and shared libraries."""
    python = Path("/usr/bin/python3").resolve(strict=True)
    require(python.parent == Path("/usr/bin"), "unexpected interpreter")
    require(re.fullmatch(r"python3\.\d+", python.name), "system python version")
    stdlib = Path("/usr/lib") / python.name
    require(stdlib.is_dir() and not stdlib.is_symlink(), "system stdlib")
    args = ["--ro-bind", str(python), "/usr/bin/python3", "--ro-bind", str(stdlib), str(stdlib)]
    # Never run ldd on a Worker or a supplied binary.
    result = subprocess.run(
        ["/usr/bin/ldd", str(python)],
        env={"PATH": "/usr/bin", "LC_ALL": "C"},
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    require("not found" not in result.stdout, "missing python library")
    for path in re.findall(r"(?:^|\s)(/[^\s]+)\s+\(", result.stdout):
        src = Path(path).resolve(strict=True)
        require(
            src.is_file() and any(src.is_relative_to(d) for d in ("/usr/lib", "/usr/lib64")),
            "unexpected python library",
        )
        # Preserve the loader's actual destination, including /lib64 on Ubuntu.
        args.extend(("--ro-bind", str(src), path))
    return args


def inventory(root):
    """Hash an immutable, operator-staged tree, including its exact path set."""
    require(root.is_absolute() and root.resolve(strict=True) == root, "runtime path")
    require(root != Path("/") and root.is_dir(), "dedicated runtime required")
    digest = hashlib.sha256()
    count = 0

    def visit(folder):
        nonlocal count
        for path in sorted(folder.iterdir()):
            rel = path.relative_to(root)
            info = path.lstat()
            mode = info.st_mode
            require(rel.parts[0] in {"usr", "opt", "lib", "lib64", "etc"}, "runtime layout")
            require("archweft_harness" not in rel.parts, "host code in runtime")
            if stat.S_ISDIR(mode):
                value = "directory"
                visit(path)
            elif stat.S_ISREG(mode):
                require(info.st_nlink == 1, "runtime hardlink")
                with path.open("rb") as f:
                    value = hashlib.file_digest(f, "sha256").hexdigest()
                count += 1
            elif stat.S_ISLNK(mode):
                target = path.readlink()
                require(
                    not target.is_absolute() and path.resolve(strict=True).is_relative_to(root),
                    "runtime symlink",
                )
                value = str(target)
            else:
                raise ValueError("special file in runtime")
            digest.update(dump([str(rel), mode, value]) + b"\n")

    visit(root)
    require((root / "usr/bin/python3").is_file(), "missing runtime interpreter")
    return {
        "sha256": digest.hexdigest(),
        "files": count,
        "mounts": sorted("/" + p.name for p in root.iterdir()),
    }


def approved_mounts(variable="ARCHWEFT_RUNTIME"):
    root = Path(os.environ.get(variable, ""))
    expected = os.environ.get(variable + "_SHA256", "")
    require(re.fullmatch("[a-f0-9]{64}", expected), "missing runtime approval")
    require(inventory(root)["sha256"] == expected, "runtime drift")
    args = []
    for child in sorted(root.iterdir()):
        dest = "/" + child.name
        if child.is_symlink():
            args.extend(("--symlink", str(child.readlink()), dest))
        else:
            require(child.is_dir(), "runtime layout")
            args.extend(("--ro-bind", str(child), dest))
    return args
