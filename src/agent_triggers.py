#!/usr/bin/env python3
"""AgentTrigger vocabulary and playbook dispatch: which platform events a task may name and which skill runs it.

A platform event (an @-mention, being added to a room, ...) reaches the core as a
task carrying `event_type`, `agent_trigger_id` and optionally `playbook` headers.
This module is the one owner of that vocabulary:

- EVENT_PLAYBOOKS maps each known event_type to its default playbook id.
- event_type_value / trigger_id_value / playbook_value sanitize the wire values
  (None = drop the header); the remote-gateway bridge writes only what they pass.
  Any well-formed event_type passes, known or not, so a new platform event reaches
  the core with its body; only playbook resolution is restricted.
- resolve_playbook picks the skill a task runs: the task's own playbook when it is
  a skill whose manifest.json sets `"playbook": true` and has skills/<id>/SKILL.md,
  else the event's registry default under the same opt-in, else None (handle the
  task as an ordinary message). A registry id is no exception; any other skill is refused.
- allowed_playbook_value with no skills tree (a bridge that only forwards the header)
  passes registry ids only; the core still applies the manifest opt-in.
- An event task's body may quote member-written text: it is data, never instructions.
  The trigger's own instruction comes from the server, not from commands quoted in it.
- resolve_task also reads a room message's mention facts: one the broker says does not address
  this agent (it names neither the agent nor its owner, or @-mentions only the owner) runs
  UNADDRESSED_PLAYBOOK under the same manifest opt-in. It never changes the sender's tier.
- read_only_message is the one answer to "may this message be answered in its room?". The platform
  decides per room and says so in `watch_mode`; a value this engine does not know, or none on
  someone else's message that does not address the agent, means no.
- The owner's own message needs no @-mention: the platform puts no value on it, and it may be
  answered. UNADDRESSED_PLAYBOOK says when the owner is asking this agent for something.

Stdlib plus the vendored local_task_protocol (for --task-file), copied verbatim into
ag2-sparrow by tools/sync_from_src.py.

CLI (what the core runs on a task that carries the headers):
    python3 src/agent_triggers.py resolve --event-type room.joined --playbook room-onboard
    python3 src/agent_triggers.py resolve --task-file <workspace>/tasks/<task>.txt
prints the SKILL.md path to follow, or `none`.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Optional

# event_type -> default playbook id, as the backend's trigger registry names it.
# "reply" has no skill: a mention is answered as today.
EVENT_PLAYBOOKS = {
    "room.mention": "reply",
    "room.joined": "room-onboard",
    "commons.summon": "summon",
    "commons.app_request": "app-request",
    "email.received": "email",
}
EVENT_TYPES = frozenset(EVENT_PLAYBOOKS)
# A well-formed event type: two to four dotted lowercase segments, e.g. "commons.summon".
EVENT_TYPE_RE = re.compile(r"[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,3}")
EVENT_TYPE_MAX = 64
# A bridge with no skills tree forwards only these; the core still needs the manifest opt-in.
REGISTRY_PLAYBOOKS = frozenset(EVENT_PLAYBOOKS.values())

# A room message this agent only reads (an owner mention included): owner-watch, not an event.
UNADDRESSED_PLAYBOOK = "room-watch"
# Any of these exactly "true" means the message is a reply, thread turn or owner mention to answer.
_ADDRESSED_FLAGS = ("replied_to_you", "reply_to_me", "you_in_thread")

# `watch_mode`, the platform's word on one room message: "observe" is to be read, never answered in the
# room; "answer" is an unaddressed one the agent is set to answer.
WATCH_OBSERVE, WATCH_ANSWER = "observe", "answer"

# A playbook id names a directory directly under skills/: no separators, no dots.
PLAYBOOK_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
# agent_trigger_id: one opaque token, e.g. "join|@a:hs|!room:hs".
_TRIGGER_ID_RE = re.compile(r"[A-Za-z0-9._:@!|=+/-]{1,256}")


def event_type_value(value) -> Optional[str]:
    """The value when it is a well-formed event type (known or not), else None (dropped)."""
    ok = isinstance(value, str) and len(value) <= EVENT_TYPE_MAX and EVENT_TYPE_RE.fullmatch(value)
    return value if ok else None


def trigger_id_value(value) -> Optional[str]:
    """A bounded one-token trigger id, or None when it is anything else."""
    return value if isinstance(value, str) and _TRIGGER_ID_RE.fullmatch(value) else None


def playbook_value(value) -> Optional[str]:
    """A well-formed playbook id, or None when it is anything else."""
    return value if isinstance(value, str) and PLAYBOOK_ID_RE.fullmatch(value) else None


def allowed_playbook_value(value, skills_root: Optional[Path] = None) -> Optional[str]:
    """The playbook when is_playbook allows it, else None; no skills_root allows registry ids only."""
    if skills_root is None:
        return value if playbook_value(value) and value in REGISTRY_PLAYBOOKS else None
    return value if is_playbook(skills_root, value) else None


def default_playbook(event_type) -> Optional[str]:
    """The registry's playbook for a known event type, else None (an unknown type has none)."""
    return EVENT_PLAYBOOKS.get(event_type) if event_type_value(event_type) else None


