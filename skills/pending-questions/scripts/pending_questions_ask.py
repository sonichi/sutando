"""Queue a pending question to the owner in a conversation he reads, and hold it locally.

The skill's provider-neutral half of an ask, fail-open at every step: (1) the question is
QUEUED as a proactive file — to the task's own conversation only for an owner-tier task
in the owner's own DM (`.to-<bridge>` name + `[channel:]` marker), to the owner's DM on
the task's bridge for any other bridge task, else to the owner's DM on the bridge he was
last active on; a drain delivering the file is what makes it sent; (2) the question and
its queue record are saved to the outbox (`pending_questions_outbox`), atomically; (3) the
macOS notification fires last, and a refusal prints the fix instead of a success. The
room-database adapter builds its row on top of `queue_question`; with no room, `ask_owner`
here is the whole ask and the outbox is the record.

Question and context text is embedded, never interpolated: result markers are
neutralized (`[ file:`), so no text can become a drain action.

A question with a default or options that is bound for AG2 Space is asked as a decision card
instead (`hitl.cards`; guard = ask id). Order: the card is built and its id pre-allocated, the
question is held (outbox, then the caller's row) naming that id, and only then is the card stored
(`create_card`), so no card ever exists without a durable question. A card for a task from the
owner's own AG2 Space DM is posted in that DM, so his click returns to the session that asked.
Once a card exists no text is sent; text is the ask only when the card cannot be built or stored.
Nothing here sees the DM, so the reminder never texts beside a live card. The clicks are
`pending_questions_clicks`'s.

A question with a default or options for an owner-tier task from the owner's own AG2 Space DM,
served with turn context, is a room question instead: the question is held and its row written
first, naming `room question requested`, and the asking agent (core or pool worker) posts it
with `room.question.ask` on that task through its own MCP tool, so its turn journal sees the
task wait and the answer wakes the same task. `room_question_linked` then names the question id
on the row; `room_question_failed` asks it as text. The ask's record (`RoomAsks`: the room, the
owner it was asked of, the task, the exact prompt, the operation id) is kept until the ask is
closed, so an answer is checked against it and a request never linked is looked up by its
operation id. Text is the fallback only once the platform says no question was posted; a request
whose outcome cannot be told stays the ask until a posted question would have expired
(ROOM_QUESTION_TTL_SEC), then it is due again, never silent.
"""
from __future__ import annotations

import glob
import json
import os
import re
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
HERE = Path(__file__).resolve().parent
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import pending_questions_pr as pull
from local_record import new_name, write_text_whole
from sutando_config import resolve_macos_notifications
from pending_questions_outbox import Outbox, Replacements, RoomAsks, one_line_title
from proactive_routing import BRIDGE_CHANNELS, proactive_filename, should_claim_proactive
from result_markers import neutralize_markers
from undelivered_quarantine import quarantine_dir
from util_paths import host_label
from pending_questions_clicks import CARD_RUNTIME, session_asker
import pending_questions_lease as lease_mod

# The only bridge that projects HITL cards (to the owner's DM).
CARD_BRIDGE = "ag2space"
# A live card with no post recorded this long after it was stored gets one text pointer, ever.
CARD_POINTER_GRACE_SEC = 1800
# A pointer claim with no sent mark this old is taken to have died or failed, and is retried.
POINTER_CLAIM_RETRY_SEC = 300
# The most one reminder pass credits a pointer claim: half its window, so no single clock jump
# releases a claim that a live claimant may still be publishing.
POINTER_MAX_STEP_SEC = 150
# A question queued and drained this recently is not re-raised by the reminder.
SENT_QUIET_SEC = 3600
# Grammar of the queue record; the reminder reads it back.
SENT_RE = re.compile(
    r"^\*\*Sent:\*\*\s+queued\s+(?P<where>.*?)\s+via\s+(?P<file>proactive-\S+\.txt)\s+at\s+"
    r"(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\s*$", re.MULTILINE)
# Grammar of a decision-card record; whether the card is live is the HITL store's to say.
CARD_SENT_RE = re.compile(
    r"^\*\*Sent:\*\*\s+card\s+(?P<card>hitl_\S+)\s+for\s+.*?\s+at\s+"
    r"(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\s*$", re.MULTILINE)
# A room question's delivery record: `requested (<operation id>)` until the asker links its id.
ROOM_Q_SENT_RE = re.compile(
    r"^\*\*Sent:\*\*\s+room question\s+(?:requested\s+\((?P<op>[A-Za-z0-9._-]+)\)|(?P<qid>[A-Za-z0-9._:-]{1,128}))"
    r"\s+for\s+.*?\s+at\s+(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\s*$", re.MULTILINE)
QUESTION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
# A requested question not linked this long after it was recorded is looked up by its operation id.
ROOM_QUESTION_LINK_GRACE_SEC = 1800
# The platform's default expiry for a room question; past it the question is due again.
ROOM_QUESTION_TTL_SEC = 86400
# The platform's limits on a room question.
QUESTION_MAX_OPTIONS, QUESTION_PROMPT_MAX, QUESTION_LABEL_MAX = 10, 2000, 120
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MXID_RE = re.compile(r"^@[^\s:]+:[^\s]+$")
# Bridges whose drain honours a `[channel:]` room redirect (telegram drops it).
_ROOM_MARKER_BRIDGES = frozenset({"discord", "slack", "ag2space"})
MACOS_FIX = ("allow notifications for your terminal app under System Settings > "
             "Notifications, or run from a session where osascript is permitted")

# Positive evidence, per bridge, that the task's channel is the owner's own DM.
_DM_EVIDENCE = {
    "ag2space": lambda h: (h.get("channel_kind") or "").strip().lower() == "dm",
    "discord": lambda h: (h.get("guild_name") or "").strip() == "DM"
    and (h.get("channel_name") or "").strip() == "DM",
    "slack": lambda h: (h.get("channel_id") or "").strip().startswith("D"),
    "telegram": lambda h: True,  # the bridge delivers to the owner's chat whatever the id
}


@dataclass
class Destination:
    bridge: Optional[str] = None     # None: the owner's last-active bridge
    channel: Optional[str] = None    # the task's conversation; only an owner DM qualifies
    question: Optional[dict] = None  # the task's room-question facts; only an AG2 Space owner DM


def _iso(now: float) -> str:
    return datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_ask_id(now: float) -> str:
    """Unique per call: the row key, the outbox file, the proactive file stem and the report share it."""
    return new_name("ask", now)


