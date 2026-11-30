# Kiln: Plan

An open-source, autonomous software team that is **safe to leave running**. LLM agents plan, test, code, review and ship. Deterministic code owns state, policy and quality gates.

> Built from a review of `NirjharBhattacharjee/dev-team`. See [docs/dev-team-review.md](docs/dev-team-review.md). Issue IDs (A1, B3…) refer to that review.

---

## 1. What makes it better

| dev-team | Kiln |
|---|---|
| An LLM gateway is the scheduler and state store | A **deterministic orchestrator** with a state machine and an event log (SQLite) |
| 8 always-on tmux panes | **Ephemeral workers** spawned per task stage, with a dynamic pool and a supervisor |
| Safety rules written in prompts | A **policy engine** enforced by tool hooks, a command allowlist, network egress rules and token scopes |
| Full host access, `--dangerously-skip-permissions` | **Sandboxed** workers (container or bubblewrap), scoped secrets, no `$HOME` |
| AI review + CI that may be placeholder `echo`s | **Real gates**: tests written first from the spec, a cross-vendor reviewer, security scans, a smoke run, and detection of fake CI |
| Merges as the user | A **bot identity** (GitHub App), so the human stays the required reviewer when wanted |
| Autopilot hard-coded on | **Autonomy levels L0–L3** with per-PR risk scoring |
| Claude Code only | **Agent adapters**: Claude Code / Agent SDK, Codex CLI, Gemini CLI, Aider, OpenCode, local models |
| No budget | **Token and dollar budgets** per task, per run and per day, plus a kill switch |
| Scripted demo GIF | A **public eval harness** with real numbers: pass rate, cost per task, revert rate |
| tmux only | CLI + TUI + web dashboard + push notifications |

---

## 2. Design principles

1. **Code decides, LLMs do.** State transitions, merge decisions, budgets and permissions live in code. LLMs get bounded, well-specified units of work.
2. **Enforce, don't instruct.** Every safety rule has a mechanism: a hook, an allowlist, a sandbox or a token scope. Prompts only explain the rules.
3. **Spec first, then tests, then code.** Acceptance criteria become failing tests *before* a coder starts, and a different agent writes them than the one that writes the code.
4. **Verify independently.** The reviewer is a different model or vendor from the coder. Deterministic tools (tests, linters, SAST) outrank LLM opinions.
5. **Everything is an event.** Append-only log, so everything can be replayed, audited, resumed and analyzed.
6. **Safe defaults, opt-in autonomy.** A fresh install never merges or spends money without explicit config.
7. **Agent-agnostic.** No hard dependency on one vendor's CLI features.
8. **Measure the factory.** The factory has its own CI and an eval suite, and every release reports its numbers.

---

## 3. Architecture

```
            ┌─────────────── Interfaces ────────────────┐
  you ───►  │  CLI(kiln) │  TUI  │  Web dashboard  │ chat │ ◄── notifications (ntfy/Slack/Telegram)
            └──────────────────────┬────────────────────┘
                                   ▼
┌──────────────────────── Orchestrator (deterministic) ────────────────────────┐
│  State machine  │  Scheduler (DAG + file-lock)  │  Policy engine  │  Budget    │
│  Supervisor     │  Merge queue                  │  Risk scorer    │  Reconciler│
└───────┬──────────────────────┬─────────────────────────┬─────────────────────┘
        │ event log (SQLite)   │ spawns per stage         │ GitHub App / Git host API
        ▼                      ▼                          ▼
  ┌───────────┐   ┌──────────── Workers (sandboxed) ─────────────┐   ┌──────────────┐
  │ Knowledge │   │ planner │ test-writer │ coder │ reviewer │ QA │   │ GitHub/GitLab│
  │  base     │◄─►│  ── via Agent Adapters (Claude/Codex/...) ──  │──►│ Gitea/local  │
  │ (AGENTS.md│   │  each in container/worktree, scoped token,   │   └──────────────┘
  │  ADRs,    │   │  egress allowlist, hook-enforced tool policy │
  │ learnings)│   └──────────────────────────────────────────────┘
  └───────────┘
```

### 3.1 Orchestrator (fixes A1, A2, A3, C3, C6, C7)

- **Task state machine**, persisted in SQLite:
  `proposed → planned → ready → tests_written → coding → pr_open → verifying → changes_requested ↺ → merge_ready → merged | blocked(reason) | needs_human(reason) | needs_money`
