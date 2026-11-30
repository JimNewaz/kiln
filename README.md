# Kiln

**An autonomous software team that is safe to leave running.**

Kiln plans, writes tests, codes, reviews and prepares pull requests with LLM coding agents (Claude Code first, Codex next). Unlike prompt-only agent teams, every guarantee is enforced in code:

- **Deterministic orchestration.** A state machine and an append-only event log in SQLite decide what happens next. LLMs do bounded units of work.
- **Enforced safety.** Agents run with no permission prompts to click through: anything not explicitly allowed is denied. Dollar budgets are enforced by the CLI. Sandboxes are on the way (Phase 1).
- **Real gates.** Tests are written from the spec before code, a reviewer from a different vendor checks the work, and placeholder CI that only runs `echo` is detected (in progress).
- **Safe defaults.** Autonomy level **L1**: Kiln prepares PRs, and you merge.

> **Status: pre-alpha (Phase 0).** The state machine, event log, config, blob store and Claude adapter work. Kiln can't run a task end to end yet. See [PLAN.md](PLAN.md) for the roadmap.

## Install (development)

You need Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/JimNewaz/kiln && cd kiln
uv sync
uv run kiln --help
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
