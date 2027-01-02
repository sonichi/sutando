#!/usr/bin/env python3
"""Record the owner's deferred asks and keep them until each is done or dropped.

    commitments.py add --asked-by <id> --quote "<his exact words>" --holder <agent id> \
        --trigger <spec> --do "<action>" --from <task id> [--link <permalink>] [--deadline <ISO>] \
        [--time-is owner|person|outside [--waits-on "<who or what>"]] \
        [--summary "<shareable one-liner>"]
    commitments.py list [--holder <agent id>] [--all]
    commitments.py due
    commitments.py propose <id> | --room-row <row> --option drop|wait|escalate --because "<what you found>"
    commitments.py escalate <id> | --room-row <row>
    commitments.py on-click --label "Approve"|"Drop it"|"Keep waiting"|"Escalate" --context "<the card's context>"
    commitments.py done <id>
    commitments.py drop <id> --reason "<why>"

`add` prints the new id. `due` is the per-pass call of every loop: it evaluates each open
trigger (commitments_triggers), marks the fired rows due, reminds each due row's holder once
in the commitments room, in plain words (or once COMMITMENTS_REMINDER_LEAD_MIN before its deadline, fired
or not). In the owner's own DM nothing is posted: `due` prints the reminder for this agent to pass on. It
also, once a row is COMMITMENTS_OVERDUE_GRACE_MIN past its deadline (or its later reminder), asks for
a proposal: it tells COMMITMENTS_LEAD, again after COMMITMENTS_LEAD_WINDOW_MIN and then ever later, and
lists the row on every pass. The owner is asked once, through scripts/ask-owner.py, only when somebody
has looked and recorded a `propose`: the proposed choice first, with what was found. A row still open
COMMITMENTS_ESCALATION_WAIT_MIN after `escalate` needs a new proposal before the owner is asked once more. It
files held rows into the room database, and prints every due row as `id<TAB>holder<TAB>action`,
then the REMINDER line. It never performs an action: its only sends are the holder mention and the
owner notice. `escalate` (the owner's Escalate) asks the holder's lead to find a solution, marked
urgent (with no separate lead, it pings the holder again).
Exit 2 on bad input or an unreadable cache.

Each send is claimed first, under the cache lock: one pass wins the claim, and a claim left by a
pass that died mid-send is never sent again (the send may have happened); after LEASE_SEC it is
closed as uncertain and reported, while the row keeps printing as due every pass.
A room or a notice names a row only by its id and `--summary`, never by the ask's own words.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import commitments_shared as shared  # noqa: E402
import commitments_store as store  # noqa: E402
import commitments_triggers as triggers  # noqa: E402


def _host() -> str:
    from util_paths import host_label  # noqa: PLC0415
    return host_label()


REMINDER = ("This skill only reminds. Before doing a due action, the holder checks whether it has already "
            "happened (the PR comment exists, the message was sent), does it once, and then runs "
            "`done <id>`; a due row may be shown again. A due row is a reminder, not permission to act: "
            "the usual approvals still apply. If an earlier attempt may have succeeded and there is no "
            "receipt, check the actual outcome before repeating the action.")
LEASE_SEC = 900
SENT, NOT_SENT, UNCERTAIN = "sent", "not_sent", "uncertain"
SELF = "self"  # the holder is this agent: nothing is posted, the row is only surfaced here
KEPT = "kept"  # the room is the owner's own DM: nothing is posted, this agent passes the text on
MANIFEST = HERE.parent / "manifest.json"
DEFAULT_GRACE_MIN = 60
DEFAULT_LEAD_MIN = 60
DEFAULT_ESCALATION_WAIT_MIN = 30
DEFAULT_LEAD_WINDOW_MIN = 60
DEFAULT_FAR_DEADLINE_MIN = 120
#: Whose a time more than COMMITMENTS_FAR_DEADLINE_MIN away may be. Agents' work is none of them: it has an event.
TIME_IS = {"owner": "the owner named it", "person": "another person's own time",
           "outside": "an event no agent decides, such as a version cut-off or a freeze"}
CLI_PATH = "python3 skills/commitments/scripts/commitments.py"
DROP, WAIT, ESCALATE = "Drop it", "Keep waiting", "Escalate"
APPROVE = "Approve"        # the card's button for the proposed choice
PROPOSALS = {"drop": DROP, "wait": WAIT, "escalate": ESCALATE}
SUMMARY_MAX = 160
LIST_MAX = 10


def _minutes_sec(key: str, default: float) -> float:
    import skill_config  # noqa: PLC0415
    raw = skill_config.config_value(key, MANIFEST)
    try:
        minutes = float(raw)
    except (TypeError, ValueError):
        minutes = default
    if not math.isfinite(minutes) or minutes < 0:
        minutes = default
    return minutes * 60


def _grace_sec() -> float:
    return _minutes_sec("COMMITMENTS_OVERDUE_GRACE_MIN", DEFAULT_GRACE_MIN)


def _reminder_lead_sec() -> float:
    return _minutes_sec("COMMITMENTS_REMINDER_LEAD_MIN", DEFAULT_LEAD_MIN)


def _escalation_wait_sec() -> float:
    return _minutes_sec("COMMITMENTS_ESCALATION_WAIT_MIN", DEFAULT_ESCALATION_WAIT_MIN)


def _lead_window_sec() -> float:
    return _minutes_sec("COMMITMENTS_LEAD_WINDOW_MIN", DEFAULT_LEAD_WINDOW_MIN)


def _far_deadline_sec() -> float:
    """Past this far ahead a due time must say what it waits for; 0 or less turns the check off."""
    import skill_config  # noqa: PLC0415
    raw = skill_config.config_value("COMMITMENTS_FAR_DEADLINE_MIN", MANIFEST)
    try:
        minutes = float(raw)
    except (TypeError, ValueError):
        minutes = DEFAULT_FAR_DEADLINE_MIN
    return minutes * 60 if math.isfinite(minutes) else DEFAULT_FAR_DEADLINE_MIN * 60


def _far_refusal(due_at, far: float, time_is: Optional[str]) -> str:
    when = f"{due_at.isoformat(timespec='minutes')} is more than {_span(far)} away"
    if time_is:
        return f"{when}: --time-is {time_is} needs --waits-on \"<who or what it waits for>\""
    return (f"{when}, and agents' work gets no such time. Work that waits for an agent takes the event as its trigger and no "
            "--deadline: reply:<room>/<@agent or $event>, pr:OWNER/REPO#N:ready (approved and green), :merged or :deployed. "
            "Work you can start takes a time in minutes. Only a time that isn't an agent's stays: "
            + ", ".join(f"--time-is {k} ({v})" for k, v in TIME_IS.items()))


def _due_time(deadline, trigger):
    """The later of the row's deadline and its `time:` trigger; None when it has neither."""
    from commitments_triggers import parse  # noqa: PLC0415
    spec = parse(trigger)
    times = [store._parse_iso(deadline, "--deadline")] if deadline else []
    if spec.kind == "time":
        times.append(spec.parts[0])
    return max(times, default=None)


