"""``kiln`` command line."""

from __future__ import annotations

import json
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Annotated

import typer

from kiln import __version__, git
from kiln import config as cfg
from kiln.adapters import AgentAdapter, AgentRequest, get_adapter
from kiln.blobs import BlobStore
from kiln.paths import RepoPaths
from kiln.pipeline import Agents, GoOutcome, go
from kiln.runner import RunError, run_task
from kiln.sandbox import Sandbox
from kiln.state import InvalidTransition, Size, StaleState, Store, TaskState, UnknownTask
from kiln.watch import Watcher

app = typer.Typer(
    add_completion=False,
    help="Kiln: your AI team, safely sandboxed. Run `kiln` with no arguments for the app.",
)
task_app = typer.Typer(no_args_is_help=True, help="Add, list and move tasks.")
app.add_typer(task_app, name="task", hidden=True)
github_app = typer.Typer(no_args_is_help=True, help="The GitHub bot that opens draft PRs.")
app.add_typer(github_app, name="github")

RepoOpt = Annotated[Path, typer.Option("--repo", "-C", help="Project folder (default: here).")]

READ_ONLY_TOOLS = ("Read", "Grep", "Glob")


def _paths(repo: Path) -> RepoPaths:
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    return paths


def _store(repo: Path) -> Store:
    return Store(_paths(repo).db)


def make_sandbox(conf: cfg.KilnConfig, repo: Path | None = None) -> Sandbox:
    from kiln.jobs import make_sandbox as _make

    return _make(conf, repo=repo)


def make_agent(conf: cfg.KilnConfig, role: str, sandbox: Sandbox) -> AgentAdapter:
    agent = conf.roles[role].agent
    try:
        return get_adapter(agent, sandbox=sandbox)
    except NotImplementedError:
        typer.secho(
            f"note: {role} uses {agent}, which isn't supported yet; using claude",
            fg=typer.colors.YELLOW,
            err=True,
        )
        return get_adapter("claude", sandbox=sandbox)


def _fail(msg: str) -> typer.Exit:
    typer.secho(msg, fg=typer.colors.RED, err=True)
    return typer.Exit(1)


@app.callback(invoke_without_command=True)
def main(ctx: typer.Context, repo: RepoOpt = Path(".")) -> None:
    """Open the Kiln app (fix a bug, build a feature, ...) when run with no command."""
    if ctx.invoked_subcommand is not None:
        return
    from kiln.project import child_projects

    paths = RepoPaths.for_repo(repo)
    if not (paths.root / ".git").exists() and not _is_git(paths.root):
        children = child_projects(paths.root)
        if not children:
            raise _fail(
                f"{paths.root} isn't a git project.\n"
                "Run kiln inside your project folder (if it's new: git init, then commit once)."
            )
        typer.echo(f"{paths.root.name} holds {len(children)} projects:")
        for n, child in enumerate(children, 1):
            typer.echo(f"  {n}. {child.name}")
        pick = typer.prompt("Which one?", type=int, default=1)
        if not 1 <= pick <= len(children):
            raise _fail("no such project")
        repo = children[pick - 1]
        paths = RepoPaths.for_repo(repo)
    try:
        git.head(paths.root)
    except git.GitError:
        raise _fail(f"{paths.root} has no commits yet; commit once, then run kiln.") from None
    try:
        cfg.load(paths.config)
    except cfg.ConfigError as e:
        raise _fail(str(e)) from None
    try:
        from kiln.tui.app import run_tui
    except ModuleNotFoundError as e:
        source = Path(__file__).resolve().parents[2]
        raise _fail(
            f"Kiln is missing a library it needs ({e.name}), usually because Kiln was updated "
            f"after it was installed. Reinstall it with:\n\n"
            f"    uv tool install --editable --reinstall {source}\n"
        ) from None
    run_tui(repo)


def _is_git(path: Path) -> bool:
    try:
        git.git(path, "rev-parse", "--git-dir")
    except git.GitError:
        return False
    return True


@app.command("list")
def list_cmd(repo: RepoOpt = Path(".")) -> None:
    """Recent jobs and tasks."""
    with _store(repo) as store:
        jobs = store.jobs(limit=15)
        tasks = [t for t in store.tasks() if t.state not in (TaskState.MERGED, TaskState.CANCELLED)]
    if not jobs and not tasks:
        typer.echo("nothing yet: run `kiln` to start")
    for j in jobs:
        typer.echo(
            f"job #{j.id:<4} {j.workflow:<9} {j.state:<8} {j.title[:70]}"
            + (f"  ⎇ {j.branch}" if j.branch else "")
        )
    for t in tasks:
        typer.echo(f"task #{t.id:<3} {t.size:<9} {t.state.value:<8} {t.title[:70]}")


