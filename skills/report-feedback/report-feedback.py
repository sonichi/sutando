#!/usr/bin/env python3
"""Report a bug / feature request / feedback about Sutando to the team.

Files to the cloud /api/feedback route (the same API the desktop "Report an
issue" form uses, which mirrors into GitHub issues), attaching diagnostic
context (platform + a tail of recent workspace logs). This is the single
reporting path for every surface — chat, Discord, Telegram, and voice (via
task delegation) — so there's no per-surface duplication.

Usage:
  python3 skills/report-feedback/report-feedback.py \
      --title "..." [--body "..."] [--kind bug|feature|other] \
      [--severity low|medium|high|critical] [--no-logs] [--auto]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess  # noqa: F401 — tests patch report_feedback.subprocess.run (the Keychain read in cloud_auth)
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

# Cloud session lookup lives in src/cloud_auth.py; the names stay importable
# here because tests and the redirect guard read them off this module.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
import cloud_auth  # noqa: E402
from file_lock import locked_file  # noqa: E402
from git_binary import git_argv  # noqa: E402
from chat_secret_filter import SLACK_TOKEN_PATTERN  # noqa: E402
import vault_set_grammar  # noqa: E402
from vault_set_grammar import NOT_HERE, names_the_command, replace_commands  # noqa: E402

# Hosts /api/feedback may redirect between. Credentials are re-sent ONLY to
# these; any other target aborts rather than forwarding the owner's token.
TRUSTED_API_HOSTS = cloud_auth.TRUSTED_API_HOSTS

# Test seam. Empty in production: a redirect that downgrades to plaintext must
# never replay the bearer token, so http is allowed only where a test opts in.
INSECURE_REDIRECT_HOSTS: frozenset[str] = frozenset()

DEFAULT_CLOUD_ORIGIN = cloud_auth.DEFAULT_CLOUD_ORIGIN
RETIRED_CLOUD_ORIGINS = cloud_auth.RETIRED_CLOUD_ORIGINS
SIGNED_OUT_SENTINEL = cloud_auth.SIGNED_OUT_SENTINEL

# Owner prefs written by the desktop Settings UI (host is the single writer).
# Both default OFF: an automatic report leaves the machine, so absence of the
# file or key is not consent. Only an explicit true from the Settings toggle files.
PREFS_DEFAULTS = {"autoReport": False, "sendLogs": False, "askFirst": False}
# Ask-first: an automatic report is parked as a draft and the owner gets a card
# (File / File without logs / Skip) instead of a filing; the reply files or drops it.
DRAFTS_DIR = "feedback-drafts"
DRAFT_ID_RE = re.compile(r"^fb_[0-9a-f]{10}$")  # the writer's grammar; anything else never becomes a path
HITL_RUNTIME = "report-feedback"
FILED_SUFFIX = ".filed"  # the receipt: the post landed, the card is not yet resolved
POSTING_SUFFIX = ".posting"  # in flight: the post was sent and no answer was recorded
ENGINE_SRC = Path(__file__).resolve().parents[2] / "src"


def _engine_modules() -> None:
    """hitl lives in the engine's src: one place adds the path, for every importer in this file."""
    if str(ENGINE_SRC) not in sys.path:
        sys.path.insert(0, str(ENGINE_SRC))
ASK_ACTIONS = [
    {"id": "file", "kind": "confirmation", "label": "File this bug report"},
    {"id": "file_no_logs", "kind": "confirmation", "label": "File without logs"},
    {"id": "skip", "kind": "confirmation", "label": "Skip"},
]
# Auto-report throttle state (this script is the single writer).
AUTO_STATE_FILE = "feedback-auto-reports.json"
AUTO_DEDUPE_WINDOW_S = 24 * 3600
AUTO_DAILY_CAP = 5
HISTORICAL_HOLD_S = 72 * 3600


def _git(repo: Path, *args: str) -> Optional[str]:
    # Without this guard git can walk up and report an unrelated parent repo.
    if not (repo / ".git").exists():
        return None
    try:
        return subprocess.check_output(
            git_argv("-C", str(repo), *args), stderr=subprocess.DEVNULL,
            timeout=2, text=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        ).strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text().strip() or None
    except (OSError, ValueError):
        return None


def _commit(value) -> Optional[str]:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40,64}", value) else None


def build_versions(repo: Optional[Path] = None) -> dict:
    """Report checkout identities and existing bundle provenance without guessing releases."""
    repo = repo or Path(__file__).resolve().parents[2]
    engine = repo.parent
    desktop = engine.parent
    hosted = engine.name == "engine"
    manifest = _read_json(engine / "ENGINE_MANIFEST.json") if hosted else {}
    bundled_sha = _commit(manifest.get("sha"))
    host_sha = _commit(_read_text(engine / "build-id.txt")) if hosted else None
    host_version = _read_text(engine / "ag2space-version.txt") if hosted else None
    versions = {
        "sutando": {"version": "unknown", "commit": bundled_sha or "unknown"},
        "ag2space": {"version": host_version or "unknown", "commit": host_sha or "unknown"},
    }
    if bundled_sha:
        versions["sutando"]["build"] = bundled_sha + ("-dirty" if manifest.get("dirty") is True else "")
    for name, source in (("sutando", repo), ("ag2space", desktop)):
        is_source = name == "sutando" or (hosted and (desktop / "src-tauri/tauri.conf.json").is_file())
        if not is_source or not (source / ".git").exists():
            continue
        info = versions[name]
        if info["commit"] != "unknown":
            info["bundled_commit"] = info["commit"]
            if info.get("build"):
                info["bundled_build"] = info["build"]
        description = _git(source, "describe", "--tags", "--always", "--dirty")
        version = description if name == "sutando" else _read_json(source / "src-tauri/tauri.conf.json").get("version")
        info.update(version=version if isinstance(version, str) and version else "unknown",
                    commit=_git(source, "rev-parse", "HEAD") or "unknown")
        info.pop("build", None)
        if description:
            info["build"] = description
    return versions


