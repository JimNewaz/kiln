"""The contract every coding-agent adapter (Claude, Codex, ...) implements.

An adapter runs one bounded unit of work: a prompt in a working directory, with a
dollar budget and a timeout, and returns a structured result. It never decides
what happens next; the orchestrator does.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class AgentRequest:
    prompt: str
    cwd: Path
    model: str
    effort: str = "high"
    budget_usd: float = 3.0
    timeout_s: float = 1800.0
    system_append: str | None = None
    json_schema: dict[str, Any] | None = None
    # Built-in tools that exist at all in the session (None: the agent's default set).
    tools: tuple[str, ...] | None = None
    # Tools the agent may use without asking. Anything else that would need a
    # permission prompt is denied, because nobody is there to answer it.
    allowed_tools: tuple[str, ...] = ()
    disallowed_tools: tuple[str, ...] = ()
    # Isolated: don't load the user's personal setup (plugins, hooks, MCP
    # connectors, skills, CLAUDE.md). Workers get only what Kiln gives them.
    isolated: bool = True


@dataclass
class AgentResult:
    ok: bool
    text: str = ""
    structured: dict[str, Any] | None = None
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    duration_s: float = 0.0
    session_id: str | None = None
    tool_calls: dict[str, int] = field(default_factory=dict)
    num_turns: int = 0
    permission_denials: int = 0
    # What the session loaded from outside Kiln, as reported by the agent at startup:
    # counts of plugins, mcp_servers, skills, slash_commands and hooks.
    inherited: dict[str, int] = field(default_factory=dict)
    sandbox: str = "none"
    network_allowed: dict[str, int] = field(default_factory=dict)  # "host:port" -> connections
    network_denied: list[str] = field(default_factory=list)
    error: str | None = None
    timed_out: bool = False
    over_budget: bool = False
    exit_code: int | None = None
    transcript: Path | None = None  # raw stream, for the blob store


EventSink = Callable[[dict[str, Any]], None]


class AgentAdapter(Protocol):
    name: str

    def available(self) -> tuple[bool, str]:
        """Whether this agent can run here, and a one-line reason or version."""
        ...

    def run(self, req: AgentRequest, on_event: EventSink | None = None) -> AgentResult: ...
