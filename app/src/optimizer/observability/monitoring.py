"""Monitoring: load the run logs into Postgres for Grafana, and traces into Tempo.

    uv run optimizer monitoring up        # start Postgres + Tempo + Grafana (monitoring/)
    uv run optimizer ingest               # (also runs on its own after every run)
    uv run optimizer ingest --github      # + the agent's PRs: merged? applied? CI steps
    open http://127.0.0.1:3000            # user admin, password in ~/.config/aws-optimizer/monitoring.env

The run logs (runs/*.jsonl, including scheduled CI runs pulled by `fetch-runs`)
are the source of truth: Postgres is a disposable, queryable copy. Ingest is
idempotent: each run's rows are replaced, never duplicated, so it can run as
often as it likes. If the monitoring stack isn't running, automatic ingest just
skips (it's optional; nothing else depends on it).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import urllib.request
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import yaml

from optimizer.core.config import PROJECT_ROOT, Config

log = logging.getLogger(__name__)

ENV_FILE = Path.home() / ".config" / "aws-optimizer" / "monitoring.env"
COMPOSE = PROJECT_ROOT / "monitoring" / "docker-compose.yml"
PG_DSN = "host=127.0.0.1 port=5433 dbname=optimizer user=optimizer connect_timeout=2"
OTLP_URL = "http://127.0.0.1:4318/v1/traces"

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id text PRIMARY KEY, started_at timestamptz, ended_at timestamptz, mode text, scenario text,
  host text, status text, est_usd numeric, trace_id text);
CREATE TABLE IF NOT EXISTS llm_calls (
  run_id text, ts timestamptz, agent text, model text, input_tokens int, cache_write_tokens int,
  cache_read_tokens int, output_tokens int, duration_ms numeric, stop_reason text, est_usd numeric);
CREATE TABLE IF NOT EXISTS tool_calls (
  run_id text, ts timestamptz, agent text, tool text, turn int, duration_ms numeric, result_chars int,
  is_error boolean);
CREATE TABLE IF NOT EXISTS agent_runs (
  run_id text, ts timestamptz, agent text, stop text, turns int, tool_calls int, duration_s numeric,
  submitted int, skipped int, failed boolean);
CREATE TABLE IF NOT EXISTS proposals (
  run_id text, ts timestamptz, proposal_id text, agent text, category text, resource_arn text, service text,
  managed boolean, monthly_cost_delta_usd numeric, p99_delta_ms numeric, current_p99_ms numeric,
  risk_level text, reversible boolean);
CREATE TABLE IF NOT EXISTS decisions (
  run_id text, ts timestamptz, proposal_id text, rule text, outcome text, reason text,
  final_status text, human_choice text, override boolean);
CREATE TABLE IF NOT EXISTS validation_failures (
  run_id text, ts timestamptz, agent text, reason text, resource_arn text);
CREATE TABLE IF NOT EXISTS service_p99 (
  run_id text, ts timestamptz, service text, sla_p99_ms numeric, p99_ms numeric);
CREATE TABLE IF NOT EXISTS spans (
  run_id text, trace_id text, span_id text, parent_id text, name text, start_ts timestamptz,
  end_ts timestamptz, duration_ms numeric, status text, attributes jsonb);
CREATE TABLE IF NOT EXISTS evals (
  run_id text PRIMARY KEY, ts timestamptz, scenario text, precision numeric, recall numeric, tp int, fp int,
  fn int, wrong_decisions int, passed boolean);
CREATE TABLE IF NOT EXISTS realized (proposal_id text PRIMARY KEY, usd_month numeric);
CREATE TABLE IF NOT EXISTS agent_prs (
  repo text, number int, proposal_id text, state text, created_at timestamptz, merged_at timestamptz,
  applied boolean, PRIMARY KEY (repo, number));
CREATE TABLE IF NOT EXISTS pr_checks (repo text, number int, step text, conclusion text);
CREATE TABLE IF NOT EXISTS write_audits (
  checked_at timestamptz PRIMARY KEY, days int, succeeded int, denied int);
CREATE TABLE IF NOT EXISTS traces_exported (run_id text PRIMARY KEY, exported_at timestamptz);

-- Views the dashboards use. Replay evals are kept apart from real runs everywhere.
-- The latest proposal per (resource, agent): weekly runs re-propose the same thing,
-- so summing raw rows would count one saving once per run.
CREATE OR REPLACE VIEW v_latest_proposal AS
SELECT DISTINCT ON (p.resource_arn, p.agent)
       p.*, d.rule, d.outcome, d.final_status, d.human_choice, d.override, r.host
FROM proposals p
JOIN runs r USING (run_id)
LEFT JOIN decisions d ON d.run_id = p.run_id AND d.proposal_id = p.proposal_id
WHERE r.mode IS DISTINCT FROM 'replay' AND p.managed
ORDER BY p.resource_arn, p.agent, p.ts DESC;

-- Agent PRs that were merged AND whose apply run succeeded, with their estimates.
CREATE OR REPLACE VIEW v_applied AS
SELECT DISTINCT ON (ap.repo, ap.number) ap.repo, ap.number, ap.merged_at, p.*
FROM agent_prs ap JOIN proposals p ON p.proposal_id = ap.proposal_id
WHERE ap.applied
ORDER BY ap.repo, ap.number, p.ts DESC;
"""