def body_with_versions(body: str, versions: dict) -> str:
    """Keep build identities visible to mirrors that only consume the body."""
    lines = [body, "", "### Build versions"]
    for key, label in (("sutando", "Sutando"), ("ag2space", "AG2Space")):
        info = versions.get(key, {})
        info = info if isinstance(info, dict) else {}
        line = f"- {label}: {info.get('version') or 'unknown'} (commit: {info.get('commit') or 'unknown'})"
        if info.get("build"):
            line += f"; build: {info['build']}"
        if info.get("bundled_commit"):
            line += f"; bundled commit: {info['bundled_commit']}"
        if info.get("bundled_build"):
            line += f"; bundled build: {info['bundled_build']}"
        lines.append(line)
    return "\n".join(lines)


def recovery_report_content(rec: dict) -> tuple[str, dict]:
    """Describe the persisted hold interval without changing the draft or recovery state."""
    recovery = dict(rec["payload"]["recovery"])
    timestamps = {}
    for key, value in (("observed_at", rec.get("created")), ("released", recovery.get("released"))):
        try:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("unknown timestamp")
            timestamps[key] = datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
        except (ValueError, OverflowError, OSError):
            value = None
            timestamps[key] = "unknown"
        recovery[key] = value
    observed, released = recovery["observed_at"], recovery["released"]
    elapsed = (released - observed if observed is not None and released is not None
               and released >= observed else None)
    recovery["held_seconds"] = elapsed
    recovery["historical"] = elapsed >= HISTORICAL_HOLD_S if elapsed is not None else None
    duration = str(timedelta(seconds=elapsed)) if elapsed is not None else "unknown"
    lines = [rec["payload"]["body"], "", "### Automatic report timing",
             f"- Original observation (UTC): {timestamps['observed_at']}",
             f"- Released (UTC): {timestamps['released']}",
             f"- Elapsed hold duration: {duration}"]
    if recovery["historical"]:
        lines.extend(["", "**Historical report:** Held for at least 72 hours. This describes an earlier "
                      "observation and may not reflect the current state."])
    return "\n".join(lines), recovery


VAULT_LINE = "<line removed: vault command>"
LOG_LINES, CLEANED_LINES, LONG_LINE = 40, 200, 4000
_KEY = r"(?:<KEY>|\[name\]|[A-Z][A-Z0-9_]*)"
# Sutando's own help lines: the command with a fixed text in the value's place, or in a fixed sentence. Never a pattern
# that a real value could fit. tests/report-feedback.test.py reads the source for such lines.
_OWN_HELP = re.compile("|".join((
    rf"vault set {_KEY} <value>(?=`?, then )", rf"vault set {_KEY} <the agent's (?:gateway URL|relay token)>(?=[`)]|\s*$)",
    rf"`vault set {_KEY} …`", rf"\(`vault set {_KEY}`\)",
    rf"unquoted `vault set(?: {_KEY})?` (?:is REFUSED|\(can't validate\))", "vault set it to the agent's relay token",
    r"vault set the token, then bash src/restart\.sh", r"vault set: (?:missing KEY \(value is read from stdin\)|pass the value on stdin, not argv)")))


def _line_to_clean(line: str) -> str:
    """`line` as the cleaning may read it. Our own help line goes alone, but for the first half of a command at its end,
    which the next line may go on with. A very long one is cut, since the grammar is slow on it; around a command so that
    no end of the value can be read, and then everything after it goes too."""
    if names_the_command(line) and not names_the_command(_OWN_HELP.sub(" ", line)):
        return VAULT_LINE + ("\nvault" if re.search(r"vault[\W_]*$", vault_set_grammar._seen(line), re.IGNORECASE) else "")
    if len(line) <= LONG_LINE:
        return line
    command = vault_set_grammar._COMMAND.search(vault_set_grammar._seen(line))
    if command:
        kept = line[max(0, command.start() - 200):]
        return kept if len(kept) <= LONG_LINE else f"{kept[:LONG_LINE]} … …"
    # The word at its end may be the first half of a command that goes on in the next line.
    return VAULT_LINE if names_the_command(line) else f"{line[:LONG_LINE - 200]} … {line.rstrip()[-200:]}"


def _without_vault_values(text: str) -> str:
    """One log without the value of any vault command in it, over lines too; everything after a command whose value
    cannot be told goes. The line of the command stays, for _redact to drop."""
    return replace_commands("\n".join(map(_line_to_clean, text.split("\n"))), lambda _command: f"vault set [name] {NOT_HERE}")


