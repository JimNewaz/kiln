from __future__ import annotations

import itertools

import pytest

from kiln.state import InvalidTransition, Size, TaskState, allowed_next, check_transition

S = TaskState

HAPPY_PATH = [
    S.PROPOSED,
    S.PLANNED,
    S.READY,
    S.TESTS_WRITTEN,
    S.CODING,
    S.PR_OPEN,
    S.VERIFYING,
    S.CHANGES_REQUESTED,
    S.VERIFYING,
    S.MERGE_READY,
    S.MERGED,
]


def test_full_pipeline_is_legal_for_features() -> None:
    for src, dst in itertools.pairwise(HAPPY_PATH):
        check_transition(src, dst, size=Size.FEATURE)


@pytest.mark.parametrize(("src", "dst"), [(S.PROPOSED, S.READY), (S.READY, S.CODING)])
def test_fast_lanes_only_for_non_features(src: TaskState, dst: TaskState) -> None:
    check_transition(src, dst, size=Size.TRIVIAL)
    check_transition(src, dst, size=Size.SMALL)
    with pytest.raises(InvalidTransition, match="feature"):
        check_transition(src, dst, size=Size.FEATURE)


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        (S.PROPOSED, S.CODING),
        (S.CODING, S.MERGED),
        (S.PR_OPEN, S.MERGE_READY),  # can't skip verification
        (S.VERIFYING, S.MERGED),
        (S.CHANGES_REQUESTED, S.MERGE_READY),
    ],
)
def test_no_skipping_gates(src: TaskState, dst: TaskState) -> None:
    with pytest.raises(InvalidTransition):
        check_transition(src, dst, size=Size.TRIVIAL)


@pytest.mark.parametrize("terminal", [S.MERGED, S.CANCELLED])
def test_terminal_states_are_final(terminal: TaskState) -> None:
    assert allowed_next(terminal, size=Size.SMALL) == []


def test_any_live_state_can_park_or_cancel() -> None:
    for src in HAPPY_PATH[:-1]:
        for dst in (S.BLOCKED, S.NEEDS_HUMAN, S.NEEDS_MONEY, S.CANCELLED):
            check_transition(src, dst, size=Size.FEATURE)


def test_parked_resumes_where_it_stopped_or_at_ready() -> None:
    check_transition(S.BLOCKED, S.CODING, size=Size.FEATURE, parked_from=S.CODING)
    check_transition(S.BLOCKED, S.READY, size=Size.FEATURE, parked_from=S.CODING)
    with pytest.raises(InvalidTransition, match="resumes"):
        check_transition(S.BLOCKED, S.MERGE_READY, size=Size.FEATURE, parked_from=S.CODING)


def test_self_transition_rejected() -> None:
    with pytest.raises(InvalidTransition, match="already"):
        check_transition(S.CODING, S.CODING, size=Size.SMALL)
