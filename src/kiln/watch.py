"""``kiln watch``: a live view of the team, read from the event log.

It only reads the database, so it can run in another terminal while ``kiln go``
works, and it shows the same thing ``kiln go`` shows. Layout:

    ┌ goal, state, cost, time ─────────────────────────────────────┐
    │ board: every task and where it is   │ now: each agent at work │
    │                                     │ (live tool calls)       │
    ├ log: hand-offs, checks, reviews ─────────────────────────────┤
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from rich.console import Group, RenderableType
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from kiln.state import Event, Goal, Store, Task, TaskState

S = TaskState

STATE_STYLE: dict[TaskState, str] = {
    S.PROPOSED: "dim",
    S.PLANNED: "white",
    S.READY: "white",
    S.TESTS_WRITTEN: "cyan",
    S.CODING: "bold yellow",
    S.PR_OPEN: "yellow",
    S.VERIFYING: "bold cyan",
    S.CHANGES_REQUESTED: "magenta",
    S.MERGE_READY: "bold green",
    S.MERGED: "green",
    S.BLOCKED: "red",
    S.NEEDS_HUMAN: "bold red",
    S.NEEDS_MONEY: "bold red",
    S.CANCELLED: "dim",
}
ROLE_STYLE = {
    "planner": "blue",
    "coder": "yellow",
    "fixer": "magenta",
    "reviewer": "cyan",
    "checks": "green",
}


@dataclass
class _Agent:
    role: str
    task_id: int | None
    model: str
    started: float
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=14))


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


class Watcher:
    """Folds new events into a picture of the team. Call ``poll`` then ``render``."""

    def __init__(self, store: Store, goal_id: int | None = None) -> None:
        self.store = store
        self.goal_id = goal_id
        self.goal: Goal | None = None
        self.last_id = 0
        self.started_at: float | None = None
        self.active: dict[int, _Agent] = {}
        self.checks: dict[int, dict[str, bool | None]] = {}
        self.reviews: dict[int, str] = {}
        self.log: deque[Text] = deque(maxlen=9)
        self.pending: list[Text] = []  # every log line since the last take_lines()
        self.cost = 0.0
        self._task_ids: set[int] = set()

    # -- reading ----------------------------------------------------------------

    def poll(self) -> None:
        goal = self.store.goal(self.goal_id) if self.goal_id else self.store.latest_goal()
        if goal is not None and (self.goal is None or goal.id != self.goal.id):
            self._reset(goal)
        self.goal = goal
        self._task_ids = {t.id for t in self.tasks()}
        for e in self.store.events_after(self.last_id):
            self.last_id = e.id
            if self._mine(e):
                self._apply(e)

    def _reset(self, goal: Goal) -> None:
        self.active.clear()
        self.checks.clear()
        self.reviews.clear()
        self.log.clear()
        self.cost = 0.0
        self.started_at = _ts(goal.created_at)
        created = [
            e for e in self.store.events(kind="goal.created") if e.data.get("goal_id") == goal.id
        ]
        self.last_id = created[0].id - 1 if created else 0

    def tasks(self) -> list[Task]:
        if self.goal is not None:
            return self.store.tasks(goal_id=self.goal.id)
        return [t for t in self.store.tasks() if t.state not in (S.MERGED, S.CANCELLED)]

    def _mine(self, e: Event) -> bool:
        if self.goal is None:
            return True
        if e.data.get("goal_id") == self.goal.id:
            return True
        return e.task_id is not None and e.task_id in self._task_ids

    def _apply(self, e: Event) -> None:
        d = e.data
        if e.kind == "agent.start":
            self.active[e.id] = _Agent(d.get("role", "?"), e.task_id, d.get("model", ""), _ts(e.ts))
            self._say(e, f"{d.get('role')} started", ROLE_STYLE.get(d.get("role", ""), ""))
        elif e.kind == "agent.activity":
            agent = self.active.get(d.get("start_id", -1))
            if agent is not None:
                agent.lines.append(d.get("line", ""))
        elif e.kind == "agent.finish":
            self.active.pop(d.get("start_id", -1), None)
            self.cost += float(d.get("cost_usd") or 0)
            ok = "done" if d.get("ok") else f"failed: {str(d.get('error'))[:80]}"
            self._say(
                e,
                f"{d.get('role')} {ok} · ${d.get('cost_usd', 0):.3f} · "
                f"{d.get('duration_s', 0):.0f}s",
                "green" if d.get("ok") else "red",
            )
        elif e.kind == "check.start" and e.task_id is not None:
            self.checks.setdefault(e.task_id, {})[d["command"]] = None
        elif e.kind == "check.result" and e.task_id is not None:
            self.checks.setdefault(e.task_id, {})[d["command"]] = bool(d.get("passed"))
            mark = "passed" if d.get("passed") else "FAILED"
            self._say(e, f"check {mark}: {d['command']}", "green" if d.get("passed") else "red")
        elif e.kind == "review.result" and e.task_id is not None:
            verdict = "approved" if d.get("approved") else "changes requested"
            self.reviews[e.task_id] = verdict
            self._say(
                e,
                f"review {verdict}: {str(d.get('summary', ''))[:90]}",
                "green" if d.get("approved") else "magenta",
            )
        elif e.kind == "task.transition":
            to = TaskState(d["to"])
            reason = f" ({str(d['reason'])[:80]})" if d.get("reason") else ""
            self._say(e, f"→ {to.value}{reason}", STATE_STYLE.get(to, ""))
        elif e.kind == "goal.plan":
            n = len(d.get("tasks", []))
            self._say(e, f"plan ready: {n} task(s) · {str(d.get('summary', ''))[:80]}", "blue")

    def _say(self, e: Event, msg: str, style: str) -> None:
        clock = e.ts[11:19]
        who = f"#{e.task_id} " if e.task_id is not None else ""
        line = Text.assemble((f"{clock} ", "dim"), (who, "bold"), (msg, style))
        self.log.append(line)
        self.pending.append(line)

    def take_lines(self) -> list[Text]:
        """Log lines added since the last call (for plain, line-by-line output)."""
        lines, self.pending = self.pending, []
        return lines

    # -- drawing ----------------------------------------------------------------

    def render(self) -> RenderableType:
        layout = Layout()
        layout.split_column(
            Layout(self._header(), name="header", size=3),
            Layout(name="body", ratio=1),
            Layout(
                Panel(
                    Group(*self.log) if self.log else Text("waiting...", style="dim"),
                    title="log",
                    border_style="dim",
                ),
                name="log",
                size=11,
            ),
        )
        layout["body"].split_row(
            Layout(self._board(), name="board", ratio=3),
            Layout(self._now(), name="now", ratio=2),
        )
        return layout

    def _header(self) -> Panel:
        if self.goal is None:
            title = Text('kiln · no goal yet: run `kiln go "..."`', style="bold")
        else:
            elapsed = time.time() - (self.started_at or time.time())
            title = Text.assemble(
                ("kiln", "bold"),
                f"  goal #{self.goal.id}: ",
                (self.goal.text[:70], "bold"),
                "  ",
                (self.goal.state, "bold green" if self.goal.state == "done" else "yellow"),
                f"  ${self.cost:.2f}  {int(elapsed // 60)}m{int(elapsed % 60):02d}s",
            )
        return Panel(title, border_style="bright_black")

    def _board(self) -> Panel:
        table = Table(expand=True, box=None, pad_edge=False)
        table.add_column("#", style="bold", width=4)
        table.add_column("task", ratio=1, overflow="ellipsis", no_wrap=True)
        table.add_column("state", width=18)
        table.add_column("checks", width=8)
        table.add_column("review", width=10)
        for t in self.tasks():
            checks = self.checks.get(t.id, {})
            if not checks:
                c = Text("-", style="dim")
            elif any(v is None for v in checks.values()):
                c = Text("running", style="cyan")
            elif all(checks.values()):
                c = Text(f"✓ {len(checks)}", style="green")
            else:
                c = Text(f"✗ {sum(not v for v in checks.values())}", style="red")
            review = self.reviews.get(t.id, "-")
            r = Text(
                review[:10],
                style="green" if review == "approved" else ("magenta" if review != "-" else "dim"),
            )
            state = Text(t.state.value, style=STATE_STYLE.get(t.state, ""))
            table.add_row(str(t.id), t.title, state, c, r)
        if not table.row_count:
            table.add_row("", Text("planning...", style="dim"), "", "", "")
        return Panel(table, title="board", border_style="bright_black")

    def _now(self) -> Panel:
        if not self.active:
            return Panel(Text("idle", style="dim"), title="now", border_style="bright_black")
        parts: list[RenderableType] = []
        for agent in self.active.values():
            style = ROLE_STYLE.get(agent.role, "white")
            secs = int(time.time() - agent.started)
            head = Text.assemble(
                (f"{agent.role}", f"bold {style}"),
                f" #{agent.task_id}" if agent.task_id else "",
                (f"  {agent.model}  {secs}s", "dim"),
            )
            body = Text(
                "\n".join(agent.lines) or "starting...", style="dim" if not agent.lines else ""
            )
            parts.append(Panel(body, title=head, title_align="left", border_style=style))
        return Panel(Group(*parts), title="now", border_style="bright_black")
