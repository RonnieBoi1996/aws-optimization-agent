"""The human gate: briefs, the CLI reviewer, and pause -> restart -> resume through
the real graph with the SQLite checkpointer. Scripted model, replay data, no AWS."""

import asyncio
import json

import pytest

from optimizer.agents.loop import SUBMIT_TOOL_NAME
from optimizer.arbitration.gate import CliReviewer, HumanAnswer, QuitForNow, build_brief, is_override
from optimizer.core.config import PROJECT_ROOT
from optimizer.core.llm import LLM
from optimizer.evaluation.replay import load_scenario, replay_servers
from optimizer.observability.logs import RunLog
from optimizer.agent_orchestration.graph import Runtime
from optimizer.agent_orchestration.run import drive
from fakes import block, msg, proposal

BASELINE = PROJECT_ROOT / "evals" / "replay" / "sandbox-baseline.yaml"
DATA_VOL = "arn:aws:ec2:eu-west-1:111122223333:volume/vol-0bb1000000000001"
READER = "arn:aws:iam::111122223333:role/workload/sandbox-reports-reader"


def iam_proposal():
    """Build an IAM proposal that narrows the reports reader's s3:*.

    Returns:
        The proposal dict.
    """
    return proposal(READER, category="security", change_kind="narrow_permissions", requires_snapshot=False,
                    change_summary="Narrow reports-access to ListBucket + GetObject on one bucket",
                    estimated_impact={"monthly_cost_delta_usd": 0, "permissions_removed": ["s3:*"]},
                    what_you_give_up="Any S3 access beyond reading the templates bucket.")


class OneRunClient:
    """Exactly one run's worth of scripted answers: a second agent run would crash (IndexError)."""
    def __init__(self):
        """Fake Anthropic client that sends each request to the cost or IAM script,
        depending on which agent's tools it carries.
        """
        self.scripts = {
            "cost": [msg(block("tool_use", id="c1", name="get_unattached_ebs", input={})),
                     msg(block("tool_use", id="c2", name=SUBMIT_TOOL_NAME, input={"proposals": [proposal(DATA_VOL)]}))],
            "iam": [msg(block("tool_use", id="i1", name="list_roles_summary", input={})),
                    msg(block("tool_use", id="i2", name=SUBMIT_TOOL_NAME, input={"proposals": [iam_proposal()]}))]}
        create = lambda **kw: self.scripts["iam" if any(t["name"] == "list_roles_summary" for t in kw["tools"])
                                          else "cost"].pop(0)
        from types import SimpleNamespace
        self.messages = SimpleNamespace(create=create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=create))


def runtime(config, sc, client, run_id):
    """Build a replay runtime with the human gate on.

    Args:
        config: Test config.
        sc: Replay scenario.
        client: Fake Anthropic client.
        run_id: Run ID.

    Returns:
        The Runtime.
    """
    cfg = config.model_copy(update={"aws": config.aws.model_copy(update={"account_id": sc.account_id})})
    log = RunLog(cfg.resolve(cfg.paths.runs_dir), run_id)
    return Runtime(config=cfg, llm=LLM(cfg, run_log=log, client=client), run_log=log, tagging=None,
                   exists=lambda arn: arn in sc.resources, mcp_servers=replay_servers(sc),
                   tag_map=sc.resources, gate=True)


class Scripted:
    def __init__(self, *answers):
        """Fake reviewer that gives scripted answers.

        Args:
            *answers: Choices to give in order; "quit" means decide later.
        """
        self.answers, self.briefs = list(answers), []

    def ask(self, brief):
        """Record the brief and give the next scripted answer.

        Args:
            brief: The escalation brief.

        Returns:
            The answer.

        Raises:
            QuitForNow: When the scripted answer is "quit".
        """
        self.briefs.append(brief)
        a = self.answers.pop(0)
        if a == "quit":
            raise QuitForNow()
        return HumanAnswer(choice=a, note="checked the runbook")


