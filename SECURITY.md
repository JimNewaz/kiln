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

- The sandbox is Linux-only (bubblewrap). Docker/Podman support for macOS is planned.
- With `credentials: subscription`, the Claude login file is readable inside the sandbox. The network allowlist means it can only be used to talk to Anthropic. A compromised agent could still use the login to spend plan usage.
- `/etc` is mounted read-only in full, so world-readable files under it are visible.
- The GitHub bot's private key lives in `~/.config/kiln/github-app/private-key.pem` (0600). It's used only by Kiln on the host. `~/.config` is never shared with agents. Each push uses a 1-hour token limited to one repository and to contents and pull requests.
- Kiln is pre-alpha. Treat it as experimental before pointing it at untrusted repositories.