def _redact(text: str) -> str:
    """Best-effort scrub of secrets/PII before a log excerpt leaves the machine.

    A backstop, not a guarantee: the /api/feedback mirror is a private Slack
    channel today, but /api/feedback can also open GitHub issues, so we mask the
    obvious leak vectors (auth headers, key=value secrets, common token formats,
    and the home-dir username) rather than ship raw logs. Kept deliberately
    simple — it should never throw or mangle the excerpt beyond recognition.
    """
    if not text:
        return text
    # A line that names the vault command goes whole; logs_excerpt has taken out what goes on in the next lines.
    text = "\n".join(VAULT_LINE if names_the_command(line) else line for line in text.split("\n"))
    # Authorization: Bearer <tok>  /  "Bearer abc123"
    text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._\-]+", "Bearer <redacted>", text)
    # token=... / api_key: "..." / key=... / secret=... / password=... / authorization=...
    text = re.sub(
        r"(?i)\b(token|api[_-]?key|key|secret|password|passwd|authorization)\b"
        r"(\s*[:=]\s*)(\"?)([^\s\"',;&]+)",
        r"\1\2\3<redacted>",
        text,
    )
    # Slack tokens come from the engine's one family definition, so a rotated
    # xoxe.xoxp- or an xapp- token is scrubbed exactly as the bridges scrub it.
    text = SLACK_TOKEN_PATTERN.sub("<redacted-token>", text)
    # Broad backstop kept from before the shared family: this excerpt leaves the
    # machine, so underscore, letter-first and prose-shaped xox lookalikes go too.
    text = re.sub(
        r"\b(sk|xox[a-z]|xapp|ghp|gho|ghs|github_pat)[_-][A-Za-z0-9_\-]{6,}",
        "<redacted-token>",
        text,
    )
    # Google API keys used in Gemini transport URLs: AIza + 35 URL-safe chars.
    text = re.sub(r"\bAIza[0-9A-Za-z_\-]{35}\b", "<redacted-token>", text)
    # AWS access keys: AKIA + 16 uppercase alphanumeric (no separator — AKIAIOSFODNN7EXAMPLE)
    text = re.sub(r"\bAKIA[A-Z0-9]{16}\b", "<redacted-token>", text)
    # Home dir → /Users/<user> so the OS username doesn't leak
    home = str(Path.home())
    if home and home != "/":
        text = text.replace(home, "/Users/<user>")
    return text


def resolve_workspace() -> Path:
    """Canonical workspace, mirroring the TS/py resolver; fall back to <repo>/workspace."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
        from workspace_default import resolve_workspace as rw  # type: ignore

        return Path(rw())
    except Exception:
        return Path(__file__).resolve().parents[2] / "workspace"


# Wrappers, not aliases: each hands its sibling down as the injected reader, so
# patching _keychain_get here still steers the chain (every Keychain key is a candidate).
_normalize_base = cloud_auth.normalize_base
_fnv1a64 = cloud_auth.fnv1a64
origin_vault_key = cloud_auth.origin_vault_key
resolve_cloud_origin = cloud_auth.resolve_cloud_origin


def _keychain_get(key: str):
    return cloud_auth.keychain_get(key)


def read_keychain_auth():
    return cloud_auth.read_keychain_auth(get=_keychain_get)


def read_cloud_auth(ws: Path):
    return cloud_auth.read_cloud_auth(ws, keychain_get=_keychain_get)


def why_no_logs(ws: Path) -> str:
    """Why logs_excerpt() came back empty, in words a ticket reader can act on.

    Runs ONLY on the failure path, so it must never raise: logs_excerpt() already
    degraded to (None, []) here, and an exception would turn a report filed
    without logs into a report not filed at all.
    """
    logs = ws / "logs"
    try:
        if not logs.is_dir():
            return f"no logs directory at {logs} (reporter ran outside a live workspace)"
        if not any(_attachable_logs(logs)):
            return f"{logs} has no .log files"
    except OSError as exc:
        return f"{logs} could not be listed ({type(exc).__name__})"
    except Exception:  # noqa: BLE001 - the explanation must not outrank the report
        return f"{logs} could not be inspected"
    return f"{logs} exists but its log files could not be read"


def read_prefs(ws: Path) -> dict:
    """Owner bug-report prefs from <workspace>/state/feedback-prefs.json.

    Written by the desktop Settings toggles ("File automatic bug reports",
    "Send logs with bug reports"). Missing file, missing key, or a non-bool
    value all read as PREFS_DEFAULTS: autoReport OFF, sendLogs OFF.

    Absence is not consent. An automatic report sends the owner's error context
    to the cloud, and the log excerpt adds incidental owner data (paths with
    usernames, hostnames, workspace content), so both are opt-in: an owner who
    has never turned the toggles on files nothing automatically.
    """
    prefs = dict(PREFS_DEFAULTS)
    try:
        d = json.loads((ws / "state" / "feedback-prefs.json").read_text())
        for k in prefs:
            if isinstance(d.get(k), bool):
                prefs[k] = d[k]
    except Exception:
        pass
    return prefs


def _drafts_dir(ws: Path) -> Path:
    return ws / "state" / DRAFTS_DIR


def write_draft(ws: Path, payload: dict, now: float | None = None) -> str:
    """Park a report the owner has not approved yet; returns the draft id."""
    payload = {**payload, "versions": build_versions()}
    d = _drafts_dir(ws)
    d.mkdir(parents=True, exist_ok=True)
    draft_id = f"fb_{uuid.uuid4().hex[:10]}"
    rec = {"id": draft_id, "created": now if now is not None else time.time(), "payload": payload}
    tmp = d / f".{draft_id}.tmp"
    tmp.write_text(json.dumps(rec, indent=2) + "\n")
    os.replace(tmp, d / f"{draft_id}.json")
    return draft_id


def list_drafts(ws: Path, state: str = "draft") -> list:
    """Parked drafts (default), or the in-flight ones (`state="posting"`), oldest first."""
    suffix = POSTING_SUFFIX if state == "posting" else ".json"
    out = []
    for f in sorted(_drafts_dir(ws).glob(f"fb_*{suffix}")):
        try:
            out.append(json.loads(f.read_text()))
        except Exception:
            continue
    return out


def _draft_path(ws: Path, draft_id: str) -> Path:
    if not DRAFT_ID_RE.match(draft_id or ""):
        raise ValueError(f"not a draft id: {draft_id!r}")
    return _drafts_dir(ws) / f"{draft_id}.json"


def load_draft(ws: Path, draft_id: str) -> dict | None:
    try:
        return json.loads(_draft_path(ws, draft_id).read_text())
    except Exception:
        return None


def drop_draft(ws: Path, draft_id: str) -> None:
    try:
        _draft_path(ws, draft_id).unlink()
    except FileNotFoundError:
        pass


def filed_receipt(ws: Path, draft_id: str) -> Path:
    return _draft_path(ws, draft_id).with_suffix(FILED_SUFFIX)


def posting_marker(ws: Path, draft_id: str) -> Path:
    return _draft_path(ws, draft_id).with_suffix(POSTING_SUFFIX)


def mark_posting(ws: Path, draft_id: str) -> None:
    """Before the post: the draft becomes the in-flight marker, so a death mid-request leaves
    an indeterminate outcome on disk instead of a draft that a retry would post again."""
    os.replace(_draft_path(ws, draft_id), posting_marker(ws, draft_id))


def unmark_posting(ws: Path, draft_id: str) -> None:
    """The server answered and did not file: the draft is a draft again."""
    os.replace(posting_marker(ws, draft_id), _draft_path(ws, draft_id))


def mark_filed(ws: Path, draft_id: str) -> None:
    """The server answered 2xx: one atomic rename, and a retry that finds the receipt never posts."""
    os.replace(posting_marker(ws, draft_id), filed_receipt(ws, draft_id))


def clear_filed(ws: Path, draft_id: str) -> None:
    filed_receipt(ws, draft_id).unlink(missing_ok=True)


def decision_for_reply(text: str) -> str | None:
    """Map an action reply's body (the card label, optionally `label — note`) to a decision."""
    head = (text or "").split(" — ", 1)[0].strip().lower()
    for a in ASK_ACTIONS:
        if head == a["label"].lower():
            return a["id"]
    return None