def _lead_mxid() -> str:
    """The agent an overdue row is reported to before the owner; '' sends it straight to the owner."""
    import skill_config  # noqa: PLC0415
    return str(skill_config.config_value("COMMITMENTS_LEAD", MANIFEST) or "").strip()


def _span(sec: float) -> str:
    minutes = round(sec / 60)
    if minutes % 60 == 0 and minutes:
        hours = minutes // 60
        return "an hour" if hours == 1 else f"{hours} hours"
    return "a minute" if minutes == 1 else f"{minutes} minutes"


def holder_name(mxid: Optional[str]) -> str:
    """How the owner knows the holder: its s.space display name, else its id's localpart."""
    import agent_display_name as names  # noqa: PLC0415
    m = names.MXID.match(mxid or "")
    if not m:
        return mxid or "the holder"
    for tier in (names.connection_name, names.profile_name):
        try:
            got = tier(mxid)
        except Exception:  # noqa: BLE001 — an unreadable tier leaves the next one
            got = ""
        if got and not names.is_id_name(got, mxid):
            return got
    return re.sub(r"\.agent$", "", m.group(1))


def local_when(iso) -> str:
    """`iso` in the owner's zone (this host's, as in a task's `local_time:`): "Sat Dec 19, 9:00 AM PST"."""
    from zoneinfo import ZoneInfo  # noqa: PLC0415
    from local_task_protocol import host_zone_name  # noqa: PLC0415
    try:
        t = store._parse_iso(iso, "deadline")
    except (TypeError, ValueError, AttributeError):
        return str(iso)
    zone = host_zone_name()
    t = t.astimezone(ZoneInfo(zone)) if zone else t.astimezone()
    return f"{t:%a %b} {t.day}, {t.hour % 12 or 12}:{t:%M %p %Z}".rstrip()


def _plain(rec: dict) -> str:
    text = " ".join(str(rec.get("summary") or "").split()).rstrip(".")
    if not text:
        return "a promise recorded without a shareable summary"
    if len(text) > SUMMARY_MAX:
        text = text[:SUMMARY_MAX - 1].rstrip() + "…"
    waits = " ".join(str(rec.get("waits_on") or "").split()).rstrip(".")
    return f"{text} (waits on: {waits})" if waits else text


def _waited(rec: dict, name: str) -> str:
    at = local_when(rec.get("notified_at"))
    if rec.get("notified_at") and rec.get("notified_at_uncertain"):
        return f"I tried to remind {name} at {at}, but it may not have reached them"
    if rec.get("notified_at_local"):
        return "it is still open"
    if rec.get("notified_at"):
        return f"it is still open; I reminded {name} at {at}"
    if rec.get("status") == "due":
        return f"I could not reach {name} to remind them"
    return f"its trigger has not fired and {name} has not been reminded"


def describe(rec: dict) -> str:
    """What a room or a notice may say about the row: its summary, never the ask's own words."""
    if not rec.get("summary"):
        return "details are on the recording host (`commitments.py list --all`)"
    return f"{rec['summary']} (waits on: {rec['waits_on']})" if rec.get("waits_on") else rec["summary"]


def _self_mxid() -> str:
    try:
        from agent_display_name import agent_mxid  # noqa: PLC0415
        return agent_mxid()
    except Exception:  # noqa: BLE001 — unknown identity means mention as before
        return ""


def _sender_mxid(room: Optional[str]) -> str:
    """The agent a mention in `room` is posted as; '' when it cannot be told."""
    try:
        from channel_credentials import room_agent_mxid  # noqa: PLC0415
        return (room_agent_mxid(room) or "") if room else ""
    except Exception:  # noqa: BLE001 — no connection serves the room: the send itself reports it
        return ""


def _is_self(mxid: str, room: Optional[str]) -> bool:
    """Whether `mxid` is this agent: its own id, or the one it posts as in `room` (a second connection's)."""
    return bool(mxid) and mxid in (_self_mxid(), _sender_mxid(room))


def _owner_dm(room: Optional[str]) -> bool:
    """Whether `room` is the owner's DM with an agent. With no owner DM on record it cannot be told, and counts as one."""
    try:
        import connections  # noqa: PLC0415
        if connections.is_owner_dm(room or ""):
            return True
        return not any(connections.owner_dm(row) for row in [{}, *connections.read_rows()])
    except Exception:  # noqa: BLE001 — unknown keeps the text here, where `due` prints it
        return True


def _mention(mxid: str, room: str, text: str) -> str:
    if _owner_dm(room):
        return KEPT
    rc, out = triggers._run([sys.executable, str(REPO / "skills" / "agent-room-ops" / "room_ops.py"),
                             "mention", mxid, text, room])
    try:
        res = json.loads(out)
    except ValueError:
        return UNCERTAIN
    return SENT if res.get("ok") or res.get("state") == "held" else (NOT_SENT if rc == 0 else UNCERTAIN)


def holder_text(rec: dict, urgent: bool = False) -> str:
    """The reminder with its id and commands, for an agent to read in `due`'s output; never posted."""
    when = f"its deadline ({local_when(rec.get('deadline'))})"
    what = f"is past {when} and still open" if urgent else f"reaches {when}" if rec.get("status") == "open" else "is due"
    if rec.get("room_row"):
        return (f"Commitments table row {rec['room_row']} {what}: {describe(rec)}. A reminder is not permission to act. "
                "Close the row in the table when done.")
    return f"Commitment {rec['id']} {what}: {describe(rec)}. {REMINDER} Here: {CLI_PATH} done {rec['id']}"