RUN_TABLES = ("llm_calls", "tool_calls", "agent_runs", "proposals", "decisions", "validation_failures",
              "service_p99", "spans")


# --------------------------------------------------------------------------- #
# Turning one run log into rows (pure: easy to test)
# --------------------------------------------------------------------------- #

def run_rows(run_id: str, events: list[dict], config: Config, eval_json: dict | None = None) -> dict[str, list[tuple]]:
    """Turn one run's events (and eval result) into rows for the monitoring tables.

    Args:
        run_id: Run ID.
        events: The run's log events.
        config: Loaded optimizer config.
        eval_json: The run's eval.json, if it was scored.

    Returns:
        Table name -> rows to insert.
    """
    from optimizer.observability.report import Run, _status

    run = Run(run_id, events)
    rows: dict[str, list[tuple]] = defaultdict(list)
    start = next((e for e in events if e.get("kind") == "run_start"), {})
    ends = [e for e in events if e.get("kind") in ("run_end", "run_paused", "run_failed")]
    end = ends[-1] if ends else {}
    usage = end.get("usage") or {}
    root = next((e for e in events if e.get("kind") == "span" and e.get("name") == "run"), None)
    status = ("failed" if run.kind("run_failed") else "finished" if run.kind("run_end")
              else "paused" if run.kind("run_paused") else "incomplete")
    rows["runs"].append((run_id, start.get("ts"), end.get("ts"), start.get("mode"), start.get("scenario"),
                         start.get("host", "local"), status,
                         round(sum(a.get("est_usd", 0) for a in usage.values()), 6), root and root["trace_id"]))

    prices = config.pricing_usd_per_mtok
    for e in run.kind("llm_call"):
        p = prices.get(e.get("model") or "")
        i, cw, cr, o = (e.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                                "cache_read_input_tokens", "output_tokens"))
        usd = (i * p.input + cw * p.cache_write_5m + cr * p.cache_read + o * p.output) / 1e6 if p else None
        rows["llm_calls"].append((run_id, e["ts"], e.get("agent"), e.get("model"), i, cw, cr, o,
                                  e.get("duration_ms"), e.get("stop_reason"), usd))
    for e in run.kind("tool_call"):
        rows["tool_calls"].append((run_id, e["ts"], e.get("agent"), e.get("tool"), e.get("turn"),
                                   e.get("duration_ms"), e.get("result_chars"), e.get("is_error")))
    for e in run.kind("agent_finished"):
        rows["agent_runs"].append((run_id, e["ts"], e["agent"], e.get("stop"), e.get("turns"),
                                   len(e.get("tool_calls") or []), e.get("duration_s"), e.get("submitted"),
                                   len(e.get("skipped") or []), False))
    for e in run.kind("agent_failed"):
        rows["agent_runs"].append((run_id, e["ts"], e["agent"], "error", None, None, e.get("duration_s"),
                                   None, None, True))
    for kind, managed in (("proposal", True), ("unmanaged_finding", False)):
        for e in run.kind(kind):
            imp = e.get("estimated_impact") or {}
            rows["proposals"].append((run_id, e["ts"], e.get("id"), e.get("agent"), e.get("category"),
                                      e.get("resource_arn"), e.get("service"), managed,
                                      imp.get("monthly_cost_delta_usd"), imp.get("p99_delta_ms"),
                                      e.get("current_p99_ms"), e.get("risk_level"), e.get("reversible")))
    final = _status(run)
    answered = {pid: h for h in run.kind("human_decision") for pid in h.get("proposal_ids", [])}
    for e in run.kind("rule_decision"):
        h = answered.get(e["proposal_id"], {})
        rows["decisions"].append((run_id, e["ts"], e["proposal_id"], e.get("rule"), e.get("outcome"),
                                  e.get("reason"), final.get(e["proposal_id"]), h.get("choice"), h.get("override")))
    for e in run.kind("validation_failure"):
        rows["validation_failures"].append((run_id, e["ts"], e.get("agent"), e.get("reason"), e.get("resource_arn")))
    for e in run.kind("service_p99"):
        rows["service_p99"].append((run_id, e["ts"], e.get("service"), e.get("sla_p99_ms"), e.get("p99_ms")))
    for e in run.kind("span"):
        rows["spans"].append((run_id, e.get("trace_id"), e.get("span_id"), e.get("parent_id"), e.get("name"),
                              _ns_iso(e.get("start_ns")), _ns_iso(e.get("end_ns")), e.get("duration_ms"),
                              e.get("status"), json.dumps(e.get("attributes") or {})))
    if eval_json:
        rows["evals"].append((run_id, start.get("ts"), eval_json.get("scenario", "live"), eval_json.get("precision"),
                              eval_json.get("recall"), eval_json.get("tp"), eval_json.get("fp"), eval_json.get("fn"),
                              eval_json.get("wrong_decisions", 0), eval_json.get("passed")))
    return rows


