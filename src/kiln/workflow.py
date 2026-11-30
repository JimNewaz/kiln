"""Workflows: the menu items in Kiln (fix a bug, build a feature, ...).

A workflow is an ordered list of *stages*. Each stage is one agent with a job,
a model, an access level and a set of verdicts it must choose from. The verdict
decides what happens next:

    next          go to the next stage (or finish after the last one)
    done          finish the job here, successfully (e.g. "no security issues")
    stop          end the job here without finishing it, and tell the human why
    ask           ask the human: show the agent's questions, take their answer (and any
                  websites they allow), then run the same agent again (up to 3 times)
    back:<id>     send the work back to stage <id> (with this stage's feedback),
                  up to ``max_rounds`` times

Access levels:
    read    reads the code (Read, Grep, Glob)
    run     reads and runs commands (adds Bash); file changes are thrown away
    write   changes the code (adds Edit, Write); Kiln commits after the stage

Workflows ship with Kiln (``src/kiln/workflows/*.yaml``). A project can
override one by saving a file with the same name in ``.kiln/workflows/``; the
"Set up agents" screen does that.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from kiln.config import AgentName, Effort

BUILTIN_DIR = Path(__file__).with_name("workflows")
_ID = re.compile(r"^[a-z][a-z0-9_]{0,30}$")


class WorkflowError(Exception):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Stage(_Strict):
    id: str
    title: str
    agent: AgentName = "claude"
    model: str = "opus"
    effort: Effort = "high"
    access: Literal["read", "run", "write"] = "read"
    internet: bool = False
    pause_after: bool = False
    enabled: bool = True
    max_rounds: int = Field(default=2, ge=0, le=5)
    instructions: str
    verdicts: dict[str, str]

    @model_validator(mode="after")
    def _check(self) -> Stage:
        if not _ID.match(self.id):
            raise ValueError(f"stage id {self.id!r}: use lowercase letters, digits and _")
        if not self.verdicts:
            raise ValueError(f"stage {self.id!r} needs at least one verdict")
        for verdict, action in self.verdicts.items():
            if not _ID.match(verdict):
                raise ValueError(f"stage {self.id!r}: bad verdict name {verdict!r}")
            if action not in ("next", "done", "stop", "ask") and not action.startswith("back:"):
                raise ValueError(
                    f"stage {self.id!r}: {verdict} -> {action!r} isn't next/done/stop/ask/back:<id>"
                )
        return self

    def action(self, verdict: str) -> str:
        return self.verdicts[verdict]


class InputSpec(_Strict):
    # text: free text (a bug report, a feature idea). branch: an existing branch
    # to work on; Kiln checks it out and gives the agents its diff against main.
    kind: Literal["text", "branch"] = "text"
    label: str = "Describe the job"
    placeholder: str = ""


class Workflow(_Strict):
    name: str
    title: str
    icon: str = "•"
    description: str = ""
    input: InputSpec = Field(default_factory=InputSpec)
    branch_prefix: str = "job"
    stages: list[Stage]

    @model_validator(mode="after")
    def _check(self) -> Workflow:
        if not _ID.match(self.name):
            raise ValueError(f"workflow name {self.name!r}: use lowercase letters, digits and _")
        ids = [s.id for s in self.stages]
        if len(set(ids)) != len(ids):
            raise ValueError("stage ids must be unique")
        for s in self.stages:
            for action in s.verdicts.values():
                if action.startswith("back:"):
                    target = action.removeprefix("back:")
                    if target not in ids or ids.index(target) >= ids.index(s.id):
                        raise ValueError(
                            f"stage {s.id!r}: back:{target} must name an earlier stage"
                        )
        if not any(s.enabled for s in self.stages):
            raise ValueError("a workflow needs at least one enabled stage")
        return self

    @property
    def active(self) -> list[Stage]:
        return [s for s in self.stages if s.enabled]

    def stage(self, stage_id: str) -> Stage:
        for s in self.stages:
            if s.id == stage_id:
                return s
        raise KeyError(stage_id)

    def flow(self) -> str:
        return " → ".join(s.title.lower() for s in self.active)


def _load_file(path: Path) -> Workflow:
    try:
        data = yaml.safe_load(path.read_text())
        return Workflow.model_validate(data)
    except (yaml.YAMLError, ValidationError, OSError) as e:
        raise WorkflowError(f"{path}: {e}") from e


def project_dir(repo_root: Path) -> Path:
    return repo_root / ".kiln" / "workflows"


def load_all(repo_root: Path | None = None) -> list[Workflow]:
    """Built-in workflows, with any project overrides applied, in menu order."""
    found: dict[str, Workflow] = {}
    for path in sorted(BUILTIN_DIR.glob("*.yaml")):
        wf = _load_file(path)
        found[wf.name] = wf
    if repo_root is not None and project_dir(repo_root).is_dir():
        for path in sorted(project_dir(repo_root).glob("*.yaml")):
            wf = _load_file(path)
            found[wf.name] = wf
    order = {"bug": 0, "feature": 1, "security": 2, "review": 3}
    return sorted(found.values(), key=lambda w: (order.get(w.name, 9), w.name))


def load(name: str, repo_root: Path | None = None) -> Workflow:
    for wf in load_all(repo_root):
        if wf.name == name:
            return wf
    raise WorkflowError(f"no workflow named {name!r}")


def save_project(wf: Workflow, repo_root: Path) -> Path:
    """Save a workflow as this project's version (overrides the built-in)."""
    Workflow.model_validate(wf.model_dump())  # still valid?
    d = project_dir(repo_root)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{wf.name}.yaml"
    path.write_text(yaml.safe_dump(wf.model_dump(mode="json"), sort_keys=False, allow_unicode=True))
    return path


def reset_project(name: str, repo_root: Path) -> None:
    (project_dir(repo_root) / f"{name}.yaml").unlink(missing_ok=True)
