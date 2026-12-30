"""No implicit daemon, retry, model discovery or network access."""

import argparse
from pathlib import Path

from . import allocation, credit, harness, runtime, sandbox
from .records import MIB, dump, get, input_bytes
from .replay import Replay


def main():
    parser = argparse.ArgumentParser(prog="archweft-harness")
    commands = parser.add_subparsers(dest="cmd", required=True)
    probe = commands.add_parser("selftest", help="device-free namespace check")
    probe.add_argument("--staged", metavar="RENDER", help="probe approved runtime and cgroup")
    probe.add_argument("--web", action="store_true", help="test the five offline v2 operations")
    probe.add_argument(
        "--online", action="store_true", help="use Python.org for the browser probe"
    )
    mode = probe.add_mutually_exclusive_group()
    mode.add_argument("--browser", action="store_true", help="probe Playwright route")
    mode.add_argument("--search", action="store_true", help="exercise offline mock search")
    mode.add_argument("--practice", type=int, metavar="SEED", help="exercise tool discovery")
    commands.add_parser("inventory", help="hash a staged runtime").add_argument("root", type=Path)
    replay = commands.add_parser("replay", help="simulate credit, population and slots offline")
    replay.add_argument("scenario", type=Path)
    replay.add_argument("--credit", type=Path, required=True, help="harness policy TOML")
    for action in ("validate", "simulate", "step", "status", "recover"):
        sub = commands.add_parser(action)
        if action not in ("validate", "simulate"):
            sub.add_argument("pool", type=Path)
        if action != "status":
            sub.add_argument("plan", type=Path)
        if action in ("validate", "simulate", "step"):
            modes = sub.add_mutually_exclusive_group()
            modes.add_argument("--allocation", type=Path, help="host allocation and scores JSON")
            modes.add_argument(
                "--credit", type=Path, help="opt in to whole-job credit accounting (TOML)"
            )
            sub.add_argument(
                "--scores", type=Path, help="trusted lineage scores JSON for --credit"
            )
        if action == "simulate":
            sub.add_argument(
                "--steps", type=int, default=20, help="maximum jobs to replay (1..100)"
            )
        if action == "step":
            sub.add_argument("worker", type=Path)
        if action in ("step", "simulate"):
            sub.add_argument(
                "--pause-lineage",
                action="append",
                default=[],
                metavar="NAME",
                help="skip this lineage for this command only (repeatable)",
            )
    args = parser.parse_args()
    if args.cmd == "selftest":
        policy = {"render": args.staged} if args.staged is not None else None
        if args.online and not args.browser:
            parser.error("--online requires --browser")
        if args.browser:
            if args.web:
                parser.error("--browser and --web select different routes")
            out = sandbox.browser_selftest(policy, online=args.online)
        elif args.web:
            out = sandbox.web_selftest(args.practice, policy)
        elif args.practice is not None:
            out = sandbox.practice_selftest(args.practice, policy)
        elif args.search:
            out = sandbox.search_selftest(policy)
        else:
            out = sandbox.selftest(policy)
    elif args.cmd == "inventory":
        out = runtime.inventory(args.root)
    elif args.cmd == "replay":
        try:
            out = Replay(credit.load(args.credit), get(args.scenario)).run()
        except (ValueError, OSError) as error:
            parser.error(str(error))
    elif args.cmd == "status":
        out = harness.status(args.pool)
    elif args.cmd == "recover":
        out = harness.recover(args.pool, get(args.plan))
    else:
        plan = get(args.plan)
        allocation_policy = None
        credits = None
        if bool(args.credit) != bool(args.scores):
            parser.error("--credit and --scores must be provided together")
        if args.credit:
            try:
                harness.prepare(plan)
                credits = credit.bind(
                    credit.load(args.credit), get(args.scores), plan["policy"]["caps"]
                )
                if credits.config["scheduler"]["slots"] != 1:
                    parser.error("multiple slots require replay")
                policy = credits.config["credit"]
                if all(
                    j["limit_ms"] * policy["credit_per_ms"] > policy["total_credit"]
                    for j in plan["jobs"]
                ):
                    parser.error("credit_capacity_exceeded")
            except (ValueError, OSError) as error:
                parser.error(f"--credit: {error}")
        if args.allocation is not None:
            try:
                allocation_policy = allocation.parse(get(args.allocation), plan["policy"]["caps"])
            except (ValueError, OSError) as error:
                parser.error(f"--allocation: {error}")
        if args.cmd == "validate":
            data = harness.prepare(plan)
            out = {"plan": data["plan"], "jobs": len(data["book"]["queue"])}
            if credits:
                out.update(
                    credit_sha256=credits.digest,
                    scores_sha256=credits.scores_digest,
                    weight_units=credits.units,
                )
            if allocation_policy:
                out.update(
                    weights=allocation_policy.weights, allocation_sha256=allocation_policy.digest
                )
        elif args.cmd == "simulate":
            out = harness.simulate(
                plan,
                allocation=allocation_policy,
                paused=args.pause_lineage,
                steps=args.steps,
                credits=credits,
            )
        else:
            out = harness.step(
                args.pool,
                plan,
                input_bytes(args.worker, MIB),
                paused=args.pause_lineage,
                allocation=allocation_policy,
                credits=credits,
            )
    print(dump(out).decode())


if __name__ == "__main__":
    main()
