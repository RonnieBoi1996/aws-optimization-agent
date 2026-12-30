"""The LangGraph workflow:

                  +-> cost_agent    -+
    load_context -+-> iam_agent     -+-> validate -> conflict_detect -> rule_engine
                  +-> latency_agent -+
                                        -> human_gate -> synthesize -> write_output

The agents run in parallel (config `agents`), each with only its own tools.

conflict_detect + rule_engine (M7, rules.py) decide every proposal with plain
code: approve, drop or escalate, always with the rule ID. human_gate asks a
human about each escalation with LangGraph interrupt(): the run pauses, the
checkpointer saves it, and it resumes when answered (even after a restart).
Runs without a gate (evals, `--no-gate`) leave escalations "pending".

`synthesize` (M5) writes the Terraform change, manifest and PR description for
APPROVED proposals only (by a rule or by you) to out/<run_id>/changes/. It never
opens a PR itself.

State holds only plain, JSON-serializable data, so the SQLite checkpointer
(M7) can save and resume it. Things that can't be serialized (the LLM client,
boto3 clients, the run log) live in `Runtime` and reach nodes through closures.
"""

from __future__ import annotations

import logging
import operator
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph

from optimizer.agents.cost.agent import run_cost_agent
from optimizer.agents.iam.agent import run_iam_agent
from optimizer.agents.latency.agent import run_latency_agent
from optimizer.core.config import Config
from optimizer.core.llm import LLM
from optimizer.core.schemas import Proposal, ServiceConstraints
from optimizer.observability.logs import RunLog
from optimizer.observability.tracing import traced_node
from optimizer.agent_orchestration.context import DEFAULT_SERVICE, LoadedContext, ServiceContext, fetch_tag_map, load_context
from optimizer.agent_orchestration.output import write_outputs
from optimizer.safety.scrub import untrusted_block
from optimizer.safety.validate import ExistsFn, validate

log = logging.getLogger(__name__)


class RunState(TypedDict, total=False):
    run_id: str
    options: dict                      # {"synthesize", "gate", "open_prs", "agents"}: what `optimizer resume` re-uses
    tag_map: dict[str, dict[str, str]]
    constraints: dict[str, dict]       # service -> ServiceConstraints dump
    context_text: str
    # agent -> {"raw": submitted items or None, "stop": why it ended, "skipped": [...]}.
    # Parallel agents each return one key; the reducer merges them.
    agent_results: Annotated[dict[str, dict], operator.or_]
    proposals: list[dict]
    unmanaged: list[dict]
    rejected: list[dict]
    output_dir: str
    agent_stop: str                    # "cost: submitted, iam: submitted"
    conflicts: list[dict]              # rules.Conflict
    decisions: list[dict]              # rules.Decision, one per proposal
    escalations: list[dict]            # rules.Escalation: what the human is asked
    human: list[dict]                  # one per escalation: the answer and whether it overrode the rules
    status: dict[str, str]             # proposal id -> approved | dropped | rejected | snoozed | pending
    ledger: list[dict]                 # ledger.Entry dumps, read once at load_context (rule R0)
    changes: list[dict]                # synthesizer outcome per approved proposal


@dataclass
class Runtime:
    config: Config
    llm: LLM
    run_log: RunLog
    tagging: Any            # boto3 resourcegroupstaggingapi client
    exists: ExistsFn
    mcp_servers: dict[str, Any] = field(default_factory=dict)  # tests: agent -> in-process MCP server
    iam: Any = None          # boto3 IAM client: IAM role tags (the tagging API doesn't return them)
    synthesizer: Any = None  # iac.synthesizer.Synthesizer, or None to skip synthesis
    tag_map: dict[str, dict[str, str]] | None = None  # replay eval: fixed tags instead of asking AWS
    # service -> get_p99_by_service result. Records each SLA service's P99 every run, in
    # code (not via a model), so the dashboard can show latency before/after a change.
    measure_p99: Any = None
    # () -> list[ledger.Entry]: the decision ledger (rule R0). None = no decision memory.
    load_ledger: Any = None
    # Ask a human about escalations (needs a checkpointer). Off = they stay "pending":
    # evals, tests and `--no-gate` runs never block on input.
    gate: bool = False


def _ctx_from_state(state: RunState) -> LoadedContext:
    """Rebuild the loaded context from the checkpointed state.

    Args:
        state: The run state.

    Returns:
        The LoadedContext.
    """
    services = {name: ServiceContext(name, ServiceConstraints.model_validate(c))
                for name, c in state["constraints"].items()}
    return LoadedContext(tag_map=state["tag_map"], services=services, context_text=state["context_text"])


AGENT_RUNNERS = {"cost": run_cost_agent, "iam": run_iam_agent, "latency": run_latency_agent}