- **Event log**: every transition, agent call, tool call, cost and gate result is an append-only row. Resume means replaying the log and then reconciling it with the git host.
- **Scheduler**: tasks form a DAG with dependencies. It predicts the files each task will touch (planner output plus a `git grep` heuristic) and takes *file locks*, so tasks run in parallel when their file sets are disjoint. Workers are capped by budget and rate limits.
- **Supervisor**: heartbeats each worker. On crash or timeout it retries with backoff, escalates to a stronger model, and finally marks the task `blocked`. Every step is idempotent: branch names, PRs and issues are keyed by task ID.
- **Reconciler**: on start and every N minutes, compares the DB with the real PRs, branches, CI and issues on the git host and fixes drift.
- **Merge queue**: merges one at a time. Rebases the head, re-runs the gates, and merges. Uses GitHub's native merge queue when it's available.
- **Process control**: no tmux keystrokes. Workers are subprocesses (`claude -p --output-format stream-json`, the Agent SDK, `codex exec`…) with structured I/O and exit codes.

### 3.2 Workers and roles (fixes A3, A6, D1–D3)

Workers are spawned per stage with a minimal context: the role prompt, the task spec, and only the relevant rule sections.

| Role | When | Default model tier | Output (structured JSON) |
|---|---|---|---|
| **Planner** | new project or feature | strongest | PRD-lite, task DAG, files/area per task, risk, size |
| **Test-writer** | before coding | strong, different from coder | failing tests that encode the acceptance criteria |
| **Coder** | per task | tiered by size/risk | branch + PR; must turn the tests green without editing them |
| **Reviewer** | per PR | **different vendor/model** than the coder | findings with severity + file:line; verdict |
| **Security** | PRs touching risky paths, plus nightly | deterministic tools + LLM triage | semgrep/gitleaks/osv results, triaged |
| **QA / smoke** | per PR (apps) | mid | runs the app, Playwright/CLI smoke script, screenshots |
| **Fixer** | CI red / review findings | cheap → escalate | one batched push |
| **Retro** | per batch | mid | proposed `AGENTS.md` / learnings diffs (human-approved at L0–L2) |

The issues and comments panes are gone: the orchestrator files issues and renders PR bodies from templates.

**Fast lanes** (E6): `trivial` (typo, dependency bump) skips the planner and test-writer. `small` skips the PRD. `feature` gets the full pipeline.

### 3.3 Verification gates, run in code (fixes B3, D1–D3)

A PR reaches `merge_ready` only if **all** configured gates pass:

1. **Real CI check.** The `checks` job exists, is required, and is *not a placeholder*: the workflow is parsed and fails on `echo`-only steps, and the test count must be > 0 and must not decrease.
2. **Spec tests.** The tests written before coding now pass, and the coder didn't change them (hash check).
3. **Coverage on the diff** is at least the threshold. Mutation testing is optional for critical paths.
4. **Static analysis:** lint, typecheck, semgrep, gitleaks, dependency audit (osv-scanner).
5. **Cross-model review** has no unresolved `critical`/`major` findings.
6. **Smoke run** (apps): the app boots and the scripted journey passes.
7. **Size and scope:** ≤ N files, and the diff stays inside the predicted file set (otherwise it needs justification).
8. **Risk policy** (see §4) allows auto-merge at the current autonomy level.

### 3.4 Policy engine and sandbox (fixes B1, B2, B4, B5, B6, B8)

- **Sandbox per worker:** a container (Docker/Podman) or bubblewrap with a worktree mount. No `$HOME`, no `~/.ssh`, no CLI credentials. Each worker gets an ephemeral, scoped token.
- **Network egress allowlist:** package registries, the git host, model APIs. Everything else is denied and logged.
- **Tool policy through hooks** (Claude Code `PreToolUse` hooks, a command wrapper for other agents). Denylist and allowlist rules in `policy.yaml`, for example: block `git push --force`, `gh repo edit`, `gh release`, `terraform apply`, `kubectl`, `npm publish`, `curl | sh`, and writes outside the worktree.
- **Money guard as code:** detects new paid SDKs, IaC resources and billing APIs in diffs (rules + LLM classifier), and labels them `needs-money`. Workers never hold billing credentials, so they *can't* spend.
- **Identity:** a GitHub App or bot account authors the PRs. Only the orchestrator holds merge rights. Branch protection can require **human** review for high-risk paths. Commits use a `Co-authored-by` trailer and no DCO sign-off on the human's behalf (B7).
- **Untrusted input:** issue, PR and comment text from non-allowlisted authors is quarantined. It's summarized by a no-tools worker before any tool-using agent sees it.
- **Budgets:** tokens and $ per task, run and day, enforced by the adapter layer. Hitting a budget pauses the run and notifies you. `kiln stop` and a kill-switch file stop everything.

