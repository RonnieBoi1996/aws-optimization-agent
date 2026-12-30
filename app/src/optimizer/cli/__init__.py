"""Command-line entry point: `uv run optimizer <command>`.

Each module here owns one group of subcommands:
  run_cmds    run, resume, pr          (an optimization run and its pull requests)
  eval_cmds   eval                     (live sandbox eval, replay scenarios)
  ops_cmds    report, audit-writes, monitoring, ingest, ledger, keygen, seal,
              ci-summary, fetch-runs, smoke
A module exposes add_parsers(sub) and handle(args, parser) -> exit code, or None
when the command isn't one of its own.
"""

from __future__ import annotations

import argparse
import sys

from optimizer.cli import eval_cmds, ops_cmds, run_cmds

GROUPS = (run_cmds, eval_cmds, ops_cmds)


def main(argv: list[str] | None = None) -> int:
    """Entry point for the `optimizer` command: parse arguments and dispatch to a command group.

    Args:
        argv: Command-line arguments (defaults to sys.argv).

    Returns:
        The process exit code.
    """
    parser = argparse.ArgumentParser(prog="optimizer")
    sub = parser.add_subparsers(dest="command", required=True)
    for group in GROUPS:
        group.add_parsers(sub)
    args = parser.parse_args(argv)
    try:
        for group in GROUPS:
            code = group.handle(args, parser)
            if code is not None:
                return code
    except RuntimeError as e:  # setup problems (credentials, identity, budget): one clear line
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 2


__all__ = ["main"]

if __name__ == "__main__":
    sys.exit(main())
