"""aws-insights latency server: the Latency agent's tools, over MCP (stdio).

    python -m optimizer.agents.latency.server

Like the cost and IAM servers: runs only as optimizer-agent-read, and its tool
list is fixed text, byte-identical on every run (prompt caching).
"""

from __future__ import annotations

import logging
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer

from optimizer.agents.latency import tools as latency_tools
from optimizer.agents.latency.tools import LatencyClients
from optimizer.aws.pricing import PRICING_REGION
from optimizer.aws.session import agent_session
from optimizer.core.config import load_config
from optimizer.observability.logs import setup_logging

log = logging.getLogger(__name__)


class LiveLatencyTools:
    """The real implementations (see cost_server.LiveCostTools for why it's a class)."""

    def __init__(self, clients: LatencyClients):
        """Bind the live latency tools to AWS clients.

        Args:
            clients: boto3 clients the latency tools read from.
        """
        self.clients = clients

    def get_p99_by_service(self, service: str, days: int) -> dict:
        """Get P99 latency for a service's Lambdas and load balancers.

        Args:
            service: Value of the `service` tag.
            days: Look-back window in days.

        Returns:
            The tool result dict from latency_tools.get_p99_by_service.
        """
        return latency_tools.get_p99_by_service(self.clients, service, days)

    def get_lambda_cold_starts(self, function: str, days: int) -> dict:
        """Get duration and cold-start stats for one Lambda.

        Args:
            function: Function name or ARN.
            days: Look-back window in days.

        Returns:
            The tool result dict from latency_tools.get_lambda_cold_starts.
        """
        return latency_tools.get_lambda_cold_starts(self.clients, function, days)

    def get_rds_top_waits(self, db_id: str, hours: int) -> dict:
        """Get the top wait events for an RDS instance.

        Args:
            db_id: RDS DB instance identifier.
            hours: Look-back window in hours.

        Returns:
            The tool result dict from latency_tools.get_rds_top_waits.
        """
        return latency_tools.get_rds_top_waits(self.clients, db_id, hours)


def build_server(tools: Any) -> MCPServer:
    """`tools`: LiveLatencyTools, or the replay backend. Called with keyword arguments.

    Args:
        tools: Backend object that implements the latency tool methods.

    Returns:
        The MCP server with every latency tool registered.
    """
    server = MCPServer("aws-insights-latency", instructions="Read-only latency summaries.")

    @server.tool(description=(
        "P99 latency over the last `days` days (default 7, max 14) for every Lambda function and "
        "Application Load Balancer tagged service=<service>: window P99, daily P99s, request count "
        "and IaC tags. Lambda Duration excludes cold-start init time."))
    def get_p99_by_service(service: str, days: int = 7) -> dict:
        """Tool wrapper: P99 latency by service.

        Args:
            service: Value of the `service` tag.
            days: Look-back window in days.

        Returns:
            The backend's result dict.
        """
        return tools.get_p99_by_service(service=service, days=days)

    @server.tool(description=(
        "One Lambda function (name or ARN): memory, invocations, average and P99 duration, cold "
        "starts (count, rate, init time; only if the function has the cold-start metric filter), "
        "and estimated monthly cost now and with more memory."))
    def get_lambda_cold_starts(function: str, days: int = 7) -> dict:
        """Tool wrapper: Lambda cold starts.

        Args:
            function: Function name or ARN.
            days: Look-back window in days.

        Returns:
            The backend's result dict.
        """
        return tools.get_lambda_cold_starts(function=function, days=days)

    @server.tool(description=(
        "One RDS instance: its class and engine, and the top Performance Insights wait events "
        "(average active sessions) over the last `hours` hours (default 24)."))
    def get_rds_top_waits(db_id: str, hours: int = 24) -> dict:
        """Tool wrapper: RDS top wait events.

        Args:
            db_id: RDS DB instance identifier.
            hours: Look-back window in hours.

        Returns:
            The backend's result dict.
        """
        return tools.get_rds_top_waits(db_id=db_id, hours=hours)

    return server


def clients_from_session(session, region: str) -> LatencyClients:
    """Create every boto3 client the latency tools need.

    Args:
        session: Boto3 session for the agent's read-only role.
        region: AWS region for regional clients.

    Returns:
        A LatencyClients bundle.
    """
    return LatencyClients(region=region, tagging=session.client("resourcegroupstaggingapi"),
                          cloudwatch=session.client("cloudwatch"), lambda_=session.client("lambda"),
                          rds=session.client("rds"), pi=session.client("pi"),
                          pricing=session.client("pricing", region_name=PRICING_REGION))


def main() -> int:
    """Run the latency MCP server over stdio.

    Returns:
        Process exit code (0).
    """
    setup_logging()
    config = load_config()
    session = agent_session(config.aws.region, config.aws.account_id)
    server = build_server(LiveLatencyTools(clients_from_session(session, config.aws.region)))
    log.info("aws-insights-latency ready")
    server.run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
