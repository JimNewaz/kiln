from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from kiln.cli import app

runner = CliRunner()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    d = tmp_path / "proj"
    d.mkdir()
    return d


def kiln(repo: Path, *args: str) -> tuple[int, str]:
    r = runner.invoke(app, [*args, "--repo", str(repo)] if args[0] not in ("version",) else args)
    return r.exit_code, r.output


def test_init_writes_valid_config(repo: Path) -> None:
    code, out = kiln(repo, "init")
    assert code == 0, out
    assert (repo / "kiln.yaml").exists()
    assert "autonomy: L1" in (repo / "kiln.yaml").read_text()
    code, out = kiln(repo, "init")
    assert code == 0 and "already exists" in out


def test_task_lifecycle_via_cli(repo: Path) -> None:
    assert kiln(repo, "task", "add", "Fix typo", "--size", "trivial")[0] == 0
    code, out = kiln(repo, "task", "list")
    assert "#1" in out and "proposed" in out
    assert kiln(repo, "task", "move", "1", "ready")[0] == 0
    code, out = kiln(repo, "task", "move", "1", "merged")
    assert code == 1 and "can't move" in out
    code, out = kiln(repo, "task", "move", "1", "blocked")
    assert code == 1 and "reason" in out
    code, out = kiln(repo, "log", "1")
    assert "task.created" in out and "task.transition" in out


def test_ask_runs_read_only_and_logs_cost(repo: Path, fake_claude: Path) -> None:
    kiln(repo, "init")
    # The fake binary lives in the venv, which the sandbox can't see; sandboxed runs
    # are covered in test_bwrap.py.
    conf = (repo / "kiln.yaml").read_text().replace("kind: bwrap", "kind: none")
    (repo / "kiln.yaml").write_text(conf)
    code, out = kiln(repo, "ask", "what is here?")
    assert code == 0, out
    assert "answer to: what is here?" in out
    _, log = kiln(repo, "log", "--json")
    assert '"agent.finish"' in log and '"cost_usd": 0.0123' in log
    _, storage = kiln(repo, "storage")
    assert "transcripts" in storage


def test_ask_rejects_unknown_role(repo: Path, fake_claude: Path) -> None:
    code, out = kiln(repo, "ask", "hi", "--role", "nope")
    assert code == 1 and "no role" in out
