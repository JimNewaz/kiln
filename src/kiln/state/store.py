"""SQLite store: tasks plus an append-only event log.

- Every state change and its event are written in one transaction.
- Transitions are compare-and-swap on the current state, so two workers can't
  both move the same task.
- Triggers reject UPDATE and DELETE on ``events``: the log is an audit trail.
- Tasks with a ``key`` (for example ``gh:issue:12``) are idempotent: adding the
  same key twice returns the existing task.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kiln.state.machine import PARKED, InvalidTransition, Size, TaskState, check_transition

SCHEMA_VERSION = 1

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
        )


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
        self._db.execute("PRAGMA journal_mode=WAL")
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
        if version != 0:
            raise RuntimeError(
                f"{self.path}: schema version {version} is newer than this Kiln "
                f"({SCHEMA_VERSION}); upgrade Kiln"
            )
        with self._tx() as db:
            # Not executescript(): it commits on its own and would break the transaction.
            for stmt in _split_sql(_SCHEMA):
                db.execute(stmt)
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
                "INSERT INTO tasks (key, title, body, size, state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (key, title, body, size.value, TaskState.PROPOSED.value, ts, ts),
            )
            task_id = _rowid(cur)
            self._insert_event(
                db, "task.created", actor, {"title": title, "size": size.value, "key": key}, task_id
            )
            row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return Task.from_row(row)

    def get(self, task_id: int) -> Task:
        row = self._db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise UnknownTask(task_id)
        return Task.from_row(row)

    def tasks(self, states: set[TaskState] | None = None) -> list[Task]:
        rows = self._db.execute("SELECT * FROM tasks ORDER BY id").fetchall()
        out = [Task.from_row(r) for r in rows]
        return [t for t in out if states is None or t.state in states]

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
