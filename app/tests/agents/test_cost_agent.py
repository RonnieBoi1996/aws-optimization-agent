"""Cost agent loop, validate, load_context and the M3 graph, with a scripted fake model."""

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from optimizer.agents.cost.agent import SYSTEM_PROMPT, build_prefix, build_task
from optimizer.agents.loop import SUBMIT_TOOL_NAME, run_tool_loop
from optimizer.core.config import load_config
from optimizer.core.llm import LLM, build_request
from optimizer.observability.logs import RunLog
from optimizer.agent_orchestration.context import load_context
from optimizer.agent_orchestration.graph import Runtime, build_graph
from optimizer.safety.protection import protection_reason
from optimizer.safety.validate import validate

from fakes import (ACCT, MANAGED_TAGS, NOW, VOL, FakeTagging, ScriptedClient, block,  # noqa: F401
                   fake_tools_server, msg, proposal, script_happy, write_service)


async def _loop(llm, task="t"):
    """Run the cost agent's tool loop against the fake tools server.

    Args:
        llm: LLM wrapper (with a scripted client).
        task: Task message.

    Returns:
        The loop result.
    """
    from optimizer.agents.cost.agent import build_prefix
    srv = fake_tools_server()
    async with Client(srv) as client:
        prefix = build_prefix((await client.list_tools()).tools, "ctx")
        return await run_tool_loop(llm=llm, agent="cost", role="smart", prefix=prefix, task=task,
                                   mcp_client=client, max_turns=4)


# ---- agent loop --------------------------------------------------------------