def _ns_iso(ns: int | None) -> str | None:
    """Convert nanoseconds since the epoch to an ISO timestamp.

    Args:
        ns: Nanoseconds, or None.

    Returns:
        The UTC ISO timestamp, or None.
    """
    return None if ns is None else datetime.fromtimestamp(ns / 1e9, timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# Traces -> Tempo (OTLP/HTTP, protobuf), keeping the original timestamps
# --------------------------------------------------------------------------- #

def otlp_request(run_id: str, spans: list[dict]) -> bytes:
    """Encode a run's logged spans as an OTLP trace export request.

    Args:
        run_id: Run ID, added as a resource attribute.
        spans: Span events from the run log.

    Returns:
        The serialized protobuf request.
    """
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
    from opentelemetry.proto.trace.v1.trace_pb2 import Span, Status

    def kv(k: str, v: Any) -> KeyValue:
        """Build an OTLP attribute of the right value type.

        Args:
            k: Attribute key.
            v: Attribute value (bool, int, float or anything else as a string).

        Returns:
            The KeyValue.
        """
        if isinstance(v, bool):
            return KeyValue(key=k, value=AnyValue(bool_value=v))
        if isinstance(v, int):
            return KeyValue(key=k, value=AnyValue(int_value=v))
        if isinstance(v, float):
            return KeyValue(key=k, value=AnyValue(double_value=v))
        return KeyValue(key=k, value=AnyValue(string_value=str(v)))

    req = ExportTraceServiceRequest()
    rs = req.resource_spans.add()
    rs.resource.attributes.extend([kv("service.name", "aws-optimizer"), kv("run_id", run_id)])
    ss = rs.scope_spans.add()
    ss.scope.name = "optimizer"
    for s in spans:
        out = Span(trace_id=bytes.fromhex(s["trace_id"]), span_id=bytes.fromhex(s["span_id"]), name=s["name"],
                   start_time_unix_nano=int(s["start_ns"]), end_time_unix_nano=int(s["end_ns"]),
                   kind=Span.SPAN_KIND_INTERNAL)
        if s.get("parent_id"):
            out.parent_span_id = bytes.fromhex(s["parent_id"])
        out.attributes.extend(kv(k, v) for k, v in (s.get("attributes") or {}).items())
        if s.get("status") == "ERROR":
            out.status.code = Status.STATUS_CODE_ERROR
        ss.spans.append(out)
    return req.SerializeToString()


def export_traces(run_id: str, events: list[dict], url: str = OTLP_URL) -> int:
    """Send a run's spans to the local Tempo over OTLP/HTTP.

    Args:
        run_id: Run ID.
        events: The run's log events.
        url: OTLP traces endpoint.

    Returns:
        The number of spans sent.
    """
    spans = [e for e in events if e.get("kind") == "span" and e.get("start_ns") and e.get("end_ns")]
    if not spans:
        return 0
    body = otlp_request(run_id, spans)
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/x-protobuf"})
    with urllib.request.urlopen(req, timeout=5) as resp:  # local Tempo only (127.0.0.1)
        resp.read()
    return len(spans)


# --------------------------------------------------------------------------- #
# Postgres
# --------------------------------------------------------------------------- #

def read_env(path: Path = ENV_FILE) -> dict[str, str]:
    """Read the monitoring stack's generated .env file.

    Args:
        path: The .env file.

    Returns:
        Variable name -> value ({} if the file doesn't exist).
    """
    if not path.exists():
        return {}
    pairs = (line.split("=", 1) for line in path.read_text().splitlines() if "=" in line and not line.startswith("#"))
    return {k.strip(): v.strip() for k, v in pairs}


@contextmanager
def connect() -> Iterator[Any]:
    """Open a connection to the monitoring Postgres.

    Yields:
        The psycopg connection.

    Raises:
        RuntimeError: If monitoring isn't set up.
    """
    import psycopg
    pw = read_env().get("OPTIMIZER_PG_PASSWORD")
    if not pw:
        raise RuntimeError(f"monitoring isn't set up ({ENV_FILE} missing): run `optimizer monitoring up`")
    with psycopg.connect(PG_DSN + f" password={pw}") as conn:
        yield conn


def _insert(cur, table: str, rows: list[tuple]) -> None:
    """Insert rows into a table, if there are any.

    Args:
        cur: Database cursor.
        table: Table name (always one of ours).
        rows: Rows to insert.
    """
    if rows:
        marks = ", ".join(["%s"] * len(rows[0]))
        cur.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)  # table names are ours, not input


