#!/usr/bin/env python3
"""Stand-in for the ``claude`` CLI in tests. Behaviour is picked by FAKE_CLAUDE_MODE.

It records its argv and stdin to FAKE_CLAUDE_RECORD (a JSON file) when set.
"""

import json
import os
import sys
import time

mode = os.environ.get("FAKE_CLAUDE_MODE", "success")
prompt = sys.stdin.read()
if record := os.environ.get("FAKE_CLAUDE_RECORD"):
    with open(record, "w") as f:
        json.dump({"argv": sys.argv[1:], "stdin": prompt, "cwd": os.getcwd()}, f)


def emit(obj: object) -> None:
    print(json.dumps(obj), flush=True)


if mode == "version":
    print("9.9.9 (Fake Claude)")
    sys.exit(0)

# Shapes below follow a real `claude -p --output-format stream-json` run (v2.1.332).
leak = mode == "leak"
if leak:
    emit({"type": "system", "subtype": "hook_started"})
    emit({"type": "system", "subtype": "hook_response"})
emit(
    {
        "type": "system",
        "subtype": "init",
        "session_id": "sess-1",
        "model": "claude-opus-5-5",
        "plugins": [{"name": "some-plugin"}] if leak else [],
        "mcp_servers": [{"name": "claude.ai Gmail", "status": "connected"}] if leak else [],
        "skills": ["a", "b"] if leak else [],
        "slash_commands": [],
        "tools": ["Read", "Grep", "Glob"],
    }
)
emit(
    {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "text", "text": "looking"},
                {"type": "tool_use", "name": "Read", "input": {"file_path": "x"}},
                {"type": "tool_use", "name": "Grep", "input": {"pattern": "y"}},
            ]
        },
    }
)
print("not json at all", flush=True)

result = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": f"answer to: {prompt}",
    "session_id": "sess-1",
    "total_cost_usd": 0.0123,
    "num_turns": 3,
    "permission_denials": [{"tool_name": "Bash"}],
    "usage": {
        "input_tokens": 100,
        "cache_read_input_tokens": 50,
        "cache_creation_input_tokens": 5,
        "output_tokens": 20,
    },
}

if mode in ("success", "leak"):
    emit(result)
elif mode == "structured":
    emit({**result, "structured_output": {"tasks": 3}})
elif mode == "structured_in_text":
    emit({**result, "result": json.dumps({"tasks": 4})})
elif mode == "error":
    emit({**result, "subtype": "error_during_execution", "is_error": True, "result": "boom"})
elif mode == "over_budget":
    emit({**result, "total_cost_usd": 9.99})
elif mode == "no_result":
    print("crashed", file=sys.stderr)
    sys.exit(3)
elif mode == "hang":
    time.sleep(60)
