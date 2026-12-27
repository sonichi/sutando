#!/usr/bin/env python3
"""
Sutando agent API — simple HTTP endpoint for agent-to-agent communication.

Receives tasks from other agents or services, writes them to tasks/
for processing by the cron loop.

Endpoints:
  POST /task              — submit a task (JSON: {from, task, priority?, callback_url?})
  GET  /result/<id>       — poll for task result
  GET  /tasks/history     — authenticated archive-backed task history
  POST /tasks/workstreams/infer — authenticated manual workstream-classifier trigger
  GET  /status            — current health + capabilities
  GET  /health            — per-agent health snapshot (?agent=all|core|workers|<id>&view=summary|full)
  GET  /ping              — alive check
  POST /twilio/voice      — inbound call webhook (Twilio)
  POST /twilio/sms        — inbound SMS webhook (Twilio)
  POST /twilio/transcription — voicemail transcription callback (Twilio)

Usage:
  python3 src/agent-api.py              # start on port 7843
  curl -X POST http://localhost:7843/task -d '{"from":"agent-2","task":"research X"}'
  curl http://localhost:7843/result/task-123456   # poll for result

Agent-to-agent:
  POST /task with callback_url → Sutando POSTs result to that URL when done
  Or poll GET /result/<task_id> until status="completed"

Twilio setup:
  Set webhook URL in Twilio console to https://<your-tunnel>/twilio/voice (calls)
  and https://<your-tunnel>/twilio/sms (messages).

  The tunnel must also forward /twilio/transcription: handle_twilio_voice sets it
  as the voicemail transcribeCallback, so an allowlist without it records messages
  whose transcripts never arrive. Forward ONLY those three. A whole-port tunnel
  publishes every endpoint above, and a proxy that connects from localhost defeats the
  AGENT_API_BIND=127.0.0.1 default that is otherwise the only thing in front of
  POST /task -- check_auth() returns True unconditionally when SUTANDO_API_TOKEN
  is unset, which is the default.

Security: Set SUTANDO_API_TOKEN in .env for token auth (Authorization: Bearer <token>).
Without it POST /task is unauthenticated and the bind is the sole protection, so
set the token BEFORE exposing this port by any route.
For remote access: use ngrok or SSH tunnel.
"""

import http.server
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Optional
from pathlib import Path
from urllib.parse import parse_qs, urlparse, unquote


def _safe_id(raw: str) -> str:
    """Sanitize an ID to prevent path traversal. Only allow alphanumeric, dash, underscore, dot."""
    return re.sub(r'[^a-zA-Z0-9_\-.]', '', raw)


def validate_twilio_signature(handler, body: str) -> bool:
    """Validate X-Twilio-Signature against TWILIO_AUTH_TOKEN.
    Fails closed — returns False when the token is not configured so that
    unauthenticated requests cannot create tasks via the /twilio/* endpoints.
    TWILIO_AUTH_TOKEN must be set in .env for these endpoints to accept webhooks."""
    auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "")
    if not auth_token:
        return False
    import hmac
    import hashlib
    import base64
    from urllib.parse import parse_qs

    signature = handler.headers.get("X-Twilio-Signature", "")
    if not signature:
        return False

    # Prefer static base URL to prevent Host header injection bypass.
    # TWILIO_WEBHOOK_URL is the public ngrok/funnel URL Twilio sends webhooks to.
    base_url = config_get("TWILIO_WEBHOOK_URL", "")
    if base_url:
        url = base_url.rstrip("/") + handler.path
    else:
        host = handler.headers.get("Host", "localhost")
        scheme = handler.headers.get("X-Forwarded-Proto", "https")
        url = f"{scheme}://{host}{handler.path}"

    params = parse_qs(body, keep_blank_values=True)
    param_string = url
    for key, values in sorted(params.items()):
        param_string += key + values[0]

    mac = hmac.new(auth_token.encode(), param_string.encode(), hashlib.sha1)
    expected = base64.b64encode(mac.digest()).decode()
    from secret_compare import secret_equal
    return secret_equal(signature, expected)


# Two separate concerns (per qingyun review on PR #775):
# - REPO_DIR  = source tree (this file's parent.parent) — for reading source
#               files like src/health-check.py, running `git -C` against the
#               checkout, loading .env, etc. Stays anchored to the checkout.
# - WORKSPACE_DIR = runtime state (resolve_workspace()) — for tasks/, results/,
#               core-status.json, the pending-questions outbox, contextual-chips.json,
#               etc. Honors SUTANDO_WORKSPACE when set so watcher + bridges
#               stay aligned with these writes.
REPO_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(Path(__file__).parent))
from git_binary import git_argv  # noqa: E402
from workspace_default import resolve_workspace, status_read_path  # noqa: E402
import connections as _connections  # noqa: E402
import local_api_gate  # noqa: E402
from sutando_config import config_get  # noqa: E402
from sutando_platform import probe_pids  # noqa: E402
import local_task_protocol  # noqa: E402
import task_workstreams  # noqa: E402
import tmux_probe  # noqa: E402
import health_snapshot  # noqa: E402
from task_archive import task_id_from_filename  # noqa: E402

WORKSPACE_DIR = resolve_workspace()
TASK_DIR = WORKSPACE_DIR / "tasks"
TASK_WORKSTREAM_GROUPING_SKILL = REPO_DIR / "skills" / "task-workstream-grouping" / "SKILL.md"
# Overridable so a live-path witness can run against an isolated instance
# instead of restarting the owner's service; mirrors AGENT_API_BIND below.
_PORT_ENV = os.environ.get("AGENT_API_PORT")
if _PORT_ENV is not None and not _PORT_ENV.isdigit():
    # Refusing rather than defaulting: 7843 is the live service, so a typo'd
    # witness port must not silently collide with it.
    raise ValueError(f"AGENT_API_PORT={_PORT_ENV!r} is not a port number")
PORT = int(_PORT_ENV) if _PORT_ENV is not None else 7843
# Host names (beyond loopback and IP literals) this API may be reached by, e.g. a LAN name;
# any other Host is refused as DNS rebinding. The web client's port gets same-host CORS reads.
ALLOWED_HOSTS = config_get("AGENT_API_ALLOWED_HOSTS", "")


def _port_setting(key: str, default: int) -> int:
    try:
        return int(config_get(key, str(default)) or default)
    except ValueError:
        return default


WEB_CLIENT_PORT = _port_setting("CLIENT_PORT", 8080)

# Personal-asset path resolver — see src/util_paths.py. Imported here so the
# /avatar and /stand-identity endpoints prefer the per-machine private dir
# over the public workspace.
from util_paths import personal_path  # noqa: E402
import local_record  # noqa: E402
import pending_questions_reader  # noqa: E402
import pending_questions_triage as pq_triage  # noqa: E402
import skill_roots  # noqa: E402
from task_body_guard import confine_user_content  # noqa: E402
from task_body_guard import header_safe_value  # noqa: E402
from signal_room_tasks import (SIGNAL_ROOM_TIER, SIGNAL_TASK_PREFIX, SignalRoomBusy,
                               submit_signal_room_task, submission_status)  # noqa: E402


def _emit_task_processed(content: str) -> None:
    """Anonymous, opt-out product telemetry for tasks this API creates —
    relay-voice (POST /delegation/tasks), local web/API chat (the ``api``
    surface), and the Twilio voice/SMS/voicemail surfaces. Mirrors the discord/slack/
    telegram bridges, which emit at their own accept points; those surfaces are
    counted, these weren't. Source is read from the task body's own ``source:``
    header. Fire-and-forget: never blocks or breaks task creation; no-op when
    telemetry is opted out / unconfigured. Never carries task content or ids.
    """
    try:  # pragma: no cover — fire-and-forget glue; logic tested in tests/telemetry.test.py
        from telemetry import task_processed  # sibling module (src/ on sys.path)

        m = re.search(r"^source:\s*(\S+)", content, re.MULTILINE)
        task_processed(m.group(1) if m else "unknown")
    except Exception:  # pragma: no cover — telemetry must never break the API
        pass


# Simple token auth — set SUTANDO_API_TOKEN in .env for remote access security
API_TOKEN = os.environ.get("SUTANDO_API_TOKEN", "")

# Connections over HTTP: the web client's transport to src/connections.py (docs/connections.md).
# Every route, GET included, needs the local API bearer; the gate is local_api_gate's.
CONNECTIONS_PREFIX = "/api/v1/connections"
CONNECTIONS_BODY_CAP = 16384


# /media/ files that need no bearer: embeddable media in the shared folders. Everything else needs it.
# No SVG here: it can carry script.
MEDIA_OPEN_DIRS = frozenset({"results", "data", "notes"})
MEDIA_OPEN_TYPES = {
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif',
    '.webp': 'image/webp', '.avif': 'image/avif',
    '.mp4': 'video/mp4', '.webm': 'video/webm', '.mov': 'video/quicktime',
    '.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.m4a': 'audio/mp4', '.ogg': 'audio/ogg',
}


def connections_bearer() -> str:
    return local_api_gate.local_api_token(WORKSPACE_DIR, API_TOKEN)


def install_bearer() -> str:
    """The per-install secret, minted once, also when SUTANDO_API_TOKEN is set: the desktop app sends this one."""
    return local_api_gate.local_api_token(WORKSPACE_DIR)


def pool_room_bindings(repo: Path, workspace: Path):
    """The worker pool's room bindings when that skill is installed, else None."""
    return _connections.room_bindings_from_script(
        Path(repo) / "skills" / "worker-pool" / "scripts" / "pool_roster.py", workspace)


