"""``kiln.yaml``: one validated config file per project.

Unknown keys are errors, so a typo never silently falls back to a default.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

AgentName = Literal["claude", "codex"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]


class Autonomy(StrEnum):
    L0 = "L0"  # plan and open draft PRs; the human does the rest
    L1 = "L1"  # full pipeline up to merge_ready; the human merges
    L2 = "L2"  # auto-merge low risk
    L3 = "L3"  # auto-merge low and medium risk; high risk is always human


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RoleConfig(_Strict):
    agent: AgentName = "claude"
    model: str = "opus"
    effort: Effort = "high"


class Budget(_Strict):
    per_task_usd: float = Field(default=3.0, gt=0)
    per_run_usd: float = Field(default=20.0, gt=0)
    per_day_usd: float = Field(default=40.0, gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> Budget:
        if not self.per_task_usd <= self.per_run_usd <= self.per_day_usd:
            raise ValueError("budget must satisfy per_task_usd <= per_run_usd <= per_day_usd")
        return self


class Risk(_Strict):
    high_paths: list[str] = Field(
        default_factory=lambda: [
            "**/auth/**",
            "**/migrations/**",
            ".github/**",
            "infra/**",
            "kiln.yaml",
        ]
    )


class Storage(_Strict):
    max_gb: float = Field(default=5.0, gt=0)
    transcript_days: int = Field(default=14, ge=1)
    failed_transcript_days: int = Field(default=90, ge=1)


class SandboxConfig(_Strict):
    # bwrap: Linux sandbox (default). none: run agents on the host (unsafe, explicit only).
    kind: Literal["bwrap", "none"] = "bwrap"
    # subscription: the Claude login file, mounted read-only (no extra cost on a plan).
    # api_key: a key from $KILN_ANTHROPIC_API_KEY, billed per token.
    credentials: Literal["subscription", "api_key"] = "subscription"
    # The only hosts the sandbox can reach, through Kiln's egress proxy.
    allow_hosts: list[str] = Field(default_factory=lambda: ["api.anthropic.com"])
    # Share the project's installed dependencies (node_modules as a throwaway copy,
    # venvs read-only) and tools from the home folder (nvm's node, uv...) with agents.
    share_deps: bool = True

    @model_validator(mode="after")
    def _valid_hosts(self) -> SandboxConfig:
        from kiln.sandbox.proxy import Allowlist

        Allowlist(self.allow_hosts)  # raises on a malformed entry
        return self


Gate = Literal["ci_real", "spec_tests", "coverage_diff", "sast", "review", "smoke", "size"]


def _default_roles() -> dict[str, RoleConfig]:
    return {
        "planner": RoleConfig(agent="claude", model="opus", effort="high"),
        "test_writer": RoleConfig(agent="claude", model="sonnet", effort="high"),
        "coder": RoleConfig(agent="claude", model="opus", effort="high"),
        # Ideally a different vendor from the coder (agent: codex) so the review doesn't
        # share its blind spots. Codex support is coming; until then, a fresh Claude
        # session that sees only the task and the diff.
        "reviewer": RoleConfig(agent="claude", model="opus", effort="high"),
    }


def _default_gates() -> list[Gate]:
    return ["ci_real", "spec_tests", "review", "size"]


class KilnConfig(_Strict):
    version: Literal[1] = 1
    autonomy: Autonomy = Autonomy.L1
    host: Literal["github", "local"] = "github"
    parallelism: int = Field(default=1, ge=1, le=16)
    budget: Budget = Field(default_factory=Budget)
    roles: dict[str, RoleConfig] = Field(default_factory=_default_roles)
    gates: list[Gate] = Field(default_factory=_default_gates)
    max_changed_files: int = Field(default=30, ge=1)
    # Commands that verify a change (format, lint, tests), run by Kiln inside the
    # sandbox after the coder finishes. Kiln runs them itself instead of trusting
    # the agent's word. Without any, a change can't be verified and needs a human.
    checks: list[str] = Field(default_factory=list)
    check_timeout_s: int = Field(default=900, ge=10)
    # How many times the fixer may retry after failed checks or a review asking
    # for changes, before the task stops at changes_requested for a human.
    max_fix_rounds: int = Field(default=2, ge=0, le=5)
    # The most tasks the planner may create for one goal.
    max_tasks_per_goal: int = Field(default=8, ge=1, le=30)
    risk: Risk = Field(default_factory=Risk)
    storage: Storage = Field(default_factory=Storage)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)

    @model_validator(mode="after")
    def _required_roles(self) -> KilnConfig:
        missing = {"planner", "coder", "reviewer"} - self.roles.keys()
        if missing:
            raise ValueError(f"roles is missing: {', '.join(sorted(missing))}")
        return self


class ConfigError(Exception):
    pass


def load(path: Path) -> KilnConfig:
    """Read ``kiln.yaml``. A missing file means all defaults."""
    if not path.exists():
        return KilnConfig()
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: not valid YAML: {e}") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")
    try:
        return KilnConfig.model_validate(raw)
    except ValidationError as e:
        raise ConfigError(f"{path}:\n{e}") from e


def dump(config: KilnConfig) -> str:
    data = config.model_dump(mode="json")
    header = (
        "# Kiln project config. See PLAN.md section 3.8.\n"
        "# autonomy: L0 drafts only | L1 human merges (default) | L2/L3 auto-merge by risk\n"
    )
    return header + yaml.safe_dump(data, sort_keys=False)