@app.command()
def version() -> None:
    """Print the Kiln version."""
    typer.echo(__version__)


@app.command()
def init(repo: RepoOpt = Path(".")) -> None:
    """Write a default kiln.yaml and create this project's state folder."""
    paths = _paths(repo)
    if paths.config.exists():
        cfg.load(paths.config)  # validate what's there
        typer.echo(f"kiln.yaml already exists and is valid: {paths.config}")
    else:
        paths.config.write_text(cfg.dump(cfg.KilnConfig()))
        typer.echo(f"wrote {paths.config} (autonomy L1: Kiln prepares PRs, you merge)")
    with Store(paths.db) as store:
        store.record("project.init", actor="human", data={"root": str(paths.root)})
    typer.echo(f"state: {paths.state_dir}")


@app.command()
def doctor(repo: RepoOpt = Path(".")) -> None:
    """Check the tools Kiln needs and validate kiln.yaml."""
    ok = True

    def line(good: bool, name: str, detail: str) -> None:
        nonlocal ok
        ok = ok and good
        mark = (
            typer.style("ok  ", fg=typer.colors.GREEN)
            if good
            else typer.style("MISS", fg=typer.colors.RED)
        )
        typer.echo(f"{mark} {name:<10} {detail}")

    for tool in ("git", "gh"):
        path = shutil.which(tool)
        line(path is not None, tool, path or "not on PATH")
    good, detail = get_adapter("claude").available()
    line(good, "claude", detail)

    paths = RepoPaths.for_repo(repo)
    try:
        conf = cfg.load(paths.config)
        line(True, "kiln.yaml", f"autonomy {conf.autonomy.value}, host {conf.host}")
    except cfg.ConfigError as e:
        line(False, "kiln.yaml", str(e))
        conf = cfg.KilnConfig()
    sandbox = make_sandbox(conf, paths.root)
    good, detail = sandbox.available()
    if sandbox.name == "none":
        line(False, "sandbox", "sandbox.kind is none: agents run on your host (unsafe)")
    else:
        line(good, "sandbox", f"{sandbox.name}: {detail}")
        hosts = ", ".join(conf.sandbox.allow_hosts)
        typer.echo(f"     network    only via proxy to: {hosts}")
    typer.echo(f"     state      {paths.state_dir}")
    if not ok:
        raise typer.Exit(1)


@task_app.command("add")
def task_add(
    title: str,
    body: Annotated[str, typer.Option(help="Details and acceptance criteria.")] = "",
    size: Annotated[Size, typer.Option(help="trivial | small | feature")] = Size.SMALL,
    key: Annotated[str | None, typer.Option(help="Idempotency key, e.g. gh:issue:12.")] = None,
    repo: RepoOpt = Path("."),
) -> None:
    """Add a task."""
    with _store(repo) as store:
        task = store.add_task(title, body=body, size=size, key=key)
    typer.echo(f"#{task.id} {task.state} {task.size} {task.title}")


@task_app.command("list")
def task_list(
    all_: Annotated[bool, typer.Option("--all", help="Include merged and cancelled.")] = False,
    repo: RepoOpt = Path("."),
) -> None:
    """List tasks."""
    with _store(repo) as store:
        tasks = store.tasks()
    shown = [t for t in tasks if all_ or t.state not in (TaskState.MERGED, TaskState.CANCELLED)]
    if not shown:
        typer.echo("no tasks")
        return
    for t in shown:
        parked = f" (from {t.parked_from})" if t.parked_from else ""
        typer.echo(f"#{t.id:<4} {t.state.value:<18} {t.size.value:<8} {t.title}{parked}")


@task_app.command("move")
def task_move(
    task_id: int,
    to: TaskState,
    reason: Annotated[str | None, typer.Option(help="Required when parking a task.")] = None,
    repo: RepoOpt = Path("."),
) -> None:
    """Move a task by hand. The state machine still decides what's legal."""
    with _store(repo) as store:
        try:
            task = store.transition(task_id, to, actor="human", reason=reason)
        except UnknownTask:
            raise _fail(f"no task #{task_id}") from None
        except (InvalidTransition, StaleState) as e:
            raise _fail(f"can't move #{task_id}: {e}") from None
    typer.echo(f"#{task.id} -> {task.state}")


