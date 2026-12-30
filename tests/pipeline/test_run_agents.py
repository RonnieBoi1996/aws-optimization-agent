"""`optimizer run --agents`: run a subset of agents, and resume rebuilds the same graph.
No AWS, no model."""

from types import SimpleNamespace as NS

import pytest

from optimizer.cli import main as cli
from optimizer.agent_orchestration import run as run_mod


def test_agents_flag_is_parsed_deduped_and_passed_through(monkeypatch):
    got = {}
    monkeypatch.setattr(run_mod, "execute_run", lambda **kw: got.update(kw))
    assert cli(["run", "--agents", "iam, cost,iam", "--no-synth"]) == 0
    assert got["agents"] == ["iam", "cost"] and got["synthesize"] is False
    got.clear()
    assert cli(["run"]) == 0
    assert got["agents"] is None  # default: config.yaml's list


@pytest.mark.parametrize("value, message", [("iam,costt", "unknown agent(s): costt"), (",", "at least one agent")])
def test_agents_flag_rejects_typos_instead_of_running_fewer_agents(value, message, capsys):
    with pytest.raises(SystemExit):
        cli(["run", "--agents", value])
    assert message in capsys.readouterr().err


class Stop(Exception):
    pass


@pytest.fixture(autouse=True)
def account(monkeypatch):
    """Set a fake account ID for every test.

    Args:
        monkeypatch: pytest's monkeypatch fixture.
    """
    monkeypatch.setenv("OPTIMIZER_AWS_ACCOUNT_ID", "111122223333")


def test_resume_uses_the_agents_the_run_started_with(monkeypatch):
    seen = {}

    def runtime(config, *a, **k):
        """Record the agents the resumed run would use, then stop.

        Args:
            config: Config passed to the runtime.
            *a: Ignored.
            **k: Ignored.

        Raises:
            Stop: Always.
        """
        seen["agents"] = list(config.agents)
        raise Stop
    monkeypatch.setattr(run_mod, "_saved_options", lambda run_id, db: {"synthesize": False, "agents": ["latency"]})
    monkeypatch.setattr(run_mod, "_runtime", runtime)
    with pytest.raises(Stop):
        run_mod.resume_run("r1")
    assert seen["agents"] == ["latency"]

    monkeypatch.setattr(run_mod, "_saved_options", lambda run_id, db: {"synthesize": False})  # older run
    with pytest.raises(Stop):
        run_mod.resume_run("r2")
    assert seen["agents"] == ["cost", "iam", "latency"]


def test_execute_run_saves_the_agent_list_with_the_run(monkeypatch):
    seen = {}

    async def drive(rt, run_id, start, reviewer, db):
        """Record the start state, then stop.

        Args:
            rt: Runtime (ignored).
            run_id: Run ID (ignored).
            start: Initial state.
            reviewer: Reviewer (ignored).
            db: Checkpoint DB (ignored).

        Raises:
            Stop: Always.
        """
        seen["start"] = start
        raise Stop
    monkeypatch.setattr(run_mod, "_runtime", lambda config, *a, **k: NS(
        run_log=NS(event=lambda *a, **k: None),
        llm=NS(usage=NS(as_dict=dict, summary_table=str))))
    monkeypatch.setattr(run_mod, "drive", drive)
    with pytest.raises(Stop):
        run_mod.execute_run(synthesize=False, gate=False, agents=["iam"])
    assert seen["start"]["options"]["agents"] == ["iam"]
