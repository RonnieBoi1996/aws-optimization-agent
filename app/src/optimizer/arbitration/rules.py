"""The rule engine (section 6). Plain Python: no model decides. Conflicts: conflicts.py.

Priority: security > availability > cost >= latency.

Rules, first match wins, and every decision records its rule ID:

  R0 Decided        you already rejected/snoozed it, or it's in a PR (ledger.py) -> drop
                    (comes back after suppress_days, or early if the evidence moved a lot)
  R1 Protected      do_not_touch, or the optimizer's own identity       -> drop
  R2 Sensitive      touches IAM, or not reversible                      -> escalate
  R3 Security       conflicting pair, exactly one weakens security      -> that one is dropped,
                                                                           the other goes on to R4+
  R4 Availability   pushes P99 over the SLA, or affects availability on a
                    dr_role / multi-AZ / min-capacity service           -> drop
  R5 Documented     the service docs mention the resource               -> escalate (cites doc:line)
  R6 Cost vs P99    a saving that may add latency                       -> approve within thresholds,
                                                                           else escalate
  R7 Latency fix    a latency fix that costs money                      -> approve up to the limit,
                                                                           else escalate
  R8 Fallthrough    nothing matched                                     -> escalate (never a silent default)

Interpretation choices (the spec leaves these open; each is the cautious reading):
- R3 "recommended" = wins the conflict, then still has to pass R4-R8 like any proposal.
- R4's SLA check drops a change that would *cross* the SLA. If P99 is already over
  it, the SLA is already broken: R6 escalates that to a human instead.
- R4 has no capacity numbers from the agents, so for dr_role / multi_az_required /
  min_capacity it uses the proposal's own `affects_availability` flag.
- R6 with no latency estimate: approve only if the change doesn't affect
  availability (e.g. deleting a detached volume); otherwise escalate.
- Two conflicting proposals that both survive the rules go to the human as a
  pair ("A or B"). A conflict involving 3+ proposals escalates each of them.

"Approve" never means "apply": it means the synthesizer writes the Terraform
change and (with --no-dry-run) opens a PR, which a human still reviews and merges.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Literal

from optimizer.arbitration import ledger
from optimizer.arbitration.conflicts import Conflict, conflict_groups
from optimizer.core.config import LedgerConfig, Thresholds
from optimizer.core.schemas import Proposal, ServiceConstraints
from optimizer.safety.protection import protection_reason

Outcome = Literal["approve", "drop", "escalate"]
Recommendation = Literal["approve", "reject", "a", "b", "neither"]

# security > availability > cost >= latency (lower index = higher priority)
CATEGORY_PRIORITY = {"security": 0, "availability": 1, "cost": 2, "latency": 3}


@dataclass
class Decision:
    proposal_id: str
    rule: str                          # "R1".."R8"
    outcome: Outcome
    reason: str
    recommendation: Recommendation     # priority-based, shown to the human on escalation
    recommendation_reason: str
    conflict_with: list[str] = field(default_factory=list)
    doc_refs: list[str] = field(default_factory=list)   # "context/<svc>/docs/x.md:12" (R5)
    history: str = ""                                   # decided before, but back (R0 didn't drop it)

    def as_dict(self) -> dict:
        """Convert the decision to a plain dict.

        Returns:
            The decision's fields as a dict.
        """
        return asdict(self)


@dataclass
class Escalation:
    """One thing the human decides: a single proposal, or a conflicting pair (A or B)."""
    kind: Literal["single", "pair"]
    proposal_ids: list[str]
    rule: str
    reason: str
    recommendation: Recommendation
    recommendation_reason: str

    def as_dict(self) -> dict:
        """Convert the escalation to a plain dict.

        Returns:
            The escalation's fields as a dict.
        """
        return asdict(self)


@dataclass
class RuleContext:
    """What the rules know about each proposal's service. Built from LoadedContext."""
    constraints: dict[str, ServiceConstraints]   # service -> constraints
    docs: dict[str, str]                         # "context/<svc>/docs/x.md" -> text (every service)
    tag_map: dict[str, dict[str, str]]
    defaults: Thresholds
    ledger: list = field(default_factory=list)          # ledger.Entry, for R0
    ledger_cfg: LedgerConfig = field(default_factory=LedgerConfig)
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def constraints_for(self, p: Proposal) -> ServiceConstraints:
        """Get the constraints for a proposal's service, falling back to `_default`.

        Args:
            p: The proposal.

        Returns:
            The service's constraints.
        """
        return self.constraints.get(p.service) or self.constraints["_default"]

    def thresholds_for(self, p: Proposal) -> Thresholds:
        """Get the thresholds for a proposal: defaults with the service's overrides applied.

        Args:
            p: The proposal.

        Returns:
            The effective thresholds.
        """
        over = self.constraints_for(p).thresholds
        if over is None:
            return self.defaults
        return self.defaults.model_copy(update={k: v for k, v in over.model_dump().items() if v is not None})


