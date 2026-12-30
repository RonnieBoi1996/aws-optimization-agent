"""Monitoring: run log -> rows, spans -> OTLP, spans in the run log, the per-service
P99 snapshot, and the generated dashboards. No Docker, no AWS, no model."""

import asyncio
import importlib.util
import json

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from optimizer.agents.loop import SUBMIT_TOOL_NAME
from optimizer.core.config import PROJECT_ROOT
from optimizer.core.llm import LLM
from optimizer.observability import monitoring, tracing
from optimizer.observability.logs import RunLog
from optimizer.agent_orchestration.graph import Runtime, build_graph
from fakes import ScriptedClient, block, fake_tools_server, msg, write_service

RID = "20261202T060000Z-mon001"
TRACE = "ab" * 16


def events():
    """A small run log covering every event kind the monitoring tables use.

    Returns:
        The events.
    """
    return [
        {"kind": "run_start", "ts": "2026-12-02T06:00:00+00:00", "mode": "dry_run", "host": "ci"},
        {"kind": "service_p99", "ts": "2026-12-02T06:00:01+00:00", "service": "api", "sla_p99_ms": 300, "p99_ms": 140.2},
        {"kind": "llm_call", "ts": "2026-12-02T06:00:02+00:00", "agent": "cost", "model": "claude-sonnet-5-5",
         "input_tokens": 1000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0,
         "duration_ms": 1500.0, "stop_reason": "tool_use"},
        {"kind": "tool_call", "ts": "2026-12-02T06:00:03+00:00", "agent": "cost", "tool": "get_unattached_ebs",
         "turn": 1, "duration_ms": 220.5, "result_chars": 900, "is_error": False},
        {"kind": "agent_finished", "ts": "2026-12-02T06:00:09+00:00", "agent": "cost", "stop": "submitted",
         "turns": 2, "tool_calls": ["get_unattached_ebs", "submit_proposals"], "duration_s": 9.4, "submitted": 1,
         "skipped": [{"resource_arn": "a", "reason": "b"}]},
        {"kind": "proposal", "ts": "2026-12-02T06:00:10+00:00", "id": f"cost-{RID}-001", "agent": "cost",
         "category": "cost", "resource_arn": "arn:aws:ec2:eu-west-1:111122223333:volume/vol-1", "service": "sandbox",
         "estimated_impact": {"monthly_cost_delta_usd": -0.09}, "risk_level": "low", "reversible": True},
        {"kind": "rule_decision", "ts": "2026-12-02T06:00:11+00:00", "proposal_id": f"cost-{RID}-001",
         "rule": "R6", "outcome": "approve", "reason": "no latency"},
        {"kind": "span", "name": "run", "trace_id": TRACE, "span_id": "11" * 8, "parent_id": None,
         "start_ns": 1_764_655_200_000_000_000, "end_ns": 1_764_655_212_000_000_000, "duration_ms": 12000.0,
         "status": "UNSET", "attributes": {"run_id": RID}},
        {"kind": "span", "name": "tool.get_unattached_ebs", "trace_id": TRACE, "span_id": "22" * 8,
         "parent_id": "11" * 8, "start_ns": 1_764_655_203_000_000_000, "end_ns": 1_764_655_203_220_000_000,
         "duration_ms": 220.0, "status": "UNSET", "attributes": {"tool": "get_unattached_ebs", "turn": 1}},
        {"kind": "run_end", "ts": "2026-12-02T06:00:12+00:00", "usage": {"cost": {"est_usd": 0.02}}},
    ]


def test_run_rows_turn_a_run_log_into_table_rows(config):
    rows = monitoring.run_rows(RID, events(), config, {"scenario": "latency", "precision": 1.0, "recall": 1.0,
                                                       "tp": 2, "fp": 0, "fn": 0, "passed": True})
    assert rows["runs"] == [(RID, "2026-12-02T06:00:00+00:00", "2026-12-02T06:00:12+00:00", "dry_run", None, "ci",
                             "finished", 0.02, TRACE)]
    [llm] = rows["llm_calls"]
    assert llm[2] == "cost" and llm[8] == 1500.0 and llm[10] > 0       # priced from config.yaml
    assert rows["tool_calls"] == [(RID, "2026-12-02T06:00:03+00:00", "cost", "get_unattached_ebs", 1, 220.5, 900, False)]
    assert rows["agent_runs"][0][2:] == ("cost", "submitted", 2, 2, 9.4, 1, 1, False)
    assert rows["decisions"][0][3:7] == ("R6", "approve", "no latency", "approved")
    assert rows["service_p99"] == [(RID, "2026-12-02T06:00:01+00:00", "api", 300, 140.2)]
    assert [s[4] for s in rows["spans"]] == ["run", "tool.get_unattached_ebs"]
    assert rows["evals"][0][2:5] == ("latency", 1.0, 1.0)


