#!/usr/bin/env python3
"""The core CLI's own word on whether it is blocked on the owner, from its hook events.

The core supervisor (core-input-watch.py) otherwise infers a dialog by reading pane text,
which quoted hint text and menus can fool. Claude Code and Codex both fire hook events
that say it directly: a permission request or a question dialog opens (blocked), or the
turn moves on (clear). This module owns the one record those hooks write and the
supervisor reads.

Writer contract (one writer: `record_event`; `write` is its replace step):
  path    <state_dir>/core-block-signal/<socket-key>.<pane-id>.json
  record  {"schema": 1, "state": "blocked"|"clear", "reason": "permission"|"question"|null,
           "interaction": {"tool_use_id", "tool", "input_sha", "command"?} | null,
           "event": <hook event>, "runtime": "claude"|"codex", "session": <tmux session>,
           "pane_id": "%N", "pane_pid": <int>, "ts": <unix seconds>, "source": "hook",
           "transcript": <the CLI's transcript path from the last event> | null}
  writes  read-decide-replace under an flock on <path>.lock; the replace is a temp file +
          os.replace. A blocked record clears only on a turn boundary (UserPromptSubmit, Stop)
          or a tool event of the interaction that blocked; other tool events leave it. A
          PreToolUse of a tool that itself asks the owner (INTERACTIVE_TOOLS) blocks, never clears.
  failure every hook path fails open and silent: no record is a fallback, never a verdict.

Keyed by tmux pane, and bound to the pane's process: a relaunched CLI is a new pane process,
so a record from the previous one can never speak for it.

Usage:
  core_block_signal.py hook --runtime claude|codex [--state-dir DIR]   (hook stdin = event JSON)
  core_block_signal.py codex-args <repo> --codex-home DIR --cwd DIR      (seed trust, then argv)
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import queue
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from file_lock import locked_file

SCHEMA = 1
SUBDIR = "core-block-signal"
#: A clear record vouches for this long. A turn in flight fires a hook on every tool call and
#: at its end; past this the record no longer proves the hooks still fire for this process.
CLEAR_TTL_S = 900.0

BLOCKED, CLEAR = "blocked", "clear"
_TOOL_EVENTS = {"PreToolUse", "PostToolUse", "PostToolUseFailure"}
_TURN_EVENTS = {"UserPromptSubmit", "Stop"}
_CLEAR_EVENTS = _TOOL_EVENTS | _TURN_EVENTS
# Claude's Notification types that mean a dialog waits on a person. idle_prompt is not one:
# it is the empty composer at rest, the state the task notifier delivers into.
_BLOCKING_NOTIFICATIONS = {"permission_prompt": "permission", "elicitation_dialog": "question"}
#: Tools whose own call is a dialog waiting on a person: their PreToolUse opens it, and their
#: PostToolUse (same tool_use_id) or a turn boundary closes it.
INTERACTIVE_TOOLS = {"AskUserQuestion": "question", "ExitPlanMode": "question",
                     "request_user_input": "question"}
#: The events each runtime's hook registration subscribes; Codex has no Notification event.
CLAUDE_EVENTS = ("Notification", "PermissionRequest", "PreToolUse", "PostToolUse",
                 "PostToolUseFailure", "UserPromptSubmit", "Stop")
CODEX_EVENTS = ("PermissionRequest", "PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop")


def event_state(payload: dict) -> "Optional[tuple[str, Optional[str]]]":
    """(state, reason) a hook event implies, or None when it says nothing about a dialog."""
    name = payload.get("hook_event_name") if isinstance(payload, dict) else None
    if name == "PermissionRequest":
        return BLOCKED, "permission"
    if name == "Notification":
        reason = _BLOCKING_NOTIFICATIONS.get(payload.get("notification_type"))
        return (BLOCKED, reason) if reason else None
    if name == "PreToolUse" and payload.get("tool_name") in INTERACTIVE_TOOLS:
        return BLOCKED, INTERACTIVE_TOOLS[payload["tool_name"]]
    if name in _CLEAR_EVENTS:
        return CLEAR, None
    return None


def interaction(payload: dict) -> Optional[dict]:
    """Which tool call an event is about, or None when it names none."""
    if not isinstance(payload, dict):
        return None
    tid, tool = payload.get("tool_use_id"), payload.get("tool_name")
    if not tid and not tool:
        return None
    sha = None
    if "tool_input" in payload:
        sha = hashlib.sha1(json.dumps(payload["tool_input"], sort_keys=True, default=str).encode()).hexdigest()
    out = {"tool_use_id": tid or None, "tool": tool or None, "input_sha": sha}
    command = _permission_command(payload)
    if command:
        out["command"] = command
    return out


COMMAND_MAX = 20000


def _permission_command(payload: dict) -> Optional[str]:
    """The shell command a PermissionRequest asks about, secrets redacted, or None; a command that
    cannot be redacted is not kept."""
    ti = payload.get("tool_input")
    command = ti.get("command") if isinstance(ti, dict) and payload.get("hook_event_name") == "PermissionRequest" else None
    if not isinstance(command, str) or not command.strip():
        return None
    try:
        from chat_redaction import redact_chat_body
        return redact_chat_body(command[:COMMAND_MAX])
    except Exception:  # noqa: BLE001 — a hook never fails the CLI
        return None


def transcript_of(rec: Optional[dict], pane_pid: Optional[int]) -> Optional[str]:
    """The transcript path the pane's last hook event named, while that pane process lives."""
    if not rec or pane_pid is None or rec.get("pane_pid") != pane_pid:
        return None
    path = rec.get("transcript")
    return path if isinstance(path, str) and path else None