def hitl_manager(ws: Path):
    """The engine's HITL store: the bridge projects what is created here and applies the clicks."""
    _engine_modules()
    from hitl.cards import manager_for  # type: ignore

    return manager_for(ws)


def register_ask(ws: Path, draft_id: str, title: str, device: str) -> str:
    """One HumanRequirement per draft: the card the owner sees, keyed to the draft by guard."""
    _engine_modules()
    from hitl.cards import create_choice  # type: ignore

    # turn_on_action (the helper's default): the click reaches the core as a task, so the Stop hook runs at once
    return create_choice(
        f"I hit what looks like a Sutando/AG2 Space defect: {title}. File it to the team?",
        ASK_ACTIONS, draft_id, {"draft_id": draft_id, "title": title},
        runtime=HITL_RUNTIME, title="File a bug report?",
        device={"id": f"{HITL_RUNTIME}:{draft_id}", "name": device}, manager=hitl_manager(ws),
    ).id


def requirement_for_draft(manager, draft_id: str):
    for req in manager.active():
        if req.runtime == HITL_RUNTIME and req.guard == draft_id:
            return req
    return None


HELD_ACTIONS = [
    {"id": "file", "kind": "confirmation", "label": "File it again"},
    {"id": "skip", "kind": "confirmation", "label": "Skip"},
]


def register_held(ws: Path, manager, draft_id: str, title: str, device: str) -> str:
    """The post got no answer: a new card says so and asks again. Same guard grammar with a suffix,
    so the store dedupes a repeat and the click's task path is the same one."""
    _engine_modules()
    from hitl.cards import create_choice  # type: ignore

    return create_choice(
        (f"The report \"{title}\" was sent but no answer came back, so it may or may not be filed. "
         f"File it again, or skip it?"),
        HELD_ACTIONS, f"{draft_id}:held", {"draft_id": draft_id, "title": title, "held": True},
        runtime=HITL_RUNTIME, title="Bug report: filed or not?",
        device={"id": f"{HITL_RUNTIME}:{draft_id}:held", "name": device}, manager=manager,
    ).id


