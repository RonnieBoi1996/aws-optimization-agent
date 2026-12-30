"""IAM agent (M6): breadth analysis, IAM tools on moto, protection, and both agents in the graph."""

import asyncio
import json
from types import SimpleNamespace

import boto3
import pytest
from mcp.server.mcpserver import MCPServer
from moto import mock_aws

from optimizer.agents.iam import tools as iam_tools
from optimizer.agents.iam.agent import SYSTEM_PROMPT, build_prefix, build_task
from optimizer.agents.iam.tools import IamClients, analyze_policy
from optimizer.agents.loop import SUBMIT_TOOL_NAME
from optimizer.core.llm import LLM, build_request
from optimizer.observability.logs import RunLog
from optimizer.agent_orchestration.graph import Runtime, build_graph
from optimizer.safety.protection import protection_reason
from fakes import FakeTagging, block, fake_tools_server, msg, proposal, script_happy, write_service

ACCT = "123456789012"
ROLE = f"arn:aws:iam::{ACCT}:role/workload/sandbox-reports-reader"


# ---- breadth analysis (pure) ------------------------------------------------------

def issues(doc):
    """Get the set of issue kinds analyze_policy finds in a policy.

    Args:
        doc: Policy document.

    Returns:
        The issue names.
    """
    return {f["issue"] for f in analyze_policy(doc)}


def test_breadth_findings():
    allow = lambda **st: {"Statement": [{"Effect": "Allow", **st}]}
    assert issues(allow(Action="*", Resource="*")) == {"all_actions"}
    assert issues(allow(Action=["s3:*"], Resource="*")) == {"service_wildcard", "all_resources"}
    assert issues(allow(Action=["s3:GetObject"], Resource="arn:aws:s3:::b/*")) == set()
    assert issues(allow(NotAction="iam:*", Resource="*")) == {"not_action"}
    assert "passrole_any" in issues(allow(Action="iam:PassRole", Resource="*"))
    # Deny statements narrow access; they're never "broad".
    assert issues({"Statement": [{"Effect": "Deny", "Action": "*", "Resource": "*"}]}) == set()
    # A single statement (not a list) is valid IAM JSON too.
    assert issues({"Statement": {"Effect": "Allow", "Action": "ec2:*", "Resource": "*"}}) >= {"service_wildcard"}


def test_aws_managed_identities_are_protected():
    assert protection_reason(f"arn:aws:iam::{ACCT}:role/aws-service-role/eks.amazonaws.com/AWSServiceRoleForAmazonEKS")
    assert protection_reason(f"arn:aws:iam::{ACCT}:role/aws-reserved/sso.amazonaws.com/eu-west-1/AWSReservedSSO_Admin_x")
    assert protection_reason(f"arn:aws:iam::{ACCT}:role/optimizer/tf-apply")
    assert protection_reason(ROLE) is None


# ---- IAM tools on moto --------------------------------------------------------------

def make_roles(iam):
    """Create test roles in moto: a workload role with s3:* plus roles the tools must skip.

    Args:
        iam: moto IAM client.
    """
    trust = json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                                "Principal": {"Service": "ec2.amazonaws.com"}}]})
    iam.create_role(RoleName="sandbox-reports-reader", Path="/workload/", AssumeRolePolicyDocument=trust,
                    Tags=[{"Key": "service", "Value": "sandbox-reports"}, {"Key": "eval_case", "Value": "overbroad-role"}])
    iam.put_role_policy(RoleName="sandbox-reports-reader", PolicyName="reports-access", PolicyDocument=json.dumps(
        {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "s3:*", "Resource": "*"}]}))
    iam.create_role(RoleName="AWSServiceRoleForX", Path="/aws-service-role/x.amazonaws.com/", AssumeRolePolicyDocument=trust)
    iam.create_role(RoleName="tf-apply", Path="/optimizer/", AssumeRolePolicyDocument=trust)


