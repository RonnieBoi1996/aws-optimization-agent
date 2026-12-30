"""M9 ops: sealing results for a public repo, the CloudTrail write audit, the
report metrics, and the counts-only public summary. No AWS, no GitHub."""

import importlib
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidTag

from optimizer.cli import main as cli
from optimizer.observability import report
from optimizer.ops import seal
from optimizer.ops.audit import agent_write_events, split

ACCT = "111122223333"


# ---- sealing -----------------------------------------------------------------

@pytest.fixture
def key(tmp_path):
    """Create a sealing key pair in a temp dir.

    Args:
        tmp_path: Per-test temp directory.

    Returns:
        A tuple of (private key path, public key PEM).
    """
    path = tmp_path / "k.pem"
    pub = seal.keygen(path)
    return path, pub


def test_seal_round_trip_and_key_file_is_private(tmp_path, key):
    path, pub = key
    assert oct(path.stat().st_mode & 0o777) == "0o600" and "BEGIN PUBLIC KEY" in pub
    (tmp_path / "src" / "runs").mkdir(parents=True)
    (tmp_path / "src" / "runs" / "r1.jsonl").write_text('{"kind": "run_start"}\n')
    blob = seal.seal([tmp_path / "src" / "runs", tmp_path / "src" / "out"], pub)  # out/ missing: skipped
    assert b"run_start" not in blob  # encrypted, not just packed
    names = seal.unseal(blob, seal.load_private(path), tmp_path / "dest")
    assert names == ["runs", "runs/r1.jsonl"]
    assert (tmp_path / "dest" / "runs" / "r1.jsonl").read_text() == '{"kind": "run_start"}\n'


def test_tampered_file_fails_to_open(tmp_path, key):
    path, pub = key
    (tmp_path / "runs").mkdir()
    blob = bytearray(seal.seal([tmp_path / "runs"], pub))
    blob[-5] ^= 0xFF
    with pytest.raises(InvalidTag):
        seal.unseal(bytes(blob), seal.load_private(path), tmp_path / "dest")


def test_unseal_refuses_paths_outside_runs_and_out(tmp_path, key):
    path, pub = key
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text("print('pwned')")
    blob = seal.seal([tmp_path / "src"], pub)          # top-level folder "src", not runs/ or out/
    with pytest.raises(ValueError, match="unexpected paths"):
        seal.unseal(blob, seal.load_private(path), tmp_path / "dest")
    assert not (tmp_path / "dest" / "src").exists()


def test_private_key_must_not_be_group_readable(key):
    path, _ = key
    os.chmod(path, 0o644)
    with pytest.raises(RuntimeError, match="chmod 600"):
        seal.load_private(path)


def test_keygen_never_overwrites(key):
    path, _ = key
    with pytest.raises(RuntimeError, match="already exists"):
        seal.keygen(path)