def ingest(config: Config, github: bool = False, traces: bool = True) -> dict[str, int]:
    """Load all new runs (and optionally GitHub PR data and traces) into the monitoring DB.

    Args:
        config: Loaded optimizer config.
        github: Also load the agent's PRs and CI results from GitHub.
        traces: Also export spans to Tempo.

    Returns:
        Table name -> number of rows inserted.
    """
    runs_dir, out_dir = config.resolve(config.paths.runs_dir), config.resolve(config.paths.out_dir)
    counts = defaultdict(int)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(SCHEMA)
        cur.execute("SELECT run_id FROM traces_exported")
        exported = {r[0] for r in cur.fetchall()}
        for path in sorted(runs_dir.glob("*.jsonl")):
            events = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
            if not any(e.get("kind") == "run_start" for e in events):
                continue
            run_id = path.stem
            ev_path = out_dir / run_id / "eval.json"
            rows = run_rows(run_id, events, config, json.loads(ev_path.read_text()) if ev_path.exists() else None)
            for table in RUN_TABLES + ("evals",):
                cur.execute(f"DELETE FROM {table} WHERE run_id = %s", (run_id,))
            cur.execute("DELETE FROM runs WHERE run_id = %s", (run_id,))
            for table, table_rows in rows.items():
                _insert(cur, table, table_rows)
                counts[table] += len(table_rows)
            if traces and run_id not in exported and rows["spans"]:
                try:
                    export_traces(run_id, events)
                    cur.execute("INSERT INTO traces_exported VALUES (%s, now())", (run_id,))
                    counts["traces"] += 1
                except OSError as e:  # Tempo down: try again next ingest
                    log.info("traces for %s not exported: %s", run_id, e)

        realized_path = runs_dir / "realized.yaml"
        cur.execute("DELETE FROM realized")
        if realized_path.exists():
            _insert(cur, "realized", [(str(k), float(v)) for k, v in (yaml.safe_load(realized_path.read_text()) or {}).items()])

        if github:
            prs, checks = github_prs(config)
            cur.execute("DELETE FROM agent_prs")
            cur.execute("DELETE FROM pr_checks")
            _insert(cur, "agent_prs", prs)
            _insert(cur, "pr_checks", checks)
            counts["agent_prs"] = len(prs)
        conn.commit()
    return dict(counts)


