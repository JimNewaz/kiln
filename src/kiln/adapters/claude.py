"""Claude Code adapter: runs ``claude -p`` headless and parses its stream-json output.

Safety comes from flags the CLI enforces, not from prompt text:

- ``--permission-prompts none``: anything that would ask for permission is denied.
  Tools must be granted explicitly with ``allowed_tools``.
- ``--max-budget-usd``: the CLI stops spending at the task budget.
- ``--no-session-persistence``: no second copy of the transcript in ``~/.claude``;
  Kiln keeps its own in the blob store.
- Isolation (default): ``--safe-mode``, ``--strict-mcp-config`` and
  ``--disable-slash-commands``, so the worker doesn't inherit the user's plugins,
  hooks, MCP connectors (Gmail, Slack...), skills or CLAUDE.md. The startup event
  is checked: an isolated run that still loaded MCP servers fails.
- Never ``--dangerously-skip-permissions``.
- With a sandbox, the process runs inside it (see ``kiln.sandbox``) and its
  network goes only through the allowlisting egress proxy.

The prompt goes in on stdin, never on the command line, and no shell is involved.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import IO, Any

from kiln.adapters.base import AgentRequest, AgentResult, EventSink
from kiln.sandbox import NoSandbox, Sandbox, SandboxError


class ClaudeAdapter:
    name = "claude"

    def __init__(self, binary: str | None = None, sandbox: Sandbox | None = None) -> None:
        self.binary = binary or os.environ.get("KILN_CLAUDE_BIN", "claude")
        self.sandbox: Sandbox = sandbox or NoSandbox()

    def available(self) -> tuple[bool, str]:
        path = shutil.which(self.binary)
        if path is None:
            return False, f"{self.binary} not found on PATH"
        try:
            out = subprocess.run(
                [path, "--version"], capture_output=True, text=True, timeout=30, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f"{self.binary} --version failed: {e}"
        return out.returncode == 0, (out.stdout or out.stderr).strip()

    def build_argv(self, req: AgentRequest) -> list[str]:
        argv = [
            self.binary,
            "-p",
            "--output-format", "stream-json",
            "--verbose",  # the CLI requires it for stream-json with -p
            "--no-session-persistence",
            "--permission-prompts", "none",
            "--model", req.model,
            "--effort", req.effort,
            "--max-budget-usd", f"{req.budget_usd:.2f}",
        ]  # fmt: skip
        if req.isolated:
            argv += ["--safe-mode", "--strict-mcp-config", "--disable-slash-commands"]
        if req.tools is not None:
            argv += ["--tools", ",".join(req.tools)]
        if req.system_append:
            argv += ["--append-system-prompt", req.system_append]
        if req.json_schema is not None:
            argv += ["--json-schema", json.dumps(req.json_schema)]
        if req.allowed_tools:
            argv += ["--allowed-tools", ",".join(req.allowed_tools)]
        if req.disallowed_tools:
            argv += ["--disallowed-tools", ",".join(req.disallowed_tools)]
        return argv

    def run(self, req: AgentRequest, on_event: EventSink | None = None) -> AgentResult:
        fd, transcript_name = tempfile.mkstemp(prefix="kiln-claude-", suffix=".jsonl")
        result = AgentResult(ok=False, transcript=Path(transcript_name), sandbox=self.sandbox.name)
        started = time.monotonic()
        final: dict[str, Any] | None = None

        with os.fdopen(fd, "w") as tx, tempfile.TemporaryFile(mode="w+") as stderr:
            try:
                with self.sandbox.session(req.cwd) as box:
                    argv = box.wrap(self.build_argv(req))
                    final = self._spawn(req, argv, box.pass_fds, tx, stderr, result, on_event)
                    result.network_allowed = dict(box.net.allowed)
                    result.network_denied = list(box.net.denied)
            except SandboxError as e:
                result.error = f"sandbox: {e}"
                return result
            except OSError as e:
                result.error = f"could not start {self.binary}: {e}"
                return result
            result.duration_s = time.monotonic() - started
            stderr.seek(0)
            err_tail = stderr.read()[-2000:].strip()

        self._finish(result, final, req, err_tail)
        return result

    def _spawn(
        self,
        req: AgentRequest,
        argv: list[str],
        pass_fds: tuple[int, ...],
        tx: IO[str],
        stderr: IO[str],
        result: AgentResult,
        on_event: EventSink | None,
    ) -> dict[str, Any] | None:
        proc = subprocess.Popen(
            argv,
            pass_fds=pass_fds,
            cwd=req.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            start_new_session=True,  # own process group, so a timeout kills children too
        )
        timer = threading.Timer(req.timeout_s, _kill_group, args=(proc, result))
        timer.start()
        try:
            if proc.stdin is None or proc.stdout is None:
                raise RuntimeError("subprocess pipes were not created")
            try:
                proc.stdin.write(req.prompt)
                proc.stdin.close()
            except BrokenPipeError:
                pass
            final = self._consume(proc.stdout, tx, result, on_event)
            proc.wait()
        finally:
            timer.cancel()
        result.exit_code = proc.returncode
        return final

    def _consume(
        self,
        stdout: IO[str],
        tx: IO[str],
        result: AgentResult,
        on_event: EventSink | None,
    ) -> dict[str, Any] | None:
        final: dict[str, Any] | None = None
        for line in stdout:
            tx.write(line)
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "system":
                _note_startup(event, result)
            if event.get("type") == "assistant":
                for block in _content(event):
                    if block.get("type") == "tool_use":
                        name = str(block.get("name", "?"))
                        result.tool_calls[name] = result.tool_calls.get(name, 0) + 1
            if event.get("type") == "result":
                final = event
            if on_event is not None:
                on_event(event)
        return final

    def _finish(
        self,
        result: AgentResult,
        final: dict[str, Any] | None,
        req: AgentRequest,
        err_tail: str,
    ) -> None:
        if final is not None:
            result.session_id = final.get("session_id")
            result.cost_usd = float(final.get("total_cost_usd") or 0.0)
            usage = final.get("usage") or {}
            result.input_tokens = (
                int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_read_input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0)
            )
            result.output_tokens = int(usage.get("output_tokens") or 0)
            result.num_turns = int(final.get("num_turns") or 0)
            denials = final.get("permission_denials")
            result.permission_denials = len(denials) if isinstance(denials, list) else 0
            text = final.get("result")
            result.text = text if isinstance(text, str) else ""
            structured = final.get("structured_output")
            if isinstance(structured, dict):
                result.structured = structured
            elif req.json_schema is not None and result.text:
                try:
                    parsed = json.loads(result.text)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict):
                    result.structured = parsed

        result.over_budget = result.cost_usd > req.budget_usd or (
            final is not None and "budget" in str(final.get("subtype", ""))
        )

        leaked_mcp = result.inherited.get("mcp_servers", 0)
        if result.timed_out:
            result.error = f"timed out after {req.timeout_s:.0f}s"
        elif req.isolated and leaked_mcp:
            result.error = (
                f"isolation leak: the session loaded {leaked_mcp} MCP server(s) it wasn't given"
            )
        elif final is None:
            result.error = f"no result event (exit {result.exit_code}): {err_tail or 'no stderr'}"
        elif final.get("is_error") or final.get("subtype") != "success":
            result.error = f"{final.get('subtype', 'error')}: {result.text or err_tail}"[:2000]
        elif req.json_schema is not None and result.structured is None:
            result.error = "asked for structured output but got none"
        elif result.over_budget:
            result.error = f"spent ${result.cost_usd:.2f}, budget was ${req.budget_usd:.2f}"
        result.ok = result.error is None and result.exit_code == 0
        if not result.ok and result.error is None:
            result.error = f"exit {result.exit_code}: {err_tail or 'no stderr'}"


_STARTUP_LISTS = ("plugins", "mcp_servers", "skills", "slash_commands")


def _note_startup(event: dict[str, Any], result: AgentResult) -> None:
    subtype = event.get("subtype")
    if subtype == "hook_started":
        result.inherited["hooks"] = result.inherited.get("hooks", 0) + 1
    elif subtype == "init":
        for key in _STARTUP_LISTS:
            value = event.get(key)
            result.inherited[key] = len(value) if isinstance(value, list) else 0


def _content(event: dict[str, Any]) -> list[dict[str, Any]]:
    message = event.get("message")
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict)]


def _kill_group(proc: subprocess.Popen[str], result: AgentResult) -> None:
    result.timed_out = True
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