### 3.5 Autonomy levels (fixes C2, C9)

| Level | Behavior |
|---|---|
| **L0 Assist** | Plans and opens PRs as drafts. Human does everything else. |
| **L1 Pull requests** *(default)* | Full pipeline up to `merge_ready`. Human merges. |
| **L2 Auto-merge low risk** | Merges when all gates pass **and** risk is low. Medium or high risk → `needs_human`. |
| **L3 Autopilot** | Merges low and medium risk. High risk is always human. Irreversible actions are never taken. |

**Risk score** per PR: paths (auth, payments, migrations, CI, infra, `policy.yaml` itself), size, new dependencies, deleted tests, and reviewer confidence. It's configurable per repo. The policy files are protected: changing them always needs a human.

### 3.6 Knowledge and learning loop (fixes D4)

- `AGENTS.md` (project rules), `docs/adr/` (decisions), `.kiln/learnings.md` (lessons from failures).
- Every review finding and CI failure is categorized and stored. A **retro** worker proposes rule updates after each batch, for example "3 PRs forgot migrations → add a checklist item".
- Workers retrieve only the relevant learnings, by path or area tags, to keep context small.

### 3.7 Interfaces and observability (fixes E3, E4)

- **CLI**: `kiln init`, `kiln plan "<goal>"`, `kiln run [--level L2]`, `kiln status`, `kiln logs <task>`, `kiln approve <task|pr>`, `kiln pause`, `kiln resume`, `kiln stop`, `kiln budget`, `kiln replay`.
- **TUI** (Textual or Ink): live task board, worker panes (read-only streams), cost meter.
- **Web dashboard** (local, optional): the DAG, a timeline, a per-task transcript, gate results, and cost/time charts.
- **Notifications**: ntfy, Slack, Telegram, email for `needs_human`, `needs_money`, budget hits, and batch done.
- **OpenTelemetry** traces export, optional.

### 3.8 Config (fixes A5)

One `kiln.yaml` per project, with a schema and validation:

```yaml
autonomy: L1
host: github            # github | gitlab | gitea | local
budget: { per_task_usd: 3, per_day_usd: 40 }
parallelism: 3
roles:
  planner:     { agent: claude, model: opus,   effort: high }
  test_writer: { agent: codex,  model: default }
  coder:       { agent: claude, tiers: { small: sonnet, medium: opus, large: opus-high } }
  reviewer:    { agent: gemini, model: default }   # different vendor from coder
gates: [ci_real, spec_tests, coverage_diff, sast, review, smoke, size]
risk:
  high_paths: ["**/auth/**", "**/migrations/**", ".github/**", "infra/**"]
notify: { ntfy: "https://ntfy.sh/<topic>" }
```

### 3.9 Storage and retention

Data is stored in **three tiers**, and only the small one is kept forever.

