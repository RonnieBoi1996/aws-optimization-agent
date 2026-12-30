"""Load and validate config.yaml.

We validate with pydantic so a typo in config.yaml fails loudly at startup
instead of causing a confusing error halfway through a run.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from optimizer.delivery.synthesis.edit_guard import check_allowed

# The Python project folder (app/), not the repo root: config, context, evals, runs and out live here.
PROJECT_ROOT = Path(__file__).resolve().parents[3]  # app/src/optimizer/core/config.py -> app
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"


class _Strict(BaseModel):
    # forbid unknown keys: a misspelled key should be an error, not silently ignored
    model_config = ConfigDict(extra="forbid")


ACCOUNT_ID_ENV = "OPTIMIZER_AWS_ACCOUNT_ID"


class AwsConfig(_Strict):
    # Filled from the environment by load_config(), never from config.yaml,
    # because this repo is public. Exactly 12 digits, like every AWS account ID.
    account_id: str = Field(pattern=r"^\d{12}$")
    region: str
    cost_explorer_region: str = "us-east-1"


class ModelConfig(_Strict):
    id: str
    max_tokens: int = Field(gt=0)
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    refusal_fallback: bool = False


class ModelsConfig(_Strict):
    fast: ModelConfig
    smart: ModelConfig


class Pricing(_Strict):
    input: float
    output: float
    cache_write_5m: float
    cache_read: float


class Guardrails(_Strict):
    max_agent_turns: int = Field(default=10, gt=0)
    run_token_budget: int = Field(gt=0)
    dry_run_default: bool = True


class Thresholds(_Strict):
    max_p99_increase_ms: float
    max_sla_headroom_fraction: float = Field(ge=0, le=1)
    max_latency_fix_monthly_cost_usd: float


class Features(_Strict):
    access_analyzer_unused_access: bool = False


class Paths(_Strict):
    runs_dir: str = "runs"
    out_dir: str = "out"
    context_dir: str = "context"


class IacTarget(_Strict):
    # fnmatch patterns of stack directories (repo-relative) the synthesizer may edit.
    stacks: list[str] = Field(min_length=1)


class GithubConfig(_Strict):
    owner: str
    base_branch: str = "main"
    # iac_repo tag value -> what may be changed there. A repo missing here is never touched.
    targets: dict[str, IacTarget]
    mcp_image: str = Field(pattern=r"@sha256:[0-9a-f]{64}$")  # pinned by digest


class TerraformMcpConfig(_Strict):
    enabled: bool = True
    image: str = Field(pattern=r"@sha256:[0-9a-f]{64}$")


class SynthesizerConfig(_Strict):
    max_proposals_per_run: int = Field(default=5, ge=0)
    max_turns: int = Field(default=8, gt=0)  # includes retries after failed checks


class LedgerConfig(_Strict):
    """Decision memory (rule R0). See src/optimizer/arbitration/ledger.py."""
    enabled: bool = True
    suppress_days: int = Field(default=90, gt=0)       # a rejected suggestion stays dropped this long...
    snooze_days: int = Field(default=7, gt=0)          # ...a snoozed one this long
    cost_change_ratio: float = Field(default=2.0, gt=1)       # ...unless the saving grew this much
    p99_worse_fraction: float = Field(default=0.3, gt=0)      # ...or P99 got this much worse
    writer_profile: str = "optimizer-ledger-writer"    # AWS profile `ledger sync` writes with


class Config(_Strict):
    aws: AwsConfig
    models: ModelsConfig
    pricing_usd_per_mtok: dict[str, Pricing]
    guardrails: Guardrails
    thresholds: Thresholds
    features: Features = Features()
    paths: Paths = Paths()
    github: GithubConfig
    terraform_mcp: TerraformMcpConfig
    synthesizer: SynthesizerConfig = SynthesizerConfig()
    # Plain dict, checked against the catalogue in edit_guard.py. No default: it must be a choice.
    terraform_edits: dict
    ledger: LedgerConfig = LedgerConfig()
    agents: list[Literal["cost", "iam", "latency"]] = Field(default=["cost", "iam", "latency"], min_length=1)

    @field_validator("terraform_edits", mode="before")
    @classmethod
    def _known_edits(cls, v: object) -> dict:
        """Check the allowed Terraform edits against the catalogue.

        Args:
            v: The section as read from YAML.

        Returns:
            The section with every edit present (left out = off).

        Raises:
            ValueError: If it's empty or names an unknown edit, resource type or attribute.
        """
        return check_allowed(v)

    def resolve(self, relative: str) -> Path:
        """Turn a path from config (relative to app/) into an absolute path.

        Args:
            relative: Path relative to app/ (PROJECT_ROOT).

        Returns:
            The absolute path.
        """
        return PROJECT_ROOT / relative


def load_config(path: Path | None = None) -> Config:
    """Load and validate config.yaml, taking the account ID from the environment.

    Args:
        path: Config file to load (defaults to app/config.yaml).

    Returns:
        The validated Config.

    Raises:
        ValueError: If the file contains an account ID.
            Also if `terraform_edits` is missing.
        RuntimeError: If the account ID env var is not set.
        pydantic.ValidationError: If the config is invalid.
    """
    path = path or DEFAULT_CONFIG_PATH
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f)  # safe_load: never execute YAML tags

    if "account_id" in raw.get("aws", {}):
        raise ValueError(f"Remove aws.account_id from {path}: this repo is public. "
                         f"Set the {ACCOUNT_ID_ENV} environment variable instead.")
    if "terraform_edits" not in raw:
        check_allowed(None)  # raises, with a clearer message than pydantic's "Field required"
    account_id = os.environ.get(ACCOUNT_ID_ENV, "").strip()
    if not account_id:
        raise RuntimeError(f"{ACCOUNT_ID_ENV} is not set. Export your 12-digit AWS account ID "
                           "(see README > Setup).")
    raw.setdefault("aws", {})["account_id"] = account_id
    return Config.model_validate(raw)
