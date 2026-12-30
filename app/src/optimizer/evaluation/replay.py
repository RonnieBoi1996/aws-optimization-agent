"""`optimizer eval --replay`: run the real agents on recorded AWS data. No AWS at all.

Why: the live sandbox eval needs real resources and up to two days of metrics
per cycle. Most of what we want to test is the model's judgement given the
data ("propose this volume, skip that one because of the post-mortem"), and
that doesn't need live AWS. A replay scenario fixes the data, so every run sees
identical inputs and a changed result means the agent changed.

What's real and what's recorded:
  real      the model, prompts, graph, context/ docs, validation, protections, scoring
  recorded  what the aws-insights tools return, the account's tags, which ARNs exist

The recorded outputs go through the same build_server as live runs, so the tool
names and descriptions the model sees are byte-identical. What replay can't
catch is AWS behaving differently from what we recorded (e.g. Compute Optimizer
sizing for peak CPU): that's what the occasional live run is for.

A scenario is one YAML file in evals/replay/ (format in evals/replay/README.md).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from optimizer.core.config import ACCOUNT_ID_ENV, PROJECT_ROOT, Config
from optimizer.evaluation.live import (EVAL_TAG, FIXTURE_TYPES, SANDBOX_TAG, Case, EvalResult, SandboxInventory,
                             Seeded, render, score)

log = logging.getLogger(__name__)

SCENARIO_DIR = PROJECT_ROOT / "evals" / "replay"
FAKE_ACCOUNT = "111122223333"  # AWS's documentation account ID; never a real one (public repo)

# The tools whose output depends on an argument; the scenario keys outputs by it.
KEYED_ARG = {"get_role_permissions": "role_arn", "get_unused_permissions": "role_arn",
             "get_p99_by_service": "service", "get_lambda_cold_starts": "function", "get_rds_top_waits": "db_id"}
# Computed, not recorded: the agent validates a policy it just wrote, which can't be recorded.
COMPUTED = {"get_policy_validation"}
TOOL_NAMES = {
    "cost": {"get_idle_ec2", "get_unattached_ebs", "get_rightsizing_recommendations", "get_lambda_rightsizing",
             "get_storage_class_candidates", "get_cost_by_service"},
    "iam": {"list_roles_summary", "get_role_permissions", "get_policy_validation", "get_unused_permissions"},
    "latency": {"get_p99_by_service", "get_lambda_cold_starts", "get_rds_top_waits"},
}


# --------------------------------------------------------------------------- #
# Scenario files
# --------------------------------------------------------------------------- #

class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    id: str = Field(pattern=r"^[a-z0-9-]+$")
    description: str
    account_id: str = Field(default=FAKE_ACCOUNT, pattern=r"^\d{12}$")
    region: str = "eu-west-1"
    agents: list[Literal["cost", "iam", "latency"]] = ["cost", "iam"]
    context_dir: str = "context"            # relative to the repo root
    resources: dict[str, dict[str, str]]    # ARN -> tags. Every ARN listed "exists".
    tools: dict[str, Any]                   # tool name -> output, or {"by_arg": {value: output}}
    cases: list[Case]
    ledger: list[dict] = []                 # decision ledger entries (ledger.Entry), for rule R0

    @field_validator("tools")
    @classmethod
    def _known_tools(cls, v: dict) -> dict:
        """Validate that recorded tool outputs are for real, non-computed tools.

        Args:
            v: Tool name -> recorded output.

        Returns:
            The value, unchanged.

        Raises:
            ValueError: For unknown or computed tools.
        """
        known = set().union(*TOOL_NAMES.values())
        if unknown := set(v) - known:
            raise ValueError(f"unknown tools: {sorted(unknown)}")
        if computed := set(v) & COMPUTED:
            raise ValueError(f"{sorted(computed)} is computed during replay, don't record it")
        return v


# {{now}}, {{now-14d}}, {{now-6h}}: times relative to when the replay runs, so a
# scenario written today still looks current next month (validation rejects
# evidence dated in the future, and the agent sees the current time).
_TIME = re.compile(r"\{\{now(?:-(\d+)([dh]))?\}\}")


def _expand_times(obj: Any, now: datetime) -> Any:
    """Replace {{now}}, {{now-Nd}} and {{now-Nh}} placeholders with real timestamps.

    Args:
        obj: A string, dict, list or other value from the scenario.
        now: The time to count back from.

    Returns:
        The same structure with placeholders expanded.
    """
    if isinstance(obj, str):
        def sub(m: re.Match) -> str:
            """Turn one placeholder match into an ISO timestamp.

            Args:
                m: The regex match.

            Returns:
                The ISO timestamp.
            """
            n, unit = m.group(1), m.group(2)
            delta = timedelta(days=int(n)) if unit == "d" else timedelta(hours=int(n)) if unit == "h" else timedelta()
            return (now - delta).isoformat()
        return _TIME.sub(sub, obj)
    if isinstance(obj, dict):
        return {k: _expand_times(v, now) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_times(v, now) for v in obj]
    return obj


def load_scenario(path: Path, now: datetime | None = None) -> Scenario:
    """Load and validate a replay scenario, applying `extends` and time placeholders.

    Args:
        path: Scenario YAML file.
        now: Time for placeholders (defaults to now).

    Returns:
        The scenario.

    Raises:
        ValueError: If cases and resource tags don't line up.
    """
    now = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    if base := raw.pop("extends", None):
        # Reuse another scenario's account (resources, tools); this file's keys replace its keys.
        with open(path.parent / f"{base}.yaml", encoding="utf-8") as f:
            raw = {**yaml.safe_load(f), **raw}
    sc = Scenario.model_validate(_expand_times(raw, now))
    from optimizer.arbitration.ledger import Entry
    for e in sc.ledger:
        Entry.model_validate(e)  # a typo in the ledger fails here, before any money is spent
    # The agent must never see the answer. Live tools strip eval_case (IAC_TAG_KEYS);
    # a hand-written output could leak it, so refuse.
    if EVAL_TAG in json.dumps(sc.tools):
        raise ValueError(f"{path}: tool outputs mention '{EVAL_TAG}'; that gives the answer away")
    case_tags = {t[EVAL_TAG] for t in sc.resources.values() if EVAL_TAG in t}
    if missing := {c.id for c in sc.cases} - case_tags:
        raise ValueError(f"{path}: cases with no resource tagged {EVAL_TAG}=<id>: {sorted(missing)}")
    if extra := {t for t in case_tags if t not in {c.id for c in sc.cases}}:
        raise ValueError(f"{path}: resources tagged with unknown cases: {sorted(extra)}")
    if bad := [c.id for c in sc.cases if c.agent not in sc.agents]:
        raise ValueError(f"{path}: cases for agents this scenario doesn't run: {bad}")
    return sc


def scenario_paths(names: list[str] | None = None) -> list[Path]:
    """List the replay scenario files, optionally filtered by name.

    Args:
        names: Scenario names (file stems), or None for all.

    Returns:
        The scenario paths.

    Raises:
        RuntimeError: If a name doesn't exist.
    """
    paths = sorted(SCENARIO_DIR.glob("*.yaml"))
    if names:
        by_id = {p.stem: p for p in paths}
        if unknown := [n for n in names if n not in by_id]:
            raise RuntimeError(f"no scenario named {unknown} in {SCENARIO_DIR} (have: {sorted(by_id)})")
        paths = [by_id[n] for n in names]
    if not paths:
        raise RuntimeError(f"no scenarios in {SCENARIO_DIR}")
    return paths


# --------------------------------------------------------------------------- #
# The replay backend: same method names as LiveCostTools / LiveIamTools
# --------------------------------------------------------------------------- #

class _NoFindingsAnalyzer:
    """Stand-in for Access Analyzer's ValidatePolicy: no findings. Our own
    breadth check (the part that actually flags wildcards) still runs for real."""

    def validate_policy(self, **_: Any) -> dict:
        """Stand-in Access Analyzer: every policy validates clean.

        Args:
            **_: Ignored.

        Returns:
            A response with no findings.
        """
        return {"findings": []}


class ReplayTools:
    def __init__(self, scenario: Scenario):
        """Create the replay tool backend.

        Args:
            scenario: Scenario whose recorded tool outputs are served.
        """
        self.scenario = scenario

    def get_policy_validation(self, policy_json: str, policy_type: str) -> dict:
        """Run the real policy validation offline, with no Access Analyzer findings.

        Args:
            policy_json: The policy document as a JSON string.
            policy_type: Access Analyzer policy type.

        Returns:
            The tool result dict.
        """
        from optimizer.agents.iam.tools import IamClients, get_policy_validation
        return get_policy_validation(IamClients(iam=None, access_analyzer=_NoFindingsAnalyzer()),
                                     policy_json, policy_type)

    def __getattr__(self, tool: str):
        """Serve any other tool from the scenario's recorded outputs.

        Args:
            tool: Tool name.

        Returns:
            A function that returns the recorded output for that tool.

        Raises:
            AttributeError: For private names.
        """
        if tool.startswith("_"):
            raise AttributeError(tool)

        def reply(**kwargs: Any) -> dict:
            """Return the recorded output, picking by argument when recorded per argument.

            Args:
                **kwargs: The tool call's arguments.

            Returns:
                The recorded output.

            Raises:
                RuntimeError: If there is no recording (like AWS's not-found error).
            """
            if tool not in self.scenario.tools:
                raise RuntimeError(f"replay scenario '{self.scenario.id}' has no recorded output for {tool}")
            out = self.scenario.tools[tool]
            if isinstance(out, dict) and "by_arg" in out:
                key = kwargs.get(KEYED_ARG.get(tool, ""))
                if key in out["by_arg"]:
                    return out["by_arg"][key]
                if "default" in out:  # e.g. a service with nothing tagged: the live tool returns an empty list
                    return out["default"]
                # What the live tool does for a resource that doesn't exist: an AWS error.
                raise RuntimeError(f"NoSuchEntity: {key} not found")
            return out
        return reply


def replay_servers(scenario: Scenario) -> dict[str, Any]:
    """Build in-process MCP servers that serve the scenario's recordings.

    Args:
        scenario: The scenario.

    Returns:
        Agent name -> MCP server, for the scenario's agents.
    """
    from optimizer.agents.cost import server as cost_server
    from optimizer.agents.iam import server as iam_server
    from optimizer.agents.latency import server as latency_server
    tools = ReplayTools(scenario)
    builders = {"cost": cost_server.build_server, "iam": iam_server.build_server,
                "latency": latency_server.build_server}
    return {a: builders[a](tools) for a in scenario.agents}


def inventory(scenario: Scenario) -> SandboxInventory:
    """Same shape as evals.find_seeded, from the scenario instead of AWS.
    created=None: data age doesn't apply, the recorded data is whatever it is.

    Args:
        scenario: The scenario.

    Returns:
        The inventory: case ID -> resource, and every sandbox ARN.
    """
    by_case = {t[EVAL_TAG]: Seeded(arn=a, created=None) for a, t in scenario.resources.items()
               if EVAL_TAG in t and any(k in a for k in FIXTURE_TYPES)}
    sandbox = {a for a, t in scenario.resources.items() if t.get(SANDBOX_TAG[0]) == SANDBOX_TAG[1]}
    return SandboxInventory(by_case=by_case, sandbox_arns=sandbox | {s.arn for s in by_case.values()})


# --------------------------------------------------------------------------- #
# Running
# --------------------------------------------------------------------------- #

def run_scenario(config: Config, scenario: Scenario, client: Any = None,
                 reviewer: Any = None) -> tuple[EvalResult, float]:
    """One run of the graph on the scenario, scored. Returns (result, est. USD).
    `client`: a stand-in Anthropic client for tests; normally the real one.
    `reviewer`: answer escalations through the real human gate (`--gate`); default: no gate.

    Args:
        config: Loaded optimizer config.
        scenario: The scenario to run.
        client: Stand-in Anthropic client.
        reviewer: Reviewer for escalations.

    Returns:
        A tuple of (eval result, estimated model cost in USD).
    """
    from optimizer.core.llm import LLM
    from optimizer.observability.logs import RunLog, new_run_id
    from optimizer.agent_orchestration.graph import Runtime, build_graph

    cfg = config.model_copy(update={
        "aws": config.aws.model_copy(update={"account_id": scenario.account_id, "region": scenario.region}),
        "agents": list(scenario.agents),
        "paths": config.paths.model_copy(update={"context_dir": scenario.context_dir}),
    })
    run_id = new_run_id()
    run_log = RunLog(cfg.resolve(cfg.paths.runs_dir), run_id)
    llm = LLM(cfg, run_log=run_log, client=client)
    from optimizer.arbitration.ledger import Entry
    rt = Runtime(config=cfg, llm=llm, run_log=run_log, tagging=None,
                 exists=lambda arn: arn in scenario.resources,
                 mcp_servers=replay_servers(scenario), tag_map=scenario.resources,
                 load_ledger=lambda: [Entry.model_validate(e) for e in scenario.ledger])
    run_log.event("run_start", mode="replay", scenario=scenario.id, agents=cfg.agents, synthesize=False)
    if reviewer is None:
        from optimizer.observability.tracing import attach_run_log, tracer
        attach_run_log(run_log)
        with tracer.start_as_current_span("run", attributes={"run_id": run_id, "scenario": scenario.id}):
            final = asyncio.run(build_graph(rt).ainvoke({"run_id": run_id}))
    else:
        from optimizer.agent_orchestration.run import drive
        rt.gate = True
        db = cfg.resolve(cfg.paths.runs_dir) / "replay-checkpoints.sqlite"
        final = asyncio.run(drive(rt, run_id, {"run_id": run_id, "options": {}}, reviewer, db))
        if final is None:
            raise RuntimeError("stopped at the gate. Replay runs can't be resumed (the tool "
                               "servers live in this process); run it again")
    run_log.event("run_end", usage=llm.usage.as_dict(), proposals=len(final["proposals"]))

    arn_of = {p["id"]: p["resource_arn"] for p in final["proposals"]}
    for d in final.get("decisions", []):  # what the rules did with each proposal (gate is off: no human)
        print(f"  rule {d['rule']} {d['outcome']:<8} {arn_of[d['proposal_id']].split(':')[-1]}: {d['reason']}")
    folder = Path(final["output_dir"])
    skipped = json.loads((folder / "skipped.json").read_text()) if (folder / "skipped.json").exists() else []
    result = score(scenario.cases, inventory(scenario), run_id, final["proposals"], final["unmanaged"],
                   final["rejected"], skipped, final.get("decisions"))
    (folder / "eval.json").write_text(json.dumps({"scenario": scenario.id, **result.as_dict()},
                                                 indent=2, default=str), encoding="utf-8")
    (folder / "eval.md").write_text(f"Replay scenario: `{scenario.id}`\n\n" + render(result), encoding="utf-8")
    cost = sum(u.est_usd for u in llm.usage.per_agent.values())
    return result, cost


def summarize(runs: dict[str, list[EvalResult]]) -> tuple[str, bool]:
    """Per case: how often each outcome happened across repeats.

    Args:
        runs: Scenario ID -> results of each repeat.

    Returns:
        A tuple of (Markdown summary, whether every repeat passed).
    """
    lines, ok = [], True
    for sid, results in runs.items():
        passed = sum(r.passed for r in results)
        ok &= passed == len(results)
        lines += [f"## {sid}: {passed}/{len(results)} runs passed", "",
                  "| Case | Expect | Outcomes |", "| --- | --- | --- |"]
        outcomes: dict[tuple[str, str], Counter] = {}
        for r in results:
            for c in r.results + r.unexpected:
                outcomes.setdefault((c.case, c.expect), Counter())[c.outcome] += 1
        for (case, expect), cnt in outcomes.items():
            lines.append(f"| {case} | {expect} | " + ", ".join(f"{o} {n}/{len(results)}" for o, n in cnt.items()) + " |")
        lines += ["", "Runs: " + ", ".join(f"`{r.run_id}`" for r in results), ""]
    return "\n".join(lines), ok


def run_replay(names: list[str] | None, repeat: int, gate: bool = False) -> int:
    """Run replay scenarios through the real graph and score them.

    Args:
        names: Scenario names, or None for all.
        repeat: Times to run each scenario.
        gate: Send escalations to the human gate.

    Returns:
        Exit code: 0 if every run passed, 1 otherwise.
    """
    from optimizer.core.config import load_config
    from optimizer.observability.logs import setup_logging
    from optimizer.observability.tracing import setup_tracing

    setup_logging()
    setup_tracing()
    # Replay never talks to AWS, so it doesn't need your account ID; config
    # loading insists on one, and the scenario's fake ID replaces it anyway.
    os.environ.setdefault(ACCOUNT_ID_ENV, FAKE_ACCOUNT)
    config = load_config()
    scenarios = [load_scenario(p) for p in scenario_paths(names)]  # all parse before any money is spent

    runs: dict[str, list[EvalResult]] = {}
    total = 0.0
    for sc in scenarios:
        for i in range(repeat):
            print(f"\n=== replay {sc.id} ({i + 1}/{repeat}) ===")
            reviewer = None
            if gate:
                from optimizer.arbitration.gate import CliReviewer
                reviewer = CliReviewer()
            result, cost = run_scenario(config, sc, reviewer=reviewer)
            total += cost
            runs.setdefault(sc.id, []).append(result)
            print(render(result))

    text, ok = summarize(runs)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = config.resolve(config.paths.out_dir) / f"replay-{stamp}.md"
    report.write_text(f"# Replay eval {stamp}\n\nEstimated model cost: ${total:.2f}\n\n{text}", encoding="utf-8")
    print(f"\n{text}\nEstimated model cost: ${total:.2f}\nSaved: {report}")
    from optimizer.observability.monitoring import auto_ingest
    auto_ingest(config)  # eval scores over time, on the Quality dashboard
    return 0 if ok else 1
