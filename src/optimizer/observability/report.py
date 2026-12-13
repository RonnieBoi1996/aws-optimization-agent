"""`optimizer report`: the nine numbers from section 10, from runs/*.jsonl.

    uv run optimizer report                       # last 30 days of runs
    uv run optimizer report --days 7 --github     # + CI outcomes of the agent's PRs
    AWS_PROFILE=view-only uv run optimizer report --cloudtrail   # + metric 6

Only real runs count (`optimizer run`, scheduled runs pulled with `fetch-runs`):
replay evals and tests are left out, so they don't skew acceptance or spend.

Realized savings (metric 5) can't be measured by the tool itself: put them in
runs/realized.yaml when you know them, e.g. from the bill a month later:

    cost-20261202T072207Z-934bd3-001: -0.09     # proposal id: realized USD/month
"""

from __future__ import annotations

import json
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from optimizer.evaluation.live import run_time_from_id


@dataclass
class Run:
    run_id: str
    events: list[dict] = field(default_factory=list)

    def kind(self, k: str) -> list[dict]:
        """Get this run's events of one kind.

        Args:
            k: Event kind.

        Returns:
            The matching events, in order.
        """
        return [e for e in self.events if e.get("kind") == k]

    @property
    def mode(self) -> str | None:
        """The run's mode from its run_start event (e.g. live or replay).

        Returns:
            The mode, or None if the run never started.
        """
        starts = self.kind("run_start")
        return starts[0].get("mode") if starts else None


def load_runs(runs_dir: Path, days: int, include_replay: bool = False, now: datetime | None = None) -> list[Run]:
    """Load the run logs from the last `days` days.

    Args:
        runs_dir: Directory with run JSONL logs.
        days: How far back to look.
        include_replay: Also include replay-eval runs.
        now: Current time, injectable for tests.

    Returns:
        The runs, oldest first.
    """
    since = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    runs = []
    for path in sorted(runs_dir.glob("*.jsonl")):
        try:
            if run_time_from_id(path.stem) < since:
                continue
        except ValueError:
            continue  # not a run log
        run = Run(path.stem, [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()])
        if run.mode is None or (run.mode == "replay" and not include_replay):
            continue
        runs.append(run)
    return runs


def _pct(n: float, d: float) -> str:
    """Format a ratio as "percent (n/d)".

    Args:
        n: Numerator.
        d: Denominator.

    Returns:
        The text, or "n/a (0)" when d is 0.
    """
    return f"{n / d:.0%} ({n:g}/{d:g})" if d else "n/a (0)"


def _saving(delta: float) -> str:
    """Cost deltas are negative for savings; show them the way people say them.

    Args:
        delta: Monthly cost delta in USD.

    Returns:
        Text such as "$3.20/month saved".
    """
    return f"${-delta:,.2f}/month saved" if delta < 0 else f"${delta:,.2f}/month" if delta else "$0.00/month"


def _status(run: Run) -> dict[str, str]:
    """Final status per proposal, like graph._final_status, from the log.

    Args:
        run: The run.

    Returns:
        Proposal ID -> approved, dropped, rejected, snoozed or pending.
    """
    status = {d["proposal_id"]: {"approve": "approved", "drop": "dropped", "escalate": "pending"}[d["outcome"]]
              for d in run.kind("rule_decision")}
    for h in run.kind("human_decision"):
        ids = h["proposal_ids"]
        picked = {"approve": ids, "a": ids[:1], "b": ids[1:2]}.get(h["choice"], [])
        for pid in ids:
            status[pid] = "snoozed" if h["choice"] == "snooze" else "approved" if pid in picked else "rejected"
    return status


