"""Latency tools for the Latency agent (M8). Read-only, pre-aggregated, small JSON.

What each tool measures, and from where:
- get_p99_by_service: P99 per resource tagged service=<name> (CloudWatch percentiles):
  Lambda Duration and ALB TargetResponseTime. Percentiles can't be added up, so the
  service figure is the worst component's, not a true end-to-end P99.
- get_lambda_cold_starts: how often a function starts cold and how long init takes,
  plus what more memory would cost. Lambda has no built-in cold-start metric, and the
  usual source (Logs Insights) reads log contents, which the agent role is denied on
  purpose (data-plane reads). So cold starts are measured by a CloudWatch Logs metric
  filter that the workload's own Terraform adds to its log group (see
  terraform/sandbox/latency.tf). The agent only ever reads the resulting metric.
- get_rds_top_waits: Performance Insights DB load grouped by wait event. Never grouped
  by SQL statement: statement text can contain customer data.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError

from optimizer.agents.cost.tools import IAC_TAG_KEYS, MAX_ITEMS, _envelope, _now
from optimizer.aws import pricing

# Where the cold-start metric filter writes (one metric per function, named after it).
COLD_START_NAMESPACE = "Optimizer/LambdaColdStarts"
DAYS_PER_MONTH = 30.4
SECONDS_PER_MONTH = pricing.HOURS_PER_MONTH * 3600
MEMORY_STEPS_MB = (256, 512, 1024, 1769, 2048)  # 1769 MB = one full vCPU


@dataclass
class LatencyClients:
    region: str
    tagging: Any
    cloudwatch: Any
    lambda_: Any
    rds: Any
    pi: Any
    pricing: Any


def _stats(c: LatencyClients, namespace: str, metric: str, dims: dict[str, str], start: datetime, end: datetime,
           period: int, statistics: tuple[str, ...] = (), percentiles: tuple[str, ...] = ()) -> list[dict]:
    """Fetch CloudWatch statistics for one metric.

    Args:
        c: Latency clients.
        namespace: Metric namespace.
        metric: Metric name.
        dims: Dimension name -> value.
        start: Window start.
        end: Window end.
        period: Datapoint period in seconds.
        statistics: Standard statistics to request, e.g. ("Sum",).
        percentiles: Extended statistics to request, e.g. ("p99",).

    Returns:
        The datapoints sorted by timestamp.
    """
    kw: dict[str, Any] = {}
    if statistics:
        kw["Statistics"] = list(statistics)
    if percentiles:
        kw["ExtendedStatistics"] = list(percentiles)
    resp = c.cloudwatch.get_metric_statistics(
        Namespace=namespace, MetricName=metric, StartTime=start, EndTime=end, Period=period,
        Dimensions=[{"Name": k, "Value": v} for k, v in dims.items()], **kw)
    return sorted(resp.get("Datapoints", []), key=lambda d: d["Timestamp"])


def _one(points: list[dict], key: str) -> float | None:
    """A single window-wide value (period = the whole window gives one datapoint).

    Args:
        points: CloudWatch datapoints.
        key: Statistic name, e.g. Sum or p99.

    Returns:
        The first non-null value, or None.
    """
    for p in points:
        v = p.get("ExtendedStatistics", {}).get(key, p.get(key))
        if v is not None:
            return float(v)
    return None


def _r(v: float | None, n: int = 1) -> float | None:
    """Round a number, keeping None.

    Args:
        v: The value, or None.
        n: Decimal places.

    Returns:
        The rounded value, or None.
    """
    return None if v is None else round(v, n)


def _window(days: int) -> tuple[datetime, datetime, int]:
    """Build a look-back window ending now.

    Args:
        days: Requested days (clamped to 1-14).

    Returns:
        A tuple of (start, end, clamped days).
    """
    days = max(1, min(days, 14))
    end = _now()
    return end - timedelta(days=days), end, days


# --------------------------------------------------------------------------- #
# get_p99_by_service
# --------------------------------------------------------------------------- #

def _alb_dimension(arn: str) -> str | None:
    # arn:aws:elasticloadbalancing:<region>:<acct>:loadbalancer/app/<name>/<id> -> app/<name>/<id>
    """Turn an ALB ARN into its CloudWatch LoadBalancer dimension.

    Args:
        arn: The load balancer ARN.

    Returns:
        The `app/<name>/<id>` dimension, or None if the ARN is not an ALB.
    """
    m = re.search(r":loadbalancer/(app/[^/]+/[^/]+)$", arn)
    return m.group(1) if m else None


def get_p99_by_service(c: LatencyClients, service: str, days: int = 7) -> dict:
    """Get P99 latency for every Lambda and ALB tagged with a service.

    Args:
        c: Latency clients.
        service: Value of the `service` tag.
        days: Look-back window in days.

    Returns:
        An envelope dict with per-resource window and daily P99s.
    """
    start, end, days = _window(days)
    resources = []
    for page in c.tagging.get_paginator("get_resources").paginate(
            TagFilters=[{"Key": "service", "Values": [service]}],
            ResourceTypeFilters=["lambda:function", "elasticloadbalancing:loadbalancer"]):
        resources += page.get("ResourceTagMappingList", [])

    out = []
    whole = days * 86400  # one datapoint for the whole window = a true window P99
    for r in resources[:MAX_ITEMS]:
        arn = r["ResourceARN"]
        tags = {t["Key"]: t["Value"] for t in r.get("Tags", [])}
        if ":function:" in arn:
            dims, ns, metric, scale, kind = {"FunctionName": arn.split(":function:")[1]}, "AWS/Lambda", "Duration", 1.0, "lambda"
            count_metric, count_stat = "Invocations", "Sum"
        elif alb := _alb_dimension(arn):
            dims, ns, metric, scale, kind = {"LoadBalancer": alb}, "AWS/ApplicationELB", "TargetResponseTime", 1000.0, "alb"
            count_metric, count_stat = "RequestCount", "Sum"
        else:
            continue  # network load balancers etc. have no latency metric to read
        p99 = _one(_stats(c, ns, metric, dims, start, end, whole, percentiles=("p99",)), "p99")
        daily = _stats(c, ns, metric, dims, start, end, 86400, percentiles=("p99",))
        count = _one(_stats(c, ns, count_metric, dims, start, end, whole, statistics=(count_stat,)), count_stat)
        out.append({
            "arn": arn, "kind": kind, "tags": {k: tags[k] for k in IAC_TAG_KEYS if k in tags},
            "p99_ms": _r(p99 * scale if p99 is not None else None),
            "daily_p99_ms": [_r(d["ExtendedStatistics"]["p99"] * scale) for d in daily if "p99" in d.get("ExtendedStatistics", {})],
            "requests": int(count) if count is not None else 0,
        })
    measured = [x["p99_ms"] for x in out if x["p99_ms"] is not None]
    return _envelope(start, end, service=service, resources=out,
                     worst_component_p99_ms=max(measured) if measured else None,
                     note=("Lambda Duration excludes cold-start init time (see get_lambda_cold_starts): "
                           "a cold invocation takes Duration + init. P99s can't be added, so "
                           "worst_component_p99_ms is not an end-to-end figure."
                           + ("" if out else " No Lambda functions or ALBs are tagged with this service.")))


# --------------------------------------------------------------------------- #
# get_lambda_cold_starts
# --------------------------------------------------------------------------- #

def _monthly_compute_usd(invocations_per_month: float, avg_duration_ms: float, memory_mb: int,
                         prices: dict[str, float | None]) -> float | None:
    """Estimate a Lambda function's monthly compute cost.

    Args:
        invocations_per_month: Monthly invocation count.
        avg_duration_ms: Average duration in milliseconds.
        memory_mb: Configured memory in MB.
        prices: Lambda prices with `gb_second` and `request` keys.

    Returns:
        The monthly cost in USD, or None if a price is missing.
    """
    if prices.get("gb_second") is None or prices.get("request") is None:
        return None
    gb_seconds = invocations_per_month * (avg_duration_ms / 1000) * (memory_mb / 1024)
    return gb_seconds * prices["gb_second"] + invocations_per_month * prices["request"]


def get_lambda_cold_starts(c: LatencyClients, function: str, days: int = 7) -> dict:
    """Get duration, cold-start and cost stats for one Lambda function.

    Args:
        c: Latency clients.
        function: Function name or ARN.
        days: Look-back window in days.

    Returns:
        An envelope dict with the function's stats, or an error.
    """
    start, end, days = _window(days)
    try:
        cfg = c.lambda_.get_function_configuration(FunctionName=function)
    except ClientError as e:
        return _envelope(start, end, error=e.response["Error"]["Code"], function=function)
    name, memory = cfg["FunctionName"], int(cfg["MemorySize"])
    whole, dims = days * 86400, {"FunctionName": name}

    invocations = _one(_stats(c, "AWS/Lambda", "Invocations", dims, start, end, whole, statistics=("Sum",)), "Sum") or 0
    dur = _stats(c, "AWS/Lambda", "Duration", dims, start, end, whole, statistics=("Average",), percentiles=("p99",))
    peak_conc = _one(_stats(c, "AWS/Lambda", "ConcurrentExecutions", dims, start, end, whole, statistics=("Maximum",)), "Maximum")
    cold = _stats(c, COLD_START_NAMESPACE, name, {}, start, end, whole, statistics=("SampleCount", "Average"),
                  percentiles=("p99",))
    cold_count = _one(cold, "SampleCount")

    avg_ms, p99_ms = _one(dur, "Average"), _one(dur, "p99")
    per_month = invocations * DAYS_PER_MONTH / days
    prices = pricing.lambda_prices(c.pricing, c.region)
    now_usd = _monthly_compute_usd(per_month, avg_ms or 0, memory, prices) if avg_ms is not None else None

    # More memory = more CPU, so init and duration usually drop. Costs are shown at the
    # CURRENT duration: an upper bound (a faster function costs less per call).
    options = []
    for mb in (m for m in MEMORY_STEPS_MB if m > memory):
        usd = _monthly_compute_usd(per_month, avg_ms or 0, mb, prices) if avg_ms is not None else None
        options.append({"memory_mb": mb, "monthly_usd_at_current_duration": _r(usd, 2),
                        "delta_usd_upper_bound": _r(usd - now_usd, 2) if usd is not None and now_usd is not None else None})
    pc_unit = prices.get("provisioned_gb_second")

    return _envelope(
        start, end, function=name, function_arn=cfg["FunctionArn"], runtime=cfg.get("Runtime"),
        memory_mb=memory, architectures=cfg.get("Architectures", []),
        invocations=int(invocations), peak_concurrency=_r(peak_conc, 0),
        duration_avg_ms=_r(avg_ms), duration_p99_ms=_r(p99_ms),
        cold_starts={
            "measured": cold_count is not None,
            "count": int(cold_count) if cold_count is not None else None,
            "rate_pct": _r(100 * cold_count / invocations) if cold_count is not None and invocations else None,
            "init_avg_ms": _r(_one(cold, "Average")), "init_p99_ms": _r(_one(cold, "p99")),
        },
        cost={
            "monthly_usd_now": _r(now_usd, 2),
            "memory_options": options,
            "provisioned_concurrency_per_unit_monthly_usd": _r(pc_unit * (memory / 1024) * SECONDS_PER_MONTH, 2)
            if pc_unit is not None else None,
        },
        note=("Cold starts come from a log metric filter (namespace " + COLD_START_NAMESPACE + "). "
              + ("" if cold_count is not None else
                 "No cold-start metric for this function: its log group has no filter, or no cold start "
                 "happened in the window. Without it, don't claim cold starts are the cause. ")
              + "When more than 1% of calls are cold, P99 latency includes init time. Provisioned "
                "concurrency needs a new Terraform resource, which this system can't add yet; "
                "propose memory changes."))


# --------------------------------------------------------------------------- #
# get_rds_top_waits
# --------------------------------------------------------------------------- #

def get_rds_top_waits(c: LatencyClients, db_id: str, hours: int = 24) -> dict:
    """Get the top Performance Insights wait events for an RDS instance.

    Args:
        c: Latency clients.
        db_id: RDS DB instance identifier.
        hours: Look-back window in hours (clamped to 1-168).

    Returns:
        An envelope dict with the top waits, or an error/note.
    """
    hours = max(1, min(hours, 24 * 7))
    end = _now()
    start = end - timedelta(hours=hours)
    try:
        dbs = c.rds.describe_db_instances(DBInstanceIdentifier=db_id)["DBInstances"]
    except ClientError as e:
        return _envelope(start, end, error=e.response["Error"]["Code"], db_id=db_id)
    db = dbs[0]
    base = {"db_id": db_id, "db_arn": db.get("DBInstanceArn"), "instance_class": db.get("DBInstanceClass"),
            "engine": db.get("Engine"), "multi_az": db.get("MultiAZ")}
    if not db.get("PerformanceInsightsEnabled"):
        return _envelope(start, end, **base, waits=[],
                         note="Performance Insights is off for this instance, so wait events aren't available.")
    resp = c.pi.describe_dimension_keys(
        ServiceType="RDS", Identifier=db["DbiResourceId"], StartTime=start, EndTime=end,
        Metric="db.load.avg", GroupBy={"Group": "db.wait_event", "Limit": 10})
    waits = [{"wait_event": k.get("Dimensions", {}).get("db.wait_event.name"),
              "type": k.get("Dimensions", {}).get("db.wait_event.type"),
              "avg_active_sessions": _r(k.get("Total"), 3)} for k in resp.get("Keys", [])]
    return _envelope(start, end, **base, waits=waits,
                     note="avg_active_sessions = average sessions waiting on that event (db.load.avg). "
                          "Compare the total with the instance's vCPUs: above it, the DB is saturated.")
