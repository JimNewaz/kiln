from kiln.adapters.base import AgentAdapter, AgentRequest, AgentResult, EventSink
from kiln.adapters.claude import ClaudeAdapter
from kiln.sandbox import Sandbox


def get_adapter(name: str, sandbox: Sandbox | None = None) -> AgentAdapter:
    if name == "claude":
        return ClaudeAdapter(sandbox=sandbox)
    if name == "codex":
        raise NotImplementedError("the Codex adapter lands in Phase 2 (PLAN.md section 6)")
    raise ValueError(f"unknown agent: {name}")


__all__ = [
    "AgentAdapter",
    "AgentRequest",
    "AgentResult",
    "ClaudeAdapter",
    "EventSink",
    "get_adapter",
]
