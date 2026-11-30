"""Where Kiln keeps its state.

State lives outside the repo, under ``$KILN_HOME`` (or ``$XDG_DATA_HOME/kiln``,
or ``~/.local/share/kiln``), in one folder per repo. That folder is never mounted
into a sandbox, so agents can't read or rewrite the audit log.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path


def data_home() -> Path:
    if kiln_home := os.environ.get("KILN_HOME"):
        return Path(kiln_home)
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg) / "kiln"


def repo_root(start: Path) -> Path:
    """The git top level containing ``start``, or ``start`` itself outside git."""
    start = start.resolve()
    try:
        out = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return start
    return Path(out.stdout.strip()).resolve()


def repo_id(root: Path) -> str:
    """Stable, unique ID for a repo: readable name plus a hash of the absolute path.

    Two repos with the same folder name (``~/work/app``, ``~/side/app``) get
    different IDs, so their state never mixes.
    """
    absolute = str(root.resolve())
    digest = hashlib.sha256(absolute.encode()).hexdigest()[:12]
    name = re.sub(r"[^A-Za-z0-9_.-]+", "-", root.name).strip("-.") or "repo"
    return f"{name}-{digest}"


@dataclass(frozen=True)
class RepoPaths:
    root: Path
    id: str
    state_dir: Path

    @property
    def db(self) -> Path:
        return self.state_dir / "state.db"

    @property
    def blobs(self) -> Path:
        return self.state_dir / "blobs"

    @property
    def config(self) -> Path:
        return self.root / "kiln.yaml"

    @classmethod
    def for_repo(cls, start: Path) -> RepoPaths:
        root = repo_root(start)
        rid = repo_id(root)
        return cls(root=root, id=rid, state_dir=data_home() / "repos" / rid)

    def ensure(self) -> None:
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.state_dir.chmod(0o700)