def connections_http(method: str, path: str, body: dict, query: Optional[dict] = None, *,
                     workspace: Optional[Path] = None, repo: Optional[Path] = None,
                     logs_dir: Optional[Path] = None, vault=None, fetch=None, spawn=None,
                     kill=None, getaddrinfo=None, whoami=None) -> "tuple[int, Optional[dict]]":
    """(status, payload) for one request under CONNECTIONS_PREFIX; payload None = empty body.
    The HTTP shape of the connections domain: GET lists, GET known-servers offers the registry,
    POST previews or (confirm) creates and starts the bridge, DELETE removes, POST <instance>/primary moves the primary,
    POST <instance>/promote moves it while the old primary runs (`{"park": true}` also parks the old one),
    POST <instance>/park parks a secondary, POST park-legacy parks every row but the primary (the cutover),
    POST <instance>/unpark brings a parked row back, POST <instance>/disconnect stops and disables,
    POST <instance>/reconnect relaunches,
    POST <instance>/token replaces the secret with a new code for the same connection,
    POST move moves a connection to its successor server with its existing secret (`try_reuse_move`);
    <instance> `legacy` names the legacy row. Dispatch only; every rule lives in src/connections.py."""
    ws = Path(workspace) if workspace is not None else WORKSPACE_DIR
    repo = Path(repo) if repo is not None else REPO_DIR
    logs_dir = Path(logs_dir) if logs_dir is not None else ws / "logs"
    query = query or {}
    parts = [x for x in path[len(CONNECTIONS_PREFIX):].split("/") if x]
    # The legacy row's instance is "", which no path segment can carry.
    if parts[:1] == [_connections.LEGACY_PATH_SEGMENT]:
        parts[0] = ""
    try:
        if method == "GET" and not parts:
            rows = _connections.list_connections(ws, vault=vault)
            return 200, {"connections": [_connections.status_for(r, ws) for r in rows],
                         "capabilities": list(_connections.CAPABILITIES),
                         "no_primary": _connections.no_primary(ws)}
        # A fixed name, matched before any <instance> route so it is never read as a slug.
        if parts == ["known-servers"]:
            if method != "GET":
                return 405, {"error": "method not allowed"}
            return 200, {"servers": _connections.known_servers(ws)}
        if parts == ["move"]:
            if method != "POST":
                return 405, {"error": "method not allowed"}
            instance, dry_run = body.get("instance"), body.get("dry_run", False)
            if instance is not None and not isinstance(instance, str):
                return 400, {"error": "instance must be a string"}
            if not isinstance(dry_run, bool):
                return 400, {"error": "dry_run must be a boolean"}
            instance = "" if instance == _connections.LEGACY_PATH_SEGMENT else instance
            out = _connections.try_reuse_move(instance, repo=repo, logs_dir=logs_dir, workspace=ws, vault=vault,
                                              fetch=fetch, whoami=whoami, getaddrinfo=getaddrinfo, spawn=spawn,
                                              kill=kill, added_by="ui", dry_run=dry_run,
                                              room_bindings=pool_room_bindings(repo, ws))
            return 200, out
        if parts == ["park-legacy"]:
            if method != "POST":
                return 405, {"error": "method not allowed"}
            return 200, _connections.park_legacy(workspace=ws, kill=kill)
        if method == "POST" and not parts:
            token = body.get("token")
            if not isinstance(token, str) or not token.strip():
                return 400, {"error": "missing required field: token"}
            confirm = body.get("confirm", False)
            if not isinstance(confirm, bool):
                return 400, {"error": "confirm must be a boolean"}
            preview = _connections.preview_connection(token, fetch=fetch, getaddrinfo=getaddrinfo)
            if not confirm:
                return 200, {"preview": preview}
            expected = body.get("expected_server")
            if not isinstance(expected, str) or not expected.strip():
                return 400, {"error": "confirm needs expected_server (the server the preview showed)"}
            skip_backlog = body.get("skip_backlog", False)
            if not isinstance(skip_backlog, bool):
                return 400, {"error": "skip_backlog must be a boolean"}
            try:
                row, created = _connections.add_connection(
                    token, added_by=str(body.get("added_by", "ui")), expected_server=expected,
                    instance=body.get("instance"), preview=preview, workspace=ws, vault=vault, kill=kill,
                    skip_backlog=skip_backlog)
            except _connections.ConnectionMismatch as e:
                return 409, {"error": "mismatch", "server_from_token": e.derived, "expected_server": e.claimed}
            launch = _connections.start_added(row, repo=repo, logs_dir=logs_dir, workspace=ws,
                                              vault=vault, spawn=spawn)
            return (201 if created else 200), {"created": created, "launch": launch,
                                               "connection": _connections.status_for(row, ws)}
        if len(parts) == 1 and method == "DELETE":
            force = str((query.get("force") or [""])[0]).lower() in ("1", "true", "yes")
            try:
                _connections.remove_connection(parts[0], force=force, workspace=ws, vault=vault, kill=kill)
            except _connections.Refusal as e:
                return 409, {"error": e.CODE}
            except _connections.PrimaryProtected:
                return 409, {"error": "primary"}
            return 204, None
        if len(parts) == 2 and method == "POST" and parts[1] == "primary":
            row = _connections.set_primary(parts[0], workspace=ws)
            return 200, {"connection": _connections.status_for(row, ws)}
        if len(parts) == 2 and method == "POST" and parts[1] == "promote":
            park = body.get("park", False)
            if not isinstance(park, bool):
                return 400, {"error": "park must be a boolean"}
            row = _connections.promote(parts[0], repo=repo, logs_dir=logs_dir, workspace=ws, vault=vault,
                                       spawn=spawn, kill=kill, park=park)
            return 200, {"connection": _connections.status_for(row, ws), "previous": row["previous"],
                         "kept": row["kept"], "stopped_pid": row["stopped_pid"], "launch": row["launch"],
                         "changed": row["changed"], "relaunch_needed": row["relaunch_needed"]}
        if len(parts) == 2 and method == "POST" and parts[1] == "park":
            row = _connections.park(parts[0], workspace=ws, kill=kill)
            return 200, {"connection": _connections.status_for(row, ws), "stopped_pid": row["stopped_pid"]}
        if len(parts) == 2 and method == "POST" and parts[1] == "unpark":
            row = _connections.unpark(parts[0], repo=repo, logs_dir=logs_dir, workspace=ws, vault=vault, spawn=spawn)
            return 200, {"connection": _connections.status_for(row, ws), "launch": row["launch"]}
        if len(parts) == 2 and method == "POST" and parts[1] == "disconnect":
            row = _connections.disconnect(parts[0], workspace=ws, kill=kill)
            return 200, {"connection": _connections.status_for(row, ws)}
        if len(parts) == 2 and method == "POST" and parts[1] == "reconnect":
            record = _connections.reconnect(parts[0], repo=repo, logs_dir=logs_dir, workspace=ws,
                                            vault=vault, spawn=spawn, kill=kill, fetch=fetch,
                                            getaddrinfo=getaddrinfo)
            return 202, {"launch": record}
        if len(parts) == 2 and method == "POST" and parts[1] == "token":
            token = body.get("token")
            if not isinstance(token, str) or not token.strip():
                return 400, {"error": "missing required field: token"}
            row = _connections.update_token(parts[0], token, repo=repo, logs_dir=logs_dir, workspace=ws,
                                            vault=vault, spawn=spawn, kill=kill, fetch=fetch,
                                            getaddrinfo=getaddrinfo)
            return 200, {"connection": _connections.status_for(row, ws)}
        return 404, {"error": "not found"}
    except _connections.Refusal as e:
        # One rule for every state refusal: 409 with the module's own code.
        return 409, {"error": e.CODE}
    except _connections.VaultUnavailable:
        return 503, {"error": "vault_unavailable"}
    except _connections.InvalidToken as e:
        return 400, {"error": "invalid_gateway" if "invalid_gateway" in str(e) else str(e)}
    except _connections.UnknownConnection as e:
        return 404, {"error": str(e)}
    except _connections.SchemaError as e:
        return 500, {"error": str(e)}
    except _connections.ConnectionsError as e:
        return 400, {"error": str(e)}

RESULT_DIR = WORKSPACE_DIR / "results"
TASK_DIR.mkdir(parents=True, exist_ok=True)
RESULT_DIR.mkdir(parents=True, exist_ok=True)

# In-memory task history (survives file cleanup, lost on restart)
# {task_id: {status, text, time, result}}
task_history = {}

# Voice state: "connected" or "disconnected". Toggled via /voice/toggle.
# Web client polls /voice/state and connects/disconnects accordingly.
# The lock serializes /voice/toggle's read-modify-write against concurrent
# /voice/toggle and /voice/set requests — under a threaded server two
# simultaneous toggles can otherwise interleave and land on the wrong state
# (issue #1922). Bare reads of the string stay lock-free.
voice_desired_state = "disconnected"
voice_state_lock = threading.Lock()


def _task_display_fields(content: str) -> tuple[str, str]:
    """Extract the user-visible task text and source from a task file."""
    task_line = ""
    source_line = ""
    for line in content.splitlines():
        if not source_line and line.startswith("source:"):
            source_line = line[7:].strip()
        elif not task_line and line.startswith("task:"):
            task_line = line[5:].strip()
        if task_line and source_line:
            break
    return task_line, source_line


def _task_display_fields_for_id(task_id: str) -> tuple[str, str]:
    task_file = local_task_protocol.find_archived_task(TASK_DIR, task_id)
    if task_file is None:
        return "", ""
    try:
        return _task_display_fields(task_file.read_text())
    except OSError:
        return "", ""


def _remember_done_result_file(result_file: Path) -> None:
    task_id = result_file.stem
    result_content = result_file.read_text().strip()
    task_line, source_line = _task_display_fields_for_id(task_id)
    display_text = task_line or (result_content.split('\n')[0][:80] if result_content else task_id)

    if task_id not in task_history:
        task_history[task_id] = {
            "status": "done",
            "text": display_text,
            "time": result_file.stat().st_mtime,
            "result": result_content,
            "source": source_line,
        }
    else:
        entry = task_history[task_id]
        if entry.get("status") != "done":
            entry["status"] = "done"
            entry["result"] = result_content
        # Repair a fallback entry once the real task text becomes readable.
        # A "done" row created before the task was archived carries the
        # fallback summary (result's first line); backfill the true `task:`
        # text/source on a later poll instead of caching the fallback until
        # restart (#2034 review, qingyun-wu).
        if task_line and entry.get("text") != task_line:
            entry["text"] = task_line
        if source_line and not entry.get("source"):
            entry["source"] = source_line


def get_status() -> dict:
    try:
        # Use sys.executable — under launchd, bare `python3` resolves to
        # /usr/bin/python3 (3.9) which can't parse health-check.py's 3.10+
        # union syntax. Same regression source as dashboard.get_health().
        result = subprocess.run(
            [sys.executable, str(REPO_DIR / "src/health-check.py"), "--json"],
            capture_output=True, text=True, timeout=15,
        )
        health = json.loads(result.stdout.strip())
    except Exception:
        health = {"error": "health check unavailable"}

    return {
        "agent": "sutando",
        "version": "0.1.0",
        "status": "running",
        "health": health,
        "capabilities": [
            "research", "email", "calendar", "reminders", "screen-capture",
            "browser-automation", "notes", "file-management", "code",
            "image-generation", "translation", "contacts",
        ],
        "endpoints": {
            "task": "POST /task",
            "status": "GET /status",
            "ping": "GET /ping",
        },
    }


