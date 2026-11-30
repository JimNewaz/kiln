"""The Kiln terminal app: run ``kiln`` in a project.

Home: pick what to do (fix a bug, build a feature, ...), set up agents, or look
at past jobs. Then paste the request and watch the agents work, one card per
agent, with a pause to approve the approach. When it's done: see the diff and
merge it.
"""

from __future__ import annotations

import queue
import threading
import time
from pathlib import Path
from typing import Any, ClassVar, cast

from rich.console import Group, RenderableType
from rich.syntax import Syntax
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Markdown,
    OptionList,
    RichLog,
    Static,
    TextArea,
)
from textual.widgets.option_list import Option

from kiln import budget, git, github, notify, publish
from kiln import config as cfg
from kiln import gc as gcmod
from kiln import workflow as wfmod
from kiln.jobs import Decision, JobOutcome, StageResult, run_job
from kiln.jobview import JobView, StageView
from kiln.paths import RepoPaths
from kiln.project import suggest_checks, uncommitted
from kiln.router import Route, route
from kiln.state import Job, Store
from kiln.workflow import Stage, Workflow

STATUS_ICON = {
    "waiting": ("○", "dim"),
    "running": ("●", "bold yellow"),
    "done": ("✓", "bold green"),
    "sent back": ("↺", "bold magenta"),
    "stopped": ("■", "bold yellow"),
    "failed": ("✗", "bold red"),
    "paused": ("⏸", "bold yellow"),
    "asking": ("?", "bold yellow"),
}
JOB_STYLE = {
    "done": "green",
    "stopped": "yellow",
    "failed": "red",
    "running": "cyan",
    "paused": "yellow",
}
MODELS = ["opus", "sonnet", "haiku", "fable"]
EFFORTS = ["low", "medium", "high", "xhigh", "max"]


def _ago(iso: str) -> str:
    from datetime import datetime

    secs = time.time() - datetime.fromisoformat(iso).timestamp()
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    return f"{int(secs // 86400)}d ago"


def kiln_app(screen: Screen[Any]) -> KilnApp:
    return cast("KilnApp", screen.app)


def lineup(wf: Workflow) -> Text:
    """One line per agent: number, name, model, what it may do."""
    t = Text()
    for n, s in enumerate(wf.active, 1):
        can = {"read": "reads", "run": "reads + runs", "write": "writes code"}[s.access]
        t.append(f" {n}. ", style="dim")
        t.append(f"{s.title:<16}", style="bold")
        t.append(f"{s.model:<8}", style="cyan")
        t.append(f"{can:<14}", style="dim")
        if s.internet:
            t.append("🌐 internet  ", style="blue")
        if s.pause_after:
            t.append("⏸ asks you", style="yellow")
        t.append("\n")
    return t


class KilnApp(App[None]):
    TITLE = "kiln"
    CSS = """
    Screen { background: $surface; }
    #home { padding: 1 2; }
    .banner { color: $accent; text-style: bold; margin-bottom: 1; }
    .question { text-style: bold; margin: 1 0 0 0; }
    .section { color: $text-muted; margin: 1 0 0 0; }
    #menu { height: auto; max-height: 16; border: round $accent; }
    #ask { margin: 0 0 0 0; border: tall $accent; }
    #recent { height: auto; max-height: 10; }
    #input-box { padding: 1 2; }
    #lineup { border: round $panel; padding: 0 1; margin: 1 0; height: auto; }
    #request { height: 1fr; min-height: 6; border: round $accent; }
    #branches { height: 1fr; border: round $accent; }
    .buttons { height: auto; margin-top: 1; }
    .buttons Button { margin-right: 2; }
    #jobhead { height: auto; padding: 0 1; border: round $panel; }
    #cards { height: 1fr; min-height: 10; }
    .card { width: 1fr; height: 100%; border: round $panel; padding: 0 1; }
    .card.running { border: round $warning; }
    .card.done { border: round $success; }
    .card.failed { border: round $error; }
    .card.paused { border: double $warning; }
    .card.sent { border: round magenta; }
    #approval { height: auto; max-height: 60%; border: double $warning; padding: 0 1; }
    #approval.hidden, #result.hidden { display: none; }
    #proposal { height: auto; max-height: 20; }
    #result { height: auto; border: round $success; padding: 0 1; }
    #result.bad { border: round $warning; }
    #log { height: 8; border: round $panel; }
    #setup { padding: 0 1; }
    #setup-wfs { width: 30; border: round $panel; }
    #setup-right { padding: 0 1; }
    #stages { height: auto; max-height: 14; }
    #checks { height: 6; border: round $panel; }
    .hint { color: $text-muted; }
    .note { margin: 0 0 1 0; height: auto; }
    #hosts { margin-bottom: 1; }
    #confirm { width: 70; height: auto; border: double $warning; padding: 1 2;
               background: $surface; }
    ModalScreen { align: center middle; }
    """

    def __init__(self, paths: RepoPaths) -> None:
        super().__init__()
        self.paths = paths
        self.sub_title = paths.root.name

    @property
    def conf(self) -> cfg.KilnConfig:
        return cfg.load(self.paths.config)

    def workflows(self) -> list[Workflow]:
        return wfmod.load_all(self.paths.root)

    def on_mount(self) -> None:
        self.push_screen(HomeScreen())
        self.clean_up_storage()

    @work(thread=True)
    def clean_up_storage(self) -> None:
        """Once a day, quietly: old transcripts and leftover job folders."""
        try:
            with Store(self.paths.db) as store:
                gcmod.maybe_collect(store, self.paths, self.conf)
        except Exception:  # noqa: S110 - housekeeping must never break the app
            pass


