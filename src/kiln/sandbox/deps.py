"""Make a project's tools and installed dependencies usable inside the sandbox.

A job works in a fresh checkout, which has no ``node_modules`` or ``venv`` (they
aren't in git), and the sandbox hides the home folder, where nvm, uv, bun and
friends keep their tools. This module finds what the project needs and how to
share it safely:

- ``node_modules`` folders: mounted as a *throwaway writable layer* over the
  main checkout's copy. Agents and checks can use (and even modify) them; the
  real folder is never changed.
- Python virtualenvs (folders with ``pyvenv.cfg``): mounted read-only at their
  original path, because venvs contain absolute paths. Their ``bin`` goes first
  on PATH.
- Tools on the host PATH that live under the home folder (node from nvm, uv,
  bun, ...): their install folder is mounted read-only and added to PATH.

Never shared: Kiln's own state, and secrets folders (~/.ssh, ~/.config, ...).
"""

from __future__ import annotations

import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from kiln.paths import data_home

TOOLS = (
    "node", "npm", "npx", "pnpm", "yarn", "bun", "deno",
    "python3", "python", "uv", "poetry", "pytest",
    "go", "cargo", "rustc", "java", "mvn", "gradle", "ruby", "bundle", "php", "composer",
)  # fmt: skip
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "env", "__pycache__", "dist", "build",
             ".next", ".cache", "target", ".tox"}  # fmt: skip
MAX_DEPTH = 3
# Folders under $HOME that must never be mounted, even if a tool lives there.
_PRIVATE = (".ssh", ".gnupg", ".config", ".aws", ".kube", ".docker", ".netrc", ".claude",
            ".password-store", ".local/share/keyrings")  # fmt: skip


@dataclass
class Shares:
    overlays: list[Path] = field(default_factory=list)  # relative to the repo
    venvs: list[Path] = field(default_factory=list)  # relative to the repo
    ro_binds: list[Path] = field(default_factory=list)  # absolute host paths, mounted as-is
    path: list[str] = field(default_factory=list)  # extra PATH entries, in order

    def describe(self) -> list[str]:
        out = [f"{p}/ (throwaway copy)" for p in self.overlays]
        out += [f"{p}/ (read-only)" for p in self.venvs]
        out += [str(p) for p in self.ro_binds]
        return out


def _walk(repo: Path) -> list[Path]:
    """Folders under repo up to MAX_DEPTH, skipping dependency and build folders."""
    found: list[Path] = []
    stack: list[tuple[Path, int]] = [(repo, 0)]
    while stack:
        d, depth = stack.pop()
        try:
            entries = sorted(e for e in d.iterdir() if e.is_dir() and not e.is_symlink())
        except OSError:
            continue
        for e in entries:
            found.append(e)
            if depth + 1 < MAX_DEPTH and e.name not in SKIP_DIRS and not e.name.startswith("."):
                stack.append((e, depth + 1))
    return found


def _private(p: Path, home: Path) -> bool:
    p = p.resolve()
    if p == home or p.is_relative_to(data_home().resolve()):
        return True
    # Kiln's own environment is never shared with agents.
    if p.is_relative_to(Path(sys.prefix).resolve()):
        return True
    return any(p.is_relative_to(home / name) for name in _PRIVATE)


def _tool_mount(which: Path, home: Path) -> tuple[list[Path], str] | None:
    """What to mount for one tool found on PATH, and the PATH entry to add."""
    real = which.resolve()
    if not which.is_relative_to(home) and not real.is_relative_to(home):
        return None  # under /usr or similar: already visible
    if _private(real, home) or _private(which.parent, home):
        return None
    root = real.parent.parent
    # A toolchain folder (bin/ next to lib/), like ~/.nvm/versions/node/v24: mount it whole,
    # so npm finds its own modules. Never a broad folder like ~/.local.
    if (root / "lib").is_dir() and root not in (home, home / ".local") and not _private(root, home):
        mounts = [root]
    else:
        mounts = [real]
    if which != real and not any(which.is_relative_to(m) for m in mounts):
        mounts.append(which)
    return mounts, str(which.parent)


def detect(repo: Path, tools: tuple[str, ...] = TOOLS) -> Shares:
    repo = repo.resolve()
    home = Path.home().resolve()
    shares = Shares()
    for d in _walk(repo):
        rel = d.relative_to(repo)
        if d.name == "node_modules" and "node_modules" not in rel.parts[:-1]:
            shares.overlays.append(rel)
        elif (d / "pyvenv.cfg").is_file():
            shares.venvs.append(rel)
            shares.path.append(str(d / "bin"))
            base = _venv_home(d / "pyvenv.cfg")
            if base is not None and base.is_relative_to(home) and not _private(base, home):
                shares.ro_binds.append(base.parent if base.name == "bin" else base)
    for name in tools:
        found = shutil.which(name)
        if found is None or _private(Path(found).parent, home):
            continue
        mount = _tool_mount(Path(found), home)
        if mount is None:
            continue
        mounts, bin_dir = mount
        for m in mounts:
            if not any(m.is_relative_to(existing) for existing in shares.ro_binds):
                shares.ro_binds.append(m)
        if bin_dir not in shares.path:
            shares.path.append(bin_dir)
    return shares


def _venv_home(cfg: Path) -> Path | None:
    try:
        for line in cfg.read_text().splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "home" and value.strip():
                return Path(value.strip()).resolve()
    except OSError:
        return None
    return None