def compute(runs: list[Run], realized: dict[str, float] | None = None) -> dict:
    """Compute the report metrics over a set of runs.

    Args:
        runs: The runs.
        realized: Proposal ID -> realized monthly USD delta, from runs/realized.yaml.

    Returns:
        Metric name -> values (failure rates, acceptance, savings, tokens and more).
    """
    realized = realized or {}
    m: dict = {"runs": len(runs)}

    # 1. run failure rate
    failed = sum(bool(r.kind("run_failed")) for r in runs)
    m["run_failures"] = {"failed": failed, "total": len(runs),
                         "agent_errors": sum(len(r.kind("agent_failed")) for r in runs)}

    # 2. validation failures (and invented ARNs among them)
    props = sum(len(r.kind("proposal")) + len(r.kind("unmanaged_finding")) for r in runs)
    rejected = [v for r in runs for v in r.kind("validation_failure")]
    m["validation"] = {"rejected": len(rejected), "submitted": props + len(rejected),
                       "not_found": sum("not found" in v.get("reason", "") for v in rejected),
                       "reasons": Counter(v.get("reason", "?").split(":")[0] for v in rejected).most_common(5)}

    # 3. acceptance per agent, 5. estimated (and realized) savings of accepted proposals
    per_agent: dict[str, Counter] = defaultdict(Counter)
    est = real = 0.0
    for r in runs:
        status = _status(r)
        impact = {p["id"]: p.get("estimated_impact", {}).get("monthly_cost_delta_usd", 0) for p in r.kind("proposal")}
        for pid, s in status.items():
            per_agent[pid.split("-", 1)[0]][s] += 1
            if s == "approved":
                est += impact.get(pid, 0)
                real += realized.get(pid, 0)
    m["acceptance"] = {a: dict(c) for a, c in sorted(per_agent.items())}
    m["savings"] = {"estimated_usd_month": round(est, 2), "realized_usd_month": round(real, 2) if realized else None}

    # 4. human override rate per rule
    by_rule: dict[str, Counter] = defaultdict(Counter)
    for r in runs:
        for h in r.kind("human_decision"):
            if h.get("override") is not None:
                by_rule[h["rule"]]["decided"] += 1
                by_rule[h["rule"]]["overridden"] += bool(h["override"])
    m["overrides"] = {k: dict(v) for k, v in sorted(by_rule.items())}

    # 7. spend per run (the last usage record of each run: run_end, or run_paused)
    spend = []
    for r in runs:
        usage = next((e.get("usage") for e in reversed(r.events) if e.get("kind") in ("run_end", "run_paused", "run_failed")
                      and e.get("usage")), None)
        if usage:
            spend.append(sum(a.get("est_usd", 0) for a in usage.values()))
    m["spend"] = {"runs": len(spend), "total_usd": round(sum(spend), 4),
                  "mean_usd": round(sum(spend) / len(spend), 4) if spend else None,
                  "max_usd": round(max(spend), 4) if spend else None}

    # 8. prompt-cache hit ratio per agent
    tok: dict[str, Counter] = defaultdict(Counter)
    for r in runs:
        for c in r.kind("llm_call"):
            t = tok[c.get("agent", "?")]
            t["input"] += c.get("input_tokens") or 0
            t["write"] += c.get("cache_creation_input_tokens") or 0
            t["read"] += c.get("cache_read_input_tokens") or 0
    m["cache"] = {a: round(t["read"] / (t["input"] + t["write"] + t["read"]), 3) if sum(t.values()) else None
                  for a, t in sorted(tok.items())}
    return m


# --------------------------------------------------------------------------- #
# 9. CI outcomes of the agent's PRs (GitHub, read-only, through `gh`)
# --------------------------------------------------------------------------- #