# -- home -------------------------------------------------------------------------


class HomeScreen(Screen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+q", "app.quit", "Quit", priority=True),
        Binding("ctrl+k", "use_checks", "Use suggested checks", priority=True),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll(id="home"):
            yield Static("▲ kiln  ·  your AI team, safely sandboxed", classes="banner")
            yield Static(id="checks-note", classes="note")
            yield Static(id="budget-note", classes="note")
            yield Label("What do you want to do?", classes="question")
            yield Input(
                placeholder="✎ Type it in your own words and press Enter "
                "(or ↓ to pick from the list)",
                id="ask",
            )
            yield Static(id="ask-status", classes="hint")
            yield OptionList(id="menu")
            yield Label("Recent jobs  (Enter to open)", classes="section")
            yield DataTable(id="recent", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        app = kiln_app(self)
        menu = self.query_one("#menu", OptionList)
        for wf in app.workflows():
            prompt = Text.assemble(
                (f"{wf.icon}  {wf.title}", "bold"), "\n     ", (wf.flow(), "dim")
            )
            menu.add_option(Option(prompt, id=f"wf:{wf.name}"))
        menu.add_option(
            Option(
                Text.assemble(
                    ("⚙  Set up agents", "bold"),
                    "\n     ",
                    ("models, internet, pauses, project checks", "dim"),
                ),
                id="setup",
            )
        )
        menu.add_option(Option(Text("✕  Quit", style="dim"), id="quit"))
        table = self.query_one("#recent", DataTable)
        table.add_columns("#", "job", "what", "state", "when")
        self.refresh_recent()
        self.refresh_checks_note()
        menu.highlighted = 0
        self.query_one("#ask", Input).focus()

    def on_key(self, event: Any) -> None:
        ask = self.query_one("#ask", Input)
        menu = self.query_one("#menu", OptionList)
        if event.key == "down" and ask.has_focus:
            menu.focus()
            event.stop()
        elif event.key == "up" and menu.has_focus and menu.highlighted in (0, None):
            ask.focus()
            event.stop()

    @on(Input.Submitted, "#ask")
    def typed(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            self.query_one("#menu", OptionList).focus()
            return
        self.query_one("#ask-status", Static).update(
            Text("Reading your request to pick the right team...", style="yellow")
        )
        self.query_one("#ask", Input).disabled = True
        self.pick_workflow(text)

    @work(thread=True, exclusive=True)
    def pick_workflow(self, text: str) -> None:
        app = kiln_app(self)
        from kiln.adapters import get_adapter
        from kiln.jobs import make_sandbox

        try:
            with Store(app.paths.db) as store:
                picked = route(text, app.workflows(), store=store, paths=app.paths,
                               conf=app.conf, adapter=get_adapter("claude",
                               sandbox=make_sandbox(app.conf)))  # fmt: skip
        except Exception as e:  # never strand the user on the home screen
            app.call_from_thread(self._picked_failed, str(e))
            return
        app.call_from_thread(self._picked, text, picked)

    def _picked(self, text: str, picked: Route) -> None:
        app = kiln_app(self)
        ask = self.query_one("#ask", Input)
        ask.disabled = False
        ask.value = ""
        self.query_one("#ask-status", Static).update("")
        app.push_screen(InputScreen(wfmod.load(picked.workflow, app.paths.root), prefill=text,
                                    picked=picked))  # fmt: skip

    def _picked_failed(self, error: str) -> None:
        self.query_one("#ask", Input).disabled = False
        self.query_one("#ask-status", Static).update(
            Text(f"Couldn't read that ({error[:120]}). Pick from the list instead.", style="red")
        )

    def on_screen_resume(self) -> None:
        self.refresh_recent()
        self.refresh_checks_note()

    def refresh_checks_note(self) -> None:
        app = kiln_app(self)
        conf = app.conf
        self.query_one("#budget-note", Static).update(
            Text(
                f"today: ${budget.spent_today():.2f} of ${conf.budget.per_day_usd:.2f} "
                f"(daily limit)  ·  each job up to ${conf.budget.per_run_usd:.2f}",
                style="dim",
            )
        )
        note = self.query_one("#checks-note", Static)
        self.suggested = [] if app.conf.checks else suggest_checks(app.paths.root)
        if app.conf.checks:
            note.update(Text("✓ checks: " + "  ·  ".join(app.conf.checks), style="dim green"))
        elif self.suggested:
            note.update(
                Text.assemble(
                    ("⚠ No checks set, so Kiln can't prove a change works. ", "bold yellow"),
                    "\n   Suggested from your project: ",
                    (" · ".join(self.suggested), "bold"),
                    (
                        "\n   Press ctrl+k to use them (change them later in Set up agents).",
                        "yellow",
                    ),
                )
            )
        else:
            note.update(
                Text(
                    "⚠ No checks set: add your test command in Set up agents.", style="bold yellow"
                )
            )
        self.refresh_bindings()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "use_checks":
            return bool(getattr(self, "suggested", []))
        return True

    def action_use_checks(self) -> None:
        app = kiln_app(self)
        if not self.suggested:
            return
        conf = app.conf
        app.paths.config.write_text(cfg.dump(conf.model_copy(update={"checks": self.suggested})))
        self.notify("Saved: " + ", ".join(self.suggested))
        self.refresh_checks_note()

    def refresh_recent(self) -> None:
        app = kiln_app(self)
        table = self.query_one("#recent", DataTable)
        table.clear()
        icons = {w.name: w.icon for w in app.workflows()}
        with Store(app.paths.db) as store:
            for j in store.jobs(limit=8):
                table.add_row(
                    str(j.id),
                    f"{icons.get(j.workflow, '•')} {j.workflow}",
                    j.title[:60],
                    Text(j.state, style=JOB_STYLE.get(j.state, "")),
                    _ago(j.created_at),
                    key=str(j.id),
                )

    @on(OptionList.OptionSelected, "#menu")
    def picked(self, event: OptionList.OptionSelected) -> None:
        app = kiln_app(self)
        oid = event.option.id or ""
        if oid == "quit":
            app.exit()
        elif oid == "setup":
            app.push_screen(SetupScreen())
        elif oid.startswith("wf:"):
            app.push_screen(InputScreen(wfmod.load(oid[3:], app.paths.root)))

    @on(DataTable.RowSelected, "#recent")
    def open_job(self, event: DataTable.RowSelected) -> None:
        if event.row_key.value:
            self.app.push_screen(JobScreen(int(event.row_key.value)))


# -- request ------------------------------------------------------------------------


class InputScreen(Screen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+s", "start", "Start", priority=True),
        Binding("escape", "app.pop_screen", "Back"),
    ]

    def __init__(self, wf: Workflow, prefill: str = "", picked: Route | None = None) -> None:
        super().__init__()
        self.wf = wf
        self.prefill = prefill
        self.picked = picked

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="input-box"):
            yield Static(Text(f"{self.wf.icon}  {self.wf.title}", style="bold"))
            if self.picked is not None:
                yield Static(
                    Text.assemble(
                        ("Kiln picked this ", "green"),
                        (f"because {self.picked.why}. ", ""),
                        ("Not right? Press esc and choose another.", "dim"),
                    ),
                    classes="note",
                )
            yield Static(Text(self.wf.description, style="dim"))
            yield Static(lineup(self.wf), id="lineup")
            dirty = uncommitted(kiln_app(self).paths.root)
            if dirty and self.wf.input.kind != "branch":
                shown = ", ".join(dirty[:3]) + (
                    f" and {len(dirty) - 3} more" if len(dirty) > 3 else ""
                )
                yield Static(
                    Text(
                        f"⚠ You have uncommitted changes ({shown}). The agents start from "
                        "your last commit and won't see them.",
                        style="yellow",
                    ),
                    classes="note",
                )
            yield Label(self.wf.input.label, classes="question")
            if self.wf.input.kind == "branch":
                yield OptionList(id="branches")
            else:
                yield TextArea(id="request", soft_wrap=True, show_line_numbers=False)
                if self.wf.input.placeholder:
                    yield Static(
                        Text(self.wf.input.placeholder, style="dim italic"), classes="hint"
                    )
            with Horizontal(classes="buttons"):
                yield Button("Start  ▶  (ctrl+s)", id="start", variant="primary")
                yield Button("Back", id="back")
        yield Footer()

    def on_mount(self) -> None:
        app = kiln_app(self)
        if self.wf.input.kind == "branch":
            branches = self.query_one("#branches", OptionList)
            base = git.default_base(app.paths.root)
            for b in git.local_branches(app.paths.root):
                if b != base:
                    branches.add_option(Option(b, id=b))
            if branches.option_count:
                branches.highlighted = 0
                wanted = self.picked.branch if self.picked else None
                for i in range(branches.option_count):
                    if branches.get_option_at_index(i).id == wanted:
                        branches.highlighted = i
            branches.focus()
        else:
            area = self.query_one("#request", TextArea)
            if self.prefill:
                area.text = self.prefill
                self.query_one("#start", Button).focus()
            else:
                area.focus()

    @on(Button.Pressed, "#back")
    def back(self) -> None:
        self.app.pop_screen()

    @on(Button.Pressed, "#start")
    def action_start(self) -> None:
        if self.wf.input.kind == "branch":
            branches = self.query_one("#branches", OptionList)
            if branches.highlighted is None:
                self.notify("Pick a branch first.", severity="warning")
                return
            text = branches.get_option_at_index(branches.highlighted).id or ""
        else:
            text = self.query_one("#request", TextArea).text.strip()
        if not text:
            self.notify("Write or paste the request first.", severity="warning")
            return
        self.app.switch_screen(RunScreen(self.wf, text))

    @on(OptionList.OptionSelected, "#branches")
    def branch_chosen(self) -> None:
        self.action_start()


# -- running a job -------------------------------------------------------------------


class StageCard(Static):
    def __init__(self, stage: Stage, index: int) -> None:
        super().__init__(classes="card")
        self.stage = stage
        self.index = index
        icons = ("  🌐" if stage.internet else "") + ("  ⏸" if stage.pause_after else "")
        self.border_title = f"{index}. {stage.title}{icons}"
        self.border_subtitle = f"{stage.model} · {stage.effort}"

    def show(self, v: StageView) -> None:
        icon, style = STATUS_ICON.get(v.status, ("?", ""))
        for cls in ("running", "done", "failed", "paused", "sent"):
            self.remove_class(cls)
        self.add_class(
            {"sent back": "sent", "stopped": "paused", "asking": "paused"}.get(v.status, v.status)
        )
        parts: list[RenderableType] = []
        head = Text.assemble((f"{icon} {v.status}", style))
        if v.status == "running" and v.started:
            head.append(f"  {int(time.time() - v.started)}s", style="dim")
        if v.runs > 1:
            head.append(f"  round {v.runs}", style="magenta")
        if v.cost:
            head.append(f"  ${v.cost:.3f}", style="dim")
        parts.append(head)
        if v.verdict:
            parts.append(
                Text.assemble(("→ ", "dim"), (v.verdict, "bold"), "  ", (v.summary[:220], ""))
            )
        if v.lines:
            parts.append(Text(""))
            room = max(3, (self.size.height or 14) - 6)
            parts.extend(
                Text(line[:160], style="dim", overflow="ellipsis", no_wrap=True)
                for line in list(v.lines)[-room:]
            )
        self.update(Group(*parts))


class RunScreen(Screen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+a", "approve", "Approve", priority=True),
        Binding("ctrl+x", "stop", "Stop", priority=True),
        Binding("d", "diff", "Diff"),
        Binding("m", "merge", "Merge"),
        Binding("p", "publish", "Open PR"),
        Binding("escape", "home", "Home"),
    ]

    def __init__(self, wf: Workflow, request: str) -> None:
        super().__init__()
        self.wf = wf
        self.request = request
        self.decisions: queue.Queue[Decision] = queue.Queue()
        self.stop_event = threading.Event()
        self.outcome: JobOutcome | None = None
        self.awaiting = False
        self.asking = False
        self.offered_hosts: list[str] = []
        self.logged = 0

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="jobhead")
        with Horizontal(id="cards"):
            for n, s in enumerate(self.wf.active, 1):
                yield StageCard(s, n)
        with Vertical(id="approval", classes="hidden"):
            yield Static(id="approval-title")
            with VerticalScroll(id="proposal"):
                yield Markdown(id="proposal-md")
            yield Vertical(id="hosts-box")
            yield Input(
                placeholder="Optional: a note for the next agents, then Enter to approve", id="note"
            )
            with Horizontal(classes="buttons"):
                yield Button("Approve  ▶  (Enter / ctrl+a)", id="approve", variant="success")
                yield Button("Stop  ■  (ctrl+x)", id="stop", variant="error")
        with Vertical(id="result", classes="hidden"):
            yield Static(id="result-text")
        yield RichLog(id="log", wrap=True, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        app = kiln_app(self)
        self.store = Store(app.paths.db)
        title = self.request.strip().splitlines()[0]
        self.job = self.store.add_job(self.wf.name, title, self.request)
        self.view = JobView(self.store, self.job.id, self.wf)
        self.run_job_in_thread()
        self.set_interval(0.3, self.tick)
        self.tick()

    def on_unmount(self) -> None:
        self.stop_event.set()
        self.decisions.put(Decision(approve=False))
        self.store.close()

    @work(thread=True, exclusive=True)
    def run_job_in_thread(self) -> None:
        app = kiln_app(self)
        try:
            with Store(app.paths.db) as store:
                outcome = run_job(
                    store,
                    app.paths,
                    app.conf,
                    self.wf,
                    self.request,
                    job=self.job,
                    decide=self.decide,
                    stop=self.stop_event,
                )
            app.call_from_thread(self.finished, outcome)
        except Exception as e:  # shown on screen instead of vanishing in a thread
            app.call_from_thread(self.crashed, e)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Only show the keys that do something right now."""
        has_branch = self.outcome is not None and self.outcome.branch is not None
        visible = {
            "approve": self.awaiting,
            "stop": self.outcome is None and not self.stop_event.is_set(),
            "diff": has_branch,
            "merge": has_branch,
            "publish": has_branch,
        }
        return visible.get(action, True)  # False hides the key from the footer

    def decide(self, job: Job, stage: Stage, result: StageResult) -> Decision:
        self.app.call_from_thread(self.ask, stage, result)
        return self.decisions.get()

    # -- drawing --

    def tick(self) -> None:
        self.view.poll()
        for card in self.query(StageCard):
            card.show(self.view.stages[card.stage.id])
        job = self.view.job
        elapsed = int(time.time() - self.view.started)
        head = Text.assemble(
            (f"{self.wf.icon} {self.wf.title}", "bold"),
            "  ",
            (job.title[:80], ""),
            "\n",
            (job.state, f"bold {JOB_STYLE.get(job.state, '')}"),
            (f"   ${self.view.cost:.2f}   {elapsed // 60}m{elapsed % 60:02d}s", "dim"),
        )
        if self.view.checks:
            for c in self.view.checks.values():
                mark = "…" if c.passed is None else ("✓" if c.passed else "✗")
                head.append(
                    f"   {mark} {c.command[:30]}",
                    style="green" if c.passed else ("red" if c.passed is False else "dim"),
                )
        if job.branch:
            head.append(f"   ⎇ {job.branch}", style="cyan")
        self.query_one("#jobhead", Static).update(head)
        log = self.query_one("#log", RichLog)
        entries = list(self.view.log)
        for clock, text, style in entries[self.logged :]:
            log.write(Text.assemble((f"{clock}  ", "dim"), (text, style)))
        self.logged = len(entries)

    def ask(self, stage: Stage, result: StageResult) -> None:
        self.awaiting = True
        self.asking = result.asking
        self.offered_hosts = list(result.blocked_hosts) if result.asking else []
        box = self.query_one("#approval")
        box.remove_class("hidden")
        title = self.query_one("#approval-title", Static)
        note = self.query_one("#note", Input)
        approve = self.query_one("#approve", Button)
        if result.asking:
            title.update(Text.assemble(
                ("❓ The ", "bold yellow"), (stage.title, "bold"),
                (" needs your input before it can go on.", "bold yellow"),
                "\n", (result.summary, "")))  # fmt: skip
            note.placeholder = "Type your answer, then Enter (it goes back to the same agent)"
            approve.label = "Send answer  ▶  (Enter)"
        else:
            title.update(Text.assemble(
                ("⏸ The ", "bold yellow"), (stage.title, "bold"),
                (" is done. Go ahead with the next agents?", "bold yellow"),
                "\n", (result.summary, "")))  # fmt: skip
            note.placeholder = "Optional: a note for the next agents, then Enter to approve"
            approve.label = "Approve  ▶  (Enter / ctrl+a)"
        hosts_box = self.query_one("#hosts-box", Vertical)
        hosts_box.remove_children()
        for n, host in enumerate(self.offered_hosts):
            hosts_box.mount(Checkbox(
                f"Allow {host} (the agent tried to reach it and was blocked); saved for this "
                "project", value=False, id=f"host-{n}"))  # fmt: skip
        self.query_one("#proposal-md", Markdown).update(result.details or "_(no details)_")
        note.focus()
        self.refresh_bindings()
        self.app.bell()
        what = "has a question" if result.asking else "is done"
        notify.desktop(f"Kiln: {self.wf.title} is waiting for you",
                       f"The {stage.title} {what}: {result.summary}", urgent=True)  # fmt: skip

    def answer(self, approve: bool) -> None:
        if not self.awaiting:
            return
        note = self.query_one("#note", Input).value
        allow = [h for n, h in enumerate(self.offered_hosts)
                 if self.query_one(f"#host-{n}", Checkbox).value]  # fmt: skip
        if approve and getattr(self, "asking", False) and not note.strip() and not allow:
            self.notify("Type an answer (or tick a website to allow), or press Stop.",
                        severity="warning")  # fmt: skip
            return
        self.awaiting = False
        self.query_one("#approval").add_class("hidden")
        self.query_one("#note", Input).value = ""
        self.decisions.put(Decision(approve=approve, note=note, allow_hosts=allow))
        self.refresh_bindings()

    @on(Input.Submitted, "#note")
    @on(Button.Pressed, "#approve")
    def action_approve(self) -> None:
        self.answer(True)

    @on(Button.Pressed, "#stop")
    def action_stop(self) -> None:
        if self.awaiting:
            self.answer(False)
        elif self.outcome is None and not self.stop_event.is_set():
            self.stop_event.set()
            self.notify("Stopping after the current agent finishes.", severity="warning")

    def finished(self, outcome: JobOutcome) -> None:
        self.outcome = outcome
        self.refresh_bindings()
        self.tick()
        job = outcome.job
        lines = Text()
        icon = {"done": "✓", "stopped": "■", "failed": "✗"}.get(job.state, "•")
        lines.append(f"{icon} {job.state.upper()}  ", style=f"bold {JOB_STYLE.get(job.state, '')}")
        lines.append(job.summary + "\n")
        lines.append(f"${outcome.cost_usd:.2f} spent", style="dim")
        if outcome.branch:
            lines.append(f"   ⎇ {outcome.branch}", style="cyan")
            lines.append(
                f"   {len(outcome.files)} file(s): {', '.join(outcome.files[:6])}", style="dim"
            )
            lines.append(
                "\n[d] see the change   [m] merge it   [p] push + open a draft PR   [esc] home",
                style="bold",
            )
        else:
            lines.append("\n[esc] home", style="bold")
        box = self.query_one("#result")
        box.remove_class("hidden")
        box.set_class(job.state != "done", "bad")
        self.query_one("#result-text", Static).update(lines)
        self.app.bell()
        notify.desktop(f"Kiln: {self.wf.title} {job.state}", job.summary)

    def crashed(self, error: Exception) -> None:
        self.query_one("#result").remove_class("hidden")
        self.query_one("#result-text", Static).update(
            Text(f"✗ Kiln hit an error: {type(error).__name__}: {error}", style="bold red")
        )

    def action_diff(self) -> None:
        if self.outcome and self.outcome.branch and self.outcome.job.base:
            self.app.push_screen(DiffScreen(self.outcome.job.base, self.outcome.branch))

    def action_merge(self) -> None:
        if self.outcome and self.outcome.branch:
            merge_flow(self.app, self.outcome.job, self.outcome.branch)

    def action_publish(self) -> None:
        if self.outcome and self.outcome.branch:
            publish_flow(self.app, self.store.job(self.outcome.job.id))

    def action_home(self) -> None:
        if self.outcome is None and not self.stop_event.is_set():
            self.notify(
                "The job is still running. Press ctrl+x to stop it first.", severity="warning"
            )
            return
        self.app.pop_screen()


# -- results, diff, merge -------------------------------------------------------------


def merge_flow(app: Any, job: Job, branch: str) -> None:
    root = app.paths.root
    target = git.current_branch(root)

    def done(yes: bool | None) -> None:
        if not yes:
            return
        try:
            sha = git.squash_merge(root, branch, f"{job.title}\n\nKiln job {job.id} ({branch})")
        except git.GitError as e:
            app.notify(str(e), severity="error", timeout=8)
            return
        app.notify(f"Merged into {target} as {sha[:8]}.", severity="information", timeout=8)

    app.push_screen(
        ConfirmScreen(
            f"Merge {branch} into your current branch, {target}?\n\n"
            "It's squashed into one commit in your checkout. Nothing is pushed."
        ),
        done,
    )


def publish_flow(app: Any, job: Job) -> None:
    """Push the job's branch and open a draft PR as the bot (asks first if needed)."""
    if github.load() is None:
        app.notify("Connect GitHub first: Set up agents, then press g.", severity="warning",
                   timeout=8)  # fmt: skip
        return
    if not job.branch:
        app.notify("This job has no branch to publish.", severity="warning")
        return

    def go(yes: bool | None = True) -> None:
        if yes:
            app.notify("Pushing and opening a draft PR...")
            _publish_in_thread(app, job)

    if publish.unpushed_base(app.paths, job):
        app.push_screen(
            ConfirmScreen(
                "This job started from commits that aren't on GitHub yet.\n"
                "They'll be included in the PR too. Open it anyway?"
            ),
            go,
        )
    else:
        go()


def _publish_in_thread(app: Any, job: Job) -> None:
    def work() -> None:
        try:
            with Store(app.paths.db) as store:
                url = publish.publish(store, app.paths, job)
        except github.GitHubError as e:
            app.call_from_thread(app.notify, str(e), severity="error", timeout=12)
            return
        app.call_from_thread(app.notify, f"Draft PR ready: {url}", timeout=15)
        import webbrowser

        webbrowser.open(url)

    threading.Thread(target=work, name="kiln-publish", daemon=True).start()


class ConnectScreen(ModalScreen[None]):
    """Create the GitHub bot (GitHub's app-manifest flow) in a few clicks."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "close", "Close")]

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm"):
            yield Static(Text("Connect Kiln to GitHub", style="bold"))
            yield Static(
                Text(
                    "Kiln will open GitHub with a bot app already filled in. It may only\n"
                    "push its own branches and open pull requests, in the repositories\n"
                    "you choose.\n\n"
                    "1. Check the name below, then press Open GitHub\n"
                    "2. On GitHub, click Create GitHub App\n"
                    "3. Pick your repositories, then click Install",
                    style="",
                )
            )
            yield Label("Bot name (must be unique on GitHub)", classes="question")
            yield Input(value=github.DEFAULT_NAME, id="bot-name")
            yield Static(id="connect-status")
            with Horizontal(classes="buttons"):
                yield Button("Open GitHub", id="open", variant="primary")
                yield Button("Close", id="close")

    @on(Button.Pressed, "#close")
    def action_close(self) -> None:
        conn = getattr(self, "conn", None)
        if conn is not None:
            conn.close()
        self.dismiss(None)

    @on(Button.Pressed, "#open")
    def open_github(self) -> None:
        import webbrowser

        name = self.query_one("#bot-name", Input).value.strip() or github.DEFAULT_NAME
        self.conn = github.Connection(name)
        url = self.conn.start()
        webbrowser.open(url)
        self.query_one("#connect-status", Static).update(
            Text(f"Waiting for GitHub... (if no browser opened, visit {url})", style="yellow")
        )
        self.query_one("#open", Button).disabled = True
        self.wait_for_github()

    @work(thread=True, exclusive=True)
    def wait_for_github(self) -> None:
        try:
            creds = self.conn.wait()
        except github.GitHubError as e:
            self.app.call_from_thread(self._show, f"✗ {e}", "bold red")
            return
        self.app.call_from_thread(
            self._show,
            f"✓ Created {creds.slug}. Now choose the repositories in your browser and click "
            "Install. Then you're done.",
            "bold green",
        )

    def _show(self, msg: str, style: str) -> None:
        self.query_one("#connect-status", Static).update(Text(msg, style=style))
        self.query_one("#open", Button).disabled = False


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("y", "yes", "Yes"),
        Binding("n,escape", "no", "No"),
    ]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm"):
            yield Static(Text(self.question, style="bold"))
            with Horizontal(classes="buttons"):
                yield Button("Yes (y)", id="yes", variant="primary")
                yield Button("No (n)", id="no")

    @on(Button.Pressed, "#yes")
    def action_yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def action_no(self) -> None:
        self.dismiss(False)


class DiffScreen(Screen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape,q", "app.pop_screen", "Back")]

    def __init__(self, base: str, branch: str) -> None:
        super().__init__()
        self.base, self.branch = base, branch

    def compose(self) -> ComposeResult:
        yield Header()
        app = kiln_app(self)
        diff = git.git(app.paths.root, "diff", "--no-color", f"{self.base}..{self.branch}")
        with VerticalScroll():
            yield Static(Syntax(diff or "(no changes)", "diff", theme="ansi_dark", word_wrap=True))
        yield Footer()


class JobScreen(Screen[None]):
    """A finished (or running) job: what each agent concluded, and its change."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("d", "diff", "Diff"),
        Binding("m", "merge", "Merge"),
        Binding("p", "publish", "Open PR"),
        Binding("escape", "app.pop_screen", "Back"),
    ]

    def __init__(self, job_id: int) -> None:
        super().__init__()
        self.job_id = job_id

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll(id="home"):
            yield Markdown(id="job-md")
        yield Footer()

    def on_mount(self) -> None:
        app = kiln_app(self)
        with Store(app.paths.db) as store:
            self.job = store.job(self.job_id)
            results = [
                e for e in store.events(kind="stage.result") if e.data.get("job_id") == self.job_id
            ]
            cost = sum(
                float(e.data.get("cost_usd") or 0)
                for e in store.events(kind="agent.finish")
                if e.data.get("job_id") == self.job_id
            )
        j = self.job
        md = [
            f"# {j.title}",
            f"**{j.workflow}** · **{j.state}** · ${cost:.2f} · {_ago(j.created_at)}",
            f"> {j.summary}" if j.summary else "",
        ]
        if j.branch:
            md.append(f"Branch: `{j.branch}`. Press **d** to see the change, **m** to merge it.")
        md.append("## The request\n" + j.input)
        for e in results:
            d = e.data
            md.append(
                f"## {d.get('title')} → {d.get('verdict') or 'failed'}"
                + (f" (round {d['round'] + 1})" if d.get("round") else "")
            )
            md.append(d.get("summary") or d.get("error") or "")
            if d.get("details"):
                md.append(d["details"])
        self.query_one("#job-md", Markdown).update("\n\n".join(md))

    def action_diff(self) -> None:
        if self.job.branch and self.job.base:
            self.app.push_screen(DiffScreen(self.job.base, self.job.branch))

    def action_merge(self) -> None:
        if self.job.branch:
            merge_flow(self.app, self.job, self.job.branch)

    def action_publish(self) -> None:
        publish_flow(self.app, self.job)


# -- set up agents --------------------------------------------------------------------


class SetupScreen(Screen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("space", "flip('enabled')", "On/off"),
        Binding("m", "cycle_model", "Model"),
        Binding("e", "cycle_effort", "Effort"),
        Binding("i", "flip('internet')", "Internet"),
        Binding("p", "flip('pause_after')", "Asks you"),
        Binding("ctrl+s", "save", "Save", priority=True),
        Binding("r", "reset", "Reset"),
        Binding("g", "connect_github", "Connect GitHub"),
        Binding("escape", "app.pop_screen", "Back"),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="setup"):
            yield OptionList(id="setup-wfs")
            with Vertical(id="setup-right"):
                yield Static(id="github-status", classes="note")
                yield Static(id="setup-title")
                yield DataTable(id="stages", cursor_type="row", zebra_stripes=True)
                yield Static(
                    Text(
                        "space on/off · m model · e effort · i internet · p asks you · "
                        "ctrl+s save · r reset to Kiln's default",
                        style="dim",
                    ),
                    classes="hint",
                )
                yield Label(
                    "Project checks: commands that prove a change works, one per line",
                    classes="question",
                )
                yield TextArea(id="checks", show_line_numbers=False)
                yield Label(
                    "Websites agents and checks may reach (besides Anthropic), comma separated",
                    classes="question",
                )
                yield Input(id="hosts", placeholder="e.g. api.open-meteo.com, *.example.com")
                yield Static(
                    Text(
                        "e.g. npm test   ·   uv run pytest   ·   cargo test. Saved with ctrl+s.",
                        style="dim",
                    ),
                    classes="hint",
                )
        yield Footer()

    def on_mount(self) -> None:
        app = kiln_app(self)
        self.wfs = {w.name: w for w in app.workflows()}
        menu = self.query_one("#setup-wfs", OptionList)
        for w in self.wfs.values():
            menu.add_option(Option(f"{w.icon} {w.title}", id=w.name))
        table = self.query_one("#stages", DataTable)
        table.add_columns("on", "agent", "model", "effort", "can", "internet", "asks you")
        conf = app.conf
        self.query_one("#checks", TextArea).text = "\n".join(
            conf.checks or suggest_checks(app.paths.root)
        )
        extra = [h for h in conf.sandbox.allow_hosts if h != "api.anthropic.com"]
        self.query_one("#hosts", Input).value = ", ".join(extra)
        self.show_github()
        self.current = next(iter(self.wfs))
        menu.highlighted = 0
        self.draw()

    @on(OptionList.OptionHighlighted, "#setup-wfs")
    def switch(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id:
            self.current = event.option.id
            self.draw()

    def draw(self) -> None:
        wf = self.wfs[self.current]
        self.query_one("#setup-title", Static).update(
            Text.assemble((f"{wf.icon} {wf.title}", "bold"), "   ", (wf.flow(), "dim"))
        )
        table = self.query_one("#stages", DataTable)
        row = table.cursor_row
        table.clear()
        for s in wf.stages:
            can = {"read": "reads", "run": "reads + runs", "write": "writes code"}[s.access]
            table.add_row(
                "✓" if s.enabled else "·",
                s.title,
                s.model,
                s.effort,
                can,
                Text("🌐 yes", style="blue") if s.internet else Text("no", style="dim"),
                Text("⏸ yes", style="yellow") if s.pause_after else Text("no", style="dim"),
                key=s.id,
            )
        if row is not None and row < len(wf.stages):
            table.move_cursor(row=row)

    def _stage(self) -> Stage | None:
        table = self.query_one("#stages", DataTable)
        wf = self.wfs[self.current]
        if table.cursor_row is None or table.cursor_row >= len(wf.stages):
            return None
        return wf.stages[table.cursor_row]

    def action_flip(self, attr: str) -> None:
        s = self._stage()
        if s is None:
            return
        setattr(s, attr, not getattr(s, attr))
        if attr == "internet" and s.internet and s.access == "write":
            self.notify(
                "This agent writes code AND reads the web: a web page could trick it "
                "into adding something harmful. Only keep this if you need it.",
                severity="warning",
                timeout=10,
            )
        self.draw()

    def action_cycle_model(self) -> None:
        s = self._stage()
        if s is not None:
            s.model = (
                MODELS[(MODELS.index(s.model) + 1) % len(MODELS)]
                if s.model in MODELS
                else MODELS[0]
            )
            self.draw()

    def action_cycle_effort(self) -> None:
        s = self._stage()
        if s is not None:
            s.effort = EFFORTS[(EFFORTS.index(s.effort) + 1) % len(EFFORTS)]  # type: ignore[assignment]
            self.draw()

    def action_save(self) -> None:
        app = kiln_app(self)
        try:
            for wf in self.wfs.values():
                wfmod.Workflow.model_validate(wf.model_dump())
            for wf in self.wfs.values():
                if wf != wfmod.load(wf.name):  # only save what differs from Kiln's default
                    wfmod.save_project(wf, app.paths.root)
            checks = [
                c.strip()
                for c in self.query_one("#checks", TextArea).text.splitlines()
                if c.strip()
            ]
            hosts = ["api.anthropic.com"] + [
                h.strip()
                for h in self.query_one("#hosts", Input).value.split(",")
                if h.strip() and h.strip() != "api.anthropic.com"
            ]
            conf = app.conf
            new = conf.model_copy(
                update={
                    "checks": checks,
                    "sandbox": cfg.SandboxConfig.model_validate(
                        {**conf.sandbox.model_dump(), "allow_hosts": hosts}
                    ),
                }
            )
            if new != conf:
                app.paths.config.write_text(cfg.dump(new))
        except (ValueError, cfg.ConfigError) as e:
            self.notify(f"Not saved: {e}", severity="error", timeout=10)
            return
        self.notify("Saved for this project.", severity="information")

    def on_screen_resume(self) -> None:
        self.show_github()

    def show_github(self) -> None:
        creds = github.load()
        self.query_one("#github-status", Static).update(
            Text(f"✓ GitHub bot: {creds.slug} (finished jobs: press p to open a draft PR)",
                 style="green") if creds else
            Text("GitHub not connected: press g to create the bot (about 3 clicks)",
                 style="yellow"))  # fmt: skip

    def action_connect_github(self) -> None:
        self.app.push_screen(ConnectScreen(), lambda _: self.show_github())

    def action_reset(self) -> None:
        app = kiln_app(self)
        wfmod.reset_project(self.current, app.paths.root)
        self.wfs[self.current] = wfmod.load(self.current)
        self.draw()
        self.notify(f"{self.wfs[self.current].title}: back to Kiln's default.")


def run_tui(repo: Path) -> None:
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    KilnApp(paths).run()
