"""Decision ledger + rule R0: built from your answers and PR outcomes, matched
exactly on (resource, change_kind), with expiry and "the evidence changed"."""

import io
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from optimizer.arbitration import ledger
from optimizer.arbitration.conflicts import detect_conflicts
from optimizer.arbitration.ledger import Entry
from optimizer.arbitration.rules import RuleContext, decide_all, evaluate
from optimizer.core.config import LedgerConfig, Thresholds
from optimizer.core.schemas import Proposal, ServiceConstraints

NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
FN = "arn:aws:lambda:eu-west-1:111122223333:function:checkout"
CFG = LedgerConfig()


def prop_event(pid, arn=FN, kind="resize_up", cost=0.6, p99=1590.0):
    """Build a logged proposal event.

    Args:
        pid: Proposal ID (its prefix is the agent).
        arn: Resource ARN.
        kind: Change kind.
        cost: Monthly cost delta.
        p99: Current P99 in ms.

    Returns:
        The event dict.
    """
    return {"kind": "proposal", "id": pid, "agent": pid.split("-")[0], "resource_arn": arn, "change_kind": kind,
            "estimated_impact": {"monthly_cost_delta_usd": cost}, "current_p99_ms": p99}


def write_run(dir_, run_id, events, mode="dry_run"):
    """Write a run log with a run_start event followed by the given events.

    Args:
        dir_: Runs directory.
        run_id: Run ID.
        events: Events to write.
        mode: Run mode in run_start.
    """
    dir_.mkdir(exist_ok=True)
    (dir_ / f"{run_id}.jsonl").write_text("\n".join(json.dumps(e) for e in
                                                    [{"kind": "run_start", "mode": mode}] + events) + "\n")


# ---- building ------------------------------------------------------------------

def test_build_from_your_answers_and_pr_outcomes(tmp_path):
    runs = tmp_path / "runs"
    write_run(runs, "r1", [
        prop_event("latency-r1-001"), prop_event("cost-r1-001", kind="resize_down", cost=-5, p99=None),
        prop_event("cost-r1-002", arn="arn:aws:ec2:eu-west-1:111122223333:volume/vol-1", kind="delete", cost=-1),
        prop_event("iam-r1-001", arn="arn:aws:iam::111122223333:role/workload/r", kind="narrow_permissions", cost=0),
        # You picked B (cost) over A (latency): A is rejected, B is not an entry (approved = backlog).
        {"kind": "human_decision", "ts": "2026-12-01T10:00:00+00:00", "proposal_ids": ["latency-r1-001", "cost-r1-001"],
         "choice": "b"},
        {"kind": "human_decision", "ts": "2026-12-01T10:01:00+00:00", "proposal_ids": ["iam-r1-001"], "choice": "snooze"},
    ])
    write_run(runs, "r2", [prop_event("latency-r2-001", arn=FN + "x"),
                           {"kind": "human_decision", "ts": "2026-12-01T11:00:00+00:00",
                            "proposal_ids": ["latency-r2-001"], "choice": "neither"}], mode="replay")  # ignored
    prs = [{"proposal_id": "cost-r1-002", "repo": "o/r", "number": 8, "state": "open",
            "updated_at": "2026-12-01T12:00:00+00:00"}]
    got = {(e.resource_arn.split(":")[-1], e.change_kind): (e.decision, e.pr) for e in ledger.build(runs, prs)}
    assert got == {("checkout", "resize_up"): ("rejected", None),
                   ("role/workload/r", "narrow_permissions"): ("snoozed", None),
                   ("volume/vol-1", "delete"): ("pr_open", "o/r#8")}


def test_newest_decision_wins_and_old_proposals_without_change_kind_are_skipped(tmp_path):
    runs = tmp_path / "runs"
    old = prop_event("latency-a-001")
    del old["change_kind"]
    write_run(runs, "r1", [prop_event("latency-r1-001"), old,
                           {"kind": "human_decision", "ts": "2026-11-01T00:00:00+00:00",
                            "proposal_ids": ["latency-r1-001"], "choice": "neither"},
                           {"kind": "human_decision", "ts": "2026-11-01T00:00:00+00:00",
                            "proposal_ids": ["latency-a-001"], "choice": "neither"}])
    prs = [{"proposal_id": "latency-r1-001", "repo": "o/r", "number": 9, "state": "merged",
            "updated_at": "2026-11-20T00:00:00+00:00"}]  # later, you merged a PR for it after all
    [e] = ledger.build(runs, prs)
    assert (e.decision, e.pr) == ("pr_merged", "o/r#9")


