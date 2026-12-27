#!/usr/bin/env python3
"""Which tasks the task-watch Mod may name to a running turn: the human owner's, and their schedules' runs.

    python3 src/task_watch_owner.py --workspace DIR -- <task file>...

Prints one line per path, in order: `owner`, or an empty line for any other task, an unreadable or
oversized file, or a header that cannot be trusted. Every task still reaches the session at its turn's
end; this only decides which may interrupt a turn in progress, so anything in doubt answers no.

`owner` is either the human owner's own message from a person's channel (is_human_owner), or an s.space
schedule's run at owner tier (is_owner_schedule_run). The platform writes a run as a bridge event
(`interaction_type: system_event`, `event_type: schedule.fired`) for the account the schedule runs as:
this agent, for a schedule it created (a creation the owner approved, so the run is attested at owner
tier), or the person who made it (at that person's own tier). Every other bridge event, and a run for
any other agent, is not named.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from local_task_protocol import canonical_access_tier  # noqa: E402
from task_envelope import attested_task_headers, verify_text  # noqa: E402

# The channels a person types or speaks into. Machine writers (cron, health-check, the runtime API,
# connectors, workstream grouping) use other sources and keep the turn-end path.
HUMAN_SOURCES = frozenset({"ag2space", "discord", "telegram", "slack", "voice", "phone", "chat"})
# What a bridge on a human channel writes on its own account, not for something the person said.
MACHINE_INTERACTIONS = frozenset({"system_event"})
# The one such event that stands for the owner's own request: their schedule's run on s.space.
SCHEDULE_SOURCE, SCHEDULE_FIRED = "ag2space", "schedule.fired"
# The envelope HMAC covers the whole file, so it is read whole; a larger file is not a mid-turn candidate.
MAX_BYTES = 262_144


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


def is_owner_schedule_run(text: str, workspace: Path) -> bool:
    """Owner tier, an s.space `schedule.fired` run, and an account that is a person or this agent itself,
    from headers a body cannot forge."""
    # Only a file the bridge signed: task-last headers above `task:` are otherwise anyone's text.
    if verify_text(text, workspace).get("verdict") != "verified":
        return False
    headers = attested_task_headers(text, workspace).headers
    if canonical_access_tier(headers.get("access_tier")) != "owner":
        return False
    if (headers.get("source") or "").strip().lower() != SCHEDULE_SOURCE:
        return False
    if (headers.get("event_type") or "").strip() != SCHEDULE_FIRED:
        return False
    user = (headers.get("user_id") or "").strip()
    # The gateway writes the receiving agent above `task:`; any other agent's run stays out.
    return bool(user) and (".agent:" not in user or user == (headers.get("receiving_instance") or "").strip())


def _verdict(path: Path, workspace: Path) -> str:
    try:
        if path.stat().st_size > MAX_BYTES:
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
        return "owner" if is_human_owner(text, workspace) or is_owner_schedule_run(text, workspace) else ""
    except Exception:
        return ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", required=True, help="workspace root (its task-hmac key verifies envelopes)")
    ap.add_argument("paths", nargs="*", help="task files")
    args = ap.parse_args(argv)
    workspace = Path(args.workspace)
    for p in args.paths:
        print(_verdict(Path(p), workspace))
    return 0


if __name__ == "__main__":
    sys.exit(main())
