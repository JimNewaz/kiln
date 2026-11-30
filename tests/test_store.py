from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from kiln.state import InvalidTransition, Size, StaleState, Store, TaskState, UnknownTask

S = TaskState


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


def test_add_task_logs_event(store: Store) -> None:
    t = store.add_task("Add login", size=Size.FEATURE)
    assert t.state == S.PROPOSED
    [e] = store.events(task_id=t.id)
    assert e.kind == "task.created"
    assert e.data["size"] == "feature"


def test_keyed_add_is_idempotent(store: Store) -> None:
    a = store.add_task("Fix typo", key="gh:issue:7")
    b = store.add_task("Fix typo (again)", key="gh:issue:7")
    assert a.id == b.id
    assert len(store.tasks()) == 1


def test_empty_title_rejected(store: Store) -> None:
    with pytest.raises(ValueError):
        store.add_task("   ")


def test_transition_and_event_are_atomic(store: Store) -> None:
    t = store.add_task("x", size=Size.SMALL)
    t = store.transition(t.id, S.READY, actor="orchestrator")
    assert t.state == S.READY
    last = store.events(task_id=t.id)[-1]
    assert last.kind == "task.transition"
    assert last.data == {"from": "proposed", "to": "ready", "reason": None}


def test_illegal_transition_changes_nothing(store: Store) -> None:
    t = store.add_task("x", size=Size.FEATURE)
    before = len(store.events())
    with pytest.raises(InvalidTransition):
        store.transition(t.id, S.CODING, actor="orchestrator")
    assert store.get(t.id).state == S.PROPOSED
    assert len(store.events()) == before


def test_expected_state_guards_against_races(store: Store) -> None:
    t = store.add_task("x", size=Size.SMALL)
    store.transition(t.id, S.READY, actor="worker-a", expected=S.PROPOSED)
    with pytest.raises(StaleState):
        store.transition(t.id, S.READY, actor="worker-b", expected=S.PROPOSED)


def test_parking_needs_reason_and_remembers_origin(store: Store) -> None:
    t = store.add_task("x", size=Size.SMALL)
    store.transition(t.id, S.READY, actor="o")
    store.transition(t.id, S.CODING, actor="o")
    with pytest.raises(InvalidTransition, match="reason"):
        store.transition(t.id, S.NEEDS_MONEY, actor="o")
    t = store.transition(t.id, S.NEEDS_MONEY, actor="o", reason="needs a paid API key")
    assert t.parked_from == S.CODING
    # Re-parking keeps the original resume point.
    t = store.transition(t.id, S.NEEDS_HUMAN, actor="o", reason="owner must choose")
    assert t.parked_from == S.CODING
    t = store.transition(t.id, S.CODING, actor="human")
    assert t.state == S.CODING
    assert t.parked_from is None


def test_unknown_task(store: Store) -> None:
    with pytest.raises(UnknownTask):
        store.get(999)
    with pytest.raises(UnknownTask):
        store.transition(999, S.READY, actor="o")


def test_events_are_append_only(store: Store, tmp_path: Path) -> None:
    store.add_task("x")
    raw = sqlite3.connect(tmp_path / "state.db")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        raw.execute("UPDATE events SET actor = 'mallory'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        raw.execute("DELETE FROM events")


def test_state_survives_reopen(tmp_path: Path) -> None:
    with Store(tmp_path / "s.db") as s:
        t = s.add_task("x", size=Size.TRIVIAL)
        s.transition(t.id, S.READY, actor="o")
    with Store(tmp_path / "s.db") as s:
        assert s.get(t.id).state == S.READY
        assert [e.kind for e in s.events()] == ["task.created", "task.transition"]


def test_newer_schema_refused(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    sqlite3.connect(db).execute("PRAGMA user_version=99")
    with pytest.raises(RuntimeError, match="newer"):
        Store(db)


def test_events_filter_and_limit(store: Store) -> None:
    t = store.add_task("x", size=Size.SMALL)
    store.record("note", actor="human", data={"n": 1})
    store.record("note", actor="human", data={"n": 2}, task_id=t.id)
    assert [e.data["n"] for e in store.events(kind="note")] == [1, 2]
    assert len(store.events(limit=1)) == 1


def test_first_open_from_many_threads_at_once(tmp_path: Path) -> None:
    import threading

    db = tmp_path / "fresh.db"
    errors: list[BaseException] = []

    def open_it() -> None:
        try:
            Store(db).close()
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=open_it) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with Store(db) as s:
        assert s.tasks() == []
