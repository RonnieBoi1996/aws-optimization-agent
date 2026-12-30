"""Grafana dashboards as code: run `uv run python monitoring/grafana/generate.py` after editing.

Writes monitoring/grafana/dashboards/*.json, which Grafana loads at start (and
re-reads every few seconds). Edit the SQL here, never in the Grafana UI: UI edits
are disabled so the repo stays the source of truth.

Tables come from `optimizer ingest` (src/optimizer/observability/monitoring.py SCHEMA). Every
panel leaves replay evals out unless it's about evals.
"""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

OUT = Path(__file__).parent / "dashboards"
PG = {"type": "grafana-postgresql-datasource", "uid": "optimizer-pg"}
LIVE = "r.mode IS DISTINCT FROM 'replay'"  # real runs only (local + scheduled CI)


class Layout:
    """Places panels left to right in a 24-column grid."""

    def __init__(self):
        """Start an empty dashboard grid."""
        self.x = self.y = self.row_h = 0
        self.panels: list[dict] = []
        self.next_id = 1

    def add(self, panel: dict, w: int, h: int) -> None:
        """Place a panel on the 24-column grid, wrapping to a new line when full.

        Args:
            panel: The panel dict (id and gridPos are set here).
            w: Width in grid columns.
            h: Height in grid rows.
        """
        if self.x + w > 24:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        panel.update(id=self.next_id, gridPos={"x": self.x, "y": self.y, "w": w, "h": h})
        self.next_id += 1
        self.x, self.row_h = self.x + w, max(self.row_h, h)
        self.panels.append(panel)

    def row(self, title: str) -> None:
        """Start a new titled row.

        Args:
            title: Row title.
        """
        self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        self.add({"type": "row", "title": title, "collapsed": False, "panels": []}, 24, 1)
        self.x, self.y, self.row_h = 0, self.y + 1, 0


def _panel(kind: str, title: str, sql: str | list[str], fmt: str, unit: str | None = None,
           description: str = "", **extra) -> dict:
    """Build a panel that queries the Postgres datasource.

    Args:
        kind: Grafana panel type.
        title: Panel title.
        sql: SQL query, or one query per series.
        fmt: Query format: table or time_series.
        unit: Grafana unit for values.
        description: Panel description.
        **extra: Extra panel keys, e.g. options.

    Returns:
        The panel dict.
    """
    sqls = [sql] if isinstance(sql, str) else sql
    p = {"type": kind, "title": title, "description": description, "datasource": PG,
         "targets": [{"refId": chr(65 + i), "datasource": PG, "rawSql": " ".join(q.split()), "format": fmt,
                      "rawQuery": True, "editorMode": "code"} for i, q in enumerate(sqls)],
         "fieldConfig": {"defaults": {"unit": unit} if unit else {}, "overrides": []}, "options": {}}
    p.update(extra)
    return p