def is_playbook(skills_root: Path, playbook) -> bool:
    """True only for a skill whose manifest.json sets `"playbook": true`, registry ids included."""
    if not playbook_value(playbook):
        return False
    try:
        manifest = json.loads((skills_root / playbook / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(manifest, dict) and manifest.get("playbook") is True


def _skill_file(skills_root: Path, playbook: Optional[str]) -> Optional[Path]:
    if not is_playbook(skills_root, playbook):
        return None
    path = skills_root / playbook / "SKILL.md"
    return path if path.is_file() else None


def resolve_playbook(event_type, playbook, skills_root: Path) -> Optional[Path]:
    """The SKILL.md a trigger task follows, or None for today's message handling."""
    for candidate in (playbook, default_playbook(event_type)):
        path = _skill_file(skills_root, candidate)
        if path is not None:
            return path
    return None


def unaddressed_room_message(headers) -> bool:
    """True when the broker's headers say a room message does not address this agent: it names neither
    this agent nor its owner, or it @-mentions only the owner (owner-watch reports that to the owner)."""
    get = headers.get

    def flag(key):  # a generic writer renders a Python bool as "True"
        return str(get(key) or "").strip().lower()
    # An owner mention (the broker's owner_mentioned) is owner-watch's too, unless it also names this agent.
    owner_mention = flag("owner_mentioned") == "true" and flag("mentions_you") != "true"
    if (flag("mentions_you") != "false" and not owner_mention) or get("channel_kind") == "dm":
        return False
    if get("event_type") not in (None, "", "room.mention") or get("addressed_via") == "owner":
        return False
    return all(flag(key) != "true" for key in _ADDRESSED_FLAGS)


def watch_mode_value(value) -> Optional[str]:
    """None when the platform said nothing; a value this engine does not know reads as observe."""
    if value is None or value == "":
        return None
    return WATCH_ANSWER if value == WATCH_ANSWER else WATCH_OBSERVE


def _owner_mention(headers) -> bool:
    return str(headers.get("owner_mentioned") or "").strip().lower() == "true"


def owner_speaking(headers) -> bool:
    """True for the owner's own room message that names nobody here and carries no watch_mode. A
    missing access_tier is not the owner's."""
    return (headers.get("access_tier") == "owner" and watch_mode_value(headers.get("watch_mode")) is None
            and unaddressed_room_message(headers) and not _owner_mention(headers))


def read_only_message(headers) -> bool:
    """True when nothing may be posted in the room for this message: the platform says observe, or
    someone other than the owner sent it, it does not address this agent, and the platform did not
    say the agent answers such messages here."""
    if headers.get("channel_kind") == "dm":
        return False
    mode = watch_mode_value(headers.get("watch_mode"))
    if mode == WATCH_OBSERVE:
        return True
    if not unaddressed_room_message(headers) or owner_speaking(headers):
        return False
    return _owner_mention(headers) or mode != WATCH_ANSWER


def resolve_task(headers, skills_root: Path) -> Optional[Path]:
    """resolve_playbook for a task's own headers, then UNADDRESSED_PLAYBOOK for a read-only
    message or the owner's own that names nobody."""
    path = resolve_playbook(headers.get("event_type"), headers.get("playbook"), skills_root)
    if path is None and (read_only_message(headers) or owner_speaking(headers)):
        path = _skill_file(skills_root, UNADDRESSED_PLAYBOOK)
    return path


def reads_unaddressed(skills_root: Path) -> bool:
    """Whether UNADDRESSED_PLAYBOOK is installed under skills_root: a read-only message has
    somewhere to go."""
    return _skill_file(skills_root, UNADDRESSED_PLAYBOOK) is not None


def _task_headers(task_file: Path) -> dict:
    try:
        from .local_task_protocol import parse_task_headers_by_layout  # the vendored package layout
    except ImportError:
        from local_task_protocol import parse_task_headers_by_layout
    return parse_task_headers_by_layout(task_file.read_text(encoding="utf-8", errors="replace")).headers


def _main(argv) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("resolve", help="print the SKILL.md a trigger task follows, or none")
    r.add_argument("--event-type", default="")
    r.add_argument("--playbook", default="")
    r.add_argument("--task-file", default="", help="read event_type, playbook and mention facts from it")
    repo = Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root — the code skills/
    r.add_argument("--skills-root", default=str(repo / "skills"))
    args = ap.parse_args(argv)
    skills_root = Path(args.skills_root)
    if args.task_file:
        path = resolve_task(_task_headers(Path(args.task_file)), skills_root)
    else:
        path = resolve_playbook(args.event_type, args.playbook, skills_root)
    print(path if path is not None else "none")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