def apply_clicks(ws: Path, prefs: dict, device: str, *, release_automatic: bool = True) -> dict:
    """Register parked drafts that have no card yet, then run every choice the owner clicked.
    A decision that cannot complete (signed out, API down) stays in progress for the next run;
    one whose post landed but whose card did not resolve finishes from its receipt, without posting."""
    out = {"registered": [], "applied": [], "kept": [], "cancelled": [], "held": []}
    manager = hitl_manager(ws)
    for rec in list_drafts(ws):
        if rec["payload"].get("recovery"):
            if not release_automatic and requirement_for_draft(manager, rec["id"]) is None:
                continue
            if not prefs["autoReport"]:
                archive_recovery(ws, rec, "disabled")
                continue
            if not recovery_ready(rec):
                continue
            recovery = rec["payload"]["recovery"]
            if not recovery.get("released"):
                ok, reason = check_auto_gate(ws, rec["payload"]["title"])
                if not ok:
                    out["kept"].append(rec["id"])
                    continue
                recovery["released"] = time.time()
                recovery["release_reason"] = ("recovery_failed" if recovery["state"] == "failed"
                                               else "no_recovery_within_one_hour")
                save_draft(ws, rec)
                record_auto_report(ws, rec["payload"]["title"])
            if not (prefs["askFirst"] or rec["payload"].get("ask") or
                    requirement_for_draft(manager, rec["id"]) is not None):
                rc = decide(ws, prefs, rec["id"], "file", owner_approved=False)
                if rc == 0:
                    out["applied"].append(rec["id"])
                else:
                    out["kept"].append(rec["id"])
                continue
        if requirement_for_draft(manager, rec["id"]) is None:
            out["registered"].append(register_ask(ws, rec["id"], rec["payload"]["title"], device))
    for rec in list_drafts(ws, state="posting"):
        if rec["payload"].get("recovery") and requirement_for_draft(manager, rec["id"]) is None:
            register_held(ws, manager, rec["id"], rec["payload"]["title"], device)
    for req in manager.active():
        if req.runtime != HITL_RUNTIME or req.status != "in_progress" or not req.chosen_action:
            continue
        draft_id = str((req.subject or {}).get("draft_id") or req.guard)
        if not DRAFT_ID_RE.match(draft_id):
            manager.cancel(req.id)
            out["cancelled"].append(req.id)
            continue
        if (req.subject or {}).get("held"):
            # The owner answered the held card: file again on purpose, or drop the in-flight draft.
            if not posting_marker(ws, draft_id).exists() and load_draft(ws, draft_id) is None:
                manager.cancel(req.id)  # settled by hand meanwhile
                out["cancelled"].append(req.id)
                continue
            if decide(ws, prefs, draft_id, req.chosen_action) == 0:
                manager.resolve(req.id)
                clear_filed(ws, draft_id)
                out["applied"].append(req.id)
            else:
                out["kept"].append(req.id)
            continue
        if filed_receipt(ws, draft_id).exists():
            manager.resolve(req.id)
            clear_filed(ws, draft_id)
            out["applied"].append(req.id)
            continue
        if posting_marker(ws, draft_id).exists():
            # The post was sent and nothing came back: it may or may not have filed. Never
            # re-post on a guess: the answered card closes, and a new card asks the owner.
            title = str((req.subject or {}).get("title") or draft_id)
            held_id = register_held(ws, manager, draft_id, title, device)
            manager.resolve(req.id)
            print(f"HELD: draft {draft_id} has an in-flight post with no recorded answer; "
                  f"asked again as {held_id} (File it again / Skip); --decide {draft_id} file|skip also settles it.")
            out["held"].append(held_id)
            continue
        if load_draft(ws, draft_id) is None:
            manager.cancel(req.id)  # the draft is gone (decided by hand, or never valid): nothing to run
            out["cancelled"].append(req.id)
            continue
        if decide(ws, prefs, draft_id, req.chosen_action) == 0:
            manager.resolve(req.id)
            clear_filed(ws, draft_id)
            out["applied"].append(req.id)
        else:
            out["kept"].append(req.id)
    return out


def pending_clicks(ws: Path) -> int:
    """How many cards the owner has answered that this skill has not finished — the hook's cheap gate."""
    try:
        return sum(1 for r in hitl_manager(ws).active()
                   if r.runtime == HITL_RUNTIME and r.status == "in_progress" and r.chosen_action)
    except Exception:  # noqa: BLE001 — no store, no engine: nothing to apply
        return 0


def save_draft(ws: Path, rec: dict) -> None:
    path = _draft_path(ws, rec["id"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=2) + "\n")
    os.replace(tmp, path)


def recovery_ready(rec: dict, now: float | None = None) -> bool:
    recovery = rec["payload"]["recovery"]
    now = time.time() if now is None else now
    return (recovery["state"] == "failed" or
            (recovery["state"] == "not_started" and now >= recovery["deadline"]))


def hold_report(ws: Path, payload: dict) -> str:
    for rec in list_drafts(ws):
        if rec["payload"].get("recovery") and _auto_key(rec["payload"]["title"]) == _auto_key(payload["title"]):
            return rec["id"]
    payload = dict(payload)
    payload["recovery"] = {"state": "not_started", "deadline": time.time() + 3600}
    return write_draft(ws, payload)


def archive_recovery(ws: Path, rec: dict, state: str) -> None:
    rec["payload"]["recovery"]["state"] = state
    save_draft(ws, rec)
    os.replace(_draft_path(ws, rec["id"]), _draft_path(ws, rec["id"]).with_suffix(".suppressed"))
    manager = hitl_manager(ws)
    req = requirement_for_draft(manager, rec["id"])
    if req is not None:
        manager.cancel(req.id)


def update_recovery(ws: Path, incident: str, outcome: str) -> None:
    if outcome not in ("started", "succeeded", "failed"):
        raise ValueError("recovery outcome must be started | succeeded | failed")
    rec = load_draft(ws, incident)
    if not rec or not rec["payload"].get("recovery"):
        raise ValueError("unknown or already submitted incident")
    recovery = rec["payload"]["recovery"]
    if outcome == "succeeded":
        archive_recovery(ws, rec, "succeeded")
        return
    if recovery.get("released"):
        raise ValueError("incident already released; only verified success can suppress an unsent report")
    if outcome == "started" and recovery["state"] == "failed":
        raise ValueError("a final failed outcome cannot be reset")
    recovery["state"] = "recovering" if outcome == "started" else "failed"
    recovery["updated"] = time.time()
    save_draft(ws, rec)


