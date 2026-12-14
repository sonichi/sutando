#!/usr/bin/env python3
"""A room question's answer, read from the platform's own record and never from task text.

`room.question.inspect` is the server's record of a question: who asked it, who may answer, its
status and the accepted answer with the respondent and time. `operation.inspect` is its record of
the `room.question.ask` call a stored operation id names. Both are read as this session's own
agent through the room-ops capability (`room_ops.py action read|operation`), located here among
the installed skills and run as a child process, so no credential enters this process.

- `receipt(result)`: the structured receipt of one inspected question.
- `refusals(receipt, ...)`: why that receipt does not prove the expected person's answer; empty
  when it does. The respondent must be one of the question's target members. `mismatches` is
  its part that ties a question to a stored ask (room, target, prompt).
- `inspect_question` / `lookup_operation`: the two reads, each (state, value, why).
- `asks_in_journal`: what this host's own Action journal says the task asked, so "the server
  knows no such operation" is read as not posted only when the journal agrees.

What the record does not carry: an immutable subject (the action, repository, change or commit
the answer approves, or the agent it authorizes), a revoked or superseded state, and a receipt
scoped to the owner and the acting agent. A caller that needs those must not infer them from here.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

# The skill directories that provide room Actions, and the command in them.
CAPABILITY_SKILLS = ("agent-room-ops",)
CLI_MODULE = "room_ops.py"
INSPECT = "room.question.inspect"
ASK = "room.question.ask"
FOUND, ABSENT, UNKNOWN = "found", "absent", "unknown"
# The one terminal status that posts a question, and the one record that says nothing was sent.
SUCCEEDED, NOT_STARTED, NOT_DISPATCHED = "succeeded", "not_started", "not_dispatched"
READ_TIMEOUT_SEC = 60.0
# What a question's record must carry to be judged at all.
REQUIRED = ("prompt", "status", "created_by")


def room_ops_cli(workspace) -> Optional[Path]:
    """The installed room-ops command: the workspace's skills first, then this checkout's."""
    for base in (Path(workspace) / "skills", REPO / "skills"):
        for name in CAPABILITY_SKILLS:
            p = base / name / CLI_MODULE
            if p.is_file():
                return p
    return None


def platform_read(workspace, verb: str, room: str, name: str, arguments: Optional[dict] = None,
                  runner=subprocess.run, timeout: float = READ_TIMEOUT_SEC) -> dict:
    """One read as this session's agent: the command's own {ok, state, result | code, reason};
    {ok: False, state: "unavailable", reason} when it could not be run or said nothing readable."""
    cli = room_ops_cli(workspace)
    if cli is None:
        return {"ok": False, "state": "unavailable", "reason": "no room Action capability installed "
                                                               f"({' or '.join(CAPABILITY_SKILLS)})"}
    argv = [sys.executable, str(cli), "action", verb, room, name]
    if arguments is not None:
        argv += ["--args", json.dumps(arguments)]
    try:
        done = runner(argv, capture_output=True, text=True, timeout=timeout)
        out = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return {"ok": False, "state": "unavailable", "reason": f"{verb} {name}: {type(e).__name__}"}
    if not isinstance(out, dict):
        return {"ok": False, "state": "unavailable", "reason": f"{verb} {name}: not a JSON object"}
    return out


def receipt(result) -> Optional[dict]:
    """The structured receipt of an inspected question; None when the result is not one."""
    q = result.get("question") if isinstance(result, dict) else None
    if not isinstance(q, dict) or not isinstance(q.get("question_id"), str):
        return None
    answer = q.get("accepted_answer") if isinstance(q.get("accepted_answer"), dict) else {}
    options = [o for o in q.get("options") or [] if isinstance(o, dict)]
    option_id = answer.get("option_id") if answer.get("kind") == "choice" else None
    missing = [k for k in REQUIRED if not isinstance(q.get(k), str) or not q[k]]
    missing += [k for k in ("options", "target_members") if k not in q or not isinstance(q[k], (list, type(None)))]
    if not isinstance(result.get("room_id"), str) or not result["room_id"]:
        missing.append("room_id")
    label = next((o.get("label") for o in options if o.get("id") == option_id), None) if option_id else None
    targets = q.get("target_members")
    return {
        "question_id": q["question_id"], "room_id": result.get("room_id"), "event_id": result.get("event_id"),
        "status": q.get("status"), "created_by": q.get("created_by"), "created_at": q.get("created_at"),
        "expires_at": q.get("expires_at"), "revision": q.get("revision"), "prompt": q.get("prompt"),
        "target_members": [t for t in targets if isinstance(t, str)] if isinstance(targets, list) else [],
        "answerable_by": q.get("answerable_by"), "options": [{"id": o.get("id"), "label": o.get("label")}
                                                             for o in options],
        "respondent": answer.get("respondent"), "answer_kind": answer.get("kind"),
        "option_id": option_id, "option_label": label, "text": answer.get("text"),
        "accepted_at": answer.get("accepted_at"), "missing": missing,
    }


def choices(options) -> list:
    """(id, label) per option, in order: the form two option sets are compared in."""
    return [(o.get("id"), o.get("label")) for o in options or [] if isinstance(o, dict)]


def mismatches(rcpt: dict, *, owner: Optional[str] = None, room: Optional[str] = None,
               prompt: Optional[str] = None, options=None, creator: Optional[str] = None) -> list:
    """Why this is not the question a stored ask made, by each fact given; [] when it is."""
    why = []
    if options is not None and choices(rcpt.get("options")) != choices(options):
        why.append("the question's choices are not the ones that were asked")
    if creator is not None and rcpt.get("created_by") != creator:
        why.append("the question was not created by the agent whose operation asked it")
    if owner is not None and rcpt.get("target_members") != [owner]:
        why.append("the question's target members are not exactly the person it was asked of")
    if room is not None and rcpt.get("room_id") != room:
        why.append("the question is in another room than the one it was asked in")
    if prompt is not None and rcpt.get("prompt") != prompt:
        why.append("the question's prompt is not the one that was asked")
    return why


def refusals(rcpt: dict, *, owner: Optional[str] = None, room: Optional[str] = None,
             option: Optional[str] = None, prompt: Optional[str] = None, options=None,
             creator: Optional[str] = None) -> list:
    """Why this receipt is not the expected answer; [] when it is. Always: answered, with a
    respondent who is one of the target members. Each expectation given is checked too."""
    why = []
    if rcpt.get("status") != "answered":
        why.append(f"the question is {rcpt.get('status') or 'in no known state'}, not answered")
    who = rcpt.get("respondent")
    if not who:
        why.append("the record names no respondent")
    elif who not in rcpt.get("target_members", []):
        why.append(f"the respondent {who} is not one of the question's target members")
    if owner is not None and who and who != owner:
        why.append(f"the respondent {who} is not the person the question was asked of")
    why += mismatches(rcpt, owner=owner, room=room, prompt=prompt, options=options, creator=creator)
    if option is not None and rcpt.get("option_id") != option:
        why.append(f"the selected option is {rcpt.get('option_id')!r}, not {option!r}")
    return why


def inspect_question(workspace, room: str, question_id: str, read=None) -> tuple:
    """(FOUND, receipt, ""), (ABSENT, None, why) when the server knows no such question, or
    (UNKNOWN, None, why) when it could not be read."""
    out = (read or platform_read)(workspace, "read", room, INSPECT, {"question_id": question_id})
    if out.get("ok"):
        rcpt = receipt(out.get("result"))
        if rcpt is not None and rcpt["question_id"] == question_id and rcpt["missing"]:
            return UNKNOWN, None, f"the server's record is incomplete (no {', '.join(rcpt['missing'])})"
        if rcpt is not None and rcpt["question_id"] == question_id:
            return FOUND, rcpt, ""
        return UNKNOWN, None, "the server's answer is not that question's record"
    why = str(out.get("reason") or out.get("state") or "not read")
    return (ABSENT if out.get("code") == "NOT_FOUND" else UNKNOWN), None, why


def lookup_operation(workspace, room: str, operation_id: str, read=None) -> tuple:
    """What became of a `room.question.ask` sent under this operation id. Checked in this order,
    and the question id is read only after all of them: the record's own reference (its operation
    id or client operation id) is the one asked for; its status is the terminal success; it names
    this action, this room and the agent it is bound to. Then (FOUND, {"question_id", "actor"}, "").
    (ABSENT, None, why) only when the server holds no such operation, or its record of that
    reference says it was never dispatched; a failed, pending, running, inconsistent or incomplete
    record is (UNKNOWN, None, why), since none of those says that nothing was posted."""
    out = (read or platform_read)(workspace, "operation", room, operation_id)
    if not out.get("ok"):
        why = str(out.get("reason") or out.get("state") or "not read")
        return (ABSENT if out.get("code") == "NOT_FOUND" else UNKNOWN), None, why
    op = (out.get("result") or {}).get("operation")
    if not isinstance(op, dict):
        return UNKNOWN, None, "the server's answer holds no operation record"
    if operation_id not in (op.get("operation_id"), op.get("client_operation_id")):
        return UNKNOWN, None, "the server's record is of another operation than the one asked for"
    status = op.get("status")
    if status == NOT_STARTED and op.get("dispatch_state") == NOT_DISPATCHED:
        return ABSENT, None, "the operation was never dispatched"
    if status != SUCCEEDED:
        return UNKNOWN, None, f"the operation is {status or 'in no known state'}, not {SUCCEEDED}"
    binding = op.get("binding") if isinstance(op.get("binding"), dict) else {}
    actor = binding.get("actor")
    lacks = [name for name, v in (("action", op.get("action")), ("room_id", op.get("room_id")),
                                  ("binding.actor", actor)) if not isinstance(v, str) or not v]
    if lacks:
        return UNKNOWN, None, f"the server's operation record is incomplete (no {', '.join(lacks)})"
    if op["action"] != ASK or op["room_id"] != room:
        return UNKNOWN, None, "the operation is not a question asked in that room"
    result = op.get("result") if isinstance(op.get("result"), dict) else {}
    qid = result.get("question_id")
    if not isinstance(qid, str) or not qid:
        return UNKNOWN, None, "the operation succeeded and its record names no question"
    return FOUND, {"question_id": qid, "actor": actor}, ""


def asks_in_journal(workspace, task_id: str) -> Optional[dict]:
    """{operation id: outcome status or None} for each `room.question.ask` this host's Action
    journal ties to the task; None when the journal cannot be read or a damaged line names the
    task. An empty dict says only that none is in the journal as kept now."""
    import agent_turn  # noqa: PLC0415
    from workspace_default import status_path  # noqa: PLC0415
    live = status_path(agent_turn.ROOM_ACTIONS_NAME, Path(workspace))
    asks: dict = {}
    status: dict = {}
    for path in (live.with_name(live.name + ".1"), live):
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError):
            return None
        for line in text.split("\n"):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                rec = None
            if not isinstance(rec, dict):
                if task_id in line:
                    return None
                continue
            op = rec.get("operation_id")
            if rec.get("record_type") == agent_turn.OUTCOME and isinstance(op, str):
                status[op] = rec.get("operation_status")
            elif (rec.get("record_type") == agent_turn.INTENT and rec.get("action") == ASK
                  and (rec.get("task_id") == task_id or str(rec.get("turn_id") or "").startswith(f"{task_id}_g"))):
                if not isinstance(op, str):
                    return None
                asks[op] = None
    return {op: status.get(op) for op in asks}
