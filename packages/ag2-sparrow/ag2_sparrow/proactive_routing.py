"""Channel routing for proactive owner-notification messages.

Background: `results/proactive-*.txt` files are polled by ALL
configured bridges (`src/discord-bridge.py:poll_proactive` and
`src/telegram-bridge.py:main` proactive loop). The pre-fix arrangement
relied on a race: whichever bridge's polling loop reached the file
first did an atomic-rename claim (`f.with_suffix(".sending")`) and
delivered the message; the other bridge's next poll found the file
gone and silently skipped.

The race-claim was correct as "deliver at most once" but wrong as
"deliver where the owner expects to read it." A user with both
Discord and Telegram allowlisted would see proactive messages
randomly land on one channel or the other based on poll timing —
on 2026-05-20 a Discord-context follow-up landed on Telegram and
the owner asked "Why have you sent me the message on Telegram? It
looks like a bug — I was only checking messages from you on Discord."

Fix: route proactive messages to the channel where the owner was
**most recently active**. Both bridges already record activity via
`write_owner_activity(channel, summary)` → `state/last-owner-activity.json`.
This module reads that state file and tells the calling bridge
whether it should claim the next proactive file.

Default (no state file yet, or a malformed one): Discord wins.
Discord is the canonical first-channel install path; new installs
without any owner activity yet should route to Discord, not silently
duplicate to every configured bridge.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

# Bridges that deliver proactive files; any other activity channel (voice, github-commits)
# still routes to a default bridge rather than stranding the file.
BRIDGE_CHANNELS = frozenset({"discord", "telegram", "ag2space", "slack"})

# Activity surfaces a bridge carries: the owner on one is on that bridge.
ACTIVITY_BRIDGE = {"matrixrtc-voice": "ag2space"}


def activity_bridge(data) -> "str | None":
    """The bridge an owner-activity record routes to, or None when it names none: a bridge
    channel, a surface a bridge carries, else the `bridge` its writer was docked on."""
    if not isinstance(data, dict):
        return None
    channel = data.get("channel")
    if not isinstance(channel, str) or not channel:
        return None
    if channel in BRIDGE_CHANNELS:
        return channel
    if channel in ACTIVITY_BRIDGE:
        return ACTIVITY_BRIDGE[channel]
    docked = data.get("bridge")
    return docked if isinstance(docked, str) and docked in BRIDGE_CHANNELS else None


def should_claim_proactive(state_file_path: Path, this_channel: str) -> bool:
    """Decide whether this bridge should claim `results/proactive-*.txt`.

    Args:
        state_file_path: Path to `state/last-owner-activity.json`.
        this_channel: Channel identifier for the calling bridge —
            typically ``"discord"`` or ``"telegram"``.

    Returns:
        ``True`` iff the calling bridge is the destination for proactive
        messages right now. The decision rule:

          1. The record routes to a bridge (``activity_bridge``: a bridge
             channel, a surface a bridge carries such as an s.space voice
             call, or the ``bridge`` a docked voice session recorded) → claim
             only when that bridge is ``this_channel``. Owner was last
             there, follow-up goes there.
          2. State file missing / unreadable / malformed / no-channel
             / channel-not-a-string / no bridge named (e.g. a local
             ``voice``, ``github-commits``) → default Discord. Owner
             messages must not get stranded when the last activity
             was on a non-bridge surface; Discord is the canonical
             first-channel install path.

    Pure function — no side effects, no logging. Callers handle
    skip/continue control flow.
    """
    try:
        data = json.loads(state_file_path.read_text())
    except FileNotFoundError:
        return this_channel == "discord"
    except (OSError, json.JSONDecodeError):
        return this_channel == "discord"

    routed = activity_bridge(data)
    if routed is not None:
        return routed == this_channel

    # No bridge named: the owner was last on a surface that delivers no DMs,
    # so default to Discord rather than strand the file.
    return this_channel == "discord"


# The .to-<channel> tag rides between stem and suffix (globs/claims keep it).
# Unlike the [channel:] BODY marker (room redirect), it selects WHICH BRIDGE.

PROACTIVE_DESTINATIONS = frozenset(BRIDGE_CHANNELS)

_DESTINATION_RE = re.compile(r"\.to-([a-z0-9_-]+)\.txt\Z")


# The .by-<worker> tag, before any .to- tag, names the pool worker whose session wrote the file:
# only that worker's own lane delivers it, into its own agent's owner DM, as that agent.
_WORKER_TAG_RE = re.compile(r"\.by-([a-z0-9][a-z0-9-]{0,31})(?:\.to-[a-z0-9_-]+)?\.txt\Z")
_WORKER_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,31}\Z")


def proactive_filename(ts, channel: "str | None" = None, worker: "str | None" = None) -> str:
    """Typed constructor — the only way to spell a destined proactive name.
    Writer and every claiming reader share this grammar (phone-key precedent:
    a private spelling on either side re-creates the cross-bridge race)."""
    if worker is not None and not _WORKER_ID_RE.match(worker):
        raise ValueError(f"not a worker id: {worker!r}")
    by = f".by-{worker}" if worker else ""
    if channel is None:
        return f"proactive-{ts}{by}.txt"
    if channel not in PROACTIVE_DESTINATIONS:
        raise ValueError(f"unknown proactive destination {channel!r}")
    return f"proactive-{ts}{by}.to-{channel}.txt"


OWNER_NOTICE_PREFIX = "proactive-owner-notice-"
OWNER_NOTICE_BRIDGE = "ag2space"
_OWNER_NOTICE_RE = re.compile(r"\Aproactive-owner-notice-[a-z0-9][a-z0-9-]{0,63}-b([0-9a-f]{16})"
                              r"(?:\.by-[a-z0-9][a-z0-9-]{0,31})?\.to-ag2space\.txt\Z")


def owner_notice_bind(agent: str, owner: str, room: str) -> str:
    """What ties an owner notice to one connection's agent, its owner and that owner's DM."""
    return hashlib.sha256(f"{agent}\0{owner}\0{room}".encode("utf-8")).hexdigest()[:16]


def owner_notice_filename(token: str, agent: str, owner: str, room: str, worker: "str | None" = None) -> str:
    """The name of a notice for the owner alone, bound to `agent`, its `owner` and the owner DM
    `room`, and destined to the one bridge that can check them; its readers are below. `worker`: the
    pool worker whose own lane writes it."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,45}", token or "") or not (agent and owner and room):
        raise ValueError(f"not an owner-notice token and binding: {token!r}")
    return proactive_filename(f"owner-notice-{token}-b{owner_notice_bind(agent, owner, room)}", OWNER_NOTICE_BRIDGE,
                              worker)


