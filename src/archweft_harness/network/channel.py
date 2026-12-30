"""An anonymous, short-lived capability for one learning Worker."""

import socket
import subprocess
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from archweft_tools import web

from .. import runtime
from ..records import Hold, decode, dump, require

ENTRY = (
    "import sys; sys.path.insert(0,'/app'); "
    "from archweft_harness.network.broker import serve; serve()"
)


def broker_args(limits):
    # The mock service itself has no external route, Worker data or GPU access.
    root = Path(__file__).resolve().parents[1]
    args = [
        "/usr/bin/bwrap",
        "--die-with-parent",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--new-session",
        "--clearenv",
        "--cap-drop",
        "ALL",
        *runtime.smoke_mounts(),
    ]
    for name in (
        "__init__.py",
        "records.py",
        "network/__init__.py",
        "network/broker.py",
        "network/policy.py",
        "network/practice.py",
        "network/provider.py",
        "network/pages.py",
    ):
        args += ["--ro-bind", str(root / name), "/app/archweft_harness/" + name]
    return [
        *args,
        "--dev",
        "/dev",
        "--remount-ro",
        "/dev",
        "--remount-ro",
        "/",
        "--chdir",
        "/",
        "--",
        "/usr/bin/python3",
        "-ISB",
        "-c",
        ENTRY,
        dump(asdict(limits)).decode(),
    ]


def sdk_args(fd, max_results):
    root = Path(web.__file__).resolve().parent
    args = ["--setenv", "ARCHWEFT_SEARCH_FD", str(fd)]
    args.extend(("--setenv", "ARCHWEFT_SEARCH_MAX_RESULTS", str(max_results)))
    for name in ("__init__.py", "web.py"):
        args += ["--ro-bind", str(root / name), "/sdk/archweft_tools/" + name]
    return args


def finish(proc):
    try:
        audit, _ = proc.communicate(timeout=1)
    except subprocess.TimeoutExpired as exc:
        raise Hold("search broker did not exit") from exc
    require(proc.returncode == 0 and 0 < len(audit) <= 4096, "search broker failed")
    return decode(audit)


@contextmanager
def session(limits):
    if limits is None:
        yield None, None
        return
    client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with client, server:
        proc = subprocess.Popen(
            broker_args(limits),
            stdin=server,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"LANG": "C.UTF-8"},
            start_new_session=True,
        )
        try:
            server.close()
            yield client, proc
        finally:
            client.close()
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=1)