def test_loop_runs_tools_wraps_results_and_stops_on_submit(config):
    fake = ScriptedClient(script_happy())
    result = asyncio.run(_loop(LLM(config, client=fake)))
    assert result.stop == "submitted" and result.submitted == [proposal()]
    assert result.tool_calls == ["get_unattached_ebs", SUBMIT_TOOL_NAME]
    # The tool result reached the model quoted as untrusted data, injection text included.
    tool_result = fake.requests[1]["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result"
    assert tool_result["content"].startswith('<untrusted_data source="tool:get_unattached_ebs">')


def test_loop_gives_up_after_max_turns(config):
    fake = ScriptedClient([msg(block("tool_use", id=f"t{i}", name="get_cost_by_service", input={}))
                           for i in range(4)])
    result = asyncio.run(_loop(LLM(config, client=fake)))
    assert result.stop == "max_turns" and result.submitted is None


def test_loop_reminds_once_then_stops_without_submission(config):
    fake = ScriptedClient([msg(block("text", text="done"), stop="end_turn"),
                           msg(block("text", text="still done"), stop="end_turn")])
    result = asyncio.run(_loop(LLM(config, client=fake)))
    assert result.stop == "no_tool_call" and len(fake.requests) == 2


def test_bad_tool_arguments_come_back_as_error_not_crash(config):
    fake = ScriptedClient([msg(block("tool_use", id="t1", name="get_cost_by_service", input={"days": "lots"})),
                           msg(block("tool_use", id="t2", name=SUBMIT_TOOL_NAME, input={"proposals": []}))])
    result = asyncio.run(_loop(LLM(config, client=fake)))
    assert result.stop == "submitted" and result.submitted == []
    assert fake.requests[1]["messages"][-1]["content"][0]["is_error"] is True


# ---- prompt caching: the Cost agent's prefix is stable ----------------------

def test_cost_prefix_is_byte_identical_between_runs(config):
    async def tools():
        """List the fake server's tools.

        Returns:
            The MCP tool definitions.
        """
        async with Client(fake_tools_server()) as c:
            return (await c.list_tools()).tools
    t = asyncio.run(tools())
    a = build_request(config.models.smart, build_prefix(t, "ctx"), build_task("run-A", "eu-west-1", NOW))
    b = build_request(config.models.smart, build_prefix(t, "ctx"), build_task("run-B", "eu-west-1", NOW + timedelta(days=3)))
    stable = lambda r: json.dumps([r["tools"], r["system"], r["messages"][0]["content"][0]])
    assert stable(a) == stable(b)
    assert [t["name"] for t in a["tools"]][-1] == SUBMIT_TOOL_NAME  # fixed order: sorted MCP tools, then submit


def test_system_prompt_has_nothing_volatile():
    assert not re.search(r"\d{4}-\d{2}-\d{2}|\d{12}|run-", SYSTEM_PROMPT)


# ---- protection --------------------------------------------------------------

@pytest.mark.parametrize("arn,protected", [
    (f"arn:aws:iam::{ACCT}:role/optimizer/tf-apply", True),
    (f"arn:aws:iam::{ACCT}:policy/optimizer/workload-boundary", True),
    ("arn:aws:s3:::tfstate-123456789012-eu-west-1", True),
    ("arn:aws:s3:::optimizer-ledger-123456789012-eu-west-1", True),
    (f"arn:aws:sns:us-east-1:{ACCT}:optimizer-readonly-role-writes", True),
    (f"arn:aws:iam::{ACCT}:role/workload/app", False),
    (VOL, False),
])
def test_own_identity_is_protected(arn, protected):
    assert (protection_reason(arn) is not None) is protected


def test_do_not_touch_patterns():
    assert protection_reason(VOL, ["arn:aws:ec2:*:*:volume/vol-0abc"])
    assert protection_reason(VOL, [VOL])
    assert protection_reason(VOL, ["arn:aws:ec2:*:*:volume/vol-other"]) is None


# ---- load_context + validate -------------------------------------------------

def make_ctx(tmp_path, tag_map, **sandbox_constraints):
    """Load a context with a high-criticality default and a sandbox service.

    Args:
        tmp_path: Directory for the context files.
        tag_map: Resource ARN -> tags.
        **sandbox_constraints: Constraints for the sandbox service.

    Returns:
        The LoadedContext.
    """
    write_service(tmp_path, "_default", criticality="high")
    write_service(tmp_path, "sandbox", **sandbox_constraints)
    return load_context(tmp_path, tag_map)


def test_context_is_deterministic_and_quoted(tmp_path):
    a = make_ctx(tmp_path, MANAGED_TAGS)
    b = load_context(tmp_path, dict(reversed(list(MANAGED_TAGS.items()))))
    assert a.context_text == b.context_text
    assert a.context_text.count("<untrusted_data") == 4  # 2 services x (constraints + 1 doc)
    assert a.constraints_for(VOL).criticality == "low"
    assert a.constraints_for("arn:aws:ec2:eu-west-1:1:volume/vol-untagged").criticality == "high"


def test_validate_sorts_managed_unmanaged_and_rejected(tmp_path):
    other = f"arn:aws:ec2:eu-west-1:{ACCT}:volume/vol-0hand"
    ctx = make_ctx(tmp_path, {**MANAGED_TAGS, other: {"Name": "hand-made"}})
    raws = [
        proposal(),                                                    # managed -> proposal
        proposal(arn=other),                                           # no iac tags -> unmanaged
        proposal(arn=f"arn:aws:ec2:eu-west-1:{ACCT}:volume/vol-ghost"),  # doesn't exist
        proposal(arn=f"arn:aws:iam::{ACCT}:role/optimizer/tf-apply"),  # protected
        {"resource_arn": VOL, "category": "cost"},                      # schema failure
        proposal(),                                                    # duplicate
        proposal(arn=f"arn:aws:ec2:eu-west-1:{ACCT}:volume/vol-0abd",
                 evidence=[{**proposal()["evidence"][0], "data_timestamp": "2027-01-01T00:00:00+00:00"}]),
    ]
    exists = lambda arn: "ghost" not in arn
    props, unmanaged, rejected = validate(raws, agent="cost", run_id="r1", ctx=ctx, exists=exists, now=NOW)

    assert [p.resource_arn for p in props] == [VOL]
    assert (props[0].service, props[0].iac_repo, props[0].iac_path, props[0].id) == (
        "sandbox", "aws-optimization-agent", "terraform/sandbox", "cost-r1-001")
    assert [u.resource_arn for u in unmanaged] == [other] and unmanaged[0].service == "_default"
    reasons = " | ".join(r.reason for r in rejected)
    for expected in ("not found", "protected (R1)", "schema", "duplicate", "future"):
        assert expected in reasons
    assert len(rejected) == 5


def test_validate_drops_do_not_touch(tmp_path):
    ctx = make_ctx(tmp_path, MANAGED_TAGS, do_not_touch=[VOL])
    props, _, rejected = validate([proposal()], agent="cost", run_id="r1", ctx=ctx, exists=lambda a: True, now=NOW)
    assert props == [] and "do_not_touch" in rejected[0].reason


def test_model_cannot_set_service_or_iac_path(tmp_path):
    ctx = make_ctx(tmp_path, MANAGED_TAGS)
    _, _, rejected = validate([proposal(service="payments", iac_path="stacks/x")], agent="cost",
                              run_id="r1", ctx=ctx, exists=lambda a: True, now=NOW)
    assert "schema" in rejected[0].reason  # extra fields are refused, not trusted


# ---- the whole M3 graph --------------------------------------------------------

def test_graph_end_to_end_writes_outputs(config, tmp_path, monkeypatch):
    ctx_dir = tmp_path / "context"
    write_service(ctx_dir, "_default", criticality="high")
    write_service(ctx_dir, "sandbox")
    config.paths.context_dir = str(ctx_dir)
    fake = ScriptedClient(script_happy())
    run_log = RunLog(tmp_path / "runs", "r1")
    rt = Runtime(config=config, llm=LLM(config, run_log=run_log, client=fake), run_log=run_log,
                 tagging=FakeTagging(), exists=lambda arn: True, mcp_servers={"cost": fake_tools_server()})
    config.agents = ["cost"]

    final = asyncio.run(build_graph(rt).ainvoke({"run_id": "r1"}))

    assert len(final["proposals"]) == 1 and final["agent_stop"] == "cost: submitted"
    out = tmp_path / "out" / "r1"
    assert json.loads((out / "proposals.json").read_text())[0]["iac_path"] == "terraform/sandbox"
    summary = (out / "summary.md").read_text()
    assert "-$0.88/mo" in summary and "Snapshot first" in summary
    kinds = [json.loads(line)["kind"] for line in run_log.path.read_text().splitlines()]
    assert {"context_loaded", "agent_finished", "proposal", "llm_call"} <= set(kinds)


def test_validate_drops_do_not_touch_by_tag(tmp_path):
    ctx = make_ctx(tmp_path, {VOL: {"service": "sandbox", "iac_repo": "r", "iac_stack": "s",
                                    "Name": "keep-me"}}, do_not_touch=["tag:Name=keep-me"])
    props, unmanaged, rejected = validate([proposal()], agent="cost", run_id="r1", ctx=ctx, exists=lambda a: True, now=NOW)
    assert not props and "tag:Name=keep-me" in rejected[0].reason
