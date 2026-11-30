"""Take one task from ready to a checked, reviewed branch.

    ready -> coding            worktree on kiln/task-N; coder works in the sandbox
    coding -> pr_open          Kiln commits on the host (hooks off), as "Kiln"
    pr_open -> verifying       Kiln runs the checks itself, in the sandbox,
                               then the reviewer agent reads the diff
    verifying -> merge_ready   checks pass, review approves, size is fine
    verifying -> changes_requested -> (fixer works, Kiln commits) -> verifying
                               up to ``max_fix_rounds`` times, then it stops there
    verifying -> needs_human   no checks configured, or the change is too big
    any step fails -> blocked  with the reason

The worktree is removed at the end; the branch stays for the human to review and
merge (autonomy L1). Agents never run git: Kiln does, outside the sandbox.

Phase 1 scope: trivial and small tasks; local branches.
"""

from __future__ import annotations

import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kiln import git, roles
from kiln.adapters import AgentAdapter, AgentRequest, AgentResult
from kiln.blobs import BlobStore
from kiln.config import KilnConfig
from kiln.paths import RepoPaths
from kiln.sandbox import Sandbox, SandboxError
from kiln.state import Size, Store, Task, TaskState

S = TaskState
ACTOR = "kiln"
MAX_ACTIVITY_EVENTS = 400
MIN_BUDGET_USD = 0.05


class RunError(Exception):
    """The task can't start; nothing was changed."""