def entry_heading(question: str, now: float) -> str:
    return f"## {_iso(now)} — {one_line_title(question)}"


def question_dict(ask_id: str, question: str, context: Optional[str], asked_at: float,
                  default_action: Optional[str], reason: Optional[str], options, priority: str,
                  asked_by: Optional[str] = None) -> dict:
    """The outbox's `question` record; the store skill's Question dataclass reads the same keys."""
    return {"ask_id": ask_id, "question": question, "context": context, "asked_at": asked_at,
            "default_action": default_action, "reason": reason,
            "options": [list(o) for o in options or ()], "priority": priority or "Medium",
            "asked_by": asked_by}


def published_name(ws: Path, name: str) -> str:
    """`name` as this session publishes it: `result_publish`'s stamp, so a pool worker acting as its
    own agent asks through its own lane; the core's session and any other worker keep `name`."""
    from result_publish import worker_published_path  # noqa: PLC0415
    return worker_published_path(Path(ws) / "results" / name, workspace=Path(ws)).name


def asked_by(ws: Path, name: str) -> Optional[str]:
    """The agent a question published under `name` is asked as; None for the core's own agent."""
    try:
        import connections  # noqa: PLC0415
        return connections.proactive_author_agent(name, Path(ws))
    except Exception:  # noqa: BLE001 — a missing asker never blocks the ask
        return None


def speaker(ws: Path, name: str, host: str) -> str:
    """Who a question published under `name` comes from, as its text names it (the core, or the worker)."""
    try:
        import connections  # noqa: PLC0415
        return connections.proactive_author_phrase(name, host, Path(ws))
    except Exception:  # noqa: BLE001 — an unreadable name never blocks the ask
        from proactive_routing import proactive_worker  # noqa: PLC0415
        return f"a worker on {host}" if proactive_worker(name) else f"the {host} core"


