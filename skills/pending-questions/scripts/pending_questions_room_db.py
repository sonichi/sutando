#!/usr/bin/env python3
"""The room-database adapter for owner pending questions — the single reader and writer
core reaches through the manifest's `pending_questions_store` declaration.

`room_store(workspace)` is the discovery, kept at this edge: the room capability (the
`room-commons` skill, else its `room-collab` alias, in the workspace's skills then the
repo's) and the owner's DM room and agent identity from the gateway's own reading
(the primary connection's `state/owner-routing[.<instance>].json`, an `AG2SPACE_USER_ID` /
`AG2_MATRIX_USER_ID` identity winning); `serve` acts through the connection serving the room's
server. It returns a pending_questions_store.RoomDbStore whose client runs this
file's `serve`, or None and the reason when anything is missing.

`gather(workspace)` is READ-ONLY — it writes no file, not even the history marker — and
lists each ask id in exactly one bucket, by precedence: a terminal or locally closed row is
done; a complete open row waits (in the room); an open row with no body is stood in for by
its held entry; a held entry with no row waits (not yet in the room), or is done when closed
locally; a local close naming neither is `pending_close`. `unavailable: True` and `done: None`
when the room cannot be read — never a zero. `reconcile_pass(workspace)` is the explicit pass
(outbox replay, local closes, stale marks, the transitional legacy ingest, the history
backfill, retiring the unclicked card of a row closed without `resolve`); `ask_owner` queues
and holds its new question before room work, then reconciles after its row is confirmed, and
writes no row when
the outbox could not hold the question; a confirmed row commits the history marker BEFORE
its outbox entry is deleted, and keeps the entry when that commit fails. `resolve` closes
the row (committing the history marker first when the row is in view and the marker is not;
a marker that cannot be written leaves the row open and records the close locally), else
records the closure locally for the next reconcile — only for a question held in the outbox,
or in outage mode once a row of this workspace was ever confirmed; an unknown id with neither
is refused and changes no count; a question's decision card is retired with it. `clicks` and
`ack_click` hand each card click to one consumer (`pending_questions_clicks`). `remind` is the
reminder.

`serve` answers one pending_questions_store.DbClient request (JSON on stdin) over
one connection to the room's databases document, writing only the DATABASE.md
shapes through the client's own put_database / put_row_body.
"""
from __future__ import annotations

import argparse
import contextlib
from contextlib import nullcontext, suppress
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
HERE = Path(__file__).resolve().parent
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import pending_questions_ask as core_ask
import pending_questions_clicks as cards
import pending_questions_room_question as room_q
from pending_questions_ended import replaceable, withdraw_ended
from pending_questions_outbox import RoomAnswers, RoomAsks, RoomChoices, RoomClosers
from pending_questions_outbox import (Outbox as HeldRecords, local_closes, mark_room_introduced,
                                      mark_store_used, room_introduced, store_history)
from pending_questions_store import (DB_SCHEMA, INCOMPLETE, OPEN_RAW, TERMINAL, GuardFailed, Outbox, Question,
                                     RoomDbStore, ScriptDbClient, StoreError, click_token, effective_status,
                                     host_suffix, outbox_items, reconcile_pending, row_id, safe_body,
                                     waiting_item, write_question)
from ag2space_links import database_link
from local_record import iso
from workspace_default import status_path
from owner_room_access import agent_identity, capability_scripts, channel_credentials, owner_dm, owner_routing
from owner_room_access import resolve_credentials as _credentials

# The skill directories that provide the room capability, canonical name first.
CAPABILITY_SKILLS = ("room-commons", "room-collab")
CLIENT_MODULE = "room_collab_client.py"
CLI_MODULE = "room_collab.py"
GAP = 1024
SETTLE_SEC = 1.0
ROOM_KEY = "PENDING_QUESTIONS_ROOM"
# The collab service URL; set, it overrides the capability's own resolution (an outage rehearsal).
URL_KEY = "PENDING_QUESTIONS_COLLAB_URL"
# `resolve`'s answer when the room saw the row and refused the close (closed already, no such row).
REFUSED_PREFIX = "room database: not changed"
# The journal's only proof that an Action was not applied.
JOURNAL_FAILED = frozenset({"failed"})
# What an ask's own record must carry before any question is bound to it.
ASK_FACTS = ("room", "owner", "prompt", "operation_id")
# The platform's longest question expiry, plus a day: past it no record of an ask is needed.
ROOM_ASK_KEEP_SEC = 8 * 86400


def skill_scripts(workspace: Path) -> Optional[Path]:
    return capability_scripts((Path(workspace) / "skills", REPO / "skills"), CAPABILITY_SKILLS,
                              (CLIENT_MODULE, CLI_MODULE))


def manifest_config(key: str) -> str:
    """This skill's manifest `config[key]`, stripped; empty when unset or unreadable."""
    try:
        cfg = json.loads((HERE.parent / "manifest.json").read_text(encoding="utf-8"))
        return str((cfg.get("config") or {}).get(key) or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""


def configured(key: str, environ) -> str:
    """One config value by the documented precedence (skills/MANIFEST.md): env, then this
    skill's manifest `config`; the CLI tier is the caller's own argument."""
    return (environ.get(key) or "").strip() or manifest_config(key)


def configured_room(workspace: Path, environ) -> str:
    """The room holding the database: env, then this skill's manifest config, then
    this host's state/pending-questions-room; empty means the owner DM."""
    room = configured(ROOM_KEY, environ)
    if not room:
        try:
            room = status_path("pending-questions-room", Path(workspace)).read_text(encoding="utf-8").strip()
        except OSError:
            room = ""
    return room


def db_link(room: str, db: str) -> Optional[str]:
    """The database's page in the room, as the app opens it; None when origin or room is unusable."""
    try:
        return database_link(room, db)
    except ValueError:
        return None


def room_store(workspace: Path, environ=None, timeout: float = 90.0, collab_url: Optional[str] = None):
    """(RoomDbStore, where) when the capability, the room and an identity all
    resolve; (None, why not) otherwise. The room is the configured one, else the owner DM.
    `collab_url` is the CLI tier of PENDING_QUESTIONS_COLLAB_URL (then env, then manifest)."""
    from util_paths import host_label
    env = os.environ if environ is None else environ
    scripts = skill_scripts(workspace)
    if scripts is None:
        return None, f"no room capability installed ({' or '.join(CAPABILITY_SKILLS)})"
    routing = owner_routing(workspace)
    shared = configured_room(workspace, env)
    room = shared or owner_dm(routing)
    if not room:
        return None, "no owner DM room known (state/owner-routing.json has no owner_dm)"
    user = agent_identity(routing, env)
    if not user:
        return None, "no agent identity to sign database writes with"
    url_override = (collab_url or "").strip() or configured(URL_KEY, env)
    argv = [sys.executable, str(Path(__file__).resolve()), "serve", "--room", room,
            "--user-id", user, "--skill-scripts", str(scripts)]
    if url_override:
        argv += ["--collab-url", url_override]
    client = ScriptDbClient(argv, timeout, session_argv=argv + ["--session"],
                            backoff_path=status_path("pending-questions-db-backoff.json", Path(workspace)))
    return RoomDbStore(client, label=f"the owner's {'room' if shared else 'DM room'} {room}",
                       lock=status_path("pending-questions-db.lock", Path(workspace)), host=host_label(),
                       link=db_link(room, DB_SCHEMA["id"])), room


# ---- the reader -------------------------------------------------------------------

def _unavailable(ws: Path, reason: str, store) -> dict:
    return {"waiting": outbox_items(ws), "done": None, "pending_close": local_closes(ws)[1], "unavailable": True,
            "reason": reason, "link": getattr(store, "link", None), "store": getattr(store, "label", None),
            "notes": [f"ROOM DATABASE UNAVAILABLE ({reason}); the count is unknown"]}


def _pending_note(ids: list) -> list:
    return [f"{len(ids)} local close(s) await the row they name: {', '.join(ids)}"] if ids else []


def _held_snapshot(ws: Path) -> tuple:
    """(every held ask id, {ask id: waiting item} of the held questions still open) — one read."""
    return {e["ask_id"] for e in HeldRecords(ws).entries()}, {it["ask_id"]: it for it in outbox_items(ws)}


def reconcile_pass(workspace: Path, environ=None, manager=None) -> dict:
    """The explicit pass: {"flushed", "closed", "moved", "retired", "errors"}; without a store, one error."""
    from util_paths import host_label
    ws = Path(workspace)
    store, where = room_store(ws, environ)
    if store is None:
        return _room_question_pass(ws, {"flushed": [], "closed": [], "moved": [], "retired": [],
                                        "errors": [f"room database: not used ({where})"]})
    try:
        out = reconcile_pending(store, ws, host_label())
    except Exception as e:  # noqa: BLE001
        return _room_question_pass(ws, {"flushed": [], "closed": [], "moved": [], "retired": [],
                                        "errors": [f"{type(e).__name__}: {e}"]})
    out["retired"] = []
    try:
        _retire_closed_cards(ws, store, manager, out["retired"])
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"decision cards: {type(e).__name__}: {e}")
    return _room_question_pass(ws, out, manager)


def _room_question_pass(ws: Path, out: dict, manager=None) -> dict:
    """The pass's room-question part: requested questions never linked are looked up, confirmed
    answers still held are applied, and then questions that need no answer any more are withdrawn.
    `out["room_questions"]` lists what changed; a failure is an error."""
    try:
        out["room_questions"] = [f"{a}: {msg}" for a, verdict, msg in reconcile_room_asks(ws) if verdict != "waiting"]
        out["room_questions"] += [f"{r['ask_id']}: {r['message']}" for r in apply_room_answers(ws)]
    except Exception as e:  # noqa: BLE001
        out.setdefault("room_questions", [])
        out["errors"].append(f"room questions: {type(e).__name__}: {e}")
    try:
        done, errors = withdraw_ended(ws, _close_for_good, manager)
        out["room_questions"] += done
        out["errors"] += errors
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"questions no longer needed: {type(e).__name__}: {e}")
    return out