def _list_text(recs: list, later: int = 0) -> str:
    """One reminder for several of a holder's rows: a line per summary, a count of the rows without one, and
    of the `later` ones the next pass reminds of."""
    shown = [r for r in recs if store.has_summary(r)]
    bare, lines = len(recs) - len(shown), []
    if shown:
        lines.append("you promised these, and they are still open:" if len(shown) > 1
                     else "you promised this, and it is still open:")
        lines += [f"- {_plain(r)} (due {local_when(r['deadline']) if r.get('deadline') else 'now'})"
                  for r in shown]
        if later:
            lines.append(f"and {later} more, in my next reminder.")
    if bare:
        count = f"{bare} more thing{'s' if bare > 1 else ''}" if shown else f"{bare} things"
        lines.append(f"{count} you promised {'are' if bare > 1 else 'is'} due. {'They were' if bare > 1 else 'It was'} "
                     f"recorded without a line I can show here, so please ask me which one{'s' if bare > 1 else ''}.")
    lines.append("Please check first whether each is already done; this is only a reminder. "
                 "Please say here when each is done, or what is in the way.")
    return "A reminder: " + "\n".join(lines)


def _posted(holder: str, room: Optional[str]) -> bool:
    """Whether a reminder to `holder` is a message in the room; the others are printed whole by `due`."""
    return bool(room) and not _is_self(holder, room) and not _owner_dm(room)


def room_text(rec: dict, urgent: bool = False) -> str:
    """The same reminder where people read along: what was promised and by when; no id, command or agent rule."""
    if store.has_summary(rec):
        when = f"due {local_when(rec['deadline'])}" if rec.get("deadline") else "due now"
        text = f"you promised this, and it {'is late' if urgent else 'is still open'}: {_plain(rec)} ({when})."
    else:
        text = "something you promised is due. It was recorded without a line I can show here, so please ask me which one."
    ask = "Please say here now how it stands, or what is in the way." if urgent else "Please say here when it is done, or what is in the way."
    ask = f"Please check first whether it's already done; this is only a reminder. {ask}"
    return f"{'Urgent: ' if urgent else 'A reminder: '}{text} {ask}"


def _notify_holder(rec: dict, room: Optional[str], urgent: bool = False) -> str:
    if _is_self(rec["holder"], room):
        return SELF
    if not room:
        return NOT_SENT
    return _mention(rec["holder"], room, _list_text(rec["bundle"], rec.get("later", 0)) if rec.get("bundle") else room_text(rec, urgent))


def _escalate_holder(rec: dict, room: Optional[str]) -> str:
    return _notify_holder(rec, room, urgent=True)


def escalation_target(rec: dict, lead: Optional[str]) -> Optional[str]:
    """The lead an Escalate goes to; None (ping the holder) with no separate, reachable lead."""
    if not lead or lead == rec.get("holder") or rec.get("lead_unreached_at") or rec.get("lead_unreached"):
        return None
    return lead


def _escalate_lead(rec: dict, room: Optional[str], lead: str) -> str:
    """The owner's Escalate: ask the holder's lead, urgently, to find a solution for the overdue row."""
    if _is_self(lead, room):
        return SELF
    if not room:
        return NOT_SENT
    name = holder_name(rec.get("holder"))
    if rec.get("room_row"):
        ref, act = (f"Commitments table row {rec['room_row']}",
                    "change the row's Holder, or set its Status to Dropped with a reason")
    else:
        ref, act = (f"Commitment {rec['id']}",
                    f"add a new row with the new --holder, or {CLI_PATH} drop {rec['id']} --reason '<why>'")
    text = (f"URGENT, the owner asked you to find a solution. {_overdue_text(rec, name)} Push {name}, "
            f"reassign it, take it over, or drop it with a reason ({act}), and reply here with what you "
            f"did. If the owner still has to decide {_span(_escalation_wait_sec())} from now, propose it: "
            f"{_propose_command(rec, ('drop', 'wait'))}. ({ref}.)")
    return _mention(lead, room, text)


def _overdue_text(rec: dict, name: str) -> str:
    where = " in the shared Commitments table" if rec.get("room_row") else ""
    when = local_when(rec.get("deadline"))
    asked = local_when(rec.get("escalated_at"))
    if rec.get("escalated_at") and rec.get("escalated_to"):
        maybe = " (the ask may not have reached them)" if rec.get("escalated_at_uncertain") else ""
        text = (f"{holder_name(rec['escalated_to'])} was asked to find a solution for {name}'s "
                f"commitment{where}: {_plain(rec)}. It was due {when}. I asked at {asked}{maybe}, "
                "and it is still open.")
    elif rec.get("escalated_at"):
        maybe = " (it may not have reached them)" if rec.get("escalated_at_uncertain") else ""
        text = (f"{name} has not answered the escalation about their commitment{where}: {_plain(rec)}. "
                f"It was due {when}. I escalated it at {asked}{maybe}, and it is still open.")
    else:
        text = f"{name}'s commitment{where} is past due: {_plain(rec)}. It was due {when}, and {_waited(rec, name)}."
    return text[:1].upper() + text[1:]


def _propose_command(rec: dict, options=tuple(PROPOSALS)) -> str:
    ref = f"--room-row {rec['room_row']}" if rec.get("room_row") else rec.get("id")
    return f"{CLI_PATH} propose {ref} --option {'|'.join(options)} --because '<one plain sentence with what you found>'"


def _can_propose(rec: dict) -> tuple:
    return tuple(o for o in PROPOSALS if o != "escalate" or not rec.get("escalated_at"))


def _look_first(rec: dict) -> str:
    """What an overdue row needs before the owner may be asked about it."""
    if rec.get("room_row"):
        close = "set the row's Status to Done or Dropped"
        over = "change the row's Holder"
    else:
        close = f"{CLI_PATH} done {rec['id']}, or {CLI_PATH} drop {rec['id']} --reason '<why>'"
        over = "add a new row with the new --holder, then drop this one"
    text = (f"Look at its real state first. Done already, or no longer needed: close it ({close}). To take it over "
            f"or reassign it: {over}. Only if the owner has to decide, propose it: {_propose_command(rec, _can_propose(rec))}.")
    if not store.has_summary(rec):
        text += f" It has no summary, and needs one first: {_add_summary(rec)}."
    return text