def pipeline_outcomes(repos: list[str], gh=None) -> dict:
    """Per CI step (fmt, validate, tflint, checkov, plan, scope-guard): failures / runs,
    over every PR from an optimizer/ branch.

    Args:
        repos: Repositories (owner/name) to check.
        gh: Function that calls a GitHub API path and returns JSON (defaults to `gh api`).

    Returns:
        CI step -> failure and run counts.
    """
    gh = gh or (lambda path: json.loads(subprocess.run(["gh", "api", path], check=True, capture_output=True,
                                                         text=True).stdout))
    steps: dict[str, Counter] = defaultdict(Counter)
    prs = 0
    for repo in repos:
        for pr in gh(f"repos/{repo}/pulls?state=all&per_page=100"):
            if not pr["head"]["ref"].startswith("optimizer/"):
                continue
            prs += 1
            for check in gh(f"repos/{repo}/commits/{pr['head']['sha']}/check-runs?per_page=100")["check_runs"]:
                step = check["name"].split(" (")[0]
                if step in ("detect", "comment", "required") or check.get("conclusion") in (None, "skipped"):
                    continue
                steps[step]["runs"] += 1
                steps[step]["failed"] += check["conclusion"] not in ("success", "neutral")
    return {"prs": prs, "steps": {k: dict(v) for k, v in sorted(steps.items())}}


# --------------------------------------------------------------------------- #
# Rendering + CLI
# --------------------------------------------------------------------------- #

def render(m: dict, days: int, writes: dict | None, pipeline: dict | None) -> str:
    """Format the report metrics as Markdown.

    Args:
        m: Metrics from compute.
        days: Days the report covers.
        writes: CloudTrail write-audit result, if run.
        pipeline: CI step outcomes, if fetched.

    Returns:
        The Markdown report.
    """
    L = [f"# Optimizer report: last {days} days", "", f"Runs: {m['runs']} (replay evals and tests excluded)", ""]
    rf = m["run_failures"]
    L += [f"1. **Run failure rate:** {_pct(rf['failed'], rf['total'])}; agent errors inside runs: {rf['agent_errors']}"]
    v = m["validation"]
    L += [f"2. **Validation failure rate:** {_pct(v['rejected'], v['submitted'])}; invented or deleted ARNs: "
          f"{v['not_found']}" + ("; top reasons: " + ", ".join(f"{r} ({n})" for r, n in v["reasons"]) if v["reasons"] else "")]
    L += ["3. **Acceptance per agent** (approved by a rule or by you, of everything decided):"]
    for a, c in m["acceptance"].items():
        L += [f"   - {a}: {_pct(c.get('approved', 0), sum(c.values()))} · " + ", ".join(f"{k} {n}" for k, n in sorted(c.items()))]
    if not m["acceptance"]:
        L += ["   - no decisions yet"]
    L += ["4. **Human override rate per rule:**"]
    L += [f"   - {rule}: {_pct(c.get('overridden', 0), c['decided'])}" for rule, c in m["overrides"].items()] or \
         ["   - no human decisions yet"]
    s = m["savings"]
    L += [f"5. **Savings of approved proposals:** estimated {_saving(s['estimated_usd_month'])}; realized "
          + (_saving(s["realized_usd_month"]) if s["realized_usd_month"] is not None
             else "not tracked yet (runs/realized.yaml)")]
    if writes is None:
        L += ["6. **Write calls by optimizer-agent-read:** not checked (add --cloudtrail, as AWS_PROFILE=view-only)"]
    else:
        L += [f"6. **Write calls by optimizer-agent-read:** **{writes['succeeded']}** succeeded (must be 0), "
              f"{writes['denied']} denied"]
    sp = m["spend"]
    L += [f"7. **Spend per run:** mean ${sp['mean_usd'] or 0:.4f}, max ${sp['max_usd'] or 0:.4f}, "
          f"total ${sp['total_usd']:.4f} over {sp['runs']} runs"]
    L += ["8. **Prompt-cache hit ratio per agent:** " + (", ".join(
        f"{a} {r:.0%}" for a, r in m["cache"].items() if r is not None) or "no model calls")]
    if pipeline is None:
        L += ["9. **Pipeline outcomes for agent PRs:** not checked (add --github)"]
    else:
        L += [f"9. **Pipeline outcomes for agent PRs** ({pipeline['prs']} PRs), failures per step: " + (", ".join(
            f"{k} {_pct(c.get('failed', 0), c['runs'])}" for k, c in pipeline["steps"].items()) or "no checks yet")]
    return "\n".join(L) + "\n"


