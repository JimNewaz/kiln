"""Live picture of one job, folded from the event log (used by the TUI).

It only reads the database, so it shows the same thing whether the job runs in
this process or another one.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from kiln.state import Event, Job, Store
from kiln.workflow import Workflow


@dataclass
class StageView:
    id: str
    title: str
    model: str
    internet: bool
    pause_after: bool
    access: str
    # waiting | running | done | sent back | stopped | failed | paused | asking
    status: str = "waiting"
    verdict: str | None = None
    summary: str = ""
    details: str = ""
    runs: int = 0
    cost: float = 0.0
    started: float | None = None
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=40))


@dataclass
class CheckView:
    command: str
    passed: bool | None = None


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


class JobView:
    def __init__(self, store: Store, job_id: int, wf: Workflow) -> None:
        self.store = store
        self.job_id = job_id
        self.wf = wf
        self.job: Job = store.job(job_id)
        self.stages: dict[str, StageView] = {
            s.id: StageView(s.id, s.title, s.model, s.internet, s.pause_after, s.access)
            for s in wf.active
        }
        self.checks: dict[str, CheckView] = {}
        self.baseline_failed: set[str] = set()
        self.log: deque[tuple[str, str, str]] = deque(maxlen=200)  # (clock, text, style)
        self.cost = 0.0
        self.notes: list[str] = []
        self.started = _ts(self.job.created_at)
        self.last_id = self._first_event_id() - 1
        self._agent_stage: dict[int, str] = {}

    def _first_event_id(self) -> int:
        for e in self.store.events(kind="job.created"):
            if e.data.get("job_id") == self.job_id:
                return e.id
        return 1

    @property
    def paused_stage(self) -> StageView | None:
        if self.job.state != "paused" or self.job.stage is None:
            return None
        return self.stages.get(self.job.stage)

    def poll(self) -> bool:
        """Read new events. Returns True if anything changed."""
        self.job = self.store.job(self.job_id)
        events = self.store.events_after(self.last_id)
        changed = False
        for e in events:
            self.last_id = e.id
            if e.data.get("job_id") == self.job_id:
                self._apply(e)
                changed = True
        return changed

    def _say(self, e: Event, text: str, style: str = "") -> None:
        self.log.append((e.ts[11:19], text, style))

    def _apply(self, e: Event) -> None:
        d = e.data
        stage = self.stages.get(str(d.get("stage") or d.get("role") or ""))
        if e.kind == "stage.start" and stage:
            stage.status, stage.started = "running", _ts(e.ts)
            stage.runs += 1
            stage.lines.clear()
            again = f" (round {d['round'] + 1})" if d.get("round") else ""
            self._say(e, f"{stage.title} started{again} · {stage.model}", "bold")
        elif e.kind == "agent.start" and stage:
            self._agent_stage[e.id] = stage.id
        elif e.kind == "agent.activity" and stage:
            stage.lines.append(str(d.get("line", "")))
        elif e.kind == "agent.finish" and stage:
            stage.cost += float(d.get("cost_usd") or 0)
            self.cost += float(d.get("cost_usd") or 0)
        elif e.kind == "stage.result" and stage:
            stage.verdict, stage.summary = d.get("verdict"), str(d.get("summary", ""))
            stage.details = str(d.get("details", ""))
            if not d.get("ok"):
                stage.status = "failed"
                self._say(e, f"{stage.title} failed: {str(d.get('error'))[:200]}", "red")
                return
            action = self.wf.stage(stage.id).verdicts.get(stage.verdict or "", "")
            stage.status = (
                "stopped"
                if action == "stop"
                else "sent back"
                if action.startswith("back:")
                else "done"
            )
            style = {"stopped": "yellow", "sent back": "magenta"}.get(stage.status, "green")
            self._say(e, f"{stage.title}: {stage.verdict} · {stage.summary[:160]}", style)
        elif e.kind == "stage.pause" and stage:
            stage.status = "paused"
            self._say(e, f"waiting for you: approve the {stage.title}'s result", "bold yellow")
        elif e.kind == "stage.ask" and stage:
            stage.status = "asking"
            hosts = d.get("blocked_hosts") or []
            extra = f" (it was blocked from {', '.join(hosts)})" if hosts else ""
            self._say(e, f"the {stage.title} needs your input{extra}", "bold yellow")
        elif e.kind == "stage.answer" and stage:
            if not d.get("approve"):
                self._say(e, "you stopped the job", "bold")
            else:
                stage.status = "running"
                said = f": {str(d.get('note'))[:120]}" if d.get("note") else ""
                self._say(e, f"you answered{said}", "bold")
        elif e.kind == "sandbox.allowed":
            self._say(e, f"allowed from now on: {', '.join(d.get('hosts') or [])}", "bold")
        elif e.kind == "stage.decision" and stage:
            stage.status = "done"
            if d.get("note"):
                self.notes.append(str(d["note"]))
            self._say(
                e,
                "you approved" + (f" with a note: {d['note']}" if d.get("note") else "")
                if d.get("approve")
                else "you stopped the job",
                "bold",
            )
        elif e.kind == "baseline.start":
            if not self.baseline_failed and not any(
                line[1].startswith("before any change") for line in self.log
            ):
                self._say(
                    e, "before any change: running your checks to see what already fails", "dim"
                )
        elif e.kind == "baseline.result":
            if not d.get("passed"):
                self.baseline_failed.add(d["command"])
                why = _blocked(d)
                self._say(
                    e, f"before any change, this check already fails: {d['command']}{why}", "yellow"
                )
        elif e.kind == "check.start":
            self.checks[d["command"]] = CheckView(d["command"])
        elif e.kind == "check.result":
            self.checks[d["command"]] = CheckView(d["command"], bool(d.get("passed")))
            if d.get("passed"):
                self._say(e, f"check passed: {d['command']}", "green")
            elif d["command"] in self.baseline_failed:
                self._say(e, f"check still fails, as it did before: {d['command']}", "yellow")
            else:
                self._say(e, f"check FAILED: {d['command']}{_blocked(d)}", "red")
        elif e.kind == "job.update" and d.get("state") in ("done", "stopped", "failed"):
            style = {"done": "bold green", "stopped": "bold yellow"}.get(d["state"], "bold red")
            self._say(e, f"job {d['state']}", style)
        elif e.kind == "stage.note":
            self._say(e, str(d.get("note", "")), "dim")


def _blocked(d: dict[str, object]) -> str:
    raw = d.get("network_denied")
    hosts = [h for h in raw if isinstance(h, str)] if isinstance(raw, list) else []
    hosts = [h for h in hosts if not h.startswith("registry.npmjs.org")]
    if not hosts:
        return ""
    return (
        f" (it tried to reach {', '.join(hosts[:3])}, which the sandbox blocks; "
        "allow it in Set up agents if the test needs it)"
    )
