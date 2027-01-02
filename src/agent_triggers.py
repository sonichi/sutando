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
- resolve_task also reads a room message's mention facts: one the broker says addresses
  neither this agent nor its owner (an agent appointed to watch the room sees every message)
  runs UNADDRESSED_PLAYBOOK under the same manifest opt-in. It never changes the sender's tier.
- One the platform marks `watch_mode: observe` is only read: OBSERVE_PLAYBOOK, and nothing goes to the
  room. So is every message of a watched room (`room_watch: observe`) without `sender_may_ask: true`,
  one that addresses the agent included. A watch_mode this engine does not know, or an empty one, is read the
  same way.
  Without these headers, and with `watch_mode: answer`, nothing is different.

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
    "onboarding.welcome": "guided-setup",
    "onboarding.step": "guided-setup",
    "owner.mentioned_by_human": "owner-mention",
    "owner.mentioned_by_agent": "owner-mention",
}
EVENT_TYPES = frozenset(EVENT_PLAYBOOKS)
# A well-formed event type: two to four dotted lowercase segments, e.g. "commons.summon".
EVENT_TYPE_RE = re.compile(r"[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,3}")
EVENT_TYPE_MAX = 64
# A bridge with no skills tree forwards only these; the core still needs the manifest opt-in.
REGISTRY_PLAYBOOKS = frozenset(EVENT_PLAYBOOKS.values())

# A room message that addresses neither this agent nor its owner: a watcher's view, not an event.
UNADDRESSED_PLAYBOOK = "room-watch"
# The platform's `watch_mode` on a room message: `answer`, or `observe` (read it, never answer it in the room).
WATCH_ANSWER, WATCH_OBSERVE = "answer", "observe"
_NO_WORD = "unknown"     # stands for a watch_mode that came empty
OBSERVE_PLAYBOOK = "room-observe"
# The one playbook for a mention of the owner, whether it arrives as a message or as an event.
OWNER_MENTION_PLAYBOOK = "owner-mention"
# Any of these exactly "true" means the message is a reply, thread turn or owner mention to answer.
_ADDRESSED_FLAGS = ("replied_to_you", "reply_to_me", "you_in_thread", "owner_mentioned")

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


def owner_mention_message(headers) -> bool:
    """A room message that mentioned the owner and neither tags this agent nor replies to it."""
    def flag(key):
        return str(headers.get(key) or "").strip().lower()
    return (headers.get("event_type") in (None, "", "room.mention") and flag("owner_mentioned") == "true"
            and "true" not in (flag("mentions_you"), flag("reply_to_me"), flag("replied_to_you")))


def unaddressed_room_message(headers) -> bool:
    """True only when the broker's headers say a room message names neither this agent nor its owner."""
    get = headers.get

    def flag(key):  # a generic writer renders a Python bool as "True"
        return str(get(key) or "").strip().lower()
    if flag("mentions_you") != "false" or get("channel_kind") == "dm":
        return False
    if get("event_type") not in (None, "", "room.mention") or get("addressed_via") == "owner":
        return False
    return all(flag(key) != "true" for key in _ADDRESSED_FLAGS)


def _watch_mode(headers) -> str:
    """"" only where the platform says nothing: a value that is there but empty is an unknown word."""
    mode = headers.get("watch_mode")
    return "" if mode is None or headers.get("channel_kind") == "dm" else str(mode).strip() or _NO_WORD


def served_facts(task) -> dict:
    """The words read_only_message goes by, from a task as the platform serves it, as its task file carries them."""
    facts = {}
    if "watch_mode" in task:
        facts["watch_mode"] = " ".join(str(task["watch_mode"] or "").split()) or _NO_WORD
    if task.get("room_watch") == WATCH_OBSERVE:     # its one value; any other says nothing
        facts["room_watch"] = WATCH_OBSERVE
    if "sender_may_ask" in task:        # only the JSON true is a yes: a string, a number or null is not
        facts["sender_may_ask"] = "true" if task["sender_may_ask"] is True else "false"
    return facts


def read_only_served(task) -> bool:
    """read_only_message for a task as the platform serves it, before it has a file."""
    return read_only_message({**served_facts(task), "channel_kind": task.get("channel_kind")})


def read_only_message(headers) -> bool:
    """Whether this room message is context only: it starts no request, and nothing is posted in the room for it.
    So is one the platform marks `watch_mode: observe` (or with a word this engine does not know), and, in a room
    it says is watched, one whose sender it does not say may ask. Without either header nothing is different."""
    if _watch_mode(headers) not in ("", WATCH_ANSWER):
        return True
    return (headers.get("channel_kind") != "dm" and headers.get("room_watch") == WATCH_OBSERVE
            and headers.get("sender_may_ask") != "true")


def owner_may_hear(headers) -> bool:
    """False for a `watch_mode` this engine does not know, which allows no word to anyone, the owner included,
    whatever else the message carries."""
    return _watch_mode(headers) in ("", WATCH_ANSWER, WATCH_OBSERVE)


def observed_message(headers) -> bool:
    """Whether a message that is only read may be told to the owner."""
    return read_only_message(headers) and owner_may_hear(headers)


def for_owner(headers, owner: str, read_only: bool = False) -> bool:
    """The one check of whether anything about this message may reach `owner`, the owner checked now. A message
    that is only read is for the owner the server wrote on it when it arrived (`watched_for`), and for nobody when
    that is missing, not readable or somebody else. Any other message is not limited here.
    `read_only`: it is known to be one, whatever is left of its headers."""
    if not (read_only or read_only_message(headers)):
        return True
    return owner_may_hear(headers) and bool(owner) and headers.get("watched_for") == owner


def observes(skills_root: Path) -> bool:
    """Whether OBSERVE_PLAYBOOK is installed under skills_root: an observed message has somewhere to go."""
    return _skill_file(skills_root, OBSERVE_PLAYBOOK) is not None


def resolve_task(headers, skills_root: Path) -> Optional[Path]:
    """OBSERVE_PLAYBOOK, and no other, for a message that is only read, whatever event or playbook it names; else
    resolve_playbook for the task's own headers, then UNADDRESSED_PLAYBOOK for an unaddressed message."""
    if read_only_message(headers):
        return _skill_file(skills_root, OBSERVE_PLAYBOOK)
    path = resolve_playbook(headers.get("event_type"), headers.get("playbook"), skills_root)
    if path is None and owner_mention_message(headers):
        path = _skill_file(skills_root, OWNER_MENTION_PLAYBOOK)
    if path is None and unaddressed_room_message(headers):
        path = _skill_file(skills_root, UNADDRESSED_PLAYBOOK)
    return path


def _task_headers(task_file: Path) -> dict:
    try:
        from .local_task_protocol import parse_task_headers  # the vendored package layout
    except ImportError:
        from local_task_protocol import parse_task_headers
    return parse_task_headers(task_file.read_text(encoding="utf-8", errors="replace")).headers


def read_only_task(task_file: Path) -> bool:
    """read_only_message for a task file; False for one that cannot be read, which nobody answers either."""
    try:
        return read_only_message(_task_headers(Path(task_file)))
    except OSError:
        return False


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