def pending_command(rec: Optional[dict], pane_pid: Optional[int]) -> Optional[str]:
    """The command of the permission request a still-blocked record waits on, or None."""
    if not rec or rec.get("state") != BLOCKED or pane_pid is None or rec.get("pane_pid") != pane_pid:
        return None
    command = (rec.get("interaction") or {}).get("command")
    return command if isinstance(command, str) and command else None


def same_interaction(blocked: Optional[dict], event: Optional[dict]) -> bool:
    """True when a tool event is the very call a blocked record is waiting on."""
    if not blocked or not event:
        return False
    if blocked.get("tool_use_id") and event.get("tool_use_id"):
        return blocked["tool_use_id"] == event["tool_use_id"]
    return bool(blocked.get("tool") and blocked.get("input_sha")) and \
        (blocked.get("tool"), blocked.get("input_sha")) == (event.get("tool"), event.get("input_sha"))


def decide(current: Optional[dict], payload: dict, pane_pid: int):
    """(state, reason, interaction) to write for this event over `current`, or None to leave it."""
    implied = event_state(payload)
    if implied is None:
        return None
    state, reason = implied
    held = current if current and current.get("pane_pid") == pane_pid \
        and current.get("state") == BLOCKED else None
    ev = interaction(payload)
    if state == BLOCKED:
        return BLOCKED, reason, ev or (held or {}).get("interaction")
    if held and payload.get("hook_event_name") in _TOOL_EVENTS \
            and not same_interaction(held.get("interaction"), ev):
        return None
    return CLEAR, None, None


def socket_key(socket: str) -> str:
    """A short stable name for a tmux server: pane ids are only unique within one."""
    return hashlib.sha1(os.path.realpath(socket).encode()).hexdigest()[:10]


def record_path(state_dir, socket: str, pane_id: str) -> Path:
    return Path(state_dir) / SUBDIR / f"{socket_key(socket)}.{pane_id.lstrip('%')}.json"


def write(state_dir, socket: str, pane_id: str, pane_pid: int, state: str,
          reason: Optional[str], event: str, runtime: str, session: str,
          now: Optional[float] = None, interaction: Optional[dict] = None,
          transcript: Optional[str] = None) -> Path:
    """Replace the pane's record atomically. Raises on an invalid state or an I/O failure."""
    if state not in (BLOCKED, CLEAR):
        raise ValueError(f"state must be blocked or clear, not {state!r}")
    path = record_path(state_dir, socket, pane_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"schema": SCHEMA, "state": state, "reason": reason if state == BLOCKED else None,
           "interaction": interaction if state == BLOCKED else None,
           "event": str(event)[:64], "runtime": str(runtime)[:32], "session": str(session)[:128],
           "pane_id": pane_id, "pane_pid": int(pane_pid),
           "ts": time.time() if now is None else float(now), "source": "hook",
           "transcript": str(transcript)[:1024] if transcript else None}
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return path