@app.command()
def log(
    task_id: Annotated[int | None, typer.Argument(help="Only this task's events.")] = None,
    limit: Annotated[int, typer.Option(help="Show the last N events.")] = 50,
    as_json: Annotated[bool, typer.Option("--json", help="One JSON object per line.")] = False,
    repo: RepoOpt = Path("."),
) -> None:
    """Show the event log."""
    with _store(repo) as store:
        events = store.events(task_id=task_id, limit=limit)
    for e in events:
        if as_json:
            typer.echo(json.dumps(e.__dict__, sort_keys=True))
        else:
            task = f"#{e.task_id}" if e.task_id is not None else "-"
            typer.echo(f"{e.ts}  {task:<5} {e.actor:<10} {e.kind:<16} {json.dumps(e.data)}")


@app.command()
def storage(repo: RepoOpt = Path(".")) -> None:
    """Show how much disk this project's state uses."""
    paths = _paths(repo)
    db = sum(p.stat().st_size for p in paths.state_dir.glob("state.db*"))
    blobs = BlobStore(paths.blobs).size_bytes()
    conf = cfg.load(paths.config)
    typer.echo(f"event log    {db / 1e6:8.2f} MB  {paths.db}")
    typer.echo(f"transcripts  {blobs / 1e6:8.2f} MB  {paths.blobs}")
    typer.echo(f"limit        {conf.storage.max_gb * 1000:8.0f} MB  (storage.max_gb)")


@app.command()
def ask(
    question: str,
    role: Annotated[str, typer.Option(help="Role from kiln.yaml whose model to use.")] = "planner",
    budget: Annotated[float, typer.Option(help="Dollar cap for this call.")] = 0.50,
    repo: RepoOpt = Path("."),
) -> None:
    """Ask an agent a read-only question about the repo (smoke test for the adapter).

    The agent gets Read, Grep and Glob only. Anything else is denied.
    """
    paths = _paths(repo)
    conf = cfg.load(paths.config)
    if role not in conf.roles:
        raise _fail(f"no role {role!r} in kiln.yaml")
    rc = conf.roles[role]
    budget = min(budget, conf.budget.per_task_usd)
    adapter = get_adapter(rc.agent, sandbox=make_sandbox(conf, paths.root))
    req = AgentRequest(
        prompt=question,
        cwd=paths.root,
        model=rc.model,
        effort=rc.effort,
        budget_usd=budget,
        timeout_s=600,
        tools=READ_ONLY_TOOLS,
        allowed_tools=READ_ONLY_TOOLS,
        disallowed_tools=("Bash", "Edit", "Write", "WebFetch", "WebSearch"),
    )
    with Store(paths.db) as store:
        store.record(
            "agent.start",
            actor=f"{rc.agent}:{role}",
            data={"model": rc.model, "effort": rc.effort, "budget_usd": budget, "mode": "ask"},
        )
        result = adapter.run(req)
        digest = None
        if result.transcript is not None and result.transcript.exists():
            digest = BlobStore(paths.blobs).put_file(result.transcript)
            result.transcript.unlink()
        store.record(
            "agent.finish",
            actor=f"{rc.agent}:{role}",
            data={
                "ok": result.ok,
                "error": result.error,
                "cost_usd": round(result.cost_usd, 4),
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "duration_s": round(result.duration_s, 1),
                "tool_calls": result.tool_calls,
                "num_turns": result.num_turns,
                "permission_denials": result.permission_denials,
                "inherited": result.inherited,
                "sandbox": result.sandbox,
                "network_allowed": result.network_allowed,
                "network_denied": result.network_denied,
                "transcript": digest,
            },
        )
    if not result.ok:
        raise _fail(f"agent failed: {result.error}")
    typer.echo(result.text)
    short = digest[:12] if digest else "none"
    typer.secho(
        f"\n${result.cost_usd:.3f} · {result.duration_s:.0f}s · transcript {short}",
        fg=typer.colors.BRIGHT_BLACK,
        err=True,
    )


