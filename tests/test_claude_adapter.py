from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kiln.adapters import AgentRequest, ClaudeAdapter


def _req(tmp_path: Path, **kw: Any) -> AgentRequest:
    base: dict[str, Any] = {"prompt": "what is this repo?", "cwd": tmp_path, "model": "opus"}
    base.update(kw)
    return AgentRequest(**base)


def test_argv_enforces_safety(tmp_path: Path) -> None:
    argv = ClaudeAdapter("claude").build_argv(
        _req(tmp_path, budget_usd=1.5, allowed_tools=("Read", "Grep"), disallowed_tools=("Bash",))
    )
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--permission-prompts") + 1] == "none"
    assert argv[argv.index("--max-budget-usd") + 1] == "1.50"
    assert argv[argv.index("--allowed-tools") + 1] == "Read,Grep"
    assert argv[argv.index("--disallowed-tools") + 1] == "Bash"
    assert "--no-session-persistence" in argv
    assert "what is this repo?" not in argv  # prompt goes on stdin


def test_success_parses_result(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = tmp_path / "rec.json"
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))
    seen: list[dict[str, Any]] = []
    r = ClaudeAdapter().run(_req(tmp_path), on_event=seen.append)

    assert r.ok, r.error
    assert r.text == "answer to: what is this repo?"
    assert r.cost_usd == pytest.approx(0.0123)
    assert r.input_tokens == 155
    assert r.output_tokens == 20
    assert r.session_id == "sess-1"
    assert r.tool_calls == {"Read": 1, "Grep": 1}
    assert [e["type"] for e in seen] == ["system", "assistant", "result"]
    assert json.loads(record.read_text())["stdin"] == "what is this repo?"
    assert r.transcript is not None and "not json at all" in r.transcript.read_text()


@pytest.mark.parametrize(
    ("mode", "expected"), [("structured", {"tasks": 3}), ("structured_in_text", {"tasks": 4})]
)
def test_structured_output(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, expected: object
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", mode)
    r = ClaudeAdapter().run(_req(tmp_path, json_schema={"type": "object"}))
    assert r.ok, r.error
    assert r.structured == expected


def test_missing_structured_output_is_failure(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = ClaudeAdapter().run(_req(tmp_path, json_schema={"type": "object"}))
    assert not r.ok
    assert r.error is not None and "structured" in r.error


@pytest.mark.parametrize(
    ("mode", "fragment"),
    [
        ("error", "error_during_execution"),
        ("over_budget", "budget"),
        ("no_result", "no result event"),
    ],
)
def test_failures_reported(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, fragment: str
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", mode)
    r = ClaudeAdapter().run(_req(tmp_path))
    assert not r.ok
    assert r.error is not None and fragment in r.error


def test_timeout_kills_agent(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "hang")
    r = ClaudeAdapter().run(_req(tmp_path, timeout_s=1))
    assert not r.ok
    assert r.timed_out
    assert r.duration_s < 15


def test_missing_binary(tmp_path: Path) -> None:
    r = ClaudeAdapter(str(tmp_path / "no-such-claude")).run(_req(tmp_path))
    assert not r.ok
    assert r.error is not None and "could not start" in r.error
    ok, _ = ClaudeAdapter(str(tmp_path / "no-such-claude")).available()
    assert not ok