def record_event(state_dir, socket: str, pane_id: str, pane_pid: int, payload: dict,
                 runtime: str, session: str, now: Optional[float] = None) -> Optional[Path]:
    """Apply one hook event to the pane's record under its lock; None when nothing changed."""
    path = record_path(state_dir, socket, pane_id)
    with locked_file(Path(f"{path}.lock"), create_mode=0o666):
        current = read(state_dir, socket, pane_id)
        step = decide(current, payload, pane_pid)
        if step is None:
            return None
        state, reason, inter = step
        seen = payload.get("transcript_path") if isinstance(payload.get("transcript_path"), str) else None
        kept = (current or {}).get("transcript") if (current or {}).get("pane_pid") == pane_pid else None
        return write(state_dir, socket, pane_id, pane_pid, state, reason,
                     payload.get("hook_event_name", ""), runtime, session, now, inter, seen or kept)


def has_records(state_dir, socket: str) -> bool:
    """Whether any pane of this tmux server has a record: a cheap test before asking tmux."""
    d = Path(state_dir) / SUBDIR
    return d.is_dir() and any(d.glob(f"{socket_key(socket)}.*.json"))


def read(state_dir, socket: str, pane_id: str) -> Optional[dict]:
    """The pane's record, or None when absent or unreadable."""
    try:
        rec = json.loads(record_path(state_dir, socket, pane_id).read_text())
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and rec.get("schema") == SCHEMA else None


def verdict(rec: Optional[dict], pane_pid: Optional[int], now: float,
            ttl: float = CLEAR_TTL_S) -> "Optional[tuple[str, Optional[str]]]":
    """("blocked", reason) / ("clear", None) when the record speaks for this pane process
    now, else None: the caller falls back to reading the screen.

    A blocked record does not age out: a dialog can wait on its owner for hours, and the
    pane-process binding already retires it when the CLI goes. A clear one does (CLEAR_TTL_S)."""
    if not rec or pane_pid is None or rec.get("pane_pid") != pane_pid:
        return None
    try:
        age = now - float(rec.get("ts"))
    except (TypeError, ValueError):
        return None
    if rec.get("state") == BLOCKED:
        return BLOCKED, rec.get("reason") or "permission"
    if rec.get("state") == CLEAR and -60.0 <= age <= ttl:
        return CLEAR, None
    return None


def pane_identity(socket: str, target: str, tmux_bin: str = "tmux",
                  runner=subprocess.run) -> "Optional[tuple[str, str, int]]":
    """(session name, pane id, pane pid) of a tmux target, or None when tmux cannot say."""
    try:
        proc = runner([tmux_bin, "-S", socket, "display-message", "-p", "-t", target,
                       "#{session_name}\t#{pane_id}\t#{pane_pid}"],
                      capture_output=True, text=True, timeout=3)
    except Exception:  # noqa: BLE001 — a failed probe is no identity, never a verdict
        return None
    parts = (getattr(proc, "stdout", "") or "").strip().split("\t")
    if getattr(proc, "returncode", 1) != 0 or len(parts) != 3 or not parts[2].isdigit():
        return None
    return parts[0], parts[1], int(parts[2])


def _hook(runtime: str, state_dir: Optional[str]) -> None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    tmux_env, pane = os.environ.get("TMUX", ""), os.environ.get("TMUX_PANE", "")
    if event_state(payload) is None or not tmux_env or not pane:
        return
    socket = tmux_env.split(",", 1)[0]
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import tmux_probe
    ident = pane_identity(socket, pane, tmux_probe.tmux_binary())
    if ident is None:
        return
    if state_dir is None:
        from workspace_default import resolve_workspace
        state_dir = str(Path(resolve_workspace(migrate=False)) / "state")
    session, pane_id, pane_pid = ident
    record_event(state_dir, socket, pane_id, pane_pid, payload, runtime, session)


def _toml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def codex_hook_command(repo: str) -> str:
    # Forward slashes on Windows too: an npm-installed codex runs through Git's env.exe, which halves "\\\\".
    return f"bash {shlex.quote((Path(repo).resolve() / 'src' / 'core-block-hook.sh').as_posix())} codex"


def codex_args(repo: str) -> list:
    """The codex argv that registers the block-signal hooks for one invocation."""
    cmd = codex_hook_command(repo)
    out = []
    for ev in CODEX_EVENTS:
        out += ["-c", f"hooks.{ev}=[{{hooks=[{{type=\"command\",command={_toml_str(cmd)},timeout=10}}]}}]"]
    return out


