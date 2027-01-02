#!/usr/bin/env python3
"""Triggers on outside state: structured specs only, each evaluated by a check that reads state.

    pr:OWNER/REPO#N:merged            the PR has a merge time (gh pr view)
    pr:OWNER/REPO#N:closed            the PR is not open any more: merged, or closed without a merge
    pr:OWNER/REPO#N:ready             approved, no draft, and no check is red or still running; or merged
    pr:OWNER/REPO#N:deployed[:NAME]   merged, and a workflow run on its merge commit concluded
                                      success: the one named NAME, else one whose name has "deploy"
    time:<ISO time with offset>       that time has passed
    reply:<room>/<@person>            that person posted in the room after the trigger was set
    reply:<room>/<$event>             a message replying in, or threaded on, that event came after it
    check:<predicate> <args>          a registered read-only predicate holds (no shell, ever):
        check:file_exists <workspace-relative path>
                                      (network checks wait for a destination policy)

`fired` says whether it happened; `what_happened` says it in words for the owner. `Env` carries the gh
runner, the clock, the room reader and the workspace. A caller that wants `reply:` injects a room reader
(`room_reader` over its own room command): this module locates none.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional, Tuple

_PR = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#(\d+):(merged|closed|ready|deployed)(?::(.+))?$")
_REPLY = re.compile(r"^([!#][^/\s]+)/([@$]\S+)$")
CHECK_TIMEOUT = 60


@dataclass(frozen=True)
class Spec:
    kind: str
    text: str
    parts: tuple = ()


def parse(text: str) -> Spec:
    """A Spec for a well-formed trigger; ValueError naming the grammar otherwise."""
    text = (text or "").strip()
    kind, _, rest = text.partition(":")
    if kind == "pr":
        m = _PR.match(rest)
        if m:
            return Spec("pr", text, (m.group(1), m.group(2), int(m.group(3)), m.group(4), m.group(5)))
    elif kind == "time":
        try:
            t = datetime.fromisoformat(rest.replace("Z", "+00:00"))
        except ValueError:
            t = None
        if t is not None and t.tzinfo is not None:
            return Spec("time", text, (t,))
    elif kind == "reply":
        m = _REPLY.match(rest)
        if m:
            return Spec("reply", text, (m.group(1), m.group(2)))
    elif kind == "check":
        args = rest.split()
        if args[:1] == ["file_exists"] and len(args) == 2 and _relative(args[1]):
            return Spec("check", text, tuple(args))
    raise ValueError(f"not a trigger: {text!r}; use pr:OWNER/REPO#N:ready|merged|closed|deployed[:WORKFLOW], "
                     "time:<ISO with offset>, reply:<room>/<@person|$event>, "
                     "or check:file_exists <workspace-relative path>")


def _relative(path: str) -> bool:
    p = Path(path)
    return not p.is_absolute() and ".." not in p.parts and path not in ("", ".")


def run_command(argv: List[str], timeout: float = CHECK_TIMEOUT) -> Tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    return p.returncode, p.stdout


def room_reader(command: Path, run: Callable[..., Tuple[int, str]] = run_command) -> Callable[[str], List[dict]]:
    """A reader of a room's newest messages through the room command at `command`."""
    def read(room: str) -> List[dict]:
        rc, out = run([sys.executable, str(command), "read", room, "--limit", "100"])
        data = json.loads(out) if rc == 0 else {}
        if not data.get("ok"):
            raise RuntimeError(f"room read failed: {data.get('reason') or out.strip()[:200]}")
        return data.get("messages") or []
    return read


def _no_room_reader(room: str) -> List[dict]:
    raise RuntimeError("no room reader: reply triggers cannot be read here")


def current_workspace() -> Path:
    from workspace_default import resolve_workspace  # noqa: PLC0415 — heavy loader
    return resolve_workspace(migrate=False)


@dataclass
class Env:
    run: Callable[..., Tuple[int, str]] = run_command
    now: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))
    read_room: Callable[[str], List[dict]] = _no_room_reader
    workspace: Callable[[], Path] = current_workspace


