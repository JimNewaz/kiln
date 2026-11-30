# Kiln

**An autonomous software team that is safe to leave running.**

Kiln plans, writes tests, codes, reviews and prepares pull requests with LLM coding agents (Claude Code first, Codex next). Unlike prompt-only agent teams, every guarantee is enforced in code:

- **Deterministic orchestration.** A state machine and an append-only event log in SQLite decide what happens next. LLMs do bounded units of work.
- **Enforced safety.** Agents run with no permission prompts to click through: anything not explicitly allowed is denied. Dollar budgets are enforced by the CLI. Every agent runs in a sandbox (see below).
- **Real gates.** Tests are written from the spec before code, a reviewer from a different vendor checks the work, and placeholder CI that only runs `echo` is detected (in progress).
- **Safe defaults.** Autonomy level **L1**: Kiln prepares PRs, and you merge.

> **Status: pre-alpha.** `kiln go "<goal>"` plans a goal and works through it automatically (planner, coder, checks, reviewer, fixer) into local branches, and `kiln watch` shows it live. Not built yet: pushing and opening PRs on GitHub, the test-writer, and Codex support. See [PLAN.md](PLAN.md) for the roadmap.

## Install

You need Linux, Python 3.12+, [uv](https://docs.astral.sh/uv/), [bubblewrap](https://github.com/containers/bubblewrap), and [Claude Code](https://claude.com/claude-code) installed and logged in. You don't need to open Claude Code: Kiln starts it in the background, inside the sandbox.

```bash
git clone https://github.com/JimNewaz/kiln && cd kiln
uv tool install --editable .     # puts `kiln` on your PATH
```

## Try it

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
