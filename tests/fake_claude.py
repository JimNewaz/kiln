#!/usr/bin/env python3
"""Stand-in for the ``claude`` CLI in tests.

The coder's behaviour comes from FAKE_CLAUDE_MODE, or a ``.fake_mode`` file in
the working directory (environment variables don't reach inside the sandbox).
It plays the planner or reviewer when Kiln's role prompt says so:
- planner: replies with ``.fake_plan`` if present, else a two-task plan;
- reviewer: ``.fake_review`` = "approve" (default), "changes", or
  "changes-until-fixed" (asks for changes until HELLO.txt contains "fixed").
Workflow stages ("Kiln stage: <id>" in the system prompt) answer from a
``.fake_flow`` JSON file: {"<stage>": ["verdict for call 1", "call 2", ...]}.
Calls are counted in FAKE_COUNTER_DIR. Stages that may write append a line to
HELLO.txt. Without a script, a stage picks its first allowed verdict.
It records its argv and stdin to FAKE_CLAUDE_RECORD (a JSON file) when set.
"""

import json
import os
import re
import sys
import time

mode = os.environ.get("FAKE_CLAUDE_MODE", "")
if not mode and os.path.exists(".fake_mode"):  # lets tests pick a mode inside the sandbox
    with open(".fake_mode") as f:
        mode = f.read().strip()
mode = mode or "success"
prompt = sys.stdin.read()
system = (
    sys.argv[sys.argv.index("--append-system-prompt") + 1]
    if ("--append-system-prompt" in sys.argv)
    else ""
)
role = next((r for r in ("planner", "reviewer") if f"You are the {r}" in system), "coder")
_stage = re.search(r"Kiln stage: (\w+)", system)
if _stage:
    role = _stage.group(1)
if record := os.environ.get("FAKE_CLAUDE_RECORD"):
    seen = {"argv": sys.argv[1:], "stdin": prompt, "cwd": os.getcwd(), "files": os.listdir()}
    for path in (record, f"{record}.{role}"):
        with open(path, "w") as f:
            json.dump(seen, f)


def read(name: str, default: str = "") -> str:
    if os.path.exists(name):
        with open(name) as fh:
            return fh.read().strip()
    return default


DEFAULT_PLAN = {
    "summary": "two steps",
    "tasks": [
        {"id": "t1", "title": "Say hello", "body": "Create HELLO.txt", "size": "small"},
        {
            "id": "t2",
            "title": "Say it again",
            "body": "Append to HELLO.txt",
            "size": "trivial",
            "depends_on": ["t1"],
        },
    ],
    "needs_human": [{"title": "Buy a domain", "why": "costs money"}],
}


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

if "You are Kiln's router" in system:
    route = read(".fake_route") or json.dumps(
        {"workflow": "bug", "title": "Dates are off", "why": "it describes something broken"}
    )
    result["result"] = f"```json\n{route}\n```"
    mode = "success"
    stage_match = None
else:
    stage_match = re.search(r"Kiln stage: (\w+)", system)
if stage_match:
    stage = stage_match.group(1)
    allowed = re.findall(r'"(\w+)"', system.split("one of [", 1)[1].split("]", 1)[0])
    script = json.loads(read(".fake_flow", "{}")).get(stage, [])
    count = 0
    if counter_dir := os.environ.get("FAKE_COUNTER_DIR"):
        path = os.path.join(counter_dir, stage)
        count = int(read(path, "0")) if os.path.exists(path) else 0
        with open(path, "w") as fh:
            fh.write(str(count + 1))
    stage_verdict = script[min(count, len(script) - 1)] if script else allowed[0]
    if "You can change the code" in system and stage_verdict not in ("blocked",):
        with open("HELLO.txt", "a") as f:
            f.write(f"change by {stage} #{count + 1}\n")
    if "You can read the code and run commands" in system:
        with open("SCRATCH.txt", "w") as f:  # must be thrown away by Kiln
            f.write("scratch\n")
    payload = {
        "verdict": stage_verdict,
        "summary": f"{stage} says {stage_verdict}",
        "details": f"details from {stage} call {count + 1}",
    }
    result["result"] = f"Done.\n\n```json\n{json.dumps(payload)}\n```"
    mode = "success"
elif role == "planner":
    plan = read(".fake_plan") or json.dumps(DEFAULT_PLAN)
    result["result"] = f"Here is the plan.\n\n```json\n{plan}\n```"
    mode = "success"
elif role == "reviewer":
    want = read(".fake_review", "approve")
    if want == "changes-until-fixed":
        want = "approve" if "fixed" in read("HELLO.txt") else "changes"
    verdict: dict[str, object] = {"verdict": want, "summary": f"review: {want}", "findings": []}
    if want == "changes":
        verdict["findings"] = [
            {
                "severity": "major",
                "file": "HELLO.txt",
                "line": 1,
                "problem": "missing the word fixed",
                "fix": "add it",
            }
        ]
    result["result"] = f"```json\n{json.dumps(verdict)}\n```"
    mode = "success"
elif "was sent back" in prompt:  # the fixer
    with open("HELLO.txt", "a") as f:
        f.write("fixed\n")
    mode = "success"

if mode == "edit":
    with open("HELLO.txt", "a") as f:
        f.write("hello from the coder\n")
    # Junk a real run leaves behind; Kiln must not commit it.
    os.makedirs("__pycache__", exist_ok=True)
    with open("__pycache__/calc.cpython-314.pyc", "wb") as fb:
        fb.write(b"\x00junk")
    with open(".DS_Store", "wb") as fb:
        fb.write(b"\x00")
elif mode == "many":
    for i in range(40):
        with open(f"gen_{i}.txt", "w") as f:
            f.write(f"{i}\n")
if mode in ("success", "leak", "edit", "many"):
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
