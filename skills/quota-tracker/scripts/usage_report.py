#!/usr/bin/env python3
"""Claude Code's `/usage` plan rows into the quota record, per account, at a bounded cadence.

`claude -p` answers both requests below locally, with no model turn (the shapes are experimental). The
rows include model-scoped weekly limits the status line does not report. src/quota_record.py files them.
- `get_usage` with `skip_behaviors`, a control request on stdin: the plan rows only.
- `/usage` as a prompt, only when the CLI does not know that request: it also reads every transcript of
  the last seven days, which can outlast the time limit on a busy machine.
A failed fetch keeps why in the account's state file as `last_failure`, one entry per request tried, in fixed
words only; an answer without a model's line keeps that as `note`, and the model's last value stays recorded.

The status line recorder calls `maybe_spawn`: a cheap due check, then a detached fetch, so a render or
a turn never waits. The fetch runs from an empty temporary folder with a minimal environment and the
session's own CLAUDE_CONFIG_DIR, takes the account's lock, and backs off on failure. A session running on
another account than its folder's sign-in fetches nothing: the report would be the folder's account.
A session that moved in place to its folder's account fetches once at that move, whatever the interval:
the report kept for that account was read before it.

Config (skills/MANIFEST.md precedence, CLI > env > host .env > manifest `config`):
- QUOTA_USAGE_REPORT_ENABLED: fetch the report (default on).
- QUOTA_USAGE_REPORT_INTERVAL_S: seconds between fetches per account (default 600, never below 300).

    usage_report.py --config-dir DIR [--workspace WS] [--claude PATH] [--force]   one fetch now, if due
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

SKILL_DIR = Path(__file__).resolve().parents[1]
REPO = SKILL_DIR.parents[1]
sys.path.insert(0, str(REPO / "src"))

MANIFEST = SKILL_DIR / "manifest.json"
DEFAULT_INTERVAL_S = 600
MIN_INTERVAL_S = 300
MAX_BACKOFF_S = 7200
FETCH_TIMEOUT_S = 60
STALE_FACTOR = 3
STATE_DIR = "quota-usage-report"
ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TMPDIR")
# What a failure may be recorded as: the word is stored, never the text it was recognised in.
RATE_LIMITED = "rate limited"
ERRORS = (  # the first match counts, so a rate limit wins over the rest
    (RATE_LIMITED, r"\brate.?limit|\btoo many requests\b|\bstatus(?: code)? 429\b"),
    ("request not supported", r"unsupported control request|unknown option"),
    ("not signed in", r"\bnot logged in\b|\blogin expired\b|/login\b|\boauth token (?:revoked|expired|has expired)"
                      r"|\bauthentication_error\b|\bstatus(?: code)? 401\b"),
    ("server error", r"\boverloaded|\binternal server error\b|\bstatus(?: code)? 5\d\d\b"),
    ("network error", r"\b(?:ENOTFOUND|ECONNREFUSED|ECONNRESET|ETIMEDOUT|EAI_AGAIN|EHOSTUNREACH|ENETUNREACH)\b"
                      r"|\bfetch failed\b|\bconnection error\b"),
    ("no disk space", r"\bENOSPC\b|\bno space left on device\b"),
    ("out of memory", r"\bENOMEM\b|\bout of memory\b"),
    ("permission denied", r"\bEACCES\b|\bEPERM\b|\bpermission denied\b"),
)
GET_USAGE, SLASH_USAGE = "get_usage", "/usage"
REQUEST_ID = "usage"
CLI_FLAGS = ("--output-format", "stream-json", "--verbose", "--max-turns", "1", "--tools", "",
             "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "project")


def enabled(environ=None) -> bool:
    import skill_config
    return skill_config.enabled("QUOTA_USAGE_REPORT_ENABLED", MANIFEST, environ=environ)


def interval(environ=None) -> int:
    import skill_config
    try:
        value = int(float(skill_config.config_value("QUOTA_USAGE_REPORT_INTERVAL_S", MANIFEST, environ=environ)))
    except (TypeError, ValueError):
        value = DEFAULT_INTERVAL_S
    return max(MIN_INTERVAL_S, value)


def _state_path(workspace: Path, key: str) -> Path:
    from workspace_default import status_path
    return status_path(STATE_DIR, Path(workspace)) / f"{key}.json"


def _read_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def due(state: dict, now: float) -> bool:
    nxt = state.get("next_at")
    return not isinstance(nxt, (int, float)) or isinstance(nxt, bool) or now >= nxt


def owed(workspace: Path, state: dict) -> Optional[float]:
    """When this session moved in place to its folder's account, if no fetch was started for that move
    yet: the kept report was read before it, so one is owed now whatever the interval. Else None."""
    import quota_record
    moved, seen = quota_record.moved_at(workspace), state.get("moved_at")
    seen = seen if isinstance(seen, (int, float)) and not isinstance(seen, bool) else None
    return moved if moved is not None and (seen is None or moved > seen) else None


def _mark(state: dict, moved: Optional[float]) -> dict:
    kept = moved if moved is not None else state.get("moved_at")
    return {"moved_at": kept} if kept is not None else {}


def backoff(every: int, failures: int) -> int:
    return min(MAX_BACKOFF_S, every * 2 ** max(0, failures - 1))


def claude_binary(environ=None) -> Optional[str]:
    """The binary of the session running this status line, else `claude` on its PATH."""
    env = os.environ if environ is None else environ
    own = env.get("CLAUDE_CODE_EXECPATH") or ""
    if own and os.path.isfile(own) and os.access(own, os.X_OK):
        return own
    return shutil.which("claude", path=env.get("PATH"))


class FetchFailed(Exception):
    """No usable report. `attempts` says why, one entry per request tried."""

    def __init__(self, attempts: list):
        super().__init__("; ".join(f"{a['request']}: {a['reason']}" for a in attempts))
        self.attempts = attempts


def known_error(text: Any) -> str:
    """The fixed word for an error text (ERRORS), else only its length: the text itself is never kept."""
    text = str(text or "").strip()
    if not text:
        return ""
    return next((word for word, pattern in ERRORS if re.search(pattern, text, re.I)),
                f"unknown error ({len(text)} characters)")


def _messages(text: str):
    for line in text.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict):
            yield msg


def parse_stream(text: str) -> Optional[dict]:
    """The `usage_report` of the first assistant message carrying one in stream-json output, else None."""
    for msg in _messages(text):
        if msg.get("type") == "assistant" and isinstance(msg.get("usage_report"), dict):
            return msg["usage_report"]
    return None


def parse_control(text: str) -> tuple:
    """(report, error) of the `get_usage` answer in stream-json output; (None, None) with no answer.
    The answer has the report's own `rate_limits.limits` rows."""
    for msg in _messages(text):
        answer = msg.get("response") if msg.get("type") == "control_response" else None
        if not isinstance(answer, dict) or answer.get("request_id") != REQUEST_ID:
            continue
        if answer.get("subtype") == "success" and isinstance(answer.get("response"), dict):
            return answer["response"], None
        return None, known_error(answer.get("error")) or "no error text"
    return None, None


