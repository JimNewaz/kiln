# Review: NirjharBhattacharjee/dev-team

Reviewed at commit `6337923` (2026-11-29). The repo has 7 commits, is 5 days old, has 1 star, and is about 730 lines: `launch.sh` (190), `stop.sh` (24), `RULES.md` (119), `SKILL.md`, `README.md`, two templates, and demo assets.

## What it is

It's a Claude Code skill. `launch.sh` opens one tmux session with 8 long-lived `claude` panes: gateway, planner, coder-hard, coder-medium, coder-easy, issues, reviewer and comments. Each pane gets a role prompt plus `RULES.md` through `--append-system-prompt-file`. The panes talk to each other with Claude Code's `SendMessage`. The gateway is an LLM, and it acts as scheduler, state store and merger. Work follows GitHub flow: issue, then worktree and branch, then PR, then `/code-review`, then CI, then squash merge. At wrap-up, each pane writes notes to `~/.claude/dev-team/<session>/`, and the next run resumes from them.

## What it gets right (keep these ideas)

- Issue-first GitHub flow with small PRs, one worktree per task, and squash merges.
- Typed messages between agents (`TASK`, `DONE`, `BLOCKED`, `FINDINGS`, `FIXES`…) instead of free chat.
- Model tiering by difficulty: Opus for hard work, Sonnet for easy, Haiku for text.
- PR, issue and comment text is treated as data, not instructions (stated, at least).
- CI hygiene rules: SHA-pinned actions, least-privilege `permissions`, `concurrency`, no `pull_request_target`.
- A "needs-money" split, where paid work is planned separately and never run.
- Session end and resume with per-role notes.
- Merge safety: check the head SHA, retarget stacked PRs before deleting the base branch.

## Issues and flaws

Severity: 🔴 critical · 🟠 major · 🟡 minor

### A. Architecture

| # | Sev | Issue | Evidence | Consequence |
|---|---|---|---|---|
| A1 | 🔴 | **The orchestrator is an LLM.** Task state, merge order, who's doing what and "what's left" live only in the gateway's context and Claude memory. No code owns the state machine. | `launch.sh:68`, `RULES.md` §3 "answered from what the gateway already knows, without checking GitHub" | State drifts and gets hallucinated. Context compaction loses track. Nothing can be replayed or audited. |
| A2 | 🟠 | **tmux keystrokes are the control plane.** `/clear` and "end the session" are typed in with `send-keys`. | `launch.sh:67`, `stop.sh:18-19` | Races: if a pane is mid-turn, the keys get queued, lost, or clear a task that's still running. Nothing confirms delivery. |
| A3 | 🟠 | **A fixed roster of 8 always-on sessions**, while a rule says "one active coder". | `RULES.md` §1, `launch.sh:43-52` | Three coders, but parallelism is mostly forbidden. The issues and comments panes do trivial work that the gateway could do. Every handoff costs a round trip and context. |
| A4 | 🟠 | **Locked to one vendor and one runtime.** It depends on Claude Code `SendMessage`/`ListAgents`, `--append-system-prompt-file`, and `/code-review`. `/unslop` is assumed to exist but isn't standard. | role prompts | It can't use Codex, Gemini, Aider or local models, or mix vendors for review. |
| A5 | 🟡 | **Config is hard-coded in bash.** To change models, you edit the `team=(...)` array. | `launch.sh:36-53` | No validation or per-project config. Editing the array breaks the layout (see C4). |
| A6 | 🟡 | **The whole 119-line `RULES.md` goes into every pane**, including CD rules for the comments pane. | `launch.sh:136` | Tokens spent on irrelevant rules, ×8. |

### B. Safety and security

| # | Sev | Issue | Evidence | Consequence |
|---|---|---|---|---|
| B1 | 🔴 | **No sandbox.** Every pane runs with `--dangerously-skip-permissions`, `bypassPermissions`, and `--add-dir` for the parent folder, `$HOME/.claude` and `/tmp`. | `launch.sh:126,153` | Any agent can read sibling repos, SSH keys, `~/.claude/.credentials.json` and env secrets, and it can run anything. |
| B2 | 🔴 | **Prompt injection leads to auto-merge.** The reviewer ingests bot and PR comments. Autopilot is on by default and merges on "AI review + green CI". The only defense is a sentence in the prompt. | `launch.sh:94,114`, `RULES.md` §4 | A malicious issue or comment can steer a coder, and the result lands on `main` with nobody watching. |
| B3 | 🔴 | **"Green CI" can mean nothing.** `templates/checks.yml` is three `echo` placeholders. The planner copies it into new projects, and autopilot merges when it passes. | `templates/checks.yml:25-27` | New projects auto-merge untested code under a green check. |
| B4 | 🔴 | **The safety rules are prompts, not enforcement.** "Never spend money", "irreversible actions are not done", "never force-push": no hook, allowlist or token scope enforces them. | autopilot block | One misread and `terraform apply`, `gh repo edit --visibility public` or a paid API call runs. |
| B5 | 🟠 | **One GitHub identity for everything.** The agents author and merge as the user. | design | GitHub's required reviews can't be used, since you can't approve your own PR. The audit trail can't tell AI from human. |
| B6 | 🟠 | **Autopilot overrides the user's own `~/.claude/CLAUDE.md` safety lines**, while `RULES.md` says CLAUDE.md wins. | `launch.sh:112-114` vs `RULES.md` header | Precedence contradicts itself, and the user's guardrails are silently disabled. |
| B7 | 🟡 | **`git commit -s` (DCO sign-off) under the user's identity** for AI-written code. | coder prompt | A legal attestation the human never made. |
| B8 | 🟡 | **No budget.** Claude usage itself costs money, but nothing caps tokens or dollars per task, per day or per run. | — | A loop can burn the whole plan limit overnight, ×8 sessions. |