@mock_aws
def test_list_roles_and_permissions():
    iam = boto3.client("iam")
    make_roles(iam)
    c = IamClients(iam=iam, access_analyzer=None)
    roles = {r["name"]: r for r in iam_tools.list_roles_summary(c)["roles"]}
    assert set(roles) == {"sandbox-reports-reader", "tf-apply"}       # service-linked role skipped
    assert roles["tf-apply"]["protected"] and not roles["sandbox-reports-reader"]["protected"]
    assert roles["sandbox-reports-reader"]["tags"] == {"service": "sandbox-reports"}  # eval_case never shown
    assert roles["sandbox-reports-reader"]["trusted_principals"] == {"Service": ["ec2.amazonaws.com"]}

    perms = iam_tools.get_role_permissions(c, roles["sandbox-reports-reader"]["arn"])
    found = {f["issue"] for f in perms["inline_policies"]["reports-access"]["breadth_findings"]}
    assert found == {"service_wildcard", "all_resources"} and "data_timestamp" in perms

    tags = iam_tools.fetch_role_tags(iam)
    assert tags[roles["sandbox-reports-reader"]["arn"]]["eval_case"] == "overbroad-role"  # code sees all tags


def test_unused_permissions_is_off_unless_enabled():
    out = iam_tools.get_unused_permissions(IamClients(None, None), ROLE, enabled=False)
    assert out["enabled"] is False and "billed" in out["note"]


def test_unused_permissions_summarizes_findings():
    class FakeAA:
        def list_analyzers(self, type):
            """Return one active analyzer.

            Args:
                type: Analyzer type (ignored).

            Returns:
                A ListAnalyzers-shaped response.
            """
            return {"analyzers": [{"arn": "an", "status": "ACTIVE"}]}

        def list_findings_v2(self, analyzerArn, filter):
            """Return one finding, checking it was filtered to the role.

            Args:
                analyzerArn: Analyzer ARN (ignored).
                filter: Finding filter.

            Returns:
                A ListFindingsV2-shaped response.
            """
            assert filter["resource"] == {"eq": [ROLE]}
            return {"findings": [{"id": "f1"}]}

        def get_finding_v2(self, analyzerArn, id):
            """Return an unused s3:DeleteBucket permission.

            Args:
                analyzerArn: Analyzer ARN (ignored).
                id: Finding ID (ignored).

            Returns:
                A GetFindingV2-shaped response.
            """
            return {"findingDetails": [{"unusedPermissionDetails": {
                "serviceNamespace": "s3", "actions": [{"action": "s3:DeleteBucket"}]}}]}

    out = iam_tools.get_unused_permissions(IamClients(None, FakeAA()), ROLE, enabled=True)
    assert out["findings"] == [{"type": "unused_permission", "service": "s3", "service_last_accessed": None,
                                "unused_actions": ["s3:DeleteBucket"]}]


def test_policy_validation_combines_access_analyzer_and_breadth():
    class FakeAA:
        def validate_policy(self, policyDocument, policyType):
            """Return one Access Analyzer suggestion.

            Args:
                policyDocument: Policy JSON (ignored).
                policyType: Policy type (ignored).

            Returns:
                A ValidatePolicy-shaped response.
            """
            return {"findings": [{"findingType": "SUGGESTION", "issueCode": "EMPTY_ARRAY_RESOURCE",
                                  "findingDetails": "x"}]}

    doc = json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "s3:*", "Resource": "*"}]})
    out = iam_tools.get_policy_validation(IamClients(None, FakeAA()), doc)
    assert out["access_analyzer_findings"][0]["code"] == "EMPTY_ARRAY_RESOURCE"
    assert {f["issue"] for f in out["breadth_findings"]} == {"service_wildcard", "all_resources"}
    assert "error" in iam_tools.get_policy_validation(IamClients(None, FakeAA()), "{not json")


# ---- prompt caching ------------------------------------------------------------------

def test_iam_prefix_is_byte_identical_and_has_nothing_volatile(config):
    tools = [SimpleNamespace(name="list_roles_summary", description="d", input_schema={"type": "object", "properties": {}})]
    reqs = [build_request(config.models.smart, build_prefix(tools, "ctx"), build_task(f"run{i}", "eu-west-1"))
            for i in range(2)]
    assert json.dumps(reqs[0]["tools"]) == json.dumps(reqs[1]["tools"])
    assert json.dumps(reqs[0]["system"]) == json.dumps(reqs[1]["system"])
    assert "2026" not in SYSTEM_PROMPT and ACCT not in SYSTEM_PROMPT


