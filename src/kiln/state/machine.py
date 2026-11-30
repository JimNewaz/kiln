"""The task state machine. Code, not an LLM, decides which moves are legal.

Main flow::

    proposed -> planned -> ready -> tests_written -> coding -> pr_open -> verifying
    verifying -> changes_requested -> verifying     (fix round; gates run again)
    verifying -> merge_ready -> merged              (merge queue may send it back to verifying)

Fast lanes: ``trivial`` and ``small`` tasks may skip planning (proposed -> ready)
and the test-writer (ready -> coding). ``feature`` tasks may not.

Any non-terminal state can be *parked* (blocked, needs_human, needs_money) or
cancelled. A parked task resumes either where it stopped or from ``ready``.
"""

from __future__ import annotations

from enum import StrEnum


class TaskState(StrEnum):
    PROPOSED = "proposed"
    PLANNED = "planned"
    READY = "ready"
    TESTS_WRITTEN = "tests_written"
    CODING = "coding"
    PR_OPEN = "pr_open"
    VERIFYING = "verifying"
    CHANGES_REQUESTED = "changes_requested"
    MERGE_READY = "merge_ready"
    MERGED = "merged"
    BLOCKED = "blocked"
    NEEDS_HUMAN = "needs_human"
    NEEDS_MONEY = "needs_money"
    CANCELLED = "cancelled"


class Size(StrEnum):
    TRIVIAL = "trivial"  # typo, dependency bump: no planner, no test-writer
    SMALL = "small"  # no PRD, test-writer optional
    FEATURE = "feature"  # full pipeline


S = TaskState

TERMINAL: frozenset[TaskState] = frozenset({S.MERGED, S.CANCELLED})
PARKED: frozenset[TaskState] = frozenset({S.BLOCKED, S.NEEDS_HUMAN, S.NEEDS_MONEY})

_FLOW: dict[TaskState, frozenset[TaskState]] = {
    S.PROPOSED: frozenset({S.PLANNED}),
    S.PLANNED: frozenset({S.READY}),
    S.READY: frozenset({S.TESTS_WRITTEN}),
    S.TESTS_WRITTEN: frozenset({S.CODING}),
    S.CODING: frozenset({S.PR_OPEN}),
    S.PR_OPEN: frozenset({S.VERIFYING}),
    S.VERIFYING: frozenset({S.CHANGES_REQUESTED, S.MERGE_READY}),
    S.CHANGES_REQUESTED: frozenset({S.VERIFYING}),
    # The merge queue rebases and re-runs the gates before merging.
    S.MERGE_READY: frozenset({S.MERGED, S.VERIFYING}),
}

_FAST_LANE: dict[TaskState, frozenset[TaskState]] = {
    S.PROPOSED: frozenset({S.READY}),
    S.READY: frozenset({S.CODING}),
}


class InvalidTransition(Exception):
    def __init__(self, src: TaskState, dst: TaskState, why: str) -> None:
        super().__init__(f"{src} -> {dst}: {why}")
        self.src, self.dst = src, dst


def check_transition(
    src: TaskState,
    dst: TaskState,
    *,
    size: Size,
    parked_from: TaskState | None = None,
) -> None:
    """Raise ``InvalidTransition`` unless ``src -> dst`` is legal for a task of ``size``."""
    if src in TERMINAL:
        raise InvalidTransition(src, dst, f"{src} is terminal")
    if src == dst:
        raise InvalidTransition(src, dst, "already in that state")
    if dst == S.CANCELLED or dst in PARKED:
        return
    if src in PARKED:
        if dst == S.READY or dst == parked_from:
            return
        raise InvalidTransition(
            src, dst, f"a parked task resumes at ready or where it stopped ({parked_from})"
        )
    if dst in _FLOW.get(src, frozenset()):
        return
    if dst in _FAST_LANE.get(src, frozenset()):
        if size == Size.FEATURE:
            raise InvalidTransition(src, dst, "feature tasks can't skip planning or tests")
        return
    raise InvalidTransition(src, dst, "not an allowed move")


def allowed_next(
    src: TaskState, *, size: Size, parked_from: TaskState | None = None
) -> list[TaskState]:
    out = []
    for dst in TaskState:
        try:
            check_transition(src, dst, size=size, parked_from=parked_from)
        except InvalidTransition:
            continue
        out.append(dst)
    return out
