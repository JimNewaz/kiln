"""Kiln on real project layouts: dependencies, tools, suggested checks, project folders."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kiln import cli
from kiln import config as cfg
from kiln.paths import RepoPaths
from kiln.project import child_projects, suggest_checks, uncommitted
from kiln.sandbox import BwrapSandbox
from kiln.sandbox import deps as depsmod
from kiln.tui.app import HomeScreen, KilnApp


def git_init(repo: Path) -> None:
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / ".gitignore").write_text("node_modules/\nvenv/\n")
    subprocess.run([*sh, "add", "-A"], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", "init"], check=True)


# -- suggested checks -----------------------------------------------------------------


def test_suggests_checks_like_perfume_frontend(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite", "build": "tsc -b && vite build", "lint": "oxlint"}})
    )
    assert suggest_checks(tmp_path) == ["npm run lint", "npm run build"]


def test_suggests_checks_for_node_tests_and_pnpm(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run", "typecheck": "tsc"}})
    )
    (tmp_path / "pnpm-lock.yaml").write_text("")
    assert suggest_checks(tmp_path) == ["pnpm test", "pnpm run typecheck"]


def test_ignores_npm_placeholder_test(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}})
    )
    assert suggest_checks(tmp_path) == []


def test_suggests_pytest_like_perfume_backend(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("fastapi\npytest\n")
    (tmp_path / "tests").mkdir()
    assert suggest_checks(tmp_path) == ["python -m pytest -q"]


def test_folder_of_projects(tmp_path: Path) -> None:
    for name in ("frontend", "backend"):
        (tmp_path / name).mkdir()
        git_init(tmp_path / name)
    (tmp_path / "docs").mkdir()
    assert [p.name for p in child_projects(tmp_path)] == ["backend", "frontend"]


def test_uncommitted_lists_changed_tracked_files(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n")
    git_init(repo)
    assert uncommitted(repo) == []
    (repo / "a.py").write_text("x = 2\n")
    (repo / "untracked.txt").write_text("u")
    assert uncommitted(repo) == ["a.py"]


def test_kiln_in_folder_of_projects_asks_which(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("backend", "frontend"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "x.txt").write_text(name)
        git_init(tmp_path / name)
    opened: list[Path] = []
    import kiln.tui.app as tui

    monkeypatch.setattr(tui, "run_tui", lambda repo: opened.append(Path(repo)))
    result = CliRunner().invoke(cli.app, ["--repo", str(tmp_path)], input="2\n")
    assert result.exit_code == 0, result.output
    assert "1. backend" in result.output and "2. frontend" in result.output
    assert opened == [tmp_path / "frontend"]


# -- dependencies and tools -------------------------------------------------------------


def make_fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home folder with an nvm-style node and a private ~/.ssh."""
    home = tmp_path / "home"
    nvm_bin = home / ".nvm" / "versions" / "node" / "v24.0.0" / "bin"
    nvm_bin.mkdir(parents=True)
    (nvm_bin.parent / "lib" / "node_modules" / "npm").mkdir(parents=True)
    node = nvm_bin / "node"
    node.write_text("#!/bin/sh\necho v24-fake\n")
    node.chmod(0o755)
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id_ed25519").write_text("PRIVATE")
    sneaky = home / ".ssh" / "bin"
    sneaky.mkdir()
    (sneaky / "uv").write_text("#!/bin/sh\n")
    (sneaky / "uv").chmod(0o755)
    (home / ".claude").mkdir()
    (home / ".claude" / ".credentials.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{nvm_bin}:{sneaky}:/usr/bin:/bin")
    return home


def make_project(tmp_path: Path) -> Path:
    repo = tmp_path / "proj"
    (repo / "node_modules" / ".bin").mkdir(parents=True)
    (repo / "node_modules" / "left-pad").mkdir()
    (repo / "node_modules" / "left-pad" / "index.js").write_text("module.exports = 1\n")
    tool = repo / "node_modules" / ".bin" / "hello"
    tool.write_text("#!/bin/sh\necho hello-from-node_modules\n")
    tool.chmod(0o755)
    (repo / "venv" / "bin").mkdir(parents=True)
    (repo / "venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    py = repo / "venv" / "bin" / "venvtool"
    py.write_text("#!/bin/sh\necho from-venv\n")
    py.chmod(0o755)
    git_init(repo)
    return repo


def test_detect_shares(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = make_fake_home(tmp_path, monkeypatch)
    repo = make_project(tmp_path)
    shares = depsmod.detect(repo, tools=("node", "uv"))
    assert shares.overlays == [Path("node_modules")]
    assert shares.venvs == [Path("venv")]
    assert shares.path[0] == str(repo.resolve() / "venv" / "bin")  # the project's venv comes first
    assert home.resolve() / ".nvm" / "versions" / "node" / "v24.0.0" in shares.ro_binds
    assert not any(".ssh" in str(p) for p in shares.ro_binds)  # private folders never shared


_ok, _why = BwrapSandbox([]).available()


@pytest.mark.skipif(not _ok, reason=f"bwrap unavailable: {_why}")
def test_job_checkout_sees_dependencies_but_cannot_change_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_fake_home(tmp_path, monkeypatch)
    repo = make_project(tmp_path)
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", "--no-local", str(repo), str(checkout)], check=True)
    assert not (checkout / "node_modules").exists()  # a fresh checkout has no dependencies

    sb = BwrapSandbox(
        ["api.anthropic.com"], share_from=repo, shares=depsmod.detect(repo, tools=("node",))
    )
    script = (
        "node && hello && venvtool && cat node_modules/left-pad/index.js && "
        "echo changed > node_modules/left-pad/index.js && cat node_modules/left-pad/index.js && "
        "(touch venv/bin/x 2>/dev/null && echo venv-WRITABLE || echo venv-read-only) && "
        f"(ls {Path.home()}/.ssh 2>/dev/null && echo SSH-VISIBLE || echo ssh-hidden)"
    )
    with sb.session(checkout) as box:
        out = subprocess.run(
            box.wrap(["/bin/sh", "-c", f"PATH=node_modules/.bin:$PATH; {script}"]),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    lines = out.stdout.split()
    assert "v24-fake" in lines, out.stderr  # node from nvm, under the hidden home folder
    assert "hello-from-node_modules" in lines
    assert "from-venv" in lines
    assert "changed" in lines  # the agent can modify its copy...
    assert (repo / "node_modules" / "left-pad" / "index.js").read_text() == "module.exports = 1\n"
    assert "venv-read-only" in lines  # ...but never the real venv
    assert "ssh-hidden" in lines


# -- the app -----------------------------------------------------------------------------


def test_home_offers_suggested_checks(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({"scripts": {"lint": "oxlint"}}))
    git_init(repo)
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    app = KilnApp(paths)

    async def scenario() -> None:
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, HomeScreen)
            assert app.screen.suggested == ["npm run lint"]
            await pilot.press("ctrl+k")
            await pilot.pause()

    asyncio.run(scenario())
    assert cfg.load(paths.config).checks == ["npm run lint"]


def test_missing_library_gets_a_clear_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins
    import sys

    repo = tmp_path / "proj"
    repo.mkdir()
    git_init(repo)
    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "kiln.tui.app":
            raise ModuleNotFoundError("No module named 'textual'", name="textual")
        return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.delitem(sys.modules, "kiln.tui.app", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    result = CliRunner().invoke(cli.app, ["--repo", str(repo)])
    assert result.exit_code == 1
    assert "missing a library it needs (textual)" in result.output
    assert "uv tool install --editable --reinstall" in result.output
