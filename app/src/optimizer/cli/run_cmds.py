"""`optimizer run`, `resume` and `pr`: an optimization run and its pull requests."""

from __future__ import annotations

import argparse


def _agent_list(text: str) -> list[str]:
    """`--agents iam,cost` -> ["iam", "cost"]. Unknown names are an error, not silently skipped,
    so a typo can't turn into "ran fewer agents than you thought".

    Args:
        text: Comma-separated agent names.

    Returns:
        The agent names, in order.

    Raises:
        argparse.ArgumentTypeError: If a name is not a known agent.
    """
    from typing import get_args

    from optimizer.core.schemas import AgentName
    known = get_args(AgentName)
    names = list(dict.fromkeys(n.strip() for n in text.split(",") if n.strip()))  # dedupe, keep order
    if not names:
        raise argparse.ArgumentTypeError("give at least one agent")
    if bad := [n for n in names if n not in known]:
        raise argparse.ArgumentTypeError(f"unknown agent(s): {', '.join(bad)}. Choose from: {', '.join(known)}")
    return names


def add_parsers(sub) -> None:
    """Register the `run`, `resume` and `pr` commands.

    Args:
        sub: The argparse subparsers object to add to.
    """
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
    run.add_argument("--agents", type=_agent_list, metavar="NAMES",
                     help="Comma-separated agents to run this time, e.g. iam or cost,latency "
                          "(default: `agents` in config.yaml). Conflicts are only found between agents that ran")
    res = sub.add_parser("resume", help="Continue a paused run: answer the decisions still waiting")
    res.add_argument("--run-id", required=True)
    pr = sub.add_parser("pr", help="Open a GitHub PR for ONE synthesized change you picked")
    pr.add_argument("--run-id", required=True)
    pr.add_argument("--proposal", required=True, help="Proposal ID, e.g. cost-<run_id>-001")


def handle(args, parser) -> int | None:
    """Run the `run`, `resume` or `pr` command.

    Args:
        args: Parsed command-line arguments.
        parser: The top-level parser, used to report usage errors.

    Returns:
        The exit code if this module handled the command, otherwise None.
    """
    if args.command == "run":
        if not args.dry_run and not args.synthesize:
            parser.error("--no-dry-run needs synthesis (it opens PRs for the written changes)")
        from optimizer.agent_orchestration.run import execute_run
        execute_run(synthesize=args.synthesize, gate=args.gate, open_prs=not args.dry_run, agents=args.agents)
        return 0
    if args.command == "resume":
        from optimizer.agent_orchestration.run import resume_run
        return resume_run(args.run_id)
    if args.command == "pr":
        from optimizer.agent_orchestration.run import open_pr
        return open_pr(args.run_id, args.proposal)
    return None