def _close_for_good(ws: Path, ask_id: str, why: str) -> tuple:
    """Close a withdrawn question's row: (whether this closed it, message, whether nothing is left to do). A
    close recorded here that no row has yet stays as it is, with its own reason."""
    if ask_id in HeldRecords(ws).closes():
        return False, f"{ask_id} is closed already; the next reconcile applies it to the row", True
    ok, msg = _close_row(ws, ask_id, "Resolved", {"how": "superseded", "why": why})
    return ok, msg, ok or msg.startswith(REFUSED_PREFIX)


def _retire_closed_cards(ws: Path, store, manager, gone: list) -> None:
    """Retire each unclicked card whose row was closed without `resolve` (in the database), appending
    to `gone` as it goes; a clicked card is left to `clicks`, which settles it stale."""
    from hitl.schema import STATUS_PENDING  # noqa: PLC0415
    manager = manager or cards.manager_for(ws)
    live = [r for r in manager.active() if r.runtime == cards.CARD_RUNTIME and r.status == STATUS_PENDING]
    if not live:
        return
    status = {e["ask_id"]: e["status"] for e in store.entries()}  # one room read, before any cancel
    for req in live:
        ask_id = (req.subject or {}).get("ask_id") or req.guard
        note = "Answered" if status.get(ask_id) == "Answered" else ""
        if ask_id and status.get(ask_id) in TERMINAL and cards.cancel_if_pending(manager, req.id, *([note] if note else [])):
            gone.append(req.id)


def gather(workspace: Path, environ=None) -> dict:
    """`_gather`, where each question asked on a card also names it (`question_id`), and `words_rule` says what
    to do when the owner answers one of those in words."""
    g = _gather(workspace, environ)
    for item in g["waiting"]:
        sent = core_ask.room_question_sent(item.get("body") or "")
        if sent and sent[0]:
            item["question_id"] = sent[0]
    if any(item.get("question_id") for item in g["waiting"]):
        g["words_rule"] = core_ask.answer_in_words_rule("<the room question named above>")
    return g


def _gather(workspace: Path, environ=None) -> dict:
    """{"waiting", "done", "pending_close", "unavailable", "reason", "link", "notes", "store"}, each
    ask id in ONE bucket (the precedence in the module doc): this host's rows first, then the
    outbox's held questions whose id no row already placed (marked not yet in the room);
    `pending_close` names local closes with no row and no held entry. The outbox is read before
    the rows and again after, and the two reads are joined: a held question another process
    files between them is in one of the reads, never in neither. READ-ONLY, as the contract
    says: a read writes nothing, so a row seen here is history only once `reconcile_pass`
    records it. Without a store: the outbox, and why — an outage (`unavailable`) when a row of
    this workspace was ever confirmed, a measurement when none was."""
    ws = Path(workspace)
    store, where = room_store(ws, environ)
    if store is None:
        if store_history(ws):
            return _unavailable(ws, f"room database not reachable ({where}), though it was used before", None)
        done, pending = local_closes(ws)
        return {"waiting": outbox_items(ws), "done": len(done), "pending_close": pending, "unavailable": False,
                "reason": None, "link": None, "store": None,
                "notes": [f"room database: not used ({where}); listing the local outbox only"] + _pending_note(pending)}
    notes, rows, done, placed = [], [], 0, set()
    try:
        closing = HeldRecords(ws).closes()  # closed by the owner while the room was unreachable
        in_outbox, held = _held_snapshot(ws)
        seen = set()
        for e in store.entries():
            seen.add(e["ask_id"])
            if e["status"] in TERMINAL or e["ask_id"] in closing:
                done += 1
                placed.add(e["ask_id"])
            elif not e["incomplete"]:
                rows.append(waiting_item(e["ask_id"], e["title"], e["body"], e["asked_at"], True, e["priority"]))
                placed.add(e["ask_id"])
            # an open row with no body yet: its held entry (below) stands in for it
    except Exception as e:  # noqa: BLE001
        return _unavailable(ws, f"{type(e).__name__}: {e}", store)
    after_ids, after = _held_snapshot(ws)
    in_outbox |= after_ids
    held.update(after)
    rows += [held[a] for a in sorted(held) if a not in placed]
    done += sum(1 for a in closing if a not in seen and a in in_outbox)  # held, closed locally, no row yet
    pending = sorted(a for a in closing if a not in seen and a not in in_outbox)
    return {"waiting": rows, "done": done, "pending_close": pending, "unavailable": False, "reason": None,
            "link": store.link, "notes": notes + _pending_note(pending), "store": store.label}


def waiting(workspace: Path) -> list:
    return gather(workspace)["waiting"]


def count(workspace: Path) -> dict:
    g = gather(workspace)
    return {"open": None if g["unavailable"] else len(g["waiting"]), "done": g["done"],
            "pending_close": len(g["pending_close"]), "unavailable": g["unavailable"], "reason": g["reason"]}


def local_close_allowed(ws: Path, ask_id: str) -> tuple:
    """(allowed, why): a local close stands in for the row only when the outbox holds the ask
    (the row is not born yet) or a row of this workspace was ever confirmed (outage mode). No row can
    be looked up then, so an id that is no whole ask id is refused: its close would wait for ever."""
    if any(e["ask_id"] == ask_id for e in HeldRecords(ws).entries()):
        return True, "held in the outbox"
    if store_history(ws):
        if not WHOLE_ASK_ID_RE.match(ask_id):
            return False, f"{ask_id!r} is not a whole ask id; {LIST_PRINTS_IT}"
        return True, "outage mode: a room row was confirmed here before"
    return False, f"no held question {ask_id} and no room row was ever confirmed here; nothing to close"


HOW_CLOSED = {"chat": "answered in chat, no button pressed", "superseded": "superseded, no answer given",
              "expired": "expired, no answer given"}
NOTE_IN_DM = "with a note in the DM"
WHY_MAX = 120
ANSWERED_IN_CHAT = cards.ANSWERED_IN_CHAT
#: A retired card's first line, by how its question was closed; any other reason is the caller's `why`.
CARD_CLOSED = {"chat": "Answered in chat", "expired": "Closed, no answer needed: it expired"}


def _redacted(text) -> str:
    from chat_redaction import redact_chat_body  # noqa: PLC0415
    return " ".join(redact_chat_body(str(text)).split())


def _card_room(manager, ask_id: str) -> Optional[str]:
    """The room of the question's live card, None when no card names one."""
    return next((r.room for r in manager.active() if r.runtime == cards.CARD_RUNTIME
                 and ((r.subject or {}).get("ask_id") or r.guard) == ask_id and r.room), None)


def answer_text(answer, store_room: Optional[str] = None) -> Optional[str]:
    """The Answer cell for a close: the pressed option's label, the owner's typed words if there were
    any and the question's room is the one this store's rows live in (else only that a note is in the
    DM), and when it was answered (UTC). A close with no button (`how`: chat, superseded, expired, else the
    asking agent's own) says so. None when `answer` is None."""
    if answer is None:
        return None
    if isinstance(answer, str):
        return answer
    how = answer.get("how")
    if how == "chat" and answer.get("chose"):
        return f"{ANSWERED_IN_CHAT}{answer['chose']}"
    if not answer.get("label"):
        said = HOW_CLOSED.get(how, "closed by the asking agent, no button pressed")
        if answer.get("reason") and store_room and answer.get("room") == store_room:
            return f"{said}. {_redacted(answer['reason'])}"   # another room's reason stays on its card
        return f"{said}. {answer['why']}" if answer.get("why") else said
    at = answer.get("at")
    when = f" — answered {time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(float(at)))}" \
        if isinstance(at, (int, float)) and not isinstance(at, bool) else ""
    from chat_redaction import redact_chat_body  # noqa: PLC0415
    words = " ".join(redact_chat_body(str(answer.get("words") or "")).split())
    note = ""
    if words:
        note = f' — "{words}"' if store_room and answer.get("room") == store_room else f" — {NOTE_IN_DM}"
    return f"{answer['label']}{when}{note}"


def _close_locally(ws: Path, ask_id: str, status: str, why: str, basis: Optional[str] = None,
                   answer: Optional[str] = None) -> tuple:
    """`basis` given: the caller has the row in view, so the gate is not asked."""
    if basis is None:
        allowed, basis = local_close_allowed(ws, ask_id)
        if not allowed:
            return False, f"not recorded: {basis} ({why})"
    try:
        p = HeldRecords(ws).close(ask_id, status, note=why, answer=answer or "")
    except Exception as e:  # noqa: BLE001
        return False, f"UNRECORDED: {why}; and the local close record failed ({type(e).__name__}: {e})"
    return True, f"recorded locally as {status} in {p} ({why}; {basis}); the next reconcile applies it to the row"


def _question_named(manager, given: str) -> tuple:
    """(ask id, why not) for what a close was given. A decision card's id and this computer's row key are
    turned into their question's ask id, from the card's record and the key itself; one of these that
    names no question here is (None, why). Any other id is returned as it is."""
    from util_paths import host_label  # noqa: PLC0415
    if given.startswith("hitl_"):
        try:
            req = manager.get(given)
        except Exception as e:  # noqa: BLE001
            return None, f"{given!r} is a card's id, and its record cannot be read ({type(e).__name__})"
        ask = ((req.subject or {}).get("ask_id") or req.guard) if req and req.runtime == cards.CARD_RUNTIME else None
        return (ask, "") if ask else (None, f"{given!r} is a card's id, and no question's card here has it")
    if given.startswith((ROW_PREFIX, "qh-")):
        key, _, suffix = given.partition("~")
        ask = key[len(ROW_PREFIX):] if key.startswith(ROW_PREFIX) else ""
        if not WHOLE_ASK_ID_RE.match(ask) or ("~" in given and suffix != host_suffix(host_label())):
            return None, f"{given!r} is a row's id, and names no question of this computer"
        return ask, ""
    return given, ""


