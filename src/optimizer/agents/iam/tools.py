"""IAM tools: short summaries of roles and their permissions (section 5).

Free by default. The only billed source, Access Analyzer unused-access findings
(per role analyzed per month), is behind config `features.access_analyzer_unused_access`
and also needs an unused-access analyzer to exist (created by you, not the agent).

Why our own breadth analysis: Access Analyzer's ValidatePolicy checks grammar and a
few risky patterns, but `s3:*` on `*` passes it with no findings (tested 2026-12-01).
`analyze_policy` flags wildcards deterministically, so "over-broad" is a fact from
code, not the model's impression.

Skipped on purpose: service-linked roles (/aws-service-role/, managed by AWS) and
SSO roles (/aws-reserved/, managed by IAM Identity Center). Nobody can or should
change those through Terraform.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from botocore.exceptions import ClientError

from optimizer.agents.cost.tools import IAC_TAG_KEYS, MAX_ITEMS, _envelope, _now
from optimizer.safety.protection import protection_reason

SKIP_PATHS = ("/aws-service-role/", "/aws-reserved/")
LAST_USED_TRACKING_DAYS = 400  # IAM tracks RoleLastUsed for 400 days
MAX_DOC_CHARS = 6000
AWS_MANAGED_PREFIX = "arn:aws:iam::aws:policy/"
# AWS-managed policies that grant (nearly) everything. Their documents are huge, so
# we name them instead of fetching them.
ADMIN_LIKE_AWS_POLICIES = {"AdministratorAccess", "PowerUserAccess", "IAMFullAccess"}


@dataclass
class IamClients:
    iam: Any
    access_analyzer: Any


def _as_list(v: Any) -> list:
    """Normalize an IAM policy field that may be a single value or a list.

    Args:
        v: The field value.

    Returns:
        A list ([] for None).
    """
    return v if isinstance(v, list) else ([] if v is None else [v])


def _iso(t: Any) -> str | None:
    """Format a timestamp as ISO 8601.

    Args:
        t: A datetime, another value, or None.

    Returns:
        The ISO string, the value as a string, or None.
    """
    return t.isoformat() if hasattr(t, "isoformat") else (str(t) if t else None)


def _tags(tag_list: list[dict] | None) -> dict[str, str]:
    """Keep only the IaC tags (stack, module, address) from an AWS tag list.

    Args:
        tag_list: AWS-style list of {"Key", "Value"} dicts, or None.

    Returns:
        A dict of the IaC tags that are present.
    """
    tags = {t["Key"]: t["Value"] for t in tag_list or []}
    return {k: tags[k] for k in IAC_TAG_KEYS if k in tags}


# --------------------------------------------------------------------------- #
# Policy breadth (pure)
# --------------------------------------------------------------------------- #

def analyze_policy(doc: dict) -> list[dict]:
    """Deterministic breadth findings for Allow statements of one policy document.

    Args:
        doc: A parsed IAM policy document.

    Returns:
        A list of findings (statement ID, kind, detail).
    """
    findings = []
    for i, st in enumerate(_as_list(doc.get("Statement"))):
        if not isinstance(st, dict) or st.get("Effect") != "Allow":
            continue
        sid = st.get("Sid") or f"#{i}"
        actions = [a for a in _as_list(st.get("Action")) if isinstance(a, str)]
        resources = [r for r in _as_list(st.get("Resource")) if isinstance(r, str)]
        any_resource = "*" in resources or "NotResource" in st
        if "NotAction" in st:
            findings.append({"statement": sid, "issue": "not_action",
                             "detail": "NotAction allows every action except the ones listed"})
        if "*" in actions:
            findings.append({"statement": sid, "issue": "all_actions",
                             "detail": "Action \"*\": every action in every service" +
                                       (" on every resource (administrator)" if any_resource else "")})
        services = sorted(a.split(":", 1)[0] for a in actions if a.endswith(":*") and a != "*")
        if services:
            findings.append({"statement": sid, "issue": "service_wildcard",
                             "detail": f"every action in: {', '.join(services)}",
                             "services": services})
        if any_resource and actions and "*" not in actions:
            findings.append({"statement": sid, "issue": "all_resources",
                             "detail": f"Resource \"*\" for {len(actions)} action pattern(s)"})
        if any(a.lower() in ("iam:passrole", "iam:*") for a in actions) and any_resource:
            findings.append({"statement": sid, "issue": "passrole_any",
                             "detail": "iam:PassRole on any role: can hand out any role's permissions"})
    return findings


def _doc_summary(doc: dict) -> dict:
    """Pair a policy document (truncated if large) with its breadth findings.

    Args:
        doc: A parsed IAM policy document.

    Returns:
        A dict with `document` and `breadth_findings`.
    """
    text = json.dumps(doc, sort_keys=True)
    return {"document": doc if len(text) <= MAX_DOC_CHARS else text[:MAX_DOC_CHARS] + "...[truncated]",
            "breadth_findings": analyze_policy(doc)}


def _trust_principals(doc: dict) -> dict[str, list[str]]:
    """Collect who may assume a role from its trust policy.

    Args:
        doc: The role's trust policy document.

    Returns:
        Principal type (AWS, Service, Federated) -> sorted list of principals.
    """
    out: dict[str, set[str]] = {}
    for st in _as_list(doc.get("Statement")):
        if isinstance(st, dict) and st.get("Effect") == "Allow":
            principal = st.get("Principal")
            if principal == "*":
                out.setdefault("AWS", set()).add("*")
            elif isinstance(principal, dict):
                for kind, vals in principal.items():
                    out.setdefault(kind, set()).update(str(v) for v in _as_list(vals))
    return {k: sorted(v) for k, v in sorted(out.items())}


def fetch_role_tags(iam: Any) -> dict[str, dict[str, str]]:
    """Role ARN -> ALL its tags. The tagging API (tag:GetResources) doesn't return
    IAM roles (checked 2026-12-01), so load_context gets IAM tags from IAM.

    Args:
        iam: IAM client.

    Returns:
        Role ARN -> dict of all its tags.
    """
    out = {}
    for page in iam.get_paginator("list_roles").paginate():
        for r in page["Roles"]:
            if r["Path"].startswith(SKIP_PATHS):
                continue
            tags = iam.list_role_tags(RoleName=r["RoleName"]).get("Tags", [])
            if tags:
                out[r["Arn"]] = {t["Key"]: t["Value"] for t in tags}
    return out


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #

def list_roles_summary(c: IamClients, now: datetime | None = None) -> dict:
    """Summarize every in-scope IAM role (up to 100).

    Args:
        c: IAM clients.
        now: Current time, injectable for tests.

    Returns:
        An envelope dict with one summary per role.
    """
    now = now or _now()
    roles = []
    for page in c.iam.get_paginator("list_roles").paginate():
        roles.extend(r for r in page["Roles"] if not r["Path"].startswith(SKIP_PATHS))
    items = []
    for r in roles[:100]:
        role = c.iam.get_role(RoleName=r["RoleName"])["Role"]  # list_roles lacks RoleLastUsed and tags
        last = (role.get("RoleLastUsed") or {}).get("LastUsedDate")
        attached = c.iam.list_attached_role_policies(RoleName=r["RoleName"])["AttachedPolicies"]
        inline = c.iam.list_role_policies(RoleName=r["RoleName"])["PolicyNames"]
        items.append({
            "arn": role["Arn"], "name": role["RoleName"], "path": role["Path"],
            "created": _iso(role["CreateDate"]),
            "last_used": _iso(last),
            "days_since_last_used": (now - last).days if last else None,
            "attached_policies": sorted(p["PolicyArn"].replace(AWS_MANAGED_PREFIX, "aws:") for p in attached),
            "inline_policies": sorted(inline),
            "admin_like_aws_policy": sorted(p["PolicyName"] for p in attached
                                            if p["PolicyArn"].startswith(AWS_MANAGED_PREFIX)
                                            and p["PolicyName"] in ADMIN_LIKE_AWS_POLICIES),
            "permissions_boundary": (role.get("PermissionsBoundary") or {}).get("PermissionsBoundaryArn"),
            "trusted_principals": _trust_principals(role.get("AssumeRolePolicyDocument") or {}),
            "tags": _tags(role.get("Tags")),
            # The optimizer's own roles: shown for completeness, never changeable (rule 4).
            "protected": protection_reason(role["Arn"]) is not None,
        })
    items.sort(key=lambda i: i["arn"])
    shown, truncated = items[:MAX_ITEMS * 4], max(len(items) - MAX_ITEMS * 4, 0)
    return _envelope(now - timedelta(days=LAST_USED_TRACKING_DAYS), now, roles=shown, truncated=truncated,
                     skipped_paths=list(SKIP_PATHS),
                     note=("last_used = last time any principal assumed the role (IAM tracks 400 days; "
                           "null = not used in that period). It says nothing about WHICH permissions "
                           "were used."))


def get_role_permissions(c: IamClients, role_arn: str) -> dict:
    """Get one role's inline and customer-managed policies with breadth findings.

    Args:
        c: IAM clients.
        role_arn: ARN of the role.

    Returns:
        An envelope dict with the role's policies and findings, or an error.
    """
    now = _now()
    name = role_arn.rsplit("/", 1)[-1]
    role = c.iam.get_role(RoleName=name)["Role"]
    if role["Arn"] != role_arn:
        return _envelope(now, now, error=f"role name {name} resolves to a different ARN")
    inline = {p: _doc_summary(c.iam.get_role_policy(RoleName=name, PolicyName=p)["PolicyDocument"])
              for p in c.iam.list_role_policies(RoleName=name)["PolicyNames"]}
    attached = {}
    for p in c.iam.list_attached_role_policies(RoleName=name)["AttachedPolicies"]:
        if p["PolicyArn"].startswith(AWS_MANAGED_PREFIX):
            attached[p["PolicyArn"]] = {"aws_managed": True,
                                        "admin_like": p["PolicyName"] in ADMIN_LIKE_AWS_POLICIES,
                                        "note": "AWS-managed policy; document not fetched (large, changes over time)"}
            continue
        pol = c.iam.get_policy(PolicyArn=p["PolicyArn"])["Policy"]
        doc = c.iam.get_policy_version(PolicyArn=p["PolicyArn"], VersionId=pol["DefaultVersionId"])["PolicyVersion"]["Document"]
        attached[p["PolicyArn"]] = {"aws_managed": False, **_doc_summary(doc)}
    last = (role.get("RoleLastUsed") or {}).get("LastUsedDate")
    return _envelope(now, now, role_arn=role_arn, path=role["Path"], tags=_tags(role.get("Tags")),
                     last_used=_iso(last), permissions_boundary=(role.get("PermissionsBoundary") or {}).get("PermissionsBoundaryArn"),
                     trusted_principals=_trust_principals(role.get("AssumeRolePolicyDocument") or {}),
                     inline_policies=inline, attached_policies=attached)


def get_policy_validation(c: IamClients, policy_json: str, policy_type: str = "IDENTITY_POLICY") -> dict:
    """Run Access Analyzer policy validation on a policy document.

    Args:
        c: IAM clients.
        policy_json: The policy document as a JSON string.
        policy_type: Access Analyzer policy type.

    Returns:
        An envelope dict with the validation findings, or an error.
    """
    now = _now()
    if len(policy_json) > 20_000:
        return _envelope(now, now, error="policy too long")
    try:
        doc = json.loads(policy_json)
    except json.JSONDecodeError as e:
        return _envelope(now, now, error=f"not valid JSON: {e}")
    findings, token = [], None
    while True:
        kw = {"nextToken": token} if token else {}
        resp = c.access_analyzer.validate_policy(policyDocument=policy_json, policyType=policy_type, **kw)
        findings.extend({"type": f["findingType"], "code": f["issueCode"], "detail": f["findingDetails"][:300]}
                        for f in resp.get("findings", []))
        token = resp.get("nextToken")
        if not token:
            break
    return _envelope(now, now, access_analyzer_findings=findings[:MAX_ITEMS],
                     breadth_findings=analyze_policy(doc) if isinstance(doc, dict) else [],
                     note="Access Analyzer checks grammar and some risky patterns; breadth_findings "
                          "flags wildcards (it is our own deterministic check).")


def get_unused_permissions(c: IamClients, role_arn: str, enabled: bool) -> dict:
    """Get Access Analyzer unused-access findings for a role.

    Args:
        c: IAM clients.
        role_arn: ARN of the role.
        enabled: Whether the unused-access analyzer feature is turned on.

    Returns:
        An envelope dict with the findings, or a note when the feature is off.
    """
    now = _now()
    if not enabled:
        return _envelope(now, now, enabled=False, findings=[],
                         note="Access Analyzer unused-access is off: it's billed per role per month "
                              "(config.yaml features.access_analyzer_unused_access). No usage data.")
    try:
        analyzers = c.access_analyzer.list_analyzers(type="ACCOUNT_UNUSED_ACCESS").get("analyzers", [])
        active = [a for a in analyzers if a.get("status") == "ACTIVE"]
        if not active:
            return _envelope(now, now, enabled=True, findings=[],
                             note="No active unused-access analyzer exists in this account/region.")
        arn = active[0]["arn"]
        summaries = c.access_analyzer.list_findings_v2(
            analyzerArn=arn, filter={"resource": {"eq": [role_arn]}, "status": {"eq": ["ACTIVE"]}}).get("findings", [])
        findings = []
        for s in summaries[:MAX_ITEMS]:
            f = c.access_analyzer.get_finding_v2(analyzerArn=arn, id=s["id"])
            for d in f.get("findingDetails", []):
                if "unusedPermissionDetails" in d:
                    u = d["unusedPermissionDetails"]
                    findings.append({"type": "unused_permission", "service": u["serviceNamespace"],
                                     "service_last_accessed": _iso(u.get("lastAccessed")),
                                     "unused_actions": [a["action"] for a in u.get("actions", [])][:50]})
                elif "unusedIamRoleDetails" in d:
                    findings.append({"type": "unused_role",
                                     "last_accessed": _iso(d["unusedIamRoleDetails"].get("lastAccessed"))})
    except ClientError as e:
        return _envelope(now, now, enabled=True, findings=[], error=e.response["Error"]["Code"])
    return _envelope(now - timedelta(days=90), now, enabled=True, findings=findings,
                     note="Window is the analyzer's tracking period (90 days by default).")
