#!/usr/bin/env python3
# DEPRECATION NOTICE: room ops is being replaced by the AG2 Space MCP; use its room Actions.
# Kept only as the fallback when the MCP is unreachable (see SKILL.md).
"""room-ops — an agent's room-participation capability collection (one skill).

A single gateway-only client surface for everything an agent does in a room beyond
the task inbox: read history, send/fetch native media, react to events, … Each
capability is a module sharing `_gateway.py` (gateway coords + the per-agent gate +
graceful-degrade); this file is the unified CLI that dispatches to them.

    python3 room_ops.py read   <room> [--limit N] [--before tok] [--agent mxid]
    python3 room_ops.py fetch  <ref>  [--room r] [--agent mxid]      # media in
    python3 room_ops.py send   <room> <path> [--caption c] [--agent mxid]  # media out
    python3 room_ops.py react  <room> <event_id> (--ack received|working|done|fail | --key 🎉) [--agent mxid]
    python3 room_ops.py unreact <room> <event_id> (--ack … | --key …) [--agent mxid]
    python3 room_ops.py join   <room> [--agent mxid]                 # accept own invite
    python3 room_ops.py rooms  [--agent mxid]                        # joined-rooms list
    python3 room_ops.py members <room_id> [--agent mxid]             # room member list
    python3 room_ops.py events emit <room> --type space.ag2.app.x --content '{"k":1}'
    python3 room_ops.py events subscribe <room> --types a,b [--filters json]
    python3 room_ops.py events unsubscribe <room>
    python3 room_ops.py events list
    python3 room_ops.py events pull [--cursor N] [--wait S]
    python3 room_ops.py events stream [--cursor-file PATH] [--once] [--max-events N]
    python3 room_ops.py action describe|read|execute <room> room.commons.<x> [--args JSON | --args-file PATH]
                               (--task-file TASK | --no-task) [--operation-id ID] [--agent mxid]  # Commons Actions,
                               # plus the named room Actions in action.NAMED
    python3 room_ops.py action operation <room> <operation-id>      # what became of an execute (read-only)
    python3 room_ops.py skills list|publish|contribute|install|resume|confirm <room> ...
    python3 room_ops.py capabilities                                 # supported commands + say flags

Every subcommand prints a structured JSON result and **exits 0** for any
structured result (a graceful `ok:false` "no context / no-op" is not a failed
task); usage errors exit 2. `say` and `mention` into the owner's DM exit 4, with nothing sent, when an
installed `message_gate` has a question; the same command again goes out. `--strict`, placed BEFORE the subcommand, is the
opt-in exception: it exits 1 on `ok:false`, for shell callers that gate on the
exit code. The default is unchanged. See SKILL.md for the boundary + the parity epic.
`events stream` is the one JSONL surface: one compact JSON line per delivered
event (journal-friendly), then a one-line summary.
"""
from __future__ import annotations

import json
import os
import sys
import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import read as _read       # noqa: E402
import media as _media     # noqa: E402
import react as _react     # noqa: E402
import join as _join       # noqa: E402
import resolve as _resolve # noqa: E402
import mention as _mention # noqa: E402
import say as _say         # noqa: E402
import rooms as _rooms     # noqa: E402
import members as _members # noqa: E402
import events as _events   # noqa: E402
import history as _history # noqa: E402
import action as _action   # noqa: E402
import _gateway            # noqa: E402


def _record_say(res):
    """Note a successful `say` in the turn ledger, so the Stop hook can see it.

    `say` writes nothing to disk, so a turn that replies this way left no record
    anywhere and read as silence to `src/check-pending-tasks.sh`.

    RECORDS ON `ok`, NOT ON AN EVENT ID. `receipt.classify` returns CONFIRMED (an
    id came back) and UNCONFIRMED (HTTP 200, no id) — both `ok: true` — and the
    repo already chose fail-open for the missing id there, on the grounds that the
    message probably landed. Requiring an id here would adopt the opposite policy
    two files apart, and its failure lands on a Stop GATE: the agent would be
    refused a turn ending it had already earned, with no action left that clears
    it. `ok: false` (refused, gated, transport error) never records.

    Never raises: this is bookkeeping after a message that already went out, and
    the whole skill must keep working on an install where `src/` is not reachable.
    """
    try:
        if not (isinstance(res, dict) and res.get("ok")):
            return
        repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
        sys.path.insert(0, os.path.join(repo, "src"))
        import turn_ledger  # noqa: PLC0415 — optional, and only on the send path
        turn_ledger.record_send("room", res.get("room_id") or "")
    except Exception:
        pass