def _rule_context(cfg: Config, state: RunState):
    """Build the rule engine's context: constraints, docs, tags and the ledger.

    Args:
        cfg: Loaded optimizer config.
        state: The run state.

    Returns:
        The RuleContext.
    """
    from optimizer.arbitration.rules import RuleContext
    ctx = load_context(cfg.resolve(cfg.paths.context_dir), state["tag_map"])
    docs = {f"context/{name}/{rel}": text for name, svc in ctx.services.items() for rel, text in svc.docs.items()}
    from optimizer.arbitration.ledger import Entry
    return RuleContext(constraints={n: s.constraints for n, s in ctx.services.items()}, docs=docs,
                       tag_map=state["tag_map"], defaults=cfg.thresholds,
                       ledger=[Entry.model_validate(e) for e in state.get("ledger", [])], ledger_cfg=cfg.ledger)


def _final_status(decisions: list[dict], human: list[dict]) -> dict[str, str]:
    """Combine rule outcomes and human answers into each proposal's final status.

    Args:
        decisions: Rule decisions.
        human: Human answers.

    Returns:
        Proposal ID -> approved, dropped, rejected, snoozed or pending.
    """
    status = {d["proposal_id"]: {"approve": "approved", "drop": "dropped", "escalate": "pending"}[d["outcome"]]
              for d in decisions}
    for h in human:
        ids, choice = h["proposal_ids"], h["choice"]
        # "approve" (single), "a" / "b" (pair) pick proposals; anything else picks none.
        picked = {"approve": ids, "a": ids[:1], "b": ids[1:2]}.get(choice, [])
        for pid in ids:
            status[pid] = "snoozed" if choice == "snooze" else "approved" if pid in picked else "rejected"
    return status


