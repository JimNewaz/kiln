"""Pick a workflow from a request typed in plain words ("the calendar shows the wrong date").

A small, fast model reads the request and picks one of the menu's workflows. It
has no tools at all: it only sees the request and the menu. If that fails for
any reason, simple keyword rules decide instead. Either way, the human confirms
on the next screen before anything runs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, ValidationError

from kiln import git, roles
from kiln.adapters import AgentAdapter, AgentRequest
from kiln.config import KilnConfig
from kiln.paths import RepoPaths
from kiln.runner import run_agent
from kiln.state import Store
from kiln.workflow import Workflow

ROUTER_MODEL = "haiku"


@dataclass
class Route:
    workflow: str
    title: str
    why: str
    by: str  # "model" or "keywords"
    branch: str | None = None  # for workflows that take a branch


class _Reply(BaseModel):
    model_config = ConfigDict(extra="ignore")
    workflow: str
    title: str = ""
    why: str = ""
    branch: str | None = None


_KEYWORDS: list[tuple[str, re.Pattern[str]]] = [
    (
        "security",
        re.compile(
            r"\b(security|secure|vulnerab\w*|exploit|injection|xss|csrf|"
            r"secrets?|leak\w*|auth\w* (bypass|hole)|pentest|audit)\b",
            re.I,
        ),
    ),
    (
        "review",
        re.compile(
            r"\b(review|look over|check (my|this|the) (branch|pr|changes?)|"
            r"pull request|pr #?\d+)\b",
            re.I,
        ),
    ),
    (
        "bug",
        re.compile(
            r"\b(bug|broken|break[s]?|crash\w*|error|exception|fail\w*|wrong|"
            r"not (work\w*|show\w*|load\w*|sync\w*)|doesn'?t|can'?t|won'?t|issue|"
            r"fix|incorrect|missing|stuck|slow|complain\w*)\b",
            re.I,
        ),
    ),
    (
        "feature",
        re.compile(
            r"\b(add|build|create|implement|support|new|feature|allow|let "
            r"users?|integrate|export|import|make it)\b",
            re.I,
        ),
    ),
]


def by_keywords(text: str, workflows: list[Workflow], branches: list[str]) -> Route:
    names = {w.name for w in workflows}
    title = _title(text)
    branch = next((b for b in branches if b in text), None)
    if branch and "review" in names:
        return Route("review", title, f"it names the branch {branch}", "keywords", branch)
    for name, pattern in _KEYWORDS:
        if name in names and (m := pattern.search(text)):
            if name == "review" and not branches:
                continue
            return Route(name, title, f'it says "{m.group(0)}"', "keywords")
    fallback = "feature" if "feature" in names else workflows[0].name
    return Route(fallback, title, "no clear signal, so it's treated as a new request", "keywords")


def _title(text: str) -> str:
    first = " ".join(text.strip().split())
    return first[:80] + ("…" if len(first) > 80 else "")


def system_prompt(workflows: list[Workflow], branches: list[str]) -> str:
    menu = "\n".join(f'- "{w.name}": {w.title}. {w.description}' for w in workflows)
    branch_note = (f"Local branches: {', '.join(branches[:30])}." if branches
                   else "There are no other branches.")  # fmt: skip
    return (
        "You are Kiln's router. Kiln runs a team of coding agents. Read the human's request "
        "and pick the one workflow that fits it best. You have no tools; just answer.\n\n"
        f"Workflows:\n{menu}\n\n{branch_note} If you pick a workflow that reviews a branch, "
        "set branch to one of these.\n\n"
        "Reply with exactly one JSON object in a ```json fenced block:\n"
        '{"workflow": "<name>", "title": "<the request as a short title, under 80 '
        'characters>", "why": "<a few words>", "branch": null}'
    )


def route(
    text: str,
    workflows: list[Workflow],
    *,
    store: Store,
    paths: RepoPaths,
    conf: KilnConfig,
    adapter: AgentAdapter | None,
) -> Route:
    """Ask a small model which workflow fits; fall back to keywords on any trouble."""
    base = git.default_base(paths.root)
    branches = [b for b in git.local_branches(paths.root) if b != base]
    fallback = by_keywords(text, workflows, branches)
    if adapter is None:
        return fallback
    result = run_agent(
        store, paths, adapter, role="router",
        request=AgentRequest(
            prompt=f"The request:\n{text.strip()}", cwd=paths.root, model=ROUTER_MODEL,
            effort="low", budget_usd=0.10, timeout_s=90,
            system_append=system_prompt(workflows, branches),
            tools=(), allowed_tools=(), disallowed_tools=("Bash", "Edit", "Write", "Read"),
        ),
    )  # fmt: skip
    if not result.ok:
        return fallback
    try:
        reply = _Reply.model_validate(roles.last_json_object(result.text))
    except (roles.OutputError, ValidationError):
        return fallback
    names = {w.name: w for w in workflows}
    if reply.workflow not in names:
        return fallback
    wf = names[reply.workflow]
    branch = reply.branch if reply.branch in branches else None
    if wf.input.kind == "branch" and branch is None:
        branch = fallback.branch
    return Route(wf.name, reply.title.strip()[:80] or fallback.title,
                 reply.why.strip()[:120] or "picked by the model", "model", branch)  # fmt: skip
