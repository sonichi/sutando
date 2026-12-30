#!/usr/bin/env python3
"""The one writer of an AgentTrigger playbook's result: quotes the note, skips a repeat, publishes.

Text a playbook quotes from outside is untrusted, and a result marker in it (`[file: ...]`,
`[channel: ...]`, `[dm-only]`) would be acted on by the delivering bridge. Quoting is
`result_markers.neutralize_markers`; the file is written by `result_publish.py`. A repeat is a
task whose `agent_trigger_id` header an archived task already carries.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Callable

SRC = Path(__file__).resolve().parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
from local_task_protocol import parse_task_headers  # noqa: E402
from result_markers import neutralize_markers  # noqa: E402

PUBLISHER = SRC / "result_publish.py"
SKIP_BODY = "[no-send]"


def quote(text: str) -> str:
    return neutralize_markers(text)


def trigger_id(task_text: str) -> str | None:
    """The task's own `agent_trigger_id`, read only from its header block."""
    value = parse_task_headers(task_text).get("agent_trigger_id")
    return value.strip() if value and value.strip() else None


def delivered_before(task_file: Path) -> Path | None:
    """An archived task, other than this one, whose header block names the same trigger id."""
    tid = trigger_id(task_file.read_text(encoding="utf-8", errors="replace"))
    archive = task_file.parent / "archive"
    if tid is None or not archive.is_dir():
        return None
    for path in sorted(archive.rglob("*.txt")):
        if path.name == task_file.name:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if trigger_id(text) == tid:
            return path
    return None


def skip_reason(task_file: Path) -> str | None:
    earlier = delivered_before(task_file)
    return f"already delivered as {earlier.name}" if earlier else None


def publish(result: str, text: str, extra: list[str]) -> int:
    return subprocess.run([sys.executable, str(PUBLISHER), *extra, result], input=text,
                          text=True).returncode


def labels(args) -> list[str]:
    out: list[str] = []
    for flag in ("title", "outcome", "parent"):
        value = getattr(args, flag, None)
        if value is not None:
            out += [f"--{flag}", value]
    return out


def run_cli(argv: list[str] | None, doc: str, tag: str,
            note_for: Callable[[str, str], str]) -> int:
    """check | publish | skip for one playbook; `note_for(task_text, note)` returns the text to publish."""
    ap = argparse.ArgumentParser(description=doc.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "publish", "skip"):
        p = sub.add_parser(name)
        p.add_argument("--task-file", required=True, type=Path)
        if name != "check":
            p.add_argument("result")
            for flag in ("--title", "--outcome", "--parent"):
                p.add_argument(flag)
    args = ap.parse_args(argv)
    task_text = args.task_file.read_text(encoding="utf-8", errors="replace")
    reason = skip_reason(args.task_file)
    if args.cmd == "check":
        print(f"skip: {reason}" if reason else "deliver")
        return 3 if reason else 0
    if args.cmd == "skip" or reason:
        if reason:
            print(f"{tag}: {reason}; published {SKIP_BODY}", file=sys.stderr)
        return publish(args.result, SKIP_BODY + "\n", labels(args))
    note = sys.stdin.read()
    if not note.strip():
        print(f"{tag}: empty note on stdin; nothing published", file=sys.stderr)
        return 2
    return publish(args.result, note_for(task_text, note), labels(args))
