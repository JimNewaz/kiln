from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kiln import budget, workflow
from kiln import config as cfg
from kiln import gc as gcmod
from kiln.blobs import BlobStore
from kiln.jobs import run_job
from kiln.paths import RepoPaths
from kiln.state import Store


def make_repo(root: Path, name: str = "proj") -> RepoPaths:
    repo = root / name
    repo.mkdir()
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("# p\n")
    subprocess.run([*sh, "add", "-A"], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", "init"], check=True)
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    Store(paths.db).close()
    return paths


def raw_event(db: Path, kind: str, data: dict[str, object], ts: datetime) -> None:
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO events (ts, task_id, kind, actor, data) VALUES (?, NULL, ?, 'x', ?)",
        (ts.isoformat(timespec="milliseconds"), kind, json.dumps(data)),
    )
    con.commit()
    con.close()


# -- daily budget ------------------------------------------------------------------------


def test_spent_today_counts_every_project_and_only_today(tmp_path: Path) -> None:
    a, b = make_repo(tmp_path, "a"), make_repo(tmp_path, "b")
    now = datetime.now(UTC)
    raw_event(a.db, "agent.finish", {"cost_usd": 0.5}, now)
    raw_event(b.db, "agent.finish", {"cost_usd": 0.25}, now)
    raw_event(b.db, "agent.finish", {"cost_usd": 9.0}, now - timedelta(days=2))
    raw_event(b.db, "check.result", {"cost_usd": 100}, now)  # not model usage
    assert budget.spent_today() == pytest.approx(0.75)


def test_daily_limit_stops_a_job(tmp_path: Path, fake_claude: Path) -> None:
    paths = make_repo(tmp_path)
    raw_event(paths.db, "agent.finish", {"cost_usd": 1.0}, datetime.now(UTC))  # earlier today
    conf = cfg.KilnConfig.model_validate(
        {
            "sandbox": {"kind": "none"},
            "budget": {"per_task_usd": 0.5, "per_run_usd": 1.0, "per_day_usd": 1.02},
        }
    )
    with Store(paths.db) as store:
        out = run_job(store, paths, conf, workflow.load("bug"), "a bug")
    assert out.job.state == "stopped"
    assert "today's limit" in out.job.summary
    assert out.results == []  # no agent ran


# -- storage cleanup ----------------------------------------------------------------------


def blob(paths: RepoPaths, content: bytes, age_days: float) -> str:
    digest = BlobStore(paths.blobs).put_bytes(content)
    f = paths.blobs / digest[:2] / f"{digest}.gz"
    t = time.time() - age_days * 86400
    os.utime(f, (t, t))
    return digest


def test_gc_keeps_recent_and_failed_transcripts(tmp_path: Path) -> None:
    paths = make_repo(tmp_path)
    conf = cfg.KilnConfig()
    now = datetime.now(UTC)
    old_ok = blob(paths, b"old transcript of a finished job", 30)
    new_ok = blob(paths, b"recent transcript", 1)
    old_failed = blob(paths, b"transcript of a job that failed", 30)
    orphan = blob(paths, b"nobody points at me", 30)
    with Store(paths.db) as store:
        done = store.add_job("bug", "done one", "x")
        store.update_job(done.id, state="done")
        failed = store.add_job("bug", "failed one", "x")
        store.update_job(failed.id, state="failed")
    raw_event(
        paths.db,
        "agent.finish",
        {"transcript": old_ok, "job_id": done.id},
        now - timedelta(days=30),
    )
    raw_event(
        paths.db, "agent.finish", {"transcript": new_ok, "job_id": done.id}, now - timedelta(days=1)
    )
    raw_event(
        paths.db,
        "agent.finish",
        {"transcript": old_failed, "job_id": failed.id},
        now - timedelta(days=30),
    )
    with Store(paths.db) as store:
        dry = gcmod.collect(store, paths, conf, dry_run=True)
        assert dry.blobs_removed == 2 and BlobStore(paths.blobs).exists(old_ok)
        report = gcmod.collect(store, paths, conf)
    bs = BlobStore(paths.blobs)
    assert not bs.exists(old_ok) and not bs.exists(orphan)
    assert bs.exists(new_ok) and bs.exists(old_failed)
    assert report.blobs_removed == 2 and report.blobs_kept == 2


def test_gc_size_cap_removes_oldest_first(tmp_path: Path) -> None:
    paths = make_repo(tmp_path)
    conf = cfg.KilnConfig.model_validate({"storage": {"max_gb": 1e-6}})  # about 1 KB
    older = blob(paths, os.urandom(800), 2)
    newer = blob(paths, os.urandom(800), 1)
    with Store(paths.db) as store:
        gcmod.collect(store, paths, conf)
    assert not BlobStore(paths.blobs).exists(older)
    assert BlobStore(paths.blobs).exists(newer)


def test_gc_removes_leftover_job_folders_only(tmp_path: Path) -> None:
    paths = make_repo(tmp_path)
    wt = paths.state_dir / "worktrees"
    with Store(paths.db) as store:
        running = store.add_job("bug", "still running", "x")
    for name in ("job-99", f"job-{running.id}", "job-100"):
        (wt / name).mkdir(parents=True)
    old = time.time() - 3 * 86400
    os.utime(wt / "job-99", (old, old))
    os.utime(wt / f"job-{running.id}", (old, old))  # old but its job is still running
    with Store(paths.db) as store:
        report = gcmod.collect(store, paths, cfg.KilnConfig())
    assert report.worktrees_removed == 1
    assert not (wt / "job-99").exists()
    assert (wt / f"job-{running.id}").exists() and (wt / "job-100").exists()  # recent kept


def test_maybe_collect_runs_once_a_day(tmp_path: Path) -> None:
    paths = make_repo(tmp_path)
    with Store(paths.db) as store:
        assert gcmod.maybe_collect(store, paths, cfg.KilnConfig()) is not None
        assert gcmod.maybe_collect(store, paths, cfg.KilnConfig()) is None
        assert len(store.events(kind="storage.gc")) == 1