| Tier | What | Where | Size (estimate) | Retention |
|---|---|---|---|---|
| **1. Event log** | State transitions, gate results, cost, tool-call metadata (name, args hash, exit code, duration), pointers to blobs | SQLite (WAL mode) `state.db` | ~0.5–2 KB per event, ~100–300 events per task → **~0.1–0.5 MB per task** | Forever (it's the audit trail). ~50–200 MB per 1,000 tasks |
| **2. Transcripts and artifacts** | Full agent streams, screenshots, failing-CI excerpts | `blobs/` as files, zstd-compressed, content-addressed (SHA-256 name, so duplicates are free) | Raw transcripts 1–10 MB per worker run → **~0.3–2 MB per task compressed** | 14 days full. After that only a summary is kept. Failed, blocked or reverted tasks are kept 90 days |
| **3. Not stored** | File contents (referenced by git SHA), full CI logs (link to the host's log), full tool outputs (stored only as truncated head + tail) | — | 0 | — |

- **Location**: `$XDG_DATA_HOME/kiln/repos/<repo-id>/` (override with `$KILN_HOME`). It defaults to `~/.local/share/kiln/`. `<repo-id>` is the folder name plus a hash of the absolute repo path. It lives **outside the repo** and is **never mounted into sandboxes**, so agents can't read or tamper with the audit log. `kiln.yaml` lives in the repo; state doesn't.
- **No double storage**: if an agent CLI already persists its own session transcripts, the adapter either turns that off or stores a pointer, never both copies.
- **Limits**: `storage.max_gb` (default 5) in `kiln.yaml`. Over the limit, `kiln gc` runs automatically: it drops the oldest expired blobs, then runs `VACUUM`.
- **Commands**: `kiln gc [--dry-run]`, `kiln storage` (usage by tier and project), `kiln export <task>` (bundle the events and blobs for a bug report).
- **Rough total**: a busy project at 50 tasks/day uses about 100 MB/day in blobs, which retention caps at ~1.5 GB, plus ~10 MB/day of permanent event log.

---

## 4. Per-task pipeline

```
issue ─► plan slice ─► test-writer (failing tests, PR-local) ─► coder (make green, no test edits)
      ─► push ─► gates: CI real? spec tests? coverage? SAST? cross-review? smoke? size? risk?
           ├─ fail → fixer (one batched push, ≤ K rounds, escalate model) ↺
           ├─ needs human / money → label + notify + move to next task
           └─ pass → merge queue (rebase → re-gate → squash) → close issue → retro note
```

---

## 5. Tech stack (recommended)

- **Language: Python 3.12+** (decided). Typer (CLI), Textual (TUI), SQLite (stdlib `sqlite3`), Pydantic for schemas and structured agent output, FastAPI + HTMX for the dashboard. Distributed via `uv tool install` or `pipx`.
- **Sandbox:** Docker/Podman (default) and bubblewrap (lightweight on Linux).
- **Git host:** a `GitHost` interface. Implement GitHub (App via `githubkit`/REST) first, then local-only, then GitLab/Gitea.
- **Agents:** an `AgentAdapter` interface, `run(task_spec, sandbox, budget) -> Result(json, cost, transcript)`. Implement Claude first, then Codex and Gemini.
- **Factory CI:** ruff, mypy, pytest, shellcheck (if any shell), an eval smoke run on PRs, and the full eval nightly.

### Repo layout

```
kiln/  (repo)
  src/kiln/
    cli.py  tui/  web/
    orchestrator/  (state.py, scheduler.py, supervisor.py, merge_queue.py, reconciler.py)
    policy/        (engine.py, hooks/, risk.py, money.py, budget.py)
    gates/         (ci_real.py, spec_tests.py, coverage.py, sast.py, review.py, smoke.py)
    adapters/      (claude.py, codex.py, gemini.py, aider.py)
    hosts/         (github.py, local.py, gitlab.py)
    sandbox/       (docker.py, bwrap.py)
    roles/         (planner.md, test_writer.md, coder.md, reviewer.md, ...)  # short, focused
    knowledge/     (learnings.py, retro.py)
  templates/       (checks.yml per language, AGENTS.md, PR template, kiln.yaml)
  evals/           (tasks/, fixtures repos, runner.py, report.py)
  docs/            (architecture.md, security.md, adr/, dev-team-review.md)
  tests/
```

---

## 6. Roadmap

### Phase 0: Foundations (week 1–2)
- Repo scaffold, the factory's own CI, license (Apache-2.0 recommended, for the patent grant), CONTRIBUTING, SECURITY.md.
- `kiln.yaml` schema, SQLite event log, the task state machine, with unit tests.
- Claude adapter (headless, structured output, cost capture). GitHub host via the App.
- **Exit:** `kiln run` takes one hand-written issue to a draft PR in a sandbox, fully logged.

**Progress (2026-11-30):**
- [x] Scaffold, Apache-2.0, README, CONTRIBUTING, SECURITY, CI (ruff, mypy strict, pytest on 3.12 and 3.14)
- [x] `kiln.yaml` schema (strict: unknown keys are errors)
- [x] SQLite store: task state machine with fast lanes and parking; append-only event log (enforced by triggers); compare-and-swap transitions; idempotent task keys
- [x] Content-addressed gzip blob store for transcripts
- [x] Claude adapter: headless stream-json, `--permission-prompts none`, `--max-budget-usd`, timeout kills the process group, cost and token capture, structured output
- [x] CLI: `init`, `doctor`, `task add|list|move`, `log`, `storage`, `ask` (read-only)
- [x] Live check of the adapter against the real `claude` CLI. It found workers inheriting the user's plugins and MCP connectors; fixed with isolated sessions (PR #1)
- [x] bwrap sandbox: empty home, read-only login file, cleared env, no network except an allowlisting egress proxy (CONNECT-only, internal addresses refused, denials logged); API-key mode via fd. Verified live: Claude Code ran inside it, and its Datadog telemetry was blocked
- [ ] Docker/Podman sandbox (macOS and stronger isolation)
- [ ] GitHub host via GitHub App (bot identity)
- [x] `kiln run <task>` (local): worktree on `kiln/task-N`, coder in the sandbox, Kiln commits on the host (hooks off, default ignore list for caches), Kiln runs `checks` in the sandbox, task ends `merge_ready` / `changes_requested` / `needs_human` / `blocked`. Verified live: real coder added a function and a test, checks passed, $0.055
- [x] GitHub bot via the app-manifest flow (local page → Create GitHub App → install on chosen repos); key stored 0600 outside the sandbox; per-push 1-hour tokens scoped to one repo (contents + pull_requests), passed to git through the environment; `p` pushes and opens a draft PR with the agents' findings; commits are authored by the bot when connected. Tested against a fake GitHub API; the real 3-click setup is the user's step

### Phase 1: MVP, L1 (week 3–5)
- Roles: planner, test-writer, coder, reviewer, fixer. Fast lanes.
- Gates: ci_real, spec_tests, size, review. Language templates for `checks.yml` (Python, Node, Go, Rust).
- Docker sandbox, hook-based tool policy, budgets, kill switch.
- Supervisor + reconciler, so a restart mid-task resumes correctly.
- CLI `status/logs/approve/pause/resume`, ntfy notifications.
- **Exit:** on 3 sample repos, a 10-task plan finishes to `merge_ready` with zero host-level side effects outside the sandbox.

**Product direction (2026-11-30):** Kiln is a visual terminal app built on **workflows**, not a set of commands to memorize. Running `kiln` opens a menu: Fix a bug / Build a feature / Security check / Review a branch / Set up agents. Each workflow is an ordered team of agents with per-agent model, effort, access (read / run / write), internet, and pause-for-approval settings. Verdicts drive the flow (next / done / stop / back to an earlier agent). Built-in workflows live in `src/kiln/workflows/`; projects override them in `.kiln/workflows/`.

- [x] Workflow engine (`kiln/jobs.py`): context passing between agents, verdict routing, send-back loops with round limits, pauses with notes, commits after write stages, checks after every change, per-stage internet (proxy wildcard for public hosts only)
- [x] Terminal app (`kiln/tui`): menu, request screen with the agent lineup, live run screen (one card per agent with live tool calls, approval panel, log), diff view, merge, job history, Set up agents (models, effort, internet, pauses, project checks)
- [x] Verified live: Bug fix on a planted timezone bug: validator found the root cause and reproduced it → pause → fixer fixed it and added 2 tests → checks passed → reviewer approved; 64s, $0.25
- [x] Live runs with real Claude of Build a feature (all 6 agents; the researcher used the web; 226s, $0.91), Security check (auditor + verifier; 159s, $0.71) and Review a branch (17s, $0.06)
- [x] Daily budget across all projects; storage cleanup (retention, size cap, leftover worktrees; daily at app start and `kiln gc`); desktop notifications; first-open migration race fixed; superseded commands (go/run/watch/task) hidden from help
- [x] Real projects: project picker for folders of projects; node_modules as a throwaway overlay, venvs read-only at their own path, toolchains from $HOME (nvm, uv...) shared read-only, Kiln's own env and secret folders never shared; suggested checks; baseline checks so already-failing tests don't send work back; blocked websites named, with an allowed-websites setting; uncommitted-changes warning. Verified live on a copy of perfume-calendar's backend (71 pytest tests, real venv): planted spray-count bug → validator → fixer + new test → reviewer approved; 107s, $0.31. Frontend lint and build pass in the sandbox with the real node_modules untouched
- [ ] Per-test baseline (a check that already fails can still hide a new failure in the same command)

**Progress (2026-11-30), pulled forward from Phase 1:**
- [x] Goals: `kiln go "<goal>"`, with the planner (read-only, on a clean snapshot) producing validated tasks with dependencies; needs-human items are never run
- [x] Automatic chain per task: coder → Kiln's checks → reviewer (read-only, sees the diff) → fixer loop (`max_fix_rounds`) → merge_ready; tasks stack on the last ready one; dependency failures block dependents; run budget enforced
- [x] `kiln watch` / live view in `kiln go`: board, agents at work (live tool calls), hand-off log, cost
- [x] Schema migration v1 → v2 (goals, dependencies)
- [ ] Test-writer (spec tests before code) and feature-size tasks
- [ ] Codex adapter (cross-vendor reviewer and coder)
- [ ] Parallel tasks with file locks

### Phase 2: Autonomy and parallelism (week 6–8)
- Risk scorer, autonomy L2/L3, merge queue, file-lock parallel scheduler.
- Second adapter (Codex or Gemini) and a cross-vendor reviewer by default.
- SAST/secret/dependency gates, money guard, untrusted-input quarantine.
- **Exit:** an overnight L2 run on a sample repo has 0 policy violations and a revert rate under 5%.

### Phase 3: Quality and learning (week 9–11)
- QA/smoke role (Playwright, CLI journeys), coverage-diff and mutation gates.
- Retro worker and learnings retrieval.
- TUI board + web dashboard (timeline, cost, transcripts).
- **Exit:** the eval pass rate improves measurably over the Phase 1 baseline.

### Phase 4: Ecosystem (week 12+)
- GitLab/Gitea/local hosts, Aider/OpenCode/local-model adapters, remote and cloud workers.
- Plugin API for custom roles and gates. Published Claude Code skill/plugin wrapper (`/kiln`).
- Public benchmark page, updated every release.

---

## 7. Eval harness (fixes E1, E2)

- **Suite:** ~30 tasks over 5 fixture repos (CLI tool, REST API, React app, library, legacy codebase), each with hidden acceptance tests.
- **Metrics per run:** task success (hidden tests pass), $ per task, wall time, human interventions, review findings caught, gate false positives, revert rate, policy violations (must be 0).
- **Ablations:** single agent vs pipeline, same-vendor vs cross-vendor review, with and without test-first. These are the numbers that prove "more effective".
- Nightly in CI. Results go in `evals/results/` and a README badge.

---

## 8. Risks and open questions

| Risk | Mitigation |
|---|---|
| Cross-vendor review adds cost and setup friction | Optional. Fall back to the same vendor with a different model and an adversarial prompt |
| Test-writer writes bad or over-fitted tests | The reviewer checks tests against the spec. A human approves tests for `feature`-size tasks at L1 |
| Docker unavailable (macOS without Docker, CI) | bubblewrap on Linux; a `--unsafe-host` mode with loud warnings |
| Agent CLI interfaces change | The adapter layer, contract tests per adapter, pinned CLI versions |
| Scope creep | Phase exits are hard gates. Don't start the dashboard before the L1 exit |

Decisions (2026-11-30):
1. Language: **Python**.
2. Name and license: **Kiln**, **Apache-2.0**. PyPI/GitHub name availability is still to be checked.
3. Second agent vendor: **Codex** (it's the default reviewer in `kiln.yaml`, for cross-vendor review).
4. Default autonomy: **L1**.

---

## 9. Traceability: review issue → fix

| Review | Fixed by |
|---|---|
| A1 LLM-as-orchestrator | §3.1 state machine + event log |
| A2 tmux keystroke control | §3.1 subprocess workers with structured I/O |
| A3 fixed 8-pane roster | §3.2 ephemeral per-stage workers, file-lock parallelism |
| A4 vendor lock | §5 AgentAdapter |
| A5/A6 hard-coded config, prompt bloat | §3.8 kiln.yaml, minimal per-role context |
| B1 no sandbox | §3.4 container/bwrap, no $HOME |
| B2 injection → auto-merge | §3.4 quarantine, §3.5 risk levels, policy-file protection |
| B3 placeholder CI | §3.3 gate 1 `ci_real` |
| B4 prompt-only safety | §3.4 hooks, allowlist, egress, scoped tokens |
| B5/B7 single identity, DCO | §3.4 GitHub App, Co-authored-by |
| B6 overriding the user's rules | §2.6 safe defaults, explicit autonomy level |
| B8 no budget | §3.4 budgets + kill switch |
| C1 session collision | IDs = hash of the absolute repo path |
| C2/C9 contradictory autopilot | §3.5 a single autonomy setting drives all behavior |
| C3/C6/C7 crash, resume, drift | §3.1 supervisor, event-log replay, reconciler |
| D1–D3 weak verification | §3.2 test-writer, cross-review, QA; §3.3 gates |
| D4 no learning | §3.6 retro + learnings |
| D5 conflicts | §3.1 merge queue + file locks |
| E1/E2 no evidence, no CI | §7 eval harness, factory CI |
| E3/E4 observability, UI | §3.7 |
| E5 GitHub-only | §5 GitHost interface |
| E6 planner overhead | §3.2 fast lanes |
