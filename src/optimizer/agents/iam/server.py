"""aws-insights IAM server: the IAM agent's tools, over MCP (stdio).

    python -m optimizer.agents.iam.server

Separate from the cost server on purpose: each agent sees only its own tools
(section 5), and each tool list stays fixed and byte-identical for caching.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer

from optimizer.agents.iam import tools as iam_tools
from optimizer.agents.iam.tools import IamClients
from optimizer.aws.session import agent_session
from optimizer.core.config import load_config
from optimizer.observability.logs import setup_logging

log = logging.getLogger(__name__)


class LiveIamTools:
    """The real implementations (see cost_server.LiveCostTools for why it's a class)."""

    def __init__(self, clients: IamClients, unused_access_enabled: bool):
        self.clients, self.unused_access_enabled = clients, unused_access_enabled

    def list_roles_summary(self) -> dict:
        return iam_tools.list_roles_summary(self.clients)

    def get_role_permissions(self, role_arn: str) -> dict:
        return iam_tools.get_role_permissions(self.clients, role_arn)

    def get_policy_validation(self, policy_json: str, policy_type: str) -> dict:
        return iam_tools.get_policy_validation(self.clients, policy_json, policy_type)

    def get_unused_permissions(self, role_arn: str) -> dict:
        return iam_tools.get_unused_permissions(self.clients, role_arn, self.unused_access_enabled)


def build_server(tools: Any) -> MCPServer:
    """`tools`: LiveIamTools, or the replay backend. Called with keyword arguments."""
    server = MCPServer("aws-insights-iam", instructions="Read-only IAM summaries.")

    @server.tool(description=(
        "Every IAM role except AWS service-linked and SSO roles: path, when it was last used, "
        "attached and inline policy names, admin-like AWS policies, permissions boundary, "
        "who may assume it, and its IaC tags."))
    def list_roles_summary() -> dict:
        return tools.list_roles_summary()

    @server.tool(description=(
        "One role's full permissions: inline and customer-managed policy documents with "
        "deterministic breadth findings (wildcard actions/resources, NotAction, PassRole on "
        "any role), AWS-managed policy names, trust policy principals and last use."))
    def get_role_permissions(role_arn: str) -> dict:
        return tools.get_role_permissions(role_arn=role_arn)

    @server.tool(description=(
        "Validate a policy document (JSON string) with IAM Access Analyzer and the same "
        "breadth check. Use it on any narrower policy you plan to propose. policy_type: "
        "IDENTITY_POLICY (default) or RESOURCE_POLICY."))
    def get_policy_validation(policy_json: str, policy_type: str = "IDENTITY_POLICY") -> dict:
        return tools.get_policy_validation(policy_json=policy_json, policy_type=policy_type)

    @server.tool(description=(
        "Access Analyzer unused-access findings for one role: services and actions it has not "
        "used. Only available if enabled in config (billed per role); otherwise says so."))
    def get_unused_permissions(role_arn: str) -> dict:
        return tools.get_unused_permissions(role_arn=role_arn)

    return server


def main() -> int:
    setup_logging()
    config = load_config()
    session = agent_session(config.aws.region, config.aws.account_id)
    clients = IamClients(iam=session.client("iam"), access_analyzer=session.client("accessanalyzer"))
    server = build_server(LiveIamTools(clients, config.features.access_analyzer_unused_access))
    log.info("aws-insights-iam ready")
    server.run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