def is_owner_notice(name) -> bool:
    """Whether a proactive name claims to be an owner notice, well formed or not."""
    return Path(name).name.startswith(OWNER_NOTICE_PREFIX)


def owner_notice_binding(name) -> str:
    """The binding owner_notice_filename() wrote into `name`; "" for any other name."""
    m = _OWNER_NOTICE_RE.match(Path(name).name)
    return m.group(1) if m else ""


def proactive_worker(name) -> "str | None":
    """The pool worker whose session wrote the proactive file `name` (its `.by-<worker>` tag), or
    None for a file the core's session wrote."""
    m = _WORKER_TAG_RE.search(Path(name).name)
    return m.group(1) if m else None


# The bridge a worker's own lane runs on; a name destined for any other bridge is that bridge's.
WORKER_LANE_CHANNEL = "ag2space"


def stamp_worker(name, worker: str) -> str:
    """`name` as `worker`'s session publishes it: a proactive name gains the `.by-<worker>` tag
    unless it carries one; a task result, a name published by the core ("" worker), and a name
    destined for a bridge other than the worker lane's own are unchanged, so that bridge delivers it."""
    base = Path(name).name
    if not worker or not base.startswith("proactive-") or not base.endswith(".txt") \
            or proactive_worker(base) is not None:
        return base
    if not _WORKER_ID_RE.match(worker):
        raise ValueError(f"not a worker id: {worker!r}")
    dest = proactive_destination(base)
    if dest not in (None, WORKER_LANE_CHANNEL):
        return base
    head = base[: -len(f".to-{dest}.txt")] if dest else base[: -len(".txt")]
    return f"{head}.by-{worker}" + (f".to-{dest}.txt" if dest else ".txt")