def timestamp(value) -> Optional[datetime]:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
    if isinstance(value, str) and value:
        try:
            t = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    return None


def _gh_json(env: Env, argv: List[str]):
    rc, out = env.run(["gh", *argv])
    if rc != 0:
        raise RuntimeError(f"gh {' '.join(argv[:2])} exited {rc}")
    return json.loads(out or "null")


def _ready(pr: dict, env: Env, number: str, repo: str) -> bool:
    """Approved, no draft, no conflict, and every check green.

    `gh pr checks` counts the newest run of each check, and exits non-zero while none is reported."""
    return (pr.get("state") == "OPEN" and not pr.get("isDraft") and pr.get("reviewDecision") == "APPROVED"
            and pr.get("mergeable") == "MERGEABLE"
            and env.run(["gh", "pr", "checks", number, "-R", repo])[0] == 0)


CLOSED = "its pull request was closed without a merge, so this can't happen any more: give it a new event or drop it"


def fired(spec: Spec, created_at: str, env: Env) -> "bool | str":
    """True when the trigger has fired, CLOSED when it never can; raises when its state cannot be read (the row stays open)."""
    if spec.kind == "time":
        return env.now() >= spec.parts[0]
    if spec.kind == "check":
        root = Path(env.workspace()).resolve()
        target = (root / spec.parts[1]).resolve()
        return target.is_relative_to(root) and target.exists()
    if spec.kind == "reply":
        room, who = spec.parts
        since = timestamp(created_at)
        for m in env.read_room(room):
            at = timestamp(m.get("ts"))
            if at is None or since is None or at <= since:
                continue
            if who.startswith("@") and m.get("sender") == who:
                return True
            if who.startswith("$") and who in (m.get("in_reply_to"), m.get("reply_to"), m.get("thread_root")):
                return True
        return False
    return _pr_fired(spec, env)[0]


def _pr_fired(spec: Spec, env: Env) -> Tuple["bool | str", bool]:
    """(what `fired` answers, whether the pull request is merged)."""
    owner, repo, n, state, workflow = spec.parts
    fields = "mergedAt,mergeCommit,state" + (",isDraft,reviewDecision,mergeable" if state == "ready" else "")
    pr = _gh_json(env, ["pr", "view", str(n), "-R", f"{owner}/{repo}", "--json", fields]) or {}
    if not pr.get("mergedAt"):
        if pr.get("state") == "CLOSED":
            return state == "closed" or CLOSED, False
        return state == "ready" and _ready(pr, env, str(n), f"{owner}/{repo}"), False
    if state in ("merged", "closed", "ready"):
        return True, True
    sha = (pr.get("mergeCommit") or {}).get("oid")
    if not sha:
        return False, True
    runs = _gh_json(env, ["run", "list", "-R", f"{owner}/{repo}", "--commit", sha, "-L", "100",
                          "--json", "workflowName,status,conclusion"]) or []
    for r in runs:
        name = (r.get("workflowName") or "").casefold()
        if (name == workflow.casefold()) if workflow else ("deploy" in name):
            if r.get("conclusion") == "success":
                return True, True
    return False, True


def what_happened(spec: Spec, created_at: str, env: Env) -> str:
    """What happened, for the owner to read after "No longer needed: "; "" while it has not. Raises as `fired` does."""
    if spec.kind != "pr":
        said = {"time": "its time has passed", "reply": "the reply it waited for has come",
                "check": "the file it waited for is there"}
        return said[spec.kind] if fired(spec, created_at, env) is True else ""
    hit, merged = _pr_fired(spec, env)
    if hit is not True:
        return ""
    number, state = spec.parts[2], spec.parts[3]
    if state == "deployed":
        return f"#{number} is merged and deployed"
    if merged:
        return f"#{number} is merged"
    return f"#{number} is ready to merge" if state == "ready" else f"#{number} was closed without a merge"