class _AppServer:
    """A `codex app-server` over stdio, for the two requests trust seeding needs."""

    def __init__(self, argv, env, cwd, timeout):
        self.deadline = time.monotonic() + timeout
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, encoding="utf-8", env=env, cwd=cwd)
        # A thread, not a selector: Windows selects on sockets only.
        self.lines: queue.Queue[str] = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.next_id = 0

    def _read(self):
        """Queue each line, then "" once there are no more."""
        try:
            for line in self.p.stdout:
                self.lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self.lines.put("")

    def call(self, method, params):
        self.next_id += 1
        rid = self.next_id
        self.p.stdin.write(json.dumps({"id": rid, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            left = self.deadline - time.monotonic()
            try:
                line = self.lines.get(timeout=max(left, 0))
            except queue.Empty:
                raise TimeoutError(f"codex app-server did not answer {method}") from None
            if not line:
                raise RuntimeError(f"codex app-server exited before answering {method}")
            msg = json.loads(line)
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result") or {}

    def notify(self, method):
        self.p.stdin.write(json.dumps({"method": method}) + "\n")
        self.p.stdin.flush()

    def close(self):
        # stdin first: on Windows `codex` can be a .cmd, and what it started ends on this, not on the kill.
        for step in (self.p.stdin.close, self.p.kill, lambda: self.p.wait(timeout=5), lambda: self.reader.join(1)):
            try:
                step()
            except Exception:  # noqa: BLE001
                pass
        # While the thread still reads (a child of codex holds the pipe), closing it would block.
        if not self.reader.is_alive():
            self.p.stdout.close()


def _our_hooks(result: dict, cmd: str) -> list:
    return [h for entry in result.get("data", []) for h in entry.get("hooks", [])
            if h.get("source") == "sessionFlags" and h.get("command") == cmd]


#: Codex answers in well under a second on macOS and in about two on Windows, more when several start
#: at once; a launch never waits longer on it.
SEED_TIMEOUT_S = 15.0 if os.name == "nt" else 5.0


def seed_codex_trust(repo: str, codex_home: str, cwd: str, codex_bin: str = "codex",
                     timeout: float = SEED_TIMEOUT_S) -> str:
    """Record Codex's own trust for exactly our block-signal hooks: "trusted" or "already-trusted".

    Codex computes each hook's key and hash (`hooks/list`) and writes the trust record itself
    (`config/value/write`, upsert under `hooks.state`), as its /hooks approval does. Only
    entries whose command is ours are written; any other hook keeps its own trust state.
    Raises when Codex cannot list or trust all of them."""
    cmd = codex_hook_command(repo)
    env = {**os.environ, "CODEX_HOME": codex_home}
    srv = _AppServer([codex_bin, "app-server", *codex_args(repo)], env, cwd, timeout)
    try:
        srv.call("initialize", {"clientInfo": {"name": "sutando-core-block-signal", "version": "1"}})
        srv.notify("initialized")
        hooks = _our_hooks(srv.call("hooks/list", {"cwds": [cwd]}), cmd)
        if len(hooks) != len(CODEX_EVENTS):
            raise RuntimeError(f"codex listed {len(hooks)} of {len(CODEX_EVENTS)} block-signal hooks")
        todo = {h["key"]: {"trusted_hash": h["currentHash"]} for h in hooks if h.get("trustStatus") != "trusted"}
        if not todo:
            return "already-trusted"
        srv.call("config/value/write", {"keyPath": "hooks.state", "mergeStrategy": "upsert", "value": todo})
        after = _our_hooks(srv.call("hooks/list", {"cwds": [cwd]}), cmd)
        if len(after) != len(CODEX_EVENTS) or any(h.get("trustStatus") != "trusted" for h in after):
            raise RuntimeError("codex did not report the block-signal hooks trusted after the write")
        return "trusted"
    finally:
        srv.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("hook")
    h.add_argument("--runtime", required=True, choices=("claude", "codex"))
    h.add_argument("--state-dir")
    c = sub.add_parser("codex-args", help="seed trust for our hooks, then print their argv (NUL-separated)")
    c.add_argument("repo")
    c.add_argument("--codex-home", required=True)
    c.add_argument("--cwd", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "codex-args":
        try:
            status = seed_codex_trust(a.repo, a.codex_home, a.cwd)
        except Exception as exc:  # noqa: BLE001 — untrusted hooks would stop at a review screen
            print(f"block-signal hooks not trusted: {exc}", file=sys.stderr)
            return 1
        print(status, file=sys.stderr)
        sys.stdout.write("".join(arg + "\0" for arg in codex_args(a.repo)))
        return 0
    try:
        _hook(a.runtime, a.state_dir)
    except Exception:  # noqa: BLE001 — a hook must never block the tool it observes
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
