"""No implicit daemon, retry, model discovery or network access."""

import argparse
from pathlib import Path

from . import harness, runtime, sandbox
from .records import MIB, dump, get, input_bytes


def main():
    parser = argparse.ArgumentParser(prog="archweft-harness")
    commands = parser.add_subparsers(dest="cmd", required=True)
    probe = commands.add_parser("selftest", help="device-free namespace check")
    probe.add_argument("--staged", metavar="RENDER", help="probe approved runtime and cgroup")
    mode = probe.add_mutually_exclusive_group()
    mode.add_argument("--search", action="store_true", help="exercise offline mock search")
    mode.add_argument("--practice", type=int, metavar="SEED", help="exercise tool discovery")
    commands.add_parser("inventory", help="hash a staged runtime").add_argument("root", type=Path)
    for action in ("validate", "step", "status", "recover"):
        sub = commands.add_parser(action)
        if action != "validate":
            sub.add_argument("pool", type=Path)
        if action != "status":
            sub.add_argument("plan", type=Path)
        if action == "step":
            sub.add_argument("worker", type=Path)
    args = parser.parse_args()
    if args.cmd == "selftest":
        policy = {"render": args.staged} if args.staged is not None else None
        if args.practice is not None:
            out = sandbox.practice_selftest(args.practice, policy)
        elif args.search:
            out = sandbox.search_selftest(policy)
        else:
            out = sandbox.selftest(policy)
    elif args.cmd == "inventory":
        out = runtime.inventory(args.root)
    elif args.cmd == "status":
        out = harness.status(args.pool)
    elif args.cmd == "recover":
        out = harness.recover(args.pool, get(args.plan))
    elif args.cmd == "validate":
        data = harness.prepare(get(args.plan))
        out = {"plan": data["plan"], "jobs": len(data["book"]["queue"])}
    else:
        out = harness.step(args.pool, get(args.plan), input_bytes(args.worker, MIB))
    print(dump(out).decode())


if __name__ == "__main__":
    main()
