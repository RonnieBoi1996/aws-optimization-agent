"""`optimizer run` / `optimizer resume`: one run of the graph, with the human gate.

The run is checkpointed in runs/checkpoints.sqlite under its run ID. When the
rule engine escalates something, the graph pauses (LangGraph interrupt) and a
reviewer answers each brief. Stop at any point ("q", Ctrl-C, closed terminal, or
a non-interactive shell) and the run stays paused; `optimizer resume --run-id`
picks it up later, even after a restart. Nodes that already finished (the
agents, validation) don't run again, so a resume costs no extra model calls
until synthesis.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from optimizer.aws.session import agent_session
from optimizer.core.config import Config, load_config
from optimizer.core.llm import LLM
from optimizer.observability.logs import RunLog, new_run_id, setup_logging
from optimizer.observability.monitoring import auto_ingest
from optimizer.observability.tracing import attach_run_log, setup_tracing, tracer
from optimizer.pipeline.graph import Runtime, build_graph
from optimizer.safety.validate import make_exists_fn

log = logging.getLogger(__name__)

CHECKPOINT_DB = "checkpoints.sqlite"


def _runtime(config: Config, run_id: str, synthesize: bool, gate: bool, workdir: Path) -> Runtime:
    session = agent_session(config.aws.region, config.aws.account_id)  # refuses non-agent identities
    run_log = RunLog(config.resolve(config.paths.runs_dir), run_id)
    rt = Runtime(config=config, llm=LLM(config, run_log=run_log), run_log=run_log,
                 tagging=session.client("resourcegroupstaggingapi"),
                 exists=make_exists_fn(session.client("ec2"), session.client("s3"), config.aws.account_id,
                                       session.client("iam"), session.client("lambda"), session.client("rds")),
                 iam=session.client("iam"), gate=gate)
    from optimizer.agents.latency import tools as latency_tools
    from optimizer.agents.latency.server import clients_from_session
    latency = clients_from_session(session, config.aws.region)
    rt.measure_p99 = lambda service: latency_tools.get_p99_by_service(latency, service, days=1)
    if config.ledger.enabled:
        from optimizer.arbitration import ledger
        s3 = session.client("s3")  # as the agent: may read the ledger object and nothing else
        rt.load_ledger = lambda: ledger.read(s3, ledger.bucket_name(config))
    if synthesize:
        from optimizer.delivery.synthesis.synthesizer import Synthesizer
        rt.synthesizer = Synthesizer(config, rt.llm, run_id, workdir)
    return rt


async def drive(rt: Runtime, run_id: str, start: dict | None, reviewer: Any, db: Path) -> dict | None:
    """Run (start given) or resume (start None) until the end or the next unanswered pause.
    Returns the final state, or None if the run is paused."""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from langgraph.types import Command

    from optimizer.arbitration.gate import QuitForNow

    db.parent.mkdir(parents=True, exist_ok=True)
    attach_run_log(rt.run_log)  # spans from here on land in this run's log
    with tracer.start_as_current_span("run", attributes={"run_id": run_id, "resumed": start is None}):
        return await _drive(rt, run_id, start, reviewer, db, AsyncSqliteSaver, Command, QuitForNow)


async def _drive(rt, run_id, start, reviewer, db, AsyncSqliteSaver, Command, QuitForNow) -> dict | None:
    async with AsyncSqliteSaver.from_conn_string(str(db)) as saver:
        graph = build_graph(rt, checkpointer=saver)
        thread = {"configurable": {"thread_id": run_id}}
        if start is not None:
            await graph.ainvoke(start, thread)
        elif not (await graph.aget_state(thread)).values:
            raise RuntimeError(f"no saved run {run_id} in {db}")
        while True:
            snap = await graph.aget_state(thread)
            if not snap.interrupts:
                if snap.next:  # finished nodes are skipped; continue a run stopped between nodes
                    await graph.ainvoke(None, thread)
                    continue
                return snap.values
            if reviewer is None:
                return None
            try:
                answer = reviewer.ask(snap.interrupts[0].value)
            except (QuitForNow, EOFError, KeyboardInterrupt):
                return None
            await graph.ainvoke(Command(resume=answer.model_dump()), thread)


def _finish(config: Config, rt: Runtime, run_id: str, final: dict | None, waiting: int) -> None:
    if final is None:
        print(f"\nRun {run_id} is paused with decisions waiting for you ({waiting} escalated).\n"
              f"Resume it any time:  optimizer resume --run-id {run_id}")
        print("\n" + rt.llm.usage.summary_table())
        rt.run_log.event("run_paused", usage=rt.llm.usage.as_dict())
        return
    status = final.get("status", {})
    counts = {s: sum(v == s for v in status.values()) for s in ("approved", "dropped", "rejected", "snoozed", "pending")}
    rt.run_log.event("run_end", usage=rt.llm.usage.as_dict(), proposals=len(final["proposals"]),
                     unmanaged=len(final["unmanaged"]), rejected=len(final["rejected"]), decisions=counts)
    print(f"\nRun {run_id}: {len(final['proposals'])} proposals, {len(final['unmanaged'])} unmanaged "
          f"findings, {len(final['rejected'])} rejected by validation (agent: {final.get('agent_stop')}).")
    print("Decisions: " + (", ".join(f"{n} {s}" for s, n in counts.items() if n) or "none (no proposals)"))
    for c in final.get("changes", []):
        print(f"  change {c['proposal_id']}: {c['status']}" + (f" ({c['reason']})" if c.get("reason") else ""))
    print(f"Summary:  {final['output_dir']}/summary.md")
    print(f"Run log:  {rt.run_log.path}\n")
    print(rt.llm.usage.summary_table())


def _open_prs(config: Config, run_id: str, final: dict) -> None:
    """--no-dry-run: a PR for each APPROVED proposal whose change passed every check."""
    ok = [c["proposal_id"] for c in final.get("changes", []) if c["status"] == "ok"]
    if not ok:
        print("\nNo approved changes to open as PRs.")
    for pid in ok:
        open_pr(run_id, pid)


def _reviewer(gate: bool):
    from optimizer.arbitration.gate import CliReviewer
    # No terminal (cron, CI): don't hang waiting for input; pause and resume later.
    return CliReviewer() if gate and sys.stdin.isatty() else None


def execute_run(synthesize: bool = True, gate: bool = True, open_prs: bool = False,
                agents: list[str] | None = None) -> str:
    """Run the graph once; return the run ID (out/<run_id>/).

    agents: run only these (`--agents`); default is `agents` in config.yaml."""
    setup_logging()
    setup_tracing()
    config = load_config()
    if agents:
        config.agents = agents
    run_id = new_run_id()
    workdir = Path(tempfile.mkdtemp(prefix="optimizer-run-"))  # target repo clones; deleted below
    rt = _runtime(config, run_id, synthesize, gate, workdir)
    rt.run_log.event("run_start", mode="dry_run" if not open_prs else "open_prs", agents=config.agents,
                     synthesize=synthesize, gate=gate,
                     host="ci" if os.environ.get("GITHUB_ACTIONS") == "true" else "local")
    # The agent list is saved with the run: resume must rebuild the SAME graph it paused in.
    start = {"run_id": run_id, "options": {"synthesize": synthesize, "gate": gate, "open_prs": open_prs,
                                           "agents": list(config.agents)}}
    db = config.resolve(config.paths.runs_dir) / CHECKPOINT_DB
    try:
        final = asyncio.run(drive(rt, run_id, start, _reviewer(gate), db))
    except Exception as e:
        rt.run_log.event("run_failed", error=f"{type(e).__name__}: {e}", usage=rt.llm.usage.as_dict())
        print("\n" + rt.llm.usage.summary_table())
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    _finish(config, rt, run_id, final, _waiting(config, run_id, db))
    if final is not None and open_prs:
        _open_prs(config, run_id, final)
    _after_run(config)
    return run_id


def resume_run(run_id: str) -> int:
    setup_logging()
    setup_tracing()
    config = load_config()
    db = config.resolve(config.paths.runs_dir) / CHECKPOINT_DB
    options = _saved_options(run_id, db)
    if options.get("agents"):  # runs from before --agents existed used config.yaml's list
        config.agents = options["agents"]
    workdir = Path(tempfile.mkdtemp(prefix="optimizer-run-"))
    rt = _runtime(config, run_id, options.get("synthesize", True), True, workdir)
    rt.run_log.event("run_resumed")
    try:
        final = asyncio.run(drive(rt, run_id, None, _reviewer(True), db))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    _finish(config, rt, run_id, final, _waiting(config, run_id, db))
    if final is not None and options.get("open_prs"):
        _open_prs(config, run_id, final)
    _after_run(config)
    return 0


def _read_state(run_id: str, db: Path) -> dict:
    """The saved state of a run, without needing AWS or a model (no Runtime)."""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    async def read() -> dict:
        async with AsyncSqliteSaver.from_conn_string(str(db)) as saver:
            tup = await saver.aget_tuple({"configurable": {"thread_id": run_id}})
            return dict(tup.checkpoint["channel_values"]) if tup else {}
    return asyncio.run(read()) if db.exists() else {}


def _saved_options(run_id: str, db: Path) -> dict:
    state = _read_state(run_id, db)
    if not state:
        raise RuntimeError(f"no saved run {run_id} in {db}")
    return state.get("options", {})


def _waiting(config: Config, run_id: str, db: Path) -> int:
    return len(_read_state(run_id, db).get("escalations", []))


def _after_run(config: Config) -> None:
    """Housekeeping that must never fail a run: remember decisions, refresh dashboards."""
    if os.environ.get("GITHUB_ACTIONS") != "true":  # CI has no writer credentials, by design
        from optimizer.arbitration.ledger import auto_sync
        auto_sync(config)
    auto_ingest(config)


def open_pr(run_id: str, proposal_id: str) -> int:
    """`optimizer pr`: publish one already-synthesized change (no model calls)."""
    from optimizer.delivery.github.publisher import publish
    setup_logging()
    config = load_config()
    run_log = RunLog(config.resolve(config.paths.runs_dir), run_id)  # appended to that run's log
    info = asyncio.run(publish(config, run_id, proposal_id))
    run_log.event("pr_" + info["status"], proposal_id=proposal_id, url=info["url"], branch=info["branch"],
                  github_calls=info["calls"])
    verb = "Opened" if info["status"] == "opened" else "Already open"
    print(f"{verb}: {info['url']}  (branch {info['branch']})")
    return 0