def _auto_state_path(ws: Path) -> Path:
    return ws / "state" / AUTO_STATE_FILE


def _read_auto_state(ws: Path) -> list:
    try:
        d = json.loads(_auto_state_path(ws).read_text())
        return [r for r in d.get("reports", []) if isinstance(r, dict)]
    except Exception:
        return []


def _auto_key(title: str) -> str:
    return hashlib.sha1(" ".join(title.lower().split()).encode()).hexdigest()


def check_auto_gate(ws: Path, title: str, now: float | None = None):
    """(ok, reason) — dedupe identical titles and cap volume in a 24h window."""
    now = now or time.time()
    recent = [r for r in _read_auto_state(ws) if now - r.get("ts", 0) < AUTO_DEDUPE_WINDOW_S]
    if any(r.get("key") == _auto_key(title) for r in recent):
        return False, "an identical report was already filed in the last 24h"
    if len(recent) >= AUTO_DAILY_CAP:
        return False, f"auto-report cap reached ({AUTO_DAILY_CAP} per 24h)"
    return True, ""


def record_auto_report(ws: Path, title: str, now: float | None = None) -> None:
    now = now or time.time()
    recent = [r for r in _read_auto_state(ws) if now - r.get("ts", 0) < AUTO_DEDUPE_WINDOW_S]
    recent.append({"key": _auto_key(title), "ts": now})
    path = _auto_state_path(ws)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"reports": recent}))
        os.replace(tmp, path)
    except Exception:
        pass  # throttle state is best-effort; never fail the report over it


# Files kept to hold what the owner and others said (conversation.log, a terminal pane capture);
# matched by name so a new file of that kind is left out without an edit here.
_CONVERSATION_LOG_NAME = re.compile(r"conversation|transcript|chat|message|dialog|history|pane", re.I)


def _attachable_logs(logs: Path):
    return (f for f in logs.iterdir() if f.suffix == ".log" and not _CONVERSATION_LOG_NAME.search(f.stem))


def logs_excerpt(ws: Path):
    """Last 40 lines of the 4 most-recent <workspace>/logs/*.log (capped ~8KB), conversation files excluded."""
    try:
        logs = ws / "logs"
        if not logs.is_dir():
            return None, []
        files = sorted(
            _attachable_logs(logs),
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        )[:4]
        parts = []
        for f in files:
            # More lines are cleaned than shown: a vault command above those may go on in them.
            recent = _without_vault_values("\n".join(f.read_text(errors="replace").splitlines()[-CLEANED_LINES:]))
            tail = "\n".join(recent.splitlines()[-LOG_LINES:])
            parts.append(f"===== {f.name} (last 40 lines) =====\n{tail}")
        return _redact("\n\n".join(parts))[-8000:], [f.name for f in files]
    except Exception:
        return None, []


def reference_id(resp) -> str | None:
    """The report's id from the feedback API's `{"ok": true, "id": ...}` answer, or None:
    a 2xx whose body is unreadable or names no id is still a filed report."""
    try:
        ref = json.loads(resp.read() or b"{}").get("id")
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    return ref if isinstance(ref, str) and ref else None


def reference_note(receipt: dict) -> str:
    return f" Reference: {receipt['id']}." if receipt.get("id") else ""


def post_feedback(url: str, payload: dict, token: str, _hops: int = 0,
                  receipt: dict | None = None) -> int:
    """POST the report, following one 307/308 hop itself; `receipt` gets the report's `id`.

    urllib only auto-follows 307/308 for GET/HEAD — for POST it raises instead,
    so a cloud host that redirects (sutando.ag2.ai -> .space) makes every report
    fail with `feedback API 307` and file nothing.
    """
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "Sutando-Feedback/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            if receipt is not None:
                receipt["id"] = reference_id(r)
            return r.status
    except urllib.error.HTTPError as e:
        if e.code not in (307, 308) or _hops >= 2:
            raise
        loc = e.headers.get("Location")
        if not loc:
            raise
        nxt = urllib.parse.urljoin(url, loc)
        split = urllib.parse.urlsplit(nxt)
        host = split.hostname or ""
        # Userinfo lets a target read as a trusted host to this check while
        # resolving elsewhere in other parsers; refuse rather than reconcile.
        if split.username or split.password:
            raise RuntimeError(
                "refusing to forward credentials to a redirect target carrying userinfo"
            ) from e
        if host not in TRUSTED_API_HOSTS:
            raise RuntimeError(
                f"refusing to forward credentials to untrusted redirect host {host!r}"
            ) from e
        if split.scheme != "https" and host not in INSECURE_REDIRECT_HOSTS:
            raise RuntimeError(
                f"refusing to forward credentials over {split.scheme or 'no'} scheme to {host!r}"
            ) from e
        return post_feedback(nxt, payload, token, _hops + 1, receipt)


