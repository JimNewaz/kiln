from kiln.adapters.base import AgentAdapter, AgentRequest, AgentResult, EventSink
from kiln.adapters.claude import ClaudeAdapter


def get_adapter(name: str) -> AgentAdapter:
    if name == "claude":
        return ClaudeAdapter()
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
