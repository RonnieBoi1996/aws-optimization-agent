"""The rule engine (rules.py): one test per rule R1-R8, the threshold edges the
spec asks for, and conflict handling. Pure Python: no AWS, no model."""

import pytest

from optimizer.arbitration.conflicts import Conflict, detect_conflicts
from optimizer.arbitration.rules import RuleContext, decide_all, doc_mentions, evaluate, recommend_pair
from optimizer.core.config import Thresholds
from optimizer.core.schemas import Proposal, ServiceConstraints, ThresholdOverrides

ACCT = "111122223333"
VOL = f"arn:aws:ec2:eu-west-1:{ACCT}:volume/vol-0001"
VOL2 = f"arn:aws:ec2:eu-west-1:{ACCT}:volume/vol-0002"
INST = f"arn:aws:ec2:eu-west-1:{ACCT}:instance/i-0001"
ROLE = f"arn:aws:iam::{ACCT}:role/workload/app-reader"
T = Thresholds(max_p99_increase_ms=10, max_sla_headroom_fraction=0.25, max_latency_fix_monthly_cost_usd=20)


def prop(pid="p1", arn=VOL, *, agent="cost", category="cost", saving=-5.0, p99=None, cur=None,
         affects=False, weakens=False, reversible=True, service="app", perms=(), kind="other"):
    """Build a Proposal for rule tests.

    Args:
        pid: Proposal ID.
        arn: Resource ARN.
        agent: Agent name.
        category: Proposal category.
        saving: Monthly cost delta (negative is a saving).
        p99: Estimated P99 change in ms.
        cur: Current P99 in ms.
        affects: Whether it affects availability.
        weakens: Whether it weakens security.
        reversible: Whether it can be reversed.
        service: Service name.
        perms: Permissions removed.
        kind: Change kind.

    Returns:
        The Proposal.
    """
    return Proposal(
        id=pid, agent=agent, run_id="r", service=service, iac_repo="repo", iac_path="stack",
        resource_arn=arn, category=category, change_kind=kind, change_summary="Change the thing please",
        rationale="Because the numbers say so.",
        evidence=[{"metric": "m", "value": 1, "window_start": "2026-11-01T00:00:00Z",
                   "window_end": "2026-11-02T00:00:00Z", "data_timestamp": "2026-11-02T00:00:00Z",
                   "source_tool": "t"}],
        estimated_impact={"monthly_cost_delta_usd": saving, "p99_delta_ms": p99, "permissions_removed": list(perms)},
        affects_availability=affects, affects_availability_reason="r", weakens_security=weakens,
        weakens_security_reason="r", what_you_give_up="something", reversible=reversible,
        requires_snapshot=False, risk_level="low", current_p99_ms=cur)


def rc(docs=None, tags=None, **app):
    """Build a rule context with a high-criticality default and an `app` service.

    Args:
        docs: Doc path -> text.
        tags: Resource ARN -> tags.
        **app: Constraint fields for the app service.

    Returns:
        The RuleContext.
    """
    app = {"owner": "team", "criticality": "medium", **app}
    return RuleContext(constraints={"_default": ServiceConstraints(owner="x", criticality="high"),
                                    "app": ServiceConstraints(**app)},
                       docs=docs or {}, tag_map=tags or {}, defaults=T)


def rule(p, ctx=None):
    """Evaluate a proposal and return which rule decided it.

    Args:
        p: The proposal.
        ctx: Rule context (default: rc()).

    Returns:
        A tuple of (rule, outcome).
    """
    d = evaluate(p, ctx or rc())
    return d.rule, d.outcome


# ---- R1 Protected ------------------------------------------------------------

def test_r1_drops_do_not_touch_and_the_optimizers_own_roles():
    assert rule(prop(), rc(do_not_touch=[VOL])) == ("R1", "drop")
    assert rule(prop(), rc(do_not_touch=["tag:Name=keep-me"], tags={VOL: {"Name": "keep-me"}})) == ("R1", "drop")
    own = prop(arn=f"arn:aws:iam::{ACCT}:role/optimizer/tf-apply", agent="iam", category="security")
    assert rule(own) == ("R1", "drop")  # R1 comes before R2


# ---- R2 Sensitive ------------------------------------------------------------

def test_r2_escalates_iam_and_irreversible_changes():
    assert rule(prop(arn=ROLE, agent="iam", category="security", saving=0)) == ("R2", "escalate")
    assert rule(prop(perms=["s3:*"])) == ("R2", "escalate")              # removes permissions = IAM
    assert rule(prop(reversible=False)) == ("R2", "escalate")
    # First match wins: an IAM change on a DR service escalates (R2) rather than dropping (R4),
    # and the brief's recommendation still says no.
    d = evaluate(prop(arn=ROLE, agent="iam", category="security", affects=True), rc(dr_role=True))
    assert (d.rule, d.outcome, d.recommendation) == ("R2", "escalate", "reject")