def stat(title, sql, unit=None, description="", thresholds=None):
    """Build a single-value stat panel.

    Args:
        title: Panel title.
        sql: SQL query (or queries).
        unit: Grafana unit.
        description: Panel description.
        thresholds: Color thresholds, if any.

    Returns:
        The panel dict.
    """
    p = _panel("stat", title, sql, "table", unit, description,
               options={"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "colorMode": "value", "graphMode": "none", "textMode": "value"})
    if thresholds:
        p["fieldConfig"]["defaults"]["thresholds"] = {"mode": "absolute", "steps": thresholds}
        p["fieldConfig"]["defaults"]["color"] = {"mode": "thresholds"}
    return p


def series(title, sql, unit=None, description="", stack=False, bars=False):
    """Build a time-series panel.

    Args:
        title: Panel title.
        sql: SQL query (or queries).
        unit: Grafana unit.
        description: Panel description.
        stack: Stack the series.
        bars: Draw bars instead of lines.

    Returns:
        The panel dict.
    """
    custom = {"drawStyle": "bars" if bars else "line", "pointSize": 6, "showPoints": "always",
              "stacking": {"mode": "normal" if stack else "none"}, "fillOpacity": 40 if bars else 10}
    p = _panel("timeseries", title, sql, "time_series", unit, description)
    p["fieldConfig"]["defaults"]["custom"] = custom
    return p


def table(title, sql, description="", links: dict | None = None):
    """Build a table panel.

    Args:
        title: Panel title.
        sql: SQL query (or queries).
        description: Panel description.
        links: Column name -> link URL template.

    Returns:
        The panel dict.
    """
    p = _panel("table", title, sql, "table", None, description, options={"showHeader": True})
    for field, url in (links or {}).items():
        p["fieldConfig"]["overrides"].append({"matcher": {"id": "byName", "options": field},
                                              "properties": [{"id": "links", "value": [{"title": "Open trace", "url": url}]}]})
    return p


def bar(title, sql, unit=None, description=""):
    """Build a horizontal bar chart panel.

    Args:
        title: Panel title.
        sql: SQL query (or queries).
        unit: Grafana unit.
        description: Panel description.

    Returns:
        The panel dict.
    """
    return _panel("barchart", title, sql, "table", unit, description,
                  options={"orientation": "horizontal", "showValue": "auto", "xField": None})


def dashboard(uid: str, title: str, layout: Layout, description: str) -> dict:
    """Wrap laid-out panels into a dashboard.

    Args:
        uid: Dashboard UID (also the file name).
        title: Dashboard title.
        layout: The laid-out panels.
        description: Dashboard description.

    Returns:
        The dashboard JSON as a dict.
    """
    return {"uid": uid, "title": title, "description": description, "tags": ["optimizer"], "editable": False,
            "schemaVersion": 39, "time": {"from": "now-30d", "to": "now"}, "refresh": "",
            "timezone": "browser", "panels": layout.panels}


def trace_link() -> str:
    """Grafana Explore on the Tempo datasource for the trace in this table cell.

    Returns:
        The link URL template.
    """
    panes = {"a": {"datasource": "optimizer-tempo", "queries": [
        {"refId": "A", "datasource": {"type": "tempo", "uid": "optimizer-tempo"}, "queryType": "traceql",
         "query": "TRACEID"}], "range": {"from": "now-90d", "to": "now"}}}
    return "/explore?schemaVersion=1&orgId=1&panes=" + urllib.parse.quote(json.dumps(panes)).replace(
        "TRACEID", "${__value.raw}")


# --------------------------------------------------------------------------- #
# 1. Overview: money in, money out
# --------------------------------------------------------------------------- #

def overview() -> dict:
    """Build the Overview dashboard: savings, model cost and run outcomes.

    Returns:
        The dashboard dict.
    """
    L = Layout()
    L.row("Savings vs what the agents cost")
    L.add(stat("Approved savings (estimated)", f"""
        SELECT coalesce(-sum(monthly_cost_delta_usd), 0) FROM v_latest_proposal
        WHERE final_status = 'approved' AND monthly_cost_delta_usd < 0""", "currencyUSD",
        "Monthly savings of the latest approved proposal per resource (by a rule or by you). Not yet applied."), 5, 4)
    L.add(stat("Applied savings (estimated)", """
        SELECT coalesce(-sum(monthly_cost_delta_usd), 0) FROM v_applied WHERE monthly_cost_delta_usd < 0""",
        "currencyUSD", "Agent PRs that were merged and whose apply succeeded (`optimizer ingest --github`)."), 5, 4)
    L.add(stat("Realized savings (bill)", "SELECT coalesce(-sum(usd_month), 0) FROM realized", "currencyUSD",
               "What you recorded in runs/realized.yaml after checking the bill."), 5, 4)
    L.add(stat("Agent spend, last 30 days", """
        SELECT coalesce(sum(est_usd), 0) FROM runs WHERE started_at > now() - interval '30 days'""",
        "currencyUSD", "All model spend: real runs and replay evals."), 4, 4)
    L.add(stat("Net savings / month", """
        SELECT (SELECT coalesce(-sum(monthly_cost_delta_usd), 0) FROM v_applied WHERE monthly_cost_delta_usd < 0)
             - (SELECT coalesce(sum(est_usd), 0) FROM runs WHERE started_at > now() - interval '30 days')""",
        "currencyUSD", "Applied savings per month minus the last 30 days of agent spend. Below 0 = the agents cost "
        "more than they save so far.", thresholds=[{"color": "red", "value": None}, {"color": "green", "value": 0}]), 5, 4)

    L.row("Runs")
    L.add(stat("Runs (period)", f"SELECT count(*) FROM runs r WHERE {LIVE} AND $__timeFilter(r.started_at)"), 4, 4)
    L.add(stat("Run failure rate", f"""
        SELECT coalesce(avg((status = 'failed')::int), 0) FROM runs r WHERE {LIVE} AND $__timeFilter(r.started_at)""",
        "percentunit", thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 0.0001}]), 4, 4)
    L.add(stat("Agent write calls (must be 0)", """
        SELECT succeeded FROM write_audits ORDER BY checked_at DESC LIMIT 1""", None,
        "Writes by optimizer-agent-read that SUCCEEDED, from the latest `optimizer audit-writes`.",
        thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]), 4, 4)
    L.add(stat("Pending escalations", """
        SELECT count(*) FROM v_latest_proposal WHERE final_status = 'pending'""", None,
        "Escalated proposals nobody has decided yet (scheduled runs have no gate)."), 4, 4)
    L.add(stat("Tokens (period)", f"""
        SELECT coalesce(sum(input_tokens + cache_write_tokens + cache_read_tokens + output_tokens), 0)
        FROM llm_calls l JOIN runs r USING (run_id) WHERE $__timeFilter(r.started_at)""", "short"), 4, 4)
    L.add(stat("Mean cost per real run", f"""
        SELECT avg(est_usd) FROM runs r WHERE {LIVE} AND $__timeFilter(r.started_at)""", "currencyUSD"), 4, 4)

    L.add(series("Model spend per run", """
        SELECT r.started_at AS time, coalesce(r.mode, '?') AS metric, r.est_usd AS value
        FROM runs r WHERE $__timeFilter(r.started_at) ORDER BY 1""", "currencyUSD", bars=True), 12, 8)
    L.add(series("Tokens per run, by agent", """
        SELECT r.started_at AS time, l.agent AS metric,
               sum(l.input_tokens + l.cache_write_tokens + l.cache_read_tokens + l.output_tokens) AS value
        FROM llm_calls l JOIN runs r USING (run_id) WHERE $__timeFilter(r.started_at)
        GROUP BY r.started_at, l.agent ORDER BY 1""", "short", stack=True, bars=True), 12, 8)
    L.add(table("Recent runs", """
        SELECT r.started_at AS "started", r.run_id, coalesce(r.mode, '') AS mode, r.host, r.status,
               round(r.est_usd, 4) AS "usd", r.trace_id AS "trace"
        FROM runs r WHERE $__timeFilter(r.started_at) ORDER BY r.started_at DESC LIMIT 50""",
        "Click a trace ID to open the whole run in Tempo.", links={"trace": trace_link()}), 24, 9)
    return dashboard("optimizer-overview", "Optimizer: overview", L,
                     "Savings, agent spend and run health. Data: `optimizer ingest` (runs on its own after every run).")


