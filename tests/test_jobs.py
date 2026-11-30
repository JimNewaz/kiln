from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from kiln import config as cfg
from kiln import git, workflow
from kiln.jobs import Decision, make_sandbox, run_job, tools_for
from kiln.paths import RepoPaths
from kiln.sandbox import BwrapSandbox, NoSandbox
from kiln.state import Store

CONF = {"sandbox": {"kind": "none"}, "checks": ["test -f HELLO.txt"]}


def make_repo(root: Path, flow: dict[str, list[str]] | None = None) -> Path:
    repo = root / "proj"
    repo.mkdir()
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("# proj\n")
    (repo / ".fake_flow").write_text(json.dumps(flow or {}))
    subprocess.run([*sh, "add", "-A"], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", "init"], check=True)
    return repo


@pytest.fixture
def counters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "counters"
    d.mkdir()
    monkeypatch.setenv("FAKE_COUNTER_DIR", str(d))
    return d


def setup(tmp_path: Path, flow: dict[str, list[str]] | None = None, **conf: object):  # type: ignore[no-untyped-def]
    repo = make_repo(tmp_path, flow)
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    return repo, paths, Store(paths.db), cfg.KilnConfig.model_validate({**CONF, **conf})


BUG = "The calendar shows yesterday's date after 6pm for UTC+6 users."


def test_bug_happy_path(
    tmp_path: Path, fake_claude: Path, counters: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, paths, store, conf = setup(tmp_path)
    record = tmp_path / "rec.json"
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))
    asked: list[str] = []

    def decide(job, stage, result):  # type: ignore[no-untyped-def]
        asked.append(f"{stage.id}:{result.verdict}")
        return Decision(approve=True, note="keep the API the same")

    out = run_job(store, paths, conf, workflow.load("bug"), BUG, decide=decide)

    assert out.job.state == "done", out.job.summary
    assert [r.stage for r in out.results] == ["validator", "fixer", "reviewer"]
    assert asked == ["validator:valid"]  # paused once, after the validator
    assert out.branch == "kiln/bug-1"
    assert git.git(repo, "show", "kiln/bug-1:HELLO.txt") == "change by fixer #1"
    assert out.files == ["HELLO.txt"]  # SCRATCH.txt from the run-only validator was discarded
    assert all(c.passed for c in out.checks)
    log = git.git(repo, "log", "-1", "--format=%an%n%B", "kiln/bug-1")
    assert log.startswith("Kiln") and "Kiln-Job: 1" in log
    # The fixer saw the bug report, the validator's findings and the human's note.
    fixer_prompt = json.loads(Path(f"{record}.fixer").read_text())["stdin"]
    assert BUG in fixer_prompt
    assert "details from validator call 1" in fixer_prompt
    assert "keep the API the same" in fixer_prompt
    # The reviewer saw the diff.
    assert "change by fixer #1" in json.loads(Path(f"{record}.reviewer").read_text())["stdin"]
    kinds = [e.kind for e in store.events()]
    assert "stage.pause" in kinds and "stage.decision" in kinds


def test_invalid_bug_stops_after_validator(
    tmp_path: Path, fake_claude: Path, counters: Path
) -> None:
    repo, paths, store, conf = setup(tmp_path, {"validator": ["invalid"]})
    out = run_job(store, paths, conf, workflow.load("bug"), BUG)
    assert out.job.state == "stopped"
    assert out.job.summary.startswith("Validator: validator says invalid")
    assert [r.stage for r in out.results] == ["validator"]
    assert out.branch is None and not git.branch_exists(repo, "kiln/bug-1")


def test_human_stops_at_pause(tmp_path: Path, fake_claude: Path, counters: Path) -> None:
    _, paths, store, conf = setup(tmp_path)
    out = run_job(
        store, paths, conf, workflow.load("bug"), BUG, decide=lambda *a: Decision(approve=False)
    )
    assert out.job.state == "stopped"
    assert "you stopped it after the Validator" in out.job.summary
    assert [r.stage for r in out.results] == ["validator"]


def test_reviewer_sends_back_to_fixer(tmp_path: Path, fake_claude: Path, counters: Path) -> None:
    repo, paths, store, conf = setup(tmp_path, {"reviewer": ["changes", "approve"]})
    out = run_job(store, paths, conf, workflow.load("bug"), BUG)
    assert out.job.state == "done"
    assert [r.stage for r in out.results] == ["validator", "fixer", "reviewer", "fixer", "reviewer"]
    assert git.git(repo, "show", "kiln/bug-1:HELLO.txt").splitlines() == [
        "change by fixer #1",
        "change by fixer #2",
    ]


def test_reviewer_rounds_run_out(tmp_path: Path, fake_claude: Path, counters: Path) -> None:
    _, paths, store, conf = setup(tmp_path, {"reviewer": ["changes"]})
    out = run_job(store, paths, conf, workflow.load("bug"), BUG)
    assert out.job.state == "stopped"
    assert "after 2 round" in out.job.summary
    assert out.branch == "kiln/bug-1"  # kept for the human


