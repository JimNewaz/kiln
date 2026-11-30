"""Live tests against the real ``claude`` CLI. Skipped unless ``KILN_LIVE=1``.

They use real model usage, so they never run in CI or by default. Each call is
read-only (Read/Grep/Glob) and capped at $0.25.

    KILN_LIVE=1 uv run pytest tests/test_live.py
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from kiln.adapters import AgentRequest, ClaudeAdapter

pytestmark = pytest.mark.skipif(
    os.environ.get("KILN_LIVE") != "1" or shutil.which("claude") is None,
    reason="live model test: set KILN_LIVE=1 (uses real Claude usage)",
)

REPO = Path(__file__).resolve().parent.parent


def test_isolated_read_only_question() -> None:
    r = ClaudeAdapter("claude").run(
        AgentRequest(
            prompt="Reply with the project name from README.md, one word.",
            cwd=REPO,
            model="sonnet",
            effort="low",
            budget_usd=0.25,
            timeout_s=300,
            tools=("Read", "Grep", "Glob"),
            allowed_tools=("Read", "Grep", "Glob"),
        )
    )
    assert r.ok, r.error
    assert "kiln" in r.text.lower()
    assert 0 < r.cost_usd <= 0.25
    assert r.inherited.get("mcp_servers") == 0
    assert r.inherited.get("skills") == 0
    assert r.inherited.get("hooks", 0) == 0
    assert set(r.tool_calls) <= {"Read", "Grep", "Glob"}
