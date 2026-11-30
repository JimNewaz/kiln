# Security policy

Kiln runs AI agents that execute code. Security issues matter more here than in most tools.

## Reporting a vulnerability

Please **don't open a public issue**. Use GitHub's private vulnerability reporting instead (the **Security → Report a vulnerability** tab on this repo). We aim to reply within 7 days.

## In scope

- Ways for an agent to escape its sandbox or reach files, credentials or network it wasn't granted.
- Ways to change task state or merge without passing the configured gates.
- Ways to edit or delete the event log.
- Prompt injection (from issues, PRs, comments or repo content) that leads to an action the policy should have blocked.
- Bypasses of the budget limits.

## Current limits (pre-alpha)

Phase 0 has **no sandbox yet**. `kiln ask` runs Claude Code on your host, limited to the Read, Grep and Glob tools, with permission prompts auto-denied. Don't point Kiln at untrusted repositories until the sandbox lands (Phase 1).
