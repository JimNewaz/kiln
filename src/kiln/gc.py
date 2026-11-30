"""Storage cleanup (PLAN.md section 3.9).

- Agent transcripts and check output (the ``blobs/`` folder) are kept for
  ``storage.transcript_days``. For jobs that failed or stopped, they're kept for
  ``storage.failed_transcript_days``, so you can look into what went wrong.
- If ``blobs/`` is still over ``storage.max_gb``, the oldest go first.
- Leftover job folders (worktrees) from runs that crashed are removed.
- The event log itself is never touched: it's the record of what happened.
  An event can point at a transcript that has since been cleaned up.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from kiln import git
from kiln.config import KilnConfig
from kiln.paths import RepoPaths
from kiln.state import Store, TaskState

BLOB_KINDS = {"agent.finish": "transcript", "check.result": "output", "baseline.result": "output"}
FAILED_JOB = {"stopped", "failed"}
FAILED_TASK = {TaskState.BLOCKED, TaskState.NEEDS_HUMAN, TaskState.CHANGES_REQUESTED}
DAY = 86400.0


@dataclass
class Report:
    blobs_removed: int = 0
    bytes_freed: int = 0
    blobs_kept: int = 0
    bytes_kept: int = 0
    worktrees_removed: int = 0

    def __str__(self) -> str:
        return (f"removed {self.blobs_removed} transcript(s), {self.bytes_freed / 1e6:.1f} MB; "
                f"kept {self.blobs_kept} ({self.bytes_kept / 1e6:.1f} MB); "
                f"removed {self.worktrees_removed} leftover job folder(s)")  # fmt: skip


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def collect(
    store: Store, paths: RepoPaths, conf: KilnConfig, *, dry_run: bool = False,
    now: float | None = None,
) -> Report:  # fmt: skip
    now = now or time.time()
    keep_until = now - conf.storage.transcript_days * DAY
    keep_failed_until = now - conf.storage.failed_transcript_days * DAY
    failed_jobs = {j.id for j in store.jobs(limit=100_000) if j.state in FAILED_JOB}
    failed_tasks = {t.id for t in store.tasks() if t.state in FAILED_TASK}

    # Newest reference wins: a blob used by a recent event is kept.
    newest: dict[str, float] = {}
    for kind, key in BLOB_KINDS.items():
        for e in store.events(kind=kind):
            digest = e.data.get(key)
            if not isinstance(digest, str):
                continue
            failed = e.data.get("job_id") in failed_jobs or e.task_id in failed_tasks
            cutoff = keep_failed_until if failed else keep_until
            # Express "kept until" as an age the blob must be younger than.
            effective = _ts(e.ts) - cutoff
            newest[digest] = max(newest.get(digest, float("-inf")), effective)

    report = Report()
    files = sorted(paths.blobs.rglob("*.gz"), key=lambda p: p.stat().st_mtime) \
        if paths.blobs.exists() else []  # fmt: skip
    survivors: list[Path] = []
    for f in files:
        digest = f.name.removesuffix(".gz")
        size = f.stat().st_size
        referenced = digest in newest
        expired = newest[digest] < 0 if referenced else f.stat().st_mtime < keep_until
        if expired:
            report.blobs_removed += 1
            report.bytes_freed += size
            if not dry_run:
                f.unlink(missing_ok=True)
        else:
            survivors.append(f)

    # Size cap: oldest first, until under the limit.
    cap = int(conf.storage.max_gb * 1e9)
    total = sum(f.stat().st_size for f in survivors)
    for f in list(survivors):
        if total <= cap:
            break
        size = f.stat().st_size
        total -= size
        survivors.remove(f)
        report.blobs_removed += 1
        report.bytes_freed += size
        if not dry_run:
            f.unlink(missing_ok=True)
    report.blobs_kept = len(survivors)
    report.bytes_kept = total

    report.worktrees_removed = _clean_worktrees(store, paths, dry_run)
    return report


def _clean_worktrees(store: Store, paths: RepoPaths, dry_run: bool) -> int:
    root = paths.state_dir / "worktrees"
    if not root.is_dir():
        return 0
    active = {f"job-{j.id}" for j in store.jobs(limit=1000) if j.state in ("running", "paused")}
    busy_tasks = {TaskState.CODING, TaskState.PR_OPEN, TaskState.VERIFYING}
    active |= {f"task-{t.id}" for t in store.tasks() if t.state in busy_tasks}
    removed = 0
    for d in root.iterdir():
        # Recent folders may belong to a run in another terminal: leave them for a day.
        if d.name in active or time.time() - d.stat().st_mtime < DAY:
            continue
        removed += 1
        if not dry_run:
            git.remove_worktree(paths.root, d)
            if d.exists():
                import shutil

                shutil.rmtree(d, ignore_errors=True)
    if removed and not dry_run:
        git.git(paths.root, "worktree", "prune", check=False)
    return removed


def maybe_collect(store: Store, paths: RepoPaths, conf: KilnConfig) -> Report | None:
    """Run at most once a day (called when the app starts)."""
    marker = paths.state_dir / ".last-gc"
    try:
        if marker.exists() and time.time() - marker.stat().st_mtime < DAY:
            return None
        marker.touch()
    except OSError:
        return None
    report = collect(store, paths, conf)
    store.record("storage.gc", actor="kiln", data={
        "blobs_removed": report.blobs_removed, "bytes_freed": report.bytes_freed,
        "worktrees_removed": report.worktrees_removed})  # fmt: skip
    return report