def _read_or_none(path) -> "str | None":
    """Stripped file text, or None when it is absent — one call, no exists()
    race between the check and the read."""
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return None


def _newest_first(paths) -> list:
    """Paths sorted newest-first, skipping any that vanish during the scan.

    A claim renames a task file, so any glob entry can be gone before its stat.
    """
    pairs = []
    for p in paths:
        try:
            pairs.append((p.stat().st_mtime, p))
        except OSError:
            continue
    pairs.sort(key=lambda t: t[0], reverse=True)
    return [p for _, p in pairs]


def _task_homes() -> "list[tuple[Path, Path, str]]":
    """(tasks dir, results dir, worker): the shared folders, then each own-folder pool worker's."""
    from connections import own_worker_homes
    return [(TASK_DIR, RESULT_DIR, "")] + [(h["tasks"], h["results"], h["worker"])
                                           for h in own_worker_homes(WORKSPACE_DIR)]


def _same_dir(a: Path, b: Path) -> bool:
    return os.path.realpath(a) == os.path.realpath(b)


def _active_task_rows() -> list[dict]:
    """Reconcile task/result files into the ten most recent history rows; an own-folder pool worker's
    task row carries its `worker`."""
    homes = {}
    for tasks_dir, results_dir, worker in _task_homes():
        homes.update({path: (results_dir, worker) for path in tasks_dir.glob("*.txt")})
    # Classifier tasks are machinery, not user work, so they stay out of the
    # history the UI shows.
    for task_file in _newest_first(
        path
        for path in homes
        if not path.stem.startswith(
            (
                task_workstreams.CLASSIFIER_TASK_PREFIX,
                task_workstreams.LEGACY_CLASSIFIER_TASK_PREFIX,
            )
        )
    )[:10]:
        results_dir, worker = homes[task_file]
        # A CLAIMED task is task-{id}.claimed-core-N.txt, but every writer puts
        # the reply at results/{id}.txt — so key AND look up by the canonical id.
        task_id = task_id_from_filename(task_file.name)
        if task_id is None:
            continue
        try:
            content = task_file.read_text()
            task_mtime = task_file.stat().st_mtime
        except FileNotFoundError:
            # Claimed and renamed between the glob and here; the row reappears
            # under the claimed name on the next poll.
            continue
        # First `source:` and `task:` regardless of field order; body
        # lookalikes must not override the real headers.
        task_line, source_line = _task_display_fields(content)
        result_file = results_dir / f"{task_id}.txt"
        existing = task_history.get(task_id, {})
        # Priority: live file, then in-memory history, then archive. The
        # archive lookup is what survives a restart, when history is empty.
        archived_file = None
        for month_dir in (results_dir / "archive").glob("*/"):
            candidate = month_dir / f"{task_id}.txt"
            if candidate.exists():
                archived_file = candidate
                break
        if archived_file is None:
            import task_lookup
            archived_file = task_lookup.find_other_archived_result(WORKSPACE_DIR, task_id)
        result_text = _read_or_none(result_file)
        if result_text is not None:
            status = "done"
        elif existing.get("status") == "done" or existing.get("result"):
            status = "done"
            result_text = existing.get("result", "")
        elif archived_file is not None and (_archived := _read_or_none(archived_file)) is not None:
            status = "done"
            result_text = _archived
        else:
            status = "working"
            result_text = ""
        task_history[task_id] = {
            "status": status,
            "text": task_line or existing.get("text", task_id),
            "time": task_mtime,
            "result": result_text,
            "source": source_line or existing.get("source", ""),
        }
        if worker:
            task_history[task_id]["worker"] = worker

    # Results may outlive their task files after bridge cleanup; a live result counts only in its task's home.
    from connections import task_home
    for _tasks_dir, results_dir, _worker in _task_homes():
        for result_file in _newest_first(results_dir.glob("task-*.txt"))[:10]:
            if _same_dir(task_home(result_file.stem, WORKSPACE_DIR)["results"], results_dir):
                _remember_done_result_file(result_file)

    # Reconcile stale rows after the disk scans above.
    import time as _time

    stale_ids = []
    for task_id, task_data in list(task_history.items()):
        if task_data.get("status") != "working":
            continue
        task_file, result_file = TASK_DIR / f"{task_id}.txt", RESULT_DIR / f"{task_id}.txt"
        if task_data.get("worker"):
            from connections import task_home
            home = task_home(task_id, WORKSPACE_DIR)
            task_file, result_file = home["tasks"] / f"{task_id}.txt", home["results"] / f"{task_id}.txt"
        if result_file.exists():
            task_data["status"] = "done"
            task_data["result"] = result_file.read_text().strip()
        elif not task_file.exists() and _time.time() - task_data.get("time", 0) > 300:
            stale_ids.append(task_id)
    for task_id in stale_ids:
        del task_history[task_id]

    recent = sorted(
        task_history.items(), key=lambda item: item[1].get("time", 0), reverse=True
    )[:10]
    rows = [{"id": task_id, **task_data} for task_id, task_data in recent]
    # Join inferred workstream metadata onto the rows; the classifier filter
    # above is the other half of the same feature.
    return task_workstreams.enrich_task_rows(WORKSPACE_DIR, rows)


# How many referenced PRs one queue render will probe, and how long a verdict is
# reused. Bounded so triaging a long queue cannot turn into an unbounded gh fan-out.
PQ_REF_PROBE_LIMIT = 12
PQ_REF_PROBE_TTL = 120
PQ_REF_PROBE_TIMEOUT = 5

_pq_ref_cache: dict = {}
_pq_ref_cache_lock = threading.Lock()


def _dismissed_questions_path() -> Path:
    return Path(personal_path("dismissed-questions.json", WORKSPACE_DIR))


def _probe_ref_states(refs: list) -> dict:
    """Live state of the PRs a question references, as `(repo, number)` pairs.

    Failure is silent on purpose: an unreachable gh must leave the queue exactly as
    it was, never mark a question resolved and never drop it.
    """
    states: dict = {}
    now = time.time()
    stale: list = []
    with _pq_ref_cache_lock:
        for ref in refs:
            hit = _pq_ref_cache.get(ref)
            if hit and now - hit[0] < PQ_REF_PROBE_TTL:
                if hit[1]:
                    states[ref] = hit[1]
            else:
                stale.append(ref)
    for ref in stale[:PQ_REF_PROBE_LIMIT]:
        state = None
        try:
            probe = subprocess.run(
                ["gh", "pr", "view", str(ref[1]), "--repo", ref[0], "--json", "state"],
                capture_output=True, text=True, timeout=PQ_REF_PROBE_TIMEOUT,
            )
            if probe.returncode == 0:
                state = (json.loads(probe.stdout) or {}).get("state") or None
        except Exception:
            state = None
        with _pq_ref_cache_lock:
            _pq_ref_cache[ref] = (time.time(), state)
        if state:
            states[ref] = state
    return states


def _question_row(item: dict) -> dict:
    """One reader item as the triage queue's row shape."""
    asked_at = item.get("asked_at")
    asked_dt = datetime.fromtimestamp(asked_at, tz=timezone.utc) if asked_at else None
    return {
        "id": item["ask_id"],
        "text": item["title"],
        "detail": item.get("snippet") or item["title"],
        "asked": asked_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if asked_dt else None,
        "age_days": max(0, (datetime.now(timezone.utc) - asked_dt).days) if asked_dt else None,
        "in_room": item.get("in_room", True),
    }


def _pending_store():
    """The store adapter this edge injects: the one an installed skill declares, across the roots."""
    return skill_roots.declared(pending_questions_reader.DECLARATION, WORKSPACE_DIR)


def _pending_gather() -> dict:
    """The reader's gather; `unavailable` is carried to the payload so a client never
    renders an unreachable room as an empty queue."""
    return pending_questions_reader.gather(WORKSPACE_DIR, _pending_store())


def _pending_gather_polled() -> dict:
    """`_pending_gather` for a route clients poll every few seconds: the reader's reused gather."""
    return pending_questions_reader.gather_recent(WORKSPACE_DIR, _pending_store())


def _questions_unavailable(g: dict) -> Optional[str]:
    return (g["reason"] or "room unreachable") if g["unavailable"] else None


def _pending_question_rows(recheck: bool = False, gathered: Optional[dict] = None) -> list[dict]:
    """Open questions, dismissed ones removed, ordered for the triage queue.

    `recheck` probes the referenced PRs first, so a question whose blocker has since
    merged is labelled at the moment it is shown rather than carried for weeks.
    """
    g = _pending_gather() if gathered is None else gathered
    rows = [_question_row(item) for item in g["waiting"]]
    rows = pq_triage.without_dismissed(
        rows, pq_triage.load_dismissed(_dismissed_questions_path())
    )
    ref_states = {}
    if recheck:
        wanted: list = []
        for row in rows:
            refs = pq_triage.extract_refs(row.get("text"), row.get("detail"))
            # Only references that carry their own repo are looked up; a bare number
            # in this multi-repo file would resolve against the wrong repository.
            for ref in pq_triage.probeable(refs):
                if ref not in wanted:
                    wanted.append(ref)
        ref_states = _probe_ref_states(wanted)
    pq_triage.apply_recheck(rows, ref_states)
    return pq_triage.rank(rows)


def _questions_queue_payload() -> dict:
    """Triage queue, re-checked live at the moment it is asked for."""
    g = _pending_gather()
    return {"questions": _pending_question_rows(recheck=True, gathered=g), "questions_unavailable": _questions_unavailable(g)}


def _file_answer_task(qid: str, answer: str) -> tuple:
    """(task path, None) once the owner's answer is published whole under tasks/, else (None, why).
    The name is unique per call (local_record.new_name) and the file is created exclusively, so
    two answers to one question in the same millisecond are two files, never one overwritten."""
    safe_qid = re.sub(r'[^a-zA-Z0-9_\-.]', '', qid)
    if not safe_qid:
        return None, "the id has no file-safe characters"
    # realpath + startswith: the CodeQL-recognised path-injection
    # sanitizer pair (Path::PathNormalization + SafeAccessCheck).
    task_dir_real = os.path.realpath(WORKSPACE_DIR / "tasks")
    body = f"User answered {safe_qid}: {confine_user_content(answer)}"
    for _ in range(8):
        try:
            name = local_record.new_name("answer-" + safe_qid)
        except ValueError as e:
            return None, str(e)
        task_file_str = os.path.realpath(os.path.join(task_dir_real, f"{name}.txt"))
        if not task_file_str.startswith(task_dir_real + os.sep):
            return None, "the id does not name a file under tasks/"
        try:
            local_record.create_text_whole(Path(task_file_str), body)
        except FileExistsError:
            continue  # another answer took this name a moment ago; its file is left as it is
        except OSError as e:
            return None, str(e)
        return task_file_str, None
    return None, "no free task name after 8 tries"


