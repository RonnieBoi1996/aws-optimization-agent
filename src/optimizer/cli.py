"""Command-line entry point: `uv run optimizer <command>`.

Subcommands are added milestone by milestone.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone


def _agent_list(text: str) -> list[str]:
    """`--agents iam,cost` -> ["iam", "cost"]. Unknown names are an error, not silently skipped,
    so a typo can't turn into "ran fewer agents than you thought"."""
    from typing import get_args

    from optimizer.schemas import AgentName
    known = get_args(AgentName)
    names = list(dict.fromkeys(n.strip() for n in text.split(",") if n.strip()))  # dedupe, keep order
    if not names:
        raise argparse.ArgumentTypeError("give at least one agent")
    if bad := [n for n in names if n not in known]:
        raise argparse.ArgumentTypeError(f"unknown agent(s): {', '.join(bad)}. Choose from: {', '.join(known)}")
    return names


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
    run.add_argument("--agents", type=_agent_list, metavar="NAMES",
                     help="Comma-separated agents to run this time, e.g. iam or cost,latency "
                          "(default: `agents` in config.yaml). Conflicts are only found between agents that ran")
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

    rep = sub.add_parser("report", help="The section-10 metrics over recent runs (runs/*.jsonl)")
    rep.add_argument("--days", type=int, default=30)
    rep.add_argument("--github", action="store_true", help="Also: CI outcomes of the agent's PRs (uses gh)")
    rep.add_argument("--cloudtrail", action="store_true",
                     help="Also: write calls by the agent role (run as AWS_PROFILE=view-only)")
    rep.add_argument("--include-replay", action="store_true", help="Count replay evals too")
    aud = sub.add_parser("audit-writes", help="CloudTrail: write calls by optimizer-agent-read (must be 0)")
    aud.add_argument("--days", type=int, default=7)
    aud.add_argument("--since", type=lambda v: datetime.fromisoformat(v).astimezone(timezone.utc),
                     help="Ignore events before this time (ISO, e.g. 2026-11-26T00:00:00Z)")
    mon = sub.add_parser("monitoring", help="Local Grafana + Postgres + Tempo (monitoring/): up, down, status")
    mon.add_argument("action", choices=["up", "down", "status"])
    ing = sub.add_parser("ingest", help="Load runs/*.jsonl into the monitoring DB (also automatic after runs)")
    ing.add_argument("--github", action="store_true", help="Also: the agent's PRs (merged, applied, CI steps)")
    led = sub.add_parser("ledger", help="Decision memory (rule R0): show it, or sync it now")
    led.add_argument("action", choices=["show", "sync"])
    sub.add_parser("keygen", help="Create the key that opens scheduled runs' results; prints the public key")
    sl = sub.add_parser("seal", help="(CI) Encrypt runs/ and out/ with the public key in $RESULTS_PUBLIC_KEY")
    sl.add_argument("--out", required=True)
    sub.add_parser("ci-summary", help="(CI) Counts-only summary of the newest run, safe for a public log")
    fr = sub.add_parser("fetch-runs", help="Download and open the scheduled runs' sealed results (uses gh)")
    fr.add_argument("--limit", type=int, default=20)

    args = parser.parse_args(argv)
    try:
        if args.command == "smoke":
            from optimizer.smoke import run_smoke  # lazy: needs network + API key
            return run_smoke()
        if args.command == "run":
            if not args.dry_run and not args.synthesize:
                parser.error("--no-dry-run needs synthesis (it opens PRs for the written changes)")
            from optimizer.run import execute_run
            execute_run(synthesize=args.synthesize, gate=args.gate, open_prs=not args.dry_run, agents=args.agents)
            return 0
        if args.command == "resume":
            from optimizer.run import resume_run
            return resume_run(args.run_id)
        if args.command == "report":
            from optimizer.report import run_report
            return run_report(args.days, args.github, args.cloudtrail, args.include_replay)
        if args.command == "audit-writes":
            from optimizer.audit import run_audit
            return run_audit(args.days, args.since)
        if args.command in ("monitoring", "ingest"):
            from optimizer.config import load_config
            from optimizer.monitoring import ingest, run_monitoring
            cfg = load_config()
            if args.command == "monitoring":
                return run_monitoring(args.action, cfg)
            print(f"Ingested: {ingest(cfg, github=args.github)}")
            return 0
        if args.command == "ledger":
            from optimizer import ledger
            from optimizer.config import load_config
            cfg = load_config()
            if args.action == "sync":
                print(f"Ledger synced: {ledger.sync(cfg)} entries "
                      f"(s3://{ledger.bucket_name(cfg)}/{ledger.LEDGER_KEY})")
                return 0
            entries = ledger.build(cfg.resolve(cfg.paths.runs_dir), ledger.github_prs(cfg))
            print(ledger.prompt_text(entries, datetime.now(timezone.utc), cfg.ledger)
                  or "Nothing decided yet (or everything has expired).")
            return 0
        if args.command == "keygen":
            from optimizer.seal import DEFAULT_KEY, keygen
            pub = keygen()
            print(f"Private key: {DEFAULT_KEY} (mode 600; never share it, never commit it)\n")
            print("Public key (safe to publish; scripts/github_setup.sh shadow sets it as a repo variable):\n")
            print(pub)
            return 0
        if args.command == "seal":
            import os
            from pathlib import Path

            from optimizer.config import REPO_ROOT
            from optimizer.seal import seal
            pub = os.environ.get("RESULTS_PUBLIC_KEY", "")
            if "BEGIN PUBLIC KEY" not in pub:
                print("error: RESULTS_PUBLIC_KEY is not set: refusing to store results unencrypted", file=sys.stderr)
                return 1
            Path(args.out).write_bytes(seal([REPO_ROOT / "runs", REPO_ROOT / "out"], pub))
            return 0
        if args.command == "ci-summary":
            from optimizer.config import load_config
            from optimizer.report import public_summary
            cfg = load_config()
            print(public_summary(cfg.resolve(cfg.paths.runs_dir)))
            return 0
        if args.command == "fetch-runs":
            from optimizer.config import REPO_ROOT, load_config
            from optimizer.seal import fetch_runs
            cfg = load_config()
            got = fetch_runs(f"{cfg.github.owner}/aws-optimization-agent", REPO_ROOT, args.limit)
            print(f"Opened {len(got)} scheduled run(s) into runs/ and out/" + (f": {got}" if got else ""))
            from optimizer.ledger import auto_sync
            from optimizer.monitoring import auto_ingest
            auto_sync(cfg)
            auto_ingest(cfg)
            return 0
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
