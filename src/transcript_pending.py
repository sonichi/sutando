"""The Bash call a Claude Code session is waiting on, from its own transcripts.

A permission dialog holds a tool_use with no tool_result yet. The session's transcript and those
of its subagents (`<session>/subagents/agent-*.jsonl`) hold it in full when the screen shows only
part of it. An unanswered call that a later turn or a later finished call has passed is a leftover
(a killed helper), never the one waiting. Read-only; unreadable files are skipped.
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
    """The Bash command this transcript is waiting on, or [] when it is not certain: the one
    unanswered Bash call of the last assistant message, with no assistant message after it and no
    result of any other call after it (a call that ended later means this one was left behind)."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            fh.seek(max(0, size - TAIL_BYTES))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    calls, owner, answered, results, last_assistant = {}, {}, set(), [], -1
    for n, line in enumerate(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "assistant":
            last_assistant = n
        for b in _blocks(entry):
            if b.get("type") == "tool_use" and b.get("id"):
                owner[b["id"]] = n
                command = (b.get("input") or {}).get("command") if b.get("name") == "Bash" else None
                if isinstance(command, str) and command.strip():
                    calls[b["id"]] = command
            elif b.get("type") == "tool_result" and b.get("tool_use_id"):
                answered.add(b["tool_use_id"])
                results.append((n, b["tool_use_id"]))
    open_calls = [i for i in calls if i not in answered and owner[i] == last_assistant]
    if len(open_calls) != 1:
        return []
    started = owner[open_calls[0]]
    if any(n > started and owner.get(tid, -1) != started for n, tid in results):
        return []
    return [calls[open_calls[0]]]


def pending_commands(transcript: str) -> List[str]:
    """The waiting Bash command of each of the session's transcripts and its subagents'."""
    out: List[str] = []
    for path in session_files(transcript):
        out += pending_in(path)
    return out