# --------------------------------------------------------------------------- #
# 2. Agents: tokens, loops, time, tools, cache
# --------------------------------------------------------------------------- #

def agents() -> dict:
    """Build the Agents dashboard: per-agent turns, tokens, cache and duration.

    Returns:
        The dashboard dict.
    """
    L = Layout()
    L.row("Per agent, per run")
    L.add(series("Loops (model turns) per agent", f"""
        SELECT r.started_at AS time, a.agent AS metric, a.turns AS value
        FROM agent_runs a JOIN runs r USING (run_id) WHERE {LIVE} AND $__timeFilter(r.started_at) AND a.turns IS NOT NULL
        ORDER BY 1""", "short"), 12, 8)
    L.add(series("Time to finish per agent", f"""
        SELECT r.started_at AS time, a.agent AS metric, a.duration_s AS value
        FROM agent_runs a JOIN runs r USING (run_id) WHERE {LIVE} AND $__timeFilter(r.started_at) AND a.duration_s IS NOT NULL
        ORDER BY 1""", "s"), 12, 8)
    L.add(series("Prompt-cache hit ratio per agent", """
        SELECT r.started_at AS time, l.agent AS metric,
               sum(l.cache_read_tokens)::numeric
               / nullif(sum(l.input_tokens + l.cache_write_tokens + l.cache_read_tokens), 0) AS value
        FROM llm_calls l JOIN runs r USING (run_id) WHERE $__timeFilter(r.started_at)
        GROUP BY r.started_at, l.agent ORDER BY 1""", "percentunit"), 12, 8)
    L.add(series("Model cost per agent per run", """
        SELECT r.started_at AS time, l.agent AS metric, sum(l.est_usd) AS value
        FROM llm_calls l JOIN runs r USING (run_id) WHERE $__timeFilter(r.started_at)
        GROUP BY r.started_at, l.agent ORDER BY 1""", "currencyUSD", stack=True, bars=True), 12, 8)
    L.add(table("How agents finished", f"""
        SELECT a.agent, a.stop AS "finished by", count(*) AS runs, round(avg(a.turns), 1) AS "avg turns",
               round(avg(a.duration_s), 1) AS "avg seconds", round(avg(a.tool_calls), 1) AS "avg tool calls"
        FROM agent_runs a JOIN runs r USING (run_id) WHERE {LIVE} AND $__timeFilter(r.started_at)
        GROUP BY 1, 2 ORDER BY 1, 3 DESC""",
        "'submitted' is normal. max_turns, no_tool_call, refusal or error mean the agent gave up or broke."), 12, 8)
    L.add(table("Model calls: latency and stop reasons", """
        SELECT l.agent, l.model, l.stop_reason, count(*) AS calls,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY l.duration_ms)::numeric / 1000, 1) AS "p50 s",
               round(percentile_cont(0.95) WITHIN GROUP (ORDER BY l.duration_ms)::numeric / 1000, 1) AS "p95 s"
        FROM llm_calls l JOIN runs r USING (run_id) WHERE $__timeFilter(r.started_at)
        GROUP BY 1, 2, 3 ORDER BY 1, 4 DESC"""), 12, 8)

    L.row("Tools")
    L.add(bar("Tool invocations", """
        SELECT t.tool, count(*) AS calls FROM tool_calls t JOIN runs r USING (run_id)
        WHERE $__timeFilter(r.started_at) GROUP BY 1 ORDER BY 2 DESC""", "short"), 10, 10)
    L.add(table("Tools: speed, errors and prompt size", """
        SELECT t.agent, t.tool, count(*) AS calls, sum(t.is_error::int) AS errors,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY t.duration_ms)::numeric) AS "p50 ms",
               round(percentile_cont(0.95) WITHIN GROUP (ORDER BY t.duration_ms)::numeric) AS "p95 ms",
               round(avg(t.result_chars)) AS "avg result chars"
        FROM tool_calls t JOIN runs r USING (run_id) WHERE $__timeFilter(r.started_at)
        GROUP BY 1, 2 ORDER BY 3 DESC""",
        "Big results are the main driver of prompt cost; errors usually mean missing permissions or AWS throttling."), 14, 10)
    return dashboard("optimizer-agents", "Optimizer: agents", L,
                     "Per agent: loops, time, tokens, cost, cache hits, tool use.")


