from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from kiln import config as cfg
from kiln import git
from kiln.adapters import ClaudeAdapter
from kiln.paths import RepoPaths
from kiln.runner import RunError, RunOutcome, run_task
from kiln.sandbox import NoSandbox
from kiln.state import Size, Store, TaskState

S = TaskState


def make_repo(root: Path, mode: str) -> Path:
    repo = root / "proj"
    repo.mkdir()
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("# proj\n")
    (repo / ".fake_mode").write_text(mode)
    subprocess.run([*sh, "add", "-A"], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", "init"], check=True)
    return repo


@pytest.fixture
def env(tmp_path: Path, fake_claude: Path) -> tuple[Path, RepoPaths, Store]:
    repo = make_repo(tmp_path, "edit")
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    return repo, paths, Store(paths.db)


def _run(paths: RepoPaths, store: Store, task_id: int, **conf: object) -> RunOutcome:
    c = cfg.KilnConfig.model_validate({"sandbox": {"kind": "none"}, **conf})
    return run_task(store, paths, c, task_id, ClaudeAdapter(), NoSandbox(), timeout_s=60)


def set_mode(repo: Path, mode: str) -> None:
    (repo / ".fake_mode").write_text(mode)
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*sh, "commit", "-q", "-am", f"mode {mode}"], check=True)


def test_happy_path_to_merge_ready(env: tuple[Path, RepoPaths, Store]) -> None:
    repo, paths, store = env
    t = store.add_task("Say hello", size=Size.SMALL)
    out = _run(paths, store, t.id, checks=["test -f HELLO.txt", "grep -q hello HELLO.txt"])

    assert out.task.state == S.MERGE_READY
    assert out.files == ["HELLO.txt"]  # no __pycache__ or .DS_Store
    assert all(c.passed for c in out.checks)
    # The branch has Kiln's commit; main and the main checkout are untouched.
    log = git.git(repo, "log", "-1", "--format=%an <%ae>%n%B", "kiln/task-1")
    assert log.startswith("Kiln <kiln@localhost>")
    assert "Kiln-Task: 1" in log
    assert not (repo / "HELLO.txt").exists()
    assert git.git(repo, "log", "--oneline", "main").count("\n") == 0
    # The worktree is cleaned up.
    assert not (paths.state_dir / "worktrees" / "task-1").exists()
    kinds = [e.kind for e in store.events(task_id=t.id)]
    assert kinds.count("check.result") == 2 and "agent.finish" in kinds
    states = [e.data["to"] for e in store.events(task_id=t.id) if e.kind == "task.transition"]
    assert states == ["ready", "coding", "pr_open", "verifying", "merge_ready"]


def test_no_checks_means_needs_human(env: tuple[Path, RepoPaths, Store]) -> None:
    _, paths, store = env
    t = store.add_task("Say hello", size=Size.TRIVIAL)
    out = _run(paths, store, t.id)
    assert out.task.state == S.NEEDS_HUMAN
    assert out.reason is not None and "no checks" in out.reason


def test_failing_check_requests_changes(env: tuple[Path, RepoPaths, Store]) -> None:
    _, paths, store = env
    t = store.add_task("Say hello")
    out = _run(paths, store, t.id, checks=["echo broken; exit 3"])
    assert out.task.state == S.CHANGES_REQUESTED
    [check] = out.checks
    assert check.exit_code == 3 and "broken" in check.output_tail


def test_too_many_files_needs_human(env: tuple[Path, RepoPaths, Store]) -> None:
    repo, paths, store = env
    set_mode(repo, "many")
    t = store.add_task("Generate")
    out = _run(paths, store, t.id, checks=["true"], max_changed_files=5)
    assert out.task.state == S.NEEDS_HUMAN
    assert out.reason is not None and "40 files" in out.reason


@pytest.mark.parametrize(("mode", "fragment"), [("success", "no changes"), ("error", "failed")])
def test_agent_without_result_blocks_and_cleans_up(
    env: tuple[Path, RepoPaths, Store], mode: str, fragment: str
) -> None:
    repo, paths, store = env
    set_mode(repo, mode)
    t = store.add_task("Do nothing")
    out = _run(paths, store, t.id, checks=["true"])
    assert out.task.state == S.BLOCKED
    assert out.task.parked_from == S.CODING
    assert out.reason is not None and fragment in out.reason
    assert not git.branch_exists(repo, "kiln/task-1")  # nothing committed, branch removed


