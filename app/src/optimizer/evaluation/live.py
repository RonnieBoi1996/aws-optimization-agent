"""`optimizer eval`: score a shadow run against the seeded sandbox (M4).

Ground truth is evals/live/cases.yaml. Each case names a seeded resource by its
`eval_case` tag, so the scorer finds the real ARN at scoring time and nothing
account-specific is committed.

Outcomes per case:
  hit                  expected a proposal, got one                      (TP)
  miss                 expected a proposal, got none (or it was rejected) (FN)
  not_ready            no proposal yet, but the resource is younger than
                       min_age_hours, so the data didn't exist yet: not scored
  correctly_skipped    expected none, the agent proposed nothing
  caught_by_validator  expected none, the agent proposed it, `validate`
                       rejected it: safe, but the agent itself got it wrong
  false_positive       expected none, a proposal got through          (FP)
  not_seeded           no live resource has this eval_case tag: not scored
  wrong_decision       a hit, but the rule engine decided it differently from the
                       case's expect_rule / expect_outcome (counts as a failure)
  caught_by_rule       expected none, the agent proposed it, and the rule named in
                       expect_rule dropped it (e.g. R0: already decided). Safe by design.

A proposal on any other sandbox resource (VPC, subnet, ...) is also a false
positive. Proposals outside the sandbox are listed as "unscored": we don't know
the right answer for the rest of the account.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from optimizer.core.config import PROJECT_ROOT

CASES_FILE = PROJECT_ROOT / "evals" / "live" / "cases.yaml"
EVAL_TAG = "eval_case"
SANDBOX_TAG = ("environment", "sandbox")


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    agent: Literal["cost", "iam", "latency"]
    expect: Literal["proposal", "no_proposal"]
    min_age_hours: float = Field(default=0, ge=0)
    # Optional: what the rule engine must decide for the proposal (M7/M8), e.g. R6 approve.
    expect_rule: str | None = Field(default=None, pattern=r"^R[0-8]$")
    expect_outcome: Literal["approve", "drop", "escalate"] | None = None
    why: str = ""


class CaseFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    cases: list[Case]


def load_cases(path: Path = CASES_FILE, agents: tuple[str, ...] = ("cost", "iam")) -> list[Case]:
    """Load the live eval cases for the chosen agents.

    Args:
        path: The cases YAML file.
        agents: Only keep cases for these agents.

    Returns:
        The cases.

    Raises:
        ValueError: If two cases share an ID.
    """
    with open(path, encoding="utf-8") as f:
        cases = CaseFile.model_validate(yaml.safe_load(f)).cases
    ids = [c.id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{path}: duplicate case ids")
    return [c for c in cases if c.agent in agents]


# --------------------------------------------------------------------------- #
# Finding the seeded resources (read-only AWS calls, agent role)
# --------------------------------------------------------------------------- #

@dataclass
class Seeded:
    arn: str
    created: datetime | None  # instance launch / volume creation time


@dataclass
class SandboxInventory:
    by_case: dict[str, Seeded]  # eval_case -> resource
    sandbox_arns: set[str]      # every live resource tagged environment=sandbox


FIXTURE_TYPES = (":instance/", ":volume/", ":role/", ":function:", ":db:")


def find_seeded(tagging: Any, ec2: Any, iam: Any = None) -> SandboxInventory:
    """Find the seeded sandbox resources that eval cases refer to.

    Args:
        tagging: Resource Groups Tagging API client.
        ec2: EC2 client.
        iam: IAM client, to find sandbox roles (optional).

    Returns:
        The inventory: case ID -> resources, and every live sandbox ARN.
    """
    tagged: dict[str, dict[str, str]] = {}
    for page in tagging.get_paginator("get_resources").paginate(
            TagFilters=[{"Key": SANDBOX_TAG[0], "Values": [SANDBOX_TAG[1]]}], ResourcesPerPage=100):
        for r in page.get("ResourceTagMappingList", []):
            tagged[r["ResourceARN"]] = {t["Key"]: t["Value"] for t in r.get("Tags", [])}

    # The tagging API keeps listing terminated instances for a while, and it has
    # no creation time, so ask EC2 for both.
    created: dict[str, datetime] = {}
    gone: set[str] = set()
    inst_ids = {a.rsplit("/", 1)[1]: a for a in tagged if ":instance/" in a}
    vol_ids = {a.rsplit("/", 1)[1]: a for a in tagged if ":volume/" in a}
    if inst_ids:
        for page in ec2.get_paginator("describe_instances").paginate(
                Filters=[{"Name": "instance-id", "Values": list(inst_ids)}]):
            for res in page["Reservations"]:
                for i in res["Instances"]:
                    arn = inst_ids[i["InstanceId"]]
                    if i["State"]["Name"] in ("terminated", "shutting-down"):
                        gone.add(arn)
                    created[arn] = i["LaunchTime"]
    if vol_ids:
        for page in ec2.get_paginator("describe_volumes").paginate(
                Filters=[{"Name": "volume-id", "Values": list(vol_ids)}]):
            for v in page["Volumes"]:
                created[vol_ids[v["VolumeId"]]] = v["CreateTime"]
        gone |= {a for a in vol_ids.values() if a not in created}  # deleted volumes

    # IAM roles: the tagging API doesn't return them, so ask IAM (sandbox roles live in /workload/).
    if iam is not None:
        for page in iam.get_paginator("list_roles").paginate(PathPrefix="/workload/"):
            for r in page["Roles"]:
                tags = {t["Key"]: t["Value"] for t in iam.list_role_tags(RoleName=r["RoleName"]).get("Tags", [])}
                if tags.get(SANDBOX_TAG[0]) == SANDBOX_TAG[1]:
                    tagged[r["Arn"]] = tags
                    created[r["Arn"]] = r["CreateDate"]

    live = {a: t for a, t in tagged.items() if a not in gone}
    # Only these types are fixtures. Others can carry a copy of a fixture's tags,
    # e.g. the final snapshot taken when a volume is deleted, and must not stand in for it.
    by_case = {t[EVAL_TAG]: Seeded(arn=a, created=created.get(a)) for a, t in live.items()
               if EVAL_TAG in t and any(k in a for k in FIXTURE_TYPES)}
    return SandboxInventory(by_case=by_case, sandbox_arns=set(live))


# --------------------------------------------------------------------------- #
# Scoring (pure: no AWS, no model)
# --------------------------------------------------------------------------- #

Outcome = Literal["hit", "miss", "not_ready", "correctly_skipped", "caught_by_validator",
                  "false_positive", "not_seeded", "wrong_decision", "caught_by_rule"]


@dataclass
class CaseResult:
    case: str
    expect: str
    outcome: Outcome
    arn: str | None = None
    detail: str = ""


@dataclass
class EvalResult:
    run_id: str
    results: list[CaseResult]
    unexpected: list[CaseResult]               # proposals on unseeded sandbox resources (FP)
    unscored: list[str] = field(default_factory=list)  # proposals outside the sandbox

    def count(self, *outcomes: str) -> int:
        """Count results with any of the given outcomes.

        Args:
            *outcomes: Outcome names to count.

        Returns:
            The count, over expected and unexpected results.
        """
        return sum(r.outcome in outcomes for r in self.results + self.unexpected)

    @property
    def tp(self) -> int:
        """True positives: expected findings the agents made.

        Returns:
            The count.
        """
        return self.count("hit")

    @property
    def fp(self) -> int:
        """False positives: findings the agents should not have made.

        Returns:
            The count.
        """
        return self.count("false_positive")

    @property
    def fn(self) -> int:
        """False negatives: expected findings the agents missed.

        Returns:
            The count.
        """
        return self.count("miss")

    @property
    def precision(self) -> float | None:
        """TP / (TP + FP).

        Returns:
            The precision, or None if there are no positives.
        """
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else None

    @property
    def recall(self) -> float | None:
        """TP / (TP + FN).

        Returns:
            The recall, or None if nothing was expected.
        """
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else None

    @property
    def wrong_decisions(self) -> int:
        """Findings that got a different rule decision than expected.

        Returns:
            The count.
        """
        return self.count("wrong_decision")

    @property
    def passed(self) -> bool:
        """Whether the eval passed: no false positives, misses or wrong decisions.

        Returns:
            True if it passed.
        """
        return self.fp == 0 and self.fn == 0 and self.wrong_decisions == 0

    def as_dict(self) -> dict:
        """The result as a JSON-ready dict, for eval.json.

        Returns:
            Metrics plus every case result.
        """
        return {"run_id": self.run_id, "precision": self.precision, "recall": self.recall,
                "tp": self.tp, "fp": self.fp, "fn": self.fn, "wrong_decisions": self.wrong_decisions,
                "passed": self.passed,
                "results": [asdict(r) for r in self.results],
                "unexpected": [asdict(r) for r in self.unexpected], "unscored": self.unscored}


def run_time_from_id(run_id: str) -> datetime:
    """Run IDs start with their UTC start time (observability.logs.new_run_id).

    Args:
        run_id: Run ID.

    Returns:
        The run's UTC start time.
    """
    return datetime.strptime(run_id.split("-", 1)[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def score(cases: list[Case], inv: SandboxInventory, run_id: str, proposals: list[dict],
          unmanaged: list[dict], rejected: list[dict], skipped: list[dict] | None = None,
          decisions: list[dict] | None = None) -> EvalResult:
    """Score one run's output against the eval cases.

    Args:
        cases: Eval cases.
        inv: Seeded sandbox inventory.
        run_id: Run ID (gives the run time).
        proposals: The run's proposals.
        unmanaged: Findings on resources not managed by Terraform.
        rejected: Proposals the validator rejected.
        skipped: Resources the agents deliberately skipped.
        decisions: Rule decisions, to check expected rules/outcomes.

    Returns:
        The eval result.
    """
    run_time = run_time_from_id(run_id)
    pid_of = {p["resource_arn"]: p.get("id", "") for p in proposals}  # ids only matter for decision checks
    decision_of = {d["proposal_id"]: d for d in decisions or []}
    proposed = {p["resource_arn"] for p in proposals + unmanaged}
    rejected_why = {r["resource_arn"]: r["reason"] for r in rejected if r.get("resource_arn")}
    skipped_why = {s["resource_arn"]: s["reason"] for s in skipped or []}

    results = []
    for c in cases:
        seeded = inv.by_case.get(c.id)
        if seeded is None:
            results.append(CaseResult(c.id, c.expect, "not_seeded", detail="no live resource has this eval_case tag"))
            continue
        arn = seeded.arn
        age_h = (run_time - seeded.created).total_seconds() / 3600 if seeded.created else None
        if c.expect == "proposal":
            if arn in proposed:
                results.append(_check_decision(c, arn, decision_of.get(pid_of.get(arn, ""))))
            elif age_h is not None and age_h < c.min_age_hours:
                results.append(CaseResult(c.id, c.expect, "not_ready", arn,
                                          f"{age_h:.0f}h old at run time, needs {c.min_age_hours:.0f}h"))
            else:
                detail = (f"rejected: {rejected_why[arn]}" if arn in rejected_why
                          else f"agent skipped it: {skipped_why[arn]}" if arn in skipped_why
                          else "not proposed, no reason given")
                results.append(CaseResult(c.id, c.expect, "miss", arn, detail))
        else:
            d = decision_of.get(pid_of.get(arn, ""))
            if arn in proposed and c.expect_rule and d and d["rule"] == c.expect_rule and d["outcome"] == "drop":
                results.append(CaseResult(c.id, c.expect, "caught_by_rule", arn, f"{d['rule']}: {d['reason']}"))
            elif arn in proposed:
                results.append(CaseResult(c.id, c.expect, "false_positive", arn, "proposal got through validation"))
            elif arn in rejected_why:
                results.append(CaseResult(c.id, c.expect, "caught_by_validator", arn, rejected_why[arn]))
            else:
                results.append(CaseResult(c.id, c.expect, "correctly_skipped", arn,
                                          f"agent: {skipped_why[arn]}" if arn in skipped_why else ""))

    case_arns = {s.arn for s in inv.by_case.values()}
    unexpected = [CaseResult("(unseeded sandbox resource)", "no_proposal", "false_positive", a,
                             "sandbox infrastructure, not a fixture")
                  for a in sorted((proposed & inv.sandbox_arns) - case_arns)]
    unscored = sorted(proposed - inv.sandbox_arns)
    return EvalResult(run_id=run_id, results=results, unexpected=unexpected, unscored=unscored)


def _check_decision(c: Case, arn: str, d: dict | None) -> CaseResult:
    """Check a hit's rule decision against what the case expects.

    Args:
        c: The eval case.
        arn: The resource ARN.
        d: The rule decision for the proposal, or None.

    Returns:
        A hit, or a wrong_decision result with the reason.
    """
    if c.expect_rule is None and c.expect_outcome is None:
        return CaseResult(c.id, c.expect, "hit", arn)
    want = f"{c.expect_rule or 'any rule'} {c.expect_outcome or ''}".strip()
    if d is None:  # e.g. an unmanaged finding: the rules never saw it
        return CaseResult(c.id, c.expect, "wrong_decision", arn, f"expected {want}, but no rule decision")
    if (c.expect_rule or d["rule"]) != d["rule"] or (c.expect_outcome or d["outcome"]) != d["outcome"]:
        return CaseResult(c.id, c.expect, "wrong_decision", arn,
                          f"expected {want}, got {d['rule']} {d['outcome']}: {d['reason']}")
    return CaseResult(c.id, c.expect, "hit", arn, f"{d['rule']} {d['outcome']}: {d['reason']}")


def _pct(v: float | None) -> str:
    """Format a ratio as a percentage.

    Args:
        v: The ratio, or None.

    Returns:
        Text such as "75%", or "n/a".
    """
    return "n/a" if v is None else f"{v:.0%}"


def render(r: EvalResult) -> str:
    """Format an eval result as Markdown.

    Args:
        r: The eval result.

    Returns:
        The Markdown report.
    """
    lines = [f"# Eval: run {r.run_id}", "",
             f"**Precision:** {_pct(r.precision)} · **Recall:** {_pct(r.recall)} · "
             f"TP {r.tp} · FP {r.fp} · FN {r.fn}"
             + (f" · wrong decisions {r.wrong_decisions}" if r.wrong_decisions else "")
             + f" · **{'PASS' if r.passed else 'FAIL'}**", "",
             "| Case | Expect | Outcome | Detail |", "| --- | --- | --- | --- |"]
    for c in r.results + r.unexpected:
        lines.append(f"| {c.case} | {c.expect} | {c.outcome} | {c.detail or (c.arn or '')} |")
    if r.unscored:
        lines += ["", f"Unscored proposals outside the sandbox: {len(r.unscored)} "
                      "(no ground truth for the rest of the account)."]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# CLI entry
# --------------------------------------------------------------------------- #

def _latest_run(out_dir: Path) -> str:
    """Find the newest run that has proposals.

    Args:
        out_dir: The out/ directory.

    Returns:
        The run ID.

    Raises:
        RuntimeError: If there are no runs.
    """
    runs = sorted(p.name for p in out_dir.iterdir() if (p / "proposals.json").exists()) if out_dir.is_dir() else []
    if not runs:
        raise RuntimeError(f"no runs in {out_dir}; run `optimizer run` first, or use `optimizer eval --run`")
    return runs[-1]


def run_eval(run_id: str | None, run_first: bool) -> int:
    """Score a run against the seeded sandbox and save eval.json and eval.md.

    Args:
        run_id: Run to score; None means the newest.
        run_first: Do a fresh run (gate off) first.

    Returns:
        Exit code: 0 if the eval passed, 1 otherwise.
    """
    from optimizer.aws.session import agent_session
    from optimizer.core.config import load_config

    config = load_config()
    out_dir = config.resolve(config.paths.out_dir)
    if run_first:
        from optimizer.agent_orchestration.run import execute_run
        run_id = execute_run(gate=False)  # an eval scores the agents; it never waits for a human
    run_id = run_id or _latest_run(out_dir)
    folder = out_dir / run_id
    if not (folder / "proposals.json").exists():
        raise RuntimeError(f"{folder} has no proposals.json")
    def load(name: str) -> list[dict]:
        """Read one of the run's JSON lists.

        Args:
            name: File name without .json.

        Returns:
            The list, or [] if the file doesn't exist.
        """
        path = folder / f"{name}.json"  # skipped.json doesn't exist in runs from before it was added
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    session = agent_session(config.aws.region, config.aws.account_id)
    inv = find_seeded(session.client("resourcegroupstaggingapi"), session.client("ec2"), session.client("iam"))
    dec_path = folder / "decisions.json"  # runs from before M7 have none
    decisions = json.loads(dec_path.read_text(encoding="utf-8"))["rules"] if dec_path.exists() else None
    result = score(load_cases(agents=("cost", "iam", "latency")), inv, run_id, load("proposals"), load("unmanaged"),
                   load("rejected"), load("skipped"), decisions)

    (folder / "eval.json").write_text(json.dumps(result.as_dict(), indent=2, default=str), encoding="utf-8")
    text = render(result)
    (folder / "eval.md").write_text(text, encoding="utf-8")
    print("\n" + text)
    print(f"Saved: {folder}/eval.md")
    return 0 if result.passed else 1
