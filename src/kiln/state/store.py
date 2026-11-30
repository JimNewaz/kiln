"""SQLite store: tasks plus an append-only event log.

- Every state change and its event are written in one transaction.
- Transitions are compare-and-swap on the current state, so two workers can't
  both move the same task.
- Triggers reject UPDATE and DELETE on ``events``: the log is an audit trail.
- Tasks with a ``key`` (for example ``gh:issue:12``) are idempotent: adding the
  same key twice returns the existing task.
- A *goal* is one request from the human ("add dark mode"). The planner splits it
  into tasks, which point back at the goal and may depend on each other.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kiln.state.machine import PARKED, InvalidTransition, Size, TaskState, check_transition

SCHEMA_VERSION = 3

_SCHEMA = """
CREATE TABLE tasks (
    id          INTEGER PRIMARY KEY,
    key         TEXT UNIQUE,
    title       TEXT NOT NULL,
    body        TEXT NOT NULL DEFAULT '',
    size        TEXT NOT NULL,
    state       TEXT NOT NULL,
    parked_from TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE events (
    id      INTEGER PRIMARY KEY,
    ts      TEXT NOT NULL,
    task_id INTEGER REFERENCES tasks(id),
    kind    TEXT NOT NULL,
    actor   TEXT NOT NULL,
    data    TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX events_task ON events(task_id, id);
CREATE INDEX events_kind ON events(kind, id);
CREATE TRIGGER events_no_update BEFORE UPDATE ON events
    BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
    BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
"""

# Each entry upgrades the schema from version N to N + 1.
_MIGRATIONS: dict[int, str] = {
    1: """
CREATE TABLE goals (
    id         INTEGER PRIMARY KEY,
    text       TEXT NOT NULL,
    state      TEXT NOT NULL,
    summary    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
ALTER TABLE tasks ADD COLUMN goal_id INTEGER REFERENCES goals(id);
ALTER TABLE tasks ADD COLUMN depends_on TEXT NOT NULL DEFAULT '[]';
ALTER TABLE tasks ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
CREATE INDEX tasks_goal ON tasks(goal_id, position);
""",
    2: """
CREATE TABLE jobs (
    id         INTEGER PRIMARY KEY,
    workflow   TEXT NOT NULL,
    title      TEXT NOT NULL,
    input      TEXT NOT NULL,
    state      TEXT NOT NULL,
    stage      TEXT,
    branch     TEXT,
    base       TEXT,
    summary    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
""",
}

JOB_STATES = ("running", "paused", "done", "stopped", "failed")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class Task:
    id: int
    key: str | None
    title: str
    body: str
    size: Size
    state: TaskState
    parked_from: TaskState | None
    created_at: str
    updated_at: str
    goal_id: int | None = None
    depends_on: tuple[int, ...] = ()
    position: int = 0

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> Task:
        return cls(
            id=r["id"],
            key=r["key"],
            title=r["title"],
            body=r["body"],
            size=Size(r["size"]),
            state=TaskState(r["state"]),
            parked_from=TaskState(r["parked_from"]) if r["parked_from"] else None,
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            goal_id=r["goal_id"],
            depends_on=tuple(json.loads(r["depends_on"] or "[]")),
            position=r["position"],
        )


@dataclass(frozen=True)
class Goal:
    id: int
    text: str
    state: str  # planning | running | done | stopped
    summary: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Job:
    """One run of a workflow (fix this bug, build that feature)."""

    id: int
    workflow: str
    title: str
    input: str
    state: str  # running | paused | done | stopped | failed
    stage: str | None
    branch: str | None
    base: str | None
    summary: str
    created_at: str
    updated_at: str

    @property
    def finished(self) -> bool:
        return self.state in ("done", "stopped", "failed")


@dataclass(frozen=True)
class Event:
    id: int
    ts: str
    task_id: int | None
    kind: str
    actor: str
    data: dict[str, Any]


class StaleState(Exception):
    """The task changed under us; re-read it and decide again."""


class UnknownTask(Exception):
    pass


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._db = sqlite3.connect(path, isolation_level=None, timeout=10.0)
        self._db.row_factory = sqlite3.Row
        # Switching a fresh database to WAL can briefly fail while another opener holds
        # the lock (the busy timeout doesn't cover it), so retry for a few seconds.
        for attempt in range(50):
            try:
                self._db.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:
                if attempt == 49:
                    raise
                time.sleep(0.1)
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._migrate()

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._db
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def _migrate(self) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"{self.path}: schema version {version} is newer than this Kiln "
                f"({SCHEMA_VERSION}); upgrade Kiln"
            )
        with self._tx() as db:
            # Another process or thread may have migrated while we waited for the lock.
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                return
            # Not executescript(): it commits on its own and would break the transaction.
            if version == 0:
                for stmt in _split_sql(_SCHEMA):
                    db.execute(stmt)
                version = 1
            while version < SCHEMA_VERSION:
                for stmt in _split_sql(_MIGRATIONS[version]):
                    db.execute(stmt)
                version += 1
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    # -- events ---------------------------------------------------------------

    def _insert_event(
        self,
        db: sqlite3.Connection,
        kind: str,
        actor: str,
        data: dict[str, Any] | None,
        task_id: int | None,
    ) -> int:
        cur = db.execute(
            "INSERT INTO events (ts, task_id, kind, actor, data) VALUES (?, ?, ?, ?, ?)",
            (now(), task_id, kind, actor, json.dumps(data or {}, sort_keys=True)),
        )
        return _rowid(cur)

    def record(
        self,
        kind: str,
        *,
        actor: str,
        data: dict[str, Any] | None = None,
        task_id: int | None = None,
    ) -> int:
        with self._tx() as db:
            return self._insert_event(db, kind, actor, data, task_id)

    def events(
        self, *, task_id: int | None = None, kind: str | None = None, limit: int | None = None
    ) -> list[Event]:
        sql = "SELECT * FROM events WHERE 1=1"
        args: list[object] = []
        if task_id is not None:
            sql += " AND task_id = ?"
            args.append(task_id)
        if kind is not None:
            sql += " AND kind = ?"
            args.append(kind)
        sql += " ORDER BY id"
        rows = self._db.execute(sql, args).fetchall()
        if limit is not None:
            rows = rows[-limit:]
        return [
            Event(r["id"], r["ts"], r["task_id"], r["kind"], r["actor"], json.loads(r["data"]))
            for r in rows
        ]

    # -- tasks ----------------------------------------------------------------

    def add_task(
        self,
        title: str,
        *,
        body: str = "",
        size: Size = Size.SMALL,
        key: str | None = None,
        actor: str = "human",
        goal_id: int | None = None,
        depends_on: tuple[int, ...] = (),
        position: int = 0,
    ) -> Task:
        title = title.strip()
        if not title:
            raise ValueError("a task needs a title")
        with self._tx() as db:
            if key is not None:
                row = db.execute("SELECT * FROM tasks WHERE key = ?", (key,)).fetchone()
                if row is not None:
                    return Task.from_row(row)
            ts = now()
            cur = db.execute(
                "INSERT INTO tasks (key, title, body, size, state, created_at, updated_at, "
                "goal_id, depends_on, position) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (key, title, body, size.value, TaskState.PROPOSED.value, ts, ts,
                 goal_id, json.dumps(list(depends_on)), position),
            )  # fmt: skip
            task_id = _rowid(cur)
            self._insert_event(
                db,
                "task.created",
                actor,
                {"title": title, "size": size.value, "key": key, "goal_id": goal_id,
                 "depends_on": list(depends_on)},
                task_id,
            )  # fmt: skip
            row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return Task.from_row(row)

    def get(self, task_id: int) -> Task:
        row = self._db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise UnknownTask(task_id)
        return Task.from_row(row)

    def tasks(
        self, states: set[TaskState] | None = None, *, goal_id: int | None = None
    ) -> list[Task]:
        if goal_id is None:
            rows = self._db.execute("SELECT * FROM tasks ORDER BY id").fetchall()
        else:
            rows = self._db.execute(
                "SELECT * FROM tasks WHERE goal_id = ? ORDER BY position, id", (goal_id,)
            ).fetchall()
        out = [Task.from_row(r) for r in rows]
        return [t for t in out if states is None or t.state in states]

    # -- goals ----------------------------------------------------------------

    def add_goal(self, text: str, *, actor: str = "human") -> Goal:
        text = text.strip()
        if not text:
            raise ValueError("a goal needs some text")
        with self._tx() as db:
            ts = now()
            cur = db.execute(
                "INSERT INTO goals (text, state, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (text, "planning", ts, ts),
            )
            goal_id = _rowid(cur)
            self._insert_event(db, "goal.created", actor, {"goal_id": goal_id, "text": text}, None)
        return self.goal(goal_id)

    def goal(self, goal_id: int) -> Goal:
        row = self._db.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
        if row is None:
            raise UnknownTask(f"goal {goal_id}")
        return Goal(**{k: row[k] for k in row.keys()})  # noqa: SIM118 - sqlite3.Row

    def goals(self) -> list[Goal]:
        rows = self._db.execute("SELECT * FROM goals ORDER BY id").fetchall()
        return [Goal(**{k: r[k] for k in r.keys()}) for r in rows]  # noqa: SIM118

    def latest_goal(self) -> Goal | None:
        row = self._db.execute("SELECT id FROM goals ORDER BY id DESC LIMIT 1").fetchone()
        return self.goal(row["id"]) if row else None

    def set_goal(
        self, goal_id: int, state: str, *, summary: str | None = None, actor: str = "kiln"
    ) -> Goal:
        with self._tx() as db:
            db.execute(
                "UPDATE goals SET state = ?, summary = COALESCE(?, summary), updated_at = ? "
                "WHERE id = ?",
                (state, summary, now(), goal_id),
            )
            self._insert_event(db, "goal.state", actor, {"goal_id": goal_id, "state": state}, None)
        return self.goal(goal_id)

    # -- jobs -----------------------------------------------------------------

    def add_job(self, workflow: str, title: str, text: str, *, actor: str = "human") -> Job:
        title = " ".join(title.split())[:120] or workflow
        with self._tx() as db:
            ts = now()
            cur = db.execute(
                "INSERT INTO jobs (workflow, title, input, state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (workflow, title, text, "running", ts, ts),
            )
            job_id = _rowid(cur)
            self._insert_event(
                db,
                "job.created",
                actor,
                {"job_id": job_id, "workflow": workflow, "title": title},
                None,
            )
        return self.job(job_id)

    def job(self, job_id: int) -> Job:
        row = self._db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise UnknownTask(f"job {job_id}")
        return Job(**{k: row[k] for k in row.keys()})  # noqa: SIM118

    def jobs(self, limit: int = 50) -> list[Job]:
        rows = self._db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [Job(**{k: r[k] for k in r.keys()}) for r in rows]  # noqa: SIM118

    def update_job(self, job_id: int, *, actor: str = "kiln", **fields: str | None) -> Job:
        allowed = {"state", "stage", "branch", "base", "summary"}
        if not fields or not set(fields) <= allowed:
            raise ValueError(f"can only update {sorted(allowed)}")
        if "state" in fields and fields["state"] not in JOB_STATES:
            raise ValueError(f"bad job state {fields['state']!r}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._tx() as db:
            db.execute(
                f"UPDATE jobs SET {cols}, updated_at = ? WHERE id = ?",  # noqa: S608
                (*fields.values(), now(), job_id),
            )
            if "state" in fields or "stage" in fields:
                self._insert_event(
                    db,
                    "job.update",
                    actor,
                    {"job_id": job_id, **{k: fields[k] for k in fields if k in ("state", "stage")}},
                    None,
                )
        return self.job(job_id)

    def events_after(self, after_id: int, *, kinds: tuple[str, ...] = ()) -> list[Event]:
        sql = "SELECT * FROM events WHERE id > ?"
        args: list[object] = [after_id]
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            args += list(kinds)
        rows = self._db.execute(sql + " ORDER BY id", args).fetchall()
        return [
            Event(r["id"], r["ts"], r["task_id"], r["kind"], r["actor"], json.loads(r["data"]))
            for r in rows
        ]

    def transition(
        self,
        task_id: int,
        to: TaskState,
        *,
        actor: str,
        reason: str | None = None,
        expected: TaskState | None = None,
        data: dict[str, Any] | None = None,
    ) -> Task:
        """Move a task to ``to``, atomically with its ``task.transition`` event.

        ``expected`` makes the move conditional: if the task is no longer in that
        state, ``StaleState`` is raised and nothing changes.
        """
        with self._tx() as db:
            row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise UnknownTask(task_id)
            task = Task.from_row(row)
            if expected is not None and task.state != expected:
                raise StaleState(f"task {task_id} is {task.state}, expected {expected}")
            check_transition(task.state, to, size=task.size, parked_from=task.parked_from)
            if to in PARKED and not reason:
                raise InvalidTransition(task.state, to, "parking a task needs a reason")
            parked_from = task.state if to in PARKED else None
            if task.state in PARKED and to in PARKED:
                parked_from = task.parked_from  # re-parking keeps the original resume point
            cur = db.execute(
                "UPDATE tasks SET state = ?, parked_from = ?, updated_at = ? "
                "WHERE id = ? AND state = ?",
                (
                    to.value,
                    parked_from.value if parked_from else None,
                    now(),
                    task_id,
                    task.state.value,
                ),
            )
            if cur.rowcount != 1:
                raise StaleState(f"task {task_id} changed during the transition")
            self._insert_event(
                db,
                "task.transition",
                actor,
                {"from": task.state.value, "to": to.value, "reason": reason, **(data or {})},
                task_id,
            )
            row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return Task.from_row(row)


def _rowid(cur: sqlite3.Cursor) -> int:
    if cur.lastrowid is None:
        raise RuntimeError("INSERT returned no row id")
    return cur.lastrowid


def _split_sql(script: str) -> list[str]:
    """Split the schema into statements, keeping trigger bodies whole."""
    out, buf = [], []
    for line in script.strip().splitlines():
        buf.append(line)
        stmt = "\n".join(buf).strip()
        in_trigger = stmt.upper().startswith("CREATE TRIGGER")
        if stmt.endswith(";") and (not in_trigger or stmt.upper().endswith("END;")):
            out.append(stmt)
            buf = []
    return out