def resolve(workspace: Path, ask_id: str, status: str, manager=None, answer=None, how: Optional[str] = None,
            chose: Optional[str] = None, why: Optional[str] = None) -> tuple:
    """`_close_row`, then the question's decision card is retired once the row is closed (or recorded
    closed) or the room refuses the close, so no later click can read as a decision. The row's Answer
    cell says what closed it: `answer` ({label, at, words, room}: the option pressed), else `how` (chat,
    superseded, expired) or that the asking agent closed it with no button. `chat` is refused while the
    question's card can still be tapped, or when a tap already answered it. `chose` (an option's id or exact
    label of the live card; implies `chat`) only records and shows it, as "Answered in chat: <label>" on the
    row and the closed card: an unknown one is refused with nothing changed, and nothing is carried out.
    `why` is a short reason for a close that answers nothing, shown on the closed card, and on the row only
    when the question's room is the room the rows live in.
    The id of the question's card or row will do for `ask_id`."""
    reason = " ".join((why or "").split())
    if reason and (how == "chat" or chose or answer is not None or status == "Answered"):
        return False, "not closed: --why is for a close with no answer; nothing changed"
    if len(reason) > WHY_MAX:
        return False, f"not closed: --why takes at most {WHY_MAX} characters; nothing changed"
    manager = manager or cards.manager_for(workspace)
    ask_id, why = _question_named(manager, ask_id)
    if ask_id is None:
        return False, f"not closed: {why}; {LIST_PRINTS_IT}. Nothing changed"
    label = None
    if chose:
        if how not in (None, "chat") or answer is not None:
            return False, "not closed: --chose goes with --how chat only; nothing changed"
        how = "chat"
    if how == "chat" and (why := _card_decides(Path(workspace), ask_id)):
        return False, why
    if chose:
        # The card closes first, under the store lock, so a tap and these words never both count.
        label, why = cards.close_with_choice(manager, ask_id, chose)
        if label is None:
            return False, f"not closed: {why}"
    ok, msg = _close_row(workspace, ask_id, status,
                         answer if answer is not None
                         else {"how": how, **({"chose": label} if label else {}),
                               **({"reason": reason, "room": _card_room(manager, ask_id)} if reason else {})})
    if label and not ok:
        return False, (f"the card is closed as “{ANSWERED_IN_CHAT}{label}” but the row was not written: {msg}; "
                       "run the same command again to finish")
    if ok or msg.startswith(REFUSED_PREFIX):
        try:
            note = f"Closed, no answer needed: {_redacted(reason)}" if reason else CARD_CLOSED.get(how, "")
            if status == "Answered" and how != "chat":
                label_given = answer.get("label") if isinstance(answer, dict) else None
                note = f"Answered: {_redacted(label_given)}" if label_given else "Answered"
            gone = cards.retire_cards(manager, ask_id, note)
        except Exception as e:  # noqa: BLE001 — the row's close stands; a live card is only reported
            msg += f"; its decision card could not be retired ({type(e).__name__}: {e})"
        else:
            if gone:
                msg += f"; decision card {', '.join(gone)} retired"
    return ok, msg


# The server says NOT_FOUND for a room the caller is not in, as it does for a question that does not exist.
NOT_SEEN = "this agent cannot see the chat that question was asked in"
ANSWER_THERE = "Ask the owner to tap the card, or to answer in that chat"


def _card_decides(ws: Path, ask_id: str) -> str:
    """Why words in the chat cannot close this ask yet, by the server's record of its card; '' when they can,
    or when it has no card or no record that can be read."""
    rec = RoomAsks(ws).get(ask_id) or {}
    qid = rec.get("question_id")
    if not qid:
        return ""
    state, rcpt, _ = room_q.inspect_question(ws, rec["room"], qid)
    if state == room_q.ABSENT:
        return f"not closed: {NOT_SEEN}, so its card may still be open. {ANSWER_THERE}"
    if state != room_q.FOUND:
        return ""
    if rcpt["status"] == "pending":
        return ("not closed: its card can still be tapped. First run `python3 src/pending_questions_reader.py words "
                f"--question-id {qid}` (with `--task-file <file>` when the owner's message is a task) and do what it says")
    if rcpt["status"] == "answered":
        return (f"not closed as answered in chat: a tap answered question {qid} first, and the task that asked "
                "acts on it")
    return ""


def _close_row(workspace: Path, ask_id: str, status: str, answer=None) -> tuple:
    """(closed, message): the row's Closed cell takes `status` (Answered or Resolved) after a
    reconcile files any held question; a store that cannot be written leaves a local close
    record instead. A row in view before the history marker was ever committed commits it
    first; when that fails the row is left open and the close is recorded locally — the
    evidence outlives the capability either way. A row the store knows and refuses (closed
    already, no such row) is not changed and nothing is recorded. Never reopens a closed row."""
    from util_paths import host_label
    ws = Path(workspace)
    store, where = room_store(ws)
    text = answer_text(answer, where if store is not None else None)
    if store is None:
        return _close_locally(ws, ask_id, status, f"room database: not used ({where})", answer=text)
    try:
        with getattr(store, "operation", nullcontext)():
            reconcile_pending(store, ws, host_label())
            if not store_history(ws) and store.status_of(ask_id) is not None:
                try:
                    Outbox(ws).commit_history(ask_id)
                except StoreError as e:
                    return _close_locally(ws, ask_id, status, f"room database: left open — {e}", "its row is in view",
                                          answer=text)
            store.close(ask_id, status, answer=text)
            return True, f"room database: {ask_id} -> {status} in {store.where(ask_id)}"
    except GuardFailed as g:
        if not g.current and any(e["ask_id"] == ask_id for e in Outbox(ws).entries()):
            return _close_locally(ws, ask_id, status, "its held entry has no row yet", answer=text)
        return False, f"{REFUSED_PREFIX} — {type(g).__name__}: {g}"
    except Exception as e:  # noqa: BLE001
        return _close_locally(ws, ask_id, status, f"room database unreachable ({type(e).__name__}: {e})", answer=text)


def _redeliver_now(ws: Path, store, out: dict) -> None:
    """After a card fallback the held entry (flagged redeliver) names the text. In order: commit the
    store history (a row of this workspace exists), rewrite the landed row, then release the hold —
    the order `Outbox.flush` keeps. Any step that fails keeps the hold for the next reconcile, so
    the question is never missing from an offline count."""
    if store is None or not out["record"] or str(out["record"]).startswith("outbox "):
        return
    q = Question.from_dict(out["question"])
    try:
        Outbox(ws).commit_history(q.ask_id)
    except StoreError as e:
        out["history_error"] = f"{e}; the hold stays until a reconcile commits it"
        return
    try:
        store.redeliver(q, out["sent_line"])
        if out["outbox"]:
            Outbox(ws).delete(q.ask_id)
            out["outbox"] = None
    except Exception as e:  # noqa: BLE001 — the held entry stays: the next reconcile rewrites the row
        out["db_error"] = f"row delivery record not rewritten yet ({type(e).__name__}: {e}); held for reconcile"


class _PassCloser:
    """The store side of one clicks pass: one connection and one read of the rows for all its clicks.
    `settled` gives the verdict of every click whose question is closed already; a call closes one row.
    The reconcile (outbox replay, stale marks) runs at most once, and only for a click whose row needs
    it: a backlog held in the outbox does not stand between a tap and its close."""

    def __init__(self, ws: Path):
        self.ws, self.store, self.where, self.rows = ws, None, "", {}
        self.down, self.reconciled, self._op = None, False, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        op, self._op = self._op, None
        shut = getattr(getattr(self.store, "client", None), "shut", None)
        if shut is not None:
            shut()  # first: a call the pass gave up on must not start another request
        if op is not None:
            op.__exit__(None, None, None)
        cards.wait_for_left_behind(5)

    def settled(self, claims: dict) -> dict:
        """{hitl_id: (stale | closed, message)} for {hitl_id: (ask_id, claim token)}, from local close
        records and one read of the rows; a click whose question is open or unknown is left out."""
        closed = HeldRecords(self.ws).closes()
        out = {h: (cards.STALE, f"{REFUSED_PREFIX} — recorded here as {closed[a]['status']} already")
               for h, (a, _) in claims.items() if a in closed}
        # Under the pass's own limit, so the store gives up by itself before the pass gives up on it.
        self.store, self.where = room_store(self.ws, timeout=cards.PASS_DEADLINE_SEC * 0.8)
        if self.store is None:
            self.down = f"room database not used ({self.where}); the owner's Status cannot be checked"
            return out
        try:
            op = getattr(self.store, "operation", nullcontext)()
            op.__enter__()
            self._op = op
            self.rows = {e["ask_id"]: e for e in self.store.entries()}
        except Exception as e:  # noqa: BLE001
            self.down = f"room database unreachable ({type(e).__name__}: {e})"
            return out
        for hitl_id, (ask_id, token) in claims.items():
            row = self.rows.get(ask_id)
            if hitl_id not in out and row and row["status"] in TERMINAL:
                current = {"status": row["owner_status"] or "Open", "closed": row["status"]}
                out[hitl_id] = refused_click(ask_id, current, lambda row=row: row["click_token"], token,
                                            f"its row is closed ({row['status']})")
        return out

    def _reconcile(self) -> None:
        from util_paths import host_label
        self.reconciled = True
        try:
            reconcile_pending(self.store, self.ws, host_label())
        except Exception as e:  # noqa: BLE001 — the close below says what the store answers
            print(f"pending-questions clicks: reconcile failed ({type(e).__name__}: {e})", file=sys.stderr)

    def __call__(self, ws: Path, ask_id: str, token: str, answered=None) -> tuple:
        if self.down:
            return cards.DEFERRED, f"deferred: {self.down}"
        row = self.rows.get(ask_id)
        if not self.reconciled and (row is None or row["stale"] or row["incomplete"]):
            self._reconcile()
        return _close_for_click(ws, ask_id, token, answered, (self.store, self.where))