# --------------------------------------------------------------------------- #
# The rules (each returns (outcome, reason) or None = doesn't apply)
# --------------------------------------------------------------------------- #

def r1_protected(p: Proposal, rc: RuleContext) -> tuple[Outcome, str] | None:
    """R1: drop proposals that touch a protected resource.

    Args:
        p: The proposal.
        rc: Rule context (constraints, thresholds, tags, docs, ledger).

    Returns:
        (outcome, reason) if the rule fires, otherwise None.
    """
    reason = protection_reason(p.resource_arn, rc.constraints_for(p).do_not_touch, rc.tag_map.get(p.resource_arn))
    return ("drop", f"protected: {reason}") if reason else None


def r2_sensitive(p: Proposal) -> tuple[Outcome, str] | None:
    """R2: escalate proposals that touch IAM or can't be reversed.

    Args:
        p: The proposal.

    Returns:
        (outcome, reason) if the rule fires, otherwise None.
    """
    why = []
    if ":iam::" in p.resource_arn or p.agent == "iam" or p.estimated_impact.permissions_removed:
        why.append("touches IAM")
    if not p.reversible:
        why.append("not reversible")
    return ("escalate", " and ".join(why)) if why else None


def r4_availability(p: Proposal, rc: RuleContext) -> tuple[Outcome, str] | None:
    """R4: drop changes that would cross the SLA or affect availability of a critical service.

    Args:
        p: The proposal.
        rc: Rule context (constraints, thresholds, tags, docs, ledger).

    Returns:
        (outcome, reason) if the rule fires, otherwise None.
    """
    c = rc.constraints_for(p)
    delta, cur = p.estimated_impact.p99_delta_ms, p.current_p99_ms
    # Only a change that *crosses* the SLA. Already over it: R6 escalates instead.
    if c.sla_p99_ms is not None and cur is not None and delta is not None and delta > 0:
        if cur < c.sla_p99_ms < cur + delta:
            return ("drop", f"would push P99 from {cur:g} to {cur + delta:g} ms, over the "
                            f"{c.sla_p99_ms:g} ms SLA of service {p.service}")
    if p.affects_availability:
        if c.dr_role:
            return "drop", f"affects availability of a disaster-recovery service ({p.service}, dr_role: true)"
        if c.multi_az_required:
            return "drop", f"affects availability of a service that requires multi-AZ ({p.service})"
        if c.min_capacity:
            return "drop", f"affects availability of a service with min_capacity {c.min_capacity} ({p.service})"
    return None


def _needles(p: Proposal, rc: RuleContext) -> list[str]:
    """Names a doc could use for this resource: its ID, its Name tag.

    Args:
        p: The proposal.
        rc: Rule context (constraints, thresholds, tags, docs, ledger).

    Returns:
        The distinct names, at least 3 characters long.
    """
    rid = re.split(r"[:/]", p.resource_arn)[-1]
    names = [rid, rc.tag_map.get(p.resource_arn, {}).get("Name", "")]
    return [n for n in dict.fromkeys(names) if len(n) >= 3]


def doc_mentions(p: Proposal, rc: RuleContext) -> list[str]:
    """Every doc line naming the resource, as "path:line". Whole-name matches only:
    "sandbox-data-1" must not match "sandbox-data-10".

    Args:
        p: The proposal.
        rc: Rule context (constraints, thresholds, tags, docs, ledger).

    Returns:
        The matching "path:line" references.
    """
    refs = []
    for needle in _needles(p, rc):
        pattern = re.compile(rf"(?<![\w-]){re.escape(needle)}(?![\w-])")
        for path, text in sorted(rc.docs.items()):
            for n, line in enumerate(text.splitlines(), 1):
                if pattern.search(line):
                    refs.append(f"{path}:{n}")
    return list(dict.fromkeys(refs))


def r5_documented(p: Proposal, rc: RuleContext) -> tuple[Outcome, str, list[str]] | None:
    """R5: escalate when the service docs mention the resource.

    Args:
        p: The proposal.
        rc: Rule context (constraints, thresholds, tags, docs, ledger).

    Returns:
        (outcome, reason, doc references) if the rule fires, otherwise None.
    """
    refs = doc_mentions(p, rc)
    if not refs:
        return None
    return "escalate", "the service docs mention this resource: " + ", ".join(refs[:5]), refs