def _message_question(room_id, thread_root, text):
    """What an installed skill's `message_gate` (skills/MANIFEST.md) asks before `text` goes to the owner's
    DM, or "". Any fault, in a gate or in finding one, lets the message go."""
    if not _gateway._core_src_on_path():
        return ""
    import importlib.util
    try:
        import connections
        import skill_roots
        from workspace_default import resolve_workspace
        workspace = resolve_workspace(migrate=False)
        if not connections.is_owner_dm(room_id, workspace):
            return ""
        roots = skill_roots.skill_roots(workspace)
        gates = skill_roots.declared_scripts("message_gate", roots, (".py",))
        broken = {n for n, _ in skill_roots.declared_values("message_gate", roots)} - {n for n, _ in gates}
    except Exception as e:  # noqa: BLE001 - a message never waits on a gate
        print(f"message gates not run ({type(e).__name__})", file=sys.stderr)
        return ""
    for name in sorted(broken):
        print(f"message gate of {name} not run (its script is missing or outside the skill)", file=sys.stderr)
    for name, script in gates:
        try:
            spec = importlib.util.spec_from_file_location("message_gate", script)
            gate = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(gate)
            question = gate.check_message(room_id, thread_root, text, workspace)
        except (Exception, SystemExit) as e:  # noqa: BLE001
            print(f"message gate of {name} not run ({type(e).__name__})", file=sys.stderr)
            continue
        if question:
            return str(question)
    return ""


def _held(a):
    """True when a gate asks about this `say` or `mention`: the question is printed and nothing is sent."""
    question = "" if a.machine_notice else _message_question(a.room_id, a.thread_root, a.message)
    if question:
        print(json.dumps({"ok": False, "room_id": a.room_id, "state": "not_sent", "posted": False,
                          "reason": question}, indent=2, ensure_ascii=False))
    return bool(question)


def _strict_rc(res, strict):
    """Default stays 0 on a failed op: callers batch these and read `ok`.
    --strict is for shell callers, where exit 0 reads as delivered."""
    return 1 if strict and isinstance(res, dict) and res.get("ok") is False else 0


def _events_stream(a):
    """`events stream`: one compact JSON line per event (journal-friendly), a
    one-line JSON summary last. Exits 0 for any structured outcome unless
    --strict, which exits 1 on ok:false — a
    disconnect without --cursor-file is a structured ok:false, not a crash.
    With --cursor-file the durable-cursor wrapper reconnects forever (#184);
    without it, one connection is made and its end is reported."""
    max_events = 1 if a.once else a.max_events
    seen = {"n": 0, "cursor": None}

    def on_event(cur, envelope):
        seen["n"] += 1
        seen["cursor"] = cur
        print(json.dumps(envelope, ensure_ascii=False), flush=True)

    try:
        if a.cursor_file:
            cur = _events.stream_with_resume(a.cursor_file, on_event, max_events=max_events)
        else:
            cur = _events.stream(cursor=a.cursor, on_event=on_event, max_events=max_events)
        out = {"ok": True, "events": seen["n"], "cursor": cur}
    except KeyboardInterrupt:
        out = {"ok": True, "events": seen["n"], "cursor": seen["cursor"], "reason": "interrupted"}
    except (_events.StreamDisconnected, RuntimeError) as e:
        out = {"ok": False, "events": seen["n"], "cursor": seen["cursor"], "reason": str(e)}
    print(json.dumps(out, ensure_ascii=False), flush=True)
    return _strict_rc(out, getattr(a, "strict", False))


