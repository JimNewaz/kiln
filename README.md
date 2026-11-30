# Kiln

**Your AI team in the terminal, safely sandboxed.**

Run `kiln` in your project and pick what you need. Kiln runs a team of agents for it, and you watch each one work:

```
  🐞 Fix a bug          validator → fixer → reviewer
  ✨ Build a feature    researcher → planner → builder → plan checker → blocker hunter → final reviewer
  🔒 Security check     auditor → verifier
  🔍 Review a branch    reviewer → verifier
  ⚙  Set up agents      models, internet, pauses, project checks
```

Or just **type what you need** in your own words ("users in Dhaka see yesterday's date after midnight"). A small, fast model with no tools picks the right workflow and fills in your request, and you confirm before anything runs.

**Fix a bug**, for example:

1. Paste the client's message.
2. The **Validator** checks whether the bug is real, finds the root cause and proposes a fix.
3. Kiln **pauses and asks you**. Press Enter to go ahead, or add a note first.
4. The **Fixer** fixes it and writes a test that catches the bug.
5. Kiln runs your project's checks.
6. The **Reviewer** reviews the fix. If it asks for changes, the work goes back to the Fixer automatically.
7. You see the diff and press `m` to merge.

If an agent **needs more information**, it doesn't give up. Kiln shows its questions, you type the answer, and the same agent continues. If it was blocked from a website it needed, you can tick a box to allow that website (saved for the project).

A real run of a timezone bug ("Dhaka users see yesterday's date after midnight") went from report to reviewed fix with two new tests in 64 seconds, for $0.25 of plan usage.

**What you control**, in "Set up agents":
- Each agent's model and effort.
- Which agents run.
- Which agents may use the internet.
- Where Kiln stops to ask you.

**How it's safe:**
- Every agent works in a sandbox. It can't see your home folder, secrets or other projects.
- Only research agents get the internet.
- Kiln, not the agent, commits the work, on its own branch.
- Kiln runs your checks itself instead of trusting the agent.
- You merge.

**Limits and housekeeping:**
- Each job has a spending limit, and so does each day across all your projects (`budget.per_day_usd`). The home screen shows today's total.
- You get a desktop notification and a terminal bell when a job is waiting for you or finished.
- Old agent transcripts are cleaned up daily: kept for 14 days, 90 for failed jobs, with a 5 GB cap. `kiln gc` runs the cleanup by hand.

**GitHub bot (optional):** in "Set up agents", press `g` and Kiln opens GitHub with a private bot app already filled in. You click **Create GitHub App**, pick your repositories, and click **Install**. After that, press `p` on a finished job: the bot pushes the job's branch and opens a **draft PR** with the agents' findings, and you review and merge on GitHub. The bot may only push branches and open PRs in the repositories you picked. Its key stays in `~/.config/kiln/github-app/`, which agents can never see.

**Works with real projects:**
- **Folder of projects:** run `kiln` in a folder that holds several projects (like `backend/` and `frontend/`) and it asks which one.
- **Dependencies:** your installed `node_modules` are shared as a throwaway copy, so agents can use them but never change yours. Python virtualenvs are shared read-only.
- **Tools:** Node from nvm, uv and similar tools from your home folder work inside the sandbox.
- **Suggested checks:** Kiln reads your project and suggests check commands (`npm run lint`, `npm run build`, `python -m pytest`...), so you can press `ctrl+k` to accept them.
- **Already-failing checks:** Kiln runs your checks once before any change. A test that was already failing (for example one that needs a website the sandbox blocks) doesn't send work back, and Kiln names the blocked website so you can allow it.
- **Uncommitted changes:** Kiln warns you that agents won't see them.

> **Status: pre-alpha.** Works with Claude Code today, and Codex support is next. Linux only (bubblewrap). See [PLAN.md](PLAN.md).

## Install