def test_otlp_request_keeps_ids_parents_and_times():
    spans = [e for e in events() if e["kind"] == "span"]
    req = ExportTraceServiceRequest.FromString(monitoring.otlp_request(RID, spans))
    out = req.resource_spans[0].scope_spans[0].spans
    assert [s.name for s in out] == ["run", "tool.get_unattached_ebs"]
    assert out[1].parent_span_id.hex() == "11" * 8 and not out[0].parent_span_id
    assert out[0].trace_id.hex() == TRACE and out[1].start_time_unix_nano == 1_764_655_203_000_000_000
    attrs = {a.key: a.value for a in req.resource_spans[0].resource.attributes}
    assert attrs["service.name"].string_value == "aws-optimizer" and attrs["run_id"].string_value == RID


def test_finished_spans_are_written_into_the_run_log(tmp_path):
    tracing.setup_tracing()
    log = RunLog(tmp_path, RID)
    tracing.attach_run_log(log)
    try:
        with tracing.tracer.start_as_current_span("run"):
            with tracing.tracer.start_as_current_span("tool.x") as s:
                s.set_attribute("tool", "x")
    finally:
        tracing.attach_run_log(None)
    spans = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert [s["name"] for s in spans] == ["tool.x", "run"]       # children end first
    assert spans[0]["parent_id"] == spans[1]["span_id"] and spans[0]["trace_id"] == spans[1]["trace_id"]
    assert spans[0]["attributes"] == {"tool": "x"} and spans[0]["duration_ms"] >= 0


def test_graph_records_p99_for_services_with_an_sla(config, tmp_path):
    ctx = tmp_path / "context"
    write_service(ctx, "_default", criticality="high")
    write_service(ctx, "api")
    (ctx / "api" / "constraints.yaml").write_text("owner: t\ncriticality: low\nsla_p99_ms: 300\n")
    config.paths.context_dir = str(ctx)
    config.agents = ["cost"]
    measured = []
    log = RunLog(tmp_path / "runs", "r1")
    client = ScriptedClient([msg(block("tool_use", id="t", name=SUBMIT_TOOL_NAME, input={"proposals": []}))])
    rt = Runtime(config=config, llm=LLM(config, run_log=log, client=client), run_log=log, tagging=None,
                 exists=lambda a: True, mcp_servers={"cost": fake_tools_server()},
                 tag_map={"arn:aws:lambda:eu-west-1:1:function:f": {"service": "api"}})
    rt.measure_p99 = lambda svc: (measured.append(svc), {"worst_component_p99_ms": 140.0, "window": {},
                                                          "resources": [{"arn": "a", "p99_ms": 140.0, "requests": 5}]})[1]
    asyncio.run(build_graph(rt).ainvoke({"run_id": "r1"}))
    assert measured == ["api"]  # _default has no SLA: not measured
    ev = [json.loads(x) for x in log.path.read_text().splitlines() if '"service_p99"' in x]
    assert ev[0]["service"] == "api" and ev[0]["p99_ms"] == 140.0 and ev[0]["sla_p99_ms"] == 300


def _load_dashboards_module():
    """Import monitoring/grafana/generate.py (not a package) as a module.

    Returns:
        The loaded module.
    """
    spec = importlib.util.spec_from_file_location("dashboards", PROJECT_ROOT / "monitoring" / "grafana" / "generate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_dashboards_are_generated_and_committed_in_sync():
    mod = _load_dashboards_module()
    for d in (mod.overview(), mod.agents(), mod.latency(), mod.quality()):
        committed = json.loads((PROJECT_ROOT / "monitoring" / "grafana" / "dashboards" / f"{d['uid']}.json").read_text())
        assert committed == json.loads(json.dumps(d)), f"run `uv run python monitoring/grafana/generate.py` ({d['uid']})"
        ids = [p["id"] for p in d["panels"]]
        assert len(ids) == len(set(ids))
        for p in d["panels"]:
            for t in p.get("targets", []):
                assert t["datasource"]["uid"] == "optimizer-pg" and t["rawSql"].upper().startswith(("SELECT", "WITH"))


def test_auto_ingest_never_raises_without_monitoring(config, monkeypatch, tmp_path):
    monkeypatch.setattr(monitoring, "ENV_FILE", tmp_path / "missing.env")
    monitoring.auto_ingest(config)  # not set up: silently skipped
    (tmp_path / "missing.env").write_text("OPTIMIZER_PG_PASSWORD=x\n")
    monkeypatch.setattr(monitoring, "ingest", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    monitoring.auto_ingest(config)  # set up but not running: skipped, no exception
