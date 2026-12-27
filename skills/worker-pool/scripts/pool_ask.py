#!/usr/bin/env python3
"""Ask another instance of this pool a question, through the front door.

The pool has no back channel between the core and a worker by design; what it
has is the task file. `pool_ask` writes one, addressed by `requested_worker`,
and hands it to the router — the same path a room message takes — so the
recipient sees an ordinary delivery and the owner sees an ordinary task. The
reply is a result file for that task, which the asker can wait on.

    pool_ask.py --workspace WS --who                      who can be reached, and are they alive
    pool_ask.py --workspace WS --to Iiya --ask "..."      deliver a question to a worker (or `core`)
    pool_ask.py --workspace WS --to core --ask "..." --wait 300

The answerer replies by writing `results/<task id>.txt`; a `[no-send]` first
line keeps it off every room, and `--wait` returns the body as soon as it lands.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _sibling(name):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sys.path.insert(0, str(_HERE))
# The task-body guard is the core's: a question is user content, and the file
# it lands in is parsed for headers. Repo root is parents[3] from here.
sys.path.insert(0, str(_HERE.parents[2] / "src"))
from task_body_guard import confine_user_content, header_safe_value  # noqa: E402
import skill_config, watched_tasks  # noqa: E401,E402
from local_task_protocol import valid_archive_lookup_id  # noqa: E402

pr = _sibling("pool_roster")
rt = _sibling("pool_router")
sup = _sibling("pool_supervise")
pd = _sibling("pool_delivery")

SOURCE = "pool-ask"
NO_SEND = "[no-send]"
# An ask never claims owner authority: the asker is an instance, and relayed content
# keeps the tier of whoever wrote it. `owner` is deliberately not offered.
TIERS = ("team", "other", "guest")
MANIFEST = _HERE.parent / "manifest.json"
HANDOFF_FLAG = "WORKER_POOL_SSPACE_HANDOFF"


def whoami() -> str:
    """This instance's name as a recipient: a worker's id from its environment,
    else the core."""
    return os.environ.get("SUTANDO_INSTANCE_ID") or pr.CORE


def who(workspace, *, runner=None) -> list:
    """Every recipient an ask can name, with what the supervisor sees of it."""
    roster = pr.load_roster(workspace) or {}
    workers = roster.get("workers") or {}
    rooms: dict = {}
    for room, target in (roster.get("bindings") or {}).items():
        for t in (target if isinstance(target, list) else [target]):
            rooms.setdefault(t, []).append(room)
    obs = sup.observe(workspace, time.time(), **({"runner": runner} if runner else {}))
    ids = _agent_ids(workspace)
    out = [{"id": pr.CORE, "label": "core", "display_label": "core",
            "rooms": rooms.get(pr.CORE, []), "agent_mxid": _agent_of(ids, ""),
            "alive": None, "me": whoami() == pr.CORE}]
    for wid, row in sorted(workers.items()):
        o = obs.get(wid)
        out.append({"id": wid, "label": (row or {}).get("label") or wid,
                    "display_label": pr.display_label(row, wid),
                    "state": (row or {}).get("state"),
                    "rooms": sorted(rooms.get(wid, [])),
                    "agent_mxid": _agent_of(ids, wid),
                    "alive": None if o is None else o.session_alive,
                    "me": whoami() == wid})
    return out


# `agent_mxid` in a --who row: the s.space id, None when it has none, this when the record is unreadable.
IDS_UNAVAILABLE = "unavailable"


def _agent_ids(workspace) -> "dict | None":
    try:
        import connections
        return connections.agent_ids(Path(workspace))
    except Exception:  # noqa: BLE001 - identity is display only; --who still lists everyone
        return None


def _agent_of(ids, key: str):
    return IDS_UNAVAILABLE if ids is None else ids.get(key)


def resolve(workspace, name: str) -> str:
    """A label, an id or `core` to the recipient id; unknown names are refused,
    never guessed."""
    return resolve_in(pr.load_roster(workspace), name)


def resolve_in(roster, name: str) -> str:
    """`resolve` against a roster snapshot the caller already read."""
    if roster is None:
        raise ValueError("no roster: this host has no pool to ask")
    try:
        rid = pr.resolve_label(roster, name)
    except pr.AmbiguousWorkerName as e:
        raise ValueError(str(e)) from e
    if pr.unknown_targets(roster, [rid]):
        raise ValueError(f"no such recipient: {name!r}")
    return rid


def compose(task_id: str, to: str, question: str, *, sender: str, wait: bool,
            tier: str = "team", relayed_from: "str | None" = None,
            parent_task: "str | None" = None, parent_generation: "int | None" = None,
            target_only: bool = False, only_read: bool = False) -> str:
    """The task file. `task:` is the LAST header: everything below it is body. `target_only` marks it
    for `to` alone, which a folder switch honours by moving it with that worker."""
    if tier not in TIERS:
        raise ValueError(f"tier must be one of {TIERS}: {tier!r}")
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    reply = (f"Reply by writing results/{task_id}.txt whose FIRST line is {NO_SEND} "
             f"(the asker reads the file directly; nothing is posted to a room).")
    if only_read:
        reply += (" This is part of a message that was only sent to be read, not answered: post nothing about it "
                  "anywhere, tell nobody else, and make no other task from it without --parent-task.")
    # Team-tier collaborator by default (never an owner waiting); relayed content keeps
    # its tier. Branch on intent, sanitize for emission: an unnameable origin is refused.
    origin_of = header_safe_value(relayed_from).strip() if relayed_from is not None else None
    if relayed_from is not None and not origin_of:
        raise ValueError("relayed_from names nobody: a relayed ask must say where it came from")
    sender = header_safe_value(sender)
    lines = [f"id: {task_id}", f"timestamp: {ts}", f"source: {SOURCE}",
             f"sender_name: {sender}", f"reply_to_instance: {sender}",
             f"access_tier: {tier}", "priority: low"]
    if origin_of:
        lines.append(f"relayed_from: {origin_of}")
    elif tier == "team":
        lines.append("collaborator: true")
    if to != pr.CORE:
        lines.append(f"requested_worker: {to}")
        if target_only:
            lines.append(f"{pd.TARGET_ONLY_HEADER}: {header_safe_value(to)}")
    if parent_task:
        lines.append(f"parent_task: {header_safe_value(parent_task)}")
        if parent_generation is not None:
            lines.append(f"parent_generation: {int(parent_generation)}")
    if only_read:
        lines.append("only_read: true")
    origin = f"[pool-ask from {sender}" + (f", relaying {origin_of}" if origin_of else "") + "]"
    body = confine_user_content(question.strip())
    lines.append(f"task: {origin} {body}\n\n{reply}")
    return "\n".join(lines) + "\n"


def _parent_only_read(ws: Path, sender: str, parent_task: str) -> bool:
    """Whether the message behind `parent_task` was only read, or that cannot be told: in the shared tasks/, and in
    the asker's own folder when it has one."""
    folders = [ws / "tasks"]
    own = _sibling("pool_handoff").own_dirs(ws, sender) if sender != pr.CORE else None
    if own is not None:
        folders.append(Path(own[0]))
    return any(watched_tasks.only_read(ws / "state", tasks, parent_task) is not False for tasks in folders)


