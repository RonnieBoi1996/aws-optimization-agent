"""Shadow-mode output: out/<run_id>/ with JSON for machines and markdown for you."""

from __future__ import annotations

import json
from pathlib import Path

from optimizer.safety.scrub import scrub


def _money(v: float) -> str:
    """Format a monthly cost delta compactly.

    Args:
        v: Monthly cost change in USD.

    Returns:
        Text such as "-$3.20/mo".
    """
    return f"-${abs(v):,.2f}/mo" if v < 0 else f"+${v:,.2f}/mo"


def _proposal_md(p: dict, heading: str) -> list[str]:
    """Format one proposal as a Markdown section.

    Args:
        p: The proposal dict.
        heading: Section heading prefix.

    Returns:
        The Markdown lines.
    """
    impact = p["estimated_impact"]
    lines = [
        f"### {heading}: {p['change_summary']}",
        "",
        f"- **Resource:** `{p['resource_arn']}`",
        f"- **Service:** {p['service']}" + (f" · **Stack:** `{p['iac_repo']}/{p['iac_path']}`" if p.get("iac_path") else " · **unmanaged** (no IaC tags)"),
        f"- **Impact:** {_money(impact['monthly_cost_delta_usd'])} · **Risk:** {p['risk_level']} · "
        f"**Reversible:** {'yes' if p['reversible'] else 'no'}" + (" · **Snapshot first**" if p["requires_snapshot"] else ""),
        f"- **Why:** {p['rationale']}",
        f"- **What you give up:** {p['what_you_give_up']}",
        "",
        "| Evidence | Value | Window | Tool |",
        "| --- | --- | --- | --- |",
    ]
    for e in p["evidence"]:
        val = f"{e['value']} {e.get('unit') or ''}".strip()
        lines.append(f"| {e['metric']} | {val} | {e['window_start'][:10]} → {e['window_end'][:10]} | {e['source_tool']} |")
    return lines + [""]


def _decisions_md(proposals: list[dict], decisions: list[dict], human: list[dict], status: dict[str, str]) -> list[str]:
    """Format the decisions table (rule outcome, human answer, result).

    Args:
        proposals: The proposals.
        decisions: Rule decisions.
        human: Human answers.
        status: Proposal ID -> final status.

    Returns:
        The Markdown lines.
    """
    by_id = {d["proposal_id"]: d for d in decisions}
    answered = {pid: h for h in human for pid in h["proposal_ids"]}
    lines = ["## Decisions (rule engine, then you)", "",
             "| Proposal | Resource | Rule | Rule outcome | Your answer | Result |",
             "| --- | --- | --- | --- | --- | --- |"]
    for p in proposals:
        d, h = by_id.get(p["id"]), answered.get(p["id"])
        if d is None:
            continue
        you = "" if h is None else h["choice"] + (" (override)" if h["override"] else "") + (f": {h['note']}" if h["note"] else "")
        lines.append(f"| {p['id']} | `{p['resource_arn'].split(':')[-1]}` | {d['rule']} | "
                     f"{d['outcome']}: {d['reason']} | {you} | **{status.get(p['id'], '?')}** |")
    if any(v == "pending" for v in status.values()):
        lines += ["", "*pending* = escalated, but this run had no human gate (`--no-gate` or an eval)."]
    return lines + [""]


# Synthesis results that leave the work to a person, however they came about.
CHANGE_LABELS = {"manual": "**needs a manual change**", "gave_up": "**needs a manual change**"}


