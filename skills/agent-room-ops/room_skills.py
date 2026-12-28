"""Publish and install room skills through the session's s.space MCP Actions."""
from __future__ import annotations

import argparse
import base64
import os
import re
import uuid
from pathlib import Path

import action
import room_skill_package as package
from room_skill_package import REPO, require, slug, version
import codex_home
import connections
from sutando_config import resolve_core_runtime
from util_paths import claude_home_path

LIST, FETCH = "room.skills.shared.list", "room.skills.shared.fetch"
STAGE, PUBLISH = "room.skills.package.stage", "room.skills.publish"
INSTALL, CONFIRM = "room.skills.install", "room.skills.install.confirm"
CONTRIBUTE = "room.skills.contribute"
RECEIPTS = {PUBLISH: "published", CONTRIBUTE: "proposed", "room.skills.roles.set": "roles_set",
            "room.skills.contributions.review": "reviewed", "room.skills.fork": "forked"}


class Stopped(Exception):
    def __init__(self, outcome):
        self.outcome = outcome


def _root(write):
    if resolve_core_runtime() == "codex":
        home = Path.home()
        path = codex_home.effective(REPO, home)
        if write:
            codex_home.prepare(REPO, home)
            return Path(codex_home.child(REPO, path, "skills", home))
        return Path(path) / "skills"
    return claude_home_path("skills")


def _key(value):
    require(isinstance(value, str) and re.fullmatch("sk_[0-9a-f]{16}", value), "expected a skill key from list")
    return value


def _identity(room, row):
    key, skill_id = _key(row["key"]), row["skill_id"]
    require(isinstance(skill_id, str) and skill_id.count("/") == 2, "invalid qualified skill id")
    slug(skill_id.rsplit("/", 1)[1])
    return {"source": package.SOURCE, "room_id": room, "key": key, "skill_id": skill_id}


def _list(room, result, root):
    for row in result["skills"]:
        identity = _identity(room, row)
        target = root / slug(row["name"])
        row["update_available"] = False
        row["local_version"] = None
        if target.is_symlink() or not target.exists():
            continue
        try:
            local = package.checked_pin(target, identity)
            row["update_available"] = version(local["version"]) < version(row["version"])
            row["local_version"] = local["version"]
        except (OSError, ValueError, KeyError, TypeError):
            row["local_conflict"] = True
    return {"ok": True, "state": "done", "result": result}


