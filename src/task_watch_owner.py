#!/usr/bin/env python3
"""Which tasks the task-watch Mod may name to a running turn: the human owner's, from a person's channel.

    python3 src/task_watch_owner.py --workspace DIR -- <task file>...
    python3 src/task_watch_owner.py --stop-release --workspace DIR -- <task file>...

Prints one line per path, in order: `owner`, or an empty line for any other task, an unreadable or
oversized file, or a header that cannot be trusted. Every task still reaches the session at its turn's
end; this only decides which may interrupt a turn in progress, so anything in doubt answers no.

With --stop-release the word is `release` instead, for a task that ends a standing Stop: the human
owner's own words in their DM, exactly one of RELEASE_WORDS. Anything in doubt again answers no.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from local_task_protocol import canonical_access_tier, sender_words, split_reply_context  # noqa: E402
from task_envelope import attested_task_headers  # noqa: E402

# The channels a person types or speaks into. Machine writers (cron, health-check, the runtime API,
# connectors, workstream grouping) use other sources and keep the turn-end path.
HUMAN_SOURCES = frozenset({"ag2space", "discord", "telegram", "slack", "voice", "phone", "chat"})
# What a bridge on a human channel writes on its own account, not for something the person said.
MACHINE_INTERACTIONS = frozenset({"system_event"})
# The envelope HMAC covers the whole file, so it is read whole; a larger file is not a mid-turn candidate.
MAX_BYTES = 262_144
# The whole message, trimmed and case-folded, that ends a Stop from the owner's DM; nothing near it does.
RELEASE_WORDS = re.compile(r"(?:go on|resume|continue)[.!]?")


def is_human_owner(text: str, workspace: Path) -> bool:
    """Owner tier, a human channel, something the person said (not the bridge's own event), and a sender
    that is not an agent, from headers a body cannot forge."""
    headers = attested_task_headers(text, workspace).headers
    if canonical_access_tier(headers.get("access_tier")) != "owner":
        return False
    if (headers.get("source") or "").strip().lower() not in HUMAN_SOURCES:
        return False
    # A human channel also carries what its bridge writes by itself (a call's end-of-session task):
    # the bridge marks that `interaction_type: system_event`, above `task:`, where a body cannot.
    if (headers.get("interaction_type") or "").strip().lower() in MACHINE_INTERACTIONS:
        return False
    return ".agent:" not in (headers.get("user_id") or "")


def releases_stop(text: str, workspace: Path) -> bool:
    """The human owner, in their own DM, sent only a release word: attested headers, and their own words
    after any quoted reply context, so quoted room text or a forged body line never counts."""
    if not is_human_owner(text, workspace):
        return False
    parsed = attested_task_headers(text, workspace)
    headers = parsed.headers
    if (headers.get("channel_kind") or "").strip() != "dm" or (headers.get("collaborator") or "").strip():
        return False
    _reply, words = split_reply_context(sender_words(parsed))
    return RELEASE_WORDS.fullmatch(words.strip().lower()) is not None


def _verdict(path: Path, workspace: Path, release: bool = False) -> str:
    try:
        if path.stat().st_size > MAX_BYTES:
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
        if release:
            return "release" if releases_stop(text, workspace) else ""
        return "owner" if is_human_owner(text, workspace) else ""
    except Exception:
        return ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", required=True, help="workspace root (its task-hmac key verifies envelopes)")
    ap.add_argument("--stop-release", action="store_true", help="answer `release` for a task that ends a Stop")
    ap.add_argument("paths", nargs="*", help="task files")
    args = ap.parse_args(argv)
    workspace = Path(args.workspace)
    for p in args.paths:
        print(_verdict(Path(p), workspace, args.stop_release))
    return 0


if __name__ == "__main__":
    sys.exit(main())
