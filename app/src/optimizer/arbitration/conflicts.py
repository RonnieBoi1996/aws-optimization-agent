"""Conflict detection (section 6): which proposals can't both happen. Deterministic.

Two proposals conflict when they change the same resource, or when, in the same
service, one adds latency and the other removes it (a saving vs a latency fix).
The rule engine (rules.py) decides what happens to each conflict group.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from optimizer.core.schemas import Proposal


@dataclass
class Conflict:
    a: str             # proposal IDs
    b: str
    kind: Literal["same_resource", "opposing_metrics"]
    detail: str


def detect_conflicts(proposals: list[Proposal]) -> list[Conflict]:
    """Find pairs of proposals that clash.

    Two proposals conflict when they change the same resource, or when they are in
    the same service and one adds latency while the other removes it.

    Args:
        proposals: All proposals from this run.

    Returns:
        One Conflict per clashing pair.
    """
    out: list[Conflict] = []
    for i, p in enumerate(proposals):
        for q in proposals[i + 1:]:
            if p.resource_arn == q.resource_arn:
                out.append(Conflict(p.id, q.id, "same_resource",
                                    f"both change {p.resource_arn} ({p.agent} and {q.agent})"))
            elif p.service == q.service and _opposing(p, q):
                out.append(Conflict(p.id, q.id, "opposing_metrics",
                                    f"in service {p.service}, one change adds latency and the other removes it"))
    return out


def _opposing(p: Proposal, q: Proposal) -> bool:
    """A saving that adds latency vs a latency fix, in the same service.

    Args:
        p: First proposal.
        q: Second proposal.

    Returns:
        True if one makes P99 slower and the other makes it faster.
    """
    def slower(x: Proposal) -> bool:
        """Whether a proposal increases P99 latency.

        Args:
            x: The proposal.

        Returns:
            True if its P99 delta is positive.
        """
        return (x.estimated_impact.p99_delta_ms or 0) > 0

    def faster(x: Proposal) -> bool:
        """Whether a proposal decreases P99 latency.

        Args:
            x: The proposal.

        Returns:
            True if its P99 delta is negative.
        """
        return (x.estimated_impact.p99_delta_ms or 0) < 0
    return (slower(p) and faster(q)) or (faster(p) and slower(q))


def conflict_groups(conflicts: list[Conflict]) -> list[set[str]]:
    """Connected components: A-B and B-C make one group {A, B, C}.

    Args:
        conflicts: Pairwise conflicts.

    Returns:
        A list of sets of proposal IDs, one per group.
    """
    groups: list[set[str]] = []
    for c in conflicts:
        hit = [g for g in groups if c.a in g or c.b in g]
        merged = {c.a, c.b}.union(*hit) if hit else {c.a, c.b}
        groups = [g for g in groups if g not in hit] + [merged]
    return groups