def _close_for_click(ws: Path, ask_id: str, token: str, answered=None, opened=None) -> tuple:
    """(closed | stale | deferred, message) for a click claim. Only the room itself can say the
    owner's Status is open, so there is no local fallback: anything it cannot verify defers.
    `opened`: the pass's own (store, where), already read; without it one is opened and reconciled."""
    from util_paths import host_label
    store, where = opened or room_store(ws)
    if store is None:
        return cards.DEFERRED, f"deferred: room database not used ({where}); the owner's Status cannot be checked"
    try:
        with getattr(store, "operation", nullcontext)():
            if opened is None:
                reconcile_pending(store, ws, host_label())
            if not store_history(ws) and store.status_of(ask_id) is not None:
                Outbox(ws).commit_history(ask_id)
            store.close(ask_id, "Answered", require_open=True, token=token,
                        answer=answer_text(answered, where) if answered else None)
            return cards.CLOSED, f"room database: {ask_id} -> Answered in {store.where(ask_id)}"
    except GuardFailed as g:
        return refused_click(ask_id, g.current, lambda: store.click_token_of(ask_id), token,
                             f"{type(g).__name__}: {g}")
    except Exception as e:  # noqa: BLE001
        return cards.DEFERRED, f"deferred: room database unreachable ({type(e).__name__}: {e})"


def refused_click(ask_id: str, current: dict, row_token, token: Optional[str], why: str) -> tuple:
    """(closed | stale | deferred, message) for a click claim whose row did not take an open close:
    `current` is the row's cells by Status name, `row_token()` reads its click mark."""
    if current.get("status") in TERMINAL:  # the owner's own answer wins, whatever any mark says
        return cards.STALE, f"{REFUSED_PREFIX} — the owner set {current['status']} — {why}"
    if not current:
        return cards.DEFERRED, f"deferred: {ask_id} has no row in the room yet"
    try:
        ours = bool(token) and row_token() == token
    except Exception as e:  # noqa: BLE001
        return cards.DEFERRED, f"deferred: the row's click mark cannot be read ({type(e).__name__}: {e})"
    if ours:
        return cards.CLOSED, f"room database: {ask_id} closed earlier by this claim"
    return cards.STALE, f"{REFUSED_PREFIX} — {why}"


def clicks(workspace: Path, manager=None, now=None, caller=None) -> list:
    """The owner's clicks on the calling session's own decision cards, each handed over as an actionable
    choice once, and again only after an unacked lease (pending_questions_clicks); the row closes through this adapter."""
    with _PassCloser(Path(workspace)) as closer:
        return cards.clicks(Path(workspace), closer, manager, now, caller)


def due_clicks(workspace: Path, manager=None, now=None, caller=None) -> list:
    return cards.due_clicks(Path(workspace), manager, now, caller)


def held_clicks(workspace: Path, manager=None, now=None, caller=None) -> list:
    return cards.held_clicks(Path(workspace), manager, now, caller)


def open_cards(workspace: Path, manager=None, caller=None) -> list:
    return cards.open_cards(Path(workspace), manager, caller)


def unhanded_clicks(workspace: Path, manager=None, caller=None) -> list:
    return cards.unhanded_clicks(Path(workspace), manager, caller)


def stuck_clicks(workspace: Path, manager=None) -> Optional[str]:
    return cards.stuck_holder(manager or cards.manager_for(Path(workspace)))


def ack_click(workspace: Path, ask_id: str, token: str, manager=None) -> tuple:
    return cards.ack_click(Path(workspace), ask_id, token, manager)


def ack_event(workspace: Path, event_id: str, manager=None, caller=None) -> tuple:
    return cards.ack_event(Path(workspace), event_id, manager, caller)


def ack_acted(workspace: Path, ask_id: str, manager=None, caller=None) -> tuple:
    """(done, message): this session acted on the tap from its message. The card is settled and the row's
    close is recorded here, with no store call; the next reconcile writes it to the row."""
    ws = Path(workspace)

    def record(c: dict) -> tuple:
        text = answer_text({"label": c["label"], "at": c["tapped_at"], "words": c["words"], "room": c["room"]})
        return _close_locally(ws, ask_id, "Answered", "acted on as a message", answer=text)
    return cards.settle_acted(ws, ask_id, record, manager, caller)


# ---- the ask ----------------------------------------------------------------------

def question_to_replace(workspace: Path, given: str, manager=None) -> tuple:
    """(ask id, '') of the waiting question a new one is to take the place of, or (None, why not). It has to be one
    this session asked; the id of its card or row will do."""
    ws = Path(workspace)
    manager = manager or cards.manager_for(ws)
    ask_id, why = _question_named(manager, given)
    if ask_id is not None and not replaceable(ws, ask_id, manager):
        ask_id, why = None, f"{given!r} is no card or room question of this session that still waits for an answer"
    return ask_id, why and f"{why}; {LIST_PRINTS_IT}"


def ask_owner(question: str, context: Optional[str] = None, urgency: str = "live",
              task_file: Optional[str] = None, workspace: Optional[Path] = None,
              host: Optional[str] = None, now: Optional[float] = None, store=None,
              default_action: Optional[str] = None, reason: Optional[str] = None,
              options=(), priority: str = "Medium", kind: Optional[str] = None,
              pr: Optional[str] = None, replaces: Optional[str] = None) -> dict:
    """Hold (core), row, card or text, bounded reconcile, notify — each step reported, none raising.
    `store` is this adapter's store; None leaves the question in the outbox. No outbox record,
    no row: the question is still queued to the owner, and the report says it was not held. A
    confirmed row commits the store-history marker, then releases its outbox entry; a marker
    that cannot be written keeps the entry (`history_error` says so). The queued introduction
    marks only itself."""
    from util_paths import host_label
    from workspace_default import resolve_workspace  # noqa: PLC0415 — heavy loader
    ws = Path(workspace) if workspace else resolve_workspace(migrate=False)
    host = host or host_label()
    rec = None
    intro = None
    if store is not None and not room_introduced(ws):
        intro = (f"All my questions for you are kept in the Pending questions database in {store.label}; "
                 "open it any time from that room. Questions are sent to you as they come up, not on a schedule.")
    link = getattr(store, "link", None) if store is not None else None
    out = core_ask.queue_question(question, context, task_file, ws, host, now, link, intro,
                                  default_action, reason, options, priority, kind=kind, pr=pr, replaces=replaces)
    out.update({"reconcile": rec, "record": None, "db_error": out["outbox_error"], "link": link,
                "macos": None, "macos_fix": None, "history_error": None})
    if (out["proactive_file"] or out["card"]) and intro:
        try:
            mark_room_introduced(ws, out["ask_id"])
        except OSError as e:
            out["send_error"] = f"{type(e).__name__}: {e}"
    with getattr(store, "operation", nullcontext)():
        if out["outbox"] is None:
            out["db_error"] = f"{out['outbox_error']}; the room was NOT written (no durable record to replay)"
        else:
            q = Question.from_dict(out["question"])
            w = write_question(q, store, out["sent_line"])
            out["link"], out["db_error"] = w.link or link, w.db_error
            if w.complete:
                out["record"] = store.where(q.ask_id)
                try:
                    mark_store_used(ws, q.ask_id)
                    Outbox(ws).delete(q.ask_id)
                    out["outbox"] = None
                except OSError as e:  # the entry stays: local evidence a later outage can be read from
                    out["history_error"] = f"{type(e).__name__}: {e}"
            else:
                out["record"] = f"outbox {out['outbox']}"
        # only now: the outbox, and the row when it landed, name the card
        if core_ask.create_card(out, link=out["link"]) == core_ask.CARD_NOT_STORED:
            _redeliver_now(ws, store, out)
        if out["record"] is not None and out["outbox"] is None:
            try:
                rec = reconcile_pending(store, ws, host)
            except Exception as e:  # noqa: BLE001
                rec = {"flushed": [], "closed": [], "moved": [], "errors": [f"{type(e).__name__}: {e}"]}
    out["reconcile"] = rec
    if urgency == "live":
        out["macos"], out["macos_fix"] = core_ask.notify_macos(f"Question: {question}")
    return out


def _reconcile_now(ws: Path, out: dict) -> None:
    """Apply a re-held question to its row now; a failure leaves it held for the next reconcile."""
    from util_paths import host_label
    store, where = room_store(ws)
    if store is None:
        out["db_error"] = f"room database: not used ({where}); held in the outbox"
        return
    try:
        with getattr(store, "operation", nullcontext)():
            out["reconcile"] = reconcile_pending(store, ws, host_label())
            if out["ask_id"] in out["reconcile"].get("flushed", []):
                out["outbox"], out["record"] = None, store.where(out["ask_id"])
    except Exception as e:  # noqa: BLE001
        out["db_error"] = f"room database unreachable ({type(e).__name__}: {e}); held for the next reconcile"


def _operation_unknown_to_server(ws: Path, rec: dict) -> bool:
    """The server holds no record of the ask's operation (NOT_FOUND), which is all it says of a
    question card's. Any record there, or one that cannot be read, is not this case: the operation
    then has to prove the question, as before."""
    state, _, why = room_q.lookup_operation(ws, rec["room"], rec["operation_id"])
    return state == room_q.ABSENT and why != "the operation was never dispatched"


def _asker(ws: Path, rec: dict) -> str:
    """The agent the ask was made as: the one it names, else (it names none for the core's own agent)
    the core's agent on the connection that serves the ask's room. '' when neither can be told."""
    named = (rec.get("question") or {}).get("asked_by")
    if named:
        return str(named)
    try:
        import connections  # noqa: PLC0415
        from agent_display_name import agent_mxid  # noqa: PLC0415
        env = {k: v for k, v in os.environ.items() if k != connections.SESSION_WORKER_ENV}
        own = connections.room_agent_mxid(rec["room"], workspace=ws, environ=env)
        if own is None:                         # one connection: this workspace's record, else the channel's file
            own = str((connections.primary_row(ws) or {}).get("agent_mxid") or "").strip() or agent_mxid(env)
        return own or ""
    except Exception:  # noqa: BLE001 — an identity that cannot be read proves nothing
        return ""