def test_pause_restart_and_resume(config, tmp_path):
    sc = load_scenario(BASELINE)
    db = tmp_path / "checkpoints.sqlite"
    run_id = "20261202T100000Z-gate01"
    start = {"run_id": run_id, "options": {"synthesize": False, "gate": True, "open_prs": False}}

    # 1st process: agents run, the rules escalate the IAM change (R2), the human quits.
    first = Scripted("quit")
    rt1 = runtime(config, sc, OneRunClient(), run_id)
    assert asyncio.run(drive(rt1, run_id, start, first, db)) is None
    brief = first.briefs[0]
    assert brief["rule"] == "R2" and brief["proposal_ids"] == [f"iam-{run_id}-001"]
    assert brief["choices"] == ["approve", "neither", "snooze"]
    assert "Priority-based recommendation: approve" in brief["text"] and "Give up:" in brief["text"]

    # 2nd process (fresh runtime, fresh graph, same DB): the model client is empty, so any
    # re-run of an agent would crash. Only the gate continues.
    exhausted = OneRunClient()
    exhausted.scripts = {"cost": [], "iam": []}
    second = Scripted("approve")
    final = asyncio.run(drive(runtime(config, sc, exhausted, run_id), run_id, None, second, db))
    assert final is not None
    assert final["status"] == {f"cost-{run_id}-001": "approved", f"iam-{run_id}-001": "approved"}
    assert [d["rule"] for d in final["decisions"]] == ["R6", "R2"]
    assert final["human"][0]["choice"] == "approve" and final["human"][0]["override"] is False

    events = [json.loads(line) for line in (tmp_path / "runs" / f"{run_id}.jsonl").read_text().splitlines()]
    human = [e for e in events if e["kind"] == "human_decision"]
    assert len(human) == 1 and human[0]["note"] == "checked the runbook"  # logged once, not per re-run
    summary = (tmp_path / "out" / run_id / "summary.md").read_text()
    assert "## Decisions" in summary and "R2" in summary and "**approved**" in summary


def test_no_gate_leaves_escalations_pending(config, tmp_path):
    sc = load_scenario(BASELINE)
    run_id = "20261202T100000Z-gate02"
    rt = runtime(config, sc, OneRunClient(), run_id)
    rt.gate = False
    final = asyncio.run(drive(rt, run_id, {"run_id": run_id, "options": {}}, None, tmp_path / "c.sqlite"))
    assert final["status"][f"iam-{run_id}-001"] == "pending"
    assert final["human"] == []


def test_overrides_are_judged_against_the_recommendation():
    assert is_override("approve", "approve") is False
    assert is_override("approve", "neither") is True
    assert is_override("reject", "neither") is False
    assert is_override("a", "b") is True
    assert is_override("a", "snooze") is None


def test_cli_reviewer_keys_retry_and_quit():
    brief = {"kind": "pair", "text": "brief", "choices": ["a", "b", "neither", "snooze"]}
    answers = iter(["x", "B", "too slow for us"])
    out = []
    a = CliReviewer(input_fn=lambda _: next(answers), print_fn=out.append).ask(brief)
    assert (a.choice, a.note) == ("b", "too slow for us")
    assert any("Please type one of" in o for o in out)
    with pytest.raises(QuitForNow):
        CliReviewer(input_fn=lambda _: "q", print_fn=lambda *_: None).ask(brief)


def test_brief_for_a_pair_labels_a_and_b():
    p = lambda pid: {"id": pid, "agent": "cost", "category": "cost", "change_summary": "c", "resource_arn": "arn",
                     "service": "s", "iac_repo": "r", "iac_path": "p", "rationale": "w", "what_you_give_up": "g",
                     "estimated_impact": {"monthly_cost_delta_usd": -3, "p99_delta_ms": 4}, "risk_level": "low",
                     "reversible": True, "requires_snapshot": False, "affects_availability": False,
                     "affects_availability_reason": "", "weakens_security": False, "weakens_security_reason": "",
                     "evidence": []}
    d = {"rule": "R8", "outcome": "escalate", "reason": "conflict", "doc_refs": []}
    b = build_brief({"kind": "pair", "proposal_ids": ["x", "y"], "rule": "R8", "reason": "conflict",
                     "recommendation": "a", "recommendation_reason": "it saves more"},
                    {"x": p("x"), "y": p("y")}, {"x": d, "y": d})
    assert "A: x" in b["text"] and "B: y" in b["text"] and "choose A" in b["text"]
    assert "P99 +4 ms" in b["text"] and b["choices"] == ["a", "b", "neither", "snooze"]