def _add_summary(rec: dict) -> str:
    if rec.get("room_row"):
        return "fill in the row's Action text"
    return f"{CLI_PATH} summary {rec.get('id')} --summary '<one line, nothing private>'"


def _reply_words(rec: dict) -> str:
    """The words for a lead who cannot run the command here; this host's core records them."""
    ref = f"row {rec['room_row']}" if rec.get("room_row") else rec["id"]
    first, *others = _can_propose(rec)
    return (f"If you cannot run these commands, reply here with exactly: \"{ref}: {first}, because <one plain sentence "
            f"with what you found>\" ({' or '.join(others)} in place of {first}), or \"{ref}: done\".")


def _lead_hears(lead: str, room: Optional[str]) -> bool:
    """Whether a notice to the lead can reach it: nothing is posted in the owner's DM, so there it counts as not told."""
    return _is_self(lead, room) or not _owner_dm(room)


def _notify_lead(rec: dict, room: Optional[str], lead: str) -> str:
    """Ask the holder's lead to look into an overdue row; without a proposal the owner is not asked."""
    if _is_self(lead, room):
        return SELF
    if not room:
        return NOT_SENT
    ref = f"Commitments table row {rec['room_row']}" if rec.get("room_row") else f"Commitment {rec['id']}"
    text = (f"{_overdue_text(rec, holder_name(rec.get('holder')))} You are its lead. {_look_first(rec)} The owner is "
            f"not asked without that, and you are reminded while it stays open. {_reply_words(rec)} ({ref}.)")
    return _mention(lead, room, text)


def unproposed_line(rec: dict) -> str:
    """`due`'s line, on every pass, for an overdue row nobody has proposed anything for."""
    ref = f"Commitments table row {rec['room_row']}" if rec.get("room_row") else f"Commitment {rec['id']}"
    told = f" {holder_name(rec.get('lead'))}, its lead, was told at {local_when(rec['lead_notified_at'])}." \
        if rec.get("lead") and rec.get("lead_notified_at") and not rec.get("lead_notified_at_local") else ""
    return (f"NEEDS A PROPOSAL: {ref}, held by {holder_name(rec.get('holder'))}, was due "
            f"{local_when(rec.get('deadline'))}: {_plain(rec)}.{told} {_look_first(rec)}")


def left_open_line(rec: dict) -> str:
    """`due`'s line, on every pass, for an overdue row the owner was asked about and nobody has closed."""
    ref = f"Commitments table row {rec['room_row']}" if rec.get("room_row") else f"Commitment {rec['id']}"
    close = "set the row's Status to Done" if rec.get("room_row") else f"{CLI_PATH} done {rec['id']}"
    return (f"STILL OPEN: {ref}, held by {holder_name(rec.get('holder'))}, was due {local_when(rec.get('deadline'))}: "
            f"{_plain(rec)}. The owner has been asked, so don't ask again. See whether it is done, and close it then ({close}).")


NOT_POSTED = "its reminder was not posted; pass it on if you haven't"


def kept_line(rec: dict, urgent: bool = False) -> str:
    """The line for a holder's reminder that was not posted, because its room is the owner's own DM."""
    to, asked = rec.get("holder"), ""
    if urgent and rec.get("escalated_to"):
        to, asked = rec["escalated_to"], f"The owner asks for a solution to a commitment {rec.get('holder')} holds. "
    return (f"PASS ON to {to}, in a room or DM you share with that agent, never in the owner's DM: "
            f"{asked}{holder_text(rec, urgent)}")


def owner_question(rec: dict) -> tuple:
    """(question, context, options, the proposed choice or None) for the owner: plain words in the question, ids
    only in the context. The proposed choice comes first and says its own name, as its button reads Approve."""
    name = holder_name(rec.get("holder"))
    row = rec.get("room_row")
    choices = {DROP: f"close it; {name} stops working on it", WAIT: "leave it open"}
    if not rec.get("escalated_at"):
        to = escalation_target(rec, rec.get("lead"))
        choices[ESCALATE] = (f"ask {holder_name(to)} to find a solution" if to
                             else f"ping {name} again now, marked urgent")
    label = PROPOSALS.get((store.proposed(rec) or {}).get("option"))
    label = label if label in choices else None
    context = (f"Commitments table row {row}" if row else f"Commitment {rec.get('id')}") + f"; holder {rec.get('holder')}"
    context += f"; proposed: {label}." if label else "."
    options = [f"{k}={k + ': ' + v if k == label else v[:1].upper() + v[1:]}"
               for k, v in sorted(choices.items(), key=lambda kv: kv[0] != label)]
    return _overdue_text(rec, name), context, options, label


_CONTEXT_ID = re.compile(r"\bCommitment (cm-[0-9a-f]{8})\b")
_CONTEXT_PROPOSED = re.compile(r"; proposed: (Drop it|Keep waiting|Escalate)\.\s*$")
_CONTEXT_ROW = re.compile(r"\bCommitments table row ([A-Za-z0-9][A-Za-z0-9_.~-]{0,159});")


def on_click(ws: Path, hooks: Hooks, label: str, context: str) -> str:
    """Do what the owner's button on an overdue card means, for the row its context line names."""
    cid, row = _CONTEXT_ID.search(context or ""), _CONTEXT_ROW.search(context or "")
    if not (cid or row):
        raise ValueError("the context names no commitment")
    target = cid.group(1) if cid else row.group(1)
    if label == APPROVE:
        was = _CONTEXT_PROPOSED.search(context)
        if not was:
            raise ValueError(f"{target}: the context names no proposed choice to approve")
        label = was.group(1)
    if label == WAIT:
        return f"{target}: left open; nothing sent"
    if label == ESCALATE:
        out = escalate(ws, hooks, cid.group(1) if cid else None, None if cid else row.group(1))
        if not (out["escalated"] or out["self_due"] or out.get("kept")):
            raise ValueError(f"{target}: not escalated ({'; '.join(out['errors']) or 'already escalated'})")
        if out.get("kept"):
            return "\n".join([f"{target}: escalated, but nobody has been told yet"] + _kept_escalations(out))
        return f"{target}: escalated" + ("; held by this agent itself, act on it now" if out["self_due"] else "")
    if label == DROP:
        if row:
            return _room_row_dropped(ws, hooks, target)
        store.close(ws, target, "dropped", "the owner dropped it from the overdue card")
        _try_sync(ws, hooks)
        return f"{target}: dropped"
    raise ValueError(f"not a button on the overdue card: {label!r}")