def test_cli_seal_refuses_without_a_public_key(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("RESULTS_PUBLIC_KEY", raising=False)
    assert cli(["seal", "--out", str(tmp_path / "x")]) == 1
    assert "refusing to store results unencrypted" in capsys.readouterr().err
    assert not (tmp_path / "x").exists()


# ---- CloudTrail audit --------------------------------------------------------------

def ct_event(role_path, name, error=None):
    """Build a CloudTrail lookup result for a call by a role.

    Args:
        role_path: Role path and name, e.g. optimizer/optimizer-agent-read.
        name: API call name.
        error: Error code, if the call was denied.

    Returns:
        A LookupEvents-shaped event.
    """
    ev = {"eventTime": "2026-12-01T10:00:00Z", "awsRegion": "eu-west-1", "eventSource": "sns.amazonaws.com",
          "eventName": name, "userIdentity": {"sessionContext": {"sessionIssuer": {
              "arn": f"arn:aws:iam::{ACCT}:role/{role_path}"}}}}
    if error:
        ev["errorCode"] = error
    return {"CloudTrailEvent": json.dumps(ev)}


def test_audit_keeps_only_the_agent_roles_writes_and_splits_denied():
    calls = []
    events = [ct_event("optimizer/optimizer-agent-read", "CreateTopic", "AccessDenied"),
              ct_event("optimizer/optimizer-agent-read", "Publish"),
              ct_event("optimizer/tf-apply", "CreateTopic"),             # the pipeline: fine
              ct_event("workload/optimizer-agent-read", "CreateTopic")]  # same name, wrong path: not ours
    ct = SimpleNamespace(get_paginator=lambda _: SimpleNamespace(
        paginate=lambda **kw: (calls.append(kw), [{"Events": events}])[1]))
    found = agent_write_events(ct, days=7)
    assert [e["event"] for e in found] == ["sns:CreateTopic", "sns:Publish"]
    ok, denied = split(found)
    assert [e["event"] for e in ok] == ["sns:Publish"] and len(denied) == 1
    assert calls[0]["LookupAttributes"] == [{"AttributeKey": "ReadOnly", "AttributeValue": "false"}]


# ---- report -----------------------------------------------------------------------

def write_run(runs_dir, run_id, events):
    """Write a run log.

    Args:
        runs_dir: Runs directory.
        run_id: Run ID.
        events: Events to write.
    """
    runs_dir.mkdir(exist_ok=True)
    (runs_dir / f"{run_id}.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")


def usage(usd):
    """Build a usage dict with a cost-agent spend.

    Args:
        usd: Estimated USD.

    Returns:
        The usage dict.
    """
    return {"cost": {"est_usd": usd}}


def test_report_metrics_from_run_logs(tmp_path):
    runs = tmp_path / "runs"
    a, b = "20261201T060000Z-aaaaaa", "20261202T060000Z-bbbbbb"
    write_run(runs, a, [
        {"kind": "run_start", "mode": "dry_run"},
        {"kind": "proposal", "id": f"cost-{a}-001", "estimated_impact": {"monthly_cost_delta_usd": -8.0}},
        {"kind": "proposal", "id": f"iam-{a}-001", "estimated_impact": {"monthly_cost_delta_usd": 0}},
        {"kind": "validation_failure", "reason": "resource not found in AWS (invented or deleted ARN)"},
        {"kind": "rule_decision", "proposal_id": f"cost-{a}-001", "rule": "R6", "outcome": "approve"},
        {"kind": "rule_decision", "proposal_id": f"iam-{a}-001", "rule": "R2", "outcome": "escalate"},
        {"kind": "human_decision", "proposal_ids": [f"iam-{a}-001"], "rule": "R2", "choice": "neither", "override": True},
        {"kind": "llm_call", "agent": "cost", "input_tokens": 10, "cache_creation_input_tokens": 30, "cache_read_input_tokens": 60},
        {"kind": "run_end", "usage": usage(0.10)}])
    write_run(runs, b, [{"kind": "run_start", "mode": "dry_run"}, {"kind": "run_failed", "usage": usage(0.02)}])
    write_run(runs, "20261202T070000Z-cccccc", [{"kind": "run_start", "mode": "replay"}, {"kind": "run_end", "usage": usage(9)}])
    write_run(runs, "20251001T000000Z-dddddd", [{"kind": "run_start", "mode": "dry_run"}])  # too old

    from datetime import datetime, timezone
    loaded = report.load_runs(runs, days=30, now=datetime(2026, 12, 3, tzinfo=timezone.utc))
    assert [r.run_id for r in loaded] == [a, b]  # replay and old runs left out
    m = report.compute(loaded, realized={f"cost-{a}-001": -7.5})
    assert m["run_failures"] == {"failed": 1, "total": 2, "agent_errors": 0}
    assert (m["validation"]["rejected"], m["validation"]["submitted"], m["validation"]["not_found"]) == (1, 3, 1)
    assert m["acceptance"] == {"cost": {"approved": 1}, "iam": {"rejected": 1}}
    assert m["overrides"] == {"R2": {"decided": 1, "overridden": 1}}
    assert m["savings"] == {"estimated_usd_month": -8.0, "realized_usd_month": -7.5}
    assert m["spend"]["total_usd"] == 0.12 and m["cache"] == {"cost": 0.6}
    text = report.render(m, 30, {"succeeded": 0, "denied": 4}, {"prs": 1, "steps": {"plan": {"runs": 2, "failed": 1}}})
    assert "$8.00/month saved" in text and "**0** succeeded" in text and "plan 50% (1/2)" in text


def test_pipeline_outcomes_count_failures_per_step_for_agent_prs_only():
    def gh(path):
        """Fake `gh api`: one agent PR and one human PR, with check runs for the agent's.

        Args:
            path: API path.

        Returns:
            The canned response.
        """
        if path.endswith("/pulls?state=all&per_page=100"):
            return [{"head": {"ref": "optimizer/cost-1", "sha": "s1"}}, {"head": {"ref": "m8-latency", "sha": "s2"}}]
        assert "s1" in path  # the human PR is never looked at
        return {"check_runs": [{"name": "plan (terraform/sandbox)", "conclusion": "failure"},
                               {"name": "fmt (terraform/sandbox)", "conclusion": "success"},
                               {"name": "required", "conclusion": "failure"},
                               {"name": "tflint (terraform/infra)", "conclusion": "skipped"}]}
    out = report.pipeline_outcomes(["o/r"], gh=gh)
    assert out == {"prs": 1, "steps": {"fmt": {"runs": 1, "failed": 0}, "plan": {"runs": 1, "failed": 1}}}


def test_public_summary_has_counts_but_no_identifiers(tmp_path):
    runs = tmp_path / "runs"
    arn = f"arn:aws:ec2:eu-west-1:{ACCT}:volume/vol-secret-name"
    rid = "20261202T060000Z-eeeeee"
    write_run(runs, rid, [
        {"kind": "run_start", "mode": "dry_run"},
        {"kind": "proposal", "id": f"cost-{rid}-001", "agent": "cost", "resource_arn": arn,
         "rationale": "sandbox-data-1 is unattached"},
        {"kind": "rule_decision", "proposal_id": f"cost-{rid}-001", "rule": "R6", "outcome": "approve",
         "reason": f"about {arn}"},
        {"kind": "run_end", "usage": usage(0.05)}])
    text = report.public_summary(runs)
    assert "proposals: 1 (cost 1)" in text and "rules: R6 1" in text and "$0.0500" in text
    assert ACCT not in text and "vol-secret" not in text and "sandbox-data-1" not in text


def test_setup_script_imports_resolve():
    """scripts/github_setup.sh imports optimizer code inline, where a moved module goes unnoticed."""
    script = Path(__file__).resolve().parents[3] / "scripts" / "github_setup.sh"
    imports = re.findall(r"from (optimizer[\w.]*) import ([\w, ]+)", script.read_text(encoding="utf-8"))
    assert imports
    for module, names in imports:
        for name in names.split(","):
            assert hasattr(importlib.import_module(module), name.strip()), f"{module}.{name.strip()}"
