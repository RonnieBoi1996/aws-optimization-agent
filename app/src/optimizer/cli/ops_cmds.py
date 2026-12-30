"""Operations commands: reports and audits, monitoring, the decision ledger,
encrypted CI results, and the model smoke test."""

from __future__ import annotations

import sys
from datetime import datetime, timezone


def add_parsers(sub) -> None:
    """Register the operational commands (smoke, report, ledger, audit, seal and others).

    Args:
        sub: The argparse subparsers object to add to.
    """
    sub.add_parser("smoke", help="Call Haiku twice and print prompt-cache stats")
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


def handle(args, parser) -> int | None:
    """Run one of the operational commands.

    Args:
        args: Parsed command-line arguments.
        parser: The top-level parser, used to report usage errors.

    Returns:
        The exit code if this module handled the command, otherwise None.
    """
    if args.command == "smoke":
        from optimizer.ops.smoke import run_smoke  # lazy: needs network + API key
        return run_smoke()
    if args.command == "report":
        from optimizer.observability.report import run_report
        return run_report(args.days, args.github, args.cloudtrail, args.include_replay)
    if args.command == "audit-writes":
        from optimizer.ops.audit import run_audit
        return run_audit(args.days, args.since)
    if args.command in ("monitoring", "ingest"):
        from optimizer.core.config import load_config
        from optimizer.observability.monitoring import ingest, run_monitoring
        cfg = load_config()
        if args.command == "monitoring":
            return run_monitoring(args.action, cfg)
        print(f"Ingested: {ingest(cfg, github=args.github)}")
        return 0
    if args.command == "ledger":
        from optimizer.arbitration import ledger
        from optimizer.core.config import load_config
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
        from optimizer.ops.seal import DEFAULT_KEY, keygen
        pub = keygen()
        print(f"Private key: {DEFAULT_KEY} (mode 600; never share it, never commit it)\n")
        print("Public key (safe to publish; scripts/github_setup.sh shadow sets it as a repo variable):\n")
        print(pub)
        return 0
    if args.command == "seal":
        import os
        from pathlib import Path

        from optimizer.core.config import PROJECT_ROOT
        from optimizer.ops.seal import seal
        pub = os.environ.get("RESULTS_PUBLIC_KEY", "")
        if "BEGIN PUBLIC KEY" not in pub:
            print("error: RESULTS_PUBLIC_KEY is not set: refusing to store results unencrypted", file=sys.stderr)
            return 1
        Path(args.out).write_bytes(seal([PROJECT_ROOT / "runs", PROJECT_ROOT / "out"], pub))
        return 0
    if args.command == "ci-summary":
        from optimizer.core.config import load_config
        from optimizer.observability.report import public_summary
        cfg = load_config()
        print(public_summary(cfg.resolve(cfg.paths.runs_dir)))
        return 0
    if args.command == "fetch-runs":
        from optimizer.arbitration.ledger import auto_sync
        from optimizer.core.config import PROJECT_ROOT, load_config
        from optimizer.observability.monitoring import auto_ingest
        from optimizer.ops.seal import fetch_runs
        cfg = load_config()
        got = fetch_runs(f"{cfg.github.owner}/aws-optimization-agent", PROJECT_ROOT, args.limit)
        print(f"Opened {len(got)} scheduled run(s) into runs/ and out/" + (f": {got}" if got else ""))
        auto_sync(cfg)
        auto_ingest(cfg)
        return 0
    return None
