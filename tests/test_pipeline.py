from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from rich.console import Console

from kiln import config as cfg
from kiln import git
from kiln.adapters import ClaudeAdapter
from kiln.paths import RepoPaths
from kiln.pipeline import Agents, go
from kiln.sandbox import NoSandbox
from kiln.state import Store, TaskState
from kiln.watch import Watcher

S = TaskState
CONF = {"sandbox": {"kind": "none"}, "checks": ["test -f HELLO.txt"]}


def make_repo(root: Path, files: dict[str, str]) -> Path:
    repo = root / "proj"
    repo.mkdir()
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for name, content in {"README.md": "# proj\n", ".fake_mode": "edit", **files}.items():
        (repo / name).write_text(content)
    subprocess.run([*sh, "add", "-A"], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", "init"], check=True)
    return repo


def agents() -> Agents:
    return Agents(planner=ClaudeAdapter(), coder=ClaudeAdapter(), reviewer=ClaudeAdapter())


def start(tmp_path: Path, files: dict[str, str] | None = None) -> tuple[Path, RepoPaths, Store]:
    repo = make_repo(tmp_path, files or {})
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    return repo, paths, Store(paths.db)


def test_goal_runs_end_to_end(tmp_path: Path, fake_claude: Path) -> None:
    repo, paths, store = start(tmp_path)
    conf = cfg.KilnConfig.model_validate(CONF)
    out = go(store, paths, conf, "say hello twice", agents(), NoSandbox(), timeout_s=60)

    tasks = store.tasks(goal_id=out.goal.id)
    assert [(t.title, t.state) for t in tasks] == [
        ("Say hello", S.MERGE_READY),
        ("Say it again", S.MERGE_READY),
        ("Buy a domain", S.NEEDS_HUMAN),  # the planner's needs-human item, never run
    ]
    assert tasks[1].depends_on == (tasks[0].id,)
    assert out.goal.state == "done"
    assert "2 of 3" in out.goal.summary
    # Stacked: task 2 builds on task 1, so the top branch carries both.
    assert out.top_branch == f"kiln/task-{tasks[1].id}"
    assert git.git(repo, "show", f"{out.top_branch}:HELLO.txt").count("hello") == 2
    # Agents ran in order: planner, then coder and reviewer for each task.
    roles = [e.data["role"] for e in store.events(kind="agent.start")]
    assert roles == ["planner", "coder", "reviewer", "coder", "reviewer"]
    assert out.cost_usd == pytest.approx(0.0123 * 5)


def test_blocked_dependency_skips_dependent(tmp_path: Path, fake_claude: Path) -> None:
    _, paths, store = start(tmp_path)
    conf = cfg.KilnConfig.model_validate({**CONF, "checks": ["false"], "max_fix_rounds": 0})
    out = go(store, paths, conf, "say hello twice", agents(), NoSandbox(), timeout_s=60)
    t1, t2, _ = store.tasks(goal_id=out.goal.id)
    assert t1.state == S.CHANGES_REQUESTED
    assert t2.state == S.BLOCKED
    reason = [e for e in store.events(task_id=t2.id) if e.kind == "task.transition"][-1]
    assert "waits on" in reason.data["reason"]
    assert out.top_branch is None


def test_bad_plan_stops_goal(tmp_path: Path, fake_claude: Path) -> None:
    _, paths, store = start(tmp_path, {".fake_plan": '{"tasks": "not a list"}'})
    out = go(store, paths, cfg.KilnConfig.model_validate(CONF), "x", agents(), NoSandbox())
    assert out.goal.state == "stopped"
    assert out.reason is not None and "planning failed" in out.reason
    assert store.tasks(goal_id=out.goal.id) == []


def test_run_budget_stops_goal(tmp_path: Path, fake_claude: Path) -> None:
    _, paths, store = start(tmp_path)
    conf = cfg.KilnConfig.model_validate(
        {**CONF, "budget": {"per_task_usd": 0.06, "per_run_usd": 0.06, "per_day_usd": 1}}
    )
    out = go(store, paths, conf, "say hello twice", agents(), NoSandbox(), timeout_s=60)
    assert out.goal.state == "stopped"
    assert out.reason is not None and "budget" in out.reason
    assert any(t.state == S.PLANNED for t in store.tasks(goal_id=out.goal.id))


def test_planner_sees_no_untracked_files(
    tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, paths, store = start(tmp_path)
    (repo / ".env").write_text("SECRET=1")  # untracked, like a real .env
    record = tmp_path / "rec.json"
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))
    go(store, paths, cfg.KilnConfig.model_validate(CONF), "x", agents(), NoSandbox())
    planner = json.loads(Path(f"{record}.planner").read_text())
    assert planner["cwd"] != str(repo)  # a snapshot, not the live checkout
    assert "README.md" in planner["files"] and ".env" not in planner["files"]
    assert not Path(planner["cwd"]).exists()  # removed after planning


def test_watch_renders_the_team(tmp_path: Path, fake_claude: Path) -> None:
    _, paths, store = start(tmp_path)
    go(
        store,
        paths,
        cfg.KilnConfig.model_validate(CONF),
        "say hello twice",
        agents(),
        NoSandbox(),
        timeout_s=60,
    )
    w = Watcher(store)
    w.poll()
    console = Console(width=140, height=40, record=True, color_system=None)
    console.print(w.render())
    screen = console.export_text()
    for needle in (
        "goal #1",
        "say hello twice",
        "Say hello",
        "merge_ready",
        "needs_human",
        "approved",
        "✓ 1",
        "review approved",
    ):
        assert needle in screen, needle
    assert w.cost == pytest.approx(0.0123 * 5)


def test_upgrade_from_schema_1(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    raw = sqlite3.connect(db)
    raw.executescript(
        """
        CREATE TABLE tasks (id INTEGER PRIMARY KEY, key TEXT UNIQUE, title TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '', size TEXT NOT NULL, state TEXT NOT NULL,
            parked_from TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, task_id INTEGER,
            kind TEXT NOT NULL, actor TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}');
        INSERT INTO tasks VALUES (1, NULL, 'old task', '', 'small', 'ready', NULL, 't', 't');
        PRAGMA user_version=1;
        """
    )
    raw.close()
    with Store(db) as store:
        [t] = store.tasks()
        assert t.title == "old task" and t.goal_id is None and t.depends_on == ()
        g = store.add_goal("new goal")
        store.add_task("child", goal_id=g.id, depends_on=(t.id,))
        assert [x.title for x in store.tasks(goal_id=g.id)] == ["child"]
