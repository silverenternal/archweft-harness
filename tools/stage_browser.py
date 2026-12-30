"""Build a dedicated offline browser tree on Ubuntu x86-64. Run as an ordinary user."""

import argparse
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path


def stage(root):
    if os.getuid() == 0 or platform.machine() != "x86_64":
        raise SystemExit("Use an unprivileged Ubuntu x86-64 account")
    if (
        not root.is_absolute()
        or root.resolve() != root
        or not (root / "opt/python/playwright").is_dir()
    ):
        raise SystemExit("Expected dedicated absolute path with opt/python/playwright")
    if {p.name for p in root.iterdir()} != {"opt"}:
        raise SystemExit("Stage a fresh directory containing only opt")
    python = Path("/usr/bin/python3")
    stdlib = Path("/usr/lib") / python.resolve().name
    shells = list(
        (root / "opt/browsers").glob("chromium_headless_shell-*/**/chrome-headless-shell")
    )
    if len(shells) != 1 or not (root / "opt/python/playwright/driver/node").is_file():
        raise SystemExit("Expected exactly one Playwright headless shell and driver")
    (root / "usr/bin").mkdir(parents=True)
    shutil.copyfile(python, root / "usr/bin/python3")
    (root / "usr/bin/python3").chmod(0o755)
    shutil.copytree(
        stdlib,
        root / stdlib.relative_to("/"),
        ignore=shutil.ignore_patterns("__pycache__", "config-*", "sitecustomize.py"),
    )
    shutil.copytree("/usr/share/fonts/truetype/dejavu", root / "usr/share/fonts/dejavu")
    (root / "etc/fonts").mkdir(parents=True)
    (root / "etc/fonts/fonts.conf").write_text(
        "<fontconfig><dir>/usr/share/fonts</dir><cachedir>/tmp/fonts</cachedir></fontconfig>"
    )
    # Inspect ELF headers without running the staged programs or resolving host search paths.
    lib = Path("/usr/lib/x86_64-linux-gnu")
    dest = root / "lib/x86_64-linux-gnu"
    dest.mkdir(parents=True)
    (root / "lib64").mkdir()
    loader = "ld-linux-x86-64.so.2"
    shutil.copy2(lib / loader, root / "lib64" / loader)
    queue = [
        python,
        shells[0],
        root / "opt/python/playwright/driver/node",
        *root.rglob("*.so"),
        *root.rglob("*.so.1"),
    ]
    while queue:
        binary = queue.pop()
        info = subprocess.check_output(
            ["/usr/bin/readelf", "-d", str(binary)], text=True, env={"LC_ALL": "C"}
        )
        for name in re.findall(r"\(NEEDED\).*\[(.*?)\]", info):
            if not re.fullmatch(r"lib[A-Za-z0-9_.+-]+|ld-linux-x86-64\.so\.2", name):
                raise ValueError("unexpected library name")
            if (dest / name).exists() or (shells[0].parent / name).is_file():
                continue
            source = lib / name
            if not source.is_file():
                raise SystemExit(f"Missing system library {name} required by {binary.name}")
            shutil.copy2(source, dest / name)
            queue.append(source)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    stage(parser.parse_args().root)