@app.command(hidden=True)
def run(
    task_id: int,
    budget: Annotated[
        float | None, typer.Option(help="Dollar cap for the coder (default: budget.per_task_usd).")
    ] = None,
    repo: RepoOpt = Path("."),
) -> None:
    """Have the coder do a task in the sandbox, then commit and check it on a branch.

    Phase 0: trivial and small tasks; the result is a local branch kiln/task-N for
    you to review and merge.
    """
    paths = _paths(repo)
    conf = cfg.load(paths.config)
    sandbox = make_sandbox(conf, paths.root)
    adapter = make_agent(conf, "coder", sandbox)
    reviewer = make_agent(conf, "reviewer", sandbox)
    with Store(paths.db) as store:
        try:
            typer.echo(f"task #{task_id}: coder working in the {sandbox.name} sandbox...")
            out = run_task(
                store, paths, conf, task_id, adapter, sandbox, reviewer=reviewer, budget_usd=budget
            )
        except UnknownTask:
            raise _fail(f"no task #{task_id}") from None
        except RunError as e:
            raise _fail(str(e)) from None

    a = out.agent
    if a is not None:
        typer.echo(f"coder: {'ok' if a.ok else 'failed'} · ${a.cost_usd:.3f} · {a.duration_s:.0f}s")
    if out.files:
        typer.echo(f"changed {len(out.files)} file(s): {', '.join(out.files[:10])}")
    for c in out.checks:
        mark = "pass" if c.passed else "FAIL"
        typer.echo(f"check {mark}: {c.command}")
        if not c.passed:
            typer.echo(c.output_tail[-1500:])
    if out.review is not None:
        typer.echo(
            f"review: {'approved' if out.review.approved else 'changes requested'}"
            f" · {out.review.summary[:200]}"
        )
    if out.fix_rounds:
        typer.echo(f"fix rounds: {out.fix_rounds}")
    color = typer.colors.GREEN if out.task.state == TaskState.MERGE_READY else typer.colors.YELLOW
    typer.secho(
        f"#{out.task.id} -> {out.task.state}" + (f": {out.reason}" if out.reason else ""), fg=color
    )
    if out.commit and out.branch and out.base:
        typer.echo(f"\nReview:  git -C {paths.root} diff {out.base[:12]}..{out.branch}")
        typer.echo(f"Merge:   git -C {paths.root} merge --squash {out.branch}")
    if out.task.state not in (TaskState.MERGE_READY, TaskState.NEEDS_HUMAN):
        raise typer.Exit(1)


@app.command("go", hidden=True)
def go_cmd(
    goal: str,
    plain: Annotated[
        bool, typer.Option("--plain", help="Print lines instead of the live view.")
    ] = False,
    repo: RepoOpt = Path("."),
) -> None:
    """Plan a goal and work through it: planner, then coder, checks and reviewer per task.

    Every hand-off is automatic. Results are local branches for you to review and merge.
    """
    from rich.console import Console
    from rich.live import Live

    paths = _paths(repo)
    conf = cfg.load(paths.config)
    sandbox = make_sandbox(conf, paths.root)
    ok, why = sandbox.available()
    if not ok:
        raise _fail(f"sandbox unavailable: {why} (see `kiln doctor`)")
    agents = Agents(
        planner=make_agent(conf, "planner", sandbox),
        coder=make_agent(conf, "coder", sandbox),
        reviewer=make_agent(conf, "reviewer", sandbox) if "review" in conf.gates else None,
    )
    with Store(paths.db) as store:
        goal_row = store.add_goal(goal)

    stop = threading.Event()
    result: list[GoOutcome] = []
    errors: list[BaseException] = []

    def work() -> None:
        try:
            with Store(paths.db) as store:
                result.append(
                    go(store, paths, conf, goal, agents, sandbox, stop=stop, goal=goal_row)
                )
        except BaseException as e:  # surfaced in the main thread
            errors.append(e)

    worker = threading.Thread(target=work, name="kiln-go", daemon=True)
    worker.start()
    live = not plain and sys.stdout.isatty()
    try:
        with Store(paths.db) as view_store:
            watcher = Watcher(view_store, goal_row.id)
            if live:
                with Live(
                    watcher.render(), refresh_per_second=4, screen=False, console=Console()
                ) as view:
                    while worker.is_alive():
                        watcher.poll()
                        view.update(watcher.render())
                        worker.join(0.25)
                    watcher.poll()
                    view.update(watcher.render())
            else:
                while worker.is_alive():
                    worker.join(1.0)
                    for line in _drain(watcher):
                        typer.echo(line)
                for line in _drain(watcher):
                    typer.echo(line)
    except KeyboardInterrupt:
        stop.set()
        typer.secho(
            "\nstopping after the current step... (Ctrl-C again to quit now)",
            fg=typer.colors.YELLOW,
        )
        try:
            while worker.is_alive():
                worker.join(0.5)
        except KeyboardInterrupt:
            raise typer.Exit(130) from None
    if errors:
        raise errors[0]
    _print_go_summary(paths, result[0])