def lane_claims_proactive(name, lane_worker: str = "") -> bool:
    """The one rule for which lane may claim a proactive file by who wrote it: a file a worker's
    session stamped is that worker's own lane's alone; an unstamped file is never a worker lane's.
    `lane_worker` is the worker the claiming lane runs as, "" for a core lane or any other bridge."""
    return (proactive_worker(name) or "") == (lane_worker or "")


def lane_claims_card(by_worker, lane_worker: str = "", primary: bool = False) -> bool:
    """Which lane posts a decision card: one a worker's session asked (`by_worker`) is that worker's own
    lane's alone; any other is the primary lane's, as before."""
    by = by_worker if isinstance(by_worker, str) else ""
    return by == (lane_worker or "") and (bool(by) or primary)


# A message about one task (a named instance's id included) names it: proactive-about-<task id>--<ts>
# [.by-<worker>][.to-<channel>].txt. The gateway threads it in that task's conversation and re-checks the task first.
_ABOUT_TASK_RE = re.compile(r"\Aproactive-about-(task-[A-Za-z0-9._~-]+)--(\d+)(?:\.by-[a-z0-9-]+)?(?:\.to-[a-z0-9_-]+)?\.txt\Z")


def about_task_filename(task_id: str, ts, channel: "str | None" = None, worker: "str | None" = None) -> str:
    """Typed constructor for a proactive message about `task_id`; the reader is about_task()."""
    name = proactive_filename(ts, channel, worker).replace("proactive-", f"proactive-about-{task_id}--", 1)
    if about_task(name) != task_id:
        raise ValueError(f"not a task id and timestamp: {task_id!r}, {ts!r}")
    return name


#: The gateway's proactive outbox, under results/: its items are the delivery receipts.
PROACTIVE_OUTBOX_DIRNAME = ".outbox-ag2space-proactive"


def resolve_attachment_path(path: str) -> str:
    """The file an attach marker names, as an uploader opens it: `~` expanded, links resolved."""
    return os.path.realpath(os.path.expanduser(path.strip()))


def read_attachment(path: str, admit, max_bytes: int) -> "tuple[str, bytes | None, str]":
    """(resolved path, its bytes, "") for a regular file `admit` allows, of at most `max_bytes`,
    read through one descriptor proven to be the admitted file; (resolved path, None, reason) else."""
    try:  # pragma: no cover - imported here so a routing-only caller needs no reader
        from .bounded_file_read import read_regular_bytes
    except ImportError:  # pragma: no cover - flat src/ import path
        from bounded_file_read import read_regular_bytes
    resolved = resolve_attachment_path(path)
    if admit is None or not admit(resolved):
        return resolved, None, "path not allowlisted"

    def same_file(info) -> str:
        try:
            ok = os.path.samestat(info, os.stat(resolved)) and admit(resolved)
        except OSError:
            ok = False
        return "" if ok else "changed after its check"
    data, reason = read_regular_bytes(resolved, max_bytes, follow=False, verify=same_file)
    return (resolved, data, "") if data is not None else (resolved, None, reason or "not found")


def attachment_identity(path: str, admit=None, max_bytes: int = 0) -> str:
    """`<resolved path> <size> <sha256>` of what read_attachment would send, or the path and
    why it would refuse: a changed file under the same path is a different attachment."""
    resolved, data, reason = read_attachment(path, admit, max_bytes)
    if data is None:
        return f"{resolved} {reason}"
    return f"{resolved} {len(data)} {hashlib.sha256(data).hexdigest()}"


def proactive_item_id(stem: str, body: str, attachments=(), admit=None, max_bytes: int = 0) -> str:
    """One outbox item per file name, body and attachments: a new body or a changed attachment
    under a delivered name is a new send. The room and thread are re-resolved on every pass.
    Only files `admit` allows, up to `max_bytes`, are read: the uploader's own gate."""
    key = body if not attachments else "\0".join(
        [body, *(attachment_identity(a, admit, max_bytes) for a in attachments)])
    return f"{stem}~{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}"