def ask(workspace, to: str, question: str, *, wait_s: float = 0.0,
        sleep=time.sleep, tier: str = "team", relayed_from: "str | None" = None,
        parent_task: "str | None" = None, parent_generation: "int | None" = None,
        allow_handoff: bool = True, runner=None, task_id: "str | None" = None) -> dict:
    ws = Path(workspace)
    roster = pr.load_roster(ws)     # one snapshot: the recipient is resolved and routed against it
    rid = resolve_in(roster, to)
    sender = whoami()
    if rid == sender:
        raise ValueError("that is you")
    if task_id is None:
        task_id = f"task-{secrets.token_hex(9)}"
    elif not (task_id.startswith("task-") and valid_archive_lookup_id(task_id)):
        raise ValueError(f"not a task id: {task_id!r}")
    ph = _sibling("pool_handoff")
    # Read once: every decision below and the folder written use this one answer.
    dirs = ph.own_dirs(ws, rid) if rid != pr.CORE else None
    own = dirs is not None
    if allow_handoff and (own or skill_config.enabled(HANDOFF_FLAG, MANIFEST)):
        route = ph.route_for(ws, rid, sender=sender, core=pr.CORE, tier=tier,
                             relayed_from=relayed_from, parent_task=parent_task, own=own)
        if route is not None:
            return handoff_ask(ws, route, task_id, rid, sender, question, wait_s=wait_s, runner=runner)
    # Only a supervision probe (no hand-off allowed) reaches an own-dir worker here: into its own inbox.
    tasks = Path(dirs[0]) if own else ws / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    only_read = bool(parent_task) and _parent_only_read(ws, sender, parent_task)
    if only_read:
        watched_tasks.carry(ws / "state", task_id)      # before the file: no seat sees it unmarked
    tmp = tasks / f".{task_id}.txt.tmp"
    tmp.write_text(compose(task_id, rid, question, sender=sender, wait=wait_s > 0, tier=tier,
                           relayed_from=relayed_from, parent_task=parent_task,
                           parent_generation=parent_generation, only_read=only_read), encoding="utf-8")
    os.replace(tmp, tasks / f"{task_id}.txt")
    out = {"task_id": task_id, "to": rid, "from": sender, "task_file": str(tasks / f"{task_id}.txt")}
    if parent_task:
        import handoffs
        row = (roster.get("workers") or {}).get(rid) if isinstance(roster, dict) else None
        label = handoffs.label_for("pool", to, verified=(row or {}).get("label"))
        out["handoff_id"] = handoffs.open_handoff(ws, parent_task, "pool", task_id, label,
                                                  holds=True, parent_generation=parent_generation)
    if rid != pr.CORE and not own:
        # Routed here as well as by the watcher's own pass: the router is idempotent,
        # so whichever runs second reports `already` and delivers nothing twice.
        task = {"id": task_id, "source": SOURCE, "requested_worker": rid}
        out["route"] = rt.route(ws, task, roster)
    if wait_s > 0:
        out["reply"] = wait_for_reply(ws, task_id, wait_s, sleep=sleep)
    return out