def _dispatch_events(a):
    if a.events_cmd == "emit":
        try:
            content = json.loads(a.content)
        except ValueError as e:
            return {"ok": False, "reason": f"--content is not valid JSON: {e}"}
        # The wire contract is a JSON object; a bare scalar or list would be
        # rejected server-side, so name it here rather than spend a round trip.
        if not isinstance(content, dict):
            return {"ok": False, "reason": "--content must be a JSON object"}
        return _events.emit(a.room_id, a.type, content, agent_mxid=a.agent_mxid)
    if a.events_cmd == "subscribe":
        types = [t.strip() for t in (a.types or "").split(",") if t.strip()]
        filters = None
        if a.filters:
            try:
                filters = json.loads(a.filters)
            except ValueError as e:
                # Structured error, exit 0, like every other ok:false result.
                return {"ok": False, "reason": f"--filters is not valid JSON: {e}"}
        return _events.subscribe(a.room_id, types, filters=filters, agent_mxid=a.agent_mxid)
    if a.events_cmd == "unsubscribe":
        return _events.unsubscribe(a.room_id, agent_mxid=a.agent_mxid)
    if a.events_cmd == "list":
        return _events.subscriptions(a.agent_mxid)
    return _events.pull(cursor=a.cursor, wait=a.wait)  # pull


# Writes whose room argument sits next to a free-form positional, so a swap posts nowhere.
_ROOM_FIRST_WRITES = ("say", "mention", "send", "react", "unreact")


def _room_arg_problem(room_id):
    """A room argument must be a room id or alias; anything else is a swapped argument."""
    if isinstance(room_id, str) and room_id[:1] in ("!", "#") and not any(c.isspace() for c in room_id):
        return None
    return f"room argument is not a room id (!...) or alias (#...): {str(room_id)[:60]!r}; check the argument order"


def _main(argv):
    """A room whose server has no usable connection is a hard failure, never a quiet no-op."""
    try:
        return _run(argv)
    except _gateway.RoomConnectionError as e:
        print(json.dumps({"ok": False, "reason": str(e)}, indent=2))
        return 1


