"""Git helpers. Every call runs with hooks and signing turned off.

Hooks are off because Kiln runs git on the host against a tree an agent just
wrote. A hook (or a pre-commit config the agent added) would execute
agent-controlled code outside the sandbox.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

KILN_AUTHOR = ("Kiln", "kiln@localhost")
# Build caches and editor files an agent may leave behind (pyc, node_modules...).
DEFAULT_IGNORE = Path(__file__).with_name("default.gitignore")

_SAFE = [
    "-c", "core.hooksPath=/dev/null",
    "-c", "commit.gpgsign=false",
    "-c", "core.fsmonitor=false",
]  # fmt: skip


class GitError(Exception):
    pass


def git(cwd: Path, *args: str, check: bool = True) -> str:
    out = subprocess.run(
        ["git", *_SAFE, "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and out.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {out.stderr.strip() or out.stdout.strip()}")
    return out.stdout.strip()


def git_env(cwd: Path, env: dict[str, str], *args: str) -> str:
    """Like ``git`` but with extra environment (used to hand git a token without argv)."""
    out = subprocess.run(
        ["git", *_SAFE, "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **env},
    )
    if out.returncode != 0:
        # Never echo the environment: it may hold a token.
        raise GitError(f"git {' '.join(args[:2])}: {out.stderr.strip()[-500:]}")
    return out.stdout.strip()


def head(repo: Path) -> str:
    try:
        return git(repo, "rev-parse", "--verify", "HEAD")
    except GitError as e:
        raise GitError(f"{repo} has no commits yet; make one first") from e


def branch_exists(repo: Path, branch: str) -> bool:
    return bool(git(repo, "branch", "--list", branch))


def add_worktree(repo: Path, path: Path, branch: str, base: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "--quiet", "-b", branch, str(path), base)


def remove_worktree(repo: Path, path: Path) -> None:
    git(repo, "worktree", "remove", "--force", str(path), check=False)
    git(repo, "worktree", "prune", check=False)


def delete_branch(repo: Path, branch: str) -> None:
    git(repo, "branch", "-D", branch, check=False)


_IGNORE = ("-c", f"core.excludesFile={DEFAULT_IGNORE}")


def changed_files(worktree: Path) -> list[str]:
    """Paths changed in the worktree, including new untracked files.

    The repo's .gitignore applies, plus Kiln's default ignore list for caches.
    """
    git(worktree, *_IGNORE, "add", "--all", "--intent-to-add")
    out = git(worktree, "diff", "--name-only", "HEAD")
    return [line for line in out.splitlines() if line]


def commit_all(worktree: Path, message: str, author: tuple[str, str] | None = None) -> str:
    name, email = author or KILN_AUTHOR
    git(worktree, *_IGNORE, "add", "--all")
    git(
        worktree,
        "-c", f"user.name={name}",
        "-c", f"user.email={email}",
        "commit", "--quiet", "--no-verify", "-m", message,
    )  # fmt: skip
    return git(worktree, "rev-parse", "HEAD")


def diff_names(worktree: Path, base: str) -> list[str]:
    out = git(worktree, "diff", "--name-only", f"{base}..HEAD")
    return [line for line in out.splitlines() if line]


def diff(worktree: Path, base: str) -> str:
    return git(worktree, "diff", "--no-color", "--no-ext-diff", f"{base}..HEAD")


def add_detached_worktree(repo: Path, path: Path, ref: str) -> None:
    """A read-only-ish snapshot of ``ref`` (no branch), e.g. for the planner."""
    path.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "--quiet", "--detach", str(path), ref)


def discard_changes(worktree: Path) -> None:
    """Throw away uncommitted edits (used after stages that may only read or run)."""
    git(worktree, "reset", "--hard", "--quiet", "HEAD")
    git(worktree, "-c", f"core.excludesFile={DEFAULT_IGNORE}", "clean", "-fdq")


def merge_base(repo: Path, a: str, b: str) -> str:
    return git(repo, "merge-base", a, b)


def default_base(repo: Path) -> str:
    """The branch reviews compare against: main, else master, else HEAD."""
    for name in ("main", "master"):
        if branch_exists(repo, name):
            return name
    return "HEAD"


def local_branches(repo: Path) -> list[str]:
    out = git(
        repo, "for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", "refs/heads/"
    )
    return [b for b in out.splitlines() if b]


def is_clean(repo: Path) -> bool:
    return git(repo, "status", "--porcelain", "--untracked-files=no") == ""


def current_branch(repo: Path) -> str:
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD")


def squash_merge(repo: Path, branch: str, message: str) -> str:
    """Squash-merge ``branch`` into the current checkout and commit it, as the user."""
    if not is_clean(repo):
        raise GitError("your checkout has uncommitted changes; commit or stash them first")
    git(repo, "merge", "--squash", "--quiet", branch)
    git(repo, "commit", "--quiet", "--no-verify", "-m", message)
    return git(repo, "rev-parse", "HEAD")