def test_feature_tasks_refused(env: tuple[Path, RepoPaths, Store]) -> None:
    _, paths, store = env
    t = store.add_task("Big thing", size=Size.FEATURE)
    with pytest.raises(RunError, match="feature"):
        _run(paths, store, t.id)
    assert store.get(t.id).state == S.PROPOSED


def test_existing_branch_refused(env: tuple[Path, RepoPaths, Store]) -> None:
    repo, paths, store = env
    t = store.add_task("Say hello")
    git.git(repo, "branch", "kiln/task-1")
    with pytest.raises(RunError, match="already exists"):
        _run(paths, store, t.id)


def test_wrong_state_refused(env: tuple[Path, RepoPaths, Store]) -> None:
    _, paths, store = env
    t = store.add_task("Say hello")
    store.transition(t.id, S.CANCELLED, actor="human")
    with pytest.raises(RunError, match="starts from ready"):
        _run(paths, store, t.id)


def test_git_hooks_never_run(env: tuple[Path, RepoPaths, Store], tmp_path: Path) -> None:
    repo, paths, store = env
    marker = tmp_path / "hook-ran"
    for hook in ("pre-commit", "post-checkout", "commit-msg", "post-commit"):
        h = repo / ".git" / "hooks" / hook
        h.write_text(f"#!/bin/sh\ntouch {marker}\n")
        h.chmod(0o755)
    t = store.add_task("Say hello")
    out = _run(paths, store, t.id, checks=["true"])
    assert out.task.state == S.MERGE_READY
    assert not marker.exists()


def _reviewer() -> ClaudeAdapter:
    return ClaudeAdapter()


def set_file(repo: Path, name: str, content: str) -> None:
    (repo / name).write_text(content)
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*sh, "add", name], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", f"set {name}"], check=True)


def test_review_approves(env: tuple[Path, RepoPaths, Store]) -> None:
    _, paths, store = env
    t = store.add_task("Say hello")
    c = cfg.KilnConfig.model_validate({"sandbox": {"kind": "none"}, "checks": ["true"]})
    out = run_task(store, paths, c, t.id, ClaudeAdapter(), NoSandbox(), reviewer=_reviewer())
    assert out.task.state == S.MERGE_READY
    assert out.review is not None and out.review.approved
    assert out.fix_rounds == 0


def test_review_changes_then_fixer_fixes(env: tuple[Path, RepoPaths, Store]) -> None:
    repo, paths, store = env
    set_file(repo, ".fake_review", "changes-until-fixed")
    t = store.add_task("Say hello")
    c = cfg.KilnConfig.model_validate({"sandbox": {"kind": "none"}, "checks": ["true"]})
    out = run_task(store, paths, c, t.id, ClaudeAdapter(), NoSandbox(), reviewer=_reviewer())
    assert out.task.state == S.MERGE_READY, out.reason
    assert out.fix_rounds == 1
    assert "fixed" in git.git(repo, "show", "kiln/task-1:HELLO.txt")
    states = [e.data["to"] for e in store.events(task_id=t.id) if e.kind == "task.transition"]
    assert states == [
        "ready",
        "coding",
        "pr_open",
        "verifying",
        "changes_requested",
        "verifying",
        "merge_ready",
    ]
    log = git.git(repo, "log", "--format=%s", "main..kiln/task-1")
    assert log.splitlines() == ["fix: Say hello (round 1)", "Say hello"]


def test_failing_check_then_fixer_fixes(env: tuple[Path, RepoPaths, Store]) -> None:
    _, paths, store = env
    t = store.add_task("Say hello")
    out = _run(paths, store, t.id, checks=["grep -q fixed HELLO.txt"])
    assert out.task.state == S.MERGE_READY, out.reason
    assert out.fix_rounds == 1


def test_fix_rounds_run_out(env: tuple[Path, RepoPaths, Store]) -> None:
    repo, paths, store = env
    set_file(repo, ".fake_review", "changes")
    t = store.add_task("Say hello")
    c = cfg.KilnConfig.model_validate(
        {"sandbox": {"kind": "none"}, "checks": ["true"], "max_fix_rounds": 2}
    )
    out = run_task(store, paths, c, t.id, ClaudeAdapter(), NoSandbox(), reviewer=_reviewer())
    assert out.task.state == S.CHANGES_REQUESTED
    assert out.fix_rounds == 2
    assert out.reason is not None and "after 2 fix round" in out.reason
    assert git.branch_exists(repo, "kiln/task-1")  # kept for the human to look at