def _not_read(report: dict) -> bool:
    """Whether the CLI says the account has plan limits yet gives no row list: its own read of them failed,
    which is all it reports when that read was rate limited."""
    limits = report.get("rate_limits")
    return report.get("rate_limits_available") is True and not (
        isinstance(limits, dict) and isinstance(limits.get("limits"), list))


def _attempt(request: str, binary: str, config_dir: str, timeout: float) -> tuple:
    """(report, why it failed) of one request: no tools, no turns, no saved session, no setting source but
    the empty folder's own, so no user hook or MCP server runs. An answer with usable rows counts however the CLI ended."""
    env = {k: os.environ[k] for k in ENV_KEEP if os.environ.get(k)}
    env["CLAUDE_CONFIG_DIR"] = config_dir
    if request == GET_USAGE:
        cmd = [binary, "-p", "--input-format", "stream-json", *CLI_FLAGS]
        asked = json.dumps({"type": "control_request", "request_id": REQUEST_ID,
                            "request": {"subtype": GET_USAGE, "skip_behaviors": True}}).encode() + b"\n"
    else:
        cmd, asked = [binary, "-p", SLASH_USAGE, *CLI_FLAGS], b""
    from quota_record import lanes_from_usage_report
    why: dict = {"request": request}
    with tempfile.TemporaryDirectory(prefix="sutando-usage-") as cwd:
        try:
            out = subprocess.run(cmd, cwd=cwd, env=env, input=asked, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, timeout=timeout, check=False)
            code, stdout, stderr = out.returncode, out.stdout, out.stderr
        except subprocess.TimeoutExpired as exc:
            code, stdout, stderr = None, exc.stdout, exc.stderr
        except OSError as exc:
            return None, {**why, "reason": "not_started", "error": type(exc).__name__}
    text = (stdout or b"").decode("utf-8", "replace")
    report, error = parse_control(text) if request == GET_USAGE else (parse_stream(text), None)
    if lanes_from_usage_report(report) is not None:
        return report, None
    if code is None:
        why.update(reason="timeout", timeout_s=timeout)
    elif report is not None and _not_read(report):
        why.update(reason="usage_not_read", **({"exit_code": code} if code else {}))
    elif code != 0:
        why.update(reason="exit", exit_code=code)
    elif error is not None:
        why.update(reason="refused")
    elif report is not None:
        why.update(reason="no_usable_row")
    else:
        why.update(reason="no_answer")
    if error is not None:
        why["error"] = error
    said = known_error((stderr or b"").decode("utf-8", "replace"))
    if said:
        why["stderr"] = said
    return None, why


