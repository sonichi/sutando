"""Bash calls a Claude Code session has started and not yet had answered, from its own transcripts.

A permission dialog holds exactly such a call: a tool_use with no tool_result yet. The session's
transcript and those of its subagents (`<session>/subagents/agent-*.jsonl`) hold it in full
when the screen shows only part of it. Read-only; unreadable files are skipped.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import List

TAIL_BYTES = 4_000_000
MAX_SUBAGENT_FILES = 40


def session_files(transcript: str) -> List[Path]:
    """The session's transcript and its subagents' transcripts, from either one's path."""
    path = Path(transcript)
    if path.parent.name == "subagents":
        root = path.parent.parent
        main = root.with_suffix(".jsonl")
    else:
        main = path
        root = path.with_suffix("")
    subs = []
    try:
        subs = sorted((root / "subagents").glob("agent-*.jsonl"), key=lambda p: p.stat().st_mtime,
                      reverse=True)[:MAX_SUBAGENT_FILES]
    except OSError:
        pass
    return [main] + subs


def _blocks(entry: dict):
    content = (entry.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def pending_in(path: Path) -> List[str]:
    """Commands of the Bash calls in one transcript that have no result."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            fh.seek(max(0, size - TAIL_BYTES))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    calls, answered = {}, set()
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        for b in _blocks(entry):
            if b.get("type") == "tool_use" and b.get("name") == "Bash" and b.get("id"):
                command = (b.get("input") or {}).get("command")
                if isinstance(command, str) and command.strip():
                    calls[b["id"]] = command
            elif b.get("type") == "tool_result" and b.get("tool_use_id"):
                answered.add(b["tool_use_id"])
    return [c for i, c in calls.items() if i not in answered]


def pending_commands(transcript: str) -> List[str]:
    """Every unanswered Bash command in the session's transcript and its subagents'."""
    out: List[str] = []
    for path in session_files(transcript):
        out += pending_in(path)
    return out