def about_task(name) -> "str | None":
    """The task a proactive message is about, or None for any other proactive name."""
    m = _ABOUT_TASK_RE.match(Path(name).name)
    return m.group(1) if m else None


def about_task_ts(name) -> "int | None":
    """The `<ts>` a proactive message about a task was named with, or None for any other name."""
    m = _ABOUT_TASK_RE.match(Path(name).name)
    return int(m.group(2)) if m else None


def proactive_destination(name) -> "str | None":
    """The declared destination, or None for legacy/undestined names. An
    unrecognized tag still reads as a destination: a file aimed at a channel
    this install lacks must strand visibly, never fall into another
    bridge's race."""
    m = _DESTINATION_RE.search(Path(name).name)
    return m.group(1) if m else None


# Ten digits after words nobody writes by chance: any other name, dates and times in it included, has no end.
_EXPIRES_RE = re.compile(r"\Aproactive-expires-at-(\d{10})-")


def expiring_filename(ts, until: float, channel: "str | None" = None, worker: "str | None" = None) -> str:
    """A proactive name no bridge posts once `until` (epoch seconds) has passed: its words are true only for a while."""
    return proactive_filename(f"expires-at-{int(until):010d}-{ts}", channel, worker)


def is_expired(name, now: "float | None" = None) -> bool:
    """Whether a proactive name carries an end that has passed. Every bridge asks this before it claims a file."""
    m = _EXPIRES_RE.match(Path(name).name)
    return bool(m) and (time.time() if now is None else now) >= int(m.group(1))


def nobody_may_send(name, state_file_path: Path, this_channel: str) -> bool:
    """Whether a bridge must leave a proactive file alone whatever its tag, its address or the owner's activity say:
    its time is over (is_expired), it is about a message that was only read, or that cannot be told, or it is an owner
    notice, which only its own bridge can check. Asked before every claim; the workspace is the activity file's."""
    if is_expired(name):
        return True
    try:
        from .watched_tasks import withheld  # noqa: PLC0415 - it imports this module
    except ImportError:
        from watched_tasks import withheld  # noqa: PLC0415
    state = Path(state_file_path).parent
    return withheld(name, state, state.parent / "tasks", this_channel) is not False


def should_claim_proactive_file(name, state_file_path: Path,
                                this_channel: str) -> bool:
    """Per-FILE claim decision: destination outranks activity routing. A file a pool worker's
    session stamped is its own lane's (`lane_claims_proactive`), never an activity-routed bridge's."""
    if not lane_claims_proactive(name) or nobody_may_send(name, state_file_path, this_channel):
        return False
    dest = proactive_destination(name)
    if dest is not None:
        return dest == this_channel
    return should_claim_proactive(state_file_path, this_channel)


