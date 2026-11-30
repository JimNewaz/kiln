"""Facts about the user's project that make Kiln easier to start with."""

from __future__ import annotations

import json
from pathlib import Path

from kiln import git


def child_projects(folder: Path) -> list[Path]:
    """Git projects directly inside a folder that isn't one itself (e.g. backend/, frontend/)."""
    try:
        return sorted(d for d in folder.iterdir() if d.is_dir() and (d / ".git").exists())
    except OSError:
        return []


def _node_runner(root: Path) -> str:
    if (root / "pnpm-lock.yaml").exists():
        return "pnpm"
    if (root / "yarn.lock").exists():
        return "yarn"
    if (root / "bun.lockb").exists() or (root / "bun.lock").exists():
        return "bun"
    return "npm"


def suggest_checks(root: Path) -> list[str]:
    """Commands that prove a change works, guessed from the project's own files."""
    out: list[str] = []
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            scripts = json.loads(pkg.read_text()).get("scripts") or {}
        except (OSError, ValueError):
            scripts = {}
        run = _node_runner(root)
        test = str(scripts.get("test", ""))
        if test and "no test specified" not in test:
            out.append(f"{run} test" if run != "npm" else "npm test")
        for name in ("lint", "typecheck", "type-check", "check", "build"):
            if name in scripts:
                out.append(f"{run} run {name}")
    py_markers = [root / "pyproject.toml", root / "requirements.txt", root / "setup.py"]
    has_tests = (root / "tests").is_dir() or any(root.glob("test_*.py"))
    if has_tests and any(m.exists() for m in py_markers):
        out.append("python -m pytest -q")
    elif has_tests:
        out.append("python3 -m unittest -q")
    if (root / "Cargo.toml").exists():
        out.append("cargo test")
    if (root / "go.mod").exists():
        out.append("go test ./...")
    return out


def uncommitted(root: Path) -> list[str]:
    """Tracked files with changes that aren't committed (agents won't see them)."""
    try:
        out = git.git(root, "diff", "--name-only", "HEAD")
    except git.GitError:
        return []
    return [line for line in out.splitlines() if line.strip()]
