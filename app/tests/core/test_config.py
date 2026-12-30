import pytest
import yaml
from pydantic import ValidationError

from optimizer.core.config import DEFAULT_CONFIG_PATH, load_config


def test_repo_config_loads_with_section_6_defaults():
    c = load_config()
    assert c.thresholds.max_p99_increase_ms == 10
    assert c.thresholds.max_sla_headroom_fraction == 0.25
    assert c.thresholds.max_latency_fix_monthly_cost_usd == 20
    assert c.guardrails.max_agent_turns == 10
    assert c.guardrails.dry_run_default is True
    # every configured model has a price, so cost estimates never silently drop calls
    for role in ("fast", "smart"):
        assert getattr(c.models, role).id in c.pricing_usd_per_mtok


def test_account_id_comes_from_env(monkeypatch):
    assert load_config().aws.account_id == "123456789012"
    monkeypatch.delenv("OPTIMIZER_AWS_ACCOUNT_ID")
    with pytest.raises(RuntimeError, match="OPTIMIZER_AWS_ACCOUNT_ID"):
        load_config()


def test_bad_account_id_rejected(monkeypatch):
    monkeypatch.setenv("OPTIMIZER_AWS_ACCOUNT_ID", "12345")
    with pytest.raises(ValidationError):
        load_config()


def test_account_id_in_yaml_is_refused(tmp_path):
    raw = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text())
    raw["aws"]["account_id"] = "123456789012"
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ValueError, match="public"):
        load_config(p)


def test_unknown_key_is_rejected(tmp_path):
    raw = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text())
    raw["thresholds"]["max_p99_increse_ms"] = 5  # typo
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ValidationError):
        load_config(p)


def config_with(tmp_path, edit):
    """Write a changed copy of the repo's config.yaml.

    Args:
        tmp_path: Per-test temp directory.
        edit: Function that changes the parsed YAML in place.

    Returns:
        The file's path.
    """
    raw = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text())
    edit(raw)
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(raw))
    return p


def test_terraform_edits_defaults():
    assert load_config().terraform_edits == {
        "resize": {"aws_instance": "instance_type", "aws_lambda_function": "memory_size"},
        "delete": ["aws_ebs_volume", "aws_instance"], "snapshot_before_delete": True,
        "narrow_iam": ["aws_iam_role_policy", "aws_iam_policy"], "s3_lifecycle_transitions": True}


@pytest.mark.parametrize("edit,match", [
    (lambda r: r.pop("terraform_edits"), "terraform_edits is missing"),
    (lambda r: r.update(terraform_edits=None), "terraform_edits is missing"),
    (lambda r: r["terraform_edits"].update(rename=True), "unknown edit rename"),
    (lambda r: r["terraform_edits"]["resize"].update(aws_instance="user_data"), "unknown attribute 'user_data'"),
])
def test_missing_or_unknown_terraform_edits_stop_startup(tmp_path, edit, match):
    with pytest.raises(ValueError, match=match):
        load_config(config_with(tmp_path, edit))
