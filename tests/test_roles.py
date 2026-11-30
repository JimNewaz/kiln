from __future__ import annotations

import json

import pytest

from kiln import roles


def fenced(obj: object) -> str:
    return f"Some thinking first.\n\n```json\n{json.dumps(obj)}\n```\n"


def test_plan_parses_last_fenced_block() -> None:
    text = fenced({"summary": "old"}) + fenced(
        {"summary": "new", "tasks": [{"id": "a", "title": "Do a", "size": "small"}]}
    )
    plan = roles.parse_plan(text)
    assert plan.summary == "new"
    assert plan.tasks[0].id == "a"


def test_plan_without_fence() -> None:
    plan = roles.parse_plan(
        json.dumps({"tasks": [{"id": "a", "title": "Do a", "size": "trivial"}]})
    )
    assert len(plan.tasks) == 1


@pytest.mark.parametrize(
    ("plan", "match"),
    [
        ({"tasks": [{"id": "a", "title": "Do a", "size": "feature"}]}, "size"),
        ({"tasks": [{"id": "a", "title": "Do a", "size": "small", "depends_on": ["b"]}]}, "later"),
        ({"tasks": [{"id": "a", "title": "Do a", "size": "small"}] * 2}, "duplicate"),
        ({"tasks": [], "surprise": 1}, "surprise"),
    ],
)
def test_bad_plans_rejected(plan: object, match: str) -> None:
    with pytest.raises(roles.OutputError, match=match):
        roles.parse_plan(fenced(plan))


def test_no_json_at_all() -> None:
    with pytest.raises(roles.OutputError, match="no JSON"):
        roles.parse_plan("I couldn't make a plan, sorry.")


def test_review_blocking_overrides_approve() -> None:
    r = roles.parse_review(
        fenced(
            {
                "verdict": "approve",
                "findings": [{"severity": "critical", "problem": "drops data"}],
            }
        )
    )
    assert not r.approved  # a critical finding blocks even under "approve"
    assert "drops data" in roles.feedback_from_review(r)


def test_review_minor_only_approves() -> None:
    r = roles.parse_review(
        fenced({"verdict": "approve", "findings": [{"severity": "minor", "problem": "nit"}]})
    )
    assert r.approved


def test_reviewer_prompt_truncates_huge_diffs() -> None:
    p = roles.reviewer_prompt("t", "b", "x" * 100, max_chars=10)
    assert "truncated" in p and "x" * 11 not in p