def answer_question(qid: str, answer: str) -> tuple:
    """(status, body) for POST /answer. The answer task is published whole BEFORE the close is
    asked for: a close with no durable answer loses the owner's word; the reverse is at worst
    a question answered twice. A failed publish leaves the question open."""
    if not qid or not answer:
        return 400, {"error": "id and answer required"}
    g = _pending_gather()
    if not g["unavailable"] and qid not in {w["ask_id"] for w in g["waiting"]}:
        return 404, {"error": f"question {qid} is not waiting (answered, dismissed or unknown)"}
    task_path, err = _file_answer_task(qid, answer)
    if err:
        return 500, {"error": f"answer not kept ({err}); the question stays open", "id": qid, "recorded": False}
    closed, why = pending_questions_reader.resolve(WORKSPACE_DIR, qid, "Answered", _pending_store())
    if not closed:
        return 503, {"error": f"answer kept as a task; the question could not be closed: {why}",
                     "id": qid, "recorded": True, "task": task_path}
    return 200, {"ok": True, "id": qid, "answer": answer, "task": task_path}


def dismiss_question(qid: str) -> tuple:
    """Dismiss `qid` permanently. Returns an (status, body) pair for the route."""
    if not qid:
        return 400, {"error": "id required"}
    pq_triage.dismiss(_dismissed_questions_path(), qid)
    return 200, {"ok": True, "id": qid}


def _active_tasks_payload(watcher_ok: Optional[bool], core_ok: bool) -> dict:
    """Build the stable response payload for GET /tasks/active."""
    g = _pending_gather_polled()
    return {
        "tasks": _active_task_rows(),
        "watcher": watcher_ok,
        "claude": core_ok,
        "questions": _pending_question_rows(gathered=g),
        "questions_unavailable": _questions_unavailable(g),
    }


def _safe_path(base_dir: Path, filename: str) -> Path:
    """Resolve a path safely under base_dir. Returns None if path escapes.

    Uses the two-stage CodeQL-recognized path-injection defense:
    1. Whitelist the basename to `[a-zA-Z0-9_.-]+` (reject empty).
    2. `os.path.realpath` to normalize (Path::PathNormalization).
    3. `.startswith(base + sep)` prefix check (Path::SafeAccessCheck).
    `os.path.realpath` and `str.startswith` are the CodeQL-modeled pair —
    `Path.resolve` and `Path.is_relative_to` are NOT recognized, which is
    why the earlier in-helper markers didn't close py/path-injection.
    """
    safe_name = re.sub(r'[^a-zA-Z0-9_\-.]', '', filename)
    if not safe_name:
        return None
    base_real = os.path.realpath(base_dir)
    resolved = os.path.realpath(os.path.join(base_real, f"{safe_name}.txt"))
    if not resolved.startswith(base_real + os.sep):
        return None
    return Path(resolved)


# ── TaskDelegationService relay endpoints (#1947) — route bodies ─────────────
# Module-level (status, payload) functions rather than inline handler code:
# unit-testable from the main thread (the coverage gate's tracer misses
# handler-thread execution), and the HTTP layer stays a thin dispatch.

def delegation_list_results():
    try:
        files = sorted(f.name for f in RESULT_DIR.iterdir()
                       if f.is_file() and f.name.endswith(".txt"))
        return 200, {"files": files}
    except OSError:
        return 500, {"error": "results dir unreadable"}


def delegation_read_result(name: str):
    # _safe_path appends ".txt" itself — hand it the stem.
    stem = name[:-4] if name.endswith(".txt") else name
    # Defense-in-depth: apply the same id-shape gate as the submit side so
    # both paths enforce the same invariant (#1959). _safe_path handles
    # traversal, but valid_task_id additionally rejects unsupported charsets.
    if not local_task_protocol.valid_task_id(stem):
        return 400, {"error": "invalid result name"}
    target = _safe_path(RESULT_DIR, stem)
    if target is None or not os.path.isfile(target):
        return 404, {"error": "no such result"}
    return 200, {"body": Path(target).read_text(errors="replace")}


def delegation_submit_task(data: dict):
    tid = str(data.get("id", ""))
    content = data.get("content", "")
    if not local_task_protocol.valid_task_id(tid) or not content:
        return 400, {"error": "invalid task id or empty content"}
    # Identity coherence (Codex P1 on #1956): the filename id and the body's
    # embedded `id:` header must agree, or downstream identity splits —
    # result polling, dedupe, archive, and history all key off one or the
    # other. The relay backend only submits task-last bodies, so the safe
    # parser reads the header unambiguously.
    embedded = local_task_protocol.parse_task_headers(content).get("id")
    if embedded != tid:
        return 400, {"error": f"body id header ({embedded!r}) does not match request id"}
    TASK_DIR.mkdir(parents=True, exist_ok=True)
    # Keep the containment check in this function so CodeQL can follow the
    # tainted HTTP value through normalization to the filesystem sink.  The
    # task-id regex alone prevents lexical traversal, but not an existing
    # `<task-id>.txt` symlink that points outside TASK_DIR.
    task_dir_real = os.path.realpath(TASK_DIR)
    task_file_str = os.path.realpath(
        os.path.join(task_dir_real, f"{tid}.txt")
    )
    if not task_file_str.startswith(task_dir_real + os.sep):
        return 400, {"error": "task path escapes task directory"}
    # Do not reopen the validated pathname: a local process could swap in a
    # symlink between the realpath check above and write_text().  Write a
    # private temporary entry through an already-open directory descriptor,
    # then atomically replace the final directory entry.  os.replace replaces
    # a raced symlink itself instead of following it to an outside target.
    task_name = f"{tid}.txt"
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    task_dir_fd = os.open(task_dir_real, dir_flags)
    temp_name = f".{task_name}.{secrets.token_hex(8)}.tmp"
    try:
        try:
            existing = os.stat(task_name, dir_fd=task_dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and stat.S_ISLNK(existing.st_mode):
            return 400, {"error": "task path escapes task directory"}

        open_flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                      | getattr(os, "O_NOFOLLOW", 0)
                      | getattr(os, "O_CLOEXEC", 0))
        temp_fd = os.open(temp_name, open_flags, 0o600, dir_fd=task_dir_fd)
        try:
            with os.fdopen(temp_fd, "w", encoding="utf-8") as handle:
                handle.write(content)
        except Exception:
            try:
                os.close(temp_fd)
            except OSError:
                pass
            raise
        os.replace(temp_name, task_name,
                   src_dir_fd=task_dir_fd, dst_dir_fd=task_dir_fd)
        temp_name = ""
    finally:
        if temp_name:
            try:
                os.unlink(temp_name, dir_fd=task_dir_fd)
            except FileNotFoundError:
                pass
        os.close(task_dir_fd)
    _emit_task_processed(content)
    return 200, {"ok": True, "task_id": tid}


def delegation_archive_result(data: dict):
    name = str(data.get("name", ""))
    tid = str(data.get("task_id", ""))
    stem = name[:-4] if name.endswith(".txt") else name
    # Identity coherence (Codex P1 on #1956): a relay client may only archive
    # ITS OWN result — the source name must be exactly <task_id>.txt. Without
    # this, any safe name could be filed under any valid id, hijacking other
    # consumers' results into a foreign archive slot.
    if not local_task_protocol.valid_task_id(tid) or stem != tid:
        return 400, {"error": "invalid name/task id, or name does not match task id"}
    # Inline the CodeQL-modeled normalization + prefix guard at both the
    # source and destination sinks.  `_safe_path` enforces the same policy,
    # but CodeQL does not propagate that sanitizer through the helper return.
    result_dir_real = os.path.realpath(RESULT_DIR)
    src_str = os.path.realpath(
        os.path.join(result_dir_real, f"{stem}.txt")
    )
    if not src_str.startswith(result_dir_real + os.sep):
        return 400, {"error": "result path escapes result directory"}
    src = Path(src_str)
    if not os.path.exists(src):
        return 200, {"ok": True, "note": "already gone"}
    # Same destination scheme as task-bridge's archiveFile():
    # results/archive/YYYY-MM/<taskId>.txt. No-clobber: an occupied slot gets
    # the epoch-suffixed name the bridges already use for re-archived results
    # (task-<id>-<epoch>.txt) instead of silently overwriting history.
    dest_dir = local_task_protocol.archive_month_dir(
        RESULT_DIR, datetime.now().isoformat())
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_dir_real = os.path.realpath(dest_dir)
    dest_str = os.path.realpath(
        os.path.join(dest_dir_real, f"{tid}.txt")
    )
    if not dest_str.startswith(dest_dir_real + os.sep):
        return 400, {"error": "archive path escapes archive directory"}
    dest = Path(dest_str)
    if dest.exists():
        dest_str = os.path.realpath(os.path.join(
            dest_dir_real, f"{tid}-{int(datetime.now().timestamp())}.txt"
        ))
        if not dest_str.startswith(dest_dir_real + os.sep):
            return 400, {"error": "archive path escapes archive directory"}
        dest = Path(dest_str)
    os.replace(src, dest)
    return 200, {"ok": True}


def _guard_result_by_tier(task_id: str, body: str) -> str:
    """Apply the egress secret-scan for a NON-OWNER task's result.

    The deleted Signal Room worker guarded its own output before publishing. Now that
    results come back through the ordinary result path, the boundary has to live here
    or untrusted-content work would return raw text to the room. Fail-closed: if the
    tier cannot be resolved or the scanner errors, the body is withheld rather than
    passed through.
    """
    try:
        from policy.egress.result import guard_result_for_tier, request_words, resolve_access_tier
        from local_task_protocol import find_archived_task
        task_file = _safe_path(TASK_DIR, task_id)
        if not (task_file and task_file.exists()):
            task_file = find_archived_task(TASK_DIR, task_id)
        if task_file is None:
            # No metadata. A Signal Room id is team by construction, so guard it;
            # anything else predates this lane and stays readable.
            if not str(task_id).startswith(SIGNAL_TASK_PREFIX):
                return body
            tier = SIGNAL_ROOM_TIER
        else:
            tier = resolve_access_tier(task_file)
        if tier == "owner":
            return body
        safe, _reason = guard_result_for_tier(body, tier, REPO_DIR, asked=request_words(TASK_DIR, task_id))
        return safe
    except Exception:
        return "[result withheld: could not verify it is free of secrets]"


