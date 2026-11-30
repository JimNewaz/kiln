"""Publish a finished job: push its branch and open a draft PR as the GitHub bot."""

from __future__ import annotations

from kiln import git, github
from kiln.paths import RepoPaths
from kiln.state import Job, Store


def pr_body(store: Store, job: Job) -> str:
    results = [e.data for e in store.events(kind="stage.result") if e.data.get("job_id") == job.id]
    checks: dict[str, bool] = {}
    for e in store.events(kind="check.result"):
        if e.data.get("job_id") == job.id:
            checks[e.data["command"]] = bool(e.data.get("passed"))
    cost = sum(float(e.data.get("cost_usd") or 0) for e in store.events(kind="agent.finish")
               if e.data.get("job_id") == job.id)  # fmt: skip
    lines = [job.summary or job.title, "", "## The request", "", "> " + job.input.strip()
             .replace("\n", "\n> "), "", "## What the agents found"]  # fmt: skip
    for d in results:
        again = f" (round {d['round'] + 1})" if d.get("round") else ""
        lines += ["", f"**{d.get('title')}{again}: {d.get('verdict') or 'failed'}.** "
                      f"{d.get('summary') or d.get('error') or ''}"]  # fmt: skip
    if checks:
        lines += ["", "## Checks", ""]
        lines += [f"- {'✅' if ok else '❌'} `{cmd}`" for cmd, ok in checks.items()]
    lines += ["", "---", f"Prepared by Kiln job {job.id} ({job.workflow}) in a sandbox, "
              f"${cost:.2f} of model usage. A human must review before merging."]  # fmt: skip
    return "\n".join(lines)


def publish(store: Store, paths: RepoPaths, job: Job, remote_url: str | None = None) -> str:
    """Push the job's branch and open (or find) its draft PR. Returns the PR's URL."""
    creds = github.load()
    if creds is None:
        raise github.GitHubError("GitHub isn't connected yet: Set up agents → Connect GitHub")
    if not job.branch:
        raise github.GitHubError("this job has no branch to publish")
    owner, repo = github.github_repo(paths.root)
    token = github.repo_token(creds, owner, repo)
    try:
        github.push(paths.root, job.branch, owner, repo, token, remote_url=remote_url)
    except git.GitError as e:
        raise github.GitHubError(f"push failed: {e}") from e
    url = github.open_pr(owner, repo, token, branch=job.branch, title=job.title,
                         body=pr_body(store, job))  # fmt: skip
    store.record("job.published", actor=creds.slug,
                 data={"job_id": job.id, "branch": job.branch, "pr": url})  # fmt: skip
    return url


def unpushed_base(paths: RepoPaths, job: Job) -> bool:
    """True if the job started from a commit GitHub may not have (it'd show up in the PR)."""
    if not job.base:
        return False
    try:
        remote_refs = git.git(paths.root, "branch", "-r", "--contains", job.base)
    except git.GitError:
        return True
    return not remote_refs.strip()
