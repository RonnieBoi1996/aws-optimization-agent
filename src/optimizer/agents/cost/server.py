"""aws-insights cost server: the Cost agent's tools, over MCP (stdio).

Started by the Cost agent node as a subprocess:
    python -m optimizer.agents.cost.server

On startup it checks it is running as optimizer-agent-read and exits otherwise.
Tool names, order and descriptions are fixed text, so the tool list is
byte-identical on every run (prompt caching, section 8).
"""

from __future__ import annotations

import logging
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer

from optimizer.agents.cost import tools as cost_tools
from optimizer.agents.cost.tools import Clients
from optimizer.aws.pricing import PRICING_REGION
from optimizer.aws.session import agent_session
from optimizer.core.config import load_config
from optimizer.observability.logs import setup_logging

log = logging.getLogger(__name__)


class LiveCostTools:
    """The real implementations: read-only AWS calls. The replay eval swaps in a
    backend that returns recorded outputs (optimizer.evaluation.replay), behind the same
    build_server, so the tool list the model sees is identical in both."""

    def __init__(self, clients: Clients, account_id: str):
        self.clients, self.account_id = clients, account_id

    def get_idle_ec2(self, days: int) -> dict:
        return cost_tools.get_idle_ec2(self.clients, days)

    def get_unattached_ebs(self) -> dict:
        return cost_tools.get_unattached_ebs(self.clients, self.account_id)

    def get_rightsizing_recommendations(self) -> dict:
        return cost_tools.get_rightsizing_recommendations(self.clients)

    def get_lambda_rightsizing(self) -> dict:
        return cost_tools.get_lambda_rightsizing(self.clients)

    def get_storage_class_candidates(self, bucket: str | None) -> dict:
        return cost_tools.get_storage_class_candidates(self.clients, bucket)

    def get_cost_by_service(self, days: int) -> dict:
        return cost_tools.get_cost_by_service(self.clients, days)


def build_server(tools: Any) -> MCPServer:
    """`tools`: LiveCostTools, or the replay backend. Called with keyword arguments."""
    server = MCPServer("aws-insights-cost", instructions="Read-only AWS cost summaries.")

    @server.tool(description=(
        "Running EC2 instances that look idle over the last `days` days (default 14): "
        "average CPU below 5%, peak hourly CPU below 20% and network below 5 MB/day. "
        "Returns metrics, IaC tags and an estimated on-demand monthly cost per instance."))
    def get_idle_ec2(days: int = 14) -> dict:
        return tools.get_idle_ec2(days=days)

    @server.tool(description=(
        "EBS volumes not attached to any instance (status 'available'), with size, type, "
        "age, IaC tags and estimated monthly storage cost."))
    def get_unattached_ebs() -> dict:
        return tools.get_unattached_ebs()

    @server.tool(description=(
        "AWS Compute Optimizer EC2 rightsizing recommendations for over- or under-provisioned "
        "instances: current and recommended type, performance risk, estimated monthly savings "
        "and peak utilization."))
    def get_rightsizing_recommendations() -> dict:
        return tools.get_rightsizing_recommendations()

    @server.tool(description=(
        "AWS Compute Optimizer Lambda memory recommendations for over-provisioned functions: current "
        "and recommended memory, estimated monthly savings, current P99 duration and the projected "
        "P99 increase (lower memory = slower)."))
    def get_lambda_rightsizing() -> dict:
        return tools.get_lambda_rightsizing()

    @server.tool(description=(
        "S3 buckets with at least 1 GB in STANDARD storage and no storage-class transition "
        "rule. Pass `bucket` to check one bucket, or omit it to check all buckets. Object "
        "contents and access patterns are not visible."))
    def get_storage_class_candidates(bucket: str | None = None) -> dict:
        return tools.get_storage_class_candidates(bucket=bucket)

    @server.tool(description=(
        "Unblended cost per AWS service over the last `days` days (default 30), from Cost "
        "Explorer. Cached for 6 hours because every Cost Explorer request is billed."))
    def get_cost_by_service(days: int = 30) -> dict:
        return tools.get_cost_by_service(days=days)

    return server


def clients_from_session(session, region: str) -> Clients:
    return Clients(
        region=region,
        ec2=session.client("ec2"),
        cloudwatch=session.client("cloudwatch"),
        s3=session.client("s3"),
        cost_explorer=session.client("ce", region_name="us-east-1"),
        compute_optimizer=session.client("compute-optimizer"),
        pricing=session.client("pricing", region_name=PRICING_REGION),
        cloudwatch_for_region=lambda r: session.client("cloudwatch", region_name=r),
    )


def main() -> int:
    setup_logging()  # stderr only: stdout carries the MCP protocol
    config = load_config()
    session = agent_session(config.aws.region, config.aws.account_id)  # exits if not agent role
    server = build_server(LiveCostTools(clients_from_session(session, config.aws.region), config.aws.account_id))
    log.info("aws-insights-cost ready")
    server.run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
