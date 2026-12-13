#!/usr/bin/env python3
"""Commitment triggers: structured specs only, each evaluated by a check that reads state.

    pr:OWNER/REPO#N:merged            the PR has a merge time (gh pr view)
    pr:OWNER/REPO#N:deployed[:NAME]   merged, and a workflow run on its merge commit concluded
                                      success: the one named NAME, else one whose name has "deploy"
    time:<ISO time with offset>       that time has passed
    reply:<room>/<@person>            that person posted in the room after the commitment
    reply:<room>/<$event>             a message replying in, or threaded on, that event came after it
    check:<predicate> <args>          a registered read-only predicate holds (no shell, ever):
        check:file_exists <workspace-relative path>
        check:url_status <https url> <code>     a HEAD request answers that status

`Env` carries the gh runner, the clock, the room reader, the workspace and the HTTP probe, so
each is injected in tests.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
_PR = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#(\d+):(merged|deployed)(?::(.+))?$")
_REPLY = re.compile(r"^([!#][^/\s]+)/([@$]\S+)$")
CHECK_TIMEOUT = 60
_STATUS = re.compile(r"^[1-5]\d\d$")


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
        if (args[:1] == ["url_status"] and len(args) == 3 and args[1].startswith("https://")
                and _STATUS.match(args[2])):
            return Spec("check", text, tuple(args))
    raise ValueError(f"not a trigger: {text!r}; use pr:OWNER/REPO#N:merged|deployed[:WORKFLOW], "
                     "time:<ISO with offset>, reply:<room>/<@person|$event>, "
                     "check:file_exists <workspace-relative path> or check:url_status <https url> <code>")


def _relative(path: str) -> bool:
    p = Path(path)
    return not p.is_absolute() and ".." not in p.parts and path not in ("", ".")


def _run(argv: List[str], timeout: float = CHECK_TIMEOUT) -> Tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    return p.returncode, p.stdout


def _read_room(room: str) -> List[dict]:
    rc, out = _run([sys.executable, str(REPO / "skills" / "agent-room-ops" / "room_ops.py"), "read", room,
                    "--limit", "100"])
    data = json.loads(out) if rc == 0 else {}
    if not data.get("ok"):
        raise RuntimeError(f"room read failed: {data.get('reason') or out.strip()[:200]}")
    return data.get("messages") or []


def _http_status(url: str) -> int:
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 — https only, by parse()
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def _workspace() -> Path:
    from workspace_default import resolve_workspace  # noqa: PLC0415 — heavy loader
    return resolve_workspace(migrate=False)


@dataclass
class Env:
    run: Callable[..., Tuple[int, str]] = _run
    now: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))
    read_room: Callable[[str], List[dict]] = _read_room
    workspace: Callable[[], Path] = _workspace
    http_status: Callable[[str], int] = _http_status


def _ts(value) -> Optional[datetime]:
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


def fired(spec: Spec, created_at: str, env: Env) -> bool:
    """True when the trigger has fired; raises when its state cannot be read (the row stays open)."""
    if spec.kind == "time":
        return env.now() >= spec.parts[0]
    if spec.kind == "check":
        if spec.parts[0] == "file_exists":
            root = Path(env.workspace()).resolve()
            target = (root / spec.parts[1]).resolve()
            return target.is_relative_to(root) and target.exists()
        return env.http_status(spec.parts[1]) == int(spec.parts[2])
    if spec.kind == "reply":
        room, who = spec.parts
        since = _ts(created_at)
        for m in env.read_room(room):
            at = _ts(m.get("ts"))
            if at is None or since is None or at <= since:
                continue
            if who.startswith("@") and m.get("sender") == who:
                return True
            if who.startswith("$") and who in (m.get("in_reply_to"), m.get("reply_to"), m.get("thread_root")):
                return True
        return False
    owner, repo, n, state, workflow = spec.parts
    pr = _gh_json(env, ["pr", "view", str(n), "-R", f"{owner}/{repo}", "--json", "mergedAt,mergeCommit"]) or {}
    if not pr.get("mergedAt"):
        return False
    if state == "merged":
        return True
    sha = (pr.get("mergeCommit") or {}).get("oid")
    if not sha:
        return False
    runs = _gh_json(env, ["run", "list", "-R", f"{owner}/{repo}", "--commit", sha, "-L", "100",
                          "--json", "workflowName,status,conclusion"]) or []
    for r in runs:
        name = (r.get("workflowName") or "").casefold()
        if (name == workflow.casefold()) if workflow else ("deploy" in name):
            if r.get("conclusion") == "success":
                return True
    return False