def record_write_audit(days: int, succeeded: int, denied: int) -> None:
    """Store the result of a CloudTrail write audit.

    Args:
        days: Days the audit covered.
        succeeded: Write calls that succeeded (must be 0).
        denied: Write calls that were denied.
    """
    with connect() as conn, conn.cursor() as cur:
        cur.execute(SCHEMA)
        cur.execute("INSERT INTO write_audits VALUES (now(), %s, %s, %s)", (days, succeeded, denied))
        conn.commit()


def github_prs(config: Config, gh=None) -> tuple[list[tuple], list[tuple]]:
    """Every PR from an optimizer/ branch: state, merge time, whether the apply run
    for its merge commit succeeded, and its CI step results. Read-only, through `gh`.

    Args:
        config: Loaded optimizer config.
        gh: Function that calls a GitHub API path and returns JSON (defaults to `gh api`).

    Returns:
        A tuple of (PR rows, CI check rows).
    """
    gh = gh or (lambda path: json.loads(subprocess.run(["gh", "api", path], check=True, capture_output=True,
                                                         text=True).stdout))
    prs, checks = [], []
    for name in config.github.targets:
        repo = f"{config.github.owner}/{name}"
        for pr in gh(f"repos/{repo}/pulls?state=all&per_page=100"):
            ref = pr["head"]["ref"]
            if not ref.startswith("optimizer/"):
                continue
            applied = None
            if pr.get("merged_at") and pr.get("merge_commit_sha"):
                runs = gh(f"repos/{repo}/actions/workflows/terraform-apply.yml/runs?head_sha={pr['merge_commit_sha']}")
                done = [r for r in runs.get("workflow_runs", []) if r.get("status") == "completed"]
                applied = any(r.get("conclusion") == "success" for r in done) if done else None
            state = "merged" if pr.get("merged_at") else pr["state"]
            prs.append((repo, pr["number"], ref.removeprefix("optimizer/"), state, pr["created_at"],
                        pr.get("merged_at"), applied))
            for c in gh(f"repos/{repo}/commits/{pr['head']['sha']}/check-runs?per_page=100")["check_runs"]:
                step = c["name"].split(" (")[0]
                if step not in ("detect", "comment", "required") and c.get("conclusion") not in (None, "skipped"):
                    checks.append((repo, pr["number"], step, c["conclusion"]))
    return prs, checks


def auto_ingest(config: Config) -> None:
    """After a run: refresh the dashboards if monitoring is set up and running. Never fails.

    Args:
        config: Loaded optimizer config.
    """
    if not ENV_FILE.exists():
        return
    try:
        counts = ingest(config)
        log.info("monitoring: ingested %s", counts)
    except Exception as e:  # monitoring is optional
        log.info("monitoring: skipped ingest (%s); `optimizer monitoring up` to start it", type(e).__name__)


# --------------------------------------------------------------------------- #
# `optimizer monitoring up|down|status`
# --------------------------------------------------------------------------- #

def _ensure_env() -> None:
    """Create the monitoring .env file with random passwords, if missing."""
    if ENV_FILE.exists():
        return
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"{k}={secrets.token_urlsafe(24)}\n"
                   for k in ("OPTIMIZER_PG_PASSWORD", "GRAFANA_DB_PASSWORD", "GRAFANA_ADMIN_PASSWORD"))
    fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# Local monitoring passwords (generated; mode 600). Grafana login: admin / GRAFANA_ADMIN_PASSWORD\n" + body)


def compose(*args: str) -> int:
    """Run docker compose for the monitoring stack.

    Args:
        *args: docker compose arguments.

    Returns:
        The exit code.
    """
    return subprocess.run(["docker", "compose", "-f", str(COMPOSE), "--env-file", str(ENV_FILE), *args]).returncode


def run_monitoring(action: str, config: Config) -> int:
    """Handle `optimizer monitoring up|down|status`.

    Args:
        action: up, down or status.
        config: Loaded optimizer config.

    Returns:
        The exit code.
    """
    if action == "up":
        _ensure_env()
        if rc := compose("up", "-d", "--wait"):
            return rc
        counts = ingest(config)
        print(f"\nIngested: {counts}\nGrafana: http://127.0.0.1:3000  (user admin, password GRAFANA_ADMIN_PASSWORD "
              f"in {ENV_FILE})")
        return 0
    if action == "down":
        return compose("down")  # keeps the data volumes; `docker compose ... down -v` deletes them
    return compose("ps")
