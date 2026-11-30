"""Agents that need the human: questions, answers, and blocked websites."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Input, TextArea

from kiln import config as cfg
from kiln import workflow
from kiln.adapters import AgentRequest, AgentResult
from kiln.jobs import Decision, blocked_hosts, run_job
from kiln.paths import RepoPaths
from kiln.state import Store
from kiln.tui.app import InputScreen, KilnApp, RunScreen

BUG = "sync not working with fragrantica"


def project(tmp_path: Path, flow: dict[str, list[str]] | None = None) -> RepoPaths:
    repo = tmp_path / "proj"
    repo.mkdir()
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("# p\n")
    (repo / ".fake_flow").write_text(json.dumps(flow or {}))
    (repo / "kiln.yaml").write_text(
        cfg.dump(cfg.KilnConfig.model_validate({"sandbox": {"kind": "none"}}))
    )
    subprocess.run([*sh, "add", "-A"], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", "init"], check=True)
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    return paths


@pytest.fixture
def counters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "counters"
    d.mkdir()
    monkeypatch.setenv("FAKE_COUNTER_DIR", str(d))
    return d


def test_blocked_hosts_filters_noise_and_allowed() -> None:
    denied = [
        "www.fragrantica.com:443 (not on allowlist)",
        "www.fragrantica.com:443 (not on allowlist)",
        "http-intake.logs.us5.datadoghq.com:443 (not on allowlist)",
        "registry.npmjs.org:443 (not on allowlist)",
        "api.open-meteo.com:443 (not on allowlist)",
        "example.com:8080 (not on allowlist)",
        "10.0.0.1:443 (no public address)",
    ]
    assert blocked_hosts(denied, ["api.anthropic.com", "api.open-meteo.com"]) == [
        "www.fragrantica.com",
        "example.com:8080",
    ]


def test_answering_a_question_continues(
    tmp_path: Path, fake_claude: Path, counters: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = project(tmp_path, {"validator": ["unclear", "valid"]})
    record = tmp_path / "rec.json"
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))
    seen: list[tuple[str, bool]] = []

    def decide(job, stage, result):  # type: ignore[no-untyped-def]
        seen.append((stage.id, result.asking))
        if result.asking:
            return Decision(True, note="The error says 'Cloudflare blocked'. Username: jim")
        return Decision(True)

    with Store(paths.db) as store:
        out = run_job(
            store, paths, cfg.load(paths.config), workflow.load("bug"), BUG, decide=decide
        )
        kinds = [e.kind for e in store.events() if e.kind.startswith("stage.")]
    assert out.job.state == "done", out.job.summary
    assert [r.stage for r in out.results] == ["validator", "validator", "fixer", "reviewer"]
    assert seen == [("validator", True), ("validator", False)]  # asked, then approved
    assert "stage.ask" in kinds and "stage.answer" in kinds
    prompt = json.loads(Path(f"{record}.fixer").read_text())["stdin"]
    assert "Cloudflare blocked" in prompt  # the answer reaches later agents too


def test_questions_are_limited(tmp_path: Path, fake_claude: Path, counters: Path) -> None:
    paths = project(tmp_path, {"validator": ["unclear"]})
    calls: list[int] = []

    def decide(job, stage, result):  # type: ignore[no-untyped-def]
        calls.append(1)
        return Decision(True, note="I don't know more")

    with Store(paths.db) as store:
        out = run_job(
            store, paths, cfg.load(paths.config), workflow.load("bug"), BUG, decide=decide
        )
    assert out.job.state == "stopped"
    assert "still needs more after 3 answer" in out.job.summary
    assert len(calls) == 3


def test_stop_at_a_question(tmp_path: Path, fake_claude: Path, counters: Path) -> None:
    paths = project(tmp_path, {"validator": ["unclear"]})
    with Store(paths.db) as store:
        out = run_job(
            store,
            paths,
            cfg.load(paths.config),
            workflow.load("bug"),
            BUG,
            decide=lambda *a: Decision(False),
        )
    assert out.job.state == "stopped" and "question" in out.job.summary


def test_without_a_person_a_question_stops(
    tmp_path: Path, fake_claude: Path, counters: Path
) -> None:
    paths = project(tmp_path, {"validator": ["unclear"]})
    with Store(paths.db) as store:
        out = run_job(store, paths, cfg.load(paths.config), workflow.load("bug"), BUG)
    assert out.job.state == "stopped" and "needs more information" in out.job.summary


class ScriptedAgent:
    """An adapter whose replies (and blocked websites) are scripted per stage."""

    name = "scripted"

    def __init__(self, script: dict[str, list[tuple[str, list[str]]]]) -> None:
        self.script = script
        self.prompts: dict[str, list[str]] = {}

    def available(self) -> tuple[bool, str]:
        return True, "scripted"

    def run(self, req: AgentRequest, on_event: Any = None) -> AgentResult:
        stage = req.system_append.split("Kiln stage: ")[1].split(")")[0] if req.system_append \
            else "?"  # fmt: skip
        self.prompts.setdefault(stage, []).append(req.prompt)
        n = len(self.prompts[stage]) - 1
        verdict, denied = self.script[stage][min(n, len(self.script[stage]) - 1)]
        if "You can change the code" in (req.system_append or ""):
            (req.cwd / "HELLO.txt").write_text(f"{stage} {n}\n")
        text = (
            "```json\n"
            + json.dumps(
                {
                    "verdict": verdict,
                    "summary": f"{stage}: {verdict}",
                    "details": "I tried the live site.",
                }
            )
            + "\n```"
        )
        return AgentResult(ok=True, text=text, cost_usd=0.01, network_denied=denied, exit_code=0)


def test_blocked_website_allowed_and_retried(tmp_path: Path) -> None:
    paths = project(tmp_path)
    blocked = ["www.fragrantica.com:443 (not on allowlist)"]
    agent = ScriptedAgent(
        {
            "validator": [("invalid", blocked), ("valid", [])],  # gave up while blocked, then fine
            "fixer": [("done", [])],
            "reviewer": [("approve", [])],
        }
    )
    offered: list[list[str]] = []

    def decide(job, stage, result):  # type: ignore[no-untyped-def]
        if result.asking:
            offered.append(result.blocked_hosts)
            return Decision(True, allow_hosts=result.blocked_hosts)
        return Decision(True)

    with Store(paths.db) as store:
        out = run_job(
            store,
            paths,
            cfg.load(paths.config),
            workflow.load("bug"),
            BUG,
            decide=decide,
            adapters=lambda stage, sandbox: agent,
        )
        allowed_events = store.events(kind="sandbox.allowed")
    assert out.job.state == "done", out.job.summary
    assert offered == [["www.fragrantica.com"]]
    assert "www.fragrantica.com" in cfg.load(paths.config).sandbox.allow_hosts  # saved
    assert allowed_events[0].data["hosts"] == ["www.fragrantica.com"]
    assert "you can reach them now: www.fragrantica.com" in agent.prompts["validator"][1]


def test_blocked_website_not_allowed_still_retries_with_answer(tmp_path: Path) -> None:
    paths = project(tmp_path)
    agent = ScriptedAgent(
        {
            "validator": [("invalid", ["evil.example:443 (not on allowlist)"]), ("invalid", [])],
        }
    )
    with Store(paths.db) as store:
        out = run_job(
            store,
            paths,
            cfg.load(paths.config),
            workflow.load("bug"),
            BUG,
            decide=lambda job, stage, result: Decision(True, note="don't use that site"),
            adapters=lambda stage, sandbox: agent,
        )
    assert out.job.state == "stopped"  # second answer: a plain "not a bug", nothing blocked
    assert "evil.example" not in cfg.load(paths.config).sandbox.allow_hosts


def test_ask_in_the_app(tmp_path: Path, fake_claude: Path, counters: Path) -> None:
    paths = project(tmp_path, {"validator": ["unclear", "valid"]})
    app = KilnApp(paths)

    async def scenario() -> None:
        async with app.run_test(size=(150, 50)) as pilot:
            await pilot.pause()
            await pilot.press("down", "enter")
            for _ in range(100):
                if isinstance(app.screen, InputScreen):
                    break
                await pilot.pause(0.05)
            app.screen.query_one("#request", TextArea).text = BUG
            await pilot.press("ctrl+s")
            for _ in range(200):
                if isinstance(app.screen, RunScreen) and app.screen.awaiting:
                    break
                await pilot.pause(0.05)
            run = app.screen
            assert isinstance(run, RunScreen) and run.asking
            await pilot.press("enter")  # empty answer: refused, still waiting
            await pilot.pause()
            assert run.awaiting
            run.query_one("#note", Input).value = "The error mentions Cloudflare"
            await pilot.press("enter")
            for _ in range(200):  # then the validator approves -> the normal pause
                if run.awaiting and not run.asking:
                    break
                await pilot.pause(0.05)
            await pilot.press("enter")
            for _ in range(200):
                if run.outcome is not None:
                    break
                await pilot.pause(0.05)
            assert run.outcome is not None and run.outcome.job.state == "done"

    asyncio.run(scenario())
