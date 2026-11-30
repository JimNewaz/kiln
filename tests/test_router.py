from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from textual.widgets import Input, TextArea

from kiln import config as cfg
from kiln import workflow
from kiln.adapters import ClaudeAdapter
from kiln.paths import RepoPaths
from kiln.router import by_keywords, route
from kiln.sandbox import NoSandbox
from kiln.state import Store
from kiln.tui.app import InputScreen, KilnApp

WFS = workflow.load_all()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("users in Dhaka see yesterday's date after midnight, something is wrong", "bug"),
        ("sync not working with fragrantica", "bug"),
        ("the app crashes when I open settings", "bug"),
        ("add export to Google Calendar", "feature"),
        ("let users share their collection", "feature"),
        ("check the login code for security holes", "security"),
        ("dark mode", "feature"),  # no signal: a new request
    ],
)
def test_keywords(text: str, expected: str) -> None:
    assert by_keywords(text, WFS, branches=[]).workflow == expected


def test_keywords_spot_a_branch_name() -> None:
    r = by_keywords("please look at fix/timezone before I merge", WFS, branches=["fix/timezone"])
    assert (r.workflow, r.branch) == ("review", "fix/timezone")


def project(tmp_path: Path, files: dict[str, str] | None = None) -> RepoPaths:
    repo = tmp_path / "proj"
    repo.mkdir()
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for name, content in {"README.md": "# p\n", **(files or {})}.items():
        (repo / name).write_text(content)
    (repo / "kiln.yaml").write_text(
        cfg.dump(cfg.KilnConfig.model_validate({"sandbox": {"kind": "none"}}))
    )
    subprocess.run([*sh, "add", "-A"], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", "init"], check=True)
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    return paths


def _route(paths: RepoPaths, text: str):  # type: ignore[no-untyped-def]
    with Store(paths.db) as store:
        return route(
            text,
            WFS,
            store=store,
            paths=paths,
            conf=cfg.load(paths.config),
            adapter=ClaudeAdapter(sandbox=NoSandbox()),
        )


def test_model_picks_and_has_no_tools(
    tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = project(
        tmp_path,
        {
            ".fake_route": json.dumps(
                {"workflow": "feature", "title": "Calendar export", "why": "a new capability"}
            )
        },
    )
    record = tmp_path / "rec.json"
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))
    r = _route(paths, "it would be great to export my plan to Google Calendar")
    assert (r.workflow, r.title, r.by) == ("feature", "Calendar export", "model")
    argv = json.loads(record.read_text())["argv"]
    assert argv[argv.index("--tools") + 1] == ""  # no tools at all
    assert argv[argv.index("--model") + 1] == "haiku"


@pytest.mark.parametrize("reply", ['{"workflow": "deploy"}', "not json"])
def test_bad_model_reply_falls_back_to_keywords(
    tmp_path: Path, fake_claude: Path, reply: str
) -> None:
    paths = project(tmp_path, {".fake_route": reply})
    r = _route(paths, "the calendar crashes on Sundays")
    assert (r.workflow, r.by) == ("bug", "keywords")


def test_type_it_in_your_own_words(tmp_path: Path, fake_claude: Path) -> None:
    paths = project(tmp_path)
    app = KilnApp(paths)
    text = "Client says dates are off by a day for users in Dhaka"

    async def scenario() -> None:
        async with app.run_test(size=(150, 50)) as pilot:
            await pilot.pause()
            assert app.focused is not None and app.focused.id == "ask"
            app.screen.query_one("#ask", Input).value = text
            await pilot.press("enter")
            for _ in range(200):
                if isinstance(app.screen, InputScreen):
                    break
                await pilot.pause(0.05)
            screen = app.screen
            assert isinstance(screen, InputScreen)
            assert screen.wf.name == "bug"
            assert screen.picked is not None and screen.picked.by == "model"
            await pilot.pause()
            assert screen.query_one("#request", TextArea).text == text

    asyncio.run(scenario())