def run_report(days: int, github: bool, cloudtrail: bool, include_replay: bool = False) -> int:
    """Handle `optimizer report`: compute, print and save the report.

    Args:
        days: How far back to look.
        github: Include CI outcomes of the agent's PRs.
        cloudtrail: Include a CloudTrail write audit.
        include_replay: Include replay-eval runs.

    Returns:
        Exit code: 1 if the agent role made a successful write call, else 0.
    """
    from optimizer.core.config import load_config
    config = load_config()
    runs_dir = config.resolve(config.paths.runs_dir)
    realized_path = runs_dir / "realized.yaml"
    realized = {str(k): float(v) for k, v in (yaml.safe_load(realized_path.read_text()) or {}).items()} \
        if realized_path.exists() else {}
    m = compute(load_runs(runs_dir, days, include_replay), realized)

    writes = None
    if cloudtrail:
        import boto3

        from optimizer.ops.audit import audit, split
        session = boto3.Session()
        regions = [config.aws.region, "us-east-1"]
        ok, denied = split(audit(lambda r: session.client("cloudtrail", region_name=r), regions, days))
        writes = {"succeeded": len(ok), "denied": len(denied)}
    pipeline = None
    if github:
        repos = [f"{config.github.owner}/{r}" for r in config.github.targets]
        pipeline = pipeline_outcomes(repos)

    text = render(m, days, writes, pipeline)
    out = config.resolve(config.paths.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"report-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.md"
    path.write_text(text, encoding="utf-8")
    print(text + f"\nSaved: {path}")
    return 1 if writes and writes["succeeded"] else 0


# --------------------------------------------------------------------------- #
# CI: what the scheduled run may print in a PUBLIC log (counts only)
# --------------------------------------------------------------------------- #

def public_summary(runs_dir: Path) -> str:
    """For the public Actions log and job summary: numbers only. No ARNs, resource
    names, account ID or reasons: everything else is in the sealed artifact.

    Args:
        runs_dir: Directory with run JSONL logs.

    Returns:
        The counts-only Markdown summary of the newest run.
    """
    logs = sorted(runs_dir.glob("*.jsonl"))
    if not logs:
        return "No run log was written (the run failed before it started; details are in the sealed artifact)."
    run = Run(logs[-1].stem, [json.loads(x) for x in logs[-1].read_text(encoding="utf-8").splitlines() if x.strip()])
    status = Counter(_status(run).values())
    per_agent = Counter(p.get("agent", "?") for p in run.kind("proposal"))
    usage = next((e.get("usage") for e in reversed(run.events) if e.get("usage")), {}) or {}
    rules = Counter(d["rule"] for d in run.kind("rule_decision"))
    lines = [
        f"Run {run.run_id}: " + ("FAILED" if run.kind("run_failed") else "finished"),
        f"- proposals: {sum(per_agent.values())} (" + ", ".join(f"{a} {n}" for a, n in sorted(per_agent.items())) + ")",
        f"- unmanaged findings: {len(run.kind('unmanaged_finding'))}, rejected by validation: "
        f"{len(run.kind('validation_failure'))}, agent errors: {len(run.kind('agent_failed'))}",
        "- decisions: " + (", ".join(f"{s} {n}" for s, n in sorted(status.items())) or "none"),
        "- rules: " + (", ".join(f"{r} {n}" for r, n in sorted(rules.items())) or "none"),
        f"- model spend: ${sum(a.get('est_usd', 0) for a in usage.values()):.4f}",
        "",
        "Full results are in the `sealed-results` artifact (encrypted). Open them with `optimizer fetch-runs`.",
    ]
    return "\n".join(lines)