def _kept_escalations(out: dict) -> List[str]:
    return [kept_line(r, urgent=True) for _ok, r in out.get("kept", ())]


class Pending(Exception):
    """The click is not done yet: do not ack it; finish the step named and run on-click again."""


def _room_row_dropped(ws: Path, hooks, rid: str) -> str:
    """Success only once the shared row reads back Dropped (or Done); the scanner never writes Status."""
    try:
        pilot, client = _pilot_client(ws, hooks)
        status = ((client.row(store.SCHEMA, rid) or {}).get("cells") or {}).get("status")
    except Exception as exc:  # noqa: BLE001 — an unreadable row is not a confirmed drop
        raise Pending(f"{rid}: could not read the row back ({type(exc).__name__}); not dropped yet") from None
    if status in ("dropped", "done"):
        return f"{rid}: dropped (the row reads {status})"
    raise Pending(f"{rid}: set the row's Status to Dropped in the shared Commitments table, then run "
                  "on-click again; the click stays pending until the row reads Dropped")


def _surface_owner(rec: dict, room: Optional[str]) -> str:
    question, context, options, label = owner_question(rec)
    if not label:       # the one way to the owner: never without a proposal
        return NOT_SENT
    argv = [sys.executable, str(REPO / "scripts" / "ask-owner.py"), question, "--context", context,
            "--default", label, "--reason", store.proposed(rec)["because"]]
    for option in options:
        argv += ["--option", option]
    rc, out = triggers._run(argv + ["--acts-on-answer", "self", "--unless-open"], timeout=120)
    if rc == 127:
        return UNCERTAIN
    return SENT if rc == 0 else NOT_SENT


@dataclass
class Hooks:
    env: triggers.Env = field(default_factory=triggers.Env)
    room: Callable[[Path], tuple] = store.room_client
    notify_holder: Callable[[dict, Optional[str]], str] = _notify_holder
    surface_owner: Callable[[dict, Optional[str]], str] = _surface_owner
    escalate_holder: Callable[[dict, Optional[str]], str] = _escalate_holder
    escalate_lead: Callable[[dict, Optional[str], str], str] = _escalate_lead
    host: Callable[[], str] = _host
    wall: Callable[[], float] = time.time
    grace: Callable[[], float] = _grace_sec
    reminder_lead: Callable[[], float] = _reminder_lead_sec
    escalation_wait: Callable[[], float] = _escalation_wait_sec
    lead_agent: Callable[[], str] = _lead_mxid
    lead_window: Callable[[], float] = _lead_window_sec
    notify_lead: Callable[[dict, Optional[str], str], str] = _notify_lead
    lead_hears: Callable[[str, Optional[str]], bool] = _lead_hears
    shared: Callable[[], Optional[shared.Pilot]] = shared.configured
    pilot_room: Callable[[Path, str], tuple] = lambda ws, room: store.room_client(ws, room_override=room)


def _set(ws: Path, cid: str, when: Callable[[dict], bool], **changes) -> bool:
    def _apply(records):
        for r in records:
            if r.get("id") == cid and when(r):
                store.touch(r, **changes)
                return True
        return False
    return store.mutate(ws, _apply)


def _close_stale(r: dict, done: str) -> None:
    """Settle an expired claim as an uncertain send, never resent; its `stamp` keeps the recipient."""
    held = r.get(done + "_claim") or {}
    store.touch(r, **{done: store.now_iso(), done + "_claim": None, done + "_uncertain": True,
                      **(held.get("stamp") or {})})


def expire_claims(ws: Path, done: str, now: float, mutate=store.mutate) -> List[str]:
    """Close every `done` claim older than LEASE_SEC as uncertain (no send); the ids closed."""
    key = done + "_claim"

    def _apply(records):
        closed = []
        for r in records:
            held = r.get(key)
            if held and not r.get(done) and now - float(held.get("at") or 0) >= LEASE_SEC:
                _close_stale(r, done)
                closed.append(r.get("id"))
        return closed
    return mutate(ws, _apply)


def _claim(ws: Path, cid: str, done: str, now: float, still: Callable[[dict], bool], mutate=store.mutate,
           stamp: Optional[dict] = None, again: bool = False) -> Optional[str]:
    """A claim token when this pass may send `done`'s message and the row, as it stands under the
    lock, still `still` holds for; "stale" when an old claim was closed. `again`: `done` may be sent more than once."""
    key, token = done + "_claim", secrets.token_hex(8)

    def _apply(records):
        for r in records:
            if r.get("id") != cid or (r.get(done) and not again) or not still(r):
                continue
            held = r.get(key)
            if held and now - float(held.get("at") or 0) < LEASE_SEC:
                return None
            if held:
                _close_stale(r, done)
                return "stale"
            store.touch(r, **{key: {"id": token, "at": now, **({"stamp": stamp} if stamp else {})}})
            return token
        return None
    return mutate(ws, _apply)


def _settle(ws: Path, cid: str, done: str, token: str, outcome: str, mutate=store.mutate,
            unsent: Optional[dict] = None, sent: Optional[dict] = None) -> None:
    """Record the outcome under the claim's lock; `sent` is stamped with a sent outcome, `unsent` with a NOT_SENT."""
    key = done + "_claim"

    def _apply(records):
        for r in records:
            if r.get("id") == cid and (r.get(key) or {}).get("id") == token:
                if outcome in (SELF, KEPT):
                    store.touch(r, **{done: store.now_iso(), key: None, done + "_local": True, **(sent or {}),
                                      **({done + "_kept": True} if outcome == KEPT else {})})
                elif outcome == SENT:
                    store.touch(r, **{done: store.now_iso(), key: None, **(sent or {})})
                elif outcome == NOT_SENT:
                    store.touch(r, **{key: None, **(unsent or {})})
    mutate(ws, _apply)


def _send_once(ws: Path, rec: dict, done: str, send: Callable[[], str], hooks: Hooks, out: dict, ok: str,
               what: str, still: Callable[[dict], bool], mutate=store.mutate,
               self_bucket: str = "self_due", unsent: Optional[dict] = None,
               sent: Optional[dict] = None, again: bool = False) -> None:
    _send_together(ws, [rec], done, lambda _: send(), hooks, out, ok, what, still, mutate,
                   self_bucket, unsent, sent, again)


