"""No implicit daemon, retry, model discovery or network access."""

import argparse
from pathlib import Path
from . import harness, sandbox
from .records import dump, get


def main():
    parser = argparse.ArgumentParser(prog="archweft-harness")
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("selftest", help="device-free namespace check")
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
        out = sandbox.selftest()
    elif args.cmd == "status":
        out = harness.status(args.pool)
    elif args.cmd == "recover":
        out = harness.recover(args.pool, get(args.plan))
    elif args.cmd == "validate":
        data = harness.prepare(get(args.plan))
        out = dict(plan=data["plan"], jobs=len(data["book"]["queue"]))
    else:
        out = harness.step(args.pool, get(args.plan), args.worker.read_bytes())
    print(dump(out).decode())


if __name__ == "__main__":
    main()
