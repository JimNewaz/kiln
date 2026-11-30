"""``kiln go``: from one sentence to a stack of checked, reviewed branches.

    goal --planner--> tasks (in order, with dependencies)
         --for each task, automatically--> coder -> checks -> reviewer -> fixer...
         --> summary: what's ready to merge, what needs you

Code, not an agent, decides what runs next:
- Tasks run in the planner's order. Each builds on the last task that reached
  merge_ready, so the branches form a stack: merging the top one brings in all
  the ready work below it.
- A task whose dependency didn't reach merge_ready is blocked, not attempted.
- Things the planner says need a human (money, accounts, decisions) become
  needs_human tasks and are never run.
- The run stops when ``budget.per_run_usd`` is spent, or when asked to stop.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from kiln import budget, git, roles
from kiln.adapters import AgentAdapter, AgentRequest
from kiln.config import KilnConfig
from kiln.paths import RepoPaths
from kiln.runner import ACTOR, MIN_BUDGET_USD, RunError, RunOutcome, run_agent, run_task
from kiln.sandbox import Sandbox
from kiln.state import Goal, Size, Store, Task, TaskState

S = TaskState
DONE_STATES = {S.MERGE_READY, S.MERGED}


@dataclass
class Agents:
    planner: AgentAdapter
    coder: AgentAdapter
    reviewer: AgentAdapter | None


@dataclass
class GoOutcome:
    goal: Goal
    plan: roles.Plan | None = None
    runs: list[RunOutcome] = field(default_factory=list)
    cost_usd: float = 0.0
    top_branch: str | None = None  # merging this brings in every ready task
    reason: str | None = None


def go(
    store: Store,
    paths: RepoPaths,
    conf: KilnConfig,
    text: str,
    agents: Agents,
    sandbox: Sandbox,
    *,
    stop: threading.Event | None = None,
    goal: Goal | None = None,
    timeout_s: float = 1800.0,
) -> GoOutcome:
    stop = stop or threading.Event()
    goal = goal or store.add_goal(text)
    out = GoOutcome(goal=goal)
    base = git.head(paths.root)

    # 1. Plan.
    try:
        out.plan = _plan(store, paths, conf, goal, agents.planner, base, timeout_s, out)
    except (roles.OutputError, RunError, git.GitError) as e:
        out.reason = f"planning failed: {e}"
        out.goal = store.set_goal(goal.id, "stopped", summary=out.reason)
        return out
    tasks = _create_tasks(store, goal, out.plan)
    out.goal = store.set_goal(goal.id, "running", summary=out.plan.summary)

    # 2. Run each task in order, automatically.
    for task in tasks:
        if stop.is_set():
            out.reason = "stopped on request"
            break
        task = store.get(task.id)
        if task.state != S.PLANNED:
            continue
        waiting = [d for d in task.depends_on if store.get(d).state not in DONE_STATES]
        if waiting:
            states = ", ".join(f"#{d} is {store.get(d).state}" for d in waiting)
            store.transition(task.id, S.BLOCKED, actor=ACTOR, reason=f"waits on {states}")
            continue
        remaining = min(
            conf.budget.per_run_usd - out.cost_usd,
            conf.budget.per_day_usd - budget.spent_today(),
        )
        if remaining < MIN_BUDGET_USD:
            out.reason = (
                f"budget spent (${out.cost_usd:.2f} this run; daily limit "
                f"${conf.budget.per_day_usd:.2f})"
            )
            break
        try:
            run = run_task(
                store,
                paths,
                conf,
                task.id,
                agents.coder,
                sandbox,
                reviewer=agents.reviewer,
                base=base,
                budget_usd=min(remaining, conf.budget.per_task_usd),
                timeout_s=timeout_s,
            )
        except RunError as e:
            store.transition(task.id, S.BLOCKED, actor=ACTOR, reason=str(e)[:2000])
            continue
        out.runs.append(run)
        out.cost_usd += run.cost_usd
        if run.task.state == S.MERGE_READY and run.commit and run.branch:
            base = run.commit  # the next task builds on this one
            out.top_branch = run.branch

    final = store.tasks(goal_id=goal.id)
    ready = sum(t.state in DONE_STATES for t in final)
    summary = f"{ready} of {len(final)} task(s) ready to merge; ${out.cost_usd:.2f} spent"
    if out.reason:
        summary += f"; {out.reason}"
    out.goal = store.set_goal(goal.id, "stopped" if out.reason else "done", summary=summary)
    return out


def _plan(
    store: Store,
    paths: RepoPaths,
    conf: KilnConfig,
    goal: Goal,
    planner: AgentAdapter,
    base: str,
    timeout_s: float,
    out: GoOutcome,
) -> roles.Plan:
    """The planner reads a clean snapshot of the code (no untracked files like .env)."""
    snapshot = paths.state_dir / "worktrees" / f"goal-{goal.id}-plan"
    if snapshot.exists():
        git.remove_worktree(paths.root, snapshot)
    git.add_detached_worktree(paths.root, snapshot, base)
    rc = conf.roles["planner"]
    try:
        result = run_agent(
            store,
            paths,
            planner,
            role="planner",
            goal_id=goal.id,
            request=AgentRequest(
                prompt=roles.planner_prompt(goal.text, conf.max_tasks_per_goal),
                cwd=snapshot,
                model=rc.model,
                effort=rc.effort,
                budget_usd=min(conf.budget.per_task_usd, conf.budget.per_run_usd),
                timeout_s=timeout_s,
                system_append=roles.PLANNER_SYSTEM,
                tools=roles.READ_ONLY_TOOLS,
                allowed_tools=roles.READ_ONLY_TOOLS,
                disallowed_tools=roles.READ_ONLY_DENY,
            ),
        )
    finally:
        git.remove_worktree(paths.root, snapshot)
    out.cost_usd += result.cost_usd
    if not result.ok:
        raise RunError(f"planner failed: {result.error}")
    plan = roles.parse_plan(result.text)
    if not plan.tasks and not plan.needs_human:
        raise roles.OutputError("the planner returned no tasks")
    plan.tasks = plan.tasks[: conf.max_tasks_per_goal]
    store.record(
        "goal.plan", actor=f"{planner.name}:planner", data={"goal_id": goal.id, **plan.model_dump()}
    )
    return plan


def _create_tasks(store: Store, goal: Goal, plan: roles.Plan) -> list[Task]:
    ids: dict[str, int] = {}
    created: list[Task] = []
    for i, pt in enumerate(plan.tasks):
        task = store.add_task(
            pt.title,
            body=pt.body,
            size=Size(pt.size),
            key=f"goal:{goal.id}:{pt.id}",
            actor="planner",
            goal_id=goal.id,
            position=i,
            depends_on=tuple(ids[d] for d in pt.depends_on),
        )
        ids[pt.id] = task.id
        created.append(store.transition(task.id, S.PLANNED, actor="planner"))
    for j, item in enumerate(plan.needs_human):
        task = store.add_task(
            item.title,
            body=item.why,
            size=Size.SMALL,
            key=f"goal:{goal.id}:human:{j}",
            actor="planner",
            goal_id=goal.id,
            position=len(plan.tasks) + j,
        )
        store.transition(task.id, S.NEEDS_HUMAN, actor="planner", reason=item.why[:2000])
    return created