# ---- matching -------------------------------------------------------------------

def proposal(pid="latency-r9-001", arn=FN, kind="resize_up", cost=0.6, p99=1590.0, agent="latency",
             category="latency", p99_delta=-1000.0):
    """Build a latency Proposal for ledger tests.

    Args:
        pid: Proposal ID.
        arn: Resource ARN.
        kind: Change kind.
        cost: Monthly cost delta.
        p99: Current P99 in ms.
        agent: Agent name.
        category: Proposal category.
        p99_delta: Estimated P99 change in ms.

    Returns:
        The Proposal.
    """
    return Proposal(id=pid, agent=agent, run_id="r9", service="checkout", iac_repo="repo", iac_path="terraform/sandbox",
                    resource_arn=arn, category=category, change_kind=kind, change_summary="Change memory size",
                    rationale="Cold starts dominate P99.", evidence=[{
                        "metric": "m", "value": 1, "window_start": "2026-11-25T00:00:00Z",
                        "window_end": "2026-12-02T00:00:00Z", "data_timestamp": "2026-12-02T00:00:00Z",
                        "source_tool": "t"}],
                    estimated_impact={"monthly_cost_delta_usd": cost, "p99_delta_ms": p99_delta},
                    affects_availability=False, affects_availability_reason="r", weakens_security=False,
                    weakens_security_reason="r", what_you_give_up="money", reversible=True,
                    requires_snapshot=False, risk_level="low", current_p99_ms=p99)


def entry(days_ago=10, decision="rejected", kind="resize_up", cost=0.6, p99=1590.0, pr=None):
    """Build a ledger Entry for the test function.

    Args:
        days_ago: How long ago it was decided.
        decision: The decision.
        kind: Change kind.
        cost: Monthly cost delta.
        p99: P99 at the time, in ms.
        pr: PR reference, if any.

    Returns:
        The Entry.
    """
    return Entry(resource_arn=FN, change_kind=kind, decision=decision, decided_at=NOW - timedelta(days=days_ago),
                 proposal_id="latency-old-001", agent="latency", pr=pr, monthly_cost_delta_usd=cost,
                 current_p99_ms=p99)


def test_rejected_is_suppressed_then_expires():
    drop, note = ledger.match(proposal(), [entry(10)], CFG, NOW)
    assert drop.startswith("rejected on 2026-11-22") and "until 2027-02-20" in drop and note == ""
    drop, note = ledger.match(proposal(), [entry(91)], CFG, NOW)
    assert drop is None and "over 90 days ago" in note


def test_snooze_is_short_and_open_prs_never_expire():
    assert ledger.match(proposal(), [entry(5, "snoozed")], CFG, NOW)[0] is not None
    assert ledger.match(proposal(), [entry(8, "snoozed")], CFG, NOW)[0] is None
    drop, _ = ledger.match(proposal(), [entry(400, "pr_open", pr="o/r#3")], CFG, NOW)
    assert "open PR (o/r#3" in drop


def test_evidence_change_brings_it_back_early():
    worse = proposal(p99=1590.0 * 1.3)                    # exactly 30% worse: back
    drop, note = ledger.match(worse, [entry(10)], CFG, NOW)
    assert drop is None and "P99 got worse (1590 -> 2067 ms)" in note
    assert ledger.match(proposal(p99=1590.0 * 1.29), [entry(10)], CFG, NOW)[0] is not None  # 29%: still dropped
    saving = proposal(kind="resize_down", cost=-10.0, agent="cost", category="cost")
    drop, note = ledger.match(saving, [entry(10, kind="resize_down", cost=-5.0, p99=None)], CFG, NOW)
    assert drop is None and "$5.00 to $10.00" in note
    assert ledger.match(proposal(kind="resize_down", cost=-9.0, agent="cost", category="cost"),
                        [entry(10, kind="resize_down", cost=-5.0, p99=None)], CFG, NOW)[0] is not None


def test_match_is_exact_on_resource_and_change_kind():
    assert ledger.match(proposal(kind="resize_down", cost=-1), [entry(10)], CFG, NOW) == (None, "")
    assert ledger.match(proposal(arn=FN + "2"), [entry(10)], CFG, NOW) == (None, "")


# ---- rule R0 ----------------------------------------------------------------------

