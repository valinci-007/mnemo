#!/usr/bin/env python3
"""mnemo Stop hook for Claude Code.

Runs when Claude Code is about to end a turn. If the turn edited files but
never recorded a checkpoint through the mnemo MCP server, it asks Claude
once to call kb_checkpoint before stopping.

It never loops: when Claude Code reports stop_hook_active (the hook already
fired for this stop), it lets the turn end. Any error also lets the turn end.
"""
import json
import os
import sys

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
KB_WRITE_TOOLS = {"mcp__mnemo__kb_checkpoint", "mcp__mnemo__kb_start_task",
                  "mcp__mnemo__kb_add_decision"}


def is_human_prompt(entry):
    """A user entry that is a real prompt, not a tool result."""
    if entry.get("type") != "user":
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return False


def main():
    data = json.load(sys.stdin)
    if data.get("stop_hook_active"):
        return 0
    path = data.get("transcript_path")
    if not path or not os.path.isfile(path):
        return 0

    edited, kb_updated = False, False
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if is_human_prompt(entry):
                edited, kb_updated = False, False  # only judge the current turn
                continue
            if entry.get("type") != "assistant":
                continue
            for block in (entry.get("message") or {}).get("content") or []:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = block.get("name")
                if name in KB_WRITE_TOOLS:
                    kb_updated = True
                elif name in EDIT_TOOLS:
                    edited = True

    if edited and not kb_updated:
        print(json.dumps({
            "decision": "block",
            "reason": (
                "mnemo: this turn changed files but recorded no checkpoint. Call the mnemo "
                "kb_checkpoint tool for this task (kb_find_task / kb_start_task first if you have "
                "no task_id), then stop. If this turn was trivial, say so in one line and stop."
            ),
        }))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)  # never block a stop because of a hook bug
