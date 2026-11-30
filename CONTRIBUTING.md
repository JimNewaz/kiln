# Contributing to Kiln

Thanks for helping. Kiln is pre-alpha, so the plan in [PLAN.md](PLAN.md) is the best guide to what's wanted.

## Ground rules

1. **Code enforces, prompts explain.** A safety rule that exists only as prompt text isn't done. It needs a mechanism: a flag, a hook, a sandbox or a token scope.
2. **The state machine is the source of truth.** Never change task state except through `Store.transition`.
3. **The event log is append-only.** Never add a code path that edits or deletes events.
4. **Tests never spend money.** Use the fake agent binaries in `tests/`. Live-model tests must be opt-in and marked.

## Workflow

- Open an issue first for anything bigger than a small fix.
- Keep PRs small and focused on one thing.
- PR titles use [Conventional Commits](https://www.conventionalcommits.org): `feat(scope): summary`.
- Before pushing, run:

  ```bash
  uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
  ```

## AI-assisted contributions

These are welcome. Mark them with a `Co-authored-by:` trailer for the tool, and make sure you have read and understood every line you submit. You are the one responsible for it.