You need Linux, Python 3.12+, [uv](https://docs.astral.sh/uv/), [bubblewrap](https://github.com/containers/bubblewrap), and [Claude Code](https://claude.com/claude-code) installed and logged in. You don't need to open Claude Code: Kiln starts it in the background, inside the sandbox.

```bash
git clone https://github.com/JimNewaz/kiln && cd kiln
uv tool install --editable .     # puts `kiln` on your PATH
```

After pulling a new version of Kiln, reinstall once so new libraries are picked up: `uv tool install --editable --reinstall .`

## Commands (optional)

Everything is in the app. These are for scripts and power users:

```bash
cd ~/code/my-app
kiln init                       # writes kiln.yaml (autonomy L1); state goes to ~/.local/share/kiln/
kiln doctor                     # checks git, gh, sandbox, claude, kiln.yaml
kiln task add "Fix typo in README" --size trivial
kiln task list
kiln task move 1 ready          # the state machine refuses illegal moves
kiln log                        # append-only event log
kiln ask "What does this repo do?"   # read-only agent call: Read/Grep/Glob only, $0.50 cap
kiln storage                    # disk used by the log and transcripts
```

## Give it a goal

```bash
kiln go "Add multiply and divide to calc.py with tests; divide raises ValueError on zero"
```

Kiln shows a live board while it works. In another terminal, `kiln watch` shows the same view. Every hand-off is automatic, and Kiln's code (not an agent) decides what runs next:

```
planner ─► tasks #2, #3 (in order, with dependencies; "needs money/a human" items set aside)
  #2: coder ─► checks ─► reviewer ─► merge_ready
  #3: coder ─► checks ✗ ─► fixer ─► checks ─► reviewer ─► merge_ready      (builds on #2)
summary: 2 of 2 ready · $0.26 · merge kiln/task-3 (contains #2 and #3)
```

- **Planner:** reads a clean snapshot of the code (no untracked files such as `.env`) and splits the goal into small tasks.
- **Coder:** makes each change in the sandbox.
- **Checks:** Kiln runs your `checks` itself.
- **Reviewer:** reads the task and the diff, read-only.
- **Fixer:** gets the failing check output or the review findings and tries again, up to `max_fix_rounds` times.
- **Stacking:** each task builds on the last ready one, so merging the top branch brings in all of them.
- **Stopping:** the run stops at `budget.per_run_usd`. Ctrl-C stops after the current step.

## Run a single task

Tell Kiln how to check your project by adding the commands to `kiln.yaml`:

```yaml
checks:
- python3 -m unittest -q        # or: npm test, cargo test, uv run pytest ...
```

Then:

```bash
kiln task add "Add a subtract function" --body "subtract(a, b) in calc.py, with a test" --size small
kiln run 1
```

What happens:

1. Kiln makes a fresh copy of the project on a new branch, `kiln/task-1`.
2. The coder agent (Claude) makes the change inside the sandbox. It can't run git, reach the internet, or see your files.
3. Kiln commits the change as "Kiln", with git hooks off, so nothing the agent wrote runs on your machine.
4. Kiln runs your `checks` itself, inside the sandbox. It doesn't take the agent's word for it.
5. The task ends in one of these states:
   - `merge_ready`: the checks passed.
   - `changes_requested`: a check failed.
   - `needs_human`: there are no checks, or the change is too big.
   - `blocked`: the agent failed or changed nothing.

Review and merge it yourself:

```bash
git diff main..kiln/task-1
git merge --squash kiln/task-1
```

For now, `kiln run` handles `trivial` and `small` tasks. `feature` tasks need the planner and test-writer, which arrive in Phase 1.

## The sandbox

On Linux, every agent runs inside [bubblewrap](https://github.com/containers/bubblewrap). What the agent gets:

- **Folders:** system folders read-only, an empty home folder, a fresh `/tmp`, and its work folder read-write.
- **Login:** only your Claude login file, read-only (`sandbox.credentials: subscription`). The alternative is an API key from `$KILN_ANTHROPIC_API_KEY` (`credentials: api_key`), passed through a file descriptor rather than on the command line.
- **Environment variables:** none from your shell.
- **Network:** none of its own. The only way out is Kiln's proxy, which allows just the hosts in `sandbox.allow_hosts` (default: `api.anthropic.com`) and logs every connection it blocks.

`kiln doctor` checks that the sandbox works. `sandbox.kind: none` turns it off. That's unsafe, and `doctor` says so.

## How state is stored

Kiln keeps no state in your repo except `kiln.yaml`. Everything else lives in `~/.local/share/kiln/repos/<name>-<hash>/`, where the hash is of the absolute path, so two folders with the same name never collide. That folder holds:

- `state.db`: tasks and the event log. Triggers block UPDATE and DELETE on events.
- `blobs/`: gzip-compressed, content-addressed agent transcripts.

You can override the location with `KILN_HOME`.

## Development

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

Tests use a fake `claude` binary (`tests/fake_claude.py`), so they never call a real model or spend money.

## License

Apache-2.0. See [LICENSE](LICENSE).