def _whole(rec: dict) -> bool:
    """Whether the ask's own record carries every fact that binds a question to it."""
    return all(isinstance(rec.get(k), str) and rec[k] for k in ASK_FACTS) and isinstance(rec.get("options"), list)


def _marked(rec: dict) -> bool:
    """Whether the ask's choices carry its own mark (`core_ask.marked_ids`), as its record kept them before
    the call was handed out. An ask recorded without one never is."""
    mark, choices = rec.get("mark"), rec.get("choices")
    return bool(isinstance(mark, str) and core_ask.MARK_RE.fullmatch(mark) and isinstance(choices, dict)
                and {i for i, _ in room_q.choices(rec.get("options"))} == set(choices)
                and any(i == f"{plain}.{mark}" for i, plain in choices.items()))


def _plain_choice(rec: dict, rcpt: dict) -> dict:
    """The receipt with the choice as the asker knows it, by this ask's own stored ids and nothing else."""
    choices = rec.get("choices")
    if not isinstance(choices, dict) or rcpt.get("option_id") not in choices:
        return rcpt
    return {**rcpt, "option_id": choices[rcpt["option_id"]]}


def _inspected_question(ws: Path, rec: dict, only: str) -> Optional[dict]:
    """The question `only` as this ask's own, by the server's record of that question alone: its choices
    carry this ask's mark, and all of their ids and labels, the room, the prompt, the person asked and the
    creator are the ask's. The server answers NOT_FOUND to `operation.inspect` for a question card, so its
    operation cannot always be read. None for an ask without a mark: its words prove nothing."""
    if not _marked(rec):
        return None
    state, rcpt, _ = room_q.inspect_question(ws, rec["room"], only)
    asker = _asker(ws, rec)
    if state != room_q.FOUND or not asker or room_q.mismatches(
            rcpt, owner=rec["owner"], room=rec["room"], prompt=rec["prompt"], options=rec["options"], creator=asker):
        return None
    return {"question_id": only, "operation": rec["operation_id"], "created_by": rcpt.get("created_by")}


def _posted_question(ws: Path, rec: dict, only: Optional[str] = None) -> tuple:
    """The question this ask's own operation posted, by the platform's records: (FOUND, {question_id,
    operation, created_by}), (ABSENT, None) when the platform holds no such operation and this
    host's journal shows no ask of the task that may have posted, else (UNKNOWN, None). Looked up
    by the stored operation id and by each ask the journal ties to the task; a question counts
    only when its room, target, prompt and choices are the ask's and its creator is the agent the
    operation is bound to. `only` narrows it to one question id."""
    room, tid = rec.get("room"), str(rec.get("task_id") or "")
    if not _whole(rec):
        return room_q.UNKNOWN, None             # an ask record that cannot bind a question binds none
    if only is not None and _operation_unknown_to_server(ws, rec):
        if (found := _inspected_question(ws, rec, only)) is not None:
            return room_q.FOUND, found
    journal = room_q.asks_in_journal(ws, tid) if tid else {}
    absent = journal is not None
    for op in dict.fromkeys([rec["operation_id"], *(journal or {})]):
        if (journal or {}).get(op) in JOURNAL_FAILED:
            continue
        state, found, _ = room_q.lookup_operation(ws, room, op)
        if state == room_q.FOUND:
            if only is not None and found["question_id"] != only:
                absent = False                  # it posted a question, and not the one named
                continue
            seen, rcpt, _ = room_q.inspect_question(ws, room, found["question_id"])
            if seen != room_q.FOUND:
                absent = False                  # posted, and its record cannot be read
            elif not room_q.mismatches(rcpt, owner=rec.get("owner"), room=room, prompt=rec.get("prompt"),
                                       options=rec["options"], creator=found["actor"]):
                return room_q.FOUND, {"question_id": found["question_id"], "operation": op,
                                      "created_by": rcpt.get("created_by")}
            continue                            # else another question of the same task
        if state != room_q.ABSENT or op in (journal or {}):
            absent = False                      # an ask the journal dispatched may have posted
    return (room_q.ABSENT if absent else room_q.UNKNOWN), None


def _link(ws: Path, ask_id: str, found: dict) -> dict:
    out = core_ask.room_question_linked(ws, ask_id, found["question_id"], operation=found["operation"],
                                        created_by=found["created_by"])
    _reconcile_now(ws, out)
    return out


def _closed_already(ws: Path, ask_id: str) -> str:
    """How the question was closed meanwhile, in chat for example: by a close recorded here or by its row.
    '' for an open one, and for one whose row cannot be read now: asked twice is better than never."""
    held = HeldRecords(ws).closes().get(ask_id)
    if held:
        return str(held["status"])
    try:
        store, _ = room_store(ws)
        status = store.status_of(ask_id) if store is not None else None
    except Exception:  # noqa: BLE001 — a row that cannot be read closes nothing
        return ""
    return status if status in TERMINAL else ""


def _closed_how(ws: Path, ask_id: str) -> str:
    """The Answer a closed ask was closed with, else its status; '' for one that is not closed."""
    status = _closed_already(ws, ask_id)
    if not status:
        return ""
    held = HeldRecords(ws).closes().get(ask_id)
    if held:
        return held.get("answer") or status
    try:
        store, _ = room_store(ws)
        return next((e["answer"] for e in store.entries() if e["ask_id"] == ask_id and e["answer"]), status)
    except Exception:  # noqa: BLE001 — closed all the same
        return status


def _settle_closed(ws: Path, got: dict) -> dict:
    """An unanswered result as it stands for a row somebody closed meanwhile: said to be closed, and the ask's
    record dropped once its card can take no tap. A row still open keeps what `got` says."""
    if got["closed"] or not got["message"].startswith("left open"):
        return got
    how = _closed_how(ws, got["ask_id"])
    if not how:
        return got
    if (got["receipt"] or {}).get("status") in ("cancelled", "expired"):
        RoomAsks(ws).delete(got["ask_id"])
    return {**got, "message": f"closed already: {how}"}


def _ask_as_text(ws: Path, ask_id: str, why: str) -> dict:
    out = core_ask.room_question_failed(ws, ask_id, why)
    _reconcile_now(ws, out)
    return out


WAITING = ("whether it was posted cannot be told yet; it stays the ask, with no text beside it, until a "
           "posted question would have expired")


def room_question_linked(workspace: Path, ask_id: str, question_id: str) -> dict:
    """The asker says it posted the room question: its row names the question id only once the
    platform shows that this ask's own operation posted that question, with the ask's room, target,
    prompt and choices. ValueError otherwise, with nothing changed."""
    ws = Path(workspace)
    if not core_ask.QUESTION_ID_RE.match(question_id or ""):
        raise ValueError(f"question id {question_id!r} is not [A-Za-z0-9._:-]{{1,128}}")
    rec = core_ask.held_room_ask(ws, ask_id)
    if rec.get("question_id"):
        return core_ask.room_question_linked(ws, ask_id, question_id)
    state, found = _posted_question(ws, rec, only=question_id)
    if state != room_q.FOUND:
        raise ValueError(f"{question_id} is not shown to be the question {ask_id}'s own operation posted"
                         + ("" if state == room_q.ABSENT else " (its records could not all be read; a later "
                                                              "reconcile pass links it once they can)"))
    out = _link(ws, ask_id, found)
    _withdraw_replaced(ws)
    return out


def _withdraw_replaced(ws: Path) -> None:
    """A room question that has just been posted takes the place of the one it names. What fails here is
    done, or reported, by the next pass, which also does this for a card once it is posted."""
    with suppress(Exception):
        withdraw_ended(ws, _close_for_good, only_replaced=True)


def room_question_failed(workspace: Path, ask_id: str, why: str) -> dict:
    """The asker says it could not post it. A question found posted is linked, and an outcome the
    records leave open is held. Else text goes out, once, though a card may be on screen all the same:
    asked twice is better than never, and either answer closes the row. The result
    carries `verdict` (text | linked | waiting) and `message`."""
    ws = Path(workspace)
    rec = core_ask.held_room_ask(ws, ask_id)
    if rec.get("question_id"):
        raise ValueError(f"{ask_id} was posted as room question {rec['question_id']}; it is not asked again as text")
    verdict, msg, out = _reconcile_ask(ws, ask_id, rec, why=why)
    return {**(out or {"ask_id": ask_id}), "verdict": verdict, "message": msg}


def _epoch(stamp) -> float:
    try:
        return datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def _reconcile_ask(ws: Path, ask_id: str, rec: dict, text: bool = True, why: str = "") -> tuple:
    """(linked | text | waiting, message, the link's or the text's own result) for one requested
    question never linked. Text only when no such question is found (`_posted_question`) or the ask has no mark,
    and never with `text` off (a task just woken by an answer may be this very question's)."""
    state, found = _posted_question(ws, rec)
    if state == room_q.FOUND:
        out = _link(ws, ask_id, found)
        return "linked", f"it was posted as room question {found['question_id']}; its row names it now", out
    if text and state != room_q.ABSENT and _whole(rec) and not _marked(rec) and _operation_unknown_to_server(ws, rec):
        state = room_q.ABSENT                   # without a mark nothing will ever link it
    if state != room_q.ABSENT or not text:
        return "waiting", WAITING, None
    if closed := _closed_already(ws, ask_id):
        return "waiting", f"it is closed already ({closed}), so it is not asked again", None
    reason = "no question was found for it" + (f"; {why}" if why else "")
    return "text", f"no question was found for it; asked as text in the same DM instead. {core_ask.MAYBE_A_CARD}", \
        _ask_as_text(ws, ask_id, reason)


