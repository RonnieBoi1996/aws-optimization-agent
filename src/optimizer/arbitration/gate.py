"""The human gate (section 6): briefs for escalated proposals, and who answers them.

How it fits together:
- The graph's human_gate node calls LangGraph `interrupt(brief)` once per
  escalation. The run pauses and the SQLite checkpointer saves it, so it survives
  a restart (`optimizer resume --run-id ...`).
- A `Reviewer` answers each brief. v1 is `CliReviewer` (a terminal prompt). A Slack
  reviewer only has to implement the same `ask(brief) -> answer`: the graph,
  the rules and the brief don't change.

The brief is built by code from the proposal fields, not written by a model: it
must show exactly what the rule engine saw, and nothing invented.
"""

from __future__ import annotations

from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from optimizer.safety.scrub import scrub

Choice = Literal["approve", "a", "b", "neither", "snooze"]
SINGLE_CHOICES = ("approve", "neither", "snooze")
PAIR_CHOICES = ("a", "b", "neither", "snooze")


class HumanAnswer(BaseModel):
    """What a reviewer returns. Checked before it reaches the graph."""
    model_config = ConfigDict(extra="forbid")
    choice: Choice
    note: str = Field(default="", max_length=2000)
    reviewer: str = "cli"


class QuitForNow(Exception):
    """The reviewer wants to stop and decide later; the run stays paused."""


class Reviewer(Protocol):
    def ask(self, brief: dict) -> HumanAnswer: ...


# --------------------------------------------------------------------------- #
# Briefs
# --------------------------------------------------------------------------- #

def _money(v: float) -> str:
    return f"saves ${abs(v):,.2f}/month" if v < 0 else f"costs ${v:,.2f}/month more" if v > 0 else "no cost change"


def _proposal_text(label: str, p: dict, decision: dict) -> list[str]:
    imp = p["estimated_impact"]
    impact = [_money(imp["monthly_cost_delta_usd"])]
    if imp.get("p99_delta_ms") is not None:
        impact.append(f"P99 {imp['p99_delta_ms']:+g} ms")
    if imp.get("permissions_removed"):
        impact.append("removes " + ", ".join(imp["permissions_removed"][:10]))
    lines = [
        f"{label}{p['id']}  ({p['agent']} agent, {p['category']})",
        f"  Change:       {p['change_summary']}",
        f"  Resource:     {p['resource_arn']}  (service {p['service']}, stack {p['iac_repo']}/{p['iac_path']})",
        f"  Why:          {p['rationale']}",
        f"  Give up:      {p['what_you_give_up']}",
        f"  Impact:       {'; '.join(impact)} · risk {p['risk_level']} · "
        f"{'reversible' if p['reversible'] else 'NOT reversible'}"
        + (" · snapshot first" if p["requires_snapshot"] else ""),
        f"  Availability: {'AFFECTED' if p['affects_availability'] else 'not affected'}: {p['affects_availability_reason']}",
        f"  Security:     {'WEAKENED' if p['weakens_security'] else 'not weakened'}: {p['weakens_security_reason']}",
        "  Evidence:",
    ]
    for e in p["evidence"][:8]:
        val = f"{e['value']} {e.get('unit') or ''}".strip()
        lines.append(f"    - {e['metric']}: {val}  [{str(e['window_start'])[:10]} -> {str(e['window_end'])[:10]}, "
                     f"{e['source_tool']}]")
    lines.append(f"  Rule:         {decision['rule']} -> {decision['outcome']}: {decision['reason']}")
    if decision.get("history"):
        lines.append(f"  Decided before: {decision['history']}")
    for ref in decision.get("doc_refs", [])[:5]:
        lines.append(f"                see {ref}")
    return lines


def build_brief(escalation: dict, proposals: dict[str, dict], decisions: dict[str, dict]) -> dict:
    """A plain, JSON-serializable brief: it's what interrupt() saves in the checkpoint."""
    ids = escalation["proposal_ids"]
    pair = escalation["kind"] == "pair"
    lines = [f"Escalated by {escalation['rule']}: {escalation['reason']}", ""]
    for label, pid in zip(("A: ", "B: ") if pair else ("",), ids):
        lines += _proposal_text(label, proposals[pid], decisions[pid]) + [""]
    rec = escalation["recommendation"]
    rec_text = {"approve": "approve", "reject": "don't do it", "a": "choose A", "b": "choose B",
                "neither": "neither"}[rec]
    lines.append(f"Priority-based recommendation: {rec_text} ({escalation['recommendation_reason']})")
    return {
        "kind": escalation["kind"],
        "proposal_ids": ids,
        "rule": escalation["rule"],
        "recommendation": rec,
        "choices": list(PAIR_CHOICES if pair else SINGLE_CHOICES),
        # Model-written fields are in here, so scrub secrets like everything else we print.
        "text": scrub("\n".join(lines)),
    }


def is_override(recommendation: str, choice: str) -> bool | None:
    """Did the human go against the rules' recommendation? None = no decision (snooze)."""
    if choice == "snooze":
        return None
    agrees = {"approve": {"approve"}, "reject": {"neither"}, "a": {"a"}, "b": {"b"}, "neither": {"neither"}}
    return choice not in agrees[recommendation]


# --------------------------------------------------------------------------- #
# v1 reviewer: the terminal
# --------------------------------------------------------------------------- #

class CliReviewer:
    KEYS = {"a": "a", "b": "b", "y": "approve", "n": "neither", "s": "snooze"}

    def __init__(self, input_fn=input, print_fn=print):
        self.input, self.print = input_fn, print_fn

    def ask(self, brief: dict) -> HumanAnswer:
        self.print("\n" + "=" * 78 + "\n" + brief["text"] + "\n" + "-" * 78)
        if brief["kind"] == "pair":
            prompt, keys = "[a] choose A  [b] choose B  [n] neither  [s] snooze  [q] decide later: ", "abnsq"
        else:
            prompt, keys = "[y] approve  [n] don't do it  [s] snooze  [q] decide later: ", "ynsq"
        while True:
            k = self.input(prompt).strip().lower()[:1]
            if k == "q":
                raise QuitForNow()
            if k and k in keys:
                break
            self.print(f"Please type one of: {', '.join(keys)}")
        note = self.input("Note (optional, Enter to skip): ").strip()
        return HumanAnswer(choice=self.KEYS[k], note=note)