def build_graph(rt: Runtime, checkpointer: Any = None):
    """Build the LangGraph workflow: load context, agents, validate, conflicts, rules,
    human gate, synthesize, write output.

    Args:
        rt: Runtime dependencies (LLM, clients, MCP servers, run log, options).
        checkpointer: LangGraph checkpointer, needed for the human gate's interrupt().

    Returns:
        The compiled graph.
    """
    from langgraph.types import interrupt

    from optimizer.arbitration.conflicts import Conflict, detect_conflicts
    from optimizer.arbitration.gate import HumanAnswer, build_brief, is_override
    from optimizer.arbitration.rules import decide_all

    cfg = rt.config

    @traced_node("load_context")
    def node_load_context(state: RunState) -> RunState:
        """Load tags, service constraints and the ledger into the state.

        Args:
            state: The current run state.

        Returns:
            State update with tag map, context text, constraints and ledger data.
        """
        if rt.tag_map is not None:
            tag_map = rt.tag_map
        else:
            tag_map = fetch_tag_map(rt.tagging)
        if rt.iam is not None:
            from optimizer.agents.iam.tools import fetch_role_tags
            tag_map = {**tag_map, **fetch_role_tags(rt.iam)}
        ctx = load_context(cfg.resolve(cfg.paths.context_dir), tag_map)
        rt.run_log.event("context_loaded", tagged_resources=len(tag_map),
                         services=sorted(ctx.services), context_chars=len(ctx.context_text))
        if rt.measure_p99 is not None:
            for name, svc in sorted(ctx.services.items()):
                if svc.constraints.sla_p99_ms is None:
                    continue
                try:
                    m = rt.measure_p99(name)
                except Exception as e:  # a metric read failing must not stop the run
                    rt.run_log.event("service_p99_failed", service=name, error=f"{type(e).__name__}: {e}")
                    continue
                rt.run_log.event("service_p99", service=name, sla_p99_ms=svc.constraints.sla_p99_ms,
                                 p99_ms=m.get("worst_component_p99_ms"), window=m.get("window"),
                                 resources=[{"arn": r["arn"], "p99_ms": r["p99_ms"], "requests": r["requests"]}
                                            for r in m.get("resources", [])])
        log.info("context: %d tagged resources, services: %s", len(tag_map), ", ".join(sorted(ctx.services)))
        entries, context_text = [], ctx.context_text
        if rt.load_ledger is not None:
            from optimizer.arbitration import ledger
            try:
                entries = rt.load_ledger()
                rt.run_log.event("ledger_loaded", entries=len(entries))
            except Exception as e:  # no memory is better than no run; it's logged and visible
                rt.run_log.event("ledger_unavailable", error=f"{type(e).__name__}: {e}")
                log.warning("decision ledger unavailable (%s): running without rule R0", type(e).__name__)
            if text := ledger.prompt_text(entries, datetime.now(timezone.utc), cfg.ledger):
                # After the service docs, still quoted as data: it's in the cached context block.
                context_text += "\n\n" + untrusted_block("decision-ledger", text)
        return {"tag_map": tag_map, "context_text": context_text,
                "ledger": [e.model_dump(mode="json") for e in entries],
                "constraints": {n: s.constraints.model_dump(mode="json") for n, s in ctx.services.items()}}

    def agent_node(agent: str):
        """Create the graph node that runs one agent.

        Args:
            agent: Agent name.

        Returns:
            The async node function.
        """
        @traced_node(f"{agent}_agent")
        async def node(state: RunState) -> RunState:
            """Run the agent and record its raw output; an agent error doesn't stop the run.

            Args:
                state: The current run state.

            Returns:
                State update with this agent's result.
            """
            started = time.monotonic()
            try:
                result = await AGENT_RUNNERS[agent](llm=rt.llm, config=cfg, run_id=state["run_id"],
                                                    context_text=state["context_text"],
                                                    mcp_server=rt.mcp_servers.get(agent))
            except Exception as e:  # one agent failing must not lose the other's findings
                if type(e).__name__ == "BudgetExceeded":
                    raise
                log.exception("%s agent failed", agent)
                rt.run_log.event("agent_failed", agent=agent, error=f"{type(e).__name__}: {e}",
                                 duration_s=round(time.monotonic() - started, 2))
                return {"agent_results": {agent: {"raw": None, "stop": f"error: {type(e).__name__}", "skipped": []}}}
            rt.run_log.event("agent_finished", agent=agent, stop=result.stop, turns=result.turns,
                             tool_calls=result.tool_calls, duration_s=round(time.monotonic() - started, 2),
                             submitted=len(result.submitted) if result.submitted is not None else None,
                             skipped=result.skipped)
            return {"agent_results": {agent: {"raw": result.submitted, "stop": result.stop,
                                              "skipped": result.skipped}}}
        return node

    @traced_node("validate")
    def node_validate(state: RunState) -> RunState:
        """Validate every agent's proposals against the schema, context and live resources.

        Args:
            state: The current run state.

        Returns:
            State update with proposals, unmanaged findings and rejected proposals.
        """
        ctx = _ctx_from_state(state)
        proposals, unmanaged, rejected = [], [], []
        for agent, res in sorted(state.get("agent_results", {}).items()):
            p, u, r = validate(res["raw"], agent=agent, run_id=state["run_id"], ctx=ctx, exists=rt.exists)
            proposals += p
            unmanaged += u
            rejected += r
        for p in proposals:
            rt.run_log.event("proposal", **p.model_dump(mode="json"))
        for u in unmanaged:
            rt.run_log.event("unmanaged_finding", **u.model_dump(mode="json"))
        for r in rejected:
            rt.run_log.event("validation_failure", **r.model_dump(mode="json"))
        return {"proposals": [p.model_dump(mode="json") for p in proposals],
                "unmanaged": [u.model_dump(mode="json") for u in unmanaged],
                "rejected": [r.model_dump(mode="json") for r in rejected]}

    def proposals_of(state: RunState) -> list[Proposal]:
        """Parse the state's proposals back into models.

        Args:
            state: The current run state.

        Returns:
            The proposals.
        """
        return [Proposal.model_validate(p) for p in state["proposals"]]

    @traced_node("conflict_detect")
    def node_conflicts(state: RunState) -> RunState:
        """Detect and log conflicts between proposals.

        Args:
            state: The current run state.

        Returns:
            State update with the conflicts.
        """
        conflicts = [c.__dict__ for c in detect_conflicts(proposals_of(state))]
        for c in conflicts:
            rt.run_log.event("conflict", **c)
        return {"conflicts": conflicts}

    @traced_node("rule_engine")
    def node_rules(state: RunState) -> RunState:
        """Run the rule engine and log each decision.

        Args:
            state: The current run state.

        Returns:
            State update with decisions and escalations.
        """
        decisions, escalations = decide_all(proposals_of(state), [Conflict(**c) for c in state["conflicts"]],
                                            _rule_context(cfg, state))
        for d in decisions:
            rt.run_log.event("rule_decision", **d.as_dict())
            log.info("%s: %s %s (%s)", d.proposal_id, d.rule, d.outcome, d.reason)
        return {"decisions": [d.as_dict() for d in decisions], "escalations": [e.as_dict() for e in escalations]}

    @traced_node("human_gate")
    def node_gate(state: RunState) -> RunState:
        """Ask the human about each escalation (pausing via interrupt()), then set final statuses.

        Args:
            state: The current run state.

        Returns:
            State update with human answers and final statuses.
        """
        human = []
        if rt.gate:
            props = {p["id"]: p for p in state["proposals"]}
            decs = {d["proposal_id"]: d for d in state["decisions"]}
            for esc in state["escalations"]:
                brief = build_brief(esc, props, decs)
                # Pauses the run here. On resume LangGraph re-runs this node and each
                # interrupt() already answered returns its saved answer, in order.
                answer = HumanAnswer.model_validate(interrupt(brief))
                if answer.choice not in brief["choices"]:
                    raise ValueError(f"'{answer.choice}' isn't a valid answer here ({brief['choices']})")
                human.append({"proposal_ids": esc["proposal_ids"], "rule": esc["rule"],
                              "recommendation": esc["recommendation"], "choice": answer.choice,
                              "note": answer.note, "reviewer": answer.reviewer,
                              "override": is_override(esc["recommendation"], answer.choice)})
            # Logged only here, after the last answer: earlier passes through this
            # node stopped at an interrupt, so nothing is logged twice.
            for h in human:
                rt.run_log.event("human_decision", **h)
        status = _final_status(state["decisions"], human)
        return {"human": human, "status": status}

    @traced_node("synthesize")
    async def node_synthesize(state: RunState) -> RunState:
        """Write Terraform changes for approved proposals, up to the per-run limit.

        Args:
            state: The current run state.

        Returns:
            State update with the synthesis results.
        """
        if rt.synthesizer is None:
            return {"changes": []}
        from optimizer.delivery.synthesis.synthesizer import write_change  # lazy: only runs that synthesize need it
        out_dir = cfg.resolve(cfg.paths.out_dir)
        limit = cfg.synthesizer.max_proposals_per_run
        changes = []
        approved = [p for p in state["proposals"] if state["status"].get(p["id"]) == "approved"]
        for i, p in enumerate(approved):
            if i >= limit:
                changes.append({"proposal_id": p["id"], "status": "skipped",
                                "reason": f"over synthesizer.max_proposals_per_run ({limit})"})
                continue
            try:
                r = await rt.synthesizer.synthesize(p, state["tag_map"].get(p["resource_arn"], {}))
            except Exception as e:  # one broken proposal must not lose the others
                log.exception("synthesizer failed on %s", p["id"])
                changes.append({"proposal_id": p["id"], "status": "failed", "reason": f"{type(e).__name__}: {e}"})
                continue
            folder = write_change(out_dir, state["run_id"], p, r, cfg.aws.account_id)
            rt.run_log.event("synthesized", proposal_id=p["id"], status=r.status, reason=r.reason,
                             stack=r.stack, plan_changes=r.plan_changes)
            changes.append({"proposal_id": p["id"], "status": r.status, "reason": r.reason,
                            "stack": r.stack, "repo": r.repo, "plan_changes": r.plan_changes,
                            "folder": str(folder)})
        return {"changes": changes}

    @traced_node("write_output")
    def node_write_output(state: RunState) -> RunState:
        """Write the run's outputs to out/<run_id>/.

        Args:
            state: The current run state.

        Returns:
            State update with the output folder and the agents' stop reasons.
        """
        results = state.get("agent_results", {})
        stops = ", ".join(f"{a}: {r['stop']}" for a, r in sorted(results.items())) or "?"
        skipped = [s | {"agent": a} for a, r in sorted(results.items()) for s in r["skipped"]]
        folder = write_outputs(cfg.resolve(cfg.paths.out_dir), state["run_id"], state["proposals"],
                               state["unmanaged"], state["rejected"], stops,
                               rt.llm.usage.summary_table(), skipped=skipped,
                               changes=state.get("changes", []), decisions=state.get("decisions", []),
                               human=state.get("human", []), status=state.get("status", {}))
        return {"output_dir": str(folder), "agent_stop": stops}

    g = StateGraph(RunState)
    g.add_node("load_context", node_load_context)
    for agent in cfg.agents:
        g.add_node(f"{agent}_agent", agent_node(agent))
    g.add_node("validate", node_validate)
    g.add_node("conflict_detect", node_conflicts)
    g.add_node("rule_engine", node_rules)
    g.add_node("human_gate", node_gate)
    g.add_node("synthesize", node_synthesize)
    g.add_node("write_output", node_write_output)
    g.add_edge(START, "load_context")
    for agent in cfg.agents:  # fan out, then validate waits for every agent
        g.add_edge("load_context", f"{agent}_agent")
        g.add_edge(f"{agent}_agent", "validate")
    g.add_edge("validate", "conflict_detect")
    g.add_edge("conflict_detect", "rule_engine")
    g.add_edge("rule_engine", "human_gate")
    g.add_edge("human_gate", "synthesize")
    g.add_edge("synthesize", "write_output")
    g.add_edge("write_output", END)
    return g.compile(checkpointer=checkpointer)


__all__ = ["build_graph", "Runtime", "RunState", "DEFAULT_SERVICE"]