def decide(ws: Path, prefs: dict, draft_id: str, choice: str, *, owner_approved: bool = True) -> int:
    """The owner answered the card: file (with logs per prefs), file without logs, or skip.
    Returns the exit code; every failure keeps the draft parked."""
    if choice not in ("file", "file_no_logs", "skip"):
        print(f"ERROR: choice must be file | file_no_logs | skip, got {choice!r}.")
        return 1
    if DRAFT_ID_RE.match(draft_id or "") and filed_receipt(ws, draft_id).exists():
        print(f"OK: draft {draft_id} was already filed; the receipt closes the card on the next --apply.")
        return 0
    if DRAFT_ID_RE.match(draft_id or "") and posting_marker(ws, draft_id).exists():
        # An explicit --decide on an in-flight draft is the owner's call: skip drops it, file re-posts.
        if choice == "skip":
            posting_marker(ws, draft_id).unlink()
            print(f"SKIPPED: in-flight draft {draft_id} dropped at the owner's request.")
            return 0
        unmark_posting(ws, draft_id)
    rec = load_draft(ws, draft_id)
    if not rec:
        print(f"ERROR: no parked draft {draft_id}.")
        return 1
    if choice == "skip":
        drop_draft(ws, draft_id)
        print(f"SKIPPED: draft {draft_id} dropped at the owner's request.")
        return 0
    if rec["payload"].get("recovery") and not recovery_ready(rec):
        print(f"HELD: incident {draft_id} is awaiting recovery.")
        return 3
    auth = read_cloud_auth(ws)
    base, token = auth
    refusal = None if token else cloud_auth.refusal_message(auth)
    if refusal:
        print(f"ACCOUNT_REFUSED: {refusal} The draft stays parked.")
        return 2
    if not token:
        print(f"NOT_SIGNED_IN: not signed in to Sutando Cloud (probed {base or resolve_cloud_origin()}) — the draft stays parked; sign in, then retry.")
        return 2
    d = rec["payload"]
    ctx: dict = {"source": "core-agent", "platform": platform.platform(), "python": platform.python_version(),
                 "auto": bool(d.get("auto")), "owner_approved": owner_approved, "idempotency_key": draft_id}
    ctx["versions"] = d.get("versions") or {
        name: {"version": "unknown", "commit": "unknown"} for name in ("sutando", "ag2space")
    }
    body = d["body"]
    if d.get("recovery"):
        ctx["recovery"] = d["recovery"]
        if d.get("auto"):
            body, ctx["recovery"] = recovery_report_content(rec)
    with_logs = choice == "file" and prefs["sendLogs"] and not d.get("no_logs")
    if with_logs:
        excerpt, names = logs_excerpt(ws)
        if excerpt:
            ctx["last_logs_excerpt"] = excerpt
            ctx["log_files"] = names
        else:
            ctx["logs_omitted"] = why_no_logs(ws)
    else:
        ctx["logs_opted_out"] = True
    payload = {"kind": d["kind"], "severity": d["severity"], "title": d["title"], "body": body_with_versions(body, ctx["versions"]), "context": ctx}
    mark_posting(ws, draft_id)
    receipt: dict = {}
    try:
        status = post_feedback(f"{base.rstrip('/')}/api/feedback", payload, token, receipt=receipt)
    except urllib.error.HTTPError as e:
        if 400 <= e.code < 500:
            unmark_posting(ws, draft_id)  # a client error proves no write: the draft is a draft again
            print(f"ERROR: feedback API {e.code}: {e.read().decode(errors='replace')[:300]}")
        else:
            # A 5xx can follow a committed write; it proves nothing, so the marker stays and the
            # held card asks the owner rather than a retry posting on a guess.
            print(f"ERROR: feedback API {e.code} — draft {draft_id} held as in flight (it may have been filed).")
        return 1
    except Exception as e:  # noqa: BLE001 — no answer: indeterminate, the marker stays for --apply to hold
        print(f"ERROR: {e} — draft {draft_id} held as in flight (it may have been filed); --decide it.")
        return 1
    mark_filed(ws, draft_id)  # the ledger was written when the card was asked; the receipt guards the retry
    print(f"OK: filed {d['kind']} report ({status}) from draft {draft_id}.{reference_note(receipt)}")
    return 0