def _run(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="room_ops", description="Agent room-participation ops (gateway-only, gated).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("read", help="pull recent room history")
    p.add_argument("room_id")
    p.add_argument("--limit", type=int, default=_read.DEFAULT_LIMIT)
    p.add_argument("--oldest-first", action="store_true",
                   help="render oldest->newest so `| tail` shows the LATEST messages "
                        "(default newest-first makes tail show the oldest)")
    p.add_argument("--before", default=None)
    p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))

    p = sub.add_parser("fetch", help="fetch a shared media ref -> local path")
    p.add_argument("ref")
    p.add_argument("--room", dest="room_id", default=None,
                   help="required for MXC refs; otherwise taken from the gateway link room_id")
    p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))

    p = sub.add_parser("send", help="upload a local file into a room")
    p.add_argument("room_id")
    p.add_argument("path")
    p.add_argument("--caption", default=None)
    p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))
    p.add_argument("--thread-root", dest="thread_root", default=None, metavar="EVENT",
                   help="event id ($abc) of the thread to post the upload IN; it leaves the main "
                        "timeline. The output's thread_root is where the server placed it.")
    p.add_argument("--operation-id", dest="operation_id", default=None, metavar="ID",
                   help="the room.media.upload operation id; re-send an unanswered upload with the "
                        "id it printed so it is not posted twice.")

    p = sub.add_parser("join", help="accept this agent's own pending room invite")
    p.add_argument("room_id")
    p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))

    for name in ("react", "unreact"):
        p = sub.add_parser(name, help=f"{name} on a room event")
        p.add_argument("room_id")
        p.add_argument("event_id")
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--key")
        g.add_argument("--ack", choices=sorted(_react.ACK))
        p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))

    p = sub.add_parser("rooms", help="list this agent's joined rooms (primary connection)")
    p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))

    p = sub.add_parser("members", help="list a room's members (user_id, display name, kind)")
    p.add_argument("room_id")
    p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))

    p = sub.add_parser("events", help="event subscriptions + delivery (#184 client half)")
    esub = p.add_subparsers(dest="events_cmd", required=True)
    e = esub.add_parser("emit", help="send one typed space.ag2.* timeline event as this agent")
    e.add_argument("room_id")
    e.add_argument("--type", required=True, help="event type (e.g. space.ag2.app.card)")
    e.add_argument("--content", required=True, help="JSON object body")
    e.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))
    e = esub.add_parser("subscribe", help="subscribe this agent to a room's events")
    e.add_argument("room_id")
    e.add_argument("--types", required=True,
                   help="comma-separated event types (e.g. message.created,reaction.added)")
    e.add_argument("--filters", default=None, help="JSON filter object (passed through verbatim)")
    e.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))
    e = esub.add_parser("unsubscribe", help="drop this agent's subscription on a room")
    e.add_argument("room_id")
    e.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))
    e = esub.add_parser("list", help="list this agent's own subscriptions")
    e.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))
    e = esub.add_parser("pull", help="one long-poll round for pending events (primary connection)")
    e.add_argument("--cursor", type=int, default=0)
    e.add_argument("--wait", type=int, default=_events.DEFAULT_WAIT)
    e = esub.add_parser("stream", help="SSE-follow events; one JSON line per event (primary connection)")
    e.add_argument("--cursor-file", default=None,
                   help="durable resume cursor (enables reconnect-with-backoff)")
    e.add_argument("--cursor", type=int, default=None,
                   help="explicit start cursor (no --cursor-file)")
    e.add_argument("--once", action="store_true", help="exit after the first event")
    e.add_argument("--max-events", type=int, default=None)

    sub.add_parser("agents", help="list this account's registered agents with owners (/v1/agents, primary connection)")

    p = sub.add_parser("resolve", help="resolve a friendly handle -> agent mxid (via /v1/agents)")
    p.add_argument("handle")

    p = sub.add_parser("mention", help="@-mention an agent by handle (resolve + post a triggering message)")
    p.add_argument("handle")
    p.add_argument("message")
    p.add_argument("room_id")
    p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))
    p.add_argument("--reply-to", dest="reply_to", default=None,
                   help="event id ($abc) to cite as the message replied to. This is a "
                        "CITATION: the post stays in the main timeline. It does NOT put "
                        "the post in a Matrix thread — the gateway has no field for that.")
    p.add_argument("--thread-root", dest="thread_root", default=None, metavar="EVENT",
                   help="event id ($abc) of the thread to post the mention IN (rel_type "
                        "m.thread, built by the gateway); it leaves the main timeline.")

    p = sub.add_parser("say", help="post a plain message into a room (mentions no one)")
    p.add_argument("room_id")
    p.add_argument("message", nargs="?")
    p.add_argument("--body-file", help="UTF-8 message file; exclusive with positional message")
    p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))
    p.add_argument("--worker", default=None,
                   help="worker id to stamp on the event (space.ag2.worker) so the "
                        "client renders attribution; defaults to worker-$SUTANDO_WORKER_SEAT "
                        "when that env var is set, pass '' to post unstamped")
    p.add_argument("--reply-to", dest="reply_to", default=None,
                   help="event id ($abc) to cite as the message replied to. This is a "
                        "CITATION: the post stays in the main timeline. It does NOT put "
                        "the post in a Matrix thread — the gateway has no field for that.")
    p.add_argument("--extra-content", dest="extra_content", default=None, metavar="JSON",
                   help="a JSON object of space.ag2.* keys to carry on the event beside the "
                        "body (a document comment's anchor, say); other keys are dropped by "
                        "the gateway")
    p.add_argument("--thread-root", dest="thread_root", default=None, metavar="EVENT",
                   help="event id ($abc) of the thread to post IN (rel_type m.thread, built by "
                        "the gateway): a reply under a document comment, say. Unlike "
                        "--reply-to, this leaves the main timeline.")

    p = sub.add_parser("grant", help="make a room authoritative — its access policy "
                                     "GRANTS access, overriding agents' local allowFrom (#429)")
    p.add_argument("room_id")
    p.add_argument("--tier", dest="tiers", action="append", metavar="@user:hs=owner|guest",
                   help="grant a specific member a tier (repeatable)")
    p.add_argument("--default-tier", dest="default_tier", choices=("owner", "guest"),
                   help="tier for members not named by --tier")
    p.add_argument("--revoke", action="store_true",
                   help="disable the grant (authoritative=false); leaves other policy fields intact")
    p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))

    p = sub.add_parser("history", help="read all joined rooms with window pagination and coverage receipts (primary connection)")
    p.add_argument("--since", required=True, help="ISO 8601 time with timezone")
    p.add_argument("--until", help="ISO 8601 time with timezone; default now")
    p.add_argument("--pages", type=int, default=20)
    p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))

    p = sub.add_parser("action", help="run one room.commons.* Action, or one of action.NAMED, as this "
                                      "session's own agent")
    p.add_argument("verb", choices=sorted(_action.TOOLS))
    p.add_argument("room_id")
    p.add_argument("action", help="the Action's name (for `operation`, the operation id of an execute); only "
                                  "room.commons.* and the named Actions are sent: "
                                  + ", ".join(sorted(_action.NAMED)))
    g = p.add_mutually_exclusive_group()
    g.add_argument("--args", dest="args_json", default=None, metavar="JSON",
                   help="the Action's arguments, a JSON object")
    g.add_argument("--args-file", dest="args_file", default=None, metavar="PATH",
                   help="a UTF-8 file holding the Action's arguments, a JSON object")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--task-file", dest="action_task_file", default=None, metavar="TASK",
                   help="the task an execute answers: the person who asked it (its asked_by or "
                        "user_id header) is sent as asked_by, so the write is held to their rights")
    g.add_argument("--no-task", dest="no_task", action="store_true",
                   help="execute work nobody asked for, with the agent's own rights and no asked_by; "
                        "an execute needs this or --task-file")
    p.add_argument("--operation-id", dest="operation_id", default=None,
                   help="execute: reuse the id of an earlier attempt to retry it without acting twice")
    p.add_argument("--agent", dest="agent_mxid", default=os.environ.get("AGENT_MXID"))

    p = sub.add_parser("skills", help="publish and install skills through MCP room Actions",
                       usage="room_ops skills {list,publish,contribute,install,resume,confirm} <room> ...")
    p.add_argument("skill_args", nargs=argparse.REMAINDER)

    sub.add_parser("capabilities", help="print, as JSON, the subcommands and `say` flags this "
                                        "copy supports, so a caller can pick a capable copy")

    for name in ("say", "send", "mention", "react", "unreact"):
        sub.choices[name].add_argument(
            "--task-file", dest="task_file", default=None,
            help="the task this post answers: in a pool worker's session it posts as the agent "
                 "the task was addressed to (its own, or the core's)")
    for name in ("say", "mention"):
        sub.choices[name].add_argument(
            "--machine-notice", action="store_true",
            help="a script writes this text and can't answer a question: skip the installed message gates")

    ap.add_argument("--strict", action="store_true",
                    help="exit 1 on ok:false; must precede the subcommand (default: always 0)")
    a = ap.parse_args(argv)
    if getattr(a, "task_file", None) is not None:
        _gateway.set_task_file(a.task_file)
        refused = _gateway.task_only_read(a.task_file)
        if refused:
            print(json.dumps({"ok": False, "state": "not_sent", "reason": refused}))
            return 1 if a.strict else 0
    if a.cmd == "capabilities":
        say_flags = sorted(o for act in sub.choices["say"]._actions for o in act.option_strings
                           if o.startswith("--") and o != "--help")
        print(json.dumps({"ok": True, "commands": sorted(sub.choices), "say": say_flags,
                          "say_extra_content_checked": True,
                          "action": {"verbs": sorted(_action.TOOLS), "actions": "room.commons.*",
                                     "named_actions": dict(sorted(_action.NAMED.items())),
                                     "asked_by_from": "--task-file",
                                     "execute_needs_one_of": ["--task-file", "--no-task"]}}, indent=2))
        return 0
    if a.cmd in _ROOM_FIRST_WRITES and (problem := _room_arg_problem(a.room_id)):
        print(json.dumps({"ok": False, "room_id": a.room_id, "reason": problem}, indent=2))
        return 1
    if a.cmd == "read":
        res = _read.read_room(a.room_id, a.agent_mxid, a.limit, before=a.before,
                              oldest_first=a.oldest_first)
    elif a.cmd == "fetch":
        res = _media.fetch_media(a.ref, a.agent_mxid, a.room_id)
    elif a.cmd == "send":
        res = _media.send_media(a.room_id, a.path, a.agent_mxid, caption=a.caption,
                                thread_root=a.thread_root, operation_id=a.operation_id)
    elif a.cmd == "join":
        res = _join.join_room(a.room_id, a.agent_mxid)
    elif a.cmd == "rooms":
        res = _rooms.joined_rooms(a.agent_mxid)
    elif a.cmd == "members":
        res = _members.room_members(a.room_id, a.agent_mxid)
    elif a.cmd == "events":
        if a.events_cmd == "stream":
            return _events_stream(a)  # prints JSONL itself; summary is one line
        res = _dispatch_events(a)
    elif a.cmd == "agents":
        res = _resolve.list_agents()
    elif a.cmd == "resolve":
        res = _resolve.resolve_user(a.handle)
    elif a.cmd == "mention":
        if _held(a):
            return 4
        res = _mention.mention(a.handle, a.message, a.room_id, a.agent_mxid, reply_to=a.reply_to,
                               **({"thread_root": a.thread_root} if a.thread_root else {}))
    elif a.cmd == "history":
        try:
            start = datetime.datetime.fromisoformat(a.since.replace("Z", "+00:00"))
            end = datetime.datetime.fromisoformat(a.until.replace("Z", "+00:00")) if a.until else datetime.datetime.now(datetime.timezone.utc)
            if not start.tzinfo or not end.tzinfo:
                raise ValueError("timestamps require timezone")
            res = _history.history(start.timestamp() * 1000, end.timestamp() * 1000, a.pages, a.agent_mxid)
        except (ValueError, TypeError):
            res = {"ok": False, "complete_available_history": False, "reason": "Invalid history window or membership data"}
    elif a.cmd == "say":
        if (a.message is None) == (a.body_file is None):
            print(json.dumps({"ok": False, "state": "not_sent", "reason": "say requires exactly one positional message or --body-file"}))
            return 2
        if a.body_file is not None:
            try:
                a.message = Path(a.body_file).read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                print(json.dumps({"ok": False, "state": "not_sent", "reason": "Cannot read UTF-8 message file"}))
                return 2
        _kw = {"reply_to": a.reply_to}
        if a.worker:
            _kw["worker"] = a.worker
        if a.extra_content:
            try:
                _extra = json.loads(a.extra_content)
            except ValueError as e:
                refusal = f"--extra-content is not valid JSON: {e}"
            else:
                refusal = _say.extra_content_problem(_extra)
            if refusal:
                # A malformed payload is the caller's bug, never a transient no-op: exit 1.
                print(json.dumps(_say._result(False, room_id=a.room_id, state="not_sent", reason=refusal), indent=2))
                return 1
            _kw["extra_content"] = _extra
        if a.thread_root:
            _kw["thread_root"] = a.thread_root
        if _held(a):
            return 4
        res = _say.say(a.message, a.room_id, a.agent_mxid, **_kw)
        _record_say(res)
    elif a.cmd == "skills":
        import room_skills
        res = room_skills.run(a.skill_args)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    elif a.cmd == "action":
        try:
            raw = Path(a.args_file).read_text(encoding="utf-8") if a.args_file else (a.args_json or "{}")
            arguments = json.loads(raw)
        except (OSError, UnicodeError, ValueError) as e:
            print(json.dumps({"ok": False, "state": "not_sent",
                              "reason": f"the Action's arguments are not readable JSON ({type(e).__name__})"}))
            return 2
        res = _action.run(a.verb, a.room_id, a.action, arguments, task_file=a.action_task_file,
                          no_task=a.no_task,
                          agent_mxid=a.agent_mxid, operation_id=a.operation_id)
        # Unlike the older verbs, an Action that did not complete never exits 0.
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    elif a.cmd == "grant":
        import grant as _grant
        try:
            tiers = _grant.parse_tier_pairs(a.tiers)
        except ValueError as e:
            res = {"ok": False, "reason": str(e)}
        else:
            res = _grant.grant_room(a.room_id, tiers=tiers, default_tier=a.default_tier,
                                    revoke=a.revoke, agent_mxid=a.agent_mxid)
    else:  # react / unreact
        key = a.key or _react.ACK[a.ack]
        fn = _react.react if a.cmd == "react" else _react.unreact
        res = fn(a.room_id, a.event_id, key, a.agent_mxid)
    print(json.dumps(res, indent=2))
    return _strict_rc(res, a.strict)


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