def r6_cost_vs_latency(p: Proposal, rc: RuleContext) -> tuple[Outcome, str] | None:
    """R6: approve savings with acceptable latency impact, escalate the rest.

    Args:
        p: The proposal.
        rc: Rule context (constraints, thresholds, tags, docs, ledger).

    Returns:
        (outcome, reason) if the rule fires, otherwise None.
    """
    if p.category != "cost" or p.estimated_impact.monthly_cost_delta_usd >= 0:
        return None
    delta = p.estimated_impact.p99_delta_ms
    if delta is None:
        if not p.affects_availability:
            return "approve", "a saving with no latency impact reported and no effect on availability"
        return "escalate", "a saving that affects availability, with no latency estimate"
    if delta <= 0:
        return "approve", f"a saving that doesn't add latency (P99 {delta:+g} ms)"
    t, sla, cur = rc.thresholds_for(p), rc.constraints_for(p).sla_p99_ms, p.current_p99_ms
    if sla is None or cur is None:
        return "escalate", (f"adds {delta:g} ms to P99, but there's no "
                            f"{'SLA' if sla is None else 'current P99'} to judge the headroom")
    if cur >= sla:
        return "escalate", f"P99 is already {cur:g} ms, at or over the {sla:g} ms SLA"
    headroom = sla - cur
    if delta <= t.max_p99_increase_ms and delta <= t.max_sla_headroom_fraction * headroom:
        return "approve", (f"adds {delta:g} ms: within max_p99_increase_ms ({t.max_p99_increase_ms:g}) and "
                           f"{t.max_sla_headroom_fraction:.0%} of the {headroom:g} ms SLA headroom")
    return "escalate", (f"adds {delta:g} ms: over max_p99_increase_ms ({t.max_p99_increase_ms:g}) or "
                        f"{t.max_sla_headroom_fraction:.0%} of the {headroom:g} ms SLA headroom")


def r7_latency_fix(p: Proposal, rc: RuleContext) -> tuple[Outcome, str] | None:
    """R7: approve latency fixes whose added cost is within the limit, escalate the rest.

    Args:
        p: The proposal.
        rc: Rule context (constraints, thresholds, tags, docs, ledger).

    Returns:
        (outcome, reason) if the rule fires, otherwise None.
    """
    if p.category != "latency" or p.estimated_impact.monthly_cost_delta_usd <= 0:
        return None
    cost, limit = p.estimated_impact.monthly_cost_delta_usd, rc.thresholds_for(p).max_latency_fix_monthly_cost_usd
    if cost <= limit:
        return "approve", f"a latency fix costing ${cost:,.2f}/month, within the ${limit:,.2f} limit"
    return "escalate", f"a latency fix costing ${cost:,.2f}/month, over the ${limit:,.2f} limit"


# --------------------------------------------------------------------------- #
# Priority-based recommendation (what the human sees on an escalation)
# --------------------------------------------------------------------------- #

def recommend(p: Proposal, rc: RuleContext) -> tuple[Recommendation, str]:
    """Decide what to recommend to the human if this proposal is escalated.

    Args:
        p: The proposal.
        rc: Rule context (constraints, thresholds, tags, docs, ledger).

    Returns:
        A tuple of (approve or reject, reason).
    """
    c = rc.constraints_for(p)
    if p.weakens_security:
        return "reject", "it weakens security, and security comes first"
    if p.affects_availability and (c.criticality == "high" or c.dr_role or c.multi_az_required or c.min_capacity):
        return "reject", f"it affects availability of a {c.criticality}-criticality service"
    gain = "removes permissions" if p.estimated_impact.permissions_removed else f"a {p.category} gain"
    if p.affects_availability:
        return "approve", (f"{gain}; it affects availability, but {p.service} is {c.criticality} criticality "
                           "with no DR, multi-AZ or minimum-capacity constraint")
    return "approve", f"{gain}, with no security or availability cost flagged"


def recommend_pair(a: Proposal, b: Proposal, rc: RuleContext) -> tuple[Recommendation, str]:
    """Recommend which of two conflicting proposals to keep.

    Args:
        a: Proposal A.
        b: Proposal B.
        rc: Rule context.

    Returns:
        A tuple of (a, b or neither, reason).
    """
    ra, rb = recommend(a, rc)[0], recommend(b, rc)[0]
    if ra == "reject" and rb == "reject":
        return "neither", "both weaken security or put availability at risk"
    if ra != rb:
        return ("a", "B " + recommend(b, rc)[1]) if ra == "approve" else ("b", "A " + recommend(a, rc)[1])

    def rank(x: Proposal):
        """Sort key: category priority first, then the bigger saving.

        Args:
            x: The proposal.

        Returns:
            A tuple used to order proposals.
        """
        return (CATEGORY_PRIORITY[x.category], x.estimated_impact.monthly_cost_delta_usd)
    first = min((a, b), key=rank)
    why = (f"{first.category} comes before {(b if first is a else a).category}"
           if a.category != b.category else "it saves more")
    return ("a" if first is a else "b"), why


