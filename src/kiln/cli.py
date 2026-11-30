"""``kiln`` command line."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Annotated

import typer

from kiln import __version__
from kiln import config as cfg
from kiln.adapters import AgentRequest, get_adapter
from kiln.blobs import BlobStore
from kiln.paths import RepoPaths
from kiln.runner import RunError, run_task
from kiln.sandbox import BwrapSandbox, NoSandbox, Sandbox
from kiln.state import InvalidTransition, Size, StaleState, Store, TaskState, UnknownTask

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Kiln: a safe software team.")
task_app = typer.Typer(no_args_is_help=True, help="Add, list and move tasks.")
app.add_typer(task_app, name="task")

RepoOpt = Annotated[Path, typer.Option("--repo", "-C", help="Project folder (default: here).")]

READ_ONLY_TOOLS = ("Read", "Grep", "Glob")


def _paths(repo: Path) -> RepoPaths:
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    return paths


def _store(repo: Path) -> Store:
    return Store(_paths(repo).db)


def make_sandbox(conf: cfg.KilnConfig) -> Sandbox:
    sb = conf.sandbox
    if sb.kind == "none":
        return NoSandbox()
    return BwrapSandbox(sb.allow_hosts, credentials=sb.credentials)


def _fail(msg: str) -> typer.Exit:
    typer.secho(msg, fg=typer.colors.RED, err=True)
    return typer.Exit(1)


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
    sandbox = make_sandbox(conf)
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
    adapter = get_adapter(rc.agent, sandbox=make_sandbox(conf))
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


@app.command()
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
    sandbox = make_sandbox(conf)
    adapter = get_adapter(conf.roles["coder"].agent, sandbox=sandbox)
    with Store(paths.db) as store:
        try:
            typer.echo(f"task #{task_id}: coder working in the {sandbox.name} sandbox...")
            out = run_task(store, paths, conf, task_id, adapter, sandbox, budget_usd=budget)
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
    color = typer.colors.GREEN if out.task.state == TaskState.MERGE_READY else typer.colors.YELLOW
    typer.secho(f"#{out.task.id} -> {out.task.state}" + (f": {out.reason}" if out.reason else ""),
                fg=color)  # fmt: skip
    if out.commit and out.branch and out.base:
        typer.echo(f"\nReview:  git -C {paths.root} diff {out.base[:12]}..{out.branch}")
        typer.echo(f"Merge:   git -C {paths.root} merge --squash {out.branch}")
    if out.task.state not in (TaskState.MERGE_READY, TaskState.NEEDS_HUMAN):
        raise typer.Exit(1)