def wake(workspace, to: str, question: str, *, task_id: str, admit=None) -> dict:
    """A target-only ask for supervision: the task reaches worker `to` and no one else, the core included.
    Returns {task_id, to, from, folders, reached, why?, task_file?}; `reached` is decided under the lock.
    `admit(folders)` runs under that lock before anything is written: a dict it returns ends the wake."""
    import connections
    ws = Path(workspace)
    roster = pr.load_roster(ws)
    rid = resolve_in(roster, to)
    sender = whoami()
    if rid in (pr.CORE, sender):
        raise ValueError("a wake is for another worker")
    if not (task_id.startswith("task-") and valid_archive_lookup_id(task_id)):
        raise ValueError(f"not a task id: {task_id!r}")
    # Route, sentinel, publish and the reached check all run under the lock a folder switch takes first.
    with pd.wake_switch_lock(ws, rid):
        state = connections.worker_dirs_state(rid, ws)
        out = {"task_id": task_id, "to": rid, "from": sender, "folders": state or "shared", "reached": False}
        if state not in ("", "own"):
            return {**out, "why": "folders-switching"}
        dirs = connections.worker_dirs(rid, ws) if state == "own" else None
        if state == "own" and dirs is None:
            return {**out, "why": "own-folders-unreadable"}
        refused = admit(state) if admit else None
        if refused is not None:
            return {**out, **refused}
        tasks = Path(dirs[0]) if dirs else ws / "tasks"
        tasks.mkdir(parents=True, exist_ok=True)
        tmp, final = tasks / f".{task_id}.txt.tmp", tasks / f"{task_id}.txt"
        tmp.write_text(compose(task_id, rid, question, sender=sender, wait=False, target_only=True),
                       encoding="utf-8")
        if dirs:
            os.replace(tmp, final)
            return {**out, "reached": True, "task_file": str(final)}
        task = {"id": task_id, "source": SOURCE, "requested_worker": rid}
        try:
            staged = rt.route(ws, task, roster, payload=tmp, target_only=True)
            if rid not in staged["delivered"] + staged["already"]:
                return {**out, "why": "not-delivered", "route": staged}
            os.replace(tmp, final)
        finally:
            tmp.unlink(missing_ok=True)
        out["route"] = rt.route(ws, task, roster, renotify=True, target_only=True)
        return {**out, "reached": pd.find(ws, rid, task_id) is not None, "task_file": str(final)}


def handoff_ask(ws: Path, route: dict, task_id: str, rid: str, sender: str, question: str, *,
                wait_s: float = 0.0, runner=None) -> dict:
    """The s.space leg (pool_handoff): one message and one ask record, no task file, no delivery and
    no wait. The reply is the worker's threaded answer, which arrives as a new task."""
    ph = _sibling("pool_handoff")
    text = f"[pool-ask from {sender}] {question.strip()}"
    sent = ph.send(route, task_id, text, runner=runner)
    out = {"task_id": task_id, "to": rid, "from": sender, "via": "room", "status": sent["status"],
           "event_id": sent["event_id"]}
    try:
        ph.record_ask(ws, route, task_id, rid, sent, question)
    except OSError as e:
        out["record_error"] = str(e)
    if wait_s > 0:
        out["reply"], out["wait_honoured"] = None, False
    return out


def asked(workspace) -> list:
    """Recent room hand-offs no core task has answered from the asked agent (pool_handoff.asked)."""
    return _sibling("pool_handoff").asked(workspace)