def _main() -> None:
    ap = argparse.ArgumentParser()
    # Optional at parse time: --drafts and --decide carry no title; filing and asking enforce it below.
    ap.add_argument("--title", default="")
    ap.add_argument("--body", default="")
    ap.add_argument("--kind", choices=["bug", "feature", "other"], default="bug")
    ap.add_argument("--severity", choices=["low", "medium", "high", "critical"], default="medium")
    ap.add_argument("--no-logs", action="store_true", help="Omit the diagnostic log excerpt.")
    ap.add_argument(
        "--auto",
        action="store_true",
        help="Agent-initiated automatic report: honors the owner's auto-report "
        "setting and is deduped/rate-limited. Exits 3 (SKIPPED) when gated.",
    )
    ap.add_argument("--ask", action="store_true",
                    help="Park the report as a draft and ask with a File / File without logs / Skip card instead of filing.")
    ap.add_argument("--apply", action="store_true",
                    help="Register parked drafts that have no card yet and run the choices the owner clicked.")
    ap.add_argument("--decide", nargs=2, metavar=("DRAFT_ID", "CHOICE"),
                    help="Apply a choice to a parked draft by hand: file | file_no_logs | skip.")
    ap.add_argument("--drafts", action="store_true", help="List parked drafts as JSON and exit.")
    ap.add_argument("--recovery", nargs=2, metavar=("INCIDENT_ID", "OUTCOME"),
                    help="Record existing recovery: started | succeeded | failed. Never starts a repair.")
    a = ap.parse_args()

    ws = resolve_workspace()
    prefs = read_prefs(ws)

    device = platform.node().split(".")[0]
    if a.drafts:
        print(json.dumps(list_drafts(ws), indent=2))
        return
    if a.recovery:
        try:
            update_recovery(ws, a.recovery[0], a.recovery[1])
        except ValueError as exc:
            ap.error(str(exc))
        print("RECOVERY: " + " ".join(a.recovery))
        apply_clicks(ws, prefs, device)
        return
    if a.apply:
        out = apply_clicks(ws, prefs, device)
        print("APPLIED: " + json.dumps(out))
        return
    if a.decide:
        rc = decide(ws, prefs, a.decide[0], a.decide[1])
        if rc == 0:
            manager = hitl_manager(ws)
            req = requirement_for_draft(manager, a.decide[0])
            if req is not None:
                manager.resolve(req.id)  # the card follows the hand-made decision
            held = next((r for r in manager.active() if r.runtime == HITL_RUNTIME and r.guard == f"{a.decide[0]}:held"), None)
            if held is not None:
                manager.resolve(held.id)
            clear_filed(ws, a.decide[0]) if DRAFT_ID_RE.match(a.decide[0]) else None
        if rc:
            sys.exit(rc)
        return

    if not a.title.strip():
        print("ERROR: --title is required (a short one-line summary).")
        sys.exit(1)
    if a.auto or a.ask:
        if not prefs["autoReport"]:
            print("SKIPPED: automatic bug reports are disabled (Settings → Bug reports).")
            sys.exit(3)
        ok, reason = check_auto_gate(ws, a.title)
        if not ok:
            print(f"SKIPPED: {reason}.")
            sys.exit(3)

    if a.auto:
        incident = hold_report(ws, {"kind": a.kind, "severity": a.severity,
            "title": a.title.strip(), "body": a.body.strip() or a.title.strip(),
            "auto": True, "no_logs": bool(a.no_logs), "ask": bool(a.ask)})
        print(f"HELD: incident {incident}; awaiting existing recovery or one hour without recovery. "
              f"Record its outcome with --recovery {incident} started|succeeded|failed.")
        return

    if a.ask or (a.auto and prefs["askFirst"]):
        draft = {"kind": a.kind, "severity": a.severity, "title": a.title.strip(),
                 "body": a.body.strip() or a.title.strip(), "auto": bool(a.auto), "no_logs": bool(a.no_logs)}
        draft_id = write_draft(ws, draft)
        # The ask is the throttled event: a card is the more intrusive channel, so it
        # counts toward the dedupe window and the daily cap whether or not it is later filed.
        record_auto_report(ws, draft["title"])
        try:
            req_id = register_ask(ws, draft_id, draft["title"], device)
        except Exception as e:  # noqa: BLE001
            print(f"PARKED: draft {draft_id} kept, card not registered yet ({e}); --apply retries it.")
            sys.exit(3)
        print(f"ASKED: draft {draft_id} parked as {req_id}; the bridge delivers the card. After the owner answers, run --apply.")
        return

    auth = read_cloud_auth(ws)
    base, token = auth
    refusal = None if token else cloud_auth.refusal_message(auth)
    if refusal:
        print(f"ACCOUNT_REFUSED: {refusal}")
        sys.exit(2)
    if not token:
        print(f"NOT_SIGNED_IN: not signed in to Sutando Cloud (probed {base or resolve_cloud_origin()}) — ask the user to sign in (Settings → Sutando Cloud), then retry.")
        sys.exit(2)

    ctx: dict = {"source": "core-agent", "platform": platform.platform(), "python": platform.python_version()}
    ctx["versions"] = build_versions()
    if a.auto:
        ctx["auto"] = True
    if not a.no_logs and prefs["sendLogs"]:
        excerpt, names = logs_excerpt(ws)
        if excerpt:
            ctx["last_logs_excerpt"] = excerpt
            ctx["log_files"] = names
        else:
            # sendLogs is opt-in, so reaching here means logs were asked for:
            # say why they are absent rather than shipping silence.
            ctx["logs_omitted"] = why_no_logs(ws)
    elif not prefs["sendLogs"]:
        # Without this the payload carries NEITHER key and triage cannot tell a
        # standing opt-out from logs that were wanted and missing. Carries no data.
        ctx["logs_opted_out"] = True

    payload = {
        "kind": a.kind,
        "severity": a.severity,
        "title": a.title.strip(),
        # Always a string — the /api/feedback schema types `body` as string and
        # rejects null (400 invalid_payload). Mirror the desktop form, which
        # sends the trimmed body (possibly ""). Fall back to the title so an
        # empty-body report still carries context.
        "body": body_with_versions(a.body.strip() or a.title.strip(), ctx["versions"]),
        "context": ctx,
    }
    receipt: dict = {}
    try:
        status = post_feedback(f"{base.rstrip('/')}/api/feedback", payload, token, receipt=receipt)
        if a.auto:
            record_auto_report(ws, a.title)
        print(f"OK: filed {a.kind} report ({status}).{reference_note(receipt)}")
    except urllib.error.HTTPError as e:
        print(f"ERROR: feedback API {e.code}: {e.read().decode(errors='replace')[:300]}")
        sys.exit(1)
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {e}")
        sys.exit(1)


def main() -> None:
    with locked_file(resolve_workspace() / "state" / "feedback-reports.lock", create_mode=0o600):
        _main()


if __name__ == "__main__":
    main()