def reconcile_room_asks(workspace: Path, now: Optional[float] = None, task_id: Optional[str] = None,
                        min_age: float = core_ask.ROOM_QUESTION_LINK_GRACE_SEC, text: bool = True) -> list:
    """[(ask id, linked | text | waiting, message)] for each requested room question not linked
    `min_age` after it was recorded, or after its last look-up; `task_id` narrows it to one task's.
    A record older than any question could stay open is dropped."""
    ws = Path(workspace)
    now = time.time() if now is None else now
    asks, out = RoomAsks(ws), []
    for ask_id, rec in RoomChoices(ws).entries():
        if now - _epoch(rec.get("saved_at")) > ROOM_ASK_KEEP_SEC:
            RoomChoices(ws).delete(ask_id)
    for question_id, rec in RoomClosers(ws).entries():
        if now - _epoch(rec.get("saved_at")) > ROOM_ASK_KEEP_SEC:
            RoomClosers(ws).delete(question_id)
    for ask_id, rec in asks.entries():
        saved = _epoch(rec.get("saved_at"))
        if now - saved > ROOM_ASK_KEEP_SEC:
            asks.delete(ask_id)
            continue
        if rec.get("question_id") or rec.get("texted_at") or (
                task_id is not None and rec.get("task_id") != task_id):
            continue
        if now - max(saved, _epoch(rec.get("checked_at") or "")) < min_age:
            continue
        verdict, msg, _ = _reconcile_ask(ws, ask_id, rec, text)
        if verdict == "waiting":
            asks.checked(ask_id, now)
        out.append((ask_id, verdict, msg))
    return out


def _epoch_of(value) -> Optional[float]:
    """Seconds since the epoch of a receipt's ISO time (or a number); None when it is neither."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _apply_answer(ws: Path, ask_id: str, rcpt: dict) -> dict:
    """Close the row a confirmed answer names. The answer is dropped only once the row is closed,
    a local close record stands in for it, or the room refuses the close; else it is kept."""
    try:
        ok, msg = resolve(ws, ask_id, "Answered", answer={
            "label": rcpt.get("option_label") or ("a typed answer" if rcpt.get("text") else None),
            "at": _epoch_of(rcpt.get("accepted_at")), "words": rcpt.get("text"), "room": rcpt.get("room_id")})
    except Exception as e:  # noqa: BLE001 — the answer stays held for the next pass
        ok, msg = False, f"not closed ({type(e).__name__}: {e})"
    if ok or msg.startswith(REFUSED_PREFIX):
        asked = RoomAsks(ws).get(ask_id) or {}
        if asked.get("question_id") and isinstance(asked.get("choices"), dict):
            RoomChoices(ws).save(ask_id, asked["question_id"], asked["choices"])     # before the ask's own record goes
        RoomAnswers(ws).delete(ask_id)
        RoomAsks(ws).delete(ask_id)
    else:
        msg += "; the confirmed answer is kept and applied on the next pass"
    return {"ask_id": ask_id, "question_id": rcpt.get("question_id"), "receipt": rcpt, "closed": ok, "message": msg}


def apply_room_answers(workspace: Path) -> list:
    """Apply each confirmed answer still held; one result per answer, as `room_question_answered`."""
    ws = Path(workspace)
    return [_apply_answer(ws, ask_id, rec.get("receipt") or {}) for ask_id, rec in RoomAnswers(ws).entries()]


def _tapped_in_vain(ws: Path, rec: dict, question_id: str) -> bool:
    """Whether the owner answered a card that reads as this ask's and yet is not linked to it, by the
    server's record: he may believe that it counted, so the text must not wait."""
    if not _whole(rec) or not _operation_unknown_to_server(ws, rec):
        return False
    state, rcpt, _ = room_q.inspect_question(ws, rec["room"], question_id)
    return state == room_q.FOUND and rcpt["status"] == "answered" and not room_q.mismatches(
        rcpt, owner=rec["owner"], room=rec["room"], prompt=rec["prompt"], options=rec["options"])


def room_question_answered(workspace: Path, task: dict) -> list:
    """Close the row of each room question this task asked that the platform's own record shows
    answered by the person it was asked of: [{ask_id, question_id, receipt, closed, message}].
    `task` is the woken task's attested facts ({task_id, room, owner}); nothing is read from its
    text. A confirmed answer is held before the row is touched, so a store that is down loses none. A row
    closed in another way meanwhile says so."""
    ws = Path(workspace)
    return [_settle_closed(ws, got) for got in _room_question_answered(ws, task)]


def _room_question_answered(ws: Path, task: dict) -> list:
    tid = str((task or {}).get("task_id") or "")
    out = apply_room_answers(ws)
    if not tid:
        return out
    reconcile_room_asks(ws, task_id=tid, min_age=0, text=False)
    # The wake line's question id is room text: only a candidate, linked on `--asked`'s own proof.
    for ask_id, rec in RoomAsks(ws).entries():
        if rec.get("task_id") != tid or rec.get("question_id") or not isinstance(rec.get("options"), list):
            continue
        for qid in (task or {}).get("wake_questions") or ():
            if not isinstance(qid, str) or not core_ask.QUESTION_ID_RE.match(qid):
                continue
            state, found = _posted_question(ws, rec, only=qid)
            if state == room_q.FOUND:
                _link(ws, ask_id, found)
                break
            if not rec.get("texted_at") and _tapped_in_vain(ws, rec, qid) and not _closed_already(ws, ask_id):
                _ask_as_text(ws, ask_id, "the owner answered a card that cannot be tied to it")
                break
    for ask_id, rec in RoomAsks(ws).entries():
        if rec.get("task_id") != tid:
            continue
        qid, base = rec.get("question_id"), {"ask_id": ask_id, "question_id": rec.get("question_id"),
                                             "receipt": None, "closed": False}
        if any(task.get(k) and task[k] != rec.get(k) for k in ("room", "owner")):
            out.append({**base, "message": "left open: this task is not from the room and person it was asked of"})
            continue
        if not qid:
            out.append({**base, "message": "left open: whether it was posted cannot be told yet" if not rec.get("texted_at") else
                        "left open: no answer on a card can be tied to it; it was asked as text, and the answer to that counts"})
            continue
        state, rcpt, why = room_q.inspect_question(ws, rec["room"], qid)
        if state != room_q.FOUND:
            out.append({**base, "message": f"left open: its record could not be read ({why}); run this again"})
            continue
        if rcpt["status"] == "cancelled" and rcpt.get("cancel_reason") == "answered_in_chat":
            out.append({**base, "receipt": rcpt, "message": "left open for the task that got the owner's answer in "
                                                            "words: it does the work and closes this row; do not repeat it"})
            continue
        if rcpt["status"] != "answered":
            out.append({**base, "receipt": rcpt, "message": f"left open: the question is {rcpt['status']}; "
                                                            "the reminder re-raises it. No answer is not a yes: "
                                                            "do not do what it asked about"})
            continue
        lacks = [k for k in (*ASK_FACTS, "created_by", "linked_operation")
                 if not isinstance(rec.get(k), str) or not rec[k]]
        if lacks or not isinstance(rec.get("options"), list):
            out.append({**base, "receipt": rcpt, "message": "left open: the ask's own record is incomplete (no "
                                                            f"{', '.join(lacks) or 'options'}), so nothing binds "
                                                            "this question to it"})
            continue
        bad = room_q.refusals(rcpt, owner=rec["owner"], room=rec["room"], prompt=rec["prompt"],
                              options=rec["options"], creator=rec["created_by"])
        if _marked(rec) and rcpt.get("answer_kind") == "choice" and rcpt.get("option_id") not in rec["choices"]:
            bad.append("the selected option is none of the choices this ask offered")
        if bad:
            out.append({**base, "receipt": rcpt, "message": "left open: " + "; ".join(bad)})
            continue
        rcpt = _plain_choice(rec, rcpt)
        RoomAnswers(ws).save(ask_id, rcpt)
        out.append(_apply_answer(ws, ask_id, rcpt))
    return out


CHAT_TASK_RECIPE = "recipe: docs/claude-md-moved-detail.md#chat-path-task-and-result-recipes"


def room_question_words(workspace: Path, question_id: str, task: dict) -> dict:
    """{"ok", "message"}: what the task that got the owner's answer in words does next, by the server's record of
    the question. While the card can be tapped it is told to close it, and noted here first, so that the same task
    started again still acts, and any other task takes its words as a message of their own. Words typed in a session
    come without a task: the note then names the session, which keeps its id when it is resumed."""
    ws = Path(workspace)
    if not core_ask.QUESTION_ID_RE.match(question_id or "") or is_ask_or_row_id(question_id):
        return {"ok": False, "message": "that is not a room question's id; `list` prints it"}
    session, me = "", str(task.get("name") or "")
    if not me:
        session = str(task.get("session") or "")
        me = f"session-{session}" if session else ""
    if not me:
        return {"ok": False, "message": "nothing here tells whose words these are: this session has no id. Write them "
                f"as a task file ({CHAT_TASK_RECIPE}) and run this again with --task-file"}
    ask_id, rec = next(((a, r) for a, r in RoomAsks(ws).entries() if r.get("question_id") == question_id), ("", {}))
    room = rec.get("room") or task.get("room") or owner_dm(owner_routing(ws))
    if not room:
        return {"ok": False, "message": "not read: neither the message nor this workspace names a room"}
    state, rcpt, why = room_q.inspect_question(ws, room, question_id)
    if state == room_q.ABSENT:
        return {"ok": False, "message": f"do not act on the words: {NOT_SEEN}, and a tap there can still count. "
                f"{ANSWER_THERE}" if rec else "do not act on the words as its answer: this agent sees no such question. "
                "It may have been asked on another computer or in a chat this agent is not in, and its card may still be "
                "open. Check the id with `list`; if it is right, ask the owner to tap the card, or to answer in the chat "
                "where it was asked"}
    if state != room_q.FOUND:
        return {"ok": False, "message": f"not read ({why}): run this again before you act on the words"}
    status, reason = rcpt["status"], rcpt.get("cancel_reason")
    then = ""
    if ask_id:
        then = (f". When it is done: `python3 src/pending_questions_reader.py resolve {ask_id} --answered --how chat`"
                if not _closed_already(ws, ask_id) else
                ". Its row is closed already, so look first whether the work was done")
    if status == "pending":
        closer = RoomClosers(ws).claim(question_id, me)
        if closer != me:
            return {"ok": True, "message": f"another task ({closer}) is closing this card for another message of the "
                    "owner: treat these words as an ordinary new message and act on them as one. If they only make "
                    f"sense as the answer to this question, run this again after {RoomClosers.HOLD_SEC} seconds "
                    "instead: a card that is still open then is yours to close"}
        return {"ok": True, "message": "close the card first: call room.action.execute with `room.question.close`, "
                f"room_id {room}, arguments question_id {question_id} and reason `answered_in_chat`. Then run this "
                "same command again: until the card is closed a tap can still win. If the close is refused or not "
                "available, do not act on the words: tell the owner to tap the card"
                + (f". These words are in this session only: if the work outlasts this turn, write them as a task file "
                   f"first ({CHAT_TASK_RECIPE}) and pass it with --task-file, so a restart does not lose them"
                   if session else "")}
    if status == "answered":
        said = json.dumps(rcpt.get("option_label") or rcpt.get("text") or "", ensure_ascii=False)
        return {"ok": True, "message": f"a tap came first ({said}), and the task that asked acts on it: do not do that "
                "here, and tell the owner that the tap counted. If the words ask for something else than that choice, "
                "treat them as an ordinary new message"}
    if status == "expired":
        return {"ok": True, "message": "the words count, though the question expired. Look first what the task that "
                f"asked{' (' + rec['task_id'] + ')' if rec.get('task_id') else ''} did after it expired, then act on "
                f"the words{then}"}
    by = RoomClosers(ws).task_of(question_id)
    if reason == "answered_in_chat" and by == me:
        mine = "this session closed the card: act on the owner's latest words" if session else \
            "this task closed the card: act on them"
        return {"ok": True, "message": f"the words count, {mine}{then}"}
    who = f" for {by}" if reason == "answered_in_chat" and by else ""
    return {"ok": True, "message": f"closed by somebody else{who} ({reason or status}): these words are not the answer "
            "to that question any more. Treat them as an ordinary new message and act on them as one"}