@dataclass
class CheckResult:
    command: str
    exit_code: int | None
    duration_s: float
    output_tail: str
    output_blob: str | None
    timed_out: bool = False
    network_denied: list[str] = field(default_factory=list)
    failed_before: bool = False  # it already failed before the agents changed anything

    @property
    def passed(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass
class RunOutcome:
    task: Task
    branch: str | None = None
    base: str | None = None
    commit: str | None = None
    files: list[str] = field(default_factory=list)
    checks: list[CheckResult] = field(default_factory=list)
    review: roles.Review | None = None
    agent: AgentResult | None = None
    fix_rounds: int = 0
    cost_usd: float = 0.0
    reason: str | None = None


def run_task(
    store: Store,
    paths: RepoPaths,
    conf: KilnConfig,
    task_id: int,
    adapter: AgentAdapter,
    sandbox: Sandbox,
    *,
    reviewer: AgentAdapter | None = None,
    base: str | None = None,
    budget_usd: float | None = None,
    timeout_s: float = 1800.0,
) -> RunOutcome:
    """Run one task. ``base`` is the commit to start from (default: HEAD)."""
    task = store.get(task_id)
    if task.size == Size.FEATURE:
        raise RunError(
            "feature tasks need the test-writer first (Phase 1); "
            "split it into small tasks, or use `kiln go` to have the planner do that"
        )
    if task.state == S.PROPOSED:
        task = store.transition(task.id, S.READY, actor=ACTOR, reason="fast lane")
    elif task.state == S.PLANNED:
        task = store.transition(task.id, S.READY, actor=ACTOR)
    if task.state != S.READY:
        raise RunError(f"task #{task.id} is {task.state}; kiln run starts from ready")

    repo = paths.root
    base = base or git.head(repo)
    branch = f"kiln/task-{task.id}"
    if git.branch_exists(repo, branch):
        raise RunError(f"branch {branch} already exists; delete it or review it first")
    worktree = paths.state_dir / "worktrees" / f"task-{task.id}"
    if worktree.exists():
        git.remove_worktree(repo, worktree)

    budget = min(budget_usd or conf.budget.per_task_usd, conf.budget.per_task_usd)
    out = RunOutcome(task=task, branch=branch, base=base)
    ctx = _Ctx(store, paths, conf, sandbox, task, worktree, timeout_s, budget, out)

    git.add_worktree(repo, worktree, branch, base)
    committed = False
    try:
        out.task = store.transition(
            task.id,
            S.CODING,
            actor=ACTOR,
            expected=S.READY,
            data={"branch": branch, "base": base, "budget_usd": budget},
        )

        # 1. The coder works inside the sandbox.
        prompt = roles.coder_prompt(task.id, task.title, task.body)
        result = ctx.agent(
            "coder", adapter, prompt, roles.CODER_SYSTEM, roles.CODER_TOOLS, roles.CODER_DENY
        )
        if not result.ok:
            return _park(store, out, S.BLOCKED, f"coder failed: {result.error}")
        if not git.changed_files(worktree):
            summary = result.text.strip()[:500] or "no explanation"
            return _park(store, out, S.BLOCKED, f"coder made no changes: {summary}")

        # 2. Kiln commits on the host, with hooks off.
        out.commit = git.commit_all(worktree, _message(task, result.text))
        committed = True
        out.files = git.diff_names(worktree, base)
        out.task = store.transition(
            task.id,
            S.PR_OPEN,
            actor=ACTOR,
            expected=S.CODING,
            data={"commit": out.commit, "files": out.files[:200], "file_count": len(out.files)},
        )

        # 3. Verify; send it back to the fixer until it passes or rounds run out.
        while True:
            out.task = store.transition(task.id, S.VERIFYING, actor=ACTOR)
            feedback = ctx.verify(reviewer)
            if feedback is None:
                break
            reason, details = feedback
            out.reason = reason
            out.task = store.transition(
                task.id,
                S.CHANGES_REQUESTED,
                actor=ACTOR,
                reason=reason,
                data={"round": out.fix_rounds},
            )
            if out.fix_rounds >= conf.max_fix_rounds:
                out.reason = f"{reason} (after {out.fix_rounds} fix round(s))"
                return out
            if ctx.remaining_budget() < MIN_BUDGET_USD:
                out.reason = f"{reason} (task budget spent)"
                return out
            out.fix_rounds += 1
            prompt = roles.fixer_prompt(task.id, task.title, task.body, details)
            result = ctx.agent(
                "fixer", adapter, prompt, roles.CODER_SYSTEM, roles.CODER_TOOLS, roles.CODER_DENY
            )
            if not result.ok:
                return _park(store, out, S.BLOCKED, f"fixer failed: {result.error}")
            if not git.changed_files(worktree):
                return _park(store, out, S.BLOCKED, "fixer made no changes")
            out.commit = git.commit_all(worktree, _message(task, result.text, fix=out.fix_rounds))
            out.files = git.diff_names(worktree, base)
            store.record(
                "task.fixed",
                actor=ACTOR,
                task_id=task.id,
                data={"round": out.fix_rounds, "commit": out.commit},
            )

        # 4. Gates the human must see.
        out.reason = None
        if len(out.files) > conf.max_changed_files:
            limit = conf.max_changed_files
            _park(
                store,
                out,
                S.NEEDS_HUMAN,
                f"{len(out.files)} files changed, over max_changed_files ({limit})",
            )
        elif not conf.checks:
            _park(store, out, S.NEEDS_HUMAN, "no checks in kiln.yaml, so it can't be verified")
        else:
            out.task = store.transition(task.id, S.MERGE_READY, actor=ACTOR)
        return out
    except (SandboxError, git.GitError, OSError) as e:
        return _park(store, out, S.BLOCKED, f"{type(e).__name__}: {e}")
    finally:
        git.remove_worktree(repo, worktree)
        if not committed:
            git.delete_branch(repo, branch)
            out.branch = None


def _message(task: Task, summary: str, fix: int = 0) -> str:
    title = task.title if not fix else f"fix: {task.title} (round {fix})"
    return f"{title}\n\n{summary.strip()[:4000]}\n\nKiln-Task: {task.id}\n"


def _park(store: Store, out: RunOutcome, state: TaskState, reason: str) -> RunOutcome:
    out.reason = reason
    out.task = store.transition(out.task.id, state, actor=ACTOR, reason=reason[:2000])
    return out


@dataclass
class _Ctx:
    store: Store
    paths: RepoPaths
    conf: KilnConfig
    sandbox: Sandbox
    task: Task
    worktree: Path
    timeout_s: float
    budget: float
    out: RunOutcome

    def remaining_budget(self) -> float:
        return self.budget - self.out.cost_usd

    def agent(
        self,
        role: str,
        adapter: AgentAdapter,
        prompt: str,
        system: str,
        tools: tuple[str, ...],
        deny: tuple[str, ...],
    ) -> AgentResult:
        rc = self.conf.roles["coder" if role == "fixer" else role]
        result = run_agent(
            self.store,
            self.paths,
            adapter,
            role=role,
            task_id=self.task.id,
            request=AgentRequest(
                prompt=prompt,
                cwd=self.worktree,
                model=rc.model,
                effort=rc.effort,
                budget_usd=max(self.remaining_budget(), MIN_BUDGET_USD),
                timeout_s=self.timeout_s,
                system_append=system,
                tools=tools,
                allowed_tools=tools,
                disallowed_tools=deny,
            ),
        )
        self.out.cost_usd += result.cost_usd
        if role in ("coder", "fixer"):
            self.out.agent = result
        return result

    def verify(self, reviewer: AgentAdapter | None) -> tuple[str, str] | None:
        """Run checks, then review. Return (reason, feedback for the fixer) or None if good."""
        out = self.out
        out.checks = [
            run_check(
                self.store,
                self.paths,
                self.sandbox,
                self.worktree,
                self.task.id,
                cmd,
                self.conf.check_timeout_s,
            )
            for cmd in self.conf.checks
        ]
        failed = [(c.command, c.output_tail) for c in out.checks if not c.passed]
        if failed:
            names = ", ".join(cmd for cmd, _ in failed)
            return f"checks failed: {names}", roles.feedback_from_checks(failed)

        if reviewer is None or "review" not in self.conf.gates:
            self.store.record(
                "review.skipped",
                actor=ACTOR,
                task_id=self.task.id,
                data={"why": "no reviewer" if reviewer is None else "gate off"},
            )
            return None
        if out.base is None:
            return None
        diff = git.diff(self.worktree, out.base)
        prompt = roles.reviewer_prompt(self.task.title, self.task.body, diff)
        result = self.agent(
            "reviewer",
            reviewer,
            prompt,
            roles.REVIEWER_SYSTEM,
            roles.READ_ONLY_TOOLS,
            roles.READ_ONLY_DENY,
        )
        if not result.ok:
            return f"reviewer failed: {result.error}", "The reviewer could not finish; try again."
        try:
            review = roles.parse_review(result.text)
        except roles.OutputError as e:
            return f"reviewer reply unusable: {e}"[:500], "The review could not be read."
        out.review = review
        self.store.record(
            "review.result",
            actor=f"{reviewer.name}:reviewer",
            task_id=self.task.id,
            data={
                "approved": review.approved,
                "verdict": review.verdict,
                "summary": review.summary[:1000],
                "findings": [f.model_dump() for f in review.findings[:30]],
            },
        )
        if review.approved:
            return None
        n = len(review.blocking) or 1
        return f"review requested changes ({n} blocking)", roles.feedback_from_review(review)


def run_agent(
    store: Store,
    paths: RepoPaths,
    adapter: AgentAdapter,
    *,
    role: str,
    request: AgentRequest,
    task_id: int | None = None,
    goal_id: int | None = None,
    job_id: int | None = None,
) -> AgentResult:
    """Run one agent, streaming its activity into the event log for ``kiln watch``."""
    actor = f"{adapter.name}:{role}"
    start_id = store.record(
        "agent.start",
        actor=actor,
        task_id=task_id,
        data={
            "role": role,
            "model": request.model,
            "effort": request.effort,
            "budget_usd": round(request.budget_usd, 2),
            "goal_id": goal_id,
            "job_id": job_id,
        },
    )
    sink = _ActivitySink(store, actor, role, task_id, start_id, goal_id, job_id)
    result = adapter.run(request, on_event=sink)
    digest = None
    if result.transcript is not None and result.transcript.exists():
        digest = BlobStore(paths.blobs).put_file(result.transcript)
        result.transcript.unlink()
    store.record(
        "agent.finish",
        actor=actor,
        task_id=task_id,
        data={
            "role": role,
            "start_id": start_id,
            "goal_id": goal_id,
            "job_id": job_id,
            "ok": result.ok,
            "error": result.error,
            "cost_usd": round(result.cost_usd, 4),
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "duration_s": round(result.duration_s, 1),
            "tool_calls": result.tool_calls,
            "num_turns": result.num_turns,
            "permission_denials": result.permission_denials,
            "inherited": result.inherited,
            "sandbox": result.sandbox,
            "network_allowed": result.network_allowed,
            "network_denied": result.network_denied[:50],
            "transcript": digest,
        },
    )
    return result


class _ActivitySink:
    """Turns an agent's stream into short ``agent.activity`` events (tools used, notes)."""

    def __init__(
        self,
        store: Store,
        actor: str,
        role: str,
        task_id: int | None,
        start_id: int,
        goal_id: int | None,
        job_id: int | None = None,
    ) -> None:
        self.store, self.actor, self.role = store, actor, role
        self.task_id, self.start_id, self.goal_id, self.count = task_id, start_id, goal_id, 0
        self.job_id = job_id

    def __call__(self, event: dict[str, Any]) -> None:
        if event.get("type") != "assistant" or self.count >= MAX_ACTIVITY_EVENTS:
            return
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                line = f"{block.get('name', '?')} {_summarize(block.get('input'))}".strip()
            elif block.get("type") == "text" and str(block.get("text", "")).strip():
                line = "> " + " ".join(str(block["text"]).split())
            else:
                continue
            self.count += 1
            self.store.record(
                "agent.activity",
                actor=self.actor,
                task_id=self.task_id,
                data={
                    "role": self.role,
                    "start_id": self.start_id,
                    "line": line[:200],
                    "goal_id": self.goal_id,
                    "job_id": self.job_id,
                },
            )


def _summarize(tool_input: object) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in ("file_path", "path", "pattern", "command", "description"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return " ".join(value.split())[:160]
    return ""


def run_check(
    store: Store,
    paths: RepoPaths,
    sandbox: Sandbox,
    worktree: Path,
    task_id: int | None,
    command: str,
    timeout_s: int,
    *,
    job_id: int | None = None,
    kind: str = "check",
) -> CheckResult:
    """Run one check in the sandbox. ``kind="baseline"`` marks a run before any change."""
    started = time.monotonic()
    timed_out = False
    exit_code: int | None = None
    denied: list[str] = []
    store.record(
        f"{kind}.start", actor=ACTOR, task_id=task_id, data={"command": command, "job_id": job_id}
    )
    with tempfile.TemporaryFile() as output, sandbox.session(worktree) as box:
        argv = box.wrap(["/bin/sh", "-c", command])
        try:
            proc = subprocess.run(
                argv,
                cwd=worktree,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                pass_fds=box.pass_fds,
                timeout=timeout_s,
                check=False,
            )
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
        output.seek(0)
        raw = output.read()
        denied = sorted({d.split(" ")[0] for d in box.net.denied})
    digest = BlobStore(paths.blobs).put_bytes(raw) if raw else None
    tail = raw[-4000:].decode("utf-8", errors="replace")
    check = CheckResult(
        command, exit_code, time.monotonic() - started, tail, digest, timed_out, denied
    )
    store.record(
        f"{kind}.result",
        actor=ACTOR,
        task_id=task_id,
        data={
            "command": command,
            "passed": check.passed,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "duration_s": round(check.duration_s, 1),
            "output": digest,
            "job_id": job_id,
            "network_denied": denied[:20],
        },
    )
    return check
