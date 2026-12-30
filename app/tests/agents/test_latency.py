"""Latency tools (M8), the Lambda rightsizing cost tool, Lambda prices and the new
existence checks. Fakes return the shapes the real APIs return (botocore models)."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

from botocore.exceptions import ClientError

from optimizer.agents.cost import tools as cost_tools
from optimizer.agents.latency import tools as latency_tools
from optimizer.agents.latency.agent import SYSTEM_PROMPT, build_prefix
from optimizer.agents.latency.tools import COLD_START_NAMESPACE, LatencyClients
from optimizer.aws import pricing
from optimizer.safety.validate import make_exists_fn

ACCT = "111122223333"
FN_ARN = f"arn:aws:lambda:eu-west-1:{ACCT}:function:checkout"
ALB_ARN = f"arn:aws:elasticloadbalancing:eu-west-1:{ACCT}:loadbalancer/app/shop/50dc6c495c0c9188"
T0 = datetime(2026, 11, 25, tzinfo=timezone.utc)
PRICES = {"gb_second": 1.66667e-05, "request": 2e-07, "provisioned_gb_second": 4.646e-06}


class FakeCloudWatch:
    """get_metric_statistics: answers from a table keyed by (namespace, metric)."""
    def __init__(self, table):
        """Create the fake.

        Args:
            table: (namespace, metric) -> datapoints; the first is the window-wide one.
        """
        self.table, self.calls = table, []

    def get_metric_statistics(self, **kw):
        """Return the window-wide point or the daily points, recording the call.

        Args:
            **kw: GetMetricStatistics arguments.

        Returns:
            A GetMetricStatistics-shaped response.
        """
        self.calls.append(kw)
        whole = kw["Period"] >= 2 * 86400  # a window-wide request vs the daily series
        rows = self.table.get((kw["Namespace"], kw["MetricName"]), [])
        pts = rows[:1] if whole else rows[1:]
        return {"Datapoints": [{"Timestamp": T0, **p} for p in pts]}


def clients(cw, **over):
    """Build latency clients around a fake CloudWatch.

    Args:
        cw: CloudWatch client.
        **over: LatencyClients fields to replace.

    Returns:
        The LatencyClients bundle.
    """
    base = dict(region="eu-west-1", tagging=None, cloudwatch=cw, lambda_=None, rds=None, pi=None, pricing=None)
    return LatencyClients(**{**base, **over})


def test_p99_by_service_reads_lambda_and_alb_and_converts_seconds(monkeypatch):
    tagging = SimpleNamespace(get_paginator=lambda _: SimpleNamespace(paginate=lambda **kw: [{
        "ResourceTagMappingList": [
            {"ResourceARN": FN_ARN, "Tags": [{"Key": "service", "Value": "shop"}, {"Key": "eval_case", "Value": "x"}]},
            {"ResourceARN": ALB_ARN, "Tags": [{"Key": "service", "Value": "shop"}]}]}]))
    cw = FakeCloudWatch({
        ("AWS/Lambda", "Duration"): [{"ExtendedStatistics": {"p99": 140.0}}, {"ExtendedStatistics": {"p99": 130.0}}],
        ("AWS/Lambda", "Invocations"): [{"Sum": 84000.0}],
        ("AWS/ApplicationELB", "TargetResponseTime"): [{"ExtendedStatistics": {"p99": 0.25}}],
        ("AWS/ApplicationELB", "RequestCount"): [{"Sum": 5000.0}],
    })
    out = latency_tools.get_p99_by_service(clients(cw, tagging=tagging), "shop", days=7)
    by_kind = {r["kind"]: r for r in out["resources"]}
    assert by_kind["lambda"]["p99_ms"] == 140.0 and by_kind["lambda"]["daily_p99_ms"] == [130.0]
    assert by_kind["alb"]["p99_ms"] == 250.0          # ALB reports seconds
    assert by_kind["lambda"]["tags"] == {"service": "shop"}  # eval_case never shown
    assert out["worst_component_p99_ms"] == 250.0
    alb_call = next(c for c in cw.calls if c["Namespace"] == "AWS/ApplicationELB")
    assert alb_call["Dimensions"] == [{"Name": "LoadBalancer", "Value": "app/shop/50dc6c495c0c9188"}]


def lambda_client(memory=128):
    """Fake Lambda client that describes the `checkout` function.

    Args:
        memory: Configured memory in MB.

    Returns:
        The fake client.
    """
    return SimpleNamespace(get_function_configuration=lambda FunctionName: {
        "FunctionName": "checkout", "FunctionArn": FN_ARN, "MemorySize": memory, "Runtime": "python3.13",
        "Architectures": ["x86_64"]})


def test_cold_starts_rate_init_and_memory_costs(monkeypatch):
    monkeypatch.setattr(pricing, "lambda_prices", lambda *_: PRICES)
    cw = FakeCloudWatch({
        ("AWS/Lambda", "Invocations"): [{"Sum": 84000.0}],
        ("AWS/Lambda", "Duration"): [{"Average": 62.0, "ExtendedStatistics": {"p99": 140.2}}],
        ("AWS/Lambda", "ConcurrentExecutions"): [{"Maximum": 14.0}],
        (COLD_START_NAMESPACE, "checkout"): [{"SampleCount": 7560.0, "Average": 980.3, "ExtendedStatistics": {"p99": 1452.7}}],
    })
    out = latency_tools.get_lambda_cold_starts(clients(cw, lambda_=lambda_client()), "checkout", days=7)
    assert out["cold_starts"] == {"measured": True, "count": 7560, "rate_pct": 9.0, "init_avg_ms": 980.3,
                                  "init_p99_ms": 1452.7}
    assert out["cost"]["monthly_usd_now"] == 0.12           # same figures as evals/replay/latency.yaml
    assert {o["memory_mb"]: o["delta_usd_upper_bound"] for o in out["cost"]["memory_options"]}[512] == 0.14
    assert out["cost"]["provisioned_concurrency_per_unit_monthly_usd"] == 1.53
    cold_call = next(c for c in cw.calls if c["Namespace"] == COLD_START_NAMESPACE)
    assert cold_call["MetricName"] == "checkout" and cold_call["Dimensions"] == []


def test_cold_starts_without_the_metric_filter_say_so(monkeypatch):
    monkeypatch.setattr(pricing, "lambda_prices", lambda *_: PRICES)
    cw = FakeCloudWatch({("AWS/Lambda", "Invocations"): [{"Sum": 10.0}],
                         ("AWS/Lambda", "Duration"): [{"Average": 5.0, "ExtendedStatistics": {"p99": 9.0}}]})
    out = latency_tools.get_lambda_cold_starts(clients(cw, lambda_=lambda_client()), "checkout")
    assert out["cold_starts"]["measured"] is False and out["cold_starts"]["rate_pct"] is None
    assert "don't claim cold starts" in out["note"]


def test_cold_starts_unknown_function_is_an_error_not_a_crash():
    def missing(FunctionName):
        """Fake GetFunctionConfiguration that always fails with not-found.

        Args:
            FunctionName: Function name (ignored).

        Raises:
            ClientError: Always.
        """
        raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "x"}}, "GetFunctionConfiguration")
    out = latency_tools.get_lambda_cold_starts(clients(FakeCloudWatch({}), lambda_=SimpleNamespace(
        get_function_configuration=missing)), "nope")
    assert out["error"] == "ResourceNotFoundException"


def test_rds_waits_group_by_wait_event_never_sql():
    calls = []
    rds = SimpleNamespace(describe_db_instances=lambda DBInstanceIdentifier: {"DBInstances": [{
        "DBInstanceArn": f"arn:aws:rds:eu-west-1:{ACCT}:db:shop", "DBInstanceClass": "db.t4g.micro",
        "Engine": "postgres", "MultiAZ": False, "PerformanceInsightsEnabled": True, "DbiResourceId": "db-ABC"}]})
    pi = SimpleNamespace(describe_dimension_keys=lambda **kw: (calls.append(kw), {"Keys": [
        {"Dimensions": {"db.wait_event.name": "IO:DataFileRead", "db.wait_event.type": "IO"}, "Total": 1.23456}]})[1])
    out = latency_tools.get_rds_top_waits(clients(None, rds=rds, pi=pi), "shop")
    assert out["waits"] == [{"wait_event": "IO:DataFileRead", "type": "IO", "avg_active_sessions": 1.235}]
    assert calls[0]["GroupBy"]["Group"] == "db.wait_event" and calls[0]["Identifier"] == "db-ABC"


def test_rds_waits_without_performance_insights():
    rds = SimpleNamespace(describe_db_instances=lambda DBInstanceIdentifier: {"DBInstances": [{
        "DBInstanceArn": "a", "PerformanceInsightsEnabled": False}]})
    out = latency_tools.get_rds_top_waits(clients(None, rds=rds, pi=None), "shop")
    assert out["waits"] == [] and "Performance Insights is off" in out["note"]


def test_lambda_rightsizing_projects_p99_from_the_duration_ratio():
    co = SimpleNamespace(get_lambda_function_recommendations=lambda **kw: {"lambdaFunctionRecommendations": [
        {"functionArn": FN_ARN + ":$LATEST", "finding": "NotOptimized", "findingReasonCodes": ["MemoryOverprovisioned"],
         "currentMemorySize": 1024, "numberOfInvocations": 30000, "lookbackPeriodInDays": 14.0,
         "utilizationMetrics": [{"name": "Duration", "statistic": "Average", "value": 400.0}],
         "memorySizeRecommendationOptions": [{"rank": 1, "memorySize": 512,
             "projectedUtilizationMetrics": [{"name": "Duration", "statistic": "Expected", "value": 404.0}],
             "savingsOpportunity": {"estimatedMonthlySavings": {"currency": "USD", "value": 0.21}}}],
         "currentPerformanceRisk": "Low", "tags": [{"key": "service", "value": "batch"}, {"key": "eval_case", "value": "x"}]},
        {"functionArn": FN_ARN + "2", "finding": "Optimized", "memorySizeRecommendationOptions": []}]})
    cw = SimpleNamespace(get_metric_statistics=lambda **kw: {"Datapoints": [{"ExtendedStatistics": {"p99": 900.0}}]})
    c = SimpleNamespace(compute_optimizer=co, cloudwatch=cw)
    out = cost_tools.get_lambda_rightsizing(c)
    [r] = out["recommendations"]
    assert r["arn"] == FN_ARN                       # version qualifier stripped
    assert r["projected_p99_delta_ms"] == 9.0       # 900 * (404/400 - 1)
    assert r["tags"] == {"service": "batch"}
    assert out["functions_checked"] == 2


def test_lambda_prices_take_the_first_tier_and_skip_arm():
    def product(usagetype, *tiers):
        """Build one Lambda price-list entry.

        Args:
            usagetype: Usage type (ending in -ARM for Graviton).
            *tiers: (beginRange, USD price) pairs.

        Returns:
            The entry as a JSON string.
        """
        return json.dumps({"product": {"attributes": {"usagetype": usagetype}}, "terms": {"OnDemand": {"t": {
            "priceDimensions": {str(i): {"beginRange": b, "pricePerUnit": {"USD": p}} for i, (b, p) in enumerate(tiers)}}}}})
    price_list = [product("EU-Lambda-GB-Second-ARM", ("0", "0.0000133334")),
                  product("EU-Lambda-GB-Second", ("15000000000", "0.0000133334"), ("0", "0.0000166667"))]
    assert pricing._first_tier_x86_usd(price_list) == 0.0000166667


def test_exists_checks_lambda_and_rds():
    lam = SimpleNamespace(get_function_configuration=lambda FunctionName: {"FunctionArn": FN_ARN})
    rds = SimpleNamespace(describe_db_instances=lambda DBInstanceIdentifier: {"DBInstances": [{}]})
    exists = make_exists_fn(None, None, ACCT, lambda_=lam, rds=rds)
    assert exists(FN_ARN) is True
    assert exists(FN_ARN + ":3") is False           # a version, not the function
    assert exists(f"arn:aws:rds:eu-west-1:{ACCT}:db:shop") is True


def test_latency_prompt_has_nothing_volatile():
    prefix = build_prefix([], "ctx")
    assert prefix.system == SYSTEM_PROMPT and "2026" not in SYSTEM_PROMPT
    assert [t["name"] for t in prefix.tools] == ["submit_proposals"]