# ---- R3 Security (pairs) -----------------------------------------------------

def test_r3_drops_the_security_weakening_side_of_a_conflict():
    a = prop("a", weakens=True)
    b = prop("b", saving=-2.0)
    decisions, escalations = decide_all([a, b], detect_conflicts([a, b]), rc())
    d = {x.proposal_id: x for x in decisions}
    assert (d["a"].rule, d["a"].outcome) == ("R3", "drop")
    assert (d["b"].rule, d["b"].outcome) == ("R6", "approve")  # the winner still went through R4-R8
    assert d["b"].conflict_with == ["a"] and not escalations


def test_r3_does_not_apply_when_both_or_neither_weaken_security():
    for w in (True, False):
        a, b = prop("a", weakens=w), prop("b", weakens=w, saving=-9.0)
        decisions, escalations = decide_all([a, b], detect_conflicts([a, b]), rc())
        assert {x.rule for x in decisions} != {"R3"}
        assert [e.kind for e in escalations] == ["pair"]


# ---- R4 Availability ---------------------------------------------------------

def test_r4_drops_a_change_that_crosses_the_sla():
    assert rule(prop(p99=30, cur=80), rc(sla_p99_ms=100)) == ("R4", "drop")


def test_r4_exactly_at_the_sla_is_not_crossing_it():
    # 90 + 10 = 100 = SLA: not over it, so R4 doesn't drop; R6 then judges the headroom
    # (10 ms > 25% of 10 ms headroom -> escalate).
    assert rule(prop(p99=10, cur=90), rc(sla_p99_ms=100)) == ("R6", "escalate")


def test_r4_already_over_sla_is_left_to_r6_to_escalate():
    d = evaluate(prop(p99=5, cur=120), rc(sla_p99_ms=100))
    assert (d.rule, d.outcome) == ("R6", "escalate") and "already" in d.reason


@pytest.mark.parametrize("constraint", [{"dr_role": True}, {"multi_az_required": True}, {"min_capacity": 2}])
def test_r4_drops_availability_changes_on_protected_services(constraint):
    assert rule(prop(affects=True), rc(**constraint)) == ("R4", "drop")
    assert rule(prop(affects=False), rc(**constraint)) == ("R6", "approve")  # doesn't affect availability


# ---- R5 Documented risk --------------------------------------------------------

def test_r5_escalates_and_cites_the_doc_line():
    docs = {"context/app/docs/postmortem.md": "# Incident\n\nNever shrink report-builder below t3.small.\n"}
    d = evaluate(prop(arn=INST), rc(docs=docs, tags={INST: {"Name": "report-builder"}}))
    assert (d.rule, d.outcome) == ("R5", "escalate")
    assert d.doc_refs == ["context/app/docs/postmortem.md:3"]


def test_r5_matches_whole_names_only():
    docs = {"context/app/docs/a.md": "see report-builder-2 and vol-00012"}
    p = prop(arn=INST)
    assert doc_mentions(p, rc(docs=docs, tags={INST: {"Name": "report-builder"}})) == []
    assert doc_mentions(prop(arn=VOL), rc(docs={"x.md": "vol-0001 is old"})) == ["x.md:1"]


# ---- R6 Cost vs latency ----------------------------------------------------------

def test_r6_approves_savings_that_add_no_latency():
    assert rule(prop(p99=None, affects=False)) == ("R6", "approve")  # e.g. a detached volume
    assert rule(prop(p99=0)) == ("R6", "approve")
    assert rule(prop(p99=-3)) == ("R6", "approve")


def test_r6_escalates_unknown_latency_when_availability_is_affected():
    assert rule(prop(p99=None, affects=True)) == ("R6", "escalate")


def test_r6_thresholds_are_inclusive():
    # SLA 100, current 60 -> headroom 40, 25% of it = 10 = max_p99_increase_ms.
    assert rule(prop(p99=10, cur=60), rc(sla_p99_ms=100)) == ("R6", "approve")      # exactly at both limits
    assert rule(prop(p99=10.01, cur=60), rc(sla_p99_ms=100)) == ("R6", "escalate")  # just over
    # Headroom is the tighter limit: 25% of 36 ms = 9 ms.
    assert rule(prop(p99=9, cur=64), rc(sla_p99_ms=100)) == ("R6", "approve")
    assert rule(prop(p99=9.5, cur=64), rc(sla_p99_ms=100)) == ("R6", "escalate")