def get_task_result(task_id: str):
    """Check if a task result exists."""
    result_file = _safe_path(RESULT_DIR, task_id)
    if result_file and result_file.exists():
        return {"task_id": _safe_id(task_id), "status": "completed",
                "result": _guard_result_by_tier(task_id, result_file.read_text())}
    # Check archive — task-bridge archives results within seconds of delivery,
    # so direct /result polls often arrive after the file has been moved.
    # Delegated: the archive move above mints `<id>-<epoch>.txt` on collision, a
    # layout a month-only scan cannot find. find_archived_result covers all three.
    safe_id = _safe_id(task_id)
    if safe_id:
        archived = local_task_protocol.find_archived_result(RESULT_DIR, task_id)
        if archived is not None:
            # Guarded like the live branch: archival is where room polls usually
            # land, so skipping it here would bypass the boundary in the common case.
            return {"task_id": safe_id, "status": "completed",
                    "result": _guard_result_by_tier(task_id, archived.read_text())}
    task_file = _safe_path(TASK_DIR, task_id)
    if task_file and task_file.exists():
        return {"task_id": _safe_id(task_id), "status": "pending"}
    return None


# Store webhook callbacks for tasks
_webhooks: dict[str, str] = {}


def _is_safe_callback_url(url: str) -> tuple[bool, str]:
    """Validate a callback URL to prevent SSRF attacks.

    Returns (is_safe, reason).

    Rejects:
    - Non-HTTPS schemes (http, file, gopher, etc.)
    - Private / reserved IPs (127.0.0.0/8, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16)
    - Cloud metadata endpoints (169.254.169.254)
    - Link-local addresses (169.254.0.0/16, fe80::/10)
    - Hostnames that resolve to private IPs

    Residual TOCTOU: getaddrinfo resolves at validation time; urlopen resolves
    again at request time. An attacker with a malicious DNS server and very low
    TTL could rebind between the two calls. In practice this window is narrow
    (microseconds + OS DNS cache) and callback URLs are owner-curated, making
    the attack impractical. IP pinning was considered but rejected because most
    TLS certs use hostname SANs — pinning to IP causes SSLCertVerificationError.
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return False, "invalid URL"

    if parsed.scheme != "https":
        return False, "not HTTPS"
    if not parsed.hostname:
        return False, "no hostname"
    hostname_lower = parsed.hostname.lower()
    if hostname_lower in ("localhost", "localhost.localdomain"):
        return False, "localhost"
    try:
        addrinfos = socket.getaddrinfo(hostname_lower, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except socket.gaierror:
        return False, "DNS resolution failed"
    private_ranges = [
        ipaddress.ip_network(b) for b in (
            "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
            "169.254.0.0/16", "0.0.0.0/8", "100.64.0.0/10", "198.18.0.0/15",
            "224.0.0.0/4", "240.0.0.0/4",
            "::1/128", "fc00::/7", "fe80::/10", "ff00::/8",
        )
    ]
    for family, _type, _proto, _canon, sockaddr in addrinfos:
        try:
            addr = ipaddress.ip_address(sockaddr[0])
            for net in private_ranges:
                if addr in net:
                    return False, f"private IP: {addr}"
            # IPv4-mapped IPv6 bypass guard. ipaddress's cross-family `in`
            # check returns False (an IPv6Address is never in an IPv4Network),
            # so a hostname that resolves to e.g. `::ffff:127.0.0.1` would
            # otherwise pass the loop above. Project the mapped IPv4 onto
            # the IPv4 private-range checks to close the bypass. Same
            # applies to IPv4-compatible IPv6 (`::a.b.c.d`), exposed via
            # `IPv6Address.ipv4_mapped` for the v4-mapped form;
            # `sixtofour` / `teredo` are public-routable tunneling and
            # don't need this projection.
            if isinstance(addr, ipaddress.IPv6Address):
                v4 = addr.ipv4_mapped
                if v4 is not None:
                    for net in private_ranges:
                        if isinstance(net, ipaddress.IPv4Network) and v4 in net:
                            return False, f"private IP (via IPv4-mapped IPv6 {addr}): {v4}"
        except ValueError:
            return False, f"invalid address: {sockaddr[0]}"
    return True, "ok"


def fire_webhook(task_id: str, result: str) -> None:
    """POST result to registered webhook URL."""
    url = _webhooks.pop(task_id, None)
    if not url:
        return
    safe, reason = _is_safe_callback_url(url)
    if not safe:
        print(f"[webhook] BLOCKED: callback URL failed SSRF check: {url} ({reason})")
        return
    try:
        import urllib.request
        data = json.dumps({"task_id": task_id, "status": "completed", "result": result}).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass  # Best-effort delivery


class Handler(http.server.BaseHTTPRequestHandler):
    # Drop connections that go silent (e.g. a client that opens TCP and never
    # sends a request line). Without this, readline() in handle_one_request
    # blocks forever holding a server thread. Same guard as dashboard (#1709).
    timeout = 30

    def log_message(self, format, *args):
        pass

    def _bound_port(self) -> "int | None":
        try:
            return int(self.server.server_address[1])
        except (AttributeError, TypeError, ValueError, IndexError):
            return None

    def send_cors(self) -> None:
        """Grant cross-origin reads to loopback pages, and to this host's own API and web-client
        ports, never `*` (local_api_gate.cors_origin)."""
        ports = {p for p in (self._bound_port(), PORT, WEB_CLIENT_PORT) if p}
        origin = local_api_gate.cors_origin(self.headers.get("Origin"), self.headers.get("Host", ""), ports)
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")

    def send_json(self, status: int, data: dict):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_cors()
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def send_private_json(self, status: int, data: dict):
        """JSON for owner-history routes: no cross-origin read permission."""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def check_private_history_auth(self) -> bool:
        """Fail closed for browsers and non-loopback clients without a token."""
        status, why = local_api_gate.private_history_request_allowed(
            self.client_address[0], self.headers.get("Origin"), self.headers.get("Authorization", ""),
            configured_token=API_TOKEN)
        if status != 200:
            self.send_private_json(status, {"error": why})
            return False
        return True

    def do_OPTIONS(self):
        if not self.host_allowed():
            return
        if urlparse(self.path).path.startswith(CONNECTIONS_PREFIX):
            # No wildcard grant here: a loopback page may preflight, nothing else gets a header.
            self.send_response(204)
            origin = self.headers.get("Origin", "")
            if origin and local_api_gate.loopback_origin(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.end_headers()
            return
        self.send_response(200)
        self.send_cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def _send_connections(self, status: int, payload: "dict | None") -> None:
        """JSON (or an empty body); the cross-origin grant echoes a loopback Origin only, never a
        wildcard, on refusals too: without it a webview reads a 401 as a network failure and can
        never drop a stale bearer. A non-loopback Origin gets no grant at any status."""
        self.send_response(status)
        origin = self.headers.get("Origin", "")
        if origin and local_api_gate.loopback_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", "no-store")
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.end_headers()
        if payload is not None:
            self.wfile.write(json.dumps(payload).encode())

    def _connections_route(self, method: str) -> None:
        """Consume the body, then the shared gate (loopback Host on this port, loopback or
        absent Origin, the local API bearer, always), then dispatch."""
        parsed = urlparse(self.path)
        body: dict = {}
        if method != "GET":
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
            except (TypeError, ValueError):
                self._send_connections(400, {"error": "invalid Content-Length"})
                return
            if length < 0 or length > CONNECTIONS_BODY_CAP:
                self._send_connections(413, {"error": "request too large"})
                return
            raw = self.rfile.read(length) if length else b""
            if raw.strip():
                try:
                    body = json.loads(raw)
                except ValueError:
                    self._send_connections(400, {"error": "invalid JSON"})
                    return
                if not isinstance(body, dict):
                    self._send_connections(400, {"error": "body must be a JSON object"})
                    return
        try:
            bound_port = int(self.server.server_address[1])
        except (AttributeError, TypeError, ValueError, IndexError):
            bound_port = None
        status, why = local_api_gate.bearer_request_allowed(
            self.headers.get("Origin"), self.headers.get("Host", ""), self.headers.get("Authorization", ""),
            expected_token=connections_bearer(), bound_port=bound_port)
        if why:
            self._send_connections(status, {"error": why})
            return
        from urllib.parse import parse_qs
        status, payload = connections_http(method, parsed.path, body, parse_qs(parsed.query))
        self._send_connections(status, payload)

    def host_allowed(self) -> bool:
        """Refuse a DNS-rebinding request: its Host is the attacker's name, which a loopback name,
        an IP literal or AGENT_API_ALLOWED_HOSTS never is. Twilio webhooks arrive through a tunnel
        under its name and carry their own signature; a valid bearer cannot come from a rebinding
        page either."""
        if urlparse(self.path).path.startswith("/twilio/"):
            return True
        if local_api_gate.rebinding_safe_host(self.headers.get("Host", ""), ALLOWED_HOSTS):
            return True
        auth = self.headers.get("Authorization", "")
        if (API_TOKEN and local_api_gate.bearer_matches(auth, API_TOKEN)) \
                or local_api_gate.bearer_matches(auth, connections_bearer()):
            return True
        try:  # read a small body first, so the refusal reaches the caller instead of a reset
            length = int(self.headers.get("Content-Length", 0) or 0)
            if 0 < length <= 65536:
                self.rfile.read(length)
        except (TypeError, ValueError, OSError):
            pass
        self.send_json(403, {"error": "host not allowed"})
        return False

    def do_DELETE(self):
        if not self.host_allowed():
            return
        if urlparse(self.path).path.startswith(CONNECTIONS_PREFIX):
            self._connections_route("DELETE")
            return
        self.send_json(404, {"error": "not found"})

    def do_GET(self):
        if not self.host_allowed():
            return
        path = urlparse(self.path).path
        if path == "/ping":
            self.send_json(200, {"pong": True})
        elif path.startswith(CONNECTIONS_PREFIX):
            self._connections_route("GET")
        elif path == "/core-status":
            # Read loop status file for web UI
            status_file = status_read_path("core-status.json", WORKSPACE_DIR)
            if status_file.exists():
                import json as _json
                try:
                    data = _json.loads(status_file.read_text())
                    self.send_json(200, data)
                except Exception:
                    self.send_json(200, {"status": "idle"})
            else:
                self.send_json(200, {"status": "idle"})
        elif path == "/capabilities":
            # The Signal Room contract's readiness signal: the desktop supervisor asks whether a
            # guest deep_dive can run RIGHT NOW instead of inspecting this service's internals
            if not self.check_auth():
                return
            try:
                available, reason = submission_status(TASK_DIR, WORKSPACE_DIR)
            except Exception as e:
                available, reason = False, f"capability_error: {e.__class__.__name__}"
            payload = {"guest_deep_dive": {"available": bool(available)}}
            if reason:
                payload["guest_deep_dive"]["reason"] = reason
            self.send_json(200, payload)
        elif path == "/voice/state":
            self.send_json(200, {"state": voice_desired_state})
        elif path == "/status":
            self.send_json(200, get_status())
        elif path == "/health":
            query = parse_qs(urlparse(self.path).query)
            agent = (query.get("agent") or ["all"])[0]
            view = (query.get("view") or ["summary"])[0]
            if view not in health_snapshot.VIEWS:
                self.send_private_json(400, {"error": f"view must be one of {', '.join(health_snapshot.VIEWS)}"})
                return
            # `full` carries paths and account detail, so it gets the history routes' loopback gate.
            if not (self.check_private_history_auth() if view == "full" else self.check_auth()):
                return
            self.send_private_json(200, health_snapshot.snapshot(WORKSPACE_DIR, agent=agent, view=view))
        elif path == "/tasks/history":
            if not self.check_private_history_auth():
                return
            # Reconstruct durable history from immutable live + archived task
            # records, then join inferred workstream metadata from its sidecar.
            # This GET is read-only; inference has a separate authenticated
            # POST trigger used by the same-origin dashboard proxy.
            payload = task_workstreams.task_history_payload(WORKSPACE_DIR, limit=500)
            try:
                inference = task_workstreams.classifier_status(WORKSPACE_DIR)
            except Exception:
                # Workstream inference is optional maintenance. History stays
                # useful when classifier state is temporarily unavailable.
                inference = task_workstreams.ClassifierQueueResult(
                    pending=True, enqueued=False, reason="classifier-unavailable"
                )
            payload["inference"] = {
                "pending": inference.pending,
                "enqueued": inference.enqueued,
                "reason": inference.reason,
                "snapshot_hash": inference.snapshot_hash,
            }
            self.send_private_json(200, payload)
        elif path == "/questions/queue":
            if not self.check_auth():
                return
            self.send_json(200, _questions_queue_payload())
        elif path == "/tasks/active":
            # List active tasks + system status for the web client
            watcher_pids, probe_ok = probe_pids("watch-tasks", timeout=3.0)
            watcher_ok = bool(watcher_pids) if probe_ok else None
            # Historical response key is `claude`; its meaning is now "selected
            # core CLI is alive" so existing web clients remain compatible.
            try:
                tmux_bin = tmux_probe.tmux_binary()
                claude_ok = subprocess.run(
                    [tmux_bin, "-S", os.environ.get("SUTANDO_TMUX_SOCKET", "/tmp/sutando-tmux.sock"),
                     "has-session", "-t", "=sutando-core"], capture_output=True,
                ).returncode == 0
            except OSError:
                claude_ok = False
            self.send_json(200, _active_tasks_payload(watcher_ok, claude_ok))
        elif path == "/delegation/results":
            # TaskDelegationService relay backend (#1947): list results/ for
            # the split-host watcher. Read-only but bearer-gated like the
            # write side — result bodies are owner data.
            if not API_TOKEN:
                self.send_json(403, {"error": "delegation requires SUTANDO_API_TOKEN on the core host"})
            elif not self.check_auth():
                pass
            else:
                self.send_json(*delegation_list_results())
        elif path.startswith("/delegation/results/"):
            if not API_TOKEN:
                self.send_json(403, {"error": "delegation requires SUTANDO_API_TOKEN on the core host"})
            elif not self.check_auth():
                pass
            else:
                self.send_json(*delegation_read_result(
                    unquote(path[len("/delegation/results/"):])))
        elif path.startswith("/result/"):
            # Owner data: gated like the write leg it belongs to (POST /task) —
            # token checked when configured. NOT delegation's refuse-outright.
            if not self.check_auth():
                return
            task_id = path[len("/result/"):]
            result = get_task_result(task_id)
            if result:
                self.send_json(200, result)
            else:
                self.send_json(404, {"error": "task not found"})
        elif path == "/avatar":
            avatar_file = personal_path("stand-avatar.png", workspace=WORKSPACE_DIR)
            if avatar_file.exists():
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_cors()
                self.end_headers()
                self.wfile.write(avatar_file.read_bytes())
            else:
                self.send_json(404, {"error": "no avatar"})
        elif path == "/stand-identity":
            si_file = personal_path("stand-identity.json", workspace=WORKSPACE_DIR)
            data = json.loads(si_file.read_text()) if si_file.exists() else {}
            self.send_json(200, data)
        elif path == "/activity":
            # Recent activity: git commits + processed tasks
            activity = []
            try:
                # git_argv raises GitUnavailable (an OSError) on a host with no
                # runnable git — absorbed by the `except Exception` below, which
                # already degrades this endpoint to "no commit activity". Never
                # hardcode /usr/bin/git: on a Mac without developer tools it is
                # the CLT shim and raises a modal install dialog.
                git_log = subprocess.run(
                    git_argv("-C", str(REPO_DIR), "log", "--oneline", "--since=24 hours ago", "-10"),
                    capture_output=True, text=True, timeout=5
                ).stdout.strip()
                for line in git_log.split("\n"):
                    if line.strip():
                        parts = line.split(" ", 1)
                        activity.append({"type": "commit", "hash": parts[0], "message": parts[1] if len(parts) > 1 else ""})
            except Exception:
                pass
            # Recent results
            try:
                results_dir = WORKSPACE_DIR / "results"
                result_files = sorted(results_dir.glob("task-*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)[:5]
                for f in result_files:
                    content = f.read_text()[:200]
                    activity.append({"type": "task", "id": f.stem, "preview": content.split("\n")[0]})
            except Exception:
                pass
            self.send_json(200, {"activity": activity})
        elif path == "/contextual-chips":
            chips_file = status_read_path("contextual-chips.json", WORKSPACE_DIR)
            if chips_file.exists():
                try:
                    data = json.loads(chips_file.read_text())
                    self.send_json(200, data)
                except Exception:
                    self.send_json(200, {"chips": []})
            else:
                self.send_json(200, {"chips": []})
        elif path == "/dynamic-content":
            dc_file = status_read_path("dynamic-content.json", WORKSPACE_DIR)
            if dc_file.exists():
                try:
                    data = json.loads(dc_file.read_text())
                    self.send_json(200, data)
                except Exception:
                    self.send_json(200, {})
            else:
                self.send_json(200, {})
        elif path.startswith("/media/"):
            # Serve local files for dynamic region (images, audio, video, docs)
            # Note: mimetypes import removed — replaced by SAFE_TYPES allowlist (CodeQL #19-23 mitigation)
            rel = path[len("/media/"):]
            # Sanitize: strip everything except safe filename characters (fixes CodeQL #20-21)
            safe_rel = re.sub(r'[^a-zA-Z0-9_./-]', '', rel)
            if not safe_rel or safe_rel != rel or '..' in safe_rel or safe_rel.startswith('/') or '\x00' in safe_rel:
                self.send_json(400, {"error": "invalid path"})
                return
            # Decompose + rebuild via Path(...).name per component — breaks
            # CodeQL's taint flow (Path.name is a recognized path-injection
            # sanitizer). After the regex above, each split('/') component
            # is already [a-zA-Z0-9_.-]+, so this is a functional no-op.
            safe_parts = [Path(p).name for p in safe_rel.split('/') if p]
            if not safe_parts:
                self.send_json(400, {"error": "invalid path"})
                return
            repo_resolved = WORKSPACE_DIR.resolve()  # /media/ serves from workspace (results/, data/, notes/)
            media_path = repo_resolved.joinpath(*safe_parts).resolve()
            # Only embeddable media in a shared folder (judged where the file really is) skips the
            # bearer: an <img> cannot send one. State, tasks, logs and text anywhere need it.
            parts = media_path.relative_to(repo_resolved).parts if media_path.is_relative_to(repo_resolved) else ()
            if not (parts[:1] and parts[0] in MEDIA_OPEN_DIRS and media_path.suffix.lower() in MEDIA_OPEN_TYPES):
                status, why = local_api_gate.bearer_request_allowed(
                    self.headers.get("Origin"), self.headers.get("Host", ""), self.headers.get("Authorization", ""),
                    expected_token=connections_bearer(), bound_port=self._bound_port(),
                    local_token=install_bearer(), client_ip=self.client_address[0])
                if why:
                    self.send_json(status, {"error": why})
                    return
            if not media_path.is_relative_to(repo_resolved) or not media_path.is_file():
                self.send_json(404, {"error": "not found"})
                return
            # Use a fixed allowlist of safe content types
            SAFE_TYPES = {
                **MEDIA_OPEN_TYPES,
                '.svg': 'image/svg+xml', '.pdf': 'application/pdf', '.json': 'application/json',
                '.txt': 'text/plain', '.html': 'text/html', '.css': 'text/css',
                '.js': 'application/javascript',
            }
            ext = media_path.suffix.lower()
            mime = SAFE_TYPES.get(ext, 'application/octet-stream')
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_cors()
            self.send_header("Cache-Control", "public, max-age=300" if mime.split("/")[0] in ("image", "audio", "video")
                             else "private, no-store")
            self.end_headers()
            self.wfile.write(media_path.read_bytes())
        elif path == "/logs/voice":
            # Return last 30 lines of voice-agent.log for debugging.
            # Canonical path is logs/voice-agent.log (see startup.sh:153,
            # health-check.py:288, check-pending-questions.py:24). The
            # original src/ path here predated that migration and silently
            # 404'd every /logs/voice request from web-client.ts:2183's
            # "Copy logs" button.
            log_file = WORKSPACE_DIR / "logs" / "voice-agent.log"
            if log_file.exists():
                lines = log_file.read_text().splitlines()[-30:]
                self.send_json(200, {"lines": lines})
            else:
                self.send_json(404, {"error": "voice-agent.log not found"})
        elif path == "/":
            # Serve task submission form (works from phone on same Wi-Fi)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(TASK_FORM.encode())
        else:
            self.send_json(404, {"error": "not found"})

    def check_auth(self) -> bool:
        """Check API token if configured. Returns True if authorized."""
        if not API_TOKEN:
            return True  # No token = no auth required (local use)
        if local_api_gate.bearer_matches(self.headers.get("Authorization", ""), API_TOKEN):
            return True
        self.send_json(401, {"error": "unauthorized"})
        return False

    def send_twiml(self, twiml: str):
        """Send TwiML response for Twilio webhooks."""
        self.send_response(200)
        self.send_header("Content-Type", "text/xml")
        self.end_headers()
        self.wfile.write(twiml.encode())

    def handle_twilio_voice(self, form_data: dict):
        """Handle inbound phone call from Twilio webhook."""
        caller = form_data.get("From", ["unknown"])[0]
        call_sid = form_data.get("CallSid", [""])[0]

        # Create a task from the incoming call.
        # source:/from:/call_sid: precede task: so the (Twilio-supplied) caller
        # string can't forge those fields even if it contains newlines.
        # confine_user_content() normalises any \r\n/\r and ZWSP-prefixes
        # header-key lookalike lines — belt-and-suspenders alongside field order.
        task_id = f"task-{int(datetime.now().timestamp() * 1000)}"
        safe_caller = confine_user_content(caller)
        task_content = (
            f"id: {task_id}\n"
            f"timestamp: {datetime.now().isoformat()}\n"
            f"source: twilio_voice\n"
            f"interaction_type: system_event\n"
            f"access_tier: owner\n"
            f"from: {safe_caller}\n"
            f"call_sid: {call_sid}\n"
            f"task: Incoming phone call from {safe_caller}\n"
        )
        (TASK_DIR / f"{task_id}.txt").write_text(task_content)
        _emit_task_processed(task_content)

        # TwiML: greet caller, record message
        self.send_twiml(
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Response>"
            '<Say voice="alice">Hello, you\'ve reached Sutando. '
            "Please leave a message after the tone and I will get back to you.</Say>"
            '<Record maxLength="120" transcribe="true" '
            'transcribeCallback="/twilio/transcription"/>'
            '<Say voice="alice">Thank you. Goodbye.</Say>'
            "</Response>"
        )

    def handle_twilio_sms(self, form_data: dict):
        """Handle inbound SMS from Twilio webhook."""
        sender = form_data.get("From", ["unknown"])[0]
        body = form_data.get("Body", [""])[0]

        # Create a task from the SMS. task: is last so newlines in body
        # cannot forge the source:/from: fields that precede it. Body is
        # also run through confine_user_content to defang any ===fence===
        # or header-key line (the fence check is independent of field order).
        task_id = f"task-{int(datetime.now().timestamp() * 1000)}"
        safe_sender = confine_user_content(sender)
        task_content = (
            f"id: {task_id}\n"
            f"timestamp: {datetime.now().isoformat()}\n"
            f"source: twilio_sms\n"
            f"interaction_type: message\n"
            f"access_tier: owner\n"
            f"from: {safe_sender}\n"
            f"task: SMS from {safe_sender}: {confine_user_content(body)}\n"
        )
        (TASK_DIR / f"{task_id}.txt").write_text(task_content)
        _emit_task_processed(task_content)

        # Reply with acknowledgment
        self.send_twiml(
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Response>"
            "<Message>Got it. Sutando is on it.</Message>"
            "</Response>"
        )

    def handle_twilio_transcription(self, form_data: dict):
        """Handle voicemail transcription callback from Twilio."""
        text = form_data.get("TranscriptionText", [""])[0]
        caller = form_data.get("From", ["unknown"])[0]
        if text:
            task_id = f"task-{int(datetime.now().timestamp() * 1000)}"
            safe_caller = confine_user_content(caller)
            task_content = (
                f"id: {task_id}\n"
                f"timestamp: {datetime.now().isoformat()}\n"
                f"source: twilio_voicemail\n"
                f"interaction_type: message\n"
                f"access_tier: owner\n"
                f"from: {safe_caller}\n"
                f"task: Voicemail from {safe_caller}: {confine_user_content(text)}\n"
            )
            (TASK_DIR / f"{task_id}.txt").write_text(task_content)
            _emit_task_processed(task_content)
        self.send_json(200, {"ok": True})

    def do_POST(self):
        global voice_desired_state
        if not self.host_allowed():
            return
        path = urlparse(self.path).path

        # Twilio webhook endpoints (no auth — Twilio signs requests)
        if path.startswith("/twilio/"):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode()
            if not validate_twilio_signature(self, body):
                self.send_json(403, {"error": "invalid Twilio signature"})
                return
            from urllib.parse import parse_qs
            form_data = parse_qs(body)

            if path == "/twilio/voice":
                self.handle_twilio_voice(form_data)
            elif path == "/twilio/sms":
                self.handle_twilio_sms(form_data)
            elif path == "/twilio/transcription":
                self.handle_twilio_transcription(form_data)
            else:
                self.send_json(404, {"error": "not found"})
            return

        if path.startswith(CONNECTIONS_PREFIX):
            self._connections_route("POST")
            return

        if path == "/voice/toggle":
            if not self.check_auth():
                return
            with voice_state_lock:
                voice_desired_state = "connected" if voice_desired_state == "disconnected" else "disconnected"
                new_state = voice_desired_state
            self.send_json(200, {"state": new_state})
            return

        if path == "/voice/set":
            if not self.check_auth():
                return
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                data = json.loads(body)
                with voice_state_lock:
                    voice_desired_state = data.get("state", "disconnected")
                    new_state = voice_desired_state
                self.send_json(200, {"state": new_state})
            except Exception:
                self.send_json(400, {"error": "invalid"})
            return

        if path == "/delegation/tasks":
            # TaskDelegationService relay backend (#1947): a split-host
            # voice-agent submits a FULLY-SERIALIZED task file body. The
            # writer owns header order (see local_task_protocol's shape
            # taxonomy) — this endpoint only validates the id and stores the
            # bytes, exactly like the local writeFileSync it replaces.
            # Bearer-gated: remote submission is full-capability delegation,
            # so a core with no API_TOKEN configured refuses (unlike the
            # local-dev default elsewhere in this file).
            if not API_TOKEN:
                self.send_json(403, {"error": "delegation requires SUTANDO_API_TOKEN on the core host"})
                return
            if not self.check_auth():
                return
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                self.send_json(*delegation_submit_task(json.loads(body)))
            except Exception:
                self.send_json(400, {"error": "invalid"})
            return

        if path == "/delegation/archive":
            if not API_TOKEN:
                self.send_json(403, {"error": "delegation requires SUTANDO_API_TOKEN on the core host"})
                return
            if not self.check_auth():
                return
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                self.send_json(*delegation_archive_result(json.loads(body)))
            except Exception:
                self.send_json(400, {"error": "invalid"})
            return

        if path == "/task-done":
            if not self.check_auth():
                return
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                data = json.loads(body)
                tid = data.get("taskId", "")
                result = data.get("result", "")
                # Only genuine task-* ids belong in the Task list. voice-* and
                # proactive-* files are notification channels, not tasks (#1786).
                if not tid.startswith("task-"):
                    self.send_json(200, {"ok": True})
                    return
                if tid in task_history:
                    task_history[tid]["status"] = "done"
                    task_history[tid]["result"] = result
                else:
                    task_line, source_line = _task_display_fields_for_id(tid)
                    task_history[tid] = {
                        "status": "done",
                        "text": task_line or result[:80],
                        "time": datetime.now().timestamp(),
                        "result": result,
                        "source": source_line,
                    }
                self.send_json(200, {"ok": True})
            except Exception:
                self.send_json(400, {"error": "invalid"})
            return

        if path == "/answer":
            if not self.check_auth():
                return
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                data = json.loads(body)
                self.send_json(*answer_question(str(data.get("id", "")), str(data.get("answer", ""))))
            except Exception as e:
                self.send_json(400, {"error": str(e)})
            return

        if path == "/question/dismiss":
            if not self.check_auth():
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length))
                self.send_json(*dismiss_question(str(data.get("id", "")).strip()))
            except Exception as e:
                self.send_json(400, {"error": str(e)})
            return

        if path == "/tasks/workstreams/infer":
            if not self.check_private_history_auth():
                return
            try:
                queued = task_workstreams.maybe_enqueue_classifier_task(
                    WORKSPACE_DIR, skill_file=TASK_WORKSTREAM_GROUPING_SKILL
                )
                self.send_private_json(200, {
                    "pending": queued.pending,
                    "enqueued": queued.enqueued,
                    "reason": queued.reason,
                    "snapshot_hash": queued.snapshot_hash,
                })
            except Exception:
                self.send_private_json(503, {"error": "task workstream classifier unavailable"})
            return

        # /scan-text — decoded-value guard re-run for the Signal Room daemon, which
        # publishes the text itself: markers exempt nothing, scanner outage is a 500.
        if path == "/scan-text":
            if not self.check_auth():
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                self.send_json(400, {"error": "invalid Content-Length"})
                return
            if length < 0 or length > 262144:
                self.send_json(413, {"error": "scan request too large"})
                return
            try:
                data = json.loads(self.rfile.read(length).decode() or "{}")
            except Exception:
                self.send_json(400, {"error": "invalid JSON"})
                return
            # json.loads accepts any JSON value, so `[1]` reaches .get() outside
            # the except above and raises instead of returning this 400.
            if not isinstance(data, dict):
                self.send_json(400, {"error": "body must be a JSON object"})
                return
            texts = data.get("texts")
            if (not isinstance(texts, list) or not texts or len(texts) > 64
                    or not all(isinstance(t, str) for t in texts)
                    or any(len(t) > 16384 for t in texts)):
                self.send_json(400, {"error": "texts must be 1..64 strings of <=16384 chars"})
                return
            try:
                from policy.egress.result import (SCANNER_UNAVAILABLE,
                                                  guard_result_for_tier)
                verdict = "pass"
                for t in texts:
                    _safe, reason = guard_result_for_tier(
                        t, SIGNAL_ROOM_TIER, REPO_DIR, honor_suppressions=False)
                    if reason is not None:
                        if reason.startswith(SCANNER_UNAVAILABLE):
                            self.send_json(500, {"error": "scanner unavailable"})
                            return
                        verdict = "withhold"
                        break
                self.send_json(200, {"verdict": verdict})
            except Exception:
                self.send_json(500, {"error": "scanner unavailable"})
            return

        # /guest-task — the Signal Room lane.
        if path == "/guest-task":
            if not self.check_auth():
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                self.send_json(400, {"error": "invalid Content-Length"})
                return
            # Cap BEFORE reading into memory (same guard as the owner lane): an
            # untrusted caller must not be able to exhaust memory via Content-Length.
            if length < 0 or length > 65536:
                self.send_json(413, {"error": "task request too large"})
                return
            try:
                data = json.loads(self.rfile.read(length).decode() or "{}")
            except Exception:
                self.send_json(400, {"error": "invalid JSON"})
                return
            # json.loads accepts any JSON value; a non-object would reach .get()
            # and raise outside the except above — a 500 instead of this 400.
            if not isinstance(data, dict):
                self.send_json(400, {"error": "body must be a JSON object"})
                return
            task = data.get("task", "")
            if not isinstance(task, str) or not task.strip():
                self.send_json(400, {"error": "task is required"})
                return
            # task-bridge excludes `task-signal-*` from the voice fallthrough,
            # so a room result is never narrated into the owner's call.
            try:
                task_id = submit_signal_room_task(
                    task, TASK_DIR, confine_user_content,
                    room_id=str(data.get("room_id", "")),
                    requested_by=str(data.get("requested_by", "")),
                )
            except SignalRoomBusy as exc:
                self.send_json(429, {"error": str(exc), "retry_after": 30})
                return
            self.send_json(200, {
                "ok": True,
                "task_id": task_id,
                "result_url": f"/result/{task_id}",
                "message": "Task accepted (Signal Room, team tier)",
            })
            return

        if path != "/task":
            self.send_json(404, {"error": "not found"})
            return

        if not self.check_auth():
            return

        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            self.send_json(400, {"error": "invalid Content-Length"})
            return
        # Cap BEFORE reading into memory: an untrusted guest deep_dive could
        # otherwise exhaust memory via Content-Length without taking a worker slot.
        if length < 0 or length > 65536:
            self.send_json(413, {"error": "task request too large"})
            return
        body = self.rfile.read(length)
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            # ValueError covers JSONDecodeError, invalid UTF-8 and the int-digit
            # limit; RecursionError (nesting) is outside it. All are the 400.
            self.send_json(400, {"error": "invalid JSON"})
            return
        if not isinstance(data, dict):
            self.send_json(400, {"error": "body must be a JSON object"})
            return

        from_agent = data.get("from", "unknown")
        task = data.get("task", "")
        if not isinstance(task, str):
            self.send_json(400, {"error": "task must be a string"})
            return
        priority = data.get("priority", "normal")

        # Task-file header injection guard. `from_agent` lands on a single
        # line in the task file ("from: <value>\n"). Without sanitization,
        # a `\n` in the value forges extra task-file fields downstream
        # consumers parse line-by-line — e.g. `from_agent =
        # "evil\nchannel_id: local-voice"` makes the task file look
        # voice-originated to `_isVoiceTask` (which scans every line for
        # `channel_id: local-voice`). The misclassif routes the task
        # through the voice-only fallback path with incorrect downstream
        # behavior. Strip line terminators; cap to a sane single-line
        # length.
        from_agent = header_safe_value(from_agent).strip()[:120] or "unknown"

        if not task:
            self.send_json(400, {"error": "task is required"})
            return

        # Privilege is NEVER *escalated* by the request body. The route decides the tier:
        # /guest-task always stamps guest.
        if "access_tier" in data:
            if data.get("access_tier") != "guest":
                self.send_json(400, {"error": "access_tier is not accepted on /task"})
                return
            try:
                task_id = submit_signal_room_task(
                    task, TASK_DIR, confine_user_content,
                    room_id=str(data.get("room_id", "")),
                    # Preserve the shipped clients' attribution instead of flattening
                    # every legacy poster to "signal-room".
                    requested_by=str(data.get("requested_by") or from_agent or ""),
                )
            except SignalRoomBusy as exc:
                self.send_json(429, {"error": str(exc), "retry_after": 30})
                return
            self.send_json(200, {
                "ok": True,
                "task_id": task_id,
                "result_url": f"/result/{task_id}",
                "message": "Task accepted (Signal Room, team tier)",
            })
            return

        callback_url = data.get("callback_url", "")

        # Validate callback URL before accepting
        if callback_url:
            safe, reason = _is_safe_callback_url(callback_url)
            if not safe:
                print(f"[api] BLOCKED: callback_url failed SSRF check ({reason}): {callback_url}")
                self.send_json(400, {"error": "callback_url failed validation"})
                return

        # Write to tasks/ for sutando-core to pick up
        task_id = f"task-{int(datetime.now().timestamp() * 1000)}"
        # Write to tasks/ for sutando-core to pick up. Field order matters:
        # `task:` is the LAST line so any newlines in the user-supplied
        # task body just extend the task body rather than forge new
        # task-file fields below. Pre-fix the format was
        # `id, timestamp, task, source, from` — a task body containing
        # `\nsource: voice` would land between the legitimate `source:` and
        # `from:` lines, and `_isVoiceTask` (any-line scan) would treat the
        # task as voice-originated. With `task:` last, the body's newlines
        # have no field to inject into; the file ends with the body.
        task_content = (
            f"id: {task_id}\n"
            f"timestamp: {datetime.now().isoformat()}\n"
            f"source: api\n"
            f"interaction_type: tool_initiated\n"
            f"access_tier: owner\n"
            f"from: {from_agent}\n"
            f"task: {confine_user_content(task)}\n"
        )
        (TASK_DIR / f"{task_id}.txt").write_text(task_content)
        _emit_task_processed(task_content)

        # Dashboard replies name their parent task explicitly. Give those
        # follow-ups the same workstream immediately; unrelated new tasks remain
        # ungrouped until the idle classifier can inspect them.
        parent_match = re.fullmatch(r"web-reply:(task-[a-zA-Z0-9_.-]+)", from_agent)
        if parent_match:
            task_workstreams.inherit_assignment(WORKSPACE_DIR, task_id, parent_match.group(1))

        # Register webhook callback if provided
        if callback_url:
            _webhooks[task_id] = callback_url

        self.send_json(200, {
            "ok": True,
            "task_id": task_id,
            "result_url": f"/result/{task_id}",
            "message": "Task accepted",
        })


TASK_FORM = """<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sutando</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,sans-serif;background:#0a0a12;color:#e8e8e8;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
.card{max-width:400px;width:100%;background:#12121e;border:1px solid #1e1e30;border-radius:12px;padding:28px}
.header{display:flex;align-items:center;gap:12px;margin-bottom:20px}
.avatar{width:48px;height:48px;border-radius:50%;border:2px solid #4ecca3;object-fit:cover;display:none}
h1{font-size:16px;font-weight:500;color:#fff;margin-bottom:2px}
.sub{font-size:11px;color:#555}
textarea{width:100%;background:#0a0a12;border:1px solid #1e1e30;border-radius:8px;padding:12px;color:#e8e8e8;font-size:14px;font-family:inherit;min-height:100px;resize:vertical;margin-bottom:16px}
textarea:focus{outline:none;border-color:#4ecca3}
button{width:100%;background:#1a2e24;color:#4ecca3;border:1px solid #2a4a36;border-radius:8px;padding:12px;font-size:14px;font-weight:500;cursor:pointer;font-family:inherit}
button:hover{background:#243e30}
.result{margin-top:16px;padding:12px;background:#0e1a14;border:1px solid #1a3a26;border-radius:8px;font-size:13px;color:#4ecca3;display:none}
</style></head><body>
<div class="card">
<div class="header">
<img class="avatar" id="avatar" src="/avatar">
<div><h1 id="stand-name">Sutando</h1>
<p class="sub" id="stand-sub">Send a task from any device</p></div>
</div>
<textarea id="task" placeholder="What do you need?"></textarea>
<button onclick="send()">Send Task</button>
<div class="result" id="result"></div>
</div>
<script>
fetch('/stand-identity').then(r=>r.json()).then(s=>{
  if(s.name)document.getElementById('stand-name').textContent='Sutando — '+s.name;
  if(s.avatarGenerated)document.getElementById('avatar').style.display='block';
}).catch(()=>{});
async function send(){
  const task=document.getElementById('task').value.trim();
  if(!task)return;
  const r=await fetch('/task',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({from:'mobile',task})});
  const d=await r.json();
  const el=document.getElementById('result');
  el.textContent=d.ok?'Sent: '+d.task_id:'Error: '+(d.error||'unknown');
  el.style.display='block';
  if(d.ok)document.getElementById('task').value='';
}
</script></body></html>"""


def _resolve_local_ip() -> str:
    """Best-effort LAN IP for the startup log line. An unresolvable hostname
    (e.g. a DHCP-assigned name not in DNS/hosts) must NOT crash startup —
    `socket.gethostbyname(socket.gethostname())` raises gaierror in that case.
    The value is informational only, so fall back to loopback."""
    import socket
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


if __name__ == "__main__":
    bind = config_get("AGENT_API_BIND", "127.0.0.1")
    refusal = local_api_gate.lan_bind_refusal(bind, API_TOKEN)
    if refusal:
        print(refusal, file=sys.stderr, flush=True)
        sys.exit(2)
    # ThreadingHTTPServer: the single-threaded HTTPServer wedged whenever one
    # client stalled mid-request or a handler ran a slow subprocess/urlopen —
    # every later request hung on a port that still looked open to startup.sh's
    # lsof guard, so nothing restarted it (2026-07-04 incident; same fix as
    # dashboard, #1709).
    server = http.server.ThreadingHTTPServer((bind, PORT), Handler)
    install_bearer()  # the desktop shell reads state/agent-api.token; mint it before the first client
    workstream_maintenance_stop = threading.Event()
    workstream_maintenance = threading.Thread(
        target=task_workstreams.run_classifier_maintenance,
        kwargs={
            "workspace": WORKSPACE_DIR,
            "skill_file": TASK_WORKSTREAM_GROUPING_SKILL,
            "stop_event": workstream_maintenance_stop,
        },
        name="task-workstream-maintenance",
        daemon=True,
    )
    workstream_maintenance.start()
    # Rows imported from the environment name no agent until their own token is asked.
    threading.Thread(target=_connections.run_identity_learner, args=(workstream_maintenance_stop, WORKSPACE_DIR),
                     name="connections-identity", daemon=True).start()
    local_ip = _resolve_local_ip()
    print(f"Sutando Agent API → http://{bind}:{PORT}")
    print("  POST /task  — submit a task")
    print("  GET  /status — health + capabilities")
    print("  GET  /ping   — alive check")
    if bind == "127.0.0.1":
        print("  (localhost only — for LAN access set AGENT_API_BIND=0.0.0.0 and SUTANDO_API_TOKEN)")
    # A supervised replacement of this gateway (desktop token rotation / adopted-process takeover)
    # sends SIGTERM.
    def _reap_and_exit(_signum, _frame):
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _reap_and_exit)
    except Exception:
        pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDone.")
    finally:
        workstream_maintenance_stop.set()
        workstream_maintenance.join(timeout=1)
        server.server_close()
