"""`optimizer audit-writes`: did optimizer-agent-read make any write call? Must be 0.

The second half of section 2.5. The EventBridge rule (terraform/infra/detection.tf) alerts in
real time; this script checks the record afterwards, e.g. before trusting a week
of scheduled runs, and feeds metric 6 of `optimizer report`.

It asks CloudTrail (LookupEvents, the last 90 days of management events) for
every event marked readOnly=false and keeps those made by the agent role. Two kinds:
- a write that SUCCEEDED: must be 0. Fails the check (exit 1). Treat as an incident.
- a write that was DENIED: the safety layers worked, but something tried. Printed as
  a warning to look into. (The 4 denied calls on 2026-11-25 at 11:10 UTC were the M1
  boundary test; use --since to leave known tests out.)

Run it as view-only, never as the agent (which can't read CloudTrail anyway):
    AWS_PROFILE=view-only uv run optimizer audit-writes --days 7

Regions: CloudTrail records each call in the region it was made in, and global
services (IAM, STS) in us-east-1, so both are checked.

Limit: LookupEvents only returns MANAGEMENT events. S3 object writes (data events) by
the agent or view-only are logged by the trail too (terraform/infra/cloudtrail.tf) and DO trigger
the real-time alert email, but they don't show up here. They're in the trail's log
files in the cloudtrail-<account>-<region> bucket.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

AGENT_ROLE = "optimizer-agent-read"


def agent_write_events(cloudtrail: Any, days: int, role_name: str = AGENT_ROLE,
                       now: datetime | None = None, since: datetime | None = None) -> list[dict]:
    """List write (non-read-only) CloudTrail events made by the agent role.

    Args:
        cloudtrail: CloudTrail client for one region.
        days: Look-back window in days (clamped to 1-90).
        role_name: The agent role's name.
        now: Current time, injectable for tests.
        since: Don't look earlier than this.

    Returns:
        One dict per event: time, region, event, error and session.
    """
    end = now or datetime.now(timezone.utc)
    start = end - timedelta(days=max(1, min(days, 90)))
    if since is not None:
        start = max(start, since)
    found = []
    pages = cloudtrail.get_paginator("lookup_events").paginate(
        LookupAttributes=[{"AttributeKey": "ReadOnly", "AttributeValue": "false"}], StartTime=start, EndTime=end)
    for page in pages:
        for e in page.get("Events", []):
            ct = json.loads(e.get("CloudTrailEvent") or "{}")
            issuer = (ct.get("userIdentity", {}).get("sessionContext", {}).get("sessionIssuer", {}) or {}).get("arn", "")
            if issuer.endswith(f":role/optimizer/{role_name}"):
                found.append({"time": str(ct.get("eventTime")), "region": ct.get("awsRegion"),
                              "event": f"{ct.get('eventSource', '?').split('.')[0]}:{ct.get('eventName')}",
                              "error": ct.get("errorCode"), "session": issuer})
    return found


def audit(client_for_region: Callable[[str], Any], regions: list[str], days: int,
          since: datetime | None = None) -> list[dict]:
    """Collect the agent's write events across regions.

    Args:
        client_for_region: Returns a CloudTrail client for a region.
        regions: Regions to check (duplicates ignored).
        days: Look-back window in days.
        since: Don't look earlier than this.

    Returns:
        The events, sorted by time.
    """
    events = []
    for region in dict.fromkeys(regions):
        events += agent_write_events(client_for_region(region), days, since=since)
    return sorted(events, key=lambda e: e["time"])


def split(events: list[dict]) -> tuple[list[dict], list[dict]]:
    """(succeeded, denied).

    Args:
        events: Write events.

    Returns:
        A tuple of (succeeded events, denied events).
    """
    return [e for e in events if not e["error"]], [e for e in events if e["error"]]


def run_audit(days: int, since: datetime | None = None) -> int:
    """Handle `optimizer audit-writes`: print the agent role's write calls.

    Args:
        days: Look-back window in days.
        since: Don't look earlier than this.

    Returns:
        Exit code: 1 if any write succeeded, else 0.
    """
    import boto3

    from optimizer.core.config import load_config
    config = load_config()
    session = boto3.Session()
    who = session.client("sts").get_caller_identity()["Arn"]
    if f"/{AGENT_ROLE}/" in who:
        raise RuntimeError("run this as view-only (AWS_PROFILE=view-only), not as the agent role")
    regions = list(dict.fromkeys([config.aws.region, "us-east-1"]))
    succeeded, denied = split(audit(lambda r: session.client("cloudtrail", region_name=r), regions, days, since))
    window = f"the last {days} days" + (f" (since {since.isoformat()})" if since else "")
    print(f"Write calls by {AGENT_ROLE} in {window}, {', '.join(regions)}:")
    print(f"  succeeded: {len(succeeded)}   (must be 0)")
    print(f"  denied:    {len(denied)}")
    for e in succeeded + denied:
        print(f"  {e['time']}  {e['region']}  {e['event']}" + (f"  (denied: {e['error']})" if e["error"] else "  SUCCEEDED"))
    if succeeded:
        print("A write by the agent role went through. Treat it as an incident: check the alert "
              "e-mails, the role's policies (terraform/infra/iam_roles.tf) and who changed them.")
    elif denied:
        print("Nothing went through, but something tried: find out what made these calls.")
    try:  # the Safety panel on the dashboard (only if monitoring is running)
        from optimizer.observability.monitoring import ENV_FILE, record_write_audit
        if ENV_FILE.exists():
            record_write_audit(days, len(succeeded), len(denied))
    except Exception:  # monitoring is optional
        pass
    return 1 if succeeded else 0