def _drain(watcher: Watcher) -> list[str]:
    watcher.poll()
    return [t.plain for t in watcher.take_lines()]


def _print_go_summary(paths: RepoPaths, out: GoOutcome) -> None:
    with Store(paths.db) as store:
        tasks = store.tasks(goal_id=out.goal.id)
    typer.echo("")
    typer.secho(f"goal #{out.goal.id}: {out.goal.summary}", bold=True)
    for t in tasks:
        color = {TaskState.MERGE_READY: typer.colors.GREEN}.get(t.state, typer.colors.YELLOW)
        typer.secho(f"  #{t.id:<4} {t.state.value:<18} {t.title}", fg=color)
    if out.top_branch:
        typer.echo(f"\nReview:  git -C {paths.root} log --oneline main..{out.top_branch}")
        typer.echo(f"Merge:   git -C {paths.root} merge --squash {out.top_branch}")
        typer.echo("         (the top branch contains every ready task below it)")
    needs = [t for t in tasks if t.state not in (TaskState.MERGE_READY, TaskState.MERGED)]
    if needs:
        typer.echo(f"\n{len(needs)} task(s) need you; see `kiln log <id>` for the reason.")


@app.command(hidden=True)
def watch(
    goal_id: Annotated[int | None, typer.Argument(help="Goal to watch (default: latest).")] = None,
    repo: RepoOpt = Path("."),
) -> None:
    """Live view of the team: board, agents at work, and hand-offs. Ctrl-C to exit."""
    from rich.live import Live

    paths = _paths(repo)
    with Store(paths.db) as store:
        watcher = Watcher(store, goal_id)
        watcher.poll()
        try:
            with Live(watcher.render(), refresh_per_second=4, screen=True) as view:
                while True:
                    time.sleep(0.25)
                    watcher.poll()
                    view.update(watcher.render())
        except KeyboardInterrupt:
            pass


@github_app.command("connect")
def github_connect(
    name: Annotated[str, typer.Option(help="The bot's name (unique on GitHub).")] = "kiln-dev-bot",
) -> None:
    """Create the GitHub bot: opens GitHub with everything filled in."""
    import webbrowser

    from kiln import github

    conn = github.Connection(name)
    url = conn.start()
    typer.echo(f"Opening {url} ... (open it yourself if no browser appears)")
    typer.echo("On GitHub: click Create GitHub App, then pick your repositories and Install.")
    webbrowser.open(url)
    try:
        creds = conn.wait()
    except github.GitHubError as e:
        raise _fail(str(e)) from None
    typer.echo(f"Created {creds.slug}. Finish by installing it: {creds.install_url()}")


@github_app.command("status")
def github_status() -> None:
    """Show whether the GitHub bot is connected."""
    from kiln import github

    creds = github.load()
    if creds is None:
        typer.echo("not connected: run `kiln github connect`, or press g in Set up agents")
        return
    typer.echo(f"bot: {creds.slug} (app {creds.app_id})  {creds.html_url}")
    typer.echo(f"add repositories: {creds.install_url()}")


@app.command("publish")
def publish_cmd(job_id: int, repo: RepoOpt = Path(".")) -> None:
    """Push a finished job's branch and open a draft PR as the GitHub bot."""
    from kiln import github
    from kiln.publish import publish

    with _store(repo) as store:
        try:
            url = publish(store, _paths(repo), store.job(job_id))
        except (github.GitHubError, UnknownTask) as e:
            raise _fail(str(e)) from None
    typer.echo(url)


@app.command()
def gc(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Only show what would go.")] = False,
    repo: RepoOpt = Path("."),
) -> None:
    """Clean up old transcripts and leftover job folders (the app does this daily)."""
    from kiln import gc as gcmod

    paths = _paths(repo)
    with Store(paths.db) as store:
        report = gcmod.collect(store, paths, cfg.load(paths.config), dry_run=dry_run)
    typer.echo(("would have " if dry_run else "") + str(report))