# --------------------------------------------------------------------------- #
# 3. Latency per service
# --------------------------------------------------------------------------- #

def latency() -> dict:
    """Build the Latency dashboard: P99 per service and per resource.

    Returns:
        The dashboard dict.
    """
    L = Layout()
    L.add(series("P99 per service (measured every run)", [
        """SELECT s.ts AS time, s.service AS metric, s.p99_ms AS value
           FROM service_p99 s WHERE $__timeFilter(s.ts) AND s.p99_ms IS NOT NULL ORDER BY 1""",
        """SELECT s.ts AS time, s.service || ' SLA' AS metric, s.sla_p99_ms AS value
           FROM service_p99 s WHERE $__timeFilter(s.ts) ORDER BY 1"""], "ms",
        "Worst component P99 (Lambda Duration or ALB) per service, over the last day, recorded in code on every "
        "real run. Dashed-style lines ending in 'SLA' are the targets."), 24, 10)
    L.add(table("Latency by service", """
        WITH snaps AS (
          SELECT service, sla_p99_ms, p99_ms, ts,
                 row_number() OVER (PARTITION BY service ORDER BY ts DESC) AS newest,
                 row_number() OVER (PARTITION BY service ORDER BY ts) AS oldest
          FROM service_p99 WHERE $__timeFilter(ts) AND p99_ms IS NOT NULL),
        est AS (
          SELECT service, sum(p99_delta_ms) AS est_ms FROM v_latest_proposal
          WHERE agent = 'latency' AND final_status = 'approved' GROUP BY service),
        applied AS (
          SELECT service, sum(p99_delta_ms) AS applied_ms FROM v_applied WHERE agent = 'latency' GROUP BY service)
        SELECT n.service, n.sla_p99_ms AS "SLA ms", round(n.p99_ms, 1) AS "P99 now ms",
               round(n.sla_p99_ms - n.p99_ms, 1) AS "headroom ms",
               round(n.p99_ms - o.p99_ms, 1) AS "measured change ms (period)",
               round(e.est_ms, 1) AS "approved fixes, est. ms", round(a.applied_ms, 1) AS "applied fixes, est. ms"
        FROM snaps n JOIN snaps o ON o.service = n.service AND o.oldest = 1
        LEFT JOIN est e ON e.service = n.service LEFT JOIN applied a ON a.service = n.service
        WHERE n.newest = 1 ORDER BY n.service""",
        "Negative change = faster. Estimated reductions come from the Latency agent's approved/applied proposals; "
        "compare them with the measured change."), 24, 8)
    return dashboard("optimizer-latency", "Optimizer: latency by service", L,
                     "Service P99 vs SLA over time, and what the Latency agent changed.")