# --------------------------------------------------------------------------- #
# The engine
# --------------------------------------------------------------------------- #

def evaluate(p: Proposal, rc: RuleContext) -> Decision:
    """R1, R2, R4-R8 for one proposal (R3 needs a pair; see decide_all).

    Args:
        p: The proposal.
        rc: Rule context (constraints, thresholds, tags, docs, ledger).

    Returns:
        The decision for the proposal.
    """
    rec, rec_why = recommend(p, rc)

    drop_why, history = ledger.match(p, rc.ledger, rc.ledger_cfg, rc.now) if rc.ledger else (None, "")

    def d(rule: str, outcome: Outcome, reason: str, refs: list[str] | None = None) -> Decision:
        """Build a Decision for this proposal.

        Args:
            rule: The rule that decided (e.g. R1).
            outcome: approve, drop or escalate.
            reason: Why.
            refs: Doc references, for R5.

        Returns:
            The Decision.
        """
        return Decision(p.id, rule, outcome, reason, rec, rec_why, doc_refs=refs or [], history=history)

    if drop_why:
        return d("R0", "drop", f"already decided: {drop_why}")
    if r := r1_protected(p, rc):
        return d("R1", *r)
    if r := r2_sensitive(p):
        return d("R2", *r)
    if r := r4_availability(p, rc):
        return d("R4", *r)
    if r5 := r5_documented(p, rc):
        return d("R5", r5[0], r5[1], r5[2])
    if r := r6_cost_vs_latency(p, rc):
        return d("R6", *r)
    if r := r7_latency_fix(p, rc):
        return d("R7", *r)
    return d("R8", "escalate", "no rule decided this proposal")


def decide_all(proposals: list[Proposal], conflicts: list[Conflict], rc: RuleContext
               ) -> tuple[list[Decision], list[Escalation]]:
    """Run the rules over every proposal and resolve conflicts.

    Args:
        proposals: All proposals from this run.
        conflicts: Pairwise conflicts between them.
        rc: Rule context.

    Returns:
        A tuple of (one decision per proposal, in order; the escalations for the human).
    """
    by_id = {p.id: p for p in proposals}
    decisions: dict[str, Decision] = {}
    escalations: list[Escalation] = []

    for group in conflict_groups(conflicts):
        members = sorted(group)
        others = {m: [x for x in members if x != m] for m in members}
        if len(members) > 2:
            for m in members:
                dec = evaluate(by_id[m], rc)
                if dec.outcome != "drop":  # can't pick one of 3+ automatically: ask about each
                    dec = Decision(m, "R8", "escalate", f"in a conflict group of {len(members)} proposals "
                                   f"({', '.join(others[m])}); decide each one", dec.recommendation,
                                   dec.recommendation_reason, others[m], dec.doc_refs)
                dec.conflict_with = others[m]
                decisions[m] = dec
            continue

        a, b = (by_id[m] for m in members)
        # R3: exactly one of the pair weakens security -> it loses the conflict.
        if a.weakens_security != b.weakens_security:
            loser, winner = (a, b) if a.weakens_security else (b, a)
            decisions[loser.id] = Decision(loser.id, "R3", "drop",
                                           f"conflicts with {winner.id}, which doesn't weaken security",
                                           "reject", "it weakens security", [winner.id])
            dec = evaluate(winner, rc)
            dec.conflict_with = [loser.id]
            decisions[winner.id] = dec
            continue

        da, db = evaluate(a, rc), evaluate(b, rc)
        da.conflict_with, db.conflict_with = [b.id], [a.id]
        if da.outcome == "drop" or db.outcome == "drop":
            decisions[a.id], decisions[b.id] = da, db  # at most one survives: no conflict left
            continue
        # Both survive: a human picks A, B or neither.
        rec, why = recommend_pair(a, b, rc)
        rule = next((x.rule for x in (da, db) if x.outcome == "escalate"), "R8")
        reason = f"{a.id} and {b.id} conflict; pick one"
        for x in (da, db):
            decisions[x.proposal_id] = Decision(x.proposal_id, rule, "escalate", reason + f" ({x.rule}: {x.reason})",
                                                x.recommendation, x.recommendation_reason, x.conflict_with, x.doc_refs)
        escalations.append(Escalation("pair", [a.id, b.id], rule, reason, rec, why))

    paired = {i for e in escalations for i in e.proposal_ids}
    for p in proposals:
        if p.id not in decisions:
            decisions[p.id] = evaluate(p, rc)
        dec = decisions[p.id]
        if dec.outcome == "escalate" and p.id not in paired:
            escalations.append(Escalation("single", [p.id], dec.rule, dec.reason, dec.recommendation,
                                          dec.recommendation_reason))
    return [decisions[p.id] for p in proposals], escalations