def _execute(args, call, root):
    room, verb = args.room, args.command
    actor = None

    def send(method, name, payload=None, *, op=None):
        nonlocal actor
        options = {}
        if method == "execute":
            task = getattr(args, "task_file", None)
            options.update(operation_id=op or f"rs-{uuid.uuid4().hex}", task_file=task, no_task=not task)
        out = call(method, room, name, payload, **options)
        if not out.get("ok"):
            raise Stopped(out)
        if out.get("acting_as"):
            require(not actor or actor == out["acting_as"], "acting agent changed during transfer")
            actor = out["acting_as"]
        return out["result"]

    if verb in ("publish", "contribute"):
        name = slug(args.folder.name)
        fingerprint, files = package.snapshot(args.folder, name)
        change = {"digest": fingerprint}
        if verb == "contribute":
            version(args.base_version)
            require(args.changelog.strip(), "describe the proposed change")
            change.update(skill=_key(args.key), base_version=args.base_version)
        elif args.version:
            version(args.version)
            change["version"] = args.version
        if args.changelog:
            require(len(args.changelog) <= 500, "use a changelog of up to 500 characters")
            change["changelog"] = args.changelog
        staged = send("execute", STAGE, {"name": name, "files": [
            {"path": p, "data_b64": base64.b64encode(data).decode()} for p, data in sorted(files.items())]})
        require(staged["name"] == name and not staged["excluded"] and staged["digest"] == fingerprint,
                "staged package differs from this folder, nothing was shared")
        change_action = PUBLISH if verb == "publish" else CONTRIBUTE
        result = send("execute", change_action, change, op=args.operation_id)
        if verb == "publish":
            require(result["digest"] == fingerprint, "unexpected publication receipt")
        return {"ok": True, "state": RECEIPTS[change_action], "result": result}

    runtime = root is None
    root = _root(False) if runtime else root
    require(not root.is_symlink(), "the runtime skills root is a symlink")
    if verb == "list":
        return _list(room, send("read", LIST, {}), root)

    if verb == "resume":
        op = send("operation", args.operation_id)["operation"]
        require(op["operation_id"] == args.operation_id and (op["action"] == INSTALL or op["action"] in RECEIPTS),
                "this operation is not a skill approval")
        if args.from_outcome and op["room_id"] != room:
            room = op["room_id"]
            require(isinstance(room, str) and room.startswith("!"), "missing source room on approval")
            if isinstance(call, action.Session):
                call.follow_room(room)
            original = op
            op = send("operation", args.operation_id)["operation"]
            require(op["operation_id"] == args.operation_id and op["action"] == original["action"],
                    "operation changed while following its source")
        require(op["room_id"] == room, "this operation belongs to a different room")
        if op["status"] != "succeeded":
            return {"ok": False, "state": op["status"], "operation_id": args.operation_id,
                    "error": op.get("error")}
        if op["action"] in RECEIPTS:
            return {"ok": True, "state": RECEIPTS[op["action"]], "result": op["result"]}
        receipt = op["result"]
    elif verb == "install":
        version(args.version)
        request = {"skill": _key(args.key), "version": args.version}
        if args.request_id:
            request["request_id"] = args.request_id
        receipt = send("execute", INSTALL, request, op=args.operation_id)
        require(receipt["key"] == args.key and receipt["version"] == args.version, "unexpected install receipt")
    else:
        rows = send("read", LIST, {})["skills"]
        row = next((r for r in rows if r["key"] == _key(args.key)), None)
        require(row, "skill not shared here")
        receipt = package.checked_pin(root / slug(row["name"]), _identity(room, row))
        require(receipt, "no local installation")

    identity = _identity(room, receipt)
    version(receipt["version"])
    agent = receipt["agent"]
    require(isinstance(agent, str) and agent.startswith("@") and (not actor or actor == agent),
            "this approval belongs to another agent")
    identity["agent"] = actor = agent
    name = identity["skill_id"].rsplit("/", 1)[1]

    def current():
        # A formerly successful operation can outlive an update or an unshare.
        rows = send("read", LIST, {})["skills"]
        require(any(row["key"] == identity["key"] and row["skill_id"] == identity["skill_id"]
                    and row["name"] == name and any(i["agent"] == agent and i["version"] == receipt["version"]
                                                    for i in row["installed"]) for row in rows),
                "approval is no longer current in this room")

    changed = False
    if verb == "confirm":
        current()
    else:
        if runtime:
            require(root == _root(True), "the runtime changed during installation")
        changed = package.activate(root, identity, receipt, lambda data: send("read", FETCH, data), current)

    target = root / name
    pin = {"skill": identity["key"], "version": receipt["version"], "digest": receipt["digest"]}
    result = {**pin, "changed": changed, "entrypoint": str(target / "SKILL.md"), "needs": receipt["needs"]}
    try:
        confirmed = send("execute", CONFIRM, pin)
        require(confirmed.get("confirmed") is True and confirmed["key"] == identity["key"]
                and confirmed["version"] == pin["version"] and confirmed["digest"] == pin["digest"],
                "unexpected confirmation receipt")
    except (Stopped, KeyError, ValueError, TypeError, OSError) as exc:
        return {"ok": False, "state": "confirmation_pending", "result": result,
                "reason": exc.outcome.get("reason") if isinstance(exc, Stopped) else str(exc)}
    return {"ok": True, "state": "installed", "result": result}


def run(argv, *, call=None, root=None):
    parser = argparse.ArgumentParser(prog="room_ops skills", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for verb in ("list", "publish", "contribute", "install", "resume", "confirm"):
        cmd = commands.add_parser(verb)
        cmd.add_argument("room")
        if verb in ("install", "confirm", "contribute"):
            cmd.add_argument("key")
        if verb == "install":
            cmd.add_argument("version")
            cmd.add_argument("--request-id")
        if verb == "publish":
            cmd.add_argument("--version")
        if verb == "contribute":
            cmd.add_argument("base_version")
        if verb in ("publish", "contribute"):
            cmd.add_argument("folder", type=Path)
            cmd.add_argument("--changelog", required=verb == "contribute")
        if verb in ("publish", "contribute", "install"):
            group = cmd.add_mutually_exclusive_group(required=True)
            group.add_argument("--task-file")
            group.add_argument("--no-task", action="store_true")
            cmd.add_argument("--operation-id")
        if verb == "resume":
            cmd.add_argument("operation_id")
            cmd.add_argument("--from-outcome", action="store_true",
                             help="inspect from the owner DM and follow the operation to its source room")
    args = parser.parse_args(argv)
    try:
        require(not os.environ.get(connections.SESSION_WORKER_ENV), "run room skills from the owning core")
        op = getattr(args, "operation_id", None)
        if op is not None:
            require(action.OPERATION_ID_RE.fullmatch(op) and op not in {".", ".."}, "invalid operation id")
        return _execute(args, call or action.Session(), root)
    except Stopped as exc:
        return exc.outcome
    except (ValueError, OSError, TypeError, KeyError, AttributeError, codex_home.Refused) as exc:
        return {"ok": False, "state": "failed", "reason": str(exc)}