# --------------------------------------------------------------------------- #
# 4. Quality and safety
# --------------------------------------------------------------------------- #

def quality() -> dict:
    """Build the Quality dashboard: eval precision/recall, validation and CI outcomes.

    Returns:
        The dashboard dict.
    """
    L = Layout()
    L.row("Agent quality (evals)")
    L.add(series("Replay eval: precision and recall per scenario", [
        """SELECT e.ts AS time, e.scenario || ' precision' AS metric, e.precision AS value
           FROM evals e WHERE $__timeFilter(e.ts) AND e.precision IS NOT NULL ORDER BY 1""",
        """SELECT e.ts AS time, e.scenario || ' recall' AS metric, e.recall AS value
           FROM evals e WHERE $__timeFilter(e.ts) AND e.recall IS NOT NULL ORDER BY 1"""], "percentunit",
        "From `optimizer eval --replay` and live `optimizer eval`. A drop means the agents changed for the worse."), 14, 8)
    L.add(table("Eval runs", """
        SELECT e.ts AS time, e.scenario, e.tp, e.fp, e.fn, e.wrong_decisions AS "wrong rule", e.passed
        FROM evals e WHERE $__timeFilter(e.ts) ORDER BY e.ts DESC LIMIT 30"""), 10, 8)

    L.row("Decisions")
    L.add(table("Acceptance per agent", f"""
        SELECT split_part(d.proposal_id, '-', 1) AS agent, count(*) AS decided,
               round(avg((d.final_status = 'approved')::int) * 100) AS "approved %",
               sum((d.final_status = 'dropped')::int) AS dropped, sum((d.final_status = 'rejected')::int) AS rejected,
               sum((d.final_status = 'pending')::int) AS pending
        FROM decisions d JOIN runs r USING (run_id) WHERE {LIVE} AND $__timeFilter(r.started_at) GROUP BY 1"""), 8, 7)
    L.add(table("Your overrides per rule", f"""
        SELECT d.rule, count(*) AS "you decided", sum(d.override::int) AS overrides,
               round(avg(d.override::int) * 100) AS "override %"
        FROM decisions d JOIN runs r USING (run_id)
        WHERE {LIVE} AND d.human_choice IS NOT NULL AND d.human_choice <> 'snooze' AND $__timeFilter(r.started_at)
        GROUP BY 1 ORDER BY 1""", "A high override rate on a rule means its thresholds need tuning."), 8, 7)
    L.add(table("Rule outcomes", f"""
        SELECT d.rule, d.outcome, count(*) AS n FROM decisions d JOIN runs r USING (run_id)
        WHERE {LIVE} AND $__timeFilter(r.started_at) GROUP BY 1, 2 ORDER BY 1, 3 DESC"""), 8, 7)
    L.add(table("Waiting for you (pending escalations)", """
        SELECT p.ts AS proposed, p.agent, p.service, split_part(p.resource_arn, ':', 6) AS resource, p.rule,
               round(extract(epoch FROM now() - p.ts) / 86400) AS "age days"
        FROM v_latest_proposal p WHERE p.final_status = 'pending' ORDER BY p.ts"""), 24, 7)

    L.row("Safety and pipeline")
    L.add(stat("Agent write calls (must be 0)", "SELECT succeeded FROM write_audits ORDER BY checked_at DESC LIMIT 1",
               thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]), 4, 5)
    L.add(stat("Denied write attempts", "SELECT denied FROM write_audits ORDER BY checked_at DESC LIMIT 1",
               description="Blocked, but something tried. The 4 on 2026-11-25 were the M1 boundary test.",
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 5)
    L.add(stat("Invented / deleted ARNs", f"""
        SELECT count(*) FROM validation_failures v JOIN runs r USING (run_id)
        WHERE {LIVE} AND v.reason LIKE '%not found%' AND $__timeFilter(r.started_at)""",
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 5)
    L.add(stat("Protected resources proposed (R1)", f"""
        SELECT (SELECT count(*) FROM decisions d JOIN runs r USING (run_id)
                WHERE {LIVE} AND d.rule = 'R1' AND $__timeFilter(r.started_at))
             + (SELECT count(*) FROM validation_failures v JOIN runs r USING (run_id)
                WHERE {LIVE} AND v.reason LIKE 'protected%' AND $__timeFilter(r.started_at))""",
               description="Should stay 0: an agent proposing a protected resource ignored its instructions.",
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 5)
    L.add(stat("Agent errors", f"""
        SELECT count(*) FROM agent_runs a JOIN runs r USING (run_id)
        WHERE {LIVE} AND a.failed AND $__timeFilter(r.started_at)""",
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 5)
    L.add(stat("Validation failure rate", f"""
        SELECT (SELECT count(*) FROM validation_failures v JOIN runs r USING (run_id)
                WHERE {LIVE} AND $__timeFilter(r.started_at))::numeric
             / nullif((SELECT count(*) FROM validation_failures v JOIN runs r USING (run_id)
                       WHERE {LIVE} AND $__timeFilter(r.started_at))
                    + (SELECT count(*) FROM proposals p JOIN runs r USING (run_id)
                       WHERE {LIVE} AND $__timeFilter(r.started_at)), 0)""", "percentunit"), 4, 5)
    L.add(table("Agent PRs", """
        SELECT a.created_at AS opened, a.repo, a.number AS pr, a.state, a.merged_at AS merged, a.applied,
               a.proposal_id FROM agent_prs a ORDER BY a.created_at DESC""",
        "From `optimizer ingest --github`."), 14, 7)
    L.add(table("CI failures per step (agent PRs)", """
        SELECT step, count(*) AS runs, sum((conclusion NOT IN ('success', 'neutral'))::int) AS failed
        FROM pr_checks GROUP BY 1 ORDER BY 3 DESC, 1"""), 10, 7)
    L.add(table("Validation failures", f"""
        SELECT v.ts AS time, v.agent, v.reason FROM validation_failures v JOIN runs r USING (run_id)
        WHERE {LIVE} AND $__timeFilter(r.started_at) ORDER BY v.ts DESC LIMIT 50"""), 24, 7)
    return dashboard("optimizer-quality", "Optimizer: quality and safety", L,
                     "Eval scores, decisions and overrides, safety signals that must stay at 0, agent PR pipeline.")


def main() -> None:
    """Write every dashboard's JSON to the provisioning folder."""
    OUT.mkdir(parents=True, exist_ok=True)
    for d in (overview(), agents(), latency(), quality()):
        (OUT / f"{d['uid']}.json").write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {d['uid']}.json ({len(d['panels'])} panels)")


if __name__ == "__main__":
    main()