def _send_together(ws: Path, recs: list, done: str, send: Callable[[list], str], hooks: Hooks, out: dict, ok: str,
                   what: str, still: Callable[[dict], bool], mutate=store.mutate,
                   self_bucket: str = "self_due", unsent: Optional[dict] = None, sent: Optional[dict] = None,
                   again: bool = False, check: Callable[[dict], bool] = lambda rec: True) -> None:
    """One `send` for the rows this pass could claim and `check` passes; each records its outcome.
    A row claimed elsewhere, or whose old claim was closed, is left out."""
    claimed = []
    for rec in recs:
        token = _claim(ws, rec["id"], done, hooks.wall(), still, mutate, sent, again)
        if token == "stale":
            out["errors"].append(f"{rec['id']}: an earlier {what} may or may not have gone out; not repeated")
        elif token is not None:
            claimed.append((rec, token, check(rec)))
    going = [rec for rec, _token, passed in claimed if passed]
    result = send(going) if going else NOT_SENT
    for rec, token, passed in claimed:
        outcome = result if passed else NOT_SENT
        _settle(ws, rec["id"], done, token, outcome, mutate, unsent, sent)
        if outcome == SELF:
            out[self_bucket].append(rec["id"])
        elif outcome == KEPT:
            out.setdefault("kept", []).append((ok, rec))
        elif outcome == SENT:
            out[ok].append(rec["id"])
        else:
            out["errors"].append(f"{rec['id']}: {what} {outcome}"
                                 + ("; retried next pass" if outcome == NOT_SENT else "; held, not repeated"))


def due(ws: Path, hooks: Hooks) -> dict:
    """{"due": [records], "fired", "notified", "surfaced", "filed": [ids], "errors": [str]}."""
    out = {"fired": [], "notified": [], "surfaced": [], "filed": [], "errors": [], "shared_due": [],
           "self_due": [], "lead_notified": [], "lead_self": [], "unproposed": [],
           "left_open": []}
    pilot = hooks.shared()
    client, room, pilot_client, rows = None, None, None, None
    local_shared = False
    if pilot:
        client, room = hooks.room(ws)
        local_shared = client is not None and room == pilot.room
        scan_here = bool(pilot.scanner and hooks.host() == pilot.scanner)
        if local_shared or scan_here:
            pilot_client, target = (client, room) if local_shared else hooks.pilot_room(ws, pilot.room)
            if pilot_client is not None and target == pilot.room:
                try:
                    rows = pilot_client.rows(store.SCHEMA)
                    if local_shared:
                        shared.reconcile_local(ws, rows)
                except Exception as exc:  # noqa: BLE001
                    rows = None
                    out["errors"].append(f"shared room read failed ({type(exc).__name__})")
            else:
                out["errors"].append("shared pilot is not routed to its configured room")

    def can_notice(rec):
        if not local_shared or not rec.get("summary"):
            return True
        if rows is None:
            return False
        try:
            return shared.local_open(client, ws, rec["id"])
        except Exception:  # noqa: BLE001 — no stale sends when room state is unknown
            out["errors"].append(f"{rec['id']}: could not recheck room status; no notice sent")
            return False

    for rec in [r for r in store.read(ws) if r.get("status") == "open"]:
        try:
            hit = triggers.fired(triggers.parse(rec["trigger"]), rec["created_at"], hooks.env)
        except Exception as exc:  # noqa: BLE001 — one unreadable trigger leaves its row open
            out["errors"].append(f"{rec['id']}: trigger {rec['trigger']}: {type(exc).__name__}: {exc}")
            continue
        if hit and _set(ws, rec["id"], lambda r: r.get("status") == "open", status="due",
                        fired_at=store.now_iso(), **({"waits_on": hit} if hit == triggers.CLOSED else {})):
            out["fired"].append(rec["id"])
    now, grace, lead_sec = hooks.env.now(), hooks.grace(), hooks.reminder_lead()

    def remind(r):
        return (r.get("status") == "due" and not r.get("notified_at")) or store.reminder_due(r, now, lead_sec)
    pending = [r for r in store.read(ws) if remind(r)]

    def stage(r):
        return store.owner_stage(r, now, grace, hooks.escalation_wait())

    def ready(r):
        return bool(store.proposed(r))
    lead = hooks.lead_agent()
    if not pilot and (pending or any(int(r.get("rev") or 0) > int(r.get("synced_rev") or 0)
                                     or (lead and stage(r) and not ready(r)) for r in store.read(ws))):
        client, room = hooks.room(ws)
        if client is None:
            out["errors"].append(f"room: not reached ({room}); rows held locally")
            room = None
    later = set()       # not listed this time, so not recorded as reminded either
    for holder in dict.fromkeys(r["holder"] for r in pending):
        recs = [r for r in pending if r["holder"] == holder]
        rest = [r for r in recs if store.has_summary(r)][LIST_MAX:] if _posted(holder, room) else []
        held = {r["id"] for r in rest}
        later |= held

        def tell(going, more=len(rest)):     # a crash before _settle holds every row claimed here, none of them resent
            return hooks.notify_holder({**going[0], "bundle": going, "later": more} if len(going) > 1 else going[0], room)
        _send_together(ws, [r for r in recs if r["id"] not in held], "notified_at", tell, hooks, out,
                       "notified", f"message to holder {holder}", remind, check=can_notice)
    reminded_now = later | set(out["notified"]) | set(out["self_due"]) | {r["id"] for ok, r in out.get("kept", ()) if ok == "notified"}
    for cid in expire_claims(ws, "escalated_at", hooks.wall()):
        out["errors"].append(f"{cid}: an earlier escalation may or may not have gone out; not repeated")

    def unproposed(r):
        return bool(stage(r)) and not ready(r)
    for rec in [r for r in store.read(ws) if stage(r) and r["id"] not in reminded_now]:
        if ready(rec):
            key = stage(rec)
            _send_once(ws, rec, key,
                       lambda rec=rec: hooks.surface_owner({**rec, "lead": lead}, room) if can_notice(rec) else NOT_SENT,
                       hooks, out, "surfaced", "overdue question to the owner",
                       lambda r, key=key: stage(r) == key and ready(r))
        elif lead and room and lead != rec.get("holder") and hooks.lead_hears(lead, room):
            _send_once(ws, rec, "lead_notified_at",
                       lambda rec=rec: hooks.notify_lead(rec, room, lead) if can_notice(rec) else NOT_SENT,
                       hooks, out, "lead_notified", f"overdue report to the lead {lead}",
                       lambda r: unproposed(r) and store.lead_again_due(r, now, hooks.lead_window()),
                       self_bucket="lead_self", unsent={"lead_unreached_at": store.now_iso()},
                       sent=shared.lead_round(rec), again=True)
    out["unproposed"] = [{**r, "lead": lead} for r in store.read(ws) if unproposed(r) and r["id"] not in reminded_now]
    out["left_open"] = [r for r in store.read(ws) if store.left_open(r, now)]
    if pilot and rows is not None and scan_here:
        def send(rec, marker, attempt, bucket, reason, still=lambda r: True, self_bucket="self_due", unsent=None,
                 sent=None, again=False):
            return _send_once(ws, rec, marker, attempt, hooks, out, bucket, reason, still, store.mutate_shared,
                              self_bucket, unsent, sent, again)
        for rid in expire_claims(ws, "escalated_at", hooks.wall(), store.mutate_shared):
            out["errors"].append(f"{rid}: an earlier escalation may or may not have gone out; not repeated")
        shared.scan(ws, pilot_client, pilot, rows, hooks, out, send, NOT_SENT)
    if client is not None and (not local_shared or rows is not None):
        out["filed"], errs = store.sync(ws, client, hooks.host(), shared=local_shared)
        out["errors"] += errs
    out["due"] = [r for r in store.read(ws) if r.get("status") == "due"]
    return out