def room_question_receipt(workspace: Path, question_id: str, room: Optional[str] = None,
                          expect_option: Optional[str] = None) -> dict:
    """Read-only: {"ok", "room", "receipt", "refusals"} for one room question, from the platform's
    record alone. ok only when it is answered by one of its target members (and, when given, with
    `expect_option`). The room is the one given, else the ask's own, else the owner's DM."""
    ws = Path(workspace)
    if is_ask_or_row_id(question_id):
        return {"ok": False, "room": room, "receipt": None, "refusals": [NOT_A_QUESTION_ID]}
    if not core_ask.QUESTION_ID_RE.match(question_id or ""):
        return {"ok": False, "room": room, "receipt": None, "refusals": ["that is not a question id"]}
    held = next((r for _, r in RoomAsks(ws).entries() + RoomChoices(ws).entries() if r.get("question_id") == question_id), None)
    room = room or (held or {}).get("room") or owner_dm(owner_routing(ws))
    if not room:
        return {"ok": False, "room": None, "receipt": None, "refusals": ["no room given and no owner DM is known"]}
    state, rcpt, why = room_q.inspect_question(ws, room, question_id)
    if state != room_q.FOUND:
        return {"ok": False, "room": room, "receipt": None,
                "refusals": [f"the platform's record could not be read ({why})"]}
    rcpt = _plain_choice(held or {}, rcpt)
    expect_option = _plain_choice(held or {}, {"option_id": expect_option})["option_id"]     # its full id will do too
    bad = room_q.refusals(rcpt, room=room, option=expect_option)
    return {"ok": not bad, "room": room, "receipt": rcpt, "refusals": bad}


ROW_PREFIX = "q-"
# Every ask id made here: `new_ask_id`'s, or the digest of an entry of the old per-host file.
WHOLE_ASK_ID_RE = re.compile(r"(?:ask-[0-9]+-[0-9]+-[0-9a-f]{6}|legacy-[0-9a-f]{16})\Z")
LIST_PRINTS_IT = "`list` prints the question's own id (`ask-...`)"
NOT_A_QUESTION_ID = "that is a row or ask id, not a room question id; use `status <ask-id>`"


def is_ask_or_row_id(value: str) -> bool:
    """The ask and row id shapes this skill mints (`ask-…`, `q-ask-…`, `qh-…`, a `~` host suffix)."""
    return (value or "").startswith(("ask-", ROW_PREFIX + "ask-", "qh-")) or "~" in (value or "")


def _card_state(manager, req) -> dict:
    """A card's state; `answered_at` is when its row was closed for the tap, else when it was tapped."""
    chosen = req.chosen_action
    label = next((a.label for a in req.actions if a.id == chosen), chosen) if chosen else None
    claim = (req.subject or {}).get("claim") or {}
    at = claim.get("handed_at") or (req.updated_at if chosen else None)
    return {"hitl_id": req.id, "status": req.status, "chosen_action": chosen, "label": label,
            "handed": claim.get("state") == cards.HANDED,
            "answered_at": iso(at) if isinstance(at, (int, float)) else None,
            "archived": not (manager.store.root / f"{req.id}.json").exists()}


def _tap_verdict(ask_id: str, card: Optional[dict], req, cells: Optional[dict], row_error) -> tuple:
    """(verdict, why) for one card, judged as `clicks` judges it: accepted only once a `clicks`
    pass handed the choice over, or when the row carries this claim's own close."""
    from hitl.schema import STATUS_CANCELLED, STATUS_IN_PROGRESS, STATUS_RESOLVED  # noqa: PLC0415
    if card is None and row_error:
        return "not_verified", f"no card found and the row cannot be read ({row_error})"
    if card is None and (cells or {}).get("closed") and click_token(cells):
        return "not_verified", "its row was closed for a tap; the card is not on this computer"
    if card is None or not card["chosen_action"]:
        return "open", "no tap on its card"
    if card["status"] == STATUS_CANCELLED:
        return "refused", "its card was cancelled: the tap was ruled stale, or the question was resolved"
    if card["handed"] and card["status"] in (STATUS_IN_PROGRESS, STATUS_RESOLVED):
        return "accepted", "a `clicks` pass accepted the tap and handed it over"
    if row_error:
        return "not_verified", f"the row cannot be read ({row_error})"
    if cells is not None and not cells.get("closed") and cells.get("status") in OPEN_RAW:
        return "not_verified", "tapped; no `clicks` pass has closed its row for the tap yet"
    names = {o["id"]: o["name"] for o in DB_SCHEMA["props"][1]["options"]}
    current = {k: names.get(v, v) if k == "status" else v for k, v in (cells or {}).items() if v is not None}
    token = (((req.subject or {}).get("claim")) or {}).get("token")
    outcome, why = refused_click(ask_id, current, lambda: click_token(cells or {}), token, "read by status")
    return {cards.CLOSED: "accepted", cards.STALE: "refused"}.get(outcome, "not_verified"), why


def row_state(workspace: Path, ask_id: str, manager=None, environ=None) -> dict:
    """Read-only facts for one question, by `ask-…`, `q-ask-…` or `q-ask-…~<host hash>`: its row
    (any host's, by the key given, else this host's), its decision card from the shared HITL store,
    archive included, and `verdict`. Never carries the click token itself, and claims nothing."""
    ws, given = Path(workspace), (ask_id or "").strip()
    key = given if given.startswith(("q-", "qh-")) else None
    ask = given
    if key is not None:
        ask = key.split("~", 1)[0]
        ask = ask[len(ROW_PREFIX):] if ask.startswith(ROW_PREFIX) else None
    out = {"query": given, "ask_id": ask, "row": None, "row_error": None, "card": None, "cards": 0,
           "unreadable_cards": [], "verdict": None, "why": None}
    cells = None
    store, where = room_store(ws, environ)
    if store is None:
        out["row_error"] = f"room database not used ({where})"
    else:
        try:
            with getattr(store, "operation", nullcontext)():
                if key is None or (key.startswith(ROW_PREFIX) and "~" not in key):
                    key = store.row_key(ask)
                elif "~" not in key and store.host:  # a digest key: this host's suffix
                    key += "~" + host_suffix(store.host)
                r = store.row_by_key(key)
        except Exception as e:  # noqa: BLE001
            out["row_error"] = f"{type(e).__name__}: {e}"
        else:
            if r is not None:
                cells = r.get("cells") or {}
                names = {o["id"]: o["name"] for o in DB_SCHEMA["props"][1]["options"]}
                out["row"] = {"key": key, "ask_id": cells.get("ask_id"),
                              "status": names.get(cells.get("status"), cells.get("status")),
                              "closed": str(cells.get("closed") or "").partition("@")[0] or None,
                              "answer": cells.get("answer") or None,
                              "effective": effective_status(cells), "click_token": bool(click_token(cells))}
    cell_ask = (out["row"] or {}).get("ask_id")
    if ask is None:  # a digest key names its ask only by hash
        ask = cell_ask if cell_ask and given.split("~", 1)[0] == row_id(cell_ask) else None
        out["ask_id"] = ask
    if cell_ask and cell_ask != ask:
        out["verdict"], out["why"] = "refused", f"the row's ask id {cell_ask!r} is not the one queried"
        return out
    if ask is None and out["row_error"]:
        out["verdict"], out["why"] = "not_verified", f"the row cannot be read ({out['row_error']})"
        return out
    if ask is None:
        out["verdict"] = "not_found"
        return out
    manager = manager or cards.manager_for(ws)
    found, out["unreadable_cards"] = cards.cards_of(manager, ask)
    out["cards"] = len(found)
    req = next((c for c in reversed(found) if c.chosen_action), found[-1]) if found else None
    out["card"] = _card_state(manager, req) if req is not None else None
    if not found and out["unreadable_cards"]:
        out["verdict"], out["why"] = "not_verified", "no readable card; an unreadable record may be its card"
    elif not found and cells is None and not out["row_error"]:
        out["verdict"] = "not_found"
    else:
        out["verdict"], out["why"] = _tap_verdict(ask, out["card"], req, cells, out["row_error"])
    return out


