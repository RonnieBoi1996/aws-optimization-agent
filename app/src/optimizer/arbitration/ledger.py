"""The decision ledger: what was already decided, so it isn't suggested again (rule R0).

Why a ledger and not RAG: "you rejected resize_up on this function" is an exact
lookup by (resource, change_kind), and the answer must be the same every time. A
similarity search is fuzzy, and arbitration in this project is deterministic code.

Where entries come from (nobody types them):
  - your gate answers (human_decision events in runs/*.jsonl):
      rejected ("don't" / the side you didn't pick / "neither")  -> suppressed suppress_days
      snoozed                                                      -> suppressed snooze_days
  - the agent PRs on GitHub (branch optimizer/<proposal id>):
      open -> suppressed while open; merged -> suppress_days; closed unmerged -> rejected
Approvals without a PR aren't entries: they're your backlog and keep being proposed.

A suppressed suggestion comes back early if its evidence moved a lot: the saving
grew cost_change_ratio times, or the P99 it fixes got p99_worse_fraction worse.

Where it lives: one S3 object (terraform/infra/ledger.tf). `optimizer ledger sync` (run on
its own after runs) compiles it locally and uploads it as optimizer-ledger-writer;
the agent role can read that one object, so scheduled CI runs use it too. Entries
are structured fields only (no model-written text, no notes) and still reach the
agents as untrusted data. The worst a bad ledger can do is hide a proposal.
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from optimizer.core.config import Config, LedgerConfig
from optimizer.core.schemas import ChangeKind, Proposal

log = logging.getLogger(__name__)

LEDGER_KEY = "ledger/ledger.json"
Decision = Literal["rejected", "snoozed", "pr_open", "pr_merged"]


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resource_arn: str
    change_kind: ChangeKind
    decision: Decision
    decided_at: datetime
    proposal_id: str
    agent: str
    pr: str | None = None                     # "owner/repo#12"
    monthly_cost_delta_usd: float | None = None
    current_p99_ms: float | None = None


def bucket_name(config: Config) -> str:
    """Name of the S3 bucket that stores the decision ledger.

    Args:
        config: Loaded optimizer config.

    Returns:
        The bucket name.
    """
    return f"optimizer-ledger-{config.aws.account_id}-{config.aws.region}"


# --------------------------------------------------------------------------- #
# Building it (pure, from run logs + PR states)
# --------------------------------------------------------------------------- #

def _entry(p: dict, decision: Decision, when: str, pr: str | None = None) -> Entry | None:
    """Turn a proposal and its outcome into a ledger entry.

    Args:
        p: The proposal as logged (a dict).
        decision: What happened to it (e.g. rejected, merged, pr_open).
        when: ISO timestamp of the decision.
        pr: PR reference, if a PR was opened.

    Returns:
        The Entry, or None for old proposals without a change_kind.
    """
    if not p.get("change_kind"):  # proposals from before change_kind existed can't be matched exactly
        return None
    imp = p.get("estimated_impact") or {}
    return Entry(resource_arn=p["resource_arn"], change_kind=p["change_kind"], decision=decision,
                 decided_at=when, proposal_id=p["id"], agent=p.get("agent", p["id"].split("-", 1)[0]), pr=pr,
                 monthly_cost_delta_usd=imp.get("monthly_cost_delta_usd"), current_p99_ms=p.get("current_p99_ms"))


def build(runs_dir: Path, prs: list[dict] | None = None) -> list[Entry]:
    """prs: [{"proposal_id", "repo", "number", "state": open|merged|closed, "updated_at"}].

    Compiles ledger entries from local run logs and GitHub PR states.

    Args:
        runs_dir: Directory with the run JSONL logs.
        prs: PR info dicts, as above.

    Returns:
        The latest Entry per resource and change kind.
    """
    proposals: dict[str, dict] = {}
    found: list[Entry] = []
    for path in sorted(runs_dir.glob("*.jsonl")):
        events = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
        start = next((e for e in events if e.get("kind") == "run_start"), {})
        if start.get("mode") == "replay":
            continue  # recorded scenarios aren't your account
        for e in events:
            if e.get("kind") == "proposal":
                proposals[e["id"]] = e
        for h in (e for e in events if e.get("kind") == "human_decision"):
            ids, choice = h["proposal_ids"], h["choice"]
            picked = {"approve": ids, "a": ids[:1], "b": ids[1:2]}.get(choice, [])
            for pid in ids:
                if pid in picked or pid not in proposals:
                    continue
                if (ent := _entry(proposals[pid], "snoozed" if choice == "snooze" else "rejected", h["ts"])):
                    found.append(ent)
    for pr in prs or []:
        if (p := proposals.get(pr["proposal_id"])) is None:
            continue
        decision = {"open": "pr_open", "merged": "pr_merged", "closed": "rejected"}[pr["state"]]
        if (ent := _entry(p, decision, pr["updated_at"], f"{pr['repo']}#{pr['number']}")):
            found.append(ent)
    # The newest decision per (resource, change_kind) wins: re-approving later replaces a rejection.
    latest: dict[tuple[str, str], Entry] = {}
    for ent in sorted(found, key=lambda x: x.decided_at):
        latest[(ent.resource_arn, ent.change_kind)] = ent
    return sorted(latest.values(), key=lambda x: (x.resource_arn, x.change_kind))


def github_prs(config: Config, gh=None) -> list[dict]:
    """List the optimizer's PRs in every target repo.

    Args:
        config: Loaded optimizer config.
        gh: Function that calls a GitHub API path and returns JSON (defaults to `gh api`).

    Returns:
        One dict per optimizer PR: proposal_id, repo, number, state, updated_at.
    """
    gh = gh or (lambda path: json.loads(subprocess.run(["gh", "api", path], check=True, capture_output=True,
                                                         text=True).stdout))
    out = []
    for name in config.github.targets:
        repo = f"{config.github.owner}/{name}"
        for pr in gh(f"repos/{repo}/pulls?state=all&per_page=100"):
            if pr["head"]["ref"].startswith("optimizer/"):
                out.append({"proposal_id": pr["head"]["ref"].removeprefix("optimizer/"), "repo": repo,
                            "number": pr["number"], "updated_at": pr.get("merged_at") or pr.get("closed_at")
                            or pr["created_at"],
                            "state": "merged" if pr.get("merged_at") else pr["state"]})
    return out


# --------------------------------------------------------------------------- #
# Matching (rule R0)
# --------------------------------------------------------------------------- #

def match(p: Proposal, entries: list[Entry], cfg: LedgerConfig, now: datetime) -> tuple[str | None, str]:
    """(drop reason, history note). A drop reason means R0 drops the proposal; a history
    note alone means it was decided before but comes back (expired or new evidence).

    Args:
        p: The new proposal.
        entries: Ledger entries.
        cfg: Ledger settings (suppress/snooze days, evidence thresholds).
        now: Current time.

    Returns:
        A tuple of (drop reason or None, history note).
    """
    ent = next((e for e in entries if e.resource_arn == p.resource_arn and e.change_kind == p.change_kind), None)
    if ent is None:
        return None, ""
    when = ent.decided_at.date().isoformat()
    if ent.decision == "pr_open":
        return f"already in an open PR ({ent.pr}, {ent.proposal_id})", ""
    days = cfg.snooze_days if ent.decision == "snoozed" else cfg.suppress_days
    until = ent.decided_at + timedelta(days=days)
    what = {"rejected": "rejected", "snoozed": "snoozed", "pr_merged": f"applied ({ent.pr})"}[ent.decision]
    if now >= until:
        return None, f"{what} on {when}; that was over {days} days ago, so it's back"
    if (changed := _evidence_changed(p, ent, cfg)):
        return None, f"{what} on {when}, but {changed}, so it's back early"
    return (f"{what} on {when} ({ent.proposal_id}); suppressed until {until.date().isoformat()} unless the "
            f"evidence changes a lot"), ""


def _evidence_changed(p: Proposal, ent: Entry, cfg: LedgerConfig) -> str:
    """Check whether the evidence moved enough to revisit a past decision.

    Args:
        p: The new proposal.
        ent: The earlier ledger entry for the same change.
        cfg: Ledger thresholds.

    Returns:
        A description of what changed, or "" if nothing significant did.
    """
    new_cost, old_cost = p.estimated_impact.monthly_cost_delta_usd, ent.monthly_cost_delta_usd
    if old_cost is not None and old_cost < 0 and new_cost <= cfg.cost_change_ratio * old_cost:
        return f"the saving grew from ${-old_cost:,.2f} to ${-new_cost:,.2f}/month"
    new_p99, old_p99 = p.current_p99_ms, ent.current_p99_ms
    if old_p99 and new_p99 is not None and new_p99 >= old_p99 * (1 + cfg.p99_worse_fraction):
        return f"P99 got worse ({old_p99:g} -> {new_p99:g} ms)"
    return ""


def prompt_text(entries: list[Entry], now: datetime, cfg: LedgerConfig) -> str:
    """The "Recent decisions" block for the agents' context (wrapped as untrusted data by the caller).

    Args:
        entries: Ledger entries.
        now: Current time.
        cfg: Ledger settings.

    Returns:
        The text block, or "" if no entry is still active.
    """
    live = [e for e in entries if e.decision == "pr_open" or
            now < e.decided_at + timedelta(days=cfg.snooze_days if e.decision == "snoozed" else cfg.suppress_days)]
    if not live:
        return ""
    lines = ["Recent decisions (decision ledger). Don't re-propose these unless the evidence changed a lot:"]
    for e in live:
        extra = []
        if e.monthly_cost_delta_usd is not None:
            extra.append(f"cost delta ${e.monthly_cost_delta_usd:+,.2f}/month")
        if e.current_p99_ms is not None:
            extra.append(f"P99 then {e.current_p99_ms:g} ms")
        lines.append(f"- {e.resource_arn} | {e.change_kind} | {e.decision} {e.decided_at.date().isoformat()}"
                     + (f" ({e.pr})" if e.pr else "") + (f" | {', '.join(extra)}" if extra else ""))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Storage: S3 (read as the agent, write as the ledger writer)
# --------------------------------------------------------------------------- #

def dumps(entries: list[Entry]) -> str:
    """Serialize ledger entries to the ledger's JSON format.

    Args:
        entries: The entries to write.

    Returns:
        The JSON text.
    """
    return json.dumps({"version": 1, "generated_at": datetime.now(timezone.utc).isoformat(),
                       "entries": [e.model_dump(mode="json") for e in entries]}, indent=1, sort_keys=True)


def loads(text: str) -> list[Entry]:
    """Parse the ledger's JSON format.

    Args:
        text: The JSON text.

    Returns:
        The ledger entries.

    Raises:
        ValueError: If the ledger version is unknown.
    """
    doc = json.loads(text)
    if doc.get("version") != 1:
        raise ValueError("unknown ledger version")
    return [Entry.model_validate(e) for e in doc["entries"]]


def read(s3: Any, bucket: str) -> list[Entry]:
    """Read the ledger. Not created yet = empty. Any other error (e.g. access denied) is
    raised, so the run can log it as "no decision memory" instead of pretending the
    ledger is empty.

    Args:
        s3: S3 client.
        bucket: Ledger bucket name.

    Returns:
        The ledger entries.
    """
    try:
        body = s3.get_object(Bucket=bucket, Key=LEDGER_KEY)["Body"].read()
    except Exception as e:  # botocore ClientError: NoSuchKey / NoSuchBucket on first use
        code = getattr(e, "response", {}).get("Error", {}).get("Code")
        if code in ("NoSuchKey", "NoSuchBucket"):
            return []
        raise
    return loads(body.decode())


def sync(config: Config, prs: list[dict] | None = None, session: Any = None) -> int:
    """Compile from local run logs (+ GitHub) and upload as the ledger writer. Returns entries.

    Args:
        config: Loaded optimizer config.
        prs: PR info to use instead of querying GitHub.
        session: Boto3 session to use instead of the writer profile.

    Returns:
        The number of entries uploaded.

    Raises:
        RuntimeError: If not running as the optimizer-ledger-writer role.
    """
    import boto3
    entries = build(config.resolve(config.paths.runs_dir), prs if prs is not None else github_prs(config))
    session = session or boto3.Session(profile_name=config.ledger.writer_profile, region_name=config.aws.region)
    who = session.client("sts").get_caller_identity()["Arn"]
    if ":assumed-role/optimizer-ledger-writer/" not in who:
        raise RuntimeError(f"`ledger sync` must run as optimizer-ledger-writer (AWS profile "
                           f"'{config.ledger.writer_profile}'), not as {who.split(':', 5)[-1]}")
    session.client("s3").put_object(Bucket=bucket_name(config), Key=LEDGER_KEY, Body=dumps(entries).encode(),
                                    ContentType="application/json")
    return len(entries)


def auto_sync(config: Config) -> None:
    """After a run: keep the ledger current. Never fails the run (e.g. SSO expired).

    Args:
        config: Loaded optimizer config.
    """
    if not config.ledger.enabled:
        return
    try:
        n = sync(config)
        log.info("ledger: synced %d entries", n)
    except Exception as e:
        log.warning("ledger: not synced (%s: %s). Run `optimizer ledger sync` once your SSO login is fresh.",
                    type(e).__name__, str(e)[:200])