def _pilot_client(ws: Path, hooks: Hooks) -> tuple:
    pilot = hooks.shared()
    if not pilot:
        raise ValueError("no shared Commitments room is configured")
    client, target = hooks.room(ws)
    if client is None or target != pilot.room:
        client, target = hooks.pilot_room(ws, pilot.room)
    if client is None or target != pilot.room:
        raise ValueError(f"the shared Commitments room was not reached ({target})")
    return pilot, client


def escalate(ws: Path, hooks: Hooks, cid: Optional[str] = None, room_row: Optional[str] = None) -> dict:
    """The owner's Escalate: ask the holder's lead to find a solution (with no separate lead, ping the
    holder again), marked urgent, and stamp `escalated_at` and `escalated_to` with the send."""
    out = {"escalated": [], "self_due": [], "errors": []}
    lead = hooks.lead_agent()

    def send(rec, room, mutate, marker=None):
        to = escalation_target({**rec, **(marker or {})}, lead)
        attempt = (lambda: hooks.escalate_lead(rec, room, to)) if to else (lambda: hooks.escalate_holder(rec, room))

        def still(r):
            return (r.get("status", "open") in store.OPEN and not r.get("escalated_at")
                    and escalation_target({**rec, **r}, lead) == to)
        _send_once(ws, rec, "escalated_at", attempt, hooks, out, "escalated",
                   f"escalation to {'the lead' if to else 'the holder'}", still, mutate,
                   sent={"escalated_to": to, "lead_rounds": 0})
        out["kept"] = [(ok, {**r, "escalated_to": to}) for ok, r in out.get("kept", ())]
    if room_row:
        pilot, client = _pilot_client(ws, hooks)
        rec = shared.open_row(ws, client, pilot, room_row)
        send(rec, pilot.room, store.mutate_shared,
             shared.claim_record(ws, rec["id"]))
        return out
    rec = next((r for r in store.read(ws) if r.get("id") == cid), None)
    if rec is None:
        raise store.StoreError(f"no commitment {cid}")
    if rec.get("status") not in store.OPEN:
        raise ValueError(f"{cid} is {rec.get('status')}; nothing to escalate")
    client, room = hooks.room(ws)
    send(rec, room if client else None, store.mutate)
    return out


def propose(ws: Path, hooks: Hooks, option: str, because: str, cid: Optional[str] = None,
            room_row: Optional[str] = None) -> str:
    """Record what the owner is to be asked about an overdue row, by whoever looked into it; the row's name."""
    if room_row:
        pilot, client = _pilot_client(ws, hooks)
        seen = shared.open_row(ws, client, pilot, room_row)
        rec = {**shared.claim_record(ws, seen["id"]), **seen}
    else:
        rec = next((r for r in store.read(ws) if r.get("id") == cid), None)
        if rec is None:
            raise store.StoreError(f"no commitment {cid}")
    name = room_row or cid
    if rec.get("status") not in store.OPEN:
        raise ValueError(f"{name} is {rec.get('status')}; nothing to propose")
    if not store.overdue(rec, hooks.env.now()):
        raise ValueError(f"{name} is not past its deadline; the owner is not asked about it")
    if not store.has_summary(rec):
        raise ValueError(f"{name} has no summary the owner may read; add one first: {_add_summary(rec)}")
    if rec.get("escalated_at") and option == "escalate":
        raise ValueError(f"{name} is escalated already; propose drop or wait")
    if rec.get("escalation_surfaced_at" if rec.get("escalated_at") else "surfaced_at"):
        raise ValueError(f"{name}: the owner has been asked already")
    (store.mutate_shared if room_row else store.mutate)(
        ws, lambda records: store.set_proposal(records, rec["id"], option, because, _self_mxid()))
    return name


def _try_sync(ws: Path, hooks: Hooks) -> None:
    client, why = hooks.room(ws)
    if client is None:
        print(f"commitments: held locally, room not reached ({why}); `due` files it", file=sys.stderr)
        return
    pilot = hooks.shared()
    _, errors = store.sync(ws, client, hooks.host(), shared=bool(pilot and why == pilot.room))
    for e in errors:
        print(f"commitments: held locally, {e}; `due` files it", file=sys.stderr)


def _line(r: dict) -> str:
    return "\t".join(str(r.get(k) or "") for k in ("id", "status", "holder", "trigger", "action", "waits_on"))