def render_summary(run_id: str, proposals: list[dict], unmanaged: list[dict], rejected: list[dict],
                   agent_stop: str, usage_table: str, skipped: list[dict] | None = None,
                   changes: list[dict] | None = None, decisions: list[dict] | None = None,
                   human: list[dict] | None = None, status: dict[str, str] | None = None) -> str:
    """Render the run's summary.md.

    Args:
        run_id: Run ID.
        proposals: Valid proposals.
        unmanaged: Findings on resources not managed by Terraform.
        rejected: Proposals the validator rejected.
        agent_stop: Why the agents stopped.
        usage_table: Token usage table.
        skipped: Resources the agents deliberately skipped.
        changes: Synthesis results.
        decisions: Rule decisions.
        human: Human answers.
        status: Proposal ID -> final status.

    Returns:
        The Markdown summary.
    """
    skipped, changes = skipped or [], changes or []
    total = sum(p["estimated_impact"]["monthly_cost_delta_usd"] for p in proposals)
    lines = [
        f"# Optimizer run {run_id} (shadow mode)",
        "",
        f"- **Proposals (managed):** {len(proposals)}, estimated {_money(total)}",
        f"- **Unmanaged findings:** {len(unmanaged)} (no IaC tags, never turned into PRs)",
        f"- **Rejected by validation:** {len(rejected)}",
        f"- **Looked at, not proposed:** {len(skipped)}",
        f"- **Agent finished:** {agent_stop}",
        "",
        "Nothing was changed. These are proposals only.",
        "",
    ]
    if decisions:
        lines += _decisions_md(proposals, decisions, human or [], status or {})
    if proposals:
        lines += ["## Proposals", ""]
        for i, p in enumerate(proposals, 1):
            lines += _proposal_md(p, f"P{i}")
    if unmanaged:
        lines += ["## Unmanaged findings", ""]
        for i, p in enumerate(unmanaged, 1):
            lines += _proposal_md(p, f"U{i}")
    if rejected:
        lines += ["## Rejected", "", "| Resource | Reason |", "| --- | --- |"]
        lines += [f"| `{r.get('resource_arn') or '?'}` | {r['reason']} |" for r in rejected]
        lines.append("")
    if skipped:
        lines += ["## Looked at, not proposed (agent's reasons)", "", "| Resource | Reason |", "| --- | --- |"]
        lines += [f"| `{s['resource_arn']}` | {s['reason']} |" for s in skipped]
        lines.append("")
    if changes:
        lines += ["## Terraform changes (dry run: nothing was pushed)", "",
                  "| Proposal | Result | Stack | Plan scope / reason |", "| --- | --- | --- | --- |"]
        for c in changes:
            scope = ", ".join(f"`{x['address']}` {'/'.join(x['actions'])}" for x in c.get("plan_changes") or [])
            reason = " ".join((c.get("reason") or "").split()).replace("|", "\\|")  # one table row, whatever it holds
            lines.append(f"| {c['proposal_id']} | {CHANGE_LABELS.get(c['status'], c['status'])} | {c.get('stack', '')} "
                         f"| {scope or reason} |")
        lines += ["", "Files: `changes/<proposal>/` (change.diff, manifest.json, pr_description.md). "
                  "To open one as a PR: `optimizer pr --run-id <run> --proposal <proposal>`.", ""]
    lines += ["## Token usage", "", "```text", usage_table, "```", ""]
    return scrub("\n".join(lines))


def write_outputs(out_dir: Path, run_id: str, proposals: list[dict], unmanaged: list[dict],
                  rejected: list[dict], agent_stop: str, usage_table: str,
                  skipped: list[dict] | None = None, changes: list[dict] | None = None,
                  decisions: list[dict] | None = None, human: list[dict] | None = None,
                  status: dict[str, str] | None = None) -> Path:
    """Write the run's JSON files and summary.md to out/<run_id>/, scrubbed.

    Args:
        out_dir: The out/ directory.
        run_id: Run ID.
        proposals: Valid proposals.
        unmanaged: Findings on resources not managed by Terraform.
        rejected: Proposals the validator rejected.
        agent_stop: Why the agents stopped.
        usage_table: Token usage table.
        skipped: Resources the agents deliberately skipped.
        changes: Synthesis results.
        decisions: Rule decisions.
        human: Human answers.
        status: Proposal ID -> final status.

    Returns:
        The run's output folder.
    """
    folder = out_dir / run_id
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in (("proposals", proposals), ("unmanaged", unmanaged), ("rejected", rejected),
                       ("skipped", skipped or []), ("decisions", {"rules": decisions or [], "human": human or [],
                                                                   "status": status or {}})):
        (folder / f"{name}.json").write_text(scrub(json.dumps(data, indent=2, default=str)), encoding="utf-8")
    (folder / "summary.md").write_text(
        render_summary(run_id, proposals, unmanaged, rejected, agent_stop, usage_table, skipped, changes,
                       decisions, human, status),
        encoding="utf-8")
    return folder
