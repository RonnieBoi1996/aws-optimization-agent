"""Code checks on a synthesized change. Deterministic; the model can't argue with them.

The edit guard (edit_guard.py) comes first: only edits from its catalogue pass. These
checks then look at the declared plan and at Terraform's own opinion:

1. Plan changes: well-formed, every address names a block that exists in the
   stack's code (before or after the edit), and there is exactly one: a
   proposal is about one resource, so its PR changes one resource. That also
   keeps shared blocks (for_each over a map) from dragging neighbours along,
   e.g. a do_not_touch volume that sits in the same map.
2. IAM: cost changes may not touch IAM at all. IAM-agent changes may only
   UPDATE the content of an existing policy (aws_iam_role_policy / aws_iam_policy);
   trust policies, permissions boundaries and role paths must stay byte-identical.
   (Every IAM proposal is also escalated to a human by rule R2.)
3. Snapshot before delete: if the proposal needs a snapshot, an EBS volume may
   only be deleted when its code ALREADY has `final_snapshot = true` (applied in
   an earlier PR). Setting it in the same PR doesn't work: Terraform destroys
   using the setting stored in state, which would still be false. Terraform can't
   snapshot an instance, so deleting one that needs a snapshot is a manual change.
4. terraform fmt (rewrites formatting) and terraform validate.

The CI pipeline then plans the change and its scope guard compares the real
plan with the manifest built from (1).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

ACTIONS = {"create", "update", "replace", "delete"}
BLOCK_RE = re.compile(r'^\s*(resource|data|module)\s+"([^"]+)"(?:\s+"([^"]+)")?\s*\{', re.M)
ADDRESS_RE = re.compile(r'^(?:module\.([A-Za-z0-9_-]+)\.)?(?:(data)\.)?([A-Za-z0-9_]+)\.([A-Za-z0-9_-]+)(\[.+\])?$')


@dataclass(frozen=True)
class PlanChange:
    address: str
    actions: tuple[str, ...]


def parse_plan_changes(raw: object) -> list[PlanChange]:
    """Validate the synthesizer's declared plan changes.

    Args:
        raw: The `plan_changes` value from the model's output.

    Returns:
        The parsed PlanChange list.

    Raises:
        ValueError: If the shape or actions are invalid.
    """
    if not isinstance(raw, list) or not raw:
        raise ValueError("plan_changes must be a non-empty list")
    out = []
    for i, c in enumerate(raw):
        if not isinstance(c, dict) or not isinstance(c.get("address"), str) or not isinstance(c.get("actions"), list):
            raise ValueError(f"plan_changes[{i}]: needs address (string) and actions (list)")
        bad = set(c["actions"]) - ACTIONS
        if bad or not c["actions"]:
            raise ValueError(f"plan_changes[{i}]: actions must be from {sorted(ACTIONS)}, got {c['actions']}")
        out.append(PlanChange(c["address"], tuple(sorted(set(c["actions"])))))
    return out


def blocks_in(code: str) -> set[tuple[str, str, str]]:
    """(kind, type_or_module_name, name) for every top-level resource/data/module block.

    Args:
        code: Terraform source.

    Returns:
        The set of block identifiers.
    """
    return {(m.group(1), m.group(2), m.group(3) or "") for m in BLOCK_RE.finditer(code)}


MAX_ADDRESSES = 1


def check_addresses(changes: list[PlanChange], code_before: str, code_after: str) -> list[str]:
    """Check the declared addresses: few enough, and each matching a block in the code.

    Args:
        changes: Declared plan changes.
        code_before: Stack source before the edit.
        code_after: Stack source after the edit.

    Returns:
        Problems found, as messages for the synthesizer (empty if none).
    """
    if len(changes) > MAX_ADDRESSES:
        return [f"the change touches {len(changes)} resources ({', '.join(c.address for c in changes)}); "
                "change ONLY the proposal's resource. With for_each/count, limit the edit to its key "
                '(e.g. `final_snapshot = each.key == "data"`) so other instances get no plan change']
    known = blocks_in(code_before) | blocks_in(code_after)
    resources = {(t, n) for k, t, n in known if k == "resource"}
    datas = {(t, n) for k, t, n in known if k == "data"}
    modules = {t for k, t, _ in known if k == "module"}
    problems = []
    for c in changes:
        m = ADDRESS_RE.match(c.address)
        if not m:
            problems.append(f"`{c.address}` isn't a Terraform resource address")
            continue
        module, is_data, rtype, name = m.group(1), m.group(2), m.group(3), m.group(4)
        if module:
            if module not in modules:
                problems.append(f"`{c.address}`: no module \"{module}\" in this stack")
        elif is_data:
            problems.append(f"`{c.address}`: data sources aren't changed by apply; don't list them")
        elif (rtype, name) not in resources:
            problems.append(f"`{c.address}`: no resource \"{rtype}\" \"{name}\" in this stack")
    return problems


def check_no_iam(diff: str) -> list[str]:
    """Refuse diffs that touch IAM resources (for non-IAM proposals).

    Args:
        diff: Unified diff of the change.

    Returns:
        Problems found, as messages for the synthesizer (empty if none).
    """
    touched = [l for l in diff.splitlines()
               if l[:1] in "+-" and not l.startswith(("+++", "---")) and "aws_iam_" in l]
    return ["IAM resources may not be changed by cost proposals (they need the IAM review path)"] if touched else []


IAM_AGENT_TYPES = ("aws_iam_role_policy", "aws_iam_policy")
# Lines that must never change in an IAM-agent PR: who can assume a role, its
# permissions ceiling, and its path (tf-apply's guards depend on /workload/).
IAM_FROZEN_LINE = re.compile(r"^\s*(permissions_boundary|assume_role_policy|path)\s*=.*$", re.M)


def check_iam_rules(agent: str, changes: list[PlanChange], diff: str, code_before: str, code_after: str) -> list[str]:
    """Limit IAM-agent changes to in-place updates of allowed IAM types; others may not touch IAM.

    Args:
        agent: Agent that made the proposal.
        changes: Declared plan changes.
        diff: Unified diff of the change.
        code_before: Stack source before the edit.
        code_after: Stack source after the edit.

    Returns:
        Problems found, as messages for the synthesizer (empty if none).
    """
    if agent != "iam":
        return check_no_iam(diff)
    problems = []
    for c in changes:
        m = ADDRESS_RE.match(c.address)
        if not m or m.group(1) or m.group(3) not in IAM_AGENT_TYPES or c.actions != ("update",):
            problems.append(f"`{c.address}` {'/'.join(c.actions)}: IAM changes may only update the content "
                            f"of an existing {' or '.join(IAM_AGENT_TYPES)}")
    frozen = lambda code: sorted(m.group(0).strip() for m in IAM_FROZEN_LINE.finditer(code))
    if frozen(code_before) != frozen(code_after):
        problems.append("permissions_boundary, assume_role_policy and path must not change in an IAM PR")
    return problems


def block_text(code: str, rtype: str, name: str) -> str | None:
    """Source of `resource "rtype" "name" { ... }` by brace matching (good enough for HCL we write).

    Args:
        code: Terraform source.
        rtype: Resource type.
        name: Resource name.

    Returns:
        The block's text, or None if not found.
    """
    m = re.search(rf'^\s*resource\s+"{re.escape(rtype)}"\s+"{re.escape(name)}"\s*\{{', code, re.M)
    if not m:
        return None
    depth, i = 0, m.end() - 1
    while i < len(code):
        depth += {"{": 1, "}": -1}.get(code[i], 0)
        if depth == 0:
            return code[m.start():i + 1]
        i += 1
    return code[m.start():]


def final_snapshot_set(block: str, key: str | None) -> bool:
    """Does this volume block already snapshot on delete, for this for_each key?

    Only two forms are recognised, because code can't evaluate arbitrary HCL:
      final_snapshot = true
      final_snapshot = each.key == "<key>"     (one instance of a for_each)
    Anything else counts as "not set", and the synthesizer is told to use one of these.

    Args:
        block: The volume resource block's text.
        key: The for_each key, or None for a single resource.

    Returns:
        True if final_snapshot is set for this instance.
    """
    if re.search(r"^\s*final_snapshot\s*=\s*true\s*(#.*|//.*)?$", block, re.M):
        return True
    if key is not None:
        pat = rf'^\s*final_snapshot\s*=\s*each\.key\s*==\s*"{re.escape(key)}"\s*(#.*|//.*)?$'
        return bool(re.search(pat, block, re.M))
    return False


def check_snapshot_rule(changes: list[PlanChange], requires_snapshot: bool, code_before: str) -> list[str]:
    """Require final_snapshot on EBS volumes being deleted or replaced; refuse instances. Only when a snapshot is needed.

    Args:
        changes: Declared plan changes.
        requires_snapshot: Whether the service requires a snapshot before deletion.
        code_before: Stack source before the edit.

    Returns:
        Problems found, as messages for the synthesizer (empty if none).
    """
    if not requires_snapshot:
        return []
    problems = []
    for c in changes:
        m = ADDRESS_RE.match(c.address)
        if not m or not ({"delete", "replace"} & set(c.actions)):
            continue
        if m.group(3) == "aws_instance":
            problems.append(f"`{c.address}`: the proposal requires a snapshot first, and Terraform can't snapshot "
                            "an instance before deleting it. This needs a manual change: give up")
        if m.group(3) != "aws_ebs_volume":
            continue
        block = block_text(code_before, "aws_ebs_volume", m.group(4)) or ""
        key = m.group(5)[2:-2] if m.group(5) and m.group(5).startswith('["') else None
        if not final_snapshot_set(block, key):
            problems.append(
                f"`{c.address}` is deleted but the proposal requires a snapshot, and the current code "
                "doesn't set `final_snapshot = true` on it. Do step 1 only: set `final_snapshot = true` "
                "(plan action: update) and leave the volume in place; it can be removed in a later PR. "
                'For one for_each instance write exactly `final_snapshot = each.key == "<key>"`.')
    return problems


# --------------------------------------------------------------------------- #
# terraform fmt / validate
# --------------------------------------------------------------------------- #

def _tf_env(plugin_cache: Path) -> dict[str, str]:
    """Build a minimal, credential-free environment for Terraform.

    Args:
        plugin_cache: Provider plugin cache directory (created if missing).

    Returns:
        The environment variables.
    """
    plugin_cache.mkdir(parents=True, exist_ok=True)
    keep = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR")}
    # No AWS or GitHub credentials: fmt and validate never need them.
    return {**keep, "TF_IN_AUTOMATION": "1", "TF_INPUT": "0", "CHECKPOINT_DISABLE": "1",
            "TF_PLUGIN_CACHE_DIR": str(plugin_cache)}


def terraform_fmt_validate(stack_dir: Path, plugin_cache: Path, timeout: int = 300) -> tuple[bool, str]:
    """Format in place, then init (no backend) + validate. Returns (ok, log).

    Args:
        stack_dir: Terraform stack directory.
        plugin_cache: Provider plugin cache directory.
        timeout: Seconds allowed per terraform command.

    Returns:
        A tuple of (whether all steps passed, combined log).
    """
    env = _tf_env(plugin_cache)
    run = lambda *args: subprocess.run(["terraform", f"-chdir={stack_dir}", *args], env=env,
                                       capture_output=True, text=True, timeout=timeout)
    fmt = run("fmt", "-no-color")
    if fmt.returncode != 0:
        return False, f"terraform fmt failed (syntax error?):\n{fmt.stderr or fmt.stdout}"
    init = run("init", "-backend=false", "-input=false", "-no-color")
    if init.returncode != 0:
        return False, f"terraform init failed:\n{init.stderr or init.stdout}"
    val = run("validate", "-json", "-no-color")
    try:
        result = json.loads(val.stdout)
    except json.JSONDecodeError:
        return False, f"terraform validate failed:\n{val.stderr or val.stdout}"
    if result.get("valid"):
        return True, f"fmt: {'reformatted ' + fmt.stdout.strip() if fmt.stdout.strip() else 'ok'}\nvalidate: ok"
    msgs = [f"- {d.get('severity')}: {d.get('summary')}: {d.get('detail', '')} "
            f"({(d.get('range') or {}).get('filename', '?')}:{((d.get('range') or {}).get('start') or {}).get('line', '?')})"
            for d in result.get("diagnostics", [])]
    return False, "terraform validate found problems:\n" + "\n".join(msgs)