def main(argv: Optional[List[str]] = None, workspace: Optional[Path] = None,
         hooks: Optional[Hooks] = None) -> int:
    ap = argparse.ArgumentParser(prog="commitments.py", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add")
    for flag in ("--asked-by", "--quote", "--holder", "--trigger", "--do", "--from"):
        p.add_argument(flag, required=True)
    p.add_argument("--link")
    p.add_argument("--deadline")
    p.add_argument("--time-is", choices=tuple(TIME_IS), help="whose a due time more than two hours away is: "
                   + "; ".join(f"{k}: {v}" for k, v in TIME_IS.items()))
    p.add_argument("--waits-on", help="with --time-is person or outside: who or what it waits for")
    p.add_argument("--summary", help="what the commitments room may read when the ask was made elsewhere")
    p = sub.add_parser("summary", help="give an open row its summary, or change it")
    p.add_argument("id")
    p.add_argument("--summary", required=True)
    p = sub.add_parser("list")
    p.add_argument("--holder")
    p.add_argument("--all", action="store_true")
    sub.add_parser("due")
    p = sub.add_parser("on-click", help="act on the owner's button on an overdue card")
    p.add_argument("--label", required=True, choices=(APPROVE, DROP, WAIT, ESCALATE))
    p.add_argument("--context", required=True, help="the card's context line (names the commitment)")
    p = sub.add_parser("propose", help="what to ask the owner about an overdue row, after looking at its real state")
    p.add_argument("id", nargs="?")
    p.add_argument("--room-row", help="a row of the shared Commitments table instead of a local id")
    p.add_argument("--option", required=True, choices=tuple(PROPOSALS))
    p.add_argument("--because", required=True, help="one plain sentence with what you found; the owner reads it")
    p = sub.add_parser("escalate")
    p.add_argument("id", nargs="?")
    p.add_argument("--room-row", help="a row of the shared Commitments table instead of a local id")
    p = sub.add_parser("done")
    p.add_argument("id")
    p = sub.add_parser("drop")
    p.add_argument("id")
    p.add_argument("--reason", required=True)
    a = ap.parse_args(argv)
    hooks = hooks or Hooks()
    if workspace is None:
        from workspace_default import resolve_workspace  # noqa: PLC0415 — heavy loader
        workspace = resolve_workspace(migrate=False)
    ws = Path(workspace)
    try:
        if a.cmd == "add":
            if not (a.summary or "").strip() and not _is_self(a.holder, None):
                # Held by someone else, its reminders and overdue notices have no words to show.
                raise ValueError("a row someone else holds needs --summary, one line it may be shown by "
                                 "(never the ask's own words if they are private), "
                                 "e.g. --summary \"<one line, nothing private>\"")
            waits_on = (a.waits_on or "").strip() or ("the owner's own time" if a.time_is == "owner" else None)
            far = _far_deadline_sec()
            due_at = _due_time(a.deadline, a.trigger)
            if (far > 0 and due_at is not None and due_at.timestamp() - hooks.wall() > far
                    and not (a.time_is and waits_on)):
                raise ValueError(_far_refusal(due_at, far, a.time_is))
            rec = store.add(ws, asked_by=a.asked_by, quote=a.quote, holder=a.holder, trigger=a.trigger,
                            action=a.do, from_task=getattr(a, "from"), link=a.link, deadline=a.deadline,
                            summary=a.summary, waits_on=waits_on)
            print(rec["id"])
            _try_sync(ws, hooks)
        elif a.cmd == "summary":
            if not store.ID_RE.match(a.id):
                raise ValueError(f"not a commitment id: {a.id!r}")
            print(store.set_summary(ws, a.id, a.summary)["id"])
            _try_sync(ws, hooks)
        elif a.cmd == "list":
            for r in store.read(ws):
                if (a.all or r.get("status") in store.OPEN) and (not a.holder or r.get("holder") == a.holder):
                    print(_line(r))
        elif a.cmd == "due":
            out = due(ws, hooks)
            for r in out["due"]:
                print(f"{r['id']}\t{r['holder']}\t{r['action']}" + (f"\t({r['waits_on']})" if r.get("waits_on") else "") + (f"\t({NOT_POSTED})" if r.get("notified_at_kept") else ""))
            for rid in out["shared_due"]:
                print(f"Shared commitment {rid} is due; see the room table."
                      + (f" ({NOT_POSTED})" if rid in out.get("shared_kept", ()) else ""))
            for rid in out.get("self_due", ()):
                print(f"Commitment {rid} is due and held by this agent itself; no room mention was sent.")
            for _ok, r in out.get("kept", ()):
                print(kept_line(r))
            for r in out.get("unproposed", ()):
                print(unproposed_line(r))
            for r in out.get("left_open", ()):
                print(left_open_line(r))
            if out["due"]:
                print(REMINDER)
            for e in out["errors"]:
                print(f"commitments: {e}", file=sys.stderr)
        elif a.cmd == "on-click":
            print(on_click(ws, hooks, a.label, a.context))
        elif a.cmd == "propose":
            if bool(a.id) == bool(a.room_row) or (a.id and not store.ID_RE.match(a.id)):
                raise ValueError("propose takes one commitment id, or --room-row <row>")
            name = propose(ws, hooks, a.option, a.because, a.id, a.room_row)
            print(f"{name}: proposed; the owner is asked at the next `due`.")
        elif a.cmd == "escalate":
            if bool(a.id) == bool(a.room_row) or (a.id and not store.ID_RE.match(a.id)):
                raise ValueError("escalate takes one commitment id, or --room-row <row>")
            out = escalate(ws, hooks, a.id, a.room_row)
            for rid in out["escalated"]:
                print(f"Escalated {rid}: its holder was mentioned again, marked urgent.")
            for rid in out["self_due"]:
                print(f"{rid} is held by this agent itself: act on it now; no mention was sent.")
            for e in out["errors"]:
                print(f"commitments: {e}", file=sys.stderr)
            for line in _kept_escalations(out):
                print(line)
            if not (out["escalated"] or out["self_due"] or out.get("kept")):
                print("commitments: not escalated (already escalated, or the send failed)", file=sys.stderr)
                return 1
        else:
            if not store.ID_RE.match(a.id):
                raise ValueError(f"not a commitment id: {a.id!r}")
            rec = store.close(ws, a.id, "done" if a.cmd == "done" else "dropped",
                              getattr(a, "reason", None))
            print(_line(rec))
            _try_sync(ws, hooks)
    except Pending as exc:
        print(f"pending: {exc}")
        return 3
    except (ValueError, store.StoreError) as exc:
        print(f"commitments: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