### C. Reliability and bugs

| # | Sev | Issue | Evidence | Consequence |
|---|---|---|---|---|
| C1 | 🟠 | **Session names collide.** The session name is `dev-$(basename dir)`. | `launch.sh:15`, `stop.sh:9` | `~/work/app` and `~/side/app` share a tmux session and a notes folder. The second launch "switches" you into the wrong project, and notes mix. |
| C2 | 🟠 | **Autopilot can't be turned off.** `autopilot=1` is hard-coded, `--autopilot` does nothing, and there's no `--no-autopilot`. | `launch.sh:9-10` | Contradicts the README ("Nothing is coded until you approve it"), `RULES.md` ("Stay idle… nothing runs overnight unless the user asks", "merge order agreed with the user", "re-run CI only after the user says yes"), and the gateway prompt ("ask the user once whether you may merge"). The agents get contradictory instructions. |
| C3 | 🟠 | **No supervisor.** When `claude` exits (crash, rate limit, OOM), the tmux pane closes for good. | `tmux split-window "$cmd"`, no `remain-on-exit` | Peers message a dead name. Work stalls silently. |
| C4 | 🟡 | **`grid4x2` assumes exactly 8 panes.** With any other team size, `ids[k]` is empty, `select-layout` fails, and `set -e` aborts after the panes are already spawned. | `launch.sh:166-188` | The documented customization ("edit `team=`") breaks the launch. |
| C5 | 🟡 | **Shell quoting.** Paths are inlined inside single quotes in `cmd`. | `launch.sh:153` | A path containing `'` breaks the command or injects into it. |
| C6 | 🟡 | **Wrap-up depends on the LLM cooperating.** `stop.sh --now` skips notes, and there's no periodic checkpoint. | `stop.sh` | A crash or kill loses all in-flight context. |
| C7 | 🟡 | **Resume trusts the notes and never reconciles them with GitHub** (PRs merged or closed while away, branches deleted). | resume prompt | The agents act on stale state. |
| C8 | 🟡 | **`mktemp` run folders are never cleaned up.** `/private/tmp` is passed on Linux, where it doesn't exist. New projects get `git init` but no remote, yet the whole flow needs `gh`. | `launch.sh:56,153,12` | Clutter. The first push fails, or the agent improvises a `gh repo create` with a visibility choice no one made. |
| C9 | 🟡 | **Rules contradict each other:** "spread merges out, a few a day" vs autopilot "keep going without stopping"; "one task per session" vs coders reusing panes. | `RULES.md` §2.7 | Agents behave unpredictably. |

### D. Quality of the output

| # | Sev | Issue | Consequence |
|---|---|---|---|
| D1 | 🔴 | **No test-first verification.** Acceptance criteria are prose in issues, and nothing turns them into executable tests before coding. The same agent writes the code and its tests. | Tests confirm the implementation instead of the spec. |
| D2 | 🟠 | **The reviewer has the same model family as the coder**, one review pass at medium effort, with no security, dependency or secret scanning. | Correlated blind spots, and security misses. |
| D3 | 🟠 | **Nobody runs the app.** No QA, end-to-end, UI or smoke-test role. | Compiles and passes unit tests, but broken in use. |
| D4 | 🟡 | **No learning loop.** Mistakes aren't turned into new rules or `AGENTS.md` updates, and there's no retro. | The same failures repeat in every session. |
| D5 | 🟡 | **No merge-conflict strategy** beyond "rebase the next PR". No merge queue. | Parallel work is effectively unsafe, which is why it's banned. |

### E. Project hygiene and product

| # | Sev | Issue |
|---|---|---|
| E1 | 🟠 | **No evidence it works.** The demo GIF is scripted ("not a recording of real panes"). No benchmarks, success rates, cost per task or example repos. |
| E2 | 🟠 | **No tests or CI for the factory itself.** No shellcheck, no releases or versions. Ironic for a tool that enforces CI. |
| E3 | 🟡 | **No observability.** Agent-to-agent messages are ephemeral. No event log, cost or token dashboard, or timeline. |
| E4 | 🟡 | **The only interface is talking to the gateway in a tmux pane.** No notifications (phone, Slack) when blocked or done, and no web UI. |
| E5 | 🟡 | **GitHub only, single machine only.** No GitLab or Gitea, no local-only mode, no remote or cloud workers. |
| E6 | 🟡 | **Planner overhead.** Every feature gets a docs PR (PRD) before code, even for small tasks. There are no "fast lanes" by task size. |

## Summary

It's a good *prompt pack* for a GitHub flow, wrapped in a fragile tmux launcher. Its core weakness is that **every guarantee (state, safety, budget, verification) is a sentence in a prompt instead of code**. A better factory should flip that: deterministic code owns state, policy and gates, and LLMs do bounded units of work inside sandboxes.
