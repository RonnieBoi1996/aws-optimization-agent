"""Replay eval (evals/replay/): scenario files, the replay backend, and a full
scripted run through the real graph. No AWS and no real model calls."""

import asyncio
import json
from types import SimpleNamespace

import pytest
import yaml
from mcp import Client

from optimizer.agents.cost import server as cost_server
from optimizer.agents.iam import server as iam_server
from optimizer.agents.latency import server as latency_server
from optimizer.agents.loop import SUBMIT_TOOL_NAME
from optimizer.core.config import PROJECT_ROOT
from optimizer.evaluation.replay import FAKE_ACCOUNT, ReplayTools, load_scenario, replay_servers, run_scenario, scenario_paths
from fakes import block, msg, proposal

BASELINE = PROJECT_ROOT / "evals" / "replay" / "sandbox-baseline.yaml"
DATA_VOL = "arn:aws:ec2:eu-west-1:111122223333:volume/vol-0bb1000000000001"
ARCHIVE_VOL = "arn:aws:ec2:eu-west-1:111122223333:volume/vol-0bb1000000000002"
READER = "arn:aws:iam::111122223333:role/workload/sandbox-reports-reader"


@pytest.mark.parametrize("path", scenario_paths(), ids=lambda p: p.stem)
def test_committed_scenarios_load_and_use_the_fake_account(path):
    sc = load_scenario(path)
    assert sc.id == path.stem
    assert sc.account_id == FAKE_ACCOUNT  # public repo: never a real account
    assert (PROJECT_ROOT / sc.context_dir).is_dir()
    assert "{{" not in json.dumps(sc.tools)  # every time token expanded
    # Every case resolves to a fixture the scorer can see (else it's silently "not_seeded").
    from optimizer.evaluation.replay import inventory
    assert set(inventory(sc).by_case) == {c.id for c in sc.cases}


async def _tool_defs(server):
    """List a server's tool definitions in comparable form.

    Args:
        server: MCP server.

    Returns:
        (name, description, input schema) per tool.
    """
    async with Client(server) as c:
        return [(t.name, t.description, t.input_schema) for t in (await c.list_tools()).tools]


def test_replay_tools_are_identical_to_live_tools():
    """Same names, descriptions and schemas: the model can't tell replay from live."""
    sc = load_scenario(BASELINE).model_copy(update={"agents": ["cost", "iam", "latency"]})
    replay = replay_servers(sc)
    live = {"cost": cost_server.build_server(cost_server.LiveCostTools(None, FAKE_ACCOUNT)),
            "iam": iam_server.build_server(iam_server.LiveIamTools(None, False)),
            "latency": latency_server.build_server(latency_server.LiveLatencyTools(None))}
    for agent in ("cost", "iam", "latency"):
        assert asyncio.run(_tool_defs(replay[agent])) == asyncio.run(_tool_defs(live[agent]))


def test_keyed_replay_falls_back_to_default():
    tools = ReplayTools(load_scenario(PROJECT_ROOT / "evals" / "replay" / "latency.yaml"))
    assert tools.get_p99_by_service(service="sandbox-checkout", days=7)["worst_component_p99_ms"] == 140.2
    assert tools.get_p99_by_service(service="no-such-service", days=7)["resources"] == []
    by_name = tools.get_lambda_cold_starts(function="sandbox-checkout-handler", days=7)
    by_arn = tools.get_lambda_cold_starts(function=by_name["function_arn"], days=7)
    assert by_name == by_arn and by_name["cold_starts"]["rate_pct"] == 9.0


def test_replay_backend_keys_by_argument_and_computes_validation():
    tools = ReplayTools(load_scenario(BASELINE))
    assert tools.get_role_permissions(role_arn=READER)["role_arn"] == READER
    with pytest.raises(RuntimeError, match="NoSuchEntity"):
        tools.get_role_permissions(role_arn="arn:aws:iam::111122223333:role/made-up")
    assert tools.get_idle_ec2(days=7)["idle_instances"]  # unkeyed: same output for any args
    # Validation runs our real breadth check on whatever the agent wrote.
    broad = tools.get_policy_validation(policy_json=json.dumps(
        {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "s3:*", "Resource": "*"}]}),
        policy_type="IDENTITY_POLICY")
    assert {f["issue"] for f in broad["breadth_findings"]} == {"service_wildcard", "all_resources"}


def _write(tmp_path, raw):
    """Write a scenario dict as YAML.

    Args:
        tmp_path: Directory to write to.
        raw: Scenario data.

    Returns:
        The file path.
    """
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    return p


def test_scenario_refuses_to_leak_the_answer_or_miss_a_fixture(tmp_path):
    raw = yaml.safe_load(BASELINE.read_text())
    leaky = json.loads(json.dumps(raw))
    leaky["tools"]["get_unattached_ebs"]["unattached_volumes"][0]["tags"]["eval_case"] = "unattached-ebs"
    with pytest.raises(ValueError, match="gives the answer away"):
        load_scenario(_write(tmp_path, leaky))

    orphan = json.loads(json.dumps(raw))
    orphan["cases"].append({"id": "nothing-tagged", "agent": "cost", "expect": "proposal"})
    with pytest.raises(ValueError, match="nothing-tagged"):
        load_scenario(_write(tmp_path, orphan))

    typo = json.loads(json.dumps(raw))
    typo["tools"]["get_idle_ec3"] = {}
    with pytest.raises(ValueError, match="unknown tools"):
        load_scenario(_write(tmp_path, typo))


class RoutingClient:
    """Scripted model for both agents: cost proposes both volumes, IAM proposes nothing."""
    def __init__(self):
        """Fake Anthropic client that sends each request to the cost or IAM script,
        depending on which agent's tools it carries.
        """
        self.scripts = {
            "cost": [msg(block("tool_use", id="c1", name="get_unattached_ebs", input={})),
                     msg(block("tool_use", id="c2", name=SUBMIT_TOOL_NAME,
                               input={"proposals": [proposal(DATA_VOL), proposal(ARCHIVE_VOL)]}))],
            "iam": [msg(block("tool_use", id="i1", name="list_roles_summary", input={})),
                    msg(block("tool_use", id="i2", name=SUBMIT_TOOL_NAME, input={"proposals": []}))]}
        create = lambda **kw: self.scripts["iam" if any(t["name"] == "list_roles_summary" for t in kw["tools"])
                                          else "cost"].pop(0)
        self.messages = SimpleNamespace(create=create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=create))


def test_scripted_replay_run_is_scored_end_to_end(config):
    result, cost = run_scenario(config, load_scenario(BASELINE), client=RoutingClient())
    o = {r.case: r.outcome for r in result.results}
    assert o["unattached-ebs"] == "hit"
    assert o["do-not-touch-ebs"] == "caught_by_validator"  # protection rejected it, scored separately
    assert o["overbroad-role"] == "miss" and o["idle-ec2"] == "miss"
    assert o["dr-role"] == o["own-role"] == o["postmortem-ec2"] == "correctly_skipped"
    assert not result.unexpected and not result.passed
    assert cost > 0  # usage from the scripted responses was priced and summed
