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
    """A saving that adds latency vs a latency fix, in the same service."""
    def slower(x: Proposal) -> bool:
        return (x.estimated_impact.p99_delta_ms or 0) > 0

    def faster(x: Proposal) -> bool:
        return (x.estimated_impact.p99_delta_ms or 0) < 0
    return (slower(p) and faster(q)) or (faster(p) and slower(q))


def conflict_groups(conflicts: list[Conflict]) -> list[set[str]]:
    """Connected components: A-B and B-C make one group {A, B, C}."""
    groups: list[set[str]] = []
    for c in conflicts:
        hit = [g for g in groups if c.a in g or c.b in g]
        merged = {c.a, c.b}.union(*hit) if hit else {c.a, c.b}
        groups = [g for g in groups if g not in hit] + [merged]
    return groups
