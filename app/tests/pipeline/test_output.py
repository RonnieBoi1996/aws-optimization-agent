"""summary.md: what it says about each approved change."""

from optimizer.agent_orchestration.output import render_summary


def test_changes_that_need_a_person_are_marked():
    scope = [{"address": "aws_instance.web", "actions": ["update"]}]
    text = render_summary("r1", [], [], [], "ok", "", changes=[
        {"proposal_id": "p1", "status": "manual", "stack": "s", "reason": "no edit passed the checks:\n- a | b"},
        {"proposal_id": "p2", "status": "gave_up", "stack": "s", "reason": "not defined here"},
        {"proposal_id": "p3", "status": "ok", "stack": "s", "plan_changes": scope},
        {"proposal_id": "p4", "status": "failed", "reason": "boom"}])
    assert "| p1 | **needs a manual change** | s | no edit passed the checks: - a \\| b |" in text
    assert "| p2 | **needs a manual change** | s | not defined here |" in text
    assert "| p3 | ok | s | `aws_instance.web` update |" in text  # the others are still reported
    assert "| p4 | failed |" in text