def fetch(binary: str, config_dir: str, timeout: float = FETCH_TIMEOUT_S) -> dict:
    """The usage report, by the light request, else by `/usage`; FetchFailed says why there is none.
    After a timeout or a failed start `/usage` is not tried: it does the same work and more. Nor when the
    first was rate limited or could not read the limits: it would ask the same endpoint again."""
    report, why = _attempt(GET_USAGE, binary, config_dir, timeout)
    if report is not None:
        return report
    if why["reason"] in ("timeout", "not_started", "usage_not_read") or RATE_LIMITED in (
            why.get("error"), why.get("stderr")):
        raise FetchFailed([why])
    report, second = _attempt(SLASH_USAGE, binary, config_dir, timeout)
    if report is not None:
        return report
    raise FetchFailed([why, second])


def run_once(workspace: Path, config_dir: str, binary: Optional[str], now: Optional[float] = None,
             force: bool = False, fetcher: Callable[..., Optional[dict]] = fetch, environ=None) -> str:
    """Fetch and record once for the account of `config_dir`, if due. Returns what happened:
    `disabled`, `busy`, `not_due`, `off_folder`, `recorded`, `unchanged` or `failed`."""
    from claude_account import account_key
    from file_lock import try_lock_fd, unlock_fd
    import quota_record
    if not enabled(environ):
        return "disabled"
    at = time.time() if now is None else now
    every = interval(environ)
    probed = account_key(config_dir)
    path = _state_path(workspace, probed)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path.with_name(path.name + ".lock")), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if not try_lock_fd(fd):
            return "busy"
        try:
            state = _read_state(path)
            moved = owed(workspace, state)
            if not force and not due(state, at) and moved is None:
                return "not_due"
            failures = int(state.get("failures") or 0)
            if quota_record.session_off_its_folder(workspace):
                _write_state(path, {**state, "next_at": at + every})
                return "off_folder"
            mark = _mark(state, moved)  # one fetch per move, however it ends
            _write_state(path, {**state, **mark, "next_at": at + 2 * FETCH_TIMEOUT_S})  # in flight: renders spawn no more
            report, attempts = None, [{"reason": "no_binary"}]
            if binary:
                try:
                    report, attempts = fetcher(binary, config_dir), [{"reason": "no_usable_row"}]
                except FetchFailed as exc:
                    attempts = exc.attempts
            if quota_record.lanes_from_usage_report(report) is None:
                failures += 1
                _write_state(path, {**mark, "next_at": at + backoff(every, failures), "failures": failures,
                                    "last_failure": {"at": quota_record.iso(at), "attempts": attempts}})
                return "failed"
            wrote = quota_record.record_usage_report(workspace, report, every * STALE_FACTOR, now=at,
                                                     config_dir=config_dir, probed=probed)
            state = {**mark, "next_at": at + every, "failures": 0}
            if quota_record.model_row_missing(workspace, probed, report):
                state["note"] = {"at": quota_record.iso(at), "reason": "no_model_row"}
            _write_state(path, state)
            return "recorded" if wrote else "unchanged"
        finally:
            unlock_fd(fd)
    finally:
        os.close(fd)


def maybe_spawn(workspace: Path, config_dir: Optional[str], now: Optional[float] = None,
                environ=None, spawn: Callable[[list], Any] = None) -> bool:
    """Start a detached fetch for this session's account when one is due; never waits on it."""
    from claude_account import account_key
    import quota_record
    if not config_dir or not enabled(environ) or quota_record.session_off_its_folder(workspace):
        return False
    at = time.time() if now is None else now
    state = _read_state(_state_path(workspace, account_key(config_dir)))
    if not due(state, at) and owed(workspace, state) is None:
        return False
    binary = claude_binary(environ)
    if not binary:
        return False
    cmd = [sys.executable, str(Path(__file__).resolve()), "--config-dir", config_dir, "--claude", binary,
           "--workspace", str(workspace)]
    (spawn or _spawn)(cmd)
    return True


def _spawn(cmd: list) -> None:
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config-dir", required=True)
    ap.add_argument("--claude")
    ap.add_argument("--workspace")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    import statusline_config as cfg
    ws = Path(a.workspace) if a.workspace else cfg.workspace()
    print(run_once(ws, a.config_dir, a.claude or claude_binary(), force=a.force))
    return 0


if __name__ == "__main__":
    sys.exit(main())