# ---- both agents through the graph -------------------------------------------------

def fake_iam_server() -> MCPServer:
    """Build a small in-process IAM MCP server with canned results.

    Returns:
        The MCP server.
    """
    srv = MCPServer("fake-iam")

    @srv.tool(description="roles")
    def list_roles_summary() -> dict:
        """Fake tool: one role.

        Returns:
            A canned tool result.
        """
        return {"roles": [{"arn": ROLE}]}

    return srv


def iam_proposal():
    """Build a valid IAM proposal dict that narrows s3:*.

    Returns:
        The proposal dict.
    """
    p = proposal(arn=ROLE, category="security", change_kind="narrow_permissions", requires_snapshot=False,
                 change_summary="Replace s3:* on * with s3:GetObject and s3:ListBucket on the templates bucket",
                 estimated_impact={"monthly_cost_delta_usd": 0, "permissions_removed": ["s3:*"]})
    return p


class RoutingClient:
    """One fake Anthropic client for two agents running in parallel: picks the script by tool names."""
    def __init__(self):
        """Fake Anthropic client that sends each request to the cost or IAM script,
        depending on which agent's tools it carries.
        """
        self.scripts = {"cost": script_happy(), "iam": [
            msg(block("tool_use", id="i1", name="list_roles_summary", input={})),
            msg(block("tool_use", id="i2", name=SUBMIT_TOOL_NAME, input={"proposals": [iam_proposal()]}))]}
        create = lambda **kw: self.scripts["iam" if any(t["name"] == "list_roles_summary" for t in kw["tools"])
                                          else "cost"].pop(0)
        self.messages = SimpleNamespace(create=create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=create))


def test_graph_runs_cost_and_iam_in_parallel(config, tmp_path):
    ctx_dir = tmp_path / "context"
    write_service(ctx_dir, "_default", criticality="high")
    write_service(ctx_dir, "sandbox")
    write_service(ctx_dir, "sandbox-reports")
    config.paths.context_dir = str(ctx_dir)
    config.agents = ["cost", "iam"]  # this test provides tools for these two only

    class Iam:  # role tags come from IAM, not the tagging API
        def get_paginator(self, name):
            """Fake IAM paginator with one workload role.

            Args:
                name: Operation name (ignored).

            Returns:
                An object with a `paginate` method.
            """
            return SimpleNamespace(paginate=lambda: [{"Roles": [{"Path": "/workload/", "RoleName": "r", "Arn": ROLE}]}])

        def list_role_tags(self, RoleName):
            """Return the role's service and IaC tags.

            Args:
                RoleName: Role name (ignored).

            Returns:
                A ListRoleTags-shaped response.
            """
            return {"Tags": [{"Key": "service", "Value": "sandbox-reports"}, {"Key": "iac_repo", "Value": "aws-optimization-agent"},
                             {"Key": "iac_stack", "Value": "terraform/sandbox"}]}

    run_log = RunLog(tmp_path / "runs", "r1")
    rt = Runtime(config=config, llm=LLM(config, run_log=run_log, client=RoutingClient()), run_log=run_log,
                 tagging=FakeTagging(), exists=lambda arn: True, iam=Iam(),
                 mcp_servers={"cost": fake_tools_server(), "iam": fake_iam_server()})
    final = asyncio.run(build_graph(rt).ainvoke({"run_id": "r1"}))

    by_agent = {p["agent"]: p for p in final["proposals"]}
    assert set(by_agent) == {"cost", "iam"}
    assert by_agent["iam"]["service"] == "sandbox-reports" and by_agent["iam"]["iac_path"] == "terraform/sandbox"
    assert final["agent_stop"] == "cost: submitted, iam: submitted"
    assert set(rt.llm.usage.as_dict()) == {"cost", "iam"}  # usage is tracked per agent
