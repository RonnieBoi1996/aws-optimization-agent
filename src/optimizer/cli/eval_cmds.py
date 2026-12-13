"""`optimizer eval`: score a live sandbox run, or replay recorded scenarios (no AWS)."""

from __future__ import annotations


def add_parsers(sub) -> None:
    """Register the `eval` command.

    Args:
        sub: The argparse subparsers object to add to.
    """
    ev = sub.add_parser("eval", help="Score a run against the seeded sandbox (evals/live/cases.yaml), "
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


def handle(args, parser) -> int | None:
    """Run the `eval` command (live scoring or replay).

    Args:
        args: Parsed command-line arguments.
        parser: The top-level parser, used to report usage errors.

    Returns:
        The exit code if this module handled the command, otherwise None.
    """
    if args.command != "eval":
        return None
    if args.replay:
        if args.run_id or args.run_first:
            parser.error("--replay can't be combined with --run-id or --run")
        if not 1 <= args.repeat <= 10:
            parser.error("--repeat must be between 1 and 10")
        from optimizer.evaluation.replay import run_replay
        return run_replay(args.scenario, args.repeat, args.gate)
    if args.scenario or args.repeat != 1 or args.gate:
        parser.error("--scenario, --repeat and --gate only apply with --replay")
    from optimizer.evaluation.live import run_eval
    return run_eval(args.run_id, args.run_first)  # exit 1 = a false positive or a miss