def claims_unless_routed_elsewhere(name, state_file_path: Path, this_channel: str,
                                   body=None, other_bridges_configured: bool = False) -> bool:
    """A bridge's untagged claim. In order: a `.to-<channel>` tag names the bridge;
    a body whose `[channel:]` address is this bridge's kind outranks activity
    routing (Discord has the same override); a RECORDED owner activity on a
    bridge channel routes there; with no record (or a non-bridge one) a lone
    bridge claims, while on a multi-bridge install the deterministic default
    (should_claim_proactive: discord) keeps the file. A worker-stamped file is never a bridge's."""
    if not lane_claims_proactive(name) or nobody_may_send(name, state_file_path, this_channel):
        return False
    dest = proactive_destination(name)
    if dest is not None:
        return dest == this_channel
    if body is not None and body_target_channel(body) == this_channel:
        return True
    try:
        with open(state_file_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        last = activity_bridge(data)
    except (OSError, ValueError, AttributeError):
        last = None
    if last is not None:
        return last == this_channel
    return not other_bridges_configured


def other_bridges_configured(this_channel: str, channels_root) -> bool:
    """Whether any OTHER bridge is installed under `channels_root` (a channel dir
    carrying `.env` or `access.json`, health-check's own evidence)."""
    root = Path(channels_root)
    for channel in sorted(BRIDGE_CHANNELS - {this_channel}):
        base = root / channel
        if (base / ".env").exists() or (base / "access.json").exists():
            return True
    return False


def fallback_claims_name(name, this_channel: str) -> bool:
    """Per-file gate for a channel's catch-all fallback (no activity routing):
    a foreign or unknown .to-<channel> tag is never claimed — an explicit
    destination strands visibly rather than falling into another channel's
    fallback sweep. A worker-stamped file belongs to that worker's lane, never to a sweep."""
    return lane_claims_proactive(name) and proactive_destination(name) in (None, this_channel)


# The [channel:] BODY marker names a channel but IMPLIES a bridge, and that
# implication is what each adapter re-derived — two of them Discord-only.

# Discord snowflake / Matrix room-or-alias / Slack channel id. Anchored whole:
# a substring match would classify `#room:server` off its leading character.
# A Matrix room id that names no server (room version 12): `!` + a SHA-256 in unpadded base64url.
BARE_ROOM = r"![A-Za-z0-9_-]{43}"
_BARE_ROOM_RE = re.compile(BARE_ROOM)
_TARGET_KINDS = (
    ("discord", re.compile(r"\d{17,20}\Z")),
    ("ag2space", re.compile(rf"(?:[!#][^\s:]+:[^\s:]+|{BARE_ROOM})\Z")),
    ("slack", re.compile(r"[CDG][A-Z0-9]{6,}\Z")),
)


def is_bare_room(room) -> bool:
    """Whether `room` is a Matrix room id that names no server, by its exact format."""
    return isinstance(room, str) and bool(_BARE_ROOM_RE.fullmatch(room))


def target_channel_kind(target) -> "str | None":
    """The bridge a resolved `[channel:]` target belongs to, or None.

    None means "not recognised as any bridge's address" — deliberately NOT
    "foreign". See body_claimable_by for why that distinction is load-bearing.

    Telegram is absent by decision, not omission: its bridge DROPS a `[channel:]`
    redirect outright, so classifying a telegram chat id would route the file to
    a bridge guaranteed never to deliver it — the strand this module prevents.
    """
    value = str(target or "").strip()
    for kind, pattern in _TARGET_KINDS:
        if pattern.fullmatch(value):
            return kind
    return None


def body_target_channel(body) -> "str | None":
    """The bridge the body addresses, or None when no redirect will EXECUTE.

    Reads the shared parser's redirect action rather than matching the text: a
    private regex sees `[channel:]` that `[dm-only]` has already disarmed, and
    routing on a disarmed address strands the file at a bridge that will not
    deliver it. Re-deriving the grammar here is the defect this module fixes.
    """
    from result_markers import parse_markers  # noqa: PLC0415 — see module note
    redirect = next(
        (a for a in parse_markers(str(body or "")).actions if a.kind == "redirect"),
        None)
    return target_channel_kind(redirect.value) if redirect is not None else None


def body_claimable_by(body, this_channel: str) -> bool:
    """False only when the body names ANOTHER bridge's address.

    An unrecognised target stays claimable, which is the pre-existing behaviour
    of every body-marker gate and is deliberately not changed here: stranding a
    briefing on a malformed target is a worse failure than delivering it with a
    stray marker line, and it is a separate judgement from this one.
    """
    kind = body_target_channel(body)
    return kind is None or kind == this_channel


def should_claim_proactive_peeked(name, body, state_file_path: Path,
                                  this_channel: str) -> bool:
    """Pre-claim decision for an activity-routed bridge, given the peeked body.

    A body addressed to ANOTHER bridge is never claimed, whatever the tag or
    activity routing says: a claim renames it out of the glob that bridge polls,
    so claim-then-release every pass starves it (#5368). Otherwise the filename
    tag / activity routing decides, and a body addressed to this bridge claims.
    """
    if not body_claimable_by(body, this_channel) or not lane_claims_proactive(name):
        return False
    if should_claim_proactive_file(name, state_file_path, this_channel):
        return True
    return body_target_channel(body) == this_channel and not nobody_may_send(name, state_file_path, this_channel)


def redirect_target_is_foreign(target, this_channel: str) -> bool:
    """Strict form: anything not POSITIVELY this bridge's address is foreign.

    The default destination uses this — an unrecognised target must not fall
    into the default's delivery, or every malformed marker lands in one DM.
    """
    return target_channel_kind(target) != this_channel