def test_failing_checks_go_back_to_writer(
    tmp_path: Path, fake_claude: Path, counters: Path
) -> None:
    # Passes before any change (no HELLO.txt), fails after the first fix, passes after the 2nd.
    _, paths, store, conf = setup(
        tmp_path, checks=["test ! -f HELLO.txt || grep -q '#2' HELLO.txt"]
    )
    out = run_job(store, paths, conf, workflow.load("bug"), BUG)
    assert out.job.state == "done", out.job.summary
    assert [r.stage for r in out.results] == ["validator", "fixer", "fixer", "reviewer"]


def test_already_failing_checks_dont_send_work_back(
    tmp_path: Path, fake_claude: Path, counters: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Like tests that need a website the sandbox blocks: failing before and after.
    _, paths, store, conf = setup(tmp_path, checks=["test -f NEVER.txt", "test -f HELLO.txt"])
    record = tmp_path / "rec.json"
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))
    out = run_job(store, paths, conf, workflow.load("bug"), BUG)
    assert out.job.state == "done", out.job.summary
    assert [r.stage for r in out.results] == ["validator", "fixer", "reviewer"]
    never = next(c for c in out.checks if c.command == "test -f NEVER.txt")
    assert not never.passed and never.failed_before
    assert [e.data["command"] for e in store.events(kind="baseline.result")] == [
        "test -f NEVER.txt",
        "test -f HELLO.txt",
    ]
    prompt = json.loads(Path(f"{record}.validator").read_text())["stdin"]
    assert "already failed before any change" in prompt and "NEVER.txt" in prompt


def test_unknown_verdict_fails_job(tmp_path: Path, fake_claude: Path, counters: Path) -> None:
    _, paths, store, conf = setup(tmp_path, {"validator": ["maybe"]})
    out = run_job(store, paths, conf, workflow.load("bug"), BUG)
    assert out.job.state == "failed"
    assert "expected one of" in out.job.summary


def test_security_clean_is_done(tmp_path: Path, fake_claude: Path, counters: Path) -> None:
    _, paths, store, conf = setup(tmp_path, {"auditor": ["clean"]})
    out = run_job(store, paths, conf, workflow.load("security"), "whole project")
    assert out.job.state == "done"
    assert out.branch is None  # read-only workflows make no branch


def test_review_workflow_gets_branch_diff(
    tmp_path: Path, fake_claude: Path, counters: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, paths, store, conf = setup(tmp_path)
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*sh, "switch", "-q", "-c", "fix/x"], check=True)
    (repo / "x.py").write_text("print('x')\n")
    subprocess.run([*sh, "add", "x.py"], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", "x"], check=True)
    subprocess.run([*sh, "switch", "-q", "main"], check=True)
    record = tmp_path / "rec.json"
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))
    out = run_job(store, paths, conf, workflow.load("review"), "fix/x")
    assert out.job.state == "done"
    prompt = json.loads(Path(f"{record}.reviewer").read_text())["stdin"]
    assert "x.py" in prompt and "print('x')" in prompt


def test_feature_full_flow(tmp_path: Path, fake_claude: Path, counters: Path) -> None:
    _, paths, store, conf = setup(tmp_path, {"checker": ["gaps", "matches"]})
    out = run_job(store, paths, conf, workflow.load("feature"), "export to Google Calendar")
    assert out.job.state == "done", out.job.summary
    assert [r.stage for r in out.results] == [
        "researcher",
        "planner",
        "builder",
        "checker",
        "builder",
        "checker",
        "breaker",
        "reviewer",
    ]


def test_tools_and_internet_per_stage() -> None:
    wf = workflow.load("feature")
    tools, deny = tools_for(wf.stage("researcher"))
    assert "WebSearch" in tools and "Edit" not in tools and "Edit" in deny
    tools, deny = tools_for(wf.stage("builder"))
    assert "Edit" in tools and "WebSearch" in deny and "Bash(git *)" in deny
    tools, deny = tools_for(wf.stage("breaker"))
    assert "Bash" in tools and "Edit" in deny
    c = cfg.KilnConfig()
    assert isinstance(make_sandbox(c, internet=True), BwrapSandbox)
    assert "*" in make_sandbox(c, internet=True).allow_hosts  # type: ignore[attr-defined]
    assert "*" not in make_sandbox(c).allow_hosts  # type: ignore[attr-defined]
    assert isinstance(
        make_sandbox(cfg.KilnConfig.model_validate({"sandbox": {"kind": "none"}})), NoSandbox
    )


def test_project_override_and_validation(tmp_path: Path) -> None:
    wf = workflow.load("bug")
    wf.stages[1].model = "sonnet"
    workflow.save_project(wf, tmp_path)
    assert workflow.load("bug", tmp_path).stage("fixer").model == "sonnet"
    workflow.reset_project("bug", tmp_path)
    assert workflow.load("bug", tmp_path).stage("fixer").model == "opus"
    bad = wf.model_dump()
    bad["stages"][0]["verdicts"] = {"valid": "back:reviewer"}
    with pytest.raises(ValueError, match="earlier stage"):
        workflow.Workflow.model_validate(bad)
