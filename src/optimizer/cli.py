"""Command-line entry point: `uv run optimizer <command>`.

Subcommands are added milestone by milestone.
"""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="optimizer")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("smoke", help="Call Haiku twice and print prompt-cache stats")
    run = sub.add_parser("run", help="Analyze the account, decide with the rules and you, write changes to out/")
    run.add_argument("--dry-run", dest="dry_run", action="store_true", default=True,
                     help="Write outputs to out/ only (default)")
    run.add_argument("--no-dry-run", dest="dry_run", action="store_false",
                     help="Also open a PR for each APPROVED change (by a rule or by you). "
                          "You still review and merge every PR")
    run.add_argument("--no-synth", dest="synthesize", action="store_false",
                     help="Skip writing Terraform changes (saves one Sonnet loop per proposal)")
    run.add_argument("--no-gate", dest="gate", action="store_false",
                     help="Don't ask about escalations; leave them 'pending' (nothing escalated is synthesized)")
    res = sub.add_parser("resume", help="Continue a paused run: answer the decisions still waiting")
    res.add_argument("--run-id", required=True)
    pr = sub.add_parser("pr", help="Open a GitHub PR for ONE synthesized change you picked")
    pr.add_argument("--run-id", required=True)
    pr.add_argument("--proposal", required=True, help="Proposal ID, e.g. cost-<run_id>-001")

    ev = sub.add_parser("eval", help="Score a run against the seeded sandbox (evals/cases.yaml), "
                                     "or --replay recorded scenarios (evals/replay/, no AWS)")
    ev.add_argument("--run-id", help="Run to score (default: the newest in out/)")
    ev.add_argument("--run", dest="run_first", action="store_true",
                    help="Do a fresh shadow run first, then score it (costs a few cents)")
    ev.add_argument("--replay", action="store_true",
                    help="Run the agents on recorded scenarios in evals/replay/ instead of AWS "
                         "(no AWS credentials needed; ~$0.10 of model calls per scenario run)")
    ev.add_argument("--scenario", action="append", metavar="ID",
                    help="With --replay: only this scenario (repeatable). Default: all")
    ev.add_argument("--repeat", type=int, default=1, metavar="N",
                    help="With --replay: run each scenario N times to see how stable the answers are")
    ev.add_argument("--gate", action="store_true",
                    help="With --replay: answer the escalations yourself (try the human gate without AWS)")

    args = parser.parse_args(argv)
    try:
        if args.command == "smoke":
            from optimizer.smoke import run_smoke  # lazy: needs network + API key
            return run_smoke()
        if args.command == "run":
            if not args.dry_run and not args.synthesize:
                parser.error("--no-dry-run needs synthesis (it opens PRs for the written changes)")
            from optimizer.run import execute_run
            execute_run(synthesize=args.synthesize, gate=args.gate, open_prs=not args.dry_run)
            return 0
        if args.command == "resume":
            from optimizer.run import resume_run
            return resume_run(args.run_id)
        if args.command == "pr":
            from optimizer.run import open_pr
            return open_pr(args.run_id, args.proposal)
        if args.command == "eval" and args.replay:
            if args.run_id or args.run_first:
                parser.error("--replay can't be combined with --run-id or --run")
            if not 1 <= args.repeat <= 10:
                parser.error("--repeat must be between 1 and 10")
            from optimizer.replay import run_replay
            return run_replay(args.scenario, args.repeat, args.gate)
        if args.command == "eval":
            if args.scenario or args.repeat != 1 or args.gate:
                parser.error("--scenario, --repeat and --gate only apply with --replay")
            from optimizer.evals import run_eval
            return run_eval(args.run_id, args.run_first)  # exit 1 = a false positive or a miss
    except RuntimeError as e:  # setup problems (credentials, identity, budget): one clear line
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