def report_lines(out: dict) -> list:
    lines = core_ask.report_lines(out)
    rec = out.get("reconcile") or {}
    for err in rec.get("errors") or []:
        lines.append(f"reconcile: FAILED — {err}")
    if rec.get("flushed"):
        lines.append(f"reconcile: filed {len(rec['flushed'])} held question(s) from the outbox")
    if rec.get("closed"):
        lines.append(f"reconcile: applied {len(rec['closed'])} local close(s)")
    if rec.get("moved"):
        lines.append(f"reconcile: moved {len(rec['moved'])} legacy file entr(ies) into the database")
    if out.get("history_error"):
        lines.append(f"history: FAILED — {out['history_error']}; the row landed, and its outbox entry is kept "
                     "until a reconcile commits the history")
    return lines


def remind(argv: list, workspace: Path, resolved=None) -> int:
    """The reminder (pending_questions_remind.main) on the caller's `resolved` (the core reader's
    one Resolved of this adapter, carried through, nothing resolved again); without one, this
    adapter injected by its own file, so the reader's one load serves it (never a re-import)."""
    import pending_questions_remind as reminder  # noqa: PLC0415
    argv = list(argv)
    if resolved is None and "--store-adapter" not in argv:
        argv += ["--store-adapter", __file__]
    return reminder.main(argv, Path(workspace), adapter=resolved)


# ---- serve: one request against the databases document -------------------------

def _key(*parts: str) -> str:
    return "|".join(parts)


def ensure_writes(maps: dict, schema: dict, by: str, now_ms: int) -> dict:
    """The database from `schema` if it is missing, and any of its properties,
    options or views that are missing; nothing that exists is changed."""
    db, writes = schema["id"], {m: {} for m in ("dbs", "props", "views")}
    if db not in (maps.get("dbs") or {}):
        writes["dbs"][db] = {"name": schema["name"], "order": (len(maps.get("dbs") or {}) + 1) * GAP,
                             "created": now_ms, "by": by}
    for i, p in enumerate(schema["props"]):
        k, have = _key(db, p["id"]), (maps.get("props") or {}).get(_key(db, p["id"]))
        if not isinstance(have, dict):
            writes["props"][k] = {**{x: y for x, y in p.items() if x != "id"}, "order": (i + 1) * GAP}
        elif p.get("options"):
            known = {o.get("id") for o in have.get("options") or [] if isinstance(o, dict)}
            missing = [o for o in p["options"] if o["id"] not in known]
            if missing:  # options are only ever appended; nothing stored is rewritten
                writes["props"][k] = {**have, "options": list(have.get("options") or []) + missing}
    for i, v in enumerate(schema["views"]):
        k, have = _key(db, v["id"]), (maps.get("views") or {}).get(_key(db, v["id"]))
        if not isinstance(have, dict):
            writes["views"][k] = {**{x: y for x, y in v.items() if x != "id"}, "order": (i + 1) * GAP}
        else:  # hidden props and filter clauses are only ever appended
            hide = [h for h in v.get("hidden") or [] if h not in (have.get("hidden") or [])]
            filt = [f for f in v.get("filter") or [] if f not in (have.get("filter") or [])]
            if hide or filt:
                writes["views"][k] = {**have, "hidden": list(have.get("hidden") or []) + hide,
                                      "filter": list(have.get("filter") or []) + filt}
    return {m: w for m, w in writes.items() if w}


def _cells(maps: dict, db: str, row: str) -> dict:
    pre = _key(db, row) + "|"
    return {k[len(pre):]: v.get("v") for k, v in (maps.get("cells") or {}).items()
            if k.startswith(pre) and isinstance(v, dict)}


def _row_json(doc, maps: dict, db: str, row: str) -> dict:
    meta = (maps.get("rows") or {}).get(_key(db, row)) or {}
    return {"id": row, "cells": _cells(maps, db, row), "body": doc.row_body(db, row) or "",
            "created": meta.get("created") if isinstance(meta, dict) else None}


def _cell_writes(db: str, row: str, cells: dict, by: str, now_ms: int) -> dict:
    return {_key(db, row, p): ({"v": v, "updated": now_ms, "by": by} if v not in (None, "", []) else None)
            for p, v in cells.items()}


async def apply(doc, req: dict, by: str, now_ms: int, link: Optional[str] = None):
    """Run one DbClient request on an open databases document."""
    schema, op = req["schema"], req["op"]
    db = schema["id"]
    if op not in ("rows", "row"):  # a read creates nothing, not even the database
        ensure = ensure_writes(doc.database, schema, by, now_ms)
        if ensure:
            await doc.put_database(ensure)
    maps = doc.database
    rows = maps.get("rows") or {}
    if op == "rows":
        mine = [k.split("|", 1)[1] for k in rows if k.startswith(db + "|")]
        return [_row_json(doc, maps, db, r) for r in mine]
    row = req["row"]
    exists = _key(db, row) in rows
    if op == "row":
        return _row_json(doc, maps, db, row) if exists else None
    if op == "add_row":
        # Row and body are two commits. The row is born marked incomplete (hidden, by its host), the
        # body follows, then the mark is cleared; a retry by the same host resumes a marked empty row.
        host = req["cells"].get("host")
        mark = f"{INCOMPLETE}@{host}" if host else INCOMPLETE
        have = _cells(maps, db, row) if exists else {}
        resume = exists and have.get("recovery") == mark and have.get("host") == host
        if exists and not resume:  # an existing row is never written here: its state is reported
            body = doc.row_body(db, row) or ""
            return {"created": False, "db": db, "row": row, "link": link,
                    "host": have.get("host"), "unsafe": safe_body(body) != body}
        if not exists:
            orders = [v.get("order") for k, v in rows.items() if k.startswith(db + "|") and isinstance(v, dict)
                      and isinstance(v.get("order"), (int, float))]
            await doc.put_database({"rows": {_key(db, row): {"order": (min(orders) - GAP) if orders else GAP,
                                                             "created": now_ms, "by": by}},
                                    "cells": _cell_writes(db, row, {**req["cells"], "recovery": mark}, by, now_ms)})
        if not exists or (doc.row_body(db, row) or "") == "":  # a body that already landed is kept
            await doc.put_row_body(db, row, req["body"])
        await doc.put_database({"cells": _cell_writes(db, row, {"recovery": None}, by, now_ms)})
        return {"created": True, "db": db, "row": row, "link": link}
    if op == "guarded":
        # A precondition on this replica's view, not a distributed lock (merge order cannot
        # matter; see pending_questions_store). A missing row is "not written, nothing current".
        have = _cells(maps, db, row) if exists else {}
        current = {p: have.get(p) for p in req["expect"]}
        if not exists or any(current[p] not in allowed for p, allowed in req["expect"].items()):
            return {"written": False, "current": current}
        await doc.put_database({"cells": _cell_writes(db, row, req["cells"], by, now_ms)})
        return {"written": True, "current": current}
    if not exists:
        raise LookupError(f"no row {row!r} in database {db!r}")
    if op == "set_cells":
        await doc.put_database({"cells": _cell_writes(db, row, req["cells"], by, now_ms)})
        return None
    if op == "set_body":
        await doc.put_row_body(db, row, req["body"])
        return None
    raise ValueError(f"unknown op {op!r}")


def _load_capability(scripts: str):
    """Import the injected capability. Its client may re-exec this process onto an interpreter
    that has its dependencies, so this runs before stdin is read: a re-exec reads it afresh."""
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import room_collab  # noqa: PLC0415 — the injected capability
    import room_collab_client  # noqa: PLC0415, F401
    return room_collab


async def _serve(args, req: dict) -> object:
    cap = _load_capability(args.skill_scripts)
    from room_collab_client import open_room_collab  # noqa: PLC0415
    url, token = _credentials(cap, args.collab_url or None, args.room)
    link = db_link(args.room, req["schema"]["id"])
    async with open_room_collab(url, args.room, token, kind="db") as doc:
        result = await apply(doc, req, args.user_id, int(time.time() * 1000), link)
        await doc.settle(SETTLE_SEC)
        return result


async def _serve_session(args) -> None:
    """One connection for every request line on stdin; an open that failed answers each the same."""
    cap = _load_capability(args.skill_scripts)
    from room_collab_client import open_room_collab  # noqa: PLC0415
    async with contextlib.AsyncExitStack() as stack:
        doc, failed = None, None
        try:
            url, token = _credentials(cap, args.collab_url or None, args.room)
            doc = await stack.enter_async_context(open_room_collab(url, args.room, token, kind="db"))
        except (Exception, SystemExit) as e:  # noqa: BLE001
            failed = e
        while line := await asyncio.to_thread(sys.stdin.readline):
            try:
                if failed is not None:
                    raise failed
                req = json.loads(line)
                result = await apply(doc, req, args.user_id, int(time.time() * 1000), db_link(args.room, req["schema"]["id"]))
                await doc.settle(SETTLE_SEC)
                reply = {"ok": True, "result": result}
            except (Exception, SystemExit) as e:  # noqa: BLE001
                reply = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            print(json.dumps(reply, ensure_ascii=False), flush=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Serve one pending-questions room-database request.")
    ap.add_argument("command", choices=("serve",))
    ap.add_argument("--room", required=True)
    ap.add_argument("--user-id", required=True)
    ap.add_argument("--skill-scripts", required=True)
    ap.add_argument("--collab-url", default=None)
    ap.add_argument("--session", action="store_true")
    args = ap.parse_args(argv)
    if args.session:
        asyncio.run(_serve_session(args))
        return 0
    try:
        _load_capability(args.skill_scripts)
        req = json.loads(sys.stdin.read())
        result = asyncio.run(_serve(args, req))
    except (Exception, SystemExit) as e:  # noqa: BLE001 — the caller keeps the question in the outbox on any failure
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}))
        return 1
    print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