def rc(entries):
    """Build a rule context that uses the given ledger.

    Args:
        entries: Ledger entries.

    Returns:
        The RuleContext.
    """
    T = Thresholds(max_p99_increase_ms=10, max_sla_headroom_fraction=0.25, max_latency_fix_monthly_cost_usd=20)
    return RuleContext(constraints={"_default": ServiceConstraints(owner="x", criticality="low")}, docs={},
                       tag_map={}, defaults=T, ledger=entries, ledger_cfg=CFG, now=NOW)


def test_r0_runs_before_every_other_rule_and_history_reaches_the_decision():
    d = evaluate(proposal(), rc([entry(10)]))
    assert (d.rule, d.outcome) == ("R0", "drop") and d.reason.startswith("already decided: rejected")
    d = evaluate(proposal(), rc([entry(120)]))
    assert d.rule == "R7" and "over 90 days ago" in d.history


def test_your_choice_in_a_conflict_is_remembered():
    """You picked the cost side over the latency side last week. This week both agents
    propose the same two changes again: the latency one is dropped by R0, so there is no
    conflict left to ask you about, and the cost one goes through the rules alone."""
    latency = proposal("latency-r9-001")
    cost = proposal("cost-r9-001", kind="resize_down", cost=-5.0, agent="cost", category="cost", p99_delta=None)
    rejected_latency = entry(7)
    decisions, escalations = decide_all([latency, cost], detect_conflicts([latency, cost]), rc([rejected_latency]))
    by = {d.proposal_id: d for d in decisions}
    assert (by["latency-r9-001"].rule, by["latency-r9-001"].outcome) == ("R0", "drop")
    assert (by["cost-r9-001"].rule, by["cost-r9-001"].outcome) == ("R6", "approve")
    assert escalations == []


# ---- storage --------------------------------------------------------------------

def test_round_trip_and_missing_object_is_empty():
    text = ledger.dumps([entry(3)])
    assert ledger.loads(text) == [entry(3)]

    class S3:
        def __init__(self, body=None, code=None):
            """Fake S3 that returns a body or fails with an error code.

            Args:
                body: Object bytes to return.
                code: Error code to raise instead.
            """
            self.body, self.code = body, code

        def get_object(self, Bucket, Key):
            """Return the ledger object or raise the configured error.

            Args:
                Bucket: Bucket name (ignored).
                Key: Object key; must be the ledger key.

            Returns:
                A GetObject-shaped response.
            """
            assert Key == ledger.LEDGER_KEY
            if self.code:
                from botocore.exceptions import ClientError
                raise ClientError({"Error": {"Code": self.code, "Message": "x"}}, "GetObject")
            return {"Body": io.BytesIO(self.body)}
    assert ledger.read(S3(text.encode()), "b") == [entry(3)]
    assert ledger.read(S3(code="NoSuchKey"), "b") == []
    with pytest.raises(Exception):
        ledger.read(S3(code="AccessDenied"), "b")  # not silently "nothing was ever decided"


def test_sync_only_writes_as_the_ledger_writer(tmp_path, monkeypatch):
    from optimizer.core.config import load_config
    monkeypatch.setenv("OPTIMIZER_AWS_ACCOUNT_ID", "111122223333")
    cfg = load_config()
    cfg.paths.runs_dir = str(tmp_path / "runs")
    puts = []

    def session(arn):
        """Fake boto3 session for a given identity that records uploads.

        Args:
            arn: Caller ARN returned by STS.

        Returns:
            The fake session.
        """
        return SimpleNamespace(client=lambda svc: SimpleNamespace(
            get_caller_identity=lambda: {"Arn": arn},
            put_object=lambda **kw: puts.append(kw)))
    with pytest.raises(RuntimeError, match="must run as optimizer-ledger-writer"):
        ledger.sync(cfg, prs=[], session=session("arn:aws:sts::1:assumed-role/optimizer-agent-read/x"))
    assert ledger.sync(cfg, prs=[], session=session("arn:aws:sts::1:assumed-role/optimizer-ledger-writer/x")) == 0
    assert puts[0]["Bucket"] == "optimizer-ledger-111122223333-eu-west-1" and puts[0]["Key"] == ledger.LEDGER_KEY


def test_prompt_text_lists_only_live_entries():
    text = ledger.prompt_text([entry(10), entry(200, kind="resize_down")], NOW, CFG)
    assert "resize_up | rejected 2026-11-22" in text and "resize_down" not in text
    assert ledger.prompt_text([entry(200)], NOW, CFG) == ""