def queued_send(body: str):
    """(proactive file name, epoch) of the entry's queue record; None when it
    carries none or the stamp does not parse (a bad stamp reads as no stamp)."""
    m = SENT_RE.search(body or "")
    if not m:
        return None
    try:
        ts = datetime.strptime(m.group("ts"), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
    return m.group("file"), ts


def card_posted(workspace: Path, card_id: str, manager=None) -> bool:
    """The gateway recorded this live card as posted."""
    state, pj = card_state(workspace, card_id, manager)
    return state == "live" and pj.get("revision", 0) > 0


def sent_at(body: str, workspace: Optional[Path] = None) -> Optional[float]:
    """When the question last reached the owner: a drained file's queue stamp; for a card, the
    gateway's last post (`notified_at`) once it posted one, else the record's stamp."""
    q = queued_send(body)
    if q is not None:
        return q[1]
    r = room_question_sent(body)
    if r is not None:
        return r[2]
    c = card_sent(body)
    if c is None:
        return None
    if workspace is not None:
        state, pj = card_state(workspace, c[0])
        if state == "live" and pj.get("notified_at"):
            return float(pj["notified_at"])
    return c[1]


def card_pointer_body(title: str, host: str) -> str:
    """A pointer to the card, never a decision surface: no options, nothing a reply answers."""
    return (f"[dm-only]\nA question from the {host} core is waiting for you as a decision card in your "
            "AG2 Space DM, and it may not have arrived there.\n\n"
            f"\u201c{' '.join(neutralize_markers(title or '').split())}\u201d\n\n"
            "Open that card to choose; a reply to this message does not answer it.\n")


def _no_pointer(ledger: dict) -> bool:
    """The card was posted, or it is held because it was made for an earlier owner: its title is not the next one's."""
    return ledger.get("revision", 0) > 0 or bool(ledger.get("before_owner"))


def claim_pointer(manager, card_id: str, now: float) -> Optional[str]:
    """Under the HITL store lock, for a live card with no post recorded and no pointer sent: a claim
    already on it is credited this pass and saved (pending_questions_lease), before anything else,
    so every pass counts; it is kept until its lease has run POINTER_CLAIM_RETRY_SEC. A new claim
    (token and a new lease) is stamped only when there is no live claim AND the card is past its
    grace. Returns that token, for the one claimant only."""
    with manager.store.locked():
        req = manager.get(card_id)
        if req is None or req.terminal or _no_pointer(manager.store.projection(card_id)):
            return None
        subject = req.subject or {}
        if subject.get("pointer_sent_at"):
            return None
        if subject.get("pointer_claim"):
            lease = lease_mod.advance(subject.get("pointer_lease"), now, POINTER_MAX_STEP_SEC)
            if lease != subject.get("pointer_lease"):
                subject = {**subject, "pointer_lease": lease}
                req.subject = subject
                manager.store.save(req)
            if not lease_mod.expired(lease, POINTER_CLAIM_RETRY_SEC):
                return None
        if now - req.created_at < CARD_POINTER_GRACE_SEC:
            return None
        token = os.urandom(8).hex()
        req.subject = {**subject, "pointer_claim": token, "pointer_lease": lease_mod.new(now)}
        manager.store.save(req)
        return token


def _pointer_owed(manager, card_id: str, token: str):
    """The live, unposted card this claim still holds; None otherwise. Call under the store lock."""
    req = manager.get(card_id)
    if req is None or req.terminal or (req.subject or {}).get("pointer_claim") != token:
        return None
    return None if _no_pointer(manager.store.projection(card_id)) else req


def mark_pointer_sent(manager, card_id: str, token: str, now: float) -> None:
    """Record the pointer as sent, under the store lock, for the claim that published it. A card
    settled or archived meanwhile is left as it is: saving it would revive a terminal record."""
    with manager.store.locked():
        req = manager.get(card_id)
        if req is not None and not req.terminal and (req.subject or {}).get("pointer_claim") == token:
            req.subject = {**(req.subject or {}), "pointer_sent_at": now}
            manager.store.save(req)


def pointer_target(manager, card_id: str, ws: Path, name: str) -> tuple:
    """(results dir, file name) of a card's pointer: a worker's card points from that worker's own lane,
    as its card was posted; any other from the shared results/."""
    req = manager.get(card_id)
    worker = (getattr(req, "subject", None) or {}).get("by_worker") if req is not None else None
    if not isinstance(worker, str) or not worker:
        return ws / "results", name
    import connections  # noqa: PLC0415
    from proactive_routing import stamp_worker  # noqa: PLC0415
    own = connections.worker_dirs(worker, ws)
    return (own[1] if own else ws / "results"), stamp_worker(name, worker)


def send_card_pointers(questions, workspace: Path, now: Optional[float] = None, manager=None,
                       host: Optional[str] = None) -> list:
    """For each question whose card is live, has no post recorded and is older than
    CARD_POINTER_GRACE_SEC, queue a text pointer to the owner's DM. The pointer is claimed first
    (`claim_pointer`, under the HITL store lock), only the claimant publishes, and then it is
    marked sent (`pointer_sent_at`). A claim with no sent mark whose elapsed-time lease has run
    POINTER_CLAIM_RETRY_SEC (pending_questions_lease)
    (its claimant died or failed to publish) is claimed again and retried: at-least-once, so a
    death between the publish and the sent mark can deliver it twice. Overlapping reminders queue
    one pointer per claim. Just before the file is written the card is re-checked under the store
    lock (still live, unposted, this claim's); the projector records a post only after its send
    returns, so a pointer can still meet a card whose send is in flight — bounded by one projector
    send, and the pointer says only that the card may not have arrived. Never raises:
    [(ask_id, proactive file | error)]."""
    now = time.time() if now is None else now
    out = []
    for q in questions:
        c = card_sent(q.get("body", ""))
        if c is None:
            continue
        try:
            if manager is None:
                from hitl.cards import manager_for  # noqa: PLC0415
                manager = manager_for(Path(workspace))
            token = claim_pointer(manager, c[0], now)
            if token is None:
                continue
            results, name = pointer_target(manager, c[0], Path(workspace),
                                           proactive_filename(f"{q.get('ask_id') or c[0]}-pointer", None))
            with manager.store.locked():  # re-checked and written as one step against the store
                owed = _pointer_owed(manager, c[0], token)
                if owed is None:
                    continue  # posted, settled or re-claimed since the claim: no pointer
                write_proactive(results, name, card_pointer_body(q.get("title", ""), host or host_label()),
                                owed.created_at)  # as old as the card: a next owner is not told its title
            mark_pointer_sent(manager, c[0], token, now)
            out.append((q.get("ask_id"), name))
        except Exception as e:  # noqa: BLE001
            out.append((q.get("ask_id"), f"FAILED — {type(e).__name__}: {e}"))
    return out


def card_sent(body: str):
    """(card id, epoch) of the entry's decision-card record; None without one or with a bad stamp."""
    m = CARD_SENT_RE.search(body or "")
    if not m:
        return None
    try:
        ts = datetime.strptime(m.group("ts"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
    return m.group("card"), ts


def card_state(workspace: Path, card_id: str, manager=None) -> tuple:
    """("live" | "gone" | "unknown", projection): live is a stored card not yet settled; gone is
    no card, or a settled one; unknown is a store that cannot be read."""
    try:
        if manager is None:
            from pending_questions_clicks import manager_for  # noqa: PLC0415
            manager = manager_for(Path(workspace))
        req = manager.get(card_id)
        if req is None or req.terminal:
            return "gone", {}
        return "live", manager.store.projection(card_id)
    except Exception:  # noqa: BLE001
        return "unknown", {}


def card_live(body: str, workspace: Path, manager=None) -> bool:
    """The entry's question is asked by a card that is live, or that the store cannot rule out."""
    c = card_sent(body)
    return c is not None and card_state(workspace, c[0], manager)[0] != "gone"


def drained(results_dir: Path, name: str) -> bool:
    """A queued file some drain took: neither the file, any claim of it (`.sending`,
    `.sending.<pid>`) nor a parked copy in the undelivered/ quarantine remains."""
    if not name.startswith("proactive-"):
        return False
    p = Path(results_dir) / name
    # one scan recognises the live file and its claims together, so a transient retry that
    # renames a claim back to the live name between two checks cannot read as delivered
    for d, hit in ((Path(results_dir), lambda n: n == name or n.startswith(p.stem + ".sending")),
                   (quarantine_dir(Path(results_dir)), lambda n: n.startswith(p.stem))):
        try:  # scandir raises where glob() reads an unreadable directory as empty; fail closed
            with os.scandir(d) as it:
                if any(hit(e.name) for e in it):
                    return False
        except FileNotFoundError:
            continue
        except OSError:
            return False  # an uninspectable claim or quarantine is not evidence of delivery
    return not p.exists()


def asked_recently(body: str, results_dir: Path, now: Optional[float] = None,
                   within: float = SENT_QUIET_SEC) -> bool:
    """Queued within `within` AND drained; or a decision-card record whose card is still live. An
    undrained file is not a delivery (the reminder's own contract), so that entry stays due; a live
    card is the question's one surface, so the reminder never texts beside it. A card that is gone
    leaves the entry due."""
    q = queued_send(body)
    if q is None:
        r = room_question_sent(body)
        if r is not None:
            # Linked or not, it is the ask until a posted question would have expired: no text beside it.
            return (time.time() if now is None else now) - r[2] < ROOM_QUESTION_TTL_SEC
        c = card_sent(body)
        # A live card (or one the store cannot rule out) is the ask: never text beside it.
        return c is not None and card_state(Path(results_dir).parent, c[0])[0] != "gone"
    name, ts = q
    if (time.time() if now is None else now) - ts >= within:
        return False
    return drained(results_dir, name)


def destination_from_task(text: str, workspace: Optional[Path] = None) -> Destination:
    """Where the task's bridge should put the question. The task's own channel
    only for an owner-tier task in the owner's DM; any other bridge task goes to
    the owner's DM on that bridge; a non-bridge source (voice, chat, cron) yields
    the default. Headers come only from an attested shape, so a body line cannot
    supply a missing tier or DM field; unattested, the verdict is the owner's DM."""
    from task_envelope import attested_task_headers  # noqa: PLC0415
    h = attested_task_headers(text, workspace).headers
    source = (h.get("source") or "").strip()
    if source not in BRIDGE_CHANNELS:
        return Destination()
    tier = (h.get("access_tier") or "").strip().lower()
    channel = (h.get("channel_id") or h.get("source_room_id") or h.get("chat_id") or "").strip()
    if tier == "owner" and channel and _DM_EVIDENCE[source](h):
        facts = room_question_facts(h, text) if source == CARD_BRIDGE else None
        return Destination(bridge=source, channel=channel, question=facts)
    return Destination(bridge=source)


def asking_task(text: str, workspace: Optional[Path] = None) -> dict:
    """The task a question comes from, as its card keeps it: `task` (this host's id) and, when the server
    serves the task, `platform_task` and the `task_room` it is in. Attested headers only, so no line of
    the body can name another task; an id of any other shape is left out."""
    from task_envelope import attested_task_headers  # noqa: PLC0415
    h = attested_task_headers(text, workspace).headers
    own, tid, room = ((h.get(k) or "").strip() for k in ("id", "task_id", "channel_id"))
    out = {"task": own} if _TASK_ID_RE.match(own) else {}
    if out and (h.get("source") or "").strip() == CARD_BRIDGE and room and _TASK_ID_RE.match(tid):
        out.update(platform_task=tid, task_room=room)
    return out


def room_question_facts(h: dict, text: str) -> Optional[dict]:
    """What a room question on this task needs, or None: the broker task and generation, the owner
    who sent it, and where it was asked. Only a task served with turn context carries the rule
    naming its own task id, so only there does the asker's journal see the task wait."""
    tid = (h.get("task_id") or "").strip()
    gen = (h.get("execution_generation") or "").strip()
    owner = (h.get("user_id") or "").strip()
    if not (_TASK_ID_RE.match(tid) and gen.isdigit() and int(gen) >= 1 and _MXID_RE.match(owner)):
        return None
    if f"top-level `task_id` `{tid}`" not in text:
        return None
    msg = (h.get("source_message_id") or "").strip() or None
    return {"task_id": tid, "execution_generation": int(gen), "owner": owner, "reply_to": msg,
            "thread_root": (h.get("thread_root") or "").strip() or msg}


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


#: 128 random bits per ask, as hex: no word a client looks for in a choice's id can come out of it.
MARK_RE = re.compile(r"[0-9a-f]{32}")


def marked_ids(default_action: Optional[str], options, mark: str) -> dict:
    """{choice id as sent: as the asker knows it}: each carries `mark`, which the server returns unchanged and
    nobody sees, so the card is told from any other with the same words. `approve` stays as it is, since the
    phone asks for a second tap only under that very id. ValueError when no other choice can carry the mark."""
    ids = {aid if aid == "approve" else f"{aid}.{mark}": aid for aid, _ in card_actions(default_action, options)}
    if set(ids) <= {"approve"}:
        raise ValueError("Approve is its only choice, so nothing can carry this ask's mark")
    return ids


def room_question_call(ask_id: str, question: str, context: Optional[str], default_action: Optional[str],
                       reason: Optional[str], options, dest: Destination, mark: str) -> dict:
    """The `room.action.execute` call that asks this question on the task: Approve (the default)
    first, then the options, each button `Label: what it does`; ValueError when it cannot be one."""
    facts = dest.question or {}
    if dest.bridge != CARD_BRIDGE or not dest.channel or not facts:
        raise ValueError("not an owner DM task served with turn context")
    choices = card_choices(default_action, options)
    if not choices or len(choices) > QUESTION_MAX_OPTIONS:
        raise ValueError(f"{len(choices)} choices; a room question takes 1 to {QUESTION_MAX_OPTIONS}")
    buttons = [{"id": aid, "label": _clip(f"{label}: {what}" if what else label, QUESTION_LABEL_MAX)}
               for aid, (label, what) in zip(marked_ids(default_action, options, mark), choices)]
    # No row link: a question never sends the owner to edit a row.
    prompt = _clip(card_message(question, context, default_action, reason, options), QUESTION_PROMPT_MAX)
    # Left out, the server takes free text as wanted and the card offers a field for it.
    args = {"prompt": prompt, "options": buttons, "target_members": [facts["owner"]], "answerable_by": "targets",
            "allow_free_text": False}
    for key in ("reply_to", "thread_root"):
        if facts.get(key):
            args[key] = facts[key]
    return {"action": "room.question.ask", "room_id": dest.channel, "task_id": facts["task_id"],
            "execution_generation": facts["execution_generation"], "operation_id": f"pq-{ask_id}",
            "arguments": args}


def room_question_sent(body: str):
    """(question id or None, operation id or None, epoch) of a room-question record; None without one.
    A linked record carries the question id; a requested one only the operation id."""
    m = ROOM_Q_SENT_RE.search(body or "")
    if not m:
        return None
    try:
        ts = datetime.strptime(m.group("ts"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
    return m.group("qid"), m.group("op"), ts


def proactive_body(question: str, context: Optional[str], host: str,
                   dest: Destination, link: Optional[str] = None, intro: Optional[str] = None,
                   asker: Optional[str] = None, choices=(), reason: Optional[str] = None):
    """(body, routed): routed is True when a `[channel:]` redirect leads the body.
    `link` is the row's address, kept out of the body (it unfurls as a card); `intro` is one
    extra paragraph the store adds the first time; `asker` names who asks (default the core).
    `choices` are the (label, what) pairs a card would have offered, listed so a text ask is whole."""
    routed = dest.bridge in _ROOM_MARKER_BRIDGES and bool(dest.channel)
    who = neutralize_markers(asker) if asker else f"the {host} core"
    lines = [f"[channel: {dest.channel}]" if routed else "[dm-only]",
             f"Question for you from {who} — it needs your word:", "",
             neutralize_markers(question).strip()]
    if context and context.strip():
        lines += ["", neutralize_markers(context).strip()]
    if choices:
        if reason and reason.strip():
            lines += ["", f"Why {neutralize_markers(choices[0][0])}: {neutralize_markers(reason).strip()}"]
        lines += [""] + [f"- {neutralize_markers(label)}: {neutralize_markers(what)}" if what
                         else f"- {neutralize_markers(label)}" for label, what in choices]
        lines += ["", "Reply here with the one you choose."]
    else:
        lines += ["", "Reply here."]
    body = "\n".join(lines) + "\n"
    if intro and intro.strip():
        body += "\n" + neutralize_markers(intro).strip() + "\n"
    return body, routed


def wants_card(default_action: Optional[str], options) -> bool:
    return bool((default_action or "").strip()) or any(str(a).strip() for a, _ in options or ())


def card_reaches_owner(dest: Destination, ws: Path) -> bool:
    """A card is projected only by the AG2 Space gateway, to the owner's DM: the question must be
    bound there (its task's bridge, else the bridge the owner was last active on)."""
    if dest.bridge:
        return dest.bridge == CARD_BRIDGE
    return should_claim_proactive(Path(ws) / "state" / "last-owner-activity.json", CARD_BRIDGE)


def card_choices(default_action: Optional[str], options) -> list:
    """(label, consequence) per button: with a default, the row's order (Approve first, carrying it);
    options alone are the buttons exactly as given, with no Approve the asker never proposed."""
    from pending_questions_store import ordered_options  # noqa: PLC0415
    if (default_action or "").strip():
        return ordered_options(default_action, options)
    return [(str(a).strip(), str(b).strip()) for a, b in options or () if str(a).strip()]


def card_actions(default_action: Optional[str], options) -> list:
    """(id, label) per button; `approve` only for the Approve that carries a proposed default."""
    has_default = bool((default_action or "").strip())
    return [("approve" if has_default and i == 0 else f"option-{i}", label)
            for i, (label, _) in enumerate(card_choices(default_action, options))]


def card_consequences(default_action: Optional[str], options) -> dict:
    """{action id: what it does}, kept on the card so a click reports the exact consequence."""
    return {aid: what for (aid, _), (_, what) in zip(card_actions(default_action, options),
                                                    card_choices(default_action, options))}


def card_room(dest: Destination) -> str:
    """The room a card is posted in: the task's own conversation, which `destination_from_task`
    names only for an owner-tier AG2 Space DM; empty (the gateway's owner DM) otherwise."""
    return (dest.channel or "") if dest.bridge == CARD_BRIDGE else ""


def card_message(question: str, context: Optional[str], default_action: Optional[str],
                 reason: Optional[str], options, link: Optional[str] = None,
                 intro: Optional[str] = None) -> str:
    parts = [question.strip()]
    if context and context.strip():
        parts.append(context.strip())
    if reason and reason.strip() and (default_action or "").strip():
        parts.append(f"Why Approve: {reason.strip()}")
    parts.append("\n".join(f"{label}: {what}" if what else label
                           for label, what in card_choices(default_action, options)))
    if link:
        parts.append(f"Or set its Status on the row: {link}")
    if intro and intro.strip():
        parts.append(intro.strip())
    return "\n\n".join(parts)


def card_asker(ws: Path, ask_id: str, dest: Destination, host: str) -> tuple:
    """(who, by_worker, asked_by) for a card this session asks: a pool worker acting as its own agent
    asks as itself, so its lane posts the card in its own DM; the core's session asks as the core."""
    from proactive_routing import proactive_worker  # noqa: PLC0415
    name = published_name(ws, proactive_filename(ask_id, dest.bridge))
    worker = proactive_worker(name) or ""
    if not worker:
        return "", "", None
    return speaker(ws, name, host), worker, asked_by(ws, name)


def card_has_lane(worker: str, room: str, ws: Path) -> bool:
    """Whether one of `worker`'s serving lanes posts its card bound for `room` (`worker_lane.card_lane`)."""
    from worker_lane import card_lane  # noqa: PLC0415
    return card_lane(worker, room, ws) is not None


def note_has_lane(worker: str, room: str, ws: Path) -> bool:
    """Whether one of `worker`'s serving lanes claims its text note bound for `room` (`worker_lane.note_lane`)."""
    from worker_lane import note_lane  # noqa: PLC0415
    return note_lane(worker, room, ws) is not None


def build_card(ask_id: str, question: str, context: Optional[str], host: str,
               default_action: Optional[str], reason: Optional[str], options,
               link: Optional[str] = None, intro: Optional[str] = None, room: str = "",
               who: str = "", by_worker: str = "", asker: str = "", task: Optional[dict] = None,
               about: Optional[dict] = None, replaces: Optional[str] = None):
    """The question's card, built but not stored, with its id already allocated. `by_worker` names the
    pool worker whose own agent asks it; only that worker's lane posts it. `asker` is the session that
    sends it (`session_asker`), the one `clicks` hands the answer to. `task` is
    `asking_task`'s record; without it the card names no task, as every card made before it was kept.
    `about` is the pull request it asks about (`pending_questions_pr.about`), if any, and `replaces`
    the ask id of the question it takes the place of."""
    from hitl.cards import choice_request, new_id  # noqa: PLC0415
    subject = {"ask_id": ask_id, "choices": card_consequences(default_action, options)}
    if by_worker:
        subject["by_worker"] = by_worker
    if asker:
        subject["asker"] = asker
    subject.update(task or {}, **({"about": about} if about else {}), **({"replaces": replaces} if replaces else {}))
    return choice_request(
        card_message(question, context, default_action, reason, options, link, intro),
        card_actions(default_action, options), ask_id, subject,
        runtime=CARD_RUNTIME, title=f"Question from {who or f'the {host} core'}",
        device={"id": f"{CARD_RUNTIME}:{ask_id}", "name": host}, req_id=new_id(), room=room)


def write_proactive(results: Path, name: str, body: str, written: Optional[float] = None) -> Path:
    """Publish atomically: a drain claims proactive-*.txt on sight. `written`: the file's time, when the text is about
    something older, so that the gateway judges it by that time."""
    path = Path(results) / name
    if written is None:
        return write_text_whole(path, body)
    staged = write_text_whole(path.with_name(f".{name}.staged"), body)
    os.utime(staged, (written, written))
    os.replace(staged, path)
    return path


def notify_macos(text: str) -> tuple:
    """(ok, fix). A refused or failed osascript names the fix; it never claims ok.
    (None, None) when notifications.macos is off: nothing was attempted."""
    if not resolve_macos_notifications():
        return None, None
    esc = text.replace("\\", "\\\\").replace('"', '\\"')[:200]
    try:
        r = subprocess.run(["osascript", "-e",
                            f'display notification "{esc}" with title "Sutando"'],
                           capture_output=True, text=True, timeout=15)
    except (FileNotFoundError, OSError):
        return False, "osascript not found on PATH (not macOS, or a bare PATH); " + MACOS_FIX
    except subprocess.TimeoutExpired:
        return False, "osascript did not return within 15s; " + MACOS_FIX
    if r.returncode != 0:
        err = " ".join((r.stderr or "").split())[:120]
        return False, f"osascript exit {r.returncode} ({err or 'no stderr'}); {MACOS_FIX}"
    return True, None


def queue_question(question: str, context: Optional[str] = None, task_file: Optional[str] = None,
                   workspace: Optional[Path] = None, host: Optional[str] = None, now: Optional[float] = None,
                   link: Optional[str] = None, intro: Optional[str] = None,
                   default_action: Optional[str] = None, reason: Optional[str] = None,
                   options=(), priority: str = "Medium", manager=None, kind: Optional[str] = None,
                   pr: Optional[str] = None, replaces: Optional[str] = None) -> dict:
    """Hold the question in the outbox, naming how it is asked: by a card built here (a default or
    options, bound for AG2 Space) but NOT yet stored — the caller writes its row, then calls
    `create_card` — or by the proactive file, queued here. Nothing raises past here: `card_error`
    says why a card was not used, `send_error` why no file was queued, `outbox_error` why no
    record was saved — and a caller with a store must not write its row without `outbox`.
    `manager` is the HITL store handle (tests); None uses the workspace's."""
    from workspace_default import resolve_workspace  # noqa: PLC0415 — heavy loader
    ws = Path(workspace) if workspace else resolve_workspace(migrate=False)
    host = host or host_label()
    now = time.time() if now is None else now
    ask_id = new_ask_id(now)
    out = {"ask_id": ask_id, "heading": entry_heading(question, now), "workspace": str(ws), "host": host,
           "bridge": None, "channel": None, "where": None, "proactive_file": None, "send_error": None,
           "card": None, "card_error": None, "room_question": None, "question_error": None,
           "sent_line": None, "undeliverable": None, "outbox": None, "outbox_error": None,
           "question": question_dict(ask_id, question, context, now, default_action, reason, options, priority)}
    dest, task, about = Destination(), {}, pull.about(kind, pr)
    out.update(about=about, asker=session_asker(), replaces=replaces)
    if task_file:
        try:
            text = Path(task_file).read_text(encoding="utf-8")
            dest, task = destination_from_task(text, ws), asking_task(text, ws)
        except (OSError, UnicodeDecodeError) as e:
            out["send_error"] = f"task file unreadable ({e}); queued for the owner's DM instead"
    if wants_card(default_action, options) and dest.question:
        if _ask_in_room(out, question, context, default_action, reason, options, dest, link, now):
            return out
    card = None
    if wants_card(default_action, options) and card_reaches_owner(dest, ws):
        try:
            who, by_worker, agent = card_asker(ws, ask_id, dest, host)
            if by_worker and not card_has_lane(by_worker, card_room(dest), ws):
                raise LookupError(f"no serving lane of worker {by_worker} reaches "
                                  f"{card_room(dest) or 'the owner DM'}, so no lane would post it")
            if by_worker:
                out["question"]["asked_by"] = agent
            card = build_card(ask_id, question, context, host, default_action, reason, options, link, intro,
                              card_room(dest), who=who, by_worker=by_worker, asker=out["asker"],
                              task=task, about=about, replaces=replaces)
        except Exception as e:  # noqa: BLE001 — asked as text below
            out["card_error"] = f"{type(e).__name__}: {e}"
    if card is not None:
        out["bridge"], out["where"] = CARD_BRIDGE, f"{CARD_BRIDGE} {card.room or 'owner-dm'} (decision card)"
        out["sent_line"] = f"**Sent:** card {card.id} for {out['where']} at {_iso(time.time())}"
        try:
            out["outbox"] = str(Outbox(ws).save(out["question"], out["sent_line"], now))
        except Exception as e:  # noqa: BLE001 — no durable question: no card either; asked as text
            out["outbox_error"] = f"outbox: {type(e).__name__}: {e}"
            out["card_error"] = "the question could not be held, so no card names it"
            card = None
        else:
            out["card"], out["_card"], out["_manager"] = card.id, card, manager
            out["_text"] = (dest, link, intro)
            return out
    _ask_by_text(out, question, context, host, dest, link, intro)
    if out["outbox"] is None and out["outbox_error"] is None:
        try:
            out["outbox"] = str(Outbox(ws).save(out["question"], out["sent_line"], now))
        except Exception as e:  # noqa: BLE001 — reported; the caller must not proceed as if held
            out["outbox_error"] = f"outbox: {type(e).__name__}: {e}"
    return out


def _ask_in_room(out: dict, question, context, default_action, reason, options, dest: Destination,
                 link, now: float) -> bool:
    """Hold the question as a room question the asking agent posts: its call, then the request
    record and the held question. False (with `question_error`) leaves the ask to the card or text."""
    ws = Path(out["workspace"])
    try:
        mark = secrets.token_hex(16)
        call = room_question_call(out["ask_id"], question, context, default_action, reason, options, dest, mark)
        name = published_name(ws, proactive_filename(out["ask_id"], dest.bridge))
        out["question"]["asked_by"] = asked_by(ws, name)
        RoomAsks(ws).save(out["question"], dest.channel, call["operation_id"], link, now,
                          owner=dest.question["owner"], task_id=call["task_id"],
                          prompt=call["arguments"]["prompt"], options=call["arguments"]["options"],
                          mark=mark, choices=marked_ids(default_action, options, mark),
                          about=out["about"] or None, asker=out["asker"], replaces=out["replaces"])
    except Exception as e:  # noqa: BLE001 — asked as a card or text instead
        out["question_error"] = f"{type(e).__name__}: {e}"
        return False
    where = f"{CARD_BRIDGE} {dest.channel}"
    sent = f"**Sent:** room question requested ({call['operation_id']}) for {where} at {_iso(time.time())}"
    try:
        out["outbox"] = str(Outbox(ws).save(out["question"], sent, now))
    except Exception as e:  # noqa: BLE001 — no durable question: not asked in the room either
        RoomAsks(ws).delete(out["ask_id"])
        out["outbox_error"] = f"outbox: {type(e).__name__}: {e}"
        out["question_error"] = "the question could not be held, so it was not asked in the room"
        return False
    out.update(bridge=CARD_BRIDGE, channel=dest.channel, where=f"{where} (room question)", sent_line=sent,
               room_question=call)
    return True


#: A refused or lost call does not show that no card was posted: the server keeps no record to ask.
MAYBE_A_CARD = "This may already be on screen as a card."


def held_room_ask(ws: Path, ask_id: str) -> dict:
    rec = RoomAsks(ws).get(ask_id)
    if rec is None:
        raise LookupError(f"no room question {ask_id} is waiting to be linked here")
    return rec


def room_question_linked(workspace, ask_id: str, question_id: str, now: Optional[float] = None,
                         operation: Optional[str] = None, created_by: Optional[str] = None) -> dict:
    """The asker posted it: hold the question again naming its id, flagged `redeliver`, so its row
    takes this record (the caller's reconcile, or the next one), and name the id on the ask's own
    record, which is kept for the answer, with the operation that posted it and its creator (the
    caller's proof). Raises on an unknown ask or id, or one linked to another."""
    ws = Path(workspace)
    if not isinstance(question_id, str) or not QUESTION_ID_RE.match(question_id):
        raise ValueError(f"question id {question_id!r} is not [A-Za-z0-9._:-]{{1,128}}")
    rec = held_room_ask(ws, ask_id)
    if rec.get("question_id") not in (None, question_id):
        raise ValueError(f"{ask_id} is already room question {rec['question_id']}")
    now = time.time() if now is None else now
    sent = f"**Sent:** room question {question_id} for {CARD_BRIDGE} {rec['room']} at {_iso(now)}"
    out = {"ask_id": ask_id, "question": rec["question"], "sent_line": sent, "question_id": question_id,
           "where": f"{CARD_BRIDGE} {rec['room']} (room question)", "outbox": None, "outbox_error": None}
    if rec.get("question_id") is None:
        out["outbox"] = str(Outbox(ws).save(rec["question"], sent, redeliver=True))
        if rec.get("replaces"):  # before it is linked: an answer can take its record from then on
            Replacements(ws).save(ask_id, rec["replaces"], rec.get("asker") or "")
        RoomAsks(ws).link(ask_id, question_id, operation, created_by)
    return out


def room_question_failed(workspace, ask_id: str, why: str, host: Optional[str] = None) -> dict:
    """The asker could not post it: ask it as text in the same DM, as the asker, and hold the
    question again naming that file (`card_to_text`). The text's last line tells the owner that a card
    may be there too. Raises on an unknown ask, or a posted one."""
    ws = Path(workspace)
    rec = held_room_ask(ws, ask_id)
    if rec.get("question_id"):
        raise ValueError(f"{ask_id} was posted as room question {rec['question_id']}; it is not asked again as text")
    q = rec["question"]
    out = {"ask_id": ask_id, "heading": entry_heading(q.get("question", ""), float(q.get("asked_at") or 0)),
           "workspace": str(ws), "host": host or host_label(), "bridge": None, "channel": None, "where": None,
           "proactive_file": None, "send_error": None, "card": None,
           "maybe_card": True, "card_error": f"room question not confirmed ({' '.join(str(why or 'no reason given').split())[:200]})",
           "sent_line": None, "undeliverable": None, "outbox": None, "outbox_error": None, "question": q}
    if rec.get("texted_at"):
        raise ValueError(f"{ask_id} was already asked as text; nothing changed")
    card_to_text(out, Destination(bridge=CARD_BRIDGE, channel=rec["room"]), rec.get("link"),
                 MAYBE_A_CARD, as_session=True)
    RoomAsks(ws).texted(ask_id, time.time())
    return out


def _ask_by_text(out: dict, question, context, host, dest, link, intro, as_session: bool = True) -> None:
    """`as_session` False keeps the core's name: a question first asked by the core's card stays the core's."""
    from proactive_routing import proactive_worker  # noqa: PLC0415
    ws, name, who, err = Path(out["workspace"]), None, None, None
    try:
        name = proactive_filename(out["ask_id"], dest.bridge)
        if as_session:
            name = published_name(ws, name)
            out["question"]["asked_by"] = asked_by(ws, name)
            who = speaker(ws, name, host)
    except Exception as e:  # noqa: BLE001 — the question is still recorded
        err = f"{type(e).__name__}: {e}"
    q = out.get("question") or {}
    default_action, options = q.get("default_action"), q.get("options") or ()
    choices = card_choices(default_action, options) if wants_card(default_action, options) else []
    reason = q.get("reason") if (default_action or "").strip() else None
    body, routed = proactive_body(question, context, host, dest, link, intro, who, choices, reason)
    out["bridge"], out["channel"] = dest.bridge, dest.channel if routed else None
    out["where"] = (f"{dest.bridge} {dest.channel}" if routed else
                    f"{dest.bridge} owner-dm" if dest.bridge else "owner-dm (last-active bridge)")
    out["card"] = None
    worker = proactive_worker(name or "") if err is None and as_session else ""
    if worker and not note_has_lane(worker, dest.channel if routed else "", ws):
        # A note no lane claims would sit in results/ unsent: nothing is queued.
        out["undeliverable"] = (f"no serving lane of worker {worker} reaches {out['where']}, "
                                "so nothing was queued")
        err = f"UNDELIVERABLE: {out['undeliverable']}"
        print(f"pending_questions_ask: {out['ask_id']} {err}", file=sys.stderr)
    if err is None:
        try:
            write_proactive(ws / "results", name, body)
            out["proactive_file"] = name
        except Exception as e:  # noqa: BLE001 — the question is still recorded
            err = f"{type(e).__name__}: {e}"
    if err is not None:
        out["send_error"] = err
    if out["proactive_file"]:
        out["sent_line"] = f"**Sent:** queued {out['where']} via {out['proactive_file']} at {_iso(time.time())}"
    else:
        out["sent_line"] = f"**Sent:** FAILED — {out['send_error']} at {_iso(time.time())}"


CARD_STORED, CARD_NOT_STORED, CARD_UNKNOWN, NO_CARD = "stored", "not stored", "unknown", "no card"


def create_card(out: dict, link: Optional[str] = None) -> str:
    """Store the card `queue_question` built, after the caller made the question durable. Returns
    stored | not stored | unknown, or no card for a question asked as text. A failed store whose
    card file is there (a save that raised after its rename) is stored; one that cannot be checked
    is unknown, and is kept as the card too. Only a card provably absent falls back to text."""
    card, manager = out.pop("_card", None), out.pop("_manager", None)
    dest, queued_link, intro = out.pop("_text", (Destination(), None, None))
    link = link or queued_link  # the row's own link once it was written, not the one guessed before
    if card is None:
        return NO_CARD
    from hitl.cards import manager_for  # noqa: PLC0415
    try:
        manager = manager or manager_for(Path(out["workspace"]))
        if (card.subject or {}).get("replaces"):  # first: once stored it can be posted, answered and archived
            Replacements(Path(out["workspace"])).save(out["ask_id"], card.subject["replaces"],
                                                       card.subject.get("asker") or "", card.id)
        manager.create(card)
        out["card_outcome"] = CARD_STORED
        return CARD_STORED
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
    try:
        present = manager is not None and manager.get(card.id) is not None
    except Exception as e:  # noqa: BLE001
        out["card_outcome"] = CARD_UNKNOWN
        out["card_note"] = f"card {card.id}: store failed ({err}) and could not be checked ({e})"
        return CARD_UNKNOWN
    if present:
        out["card_outcome"] = CARD_STORED
        out["card_note"] = f"card {card.id}: the store reported {err}, but the card is there"
        return CARD_STORED
    out["card_outcome"] = CARD_NOT_STORED
    out["card_error"] = f"card {card.id} not stored ({err})"
    # A worker's card falls back to that worker's own text; the core's to the core's.
    card_to_text(out, dest, link, intro, as_session=bool((card.subject or {}).get("by_worker")))
    return CARD_NOT_STORED


def card_to_text(out: dict, dest, link, intro, as_session: bool = False) -> None:
    """The definite-failure fallback: the text goes first, to the question's own destination with
    its link; then the question is held again, flagged `redeliver`, naming that file, until its
    row carries the same record (the caller's rewrite, or the next reconcile's replay). A death
    before the hold leaves a record naming an absent card, which the reminder reads as due: text
    again, never silence."""
    q = out["question"]
    _ask_by_text(out, q["question"], q.get("context"), out["host"], dest, link, intro, as_session=as_session)
    try:
        out["outbox"] = str(Outbox(Path(out["workspace"])).save(q, out["sent_line"], redeliver=True))
    except Exception as e:  # noqa: BLE001
        out["outbox_error"] = f"outbox: delivery record not rewritten ({type(e).__name__}: {e})"


def ask_owner(question: str, context: Optional[str] = None, urgency: str = "live",
              task_file: Optional[str] = None, workspace: Optional[Path] = None,
              host: Optional[str] = None, now: Optional[float] = None,
              default_action: Optional[str] = None, reason: Optional[str] = None,
              options=(), priority: str = "Medium", kind: Optional[str] = None, pr: Optional[str] = None) -> dict:
    """The whole ask with no room store: queue, hold in the outbox, notify."""
    out = queue_question(question, context, task_file, workspace, host, now, None, None,
                         default_action, reason, options, priority, kind=kind, pr=pr)
    create_card(out)
    out.update({"record": f"outbox {out['outbox']}" if out["outbox"] else None,
                "db_error": out["outbox_error"] or "no room database store", "link": None,
                "macos": None, "macos_fix": None})
    if urgency == "live":
        out["macos"], out["macos_fix"] = notify_macos(f"Question: {question}")
    return out


def answer_in_words_rule(question_id: str = "<its question_id>") -> str:
    """What the agent does when the owner writes an answer instead of tapping: one command, run before the
    work, says each next step, so a tap and the words never both count and neither is lost."""
    return ("If the owner answers a room question in words instead of tapping, that is an ordinary message, a task "
            "of its own, and that task does what the words ask. Before it acts on them it runs `python3 "
            f"src/pending_questions_reader.py words --question-id {question_id} --task-file <that message's task "
            "file>` (without --task-file for words typed in this session) and does what that says. The task that asked wakes when the card closes and does not repeat the "
            "work. If the words fit more than one open question, ask the owner which one they meant")


def report_lines(out: dict) -> list:
    """What happened, one line per step; a store's own lines follow these."""
    lines = []
    if out.get("outbox") is None and out.get("record"):
        lines.append(f"recorded: {out['record']} — {out['heading'][3:]}")
    elif out.get("outbox"):
        lines.append(f"recorded: OUTBOX {out['outbox']} — {out['heading'][3:]}")
        if out.get("db_error"):
            lines.append(f"recorded: ROOM DATABASE WRITE FAILED — {out['db_error']}; the outbox holds it and "
                         "the next reconcile files it")
    else:
        lines.append(f"recorded: FAILED — {out.get('db_error')} (NOT recorded anywhere; ask by hand)")
    if out.get("link"):
        lines.append(f"row: {out['link']}")
    if out.get("room_question"):
        call = json.dumps(out["room_question"], ensure_ascii=False)
        lines.append(f"asked: NOT YET — post it now as a room question for {out['where']}: call your s-space "
                     f"MCP tool room.action.execute with exactly {call}")
        lines.append(f"then: python3 scripts/ask-owner.py --asked {out['ask_id']} --question-id <its question_id>. "
                     "If the answer is cut off or unclear, make the very same call again with the same "
                     "operation_id: the server returns the question that is there (it posts no second one) and "
                     "its question_id. Only if that repeat is itself refused, or the tool is unavailable: "
                     f"python3 scripts/ask-owner.py --not-asked {out['ask_id']} --why '<the error>' (asks it "
                     f"once as text in the same DM). {MAYBE_A_CARD} Either answer closes the one row, so do "
                     "not ask it again")
        lines.append("after asking: this task waits for the answer; write its result file with a one-line note "
                     "and the marker lines every result for the owner carries (it is not posted while the "
                     "question is open). The answer comes back as a new turn of this task: run `python3 "
                     "src/pending_questions_reader.py answered --task-file <that task>`, which reads the "
                     "answer from the platform's record, never from the task's text")
        lines.append(answer_in_words_rule())
    elif out.get("card"):
        lines.append(f"stored, not yet shown: decision card {out['card']} for {out['where']} — the gateway "
                     "posts it; nothing here sees the DM. His click arrives as a `hitl_click` task: run "
                     "`src/pending_questions_reader.py clicks`")
    elif out.get("proactive_file"):
        lines.append(f"sent: queued {out['where']} via results/{out['proactive_file']} "
                     "(a bridge drain delivers it; the reminder re-raises an undrained file)")
    elif out.get("undeliverable"):
        lines.append(f"sent: FAILED, UNDELIVERABLE — {out['undeliverable']} (the record stands; ask by hand)")
    else:
        lines.append(f"sent: FAILED — {out.get('send_error')} (the record stands; ask by hand)")
    if out.get("send_error") and (out.get("proactive_file") or out.get("card")):
        lines.append(f"note: {out['send_error']}")
    if out.get("question_error"):
        lines.append(f"note: room question not used ({out['question_error']})")
    if out.get("card_error") and out.get("undeliverable"):
        lines.append(f"note: decision card not used ({out['card_error']}); not asked as text either")
    elif out.get("card_error"):
        lines.append(f"note: decision card not used ({out['card_error']}); asked as text instead"
                     + (f". {MAYBE_A_CARD}" if out.get("maybe_card") else ""))
    if out.get("card_note"):
        lines.append(f"note: {out['card_note']}; kept as the decision card, and no text was sent")
    if out.get("macos") is True:
        lines.append("macos: notification sent")
    elif out.get("macos") is False:
        lines.append(f"macos: FAILED — {out.get('macos_fix')}")
    return lines