def wait_for_reply(workspace, task_id: str, wait_s: float, *, sleep=time.sleep) -> "str | None":
    """The reply body once `results/<task_id>.txt` exists (live, or already archived
    by a drain), or None at the deadline."""
    ws = Path(workspace)
    deadline = time.monotonic() + wait_s
    while True:
        for p in (ws / "results" / f"{task_id}.txt", ws / "results" / "archive" / f"{task_id}.txt"):
            if p.exists():
                body = p.read_text(encoding="utf-8", errors="replace")
                return body.split("\n", 1)[1] if body.startswith(NO_SEND) else body
        if time.monotonic() >= deadline:
            return None
        sleep(1.0)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--workspace", required=True)
    p.add_argument("--who", action="store_true")
    p.add_argument("--to")
    p.add_argument("--ask")
    p.add_argument("--wait", type=float, default=0.0, help="seconds to wait for the reply")
    p.add_argument("--relayed-from", help="who the question really comes from, when it is not you")
    p.add_argument("--tier", choices=TIERS, default="team",
                   help="the tier of relayed content (never owner); default team")
    p.add_argument("--parent-task", help="the task this ask is part of (its `id:` header): the parent "
                   "shows as delegated until this ask's result exists")
    p.add_argument("--parent-generation", type=int, help="the parent task's execution generation, when known")
    p.add_argument("--asked", action="store_true", help="list recent room hand-offs with no reply "
                   "task from the asked worker's agent yet")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    if a.parent_task:
        import correlation_log
        if not correlation_log.is_task_id(a.parent_task):
            p.error(f"--parent-task {a.parent_task!r} is not a task id")
    if a.asked:
        if a.who or a.to or a.ask:
            p.error("--asked goes alone")
        return _cli_asked(a)
    if a.who == bool(a.to or a.ask):
        p.error("pass --who, or --to with --ask")
    if bool(a.to) != bool(a.ask):
        p.error("--to and --ask go together")
    try:
        if a.who:
            rows = who(a.workspace)
            if a.json:
                print(json.dumps(rows, indent=2))
            else:
                for r in rows:
                    alive = {True: "alive", False: "DEAD", None: "?"}[r["alive"]]
                    me = "  (you)" if r["me"] else ""
                    display = r.get("display_label") or r["label"]
                    alias = f" alias={r['label']}" if r["label"] != display else ""
                    name = "core" if r["id"] == pr.CORE else f"{display} ({r['id']})"
                    agent = r.get("agent_mxid") or "(none)"
                    print(f"{name} {alive} agent={agent} rooms={','.join(r['rooms']) or '-'}{alias}{me}")
            return 0
        if a.tier != "team" and a.relayed_from is None:
            p.error("--tier below team needs --relayed-from: whose content is it?")
        out = ask(a.workspace, a.to, a.ask, wait_s=a.wait, tier=a.tier, relayed_from=a.relayed_from,
                  parent_task=a.parent_task, parent_generation=a.parent_generation)
    except (ValueError, OSError, rt.RouterRefused) as e:
        print(f"pool_ask: {e}", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps(out, indent=2, sort_keys=True))
    if out.get("via"):
        if not a.json:
            print(f"asked {out['to'][:8]} as {out['task_id']} as a room hand-off; the reply arrives as a "
                  "new task, threaded to this message")
        if out.get("status") == "unconfirmed":
            print("the hand-off could not be confirmed; it is not sent again", file=sys.stderr)
        if out.get("record_error"):
            print(f"pool_ask: the ask was posted but not recorded: {out['record_error']}", file=sys.stderr)
        if a.wait > 0:
            print("pool_ask: --wait cannot be honoured for a room hand-off: the ask was posted, and its "
                  "reply arrives later as a new task", file=sys.stderr)
            return 2
        return 0
    if not a.json:
        print(f"asked {out['to'][:8]} as {out['task_id']}")
        if a.wait > 0:
            print(out["reply"] if out["reply"] is not None else f"(no reply within {a.wait:.0f}s)")
    return 0 if not a.wait or out.get("reply") is not None else 1


def _cli_asked(a) -> int:
    rows = asked(a.workspace)
    if a.json:
        print(json.dumps(rows, indent=2, sort_keys=True))
        return 0
    for r in rows:
        others = ", ".join(o["sender"] for o in r["other_replies"])
        print(f"{r['sent_at']} {r['task_id']} -> {str(r.get('worker'))[:8]} ({r.get('status')}) "
              f"{r.get('question')}" + (f"  [replies only from: {others}]" if others else ""))
    if not rows:
        print("no unanswered room hand-offs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
