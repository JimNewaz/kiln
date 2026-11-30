"""Drive the real app headlessly, the way a person would."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from textual.widgets import DataTable, TextArea

from kiln import config as cfg
from kiln import workflow
from kiln.paths import RepoPaths
from kiln.tui.app import DiffScreen, HomeScreen, InputScreen, KilnApp, RunScreen, SetupScreen

BUG = "Client: the calendar shows yesterday's date after 6pm for UTC+6 users."


@pytest.fixture
def project(tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch) -> RepoPaths:
    counters = tmp_path / "counters"
    counters.mkdir()
    monkeypatch.setenv("FAKE_COUNTER_DIR", str(counters))
    repo = tmp_path / "proj"
    repo.mkdir()
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("# proj\n")
    (repo / ".fake_flow").write_text(json.dumps({"reviewer": ["changes", "approve"]}))
    conf = cfg.KilnConfig.model_validate(
        {"sandbox": {"kind": "none"}, "checks": ["test -f HELLO.txt"]}
    )
    (repo / "kiln.yaml").write_text(cfg.dump(conf))
    subprocess.run([*sh, "add", "-A"], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", "init"], check=True)
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    return paths


async def wait_for(pilot, check, timeout: float = 20.0) -> None:  # type: ignore[no-untyped-def]
    for _ in range(int(timeout / 0.05)):
        if check():
            return
        await pilot.pause(0.05)
    raise AssertionError("timed out waiting")


def test_fix_a_bug_like_a_person(project: RepoPaths) -> None:
    app = KilnApp(project)

    async def scenario() -> None:
        async with app.run_test(size=(150, 50)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, HomeScreen)
            await pilot.press("down", "enter")  # from the text box to the menu: Fix a bug
            await wait_for(pilot, lambda: isinstance(app.screen, InputScreen))
            app.screen.query_one("#request", TextArea).text = BUG
            await pilot.press("ctrl+s")
            await wait_for(pilot, lambda: isinstance(app.screen, RunScreen))
            run = app.screen
            assert isinstance(run, RunScreen)
            # The validator finishes and the app asks before going on.
            await wait_for(pilot, lambda: run.awaiting)
            await wait_for(pilot, lambda: run.view.stages["validator"].status == "paused")
            await pilot.press(*"use local time")  # a note for the next agents
            await pilot.press("enter")  # approve
            await wait_for(pilot, lambda: run.outcome is not None)
            out = run.outcome
            assert out is not None
            assert out.job.state == "done", out.job.summary
            assert [r.stage for r in out.results] == [
                "validator",
                "fixer",
                "reviewer",
                "fixer",
                "reviewer",
            ]
            run.tick()
            assert run.view.stages["fixer"].runs == 2
            assert run.view.notes == ["use local time"]
            # See the change.
            await pilot.press("d")
            await wait_for(pilot, lambda: isinstance(app.screen, DiffScreen))
            await pilot.press("escape")
            await wait_for(pilot, lambda: isinstance(app.screen, RunScreen))
            await pilot.press("escape")  # home
            await wait_for(pilot, lambda: isinstance(app.screen, HomeScreen))
            table = app.screen.query_one("#recent", DataTable)
            assert table.row_count == 1

    asyncio.run(scenario())


def test_stop_at_the_pause(project: RepoPaths) -> None:
    app = KilnApp(project)

    async def scenario() -> None:
        async with app.run_test(size=(150, 50)) as pilot:
            await pilot.pause()
            await pilot.press("down", "enter")
            await wait_for(pilot, lambda: isinstance(app.screen, InputScreen))
            app.screen.query_one("#request", TextArea).text = BUG
            await pilot.press("ctrl+s")
            await wait_for(pilot, lambda: isinstance(app.screen, RunScreen))
            run = app.screen
            assert isinstance(run, RunScreen)
            await wait_for(pilot, lambda: run.awaiting)
            await pilot.press("ctrl+x")
            await wait_for(pilot, lambda: run.outcome is not None)
            assert run.outcome is not None and run.outcome.job.state == "stopped"

    asyncio.run(scenario())


def test_set_up_agents(project: RepoPaths) -> None:
    app = KilnApp(project)

    async def scenario() -> None:
        async with app.run_test(size=(150, 50)) as pilot:
            app.push_screen(SetupScreen())
            await wait_for(pilot, lambda: isinstance(app.screen, SetupScreen))
            await pilot.pause()
            app.screen.query_one("#stages", DataTable).focus()
            await pilot.press("down")  # the Fixer
            await pilot.press("m")  # opus -> sonnet
            await pilot.press("p")  # ask me after the fixer too
            app.screen.query_one("#checks", TextArea).text = "npm test\nnpm run lint"
            await pilot.press("ctrl+s")
            await pilot.pause()

    asyncio.run(scenario())
    bug = workflow.load("bug", project.root)
    assert bug.stage("fixer").model == "sonnet"
    assert bug.stage("fixer").pause_after is True
    assert (project.root / ".kiln" / "workflows" / "bug.yaml").exists()
    assert cfg.load(project.config).checks == ["npm test", "npm run lint"]


def test_connect_github_from_setup(
    project: RepoPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual.widgets import Static

    from kiln.tui.app import ConnectScreen

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    app = KilnApp(project)

    async def scenario() -> None:
        async with app.run_test(size=(150, 50)) as pilot:
            app.push_screen(SetupScreen())
            await wait_for(pilot, lambda: isinstance(app.screen, SetupScreen))
            await pilot.pause()
            status = app.screen.query_one("#github-status", Static)
            assert "press g" in str(status.render())
            await pilot.press("g")
            await wait_for(pilot, lambda: isinstance(app.screen, ConnectScreen))
            await pilot.press("escape")
            await wait_for(pilot, lambda: isinstance(app.screen, SetupScreen))

    asyncio.run(scenario())
