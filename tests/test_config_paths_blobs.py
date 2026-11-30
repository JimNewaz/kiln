from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from kiln import config as cfg
from kiln.blobs import BlobStore
from kiln.paths import RepoPaths, repo_id

# -- config -------------------------------------------------------------------


def test_defaults_are_safe() -> None:
    c = cfg.KilnConfig()
    assert c.autonomy == cfg.Autonomy.L1
    assert "review" in c.gates and "reviewer" in c.roles
    assert c.max_fix_rounds >= 1


def test_dump_round_trips(tmp_path: Path) -> None:
    p = tmp_path / "kiln.yaml"
    p.write_text(cfg.dump(cfg.KilnConfig()))
    assert cfg.load(p) == cfg.KilnConfig()


def test_missing_file_means_defaults(tmp_path: Path) -> None:
    assert cfg.load(tmp_path / "nope.yaml") == cfg.KilnConfig()


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("autonmy: L2\n", "autonmy"),  # typo: unknown keys are errors
        ("autonomy: L9\n", "autonomy"),
        ("budget: {per_task_usd: 50, per_day_usd: 10}\n", "per_task_usd <="),
        ("roles: {coder: {agent: claude}}\n", "missing"),
        ("- a list\n", "mapping"),
        ("a: [unclosed\n", "YAML"),
    ],
)
def test_bad_config_rejected(tmp_path: Path, text: str, match: str) -> None:
    p = tmp_path / "kiln.yaml"
    p.write_text(text)
    with pytest.raises(cfg.ConfigError, match=match):
        cfg.load(p)


# -- paths --------------------------------------------------------------------


def test_same_folder_name_different_ids(tmp_path: Path) -> None:
    a, b = tmp_path / "work" / "app", tmp_path / "side" / "app"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    assert repo_id(a) != repo_id(b)
    assert repo_id(a).startswith("app-")


def test_state_lives_outside_repo(tmp_path: Path, kiln_home: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "sub").mkdir()
    p = RepoPaths.for_repo(repo / "sub")
    assert p.root == repo.resolve()
    assert p.state_dir.is_relative_to(kiln_home)
    assert not p.state_dir.is_relative_to(repo)
    p.ensure()
    assert oct(p.state_dir.stat().st_mode & 0o777) == "0o700"


# -- blobs --------------------------------------------------------------------


def test_blobs_dedupe_and_round_trip(tmp_path: Path) -> None:
    store = BlobStore(tmp_path / "blobs")
    d1 = store.put_bytes(b"hello" * 1000)
    d2 = store.put_bytes(b"hello" * 1000)
    assert d1 == d2
    assert store.get(d1) == b"hello" * 1000
    assert store.size_bytes() < 5000  # compressed

    f = tmp_path / "t.jsonl"
    f.write_bytes(b"hello" * 1000)
    assert store.put_file(f) == d1


def test_blob_digest_validated(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        BlobStore(tmp_path).get("../../etc/passwd")