def test_r6_missing_sla_data_escalates():
    assert rule(prop(p99=2, cur=50)) == ("R6", "escalate")                  # no SLA for the service
    assert rule(prop(p99=2, cur=None), rc(sla_p99_ms=100)) == ("R6", "escalate")  # no current P99


def test_r6_uses_the_services_threshold_overrides():
    strict = rc(sla_p99_ms=1000, thresholds=ThresholdOverrides(max_p99_increase_ms=2))
    assert rule(prop(p99=3, cur=100), strict) == ("R6", "escalate")
    assert rule(prop(p99=2, cur=100), strict) == ("R6", "approve")


# ---- R7 Latency fix that costs money ------------------------------------------------

def test_r7_latency_fix_cost_limit_is_inclusive():
    assert rule(prop(category="latency", agent="latency", saving=20, p99=-30)) == ("R7", "approve")
    assert rule(prop(category="latency", agent="latency", saving=20.01, p99=-30)) == ("R7", "escalate")


# ---- R8 Fallthrough --------------------------------------------------------------

def test_r8_escalates_anything_no_rule_decides():
    assert rule(prop(category="availability", saving=3)) == ("R8", "escalate")
    assert rule(prop(saving=2.0)) == ("R8", "escalate")   # a "cost" change that costs more


# ---- conflicts -------------------------------------------------------------------

def test_detects_same_resource_and_opposing_latency_in_one_service():
    same = detect_conflicts([prop("a"), prop("b", agent="iam")])
    assert [(c.a, c.b, c.kind) for c in same] == [("a", "b", "same_resource")]
    slower, faster = prop("s", arn=VOL, p99=5), prop("f", arn=VOL2, category="latency", p99=-20, saving=3)
    assert [c.kind for c in detect_conflicts([slower, faster])] == ["opposing_metrics"]
    other_service = prop("f", arn=VOL2, category="latency", p99=-20, saving=3, service="other")
    assert detect_conflicts([slower, other_service]) == []


def test_pair_both_surviving_goes_to_the_human_with_a_priority_recommendation():
    a = prop("a", arn=INST, category="latency", agent="latency", saving=5, p99=-40)
    b = prop("b", arn=INST, saving=-30)
    decisions, escalations = decide_all([a, b], detect_conflicts([a, b]), rc())
    assert [(e.kind, e.proposal_ids, e.recommendation) for e in escalations] == [("pair", ["a", "b"], "b")]
    assert "cost comes before latency" in escalations[0].recommendation_reason
    assert all(d.outcome == "escalate" for d in decisions)


def test_pair_where_one_is_dropped_leaves_a_single_escalation_for_the_other():
    a = prop("a", arn=INST, affects=True)                  # R4 drop on a multi-AZ service
    b = prop("b", arn=INST, agent="iam", perms=["ec2:*"])  # R2 escalate
    decisions, escalations = decide_all([a, b], detect_conflicts([a, b]), rc(multi_az_required=True))
    assert {d.proposal_id: d.rule for d in decisions} == {"a": "R4", "b": "R2"}
    assert [(e.kind, e.proposal_ids) for e in escalations] == [("single", ["b"])]


def test_conflict_group_of_three_escalates_each_member():
    ps = [prop("a"), prop("b", agent="iam"), prop("c", agent="latency")]
    decisions, escalations = decide_all(ps, detect_conflicts(ps), rc())
    assert all((d.rule, d.outcome) == ("R8", "escalate") for d in decisions)
    assert sorted(e.proposal_ids[0] for e in escalations) == ["a", "b", "c"]
    assert all(e.kind == "single" for e in escalations)


def test_pair_recommendation_neither_when_both_are_risky():
    a, b = prop("a", weakens=True), prop("b", weakens=True)
    assert recommend_pair(a, b, rc())[0] == "neither"


def test_every_proposal_gets_exactly_one_decision():
    ps = [prop("a"), prop("b", arn=VOL2, reversible=False), prop("c", arn=ROLE, agent="iam")]
    decisions, _ = decide_all(ps, [], rc())
    assert [d.proposal_id for d in decisions] == ["a", "b", "c"]
    assert all(d.rule in {f"R{i}" for i in range(1, 9)} for d in decisions)


def test_conflict_objects_round_trip_through_state():
    c = Conflict("a", "b", "same_resource", "x")
    assert Conflict(**c.__dict__) == c


def test_recommendation_reason_mentions_an_availability_impact():
    rec, why = evaluate(prop(affects=True), rc()).recommendation, evaluate(prop(affects=True), rc()).recommendation_reason
    assert rec == "approve" and "affects availability" in why and "medium criticality" in why
    assert "no security or availability cost" in evaluate(prop(), rc()).recommendation_reason
