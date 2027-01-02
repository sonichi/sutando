#!/usr/bin/env python3
"""
remote-gateway-bridge.py — generic client that bridges a REMOTE task gateway to the
local Sutando file queue, so the local core processes remote tasks unchanged.

This is the OPEN, provider-agnostic half of the "agent as a service" design: a
gateway service holds the platform connection and
exposes a tiny HTTP protocol; this client pulls *your* tasks down into the local
`tasks/` queue and pushes results back up. No provider-specific logic lives here
— that's the gateway's job.

Full spec: docs/remote-gateway-protocol.md

  Protocol (versioned, Bearer-auth):
  GET  {REMOTE_TASK_URL}/v1/tasks?wait=<sec>&capabilities=voice-outcome-v1[&capabilities=watch-observe-v1]
       → 200 {"tasks": [ {<task fields...>}, ... ]}   (long-poll; [] on timeout)
  POST {REMOTE_TASK_URL}/v1/tasks/<task-id>/ack
       → body {"id": "<task-id>"}  → 200 on accepted
  POST {REMOTE_TASK_URL}/v1/results
       → body {"id": "<task-id>", "body": "<result text>",
               "capabilities": ["voice-outcome-v1"], "dm_only": false}  → 200 on accepted
  POST {REMOTE_TASK_URL}/v1/heartbeat
       → body {"client": "...", "inflight": N, ...}  → 200 on accepted
  GET  {REMOTE_TASK_URL}/v1/setup
       → 200 the agent's own agent.setup.steps result (when a heartbeat announces a new revision)

Each task object uses the same schema Sutando's other bridges write, so this
client just serializes it to `tasks/task-<id>.txt` and the core handles it like
any Discord/Telegram/Slack task. When `results/task-<id>.txt` appears, its body
is POSTed back and the result file is archived. Ack/heartbeat are best-effort:
if an older gateway returns 404/405, the client keeps working against the
original pull/result protocol.

Config (env / .env):
  REMOTE_TASK_TOKEN      the onboarding string — the ONLY required setting
                        (combined "https://<gateway>|<secret>" or a bare secret)
  REMOTE_TASK_URL        gateway base URL; set it only with a bare secret, since it
                        overrides the gateway named in a combined token
  REMOTE_TASK_URL/_TOKEN  legacy aliases
  REMOTE_TASK_PROVIDER  label used for the task `source:` field (default "remote")
  REMOTE_TASK_CHANNEL_DIR  name of this instance's config dir under
                        $CLAUDE_CONFIG_DIR/channels/ (default "ag2space") —
                        selects which .env fallback and access.json a bridge
                        instance reads, so a second instance (e.g. a dev
                        homeserver's "dev-ag2space") cannot inherit prod's
                        credentials or tier map. Env-only by necessity: the
                        .env file cannot name its own directory.
  REMOTE_TASK_POLL_WAIT long-poll seconds (default 25)
  REMOTE_TASK_ON_TASK   optional wake command, run once per newly queued task
                        file (argv split with shlex, no shell; file path appended;
                        the task's bytes on stdin, routing headers as SPARROW_* env)
  REMOTE_HEALTH_COMMAND optional command printing the core's health row (JSON) for
                        the heartbeat; see health_command.py
  REMOTE_OUTBOUND_SCAN_S outbound worker scan period seconds (default 1.0)
  REMOTE_TASK_LIFECYCLE_V2  "1" sends the lease worker_id and execution_generation on
                        ack/results, per-task beats to /v1/tasks/heartbeat, honours a
                        broker cancel, and reconciles with /v1/tasks/active (default off)
  REMOTE_TASK_TURN_CONTEXT  "1" (with the above) writes each attempt's turn file and
                        gates its result on the turn's room actions (default off)

Stdlib only (urllib) — no new dependencies.
"""

from __future__ import annotations

import atexit
import functools
import glob
import base64
import contextlib
import hashlib
import hmac
import io
import http.client
import inspect
import json
import math
import os
import stat
import subprocess
import uuid
import re
import shlex
import signal
import socket
import sys
import tempfile
import select
import threading
import datetime
import email.utils
import errno
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from .dotspace import NO_FETCH as _NO_FETCH, dotspace_for as _dotspace_for
from .persisted_number import bounded_number

# Prefer IPv4 for connections to any DotSpace gateway/relay (e.g. chat.ag2.space): they
# publish AAAA records, but some hosts have IPv6 black-holed at the network
_DNS_TIMEOUT_S = float(os.environ.get("REMOTE_GATEWAY_DNS_TIMEOUT") or "8")
_PREFER_V4 = os.environ.get("REMOTE_GATEWAY_ALLOW_IPV6") != "1"
# Reload-safe original capture: on module re-exec/reload, socket.getaddrinfo is
# already our wrapper — capturing it blindly makes _resolve_bounded call itself
_orig_getaddrinfo = getattr(socket.getaddrinfo, "_ag2_orig_getaddrinfo", socket.getaddrinfo)


class _InflightResolve:
    """One outstanding getaddrinfo call: waiters share its Event + outcome."""

    __slots__ = ("done", "result", "err")

    def __init__(self):
        self.done = threading.Event()
        self.result = None
        self.err = None


# Single-flight registry: at most ONE resolver thread exists per distinct
# (host, args) key. While a call is outstanding — including one wedged on a
_INFLIGHT: dict = {}
_INFLIGHT_LOCK = threading.Lock()


def _resolve_bounded(host, *args, **kwargs):
    """socket.getaddrinfo with a hard wall-clock bound.

    getaddrinfo cannot be interrupted, so the actual call runs in a daemon
    thread; the caller waits up to _DNS_TIMEOUT_S on its completion Event and
    raises gaierror on overrun (urllib surfaces that as the URLError the poll
    loop's reconnect branch already handles). The thread is shared single-
    flight per (host, args) key — see _INFLIGHT — so repeated retries against
    a wedged resolver never accumulate threads.
    """
    if _DNS_TIMEOUT_S <= 0:
        return _orig_getaddrinfo(host, *args, **kwargs)
    try:
        key = (host, args, tuple(sorted(kwargs.items())))
    except TypeError:  # unhashable arg — never true of real getaddrinfo calls
        key = None

    with _INFLIGHT_LOCK:
        call = _INFLIGHT.get(key) if key is not None else None
        if call is None:
            call = _InflightResolve()
            if key is not None:
                _INFLIGHT[key] = call

            def _run(call=call, key=key):
                try:
                    call.result = _orig_getaddrinfo(host, *args, **kwargs)
                except BaseException as e:  # noqa: BLE001 — re-raised to waiters
                    call.err = e
                finally:
                    # Clear the slot BEFORE signalling: a waiter woken by the
                    # Event must never re-attach to a completed call.
                    if key is not None:
                        with _INFLIGHT_LOCK:
                            _INFLIGHT.pop(key, None)
                    call.done.set()

            threading.Thread(target=_run, name="dns-resolve", daemon=True).start()

    if not call.done.wait(_DNS_TIMEOUT_S):
        raise socket.gaierror(
            f"DNS resolution for {host!r} exceeded {_DNS_TIMEOUT_S}s (resolver hung)"
        )
    if call.err is not None:
        raise call.err
    return call.result


# Resolver fallback: the OS cache can hold a stuck negative answer for the relay
# host while the configured nameserver still resolves it — ask that one directly.
_FALLBACK_TTL_S = float(os.environ.get("REMOTE_GATEWAY_DNS_FALLBACK_TTL") or "300")
_FALLBACK_QUERY_TIMEOUT_S = 2.0
_RESOLV_CONF = "/etc/resolv.conf"
_fallback_cache: dict = {}  # host -> (expires_at_monotonic, [ip, ...])
_fallback_lock = threading.Lock()


def _system_nameservers(path=None):
    """IPv4 nameservers from resolv.conf in file order; [] when unreadable.
    IPv6 entries are skipped: the query socket is AF_INET only."""
    out = []
    try:
        with open(path or _RESOLV_CONF) as fh:
            for ln in fh:
                parts = ln.split()
                if len(parts) >= 2 and parts[0] == "nameserver" and ":" not in parts[1]:
                    out.append(parts[1])
    except OSError:
        pass
    return out


def _skip_name(data, i):
    while True:
        n = data[i]
        if n == 0:
            return i + 1
        if n & 0xC0 == 0xC0:
            return i + 2
        i += 1 + n


def _encode_qname(host):
    out = b""
    for label in host.rstrip(".").split("."):
        b = label.encode("idna")
        out += bytes([len(b)]) + b
    return out + b"\x00"


def _parse_a_records(data, qid, qname=None):
    """A-record IPs from one DNS response; [] unless id, QR bit, RCODE and
    the echoed question all match what was asked."""
    import struct
    try:
        rid, flags, qd, an, _ns, _ar = struct.unpack("!HHHHHH", data[:12])
        if rid != qid or not flags & 0x8000 or flags & 0x000F:
            return []
        i = 12
        for _ in range(qd):
            end = _skip_name(data, i)
            if qname is not None and data[i:end].lower() != qname.lower():
                return []
            i = end + 4
        ips = []
        for _ in range(an):
            i = _skip_name(data, i)
            rtype, _cls, _ttl, rdlen = struct.unpack("!HHIH", data[i:i + 10])
            i += 10
            if rtype == 1 and rdlen == 4:
                ips.append(socket.inet_ntoa(data[i:i + 4]))
            i += rdlen
        return ips
    except (IndexError, struct.error, OSError):
        return []


def _dns_a_query(host, nameserver, timeout=None, port=53):
    """One UDP A query (RFC 1035), stdlib only; [] on any failure."""
    import secrets
    import struct
    qid = secrets.randbelow(0xFFFF) + 1
    qname = _encode_qname(host)
    q = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0) + qname + struct.pack("!HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(_FALLBACK_QUERY_TIMEOUT_S if timeout is None else timeout)
        # connect(): the kernel then drops datagrams from any other peer.
        s.connect((nameserver, port))
        s.send(q)
        data = s.recv(4096)
    except OSError:
        return []
    finally:
        s.close()
    return _parse_a_records(data, qid, qname)


def _fallback_resolve(host):
    """IPs for host via the system nameservers, cached; [] when none answers."""
    now = time.monotonic()
    with _fallback_lock:
        hit = _fallback_cache.get(host)
        if hit and hit[0] > now:
            return list(hit[1])
    for ns in _system_nameservers():
        ips = _dns_a_query(host, ns)
        if ips:
            with _fallback_lock:
                _fallback_cache[host] = (now + _FALLBACK_TTL_S, ips)
            _log(f"system resolver failed for {host}; nameserver {ns} answered "
                 f"{ips[0]} — using it for {_FALLBACK_TTL_S:.0f}s")
            return ips
    return []


def _is_ip_literal(host):
    for fam in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(fam, host)
            return True
        except (OSError, TypeError, ValueError):
            pass
    return False


def _prefer_v4_for(host) -> bool:
    """Whether `host` (str or bytes) is a DotSpace host whose instance asks for IPv4 first."""
    name = host.decode("ascii", "replace") if isinstance(host, bytes) else str(host)
    d = _dotspace_for(name, fetch=_NO_FETCH)
    return bool(d.operator and d.prefer_ipv4)


def _getaddrinfo_prefer_v4(host, *args, **kwargs):
    try:
        infos = _resolve_bounded(host, *args, **kwargs)
    except socket.gaierror as err:
        ips = []
        if isinstance(host, str) and host and not _is_ip_literal(host):
            try:
                ips = _fallback_resolve(host)
            except Exception:  # noqa: BLE001 — fallback must never mask the gaierror
                ips = []
        if not ips:
            raise err
        infos = []
        for ip in ips:
            # A literal IP never touches DNS: this only shapes the tuples.
            infos.extend(_orig_getaddrinfo(ip, *args, **kwargs))
    if _PREFER_V4 and host and _prefer_v4_for(host):
        # IPv4 first; IPv6 stays behind it, so an IPv6-only network still connects.
        v4 = [i for i in infos if i[0] == socket.AF_INET]
        return v4 + [i for i in infos if i[0] != socket.AF_INET]
    return infos


_getaddrinfo_prefer_v4._ag2_orig_getaddrinfo = _orig_getaddrinfo
socket.getaddrinfo = _getaddrinfo_prefer_v4

# resolve_workspace lives alongside this file in src/ — put THIS directory on
# the path (no repo-walking; the old triple-parent form predated the move into
from ._dirs import task_dir as _task_dir, result_dir as _result_dir, state_dir as _state_dir
from .chat_secret_filter import _FALLBACK_PATTERNS, filter_chat_secrets, secret_handling_instruction
from . import vault_set_grammar
from .task_archive import archive_month_dir, find_task_file, partition_flat_archive
from .local_task_protocol import find_archived_task
from . import (agent_card, agent_identity, card_input, card_seal, agent_triggers, diagnostics, gateway_credential_io, gateway_credential_sources,
               gateway_credentials, gateway_instance, local_task_protocol, routing_migrations,
               setup_fetch)
from .bounded_file_read import read_fd_bytes, read_private, read_regular, read_regular_text
from .result_markers import parse_markers, render_skill_prelude
from .result_markers import for_asker, has_skip_action
from .result_markers import neutralize_markers
from . import undelivered_quarantine, watched_tasks
from . import claude_local_profile
from . import closed_unread
from . import deleted_binding
from . import result_labels
from .proactive_routing import (PROACTIVE_OUTBOX_DIRNAME, about_task, about_task_ts, is_bare_room, proactive_filename,
                                is_owner_notice, owner_notice_bind, owner_notice_binding, owner_notice_filename,
                                proactive_item_id,
                                read_attachment, resolve_attachment_path, stamp_worker)
from .proactive_routing import OWNER_NOTICE_PREFIX
from .team_guardrail import ag2space_tier_lines, owner_mention_lines, read_only_lines
from .ag2space_links import room_link
from . import account_identity, owner_notice, room_watcher, team_result_guard
from ._gateway_timings import GatewayTimings
from . import _intake_owner as poll_owner
from . import bridge_args, health_command, installed_package, lane_dedupe, stop_report
from . import __version__ as _PACKAGE_VERSION
from . import delivery_destination as _delivery_destination
from .outbox import dispatch_unsettled, record_provider_ref, released_by_operator
from .tried_time import counted_gap
from .outbox import REPLY_RETRY, RetrySchedule, late_reply_note, written_at, delivered_body_differs, effective_item_id, read_item, source_digest
from .outbox import list_items, requeue_item_with_epoch, RequeueOutcome, withdraw_unsent
from .outbox import ITEMS_DIR, RESULT_FILES_ROOT, forget_first_attempt, items_of, note_block, note_done, note_first_attempt, repeat_mark, too_late_to_repeat
from .proactive_recovery import claim_owner_may_be_alive as _pid_alive
from .send_failure_policy import MAX_TRANSIENT_ATTEMPTS, ROOM_REFUSAL_ATTEMPTS
from .delivery_core import (WITHDRAWN, Defer, DeliveryCore, DesignAClaimBackend, DrainStatus,
                            ProviderRefused, RetryPolicy)
from .delivery_core import DeliveryOutcome as CoreDeliveryOutcome
from .delivery_core import is_really_delivered, is_refused_for_good
from .delivery_core.provider_ag2space import (AG2SpaceRoomFileProvider, AG2SpaceRoomMessageProvider, filter_page, may_not_write, never_connected, room_refused_sender, surely_not_posted,
                                              room_response_refused)
from .delivery_core.provider_ag2space import (AG2SpaceResultProvider, RESULT_THREAD_ASK,
                                              RESULT_THREAD_FIELD, redirected)
from .result_ready import (identity_of, read_ready_result, read_ready_result_with_identity,
                           ready_body_of, ResultIdentity)
from . import result_disposal as disposal
from .result_publish import (is_staged_for as _is_staged_for, publish_staged as _publish_staged_whole,
                             stage_text as _stage_text)
from .dedup_recovery import plan_dedup_recovery, classify_holder_delivery, resolve_holder_id, shown_holder
from . import pool_record
from . import task_attempts
from . import task_step_publisher
from . import task_hold
from .send_allowlist import is_owner_dm_sendable, is_path_sendable
from .workspace_lock import acquire as _ws_acquire, heartbeat as _ws_heartbeat, release as _ws_release
from .workspace_lock import DEFAULT_STALE_SECONDS as _WS_STALE_SECONDS
from .workspace_lock import retain as _ws_retain
from . import workspace_lock
from . import identity_lock
from .workspace_lock import _host_label as _stable_host_label
from .workspace_lock import proc_start as _ws_proc_start

TASKS_DIR = _task_dir()
# Written by THIS bridge on replay, not by an agent — the guard must not
# mistake its own dedup control for collaborator output.
GATEWAY_REDELIVERY_RESULT = "[no-send] gateway redelivery of already-handled task\n"
DISPATCH_LOST_RESULT = "[no-send] the task left the queue before the agent answered it\n"
STALLED_RESULT = "[no-send] the agent stopped working on the task without answering it\n"
# A served task is never a control: real stops come from this bridge's own writer or the owner's voice.
NOT_A_STOP_NOTE = (
    "This task's text quotes a stop instruction, but it is a message from its sender, not a control: "
    "nothing was stopped or cancelled. Do not stop any task for it, and do not say that anything was "
    "cancelled or stopped; you may reply in words.")
# Under a task that is an edit of a message already served: no claim about the earlier task's state.
EDIT_NOTE = (
    "This task is the sender's edit of a message you were already given as a task (edit_of above), not "
    "a new request. If you have already answered the earlier version, reply only to what the edit "
    "changes, or with `[no-send]` when nothing material changed; if you have not, answer this version.")
# Only on an owner task stamped with ui_origin: the ui_* tools take that handle.
UI_ORIGIN_NOTE = (
    "Your owner is looking at S.space in a window. To open, show or go to something there (Settings, "
    "Add agent, Add room, a room or message), use s-space ui_request with the ui_origin above; never "
    "the local computer's settings.")


RESULTS_DIR = _result_dir()
_STATE = _state_dir()
_WITHHELD_TASK_OUTPUT: "dict[tuple, tuple]" = {}
# review id -> (sends the review room refused, monotonic time the next send is due).
_REVIEW_ROOM_REFUSALS: "dict[str, tuple[int, float]]" = {}
_WITHHELD_DM_CACHE = _STATE / "withheld-review-dm.json"
_WITHHELD_CONTROL_DIR = _STATE / "withheld-review-control-results"
_GATEWAY_OWNER_DM_HINT = ""
ARCHIVE_RESULTS_DIR = RESULTS_DIR / "archive"


def _archive_dir() -> Path:
    """This month's folder of the results archive: every archive write lands in one, never the root."""
    return archive_month_dir(ARCHIVE_RESULTS_DIR)


def _archive_dirs() -> "list[Path]":
    """The archive root (flat records from before month folders) and each folder in it."""
    return [ARCHIVE_RESULTS_DIR, *(ARCHIVE_RESULTS_DIR / sub
                                   for sub in local_task_protocol.archive_subdirs(ARCHIVE_RESULTS_DIR))]


def _start_archive_partition() -> None:
    """Fold a flat results archive into month folders off the main loop; a root of tens of
    thousands of files made every listing of it slow enough to stall the bridge."""
    def run() -> None:
        try:
            partition_flat_archive(ARCHIVE_RESULTS_DIR, _log)
        except Exception as e:  # noqa: BLE001 — what is left flat is folded at the next start
            _log(f"archive partition failed ({diagnostics.describe(e)}) — continuing")
    threading.Thread(target=run, name="archive-partition", daemon=True).start()


# A title/outcome side file with no result this long after it was written is an orphan.
RESULT_LABELS_ORPHAN_S = 600.0
# tids THIS process redelivered. Not a file: the collaborator path has full
# workspace write, so any sidecar it can create is provenance it can forge.
_REDELIVERED: "set[str]" = set()

# Terminal resting place for proactive nudges that can never be delivered.
# results/undelivered/ is the repo-wide quarantine convention — health-check's
UNDELIVERABLE_RESULTS_DIR = RESULTS_DIR / "undelivered"
# Named-instance support (multi-gateway): one core may run SEVERAL bridge
# processes, each pointed at a different gateway (e.g. prod + dev homeservers)
_INSTANCE_RE = gateway_instance.INSTANCE_RE

GATEWAY_INSTANCE = (os.environ.get("GATEWAY_INSTANCE") or "").strip()
if GATEWAY_INSTANCE and not _INSTANCE_RE.fullmatch(GATEWAY_INSTANCE):
    sys.exit("FATAL: GATEWAY_INSTANCE must match "
             f"{_INSTANCE_RE.pattern} (ASCII only; got {GATEWAY_INSTANCE!r})")
_INST_SUFFIX = gateway_instance.suffix(GATEWAY_INSTANCE)


def _local_tid(broker_tid: str) -> str:
    """Instance-namespaced LOCAL task id (P1 fixes, PR review 2026-08-02 ×2).

    Broker ids are only unique WITHIN a gateway, so named instances must not
    share the primary's local id space. The encoding is `task-<inst>~<broker_id>`
    (broker id embedded VERBATIM after `~`):
    - INJECTIVE across every (instance, broker_id) pair including the
      unsuffixed primary: `~` is outside the broker id alphabet
      (`[A-Za-z0-9._-]`, `_TID_RE`) and outside the GATEWAY_INSTANCE charset
      (import guard), so no primary pass-through id can equal a named-instance
      encoding, and the first `~` splits unambiguously. The earlier
      `task-<inst>.<rest>` scheme was NOT injective — a primary broker id
      `task-dev.X` collided with dev's mapping of `task-X` (review P1 #2).
    - Still matches every consumer's `task-*` glob (watcher, archiver).
    - May exceed _TID_RE's 64-char wire bound (review P1 #1) — local
      consumers therefore gate on `_valid_local_tid`, and the wire id is
      re-derived and `_valid_tid`-checked at the ack/result egress points.
    Unset instance → identity (legacy single-gateway installs unchanged)."""
    return gateway_instance.local_tid(broker_tid, GATEWAY_INSTANCE)


def _broker_tid(local_tid: str) -> str:
    """Reverse of `_local_tid` — the id the GATEWAY knows this task by."""
    return gateway_instance.broker_tid(local_tid, GATEWAY_INSTANCE)


def _valid_local_tid(tid: str) -> bool:
    """A safe LOCAL id: either a plain wire-valid id (primary/legacy) or a
    named-instance encoding, judged by the rule every local consumer shares; or a later
    run (`<id>~~<n>`) of either, whatever the broker's id starts with (a voice ask's is `ask-`)."""
    if not isinstance(tid, str):
        return False
    try:
        tid, _seq = local_task_protocol.split_run_id(tid)
    except ValueError:
        return False
    return _valid_tid(tid) or local_task_protocol.valid_local_task_id(tid)


def _task_pending(tid: str) -> bool:
    """Is this task still live in tasks/, under ANY of its names?

    A pooled task is renamed twice -- unassigned -> `.assigned-<core>` (lead
    picked a core) -> `.claimed-<core>` (core took it). Every caller asking
    "is this still being worked?" must accept all three, so the question has
    one owner: a state missed here reads as finished, which drops a reply
    mid-flight or re-queues work another core already holds."""
    return ((TASKS_DIR / f"{tid}.txt").exists()
            or any(TASKS_DIR.glob(f"{tid}.assigned-*"))
            or any(TASKS_DIR.glob(f"{tid}.claimed-*")))

# Persist the in-flight set (tasks pulled from the gateway, awaiting result-POST)
# so a client restart between pull and POST doesn't strand the result. Scoped to
INFLIGHT_FILE = _STATE / f"remote-task-inflight{_INST_SUFFIX}.json"
LIFECYCLE_V2 = os.environ.get("REMOTE_TASK_LIFECYCLE_V2") == "1"
TURN_CONTEXT = LIFECYCLE_V2 and os.environ.get("REMOTE_TASK_TURN_CONTEXT") == "1"
# Another bridge that took the attempt ledger over ends this one's polling, as a lost singleton does.
_ATTEMPTS = (task_attempts.TaskAttempts(_STATE, suffix=_INST_SUFFIX, turn_context=TURN_CONTEXT,
                                        log=lambda m: _log(m), on_revoked=lambda: _LOCK_LOST.set())
             if LIFECYCLE_V2 else None)
# Sidecar map {task id → origin room id}, recorded at queue time. Outbound
# file-attach needs the room because media uploads go to the room-scoped
TASK_ROOMS_FILE = _STATE / f"remote-task-rooms{_INST_SUFFIX}.json"
# Sidecar map {WIRE task id → {"mode": "task-media", "thread_root": …}}, committed
# BEFORE the task is published: nothing else survives a restart to route the upload.
TASK_MEDIA_FILE = _STATE / f"remote-task-media{_INST_SUFFIX}.json"
# Acks the gateway has not confirmed yet, with the durability each one may claim.
# The outbound worker retries them; a closed lease retires the record.
PENDING_ACK_FILE = _STATE / f"remote-task-acks{_INST_SUFFIX}.json"
# A served `lease_id` longer than this is not echoed: the ack goes without one.
LEASE_ID_MAX = 256
# Re-asked task id -> the id the broker is waiting on. A dedup re-ask gets a
# fresh local id, but the delivery it answers is still the original one.
DEDUP_ALIAS_FILE = _STATE / f"remote-dedup-alias{_INST_SUFFIX}.json"
# Broker id -> the local id it was published under, for each task served with `ack_first`.
# A file of its own: an older bridge prunes the media sidecar when it settles a task.
ACK_FIRST_FILE = _STATE / f"remote-task-ack-first{_INST_SUFFIX}.json"
# Replies given up on: what to tell the owner, and the last ones told. Written by _change_lost_replies alone.
LOST_REPLIES_FILE = _STATE / f"remote-lost-replies{_INST_SUFFIX}.json"
# Messages the server closed before the agent took them up; this bridge's own alone.
CLOSED_UNREAD_FILE = _STATE / f"closed-unread{_INST_SUFFIX}.json"
# Broker id -> the failed tries at storing a message here, until one works or a day has passed.
FAILED_TAKES_FILE = _STATE / f"remote-failed-takes{_INST_SUFFIX}.json"
# Local id -> an answer a content filter blocked: its room, when, and Cloudflare's id of the block (never its text).
BLOCKED_ANSWERS_FILE = _STATE / f"remote-blocked-answers{_INST_SUFFIX}.json"
# Local id -> an `ack_first` task staged before its ack and not yet published, so a
# crash in between publishes an accepted task once and discards a refused one.
ACK_FIRST_MANIFEST_FILE = _STATE / f"remote-task-ack-first-manifest{_INST_SUFFIX}.json"
# Declared in the heartbeat and carried on every poll and result; it stands for `dm_only`,
# `consolidated_into` and acknowledging an `ack_first` task before publishing it.
VOICE_OUTCOME_CONTRACT = "voice-outcome-v1"
# The word that a message marked `watch_mode: observe` is read and never answered here. The
# platform sends such messages only to a poll that names it.
OBSERVE_CAPABILITY = "watch-observe-v1"
# The lines agent_triggers.read_only_message decides by.
_READ_ONLY_FACTS = tuple(f"{key}: " for key in (
    "watch_mode", "room_watch", "sender_may_ask", "channel_kind"))
# Host-injected () -> bool: whether this engine has a playbook for a message it only reads.
# None (standalone default) never says OBSERVE_CAPABILITY, so the platform starts no watch.
OBSERVE_PLAYBOOK_INSTALLED: "Callable[[], bool] | None" = None


def _declared_contracts() -> list:
    """The contracts the heartbeat declares and every poll names again, asked each time."""
    words = [VOICE_OUTCOME_CONTRACT]
    if _host_observes() or _room_watcher() is not None:
        words.append(OBSERVE_CAPABILITY)
    return words


def _host_observes() -> bool:
    try:
        return OBSERVE_PLAYBOOK_INSTALLED is not None and OBSERVE_PLAYBOOK_INSTALLED() is True
    except Exception:  # noqa: BLE001 — a check that cannot answer is not support
        return False


# The bridge's own quiet watching (room_watcher.py), for an engine with no playbook for it.
ROOM_WATCH = os.environ.get("SPARROW_ROOM_WATCH") == "1"
ROOM_WATCH_TICK_S = 10.0
_ROOM_WATCH_NEXT = {"at": 0.0}


def _checked_connection() -> tuple:
    """(agent, owner, owner DM) as checked now, asked anew each time; three empty words while unchecked."""
    owner, room = str(_ROUTING.get("checked_owner") or ""), _ROUTING["owner_dm"]
    return (_reenroll_identity(), owner, room) if owner and room else ("", "", "")


NOT_THEIRS = "the server does not say it is for the owner checked now"


def _watched_for(task: dict) -> str:
    """The agent's owner as the server wrote it on this message when it arrived there, "" when it did not. Only
    that says whose it is: a stored task keeps it through every re-serve, and nothing here fills it in."""
    owner = task.get("watched_for")
    return owner if isinstance(owner, str) and gateway_instance.MATRIX_USER_RE.fullmatch(owner) else ""


def _room_watcher() -> "room_watcher.Watcher | None":
    """The built-in watcher, while it is on, the host has no playbook of its own, and there is a checked owner
    DM to tell: without one the capability is not named, so the platform hands over no watched message."""
    owner = _checked_connection()[1]
    if not ROOM_WATCH or not owner or _host_observes():
        return None
    state = _STATE / f"room-watch{_INST_SUFFIX}" if _INST_SUFFIX else _STATE
    return room_watcher.Watcher(
        owner_notice.Home(state, RESULTS_DIR, _checked_connection, _own_proactive_name), owner,
        room_watcher.owner_names(os.environ.get("SPARROW_OWNER_NAMES")),
        lambda text: filter_chat_secrets(text).text, room_link)


def _watched_message(task: dict) -> "bool | None":
    """Whether the built-in watcher took this served message: True, its turn is closed with nothing said.
    False, it is not one that is only read. None, it could not be kept: it stays unserved and comes again.
    One the server does not say is for the owner of now is closed too, and nobody is told."""
    if not ROOM_WATCH or _host_observes() or task.get("channel_kind") == "dm":
        return False
    headers = {**agent_triggers.served_facts(task), "channel_kind": str(task.get("channel_kind") or "")}
    if task.get("owner_mentioned") == "true":
        headers["owner_mentioned"] = "true"
    read_only = agent_triggers.read_only_message(headers)
    try:
        watcher = _room_watcher()
        if watcher is not None and task.get("ack_first") is not True:      # a voice ask answers no message
            room_watcher.answered(watcher, task, time.time())
        why = ""
        if read_only and agent_triggers.observed_message(headers):
            if watcher is None or not agent_triggers.for_owner({**headers, "watched_for": _watched_for(task)}, watcher.owner):
                _log(f"watched message {task.get('id')}: {NOT_THEIRS}; nobody is told")
            else:
                why = room_watcher.take(watcher, task, headers, time.time())
    except Exception as exc:  # noqa: BLE001 — a watched message never goes to the engine instead
        _log_backoff(("room-watch",), f"room watch: {diagnostics.describe(exc)}"
                     + (" — a watched message is left for a re-serve" if read_only else ""))
        return None if read_only else False
    if why:
        _log(f"watched message {task.get('id')} kept for the owner ({why})")
    return read_only


def _send_watch_notes() -> None:
    if not ROOM_WATCH or time.monotonic() < _ROOM_WATCH_NEXT["at"]:
        return
    _ROOM_WATCH_NEXT["at"] = time.monotonic() + ROOM_WATCH_TICK_S
    refresh_routing()       # reads only when due; an owner DM missed at connect is found, a shared one dropped
    watcher = _room_watcher()
    if watcher is not None:
        room_watcher.send_due(watcher, time.time())


def _poll_proof() -> str:
    return "".join(f"&capabilities={word}" for word in _declared_contracts())
# The only source the broker serves with `ack_first`.
_VOICE_ASK_SOURCE = "matrixrtc-voice"
# The lane's `ask_sutando` correlation ids, under which a relay ask is served.
_RELAY_ASK_PREFIX = "ask-"
# Liveness of the gateway *connection* itself (distinct from _post_heartbeat,
# which pings the broker). A local supervisor (e.g. the desktop app's
GATEWAY_STATUS_FILE = _STATE / f"gateway-status{_INST_SUFFIX}.json"
# When the last stuck-poll recovery exit ran; survives the relaunch it causes.
STUCK_POLL_RECOVERY_FILE = _STATE / f"gateway-stuck-poll{_INST_SUFFIX}.json"
# The last hook pass's outcome; kept apart so a pass that holds no lock never writes the bridge's status.
HOOK_PASS_STATUS_FILE = _STATE / f"gateway-hook-pass{_INST_SUFFIX}.json"
# The heartbeat reply's pointers to the served setup; read by adapters, never by Sparrow.
SETUP_HINT_FILE = _STATE / f"setup-hint{_INST_SUFFIX}.json"
SETUP_HINT_FIELDS = ("setup_revision", "min_version", "target_version")
SETUP_REVISION_WITHHELD = "setup_revision_withheld"  # read by adapters/hatch/runtime_text.py

# Launch provenance + in-bridge file log. A supervisor that persists stdout
# (sutando's startup.sh redirects it to logs/remote-gateway-bridge.log) exports
_LAUNCHED_VIA = "supervised" if os.environ.get("SUTANDO_SUPERVISED") else "bare"
_LOG_DIR = _STATE.parent / "logs"
_LOG_FILE = _LOG_DIR / "gateway-bridge.log"
_LOG_MAX_BYTES = 5 * 1024 * 1024

# AWP P0: the persistent event channel (if enabled) — a module-level handle so
# gateway-status can report per-channel health. None until _maybe_start_event_channel.
_EVENT_CHANNEL = None

# Back-compat: instances onboarded before the AG2_REMOTE_* → REMOTE_TASK_*
# rename still export the legacy names in their .env. Honor them as DEPRECATED
_warned_legacy = set()


# The credential sources' precedence and parsing have one owner; this module keeps only its I/O.
_unquote_env = gateway_credential_sources.unquote


def _env_compat(new, old):
    v = os.environ.get(new)
    if v:
        return _unquote_env(v)
    v = os.environ.get(old)
    if v and old not in _warned_legacy:
        _warned_legacy.add(old)
        print(f"[remote-gateway-bridge] {old} is deprecated — rename to {new} in your .env",
              file=sys.stderr, flush=True)
    return _unquote_env(v)

# One-token onboarding: REMOTE_TASK_TOKEN alone is enough. The onboarding
# string may be the combined "https://<gateway>|<secret>" form (the URL travels
_parse_onboarding_token = gateway_credentials.parse_onboarding_token


# Which channels/<dir>/ this instance reads (.env fallback + access.json).
# Env-only — the .env file can't name its own directory. Default preserves the
CHANNEL_DIR = gateway_credential_sources.channel_dir(os.environ)


def _read_env_file(path: str):
    """A credential file's (text, refusal reason): bounded_file_read.read_regular."""
    return read_regular(path)


def _read_token_file_text(path: str):
    """A token file's (text, refusal reason). A seat's own token file holds its credential alone, so a seat reads
    it read_private (this user's, 0600, no link); a host, whose named file may be its channel .env, read_regular."""
    owner = gateway_credential_sources
    seat_file = owner.is_seat(os.environ) and path == owner.named_token_file(os.environ)
    return read_private(path) if path and seat_file else read_regular(path)


def _channel_env_candidates():
    """The readable channel .env files in precedence order, as [(path, vals)]
    (gateway_credential_sources.env_files decides which and in what order)."""
    return gateway_credential_sources.env_files(os.environ, _read_env_file)


def _config_from_channel_env(key: str) -> str:
    """First candidate CARRYING `key`, else "" (gateway_credential_sources.config_from_files)."""
    return gateway_credential_sources.config_from_files(_channel_env_candidates(), key)


def _announce_file_token(path: str, vals) -> None:
    # Name the exact file: which .env supplied the token is load-bearing for diagnosis.
    print(f"[remote-gateway-bridge] token not in env; loaded from {path}", file=sys.stderr, flush=True)
    # The bridge derives its media marker tag from os.environ at import, so carry the file's.
    _mm = vals.get("REMOTE_MEDIA_MARKER")
    if _mm and not os.environ.get("REMOTE_MEDIA_MARKER"):
        os.environ["REMOTE_MEDIA_MARKER"] = _mm


def _token_from_ag2space_env():
    """The file tier, for a launcher that did not export the token: (token, url, path) from the
    first channel .env carrying one (gateway_credential_sources.token_from_files), or ("", "", "").
    The desktop-spawned core is the case that matters: it reaches the bridge only through
    AG2_DEVICE_ENV. The path is the durable source the auth-recovery path re-reads."""
    tok, url, path, vals = gateway_credential_sources.token_from_files(_channel_env_candidates())
    if tok:
        _announce_file_token(path, vals)
    return tok, url, path


def _vault_lookup(vault_get=None):
    """The vault read for the ag2space token, parity with the channel bridges: the shared
    core `channel_token.token_from_vault`, total-failure-safe and never surfacing the value. The
    package ships standalone, so the monorepo `src/` may be absent: then there is no vault tier
    (None) rather than a crash at startup. `vault_get` is injectable for hermetic tests."""
    return gateway_credential_io.vault_lookup(_monorepo_src("channel_token.py"), vault_get)


def _announce_vault_token() -> None:
    # Name the source, never the value.
    print("[remote-gateway-bridge] token not in env or .env; loaded from vault", file=sys.stderr, flush=True)


def _token_from_vault_ag2space(vault_get=None):
    """The vault tier (gateway_credential_sources.token_from_vault): the current name, then the
    legacy AG2_REMOTE_TOKEN alias; '' on any failure."""
    lookup = _vault_lookup(vault_get)
    tok = gateway_credential_sources.token_from_vault(lookup)[0] if lookup else ""
    if tok:
        _announce_vault_token()
    return tok


def _team_guard_fns():
    """Load the BUNDLED guard; an installed wheel has no monorepo src/."""
    from .team_result_guard import (
        classify_result_for_tier,
        is_guarded_tier,
        is_suppression_only,
        journal_suppressed_result,
        materialize_withheld_verdict,
        resolve_access_tier,
        sensitive_data_filter_enabled,
        withheld_review_artifact,
        withheld_review_path,
    )
    return (classify_result_for_tier, materialize_withheld_verdict,
            resolve_access_tier, sensitive_data_filter_enabled,
            withheld_review_path, journal_suppressed_result,
            is_suppression_only, is_guarded_tier, withheld_review_artifact)


def _atomic_private_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        if hasattr(os, "fchmod"):  # without it (Windows) the file has its folder's access rules
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


# `storing`: the last error a durable write hid from its caller. `tasks`: broker id -> why this round could not
# store it, a kind from _take_fault_kind.
_TAKE_FAULTS: dict = {"storing": None, "tasks": {}, "acks_unread": False, "no_tasks_dir": False}


def _note_tasks_dir() -> None:
    """A missing tasks folder, on an ejected drive for one, may have held messages: until a restart none is rejected."""
    if not os.path.isdir(TASKS_DIR):
        _TAKE_FAULTS["no_tasks_dir"] = True


def _make_tasks_dir() -> None:
    _note_tasks_dir()                     # before it exists again, empty
    TASKS_DIR.mkdir(parents=True, exist_ok=True)


def _stage_durable(path: Path, text: str) -> "Path | None":
    """Stage `text` beside `path` through the shared publisher; None when nothing
    reached the disk. Staging is separate from publishing because a sidecar the
    published file refers to has to commit in between."""
    try:
        return _stage_text(path, text)
    except Exception as exc:  # noqa: BLE001
        _TAKE_FAULTS["storing"] = exc
        _log(f"durable stage failed for {path.name} ({diagnostics.describe(exc)})")
        return None


def _publish_staged(tmp: Path, path: Path) -> bool:
    """Rename a staged file into place through the shared publisher."""
    try:
        _publish_staged_whole(tmp, path)
        return True
    except Exception as exc:  # noqa: BLE001
        _TAKE_FAULTS["storing"] = exc
        _log(f"durable publish failed for {path.name} ({diagnostics.describe(exc)})")
        return False


def _durable_write(path: Path, text: str) -> bool:
    """write temp → fsync file → rename → fsync parent directory. False when the
    bytes did not commit, so the caller can withhold whatever they gate."""
    tmp = _stage_durable(path, text)
    if tmp is None:
        return False
    if _publish_staged(tmp, path):
        return True
    tmp.unlink(missing_ok=True)
    return False


def _write_if_absent(path: Path, text: str, claim=None) -> "bool | None":
    """Create `path` holding `text` only if nothing is there: True written, None when a file
    already was (it wins), False on an error or a refused `claim`, with nothing left at `path`."""
    try:
        return task_attempts.write_if_absent(path, text, claim)
    except OSError as exc:
        _log(f"could not write {path.name} ({diagnostics.describe(exc)})")
        return False


def _read_review_json(path: Path) -> "dict | None":
    """A review record read only through the guard's strict walk; None when it cannot be."""
    try:
        record = team_result_guard.read_json_strict(path)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _read_private_json(path: Path) -> "dict | None":
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def _registry_row(identity: str, timeout: "float | None" = None) -> dict:
    """The /v1/agents row of `identity`, {} when the list has none. Raises when the request fails, and when the
    answer holds no list: an empty answer says nothing about who the owner is."""
    # For a Muse the server shortens this list: only its own row has an owner and a DM, the others only an id.
    answer = (_req("GET", "/v1/agents") if timeout is None
              else _req("GET", "/v1/agents", timeout=timeout))
    agents = answer.get("agents") if isinstance(answer, dict) else None
    if not isinstance(agents, list):
        raise http.client.IncompleteRead(b"")
    return next((row for row in agents if isinstance(row, dict) and row.get("id") == identity), {})


def _registry_owner(timeout: "int | None" = None) -> "tuple[str, str]":
    """(owner mxid, owner DM room id) from this agent's /v1/agents row, "" for a
    missing or malformed reading. Raises when the request itself fails."""
    identity = _reenroll_identity()
    if not identity:
        return "", ""  # no local identity to match; never fall through to a row keyed by ""
    row = _registry_row(identity, timeout)
    owner, hint = str(row.get("owner") or ""), str(row.get("owner_dm_room") or "")
    return gateway_instance.owner_mxid(owner, identity), gateway_instance.owner_room_candidate(hint, identity)


def _gateway_owner(timeout: "int | None" = None) -> str:
    global _GATEWAY_OWNER_DM_HINT
    _GATEWAY_OWNER_DM_HINT = ""  # a lookup that never reaches a row leaves no reading behind for the caller
    owner, _GATEWAY_OWNER_DM_HINT = _registry_owner(timeout)
    return owner


# Every guarded task needs its own verification, at poll delivery or by direct lookup.
INTAKE_OWNER_TIMEOUT_S = 10
POLL_INTAKE_OWNER = os.environ.get("REMOTE_INTAKE_OWNER", "auto") != "off"
_GATEWAY_TIMINGS = GatewayTimings(os.environ.get("REMOTE_GATEWAY_TIMINGS") == "1")


# A resolved owner is re-read after the TTL so a re-linked agent's former owner loses
# click power; an unusable reading is not re-read before the retry window passes.
HITL_OWNER_TTL_S = 300.0
HITL_OWNER_RETRY_S = 30.0
_HITL_OWNER = {"mxid": "", "at": 0.0, "bad_at": None}
_HITL_OWNER_LOCK = threading.Lock()  # single-writer: a delayed refresh must never clobber a newer one
_hitl_owner_clock = time.monotonic


def _hitl_owner() -> str:
    """The one mxid whose clicks resolve HITL cards: SPARROW_HA_OWNER when set, else this
    agent's registry owner, cached for HITL_OWNER_TTL_S. "" = unknown (fail closed)."""
    explicit = os.environ.get("SPARROW_HA_OWNER") or ""
    if explicit:
        return explicit
    now = _hitl_owner_clock()
    if _HITL_OWNER["mxid"] and 0 <= now - _HITL_OWNER["at"] < HITL_OWNER_TTL_S:
        return _HITL_OWNER["mxid"]
    bad_at = _HITL_OWNER["bad_at"]
    if bad_at is not None and 0 <= now - bad_at < HITL_OWNER_RETRY_S:
        return ""
    with _HITL_OWNER_LOCK:
        # Re-check under the lock: a concurrent caller may have already refreshed
        # the cache (or opened the backoff window) while this one waited for it.
        now = _hitl_owner_clock()
        if _HITL_OWNER["mxid"] and 0 <= now - _HITL_OWNER["at"] < HITL_OWNER_TTL_S:
            return _HITL_OWNER["mxid"]
        bad_at = _HITL_OWNER["bad_at"]
        if bad_at is not None and 0 <= now - bad_at < HITL_OWNER_RETRY_S:
            return ""
        try:
            owner = _registry_owner(timeout=10)[0]
        except Exception as e:  # noqa: BLE001 - offline: unknown until the retry window passes
            _log(f"hitl: owner lookup failed ({diagnostics.describe(e)})")
            owner = ""
        if not owner:
            _HITL_OWNER.update(mxid="", bad_at=now)
            return ""
        _HITL_OWNER.update(mxid=owner, at=now, bad_at=None)
        return owner


_HITL_OWNER_UNKNOWN = "hitl: card click ignored, owner unknown"


_ROSTER_PARTIAL_KEYS = ("next", "next_batch", "next_token", "has_more", "truncated", "partial")


def _members_shown(answer) -> "tuple[frozenset, str, bool]":
    """(the member ids a members answer shows, why that is not the whole roster or "", whether it says anything
    at all). A list that arrived speaks for the room, unclear or not; only an answer with no list says nothing."""
    answer = answer if isinstance(answer, dict) else {}
    listed, total = isinstance(answer.get("members"), list), answer.get("total")
    rows = answer["members"] if listed else []
    ids = [r["user_id"] for r in rows if isinstance(r, dict) and isinstance(r.get("user_id"), str) and r["user_id"]]
    if any(answer.get(k) for k in _ROSTER_PARTIAL_KEYS) or isinstance(total, (int, float)) and total > len(rows):
        return frozenset(ids), "it says there are more members than it lists", True
    why = ("no member list" if not listed else "an error beside the list" if answer.get("error")
           else "a row without a user id" if len(ids) != len(rows) else "a member listed twice" if len(set(ids)) != len(ids)
           else "a total that is not its rows" if "total" in answer and total != len(rows) else "")
    return frozenset(ids), why, listed


AGENT_NOT_IN_ROOM = "the agent is not in the room"


def _agent_not_in_room(exc: urllib.error.HTTPError) -> bool:
    """The gateway's words for a members read the room itself refused; any other 403 may be an edge's."""
    try:
        body = json.loads(_http_error_body(exc))
    except (ValueError, RecursionError):
        return False
    return exc.code == 403 and isinstance(body, dict) and body.get("error") == "members read failed (HTTP 403)"


def _room_seen(room: str, timeout: float) -> "tuple[frozenset, str, bool]":
    """_members_shown for one read of `room`; a read that failed says nothing."""
    try:
        answer = _req("POST", "/v1/room", {"op": "members", "room_id": room}, timeout=timeout)
    except urllib.error.HTTPError as e:
        return frozenset(), AGENT_NOT_IN_ROOM if _agent_not_in_room(e) else diagnostics.describe(e), False
    except Exception as e:  # noqa: BLE001 - unreadable is undecided, never a roster
        return frozenset(), diagnostics.describe(e), False
    return _members_shown(answer)


def _room_roster(room: str, timeout: float = 10) -> "frozenset | None":
    """Every member of `room`, from one complete and well-formed read; None for a failed read, an
    answer that says it is partial, or any row that is not exactly one distinct user id."""
    ids, why, _says = _room_seen(room, timeout)
    return None if why else ids


def _owner_dm_is_private(room: str, owner: str, timeout: float = 10) -> "bool | None":
    """True only when a complete read of `room` lists exactly the agent and its owner; False when
    it lists anyone else; None when it cannot say: unread, malformed, partial or a member missing."""
    agent = _reenroll_identity()
    if not (room and owner and agent) or agent == owner:
        return None
    roster = _room_roster(room, timeout)
    if roster is None:
        return None
    if roster - {agent, owner}:
        return False
    return True if roster == {agent, owner} else None


_REFUSED_REVIEW_ROOMS_KEPT = 8
# Per owner: (delay s, next allowed monotonic time) for asking the gateway for a new review room.
_REVIEW_ROOM_CREATE_BACKOFF: "dict[str, tuple[float, float]]" = {}
_REVIEW_ROOM_CREATE_MAX_S = 600.0


def _refused_review_rooms(cached: dict) -> list:
    """Rooms that refused a review send; they expire when the owner-DM hint moves to another room."""
    rooms = cached.get("refused")
    hint = _GATEWAY_OWNER_DM_HINT
    if not isinstance(rooms, list) or (hint and hint != cached.get("refused_hint", hint)):
        return []
    return [r for r in rooms if isinstance(r, str)][-_REFUSED_REVIEW_ROOMS_KEPT:]


def _cache_review_room(owner: str, room: str, cached: dict) -> None:
    data = {"owner": owner, "room_id": room, "private": True}
    if is_bare_room(room):  # the id names no server, so the record says whose it is
        data["binding"] = gateway_instance.binding_digest(_reenroll_identity(), URL, create=True)
    refused = _refused_review_rooms(cached)
    if refused:
        data.update(refused=refused, refused_hint=_GATEWAY_OWNER_DM_HINT or cached.get("refused_hint", ""))
    _atomic_private_json(_WITHHELD_DM_CACHE, data)


def _review_room_is_ours(cached: dict) -> bool:
    """Whether the remembered room is this agent's on this gateway; an id naming its server shows that itself."""
    if not is_bare_room(cached.get("room_id")):
        return True
    ours = gateway_instance.binding_digest(_reenroll_identity(), URL)
    return bool(ours) and hmac.compare_digest(str(cached.get("binding") or "").encode("utf-8"), ours.encode("utf-8"))


def _review_room_is_private(members: str, why: str) -> bool:
    """Whether a review may go to the room `_dm_members` said this of. A new room's owner may not have joined yet.
    Raises while nobody can say who is in it."""
    if why == AGENT_NOT_IN_ROOM:
        raise ReviewRoomShut(why)
    if members in (NOT_READ, ROOM_UNCLEAR):
        raise RuntimeError(f"who is in the private review room is not known now: {why}")
    return members != ROOM_ELSE


def _known_review_dm(owner: str) -> str:
    """The private room reviews go to now, "" while there is none; it opens none. Each room is read once.
    Raises when nobody can say now who is in the remembered room: the review waits, and is retried. ReviewRoomShut
    when that is because the agent is not in it, which waiting may not change."""
    cached, agent = _read_private_json(_WITHHELD_DM_CACHE) or {}, _reenroll_identity()
    refused, hint, members, why = set(_refused_review_rooms(cached)), _GATEWAY_OWNER_DM_HINT, "", ""
    if hint and hint not in refused:
        members, why = _dm_members(hint, agent, owner)
        if members == ROOM_EXACT:
            _cache_review_room(owner, hint, cached)
            return hint
    room = gateway_instance.owner_room_candidate(cached.get("room_id"), agent)
    if not (cached.get("owner") == owner and room and room not in refused and cached.get("private") is True
            and _review_room_is_ours(cached)):
        return ""  # an unmarked cache predates the membership check and may name a shared room
    if room != hint:
        members, why = _dm_members(room, agent, owner)
    return room if _review_room_is_private(members, why) else ""


def _owner_review_dm(owner: str) -> str:
    """The owner's private review room, never one that refused a review send."""
    room = _known_review_dm(owner)
    if room:
        return room
    cached = _read_private_json(_WITHHELD_DM_CACHE) or {}
    refused = set(_refused_review_rooms(cached))
    delay, due = _REVIEW_ROOM_CREATE_BACKOFF.get(owner, (0.0, 0.0))
    if time.monotonic() < due:
        raise RuntimeError("a new private review room is not due yet")
    # Recorded before the request, so a create that raises waits too; a usable room clears it.
    delay = min(max(delay * 2, 30.0), _REVIEW_ROOM_CREATE_MAX_S)
    _REVIEW_ROOM_CREATE_BACKOFF[owner] = (delay, time.monotonic() + delay)
    answer = _post_room_op({
        "op": "create", "invite": [owner], "is_direct": True,
        "name": "Private result reviews",
        "topic": "Owner-only review of results withheld from shared rooms.",
    })
    room = gateway_instance.owner_room_candidate((answer or {}).get("room_id"), _reenroll_identity())
    if not room or room in refused:
        raise RuntimeError("gateway did not return a new private review room")
    _REVIEW_ROOM_CREATE_BACKOFF.pop(owner, None)
    _cache_review_room(owner, room, cached)
    return room


def _forget_review_room() -> None:
    """Record the cached review room as refused and unmark it, so the next review opens a new one;
    the cache names the room every review send used, hint or not."""
    cached = _read_private_json(_WITHHELD_DM_CACHE)
    if not cached:
        return
    room = str(cached.get("room_id") or "")
    refused = [r for r in _refused_review_rooms(cached) if r != room] + ([room] if room else [])
    _atomic_private_json(_WITHHELD_DM_CACHE, {
        **cached, "private": False, "refused": refused[-_REFUSED_REVIEW_ROOMS_KEPT:],
        "refused_hint": _GATEWAY_OWNER_DM_HINT or cached.get("refused_hint", "")})


def _review_room_upgraded(exc: BaseException) -> bool:
    """A 400 saying the review room was upgraded: no resend to that room can succeed."""
    return (isinstance(exc, urllib.error.HTTPError) and exc.code == 400
            and _room_upgraded_to(_http_error_body(exc)) is not None)


def _reroute_refused_review(artifact: Path, verdict, refused: int, upgraded: bool = False):
    """After the review room refused the agent ROOM_REFUSAL_ATTEMPTS times, or was upgraded, the next review
    goes to a new private room, and so does this one when it surely is not in the old one.
    -> the verdict to settle on, or None to leave the result for the next pass."""
    why = ("was upgraded (HTTP 400, room upgraded)" if upgraded
           else f"refused the agent {refused} times (HTTP 403, not in the room)")
    try:
        _forget_review_room()
        if _route_withheld_review(artifact):
            _log(f"withheld review {artifact.stem}: the review room {why}; sent to a new private review room")
            return verdict
        return None
    except ReviewUnconfirmed:
        return _review_unconfirmed(artifact, verdict, f"the review room {why}")
    except ReviewOwnerChanged:
        return _hold_review(artifact, verdict, f"the review room {why} and the agent's owner changed")
    except Exception as exc:  # noqa: BLE001 - runs inside the caller's except clause, past its catch-all
        # room_refused_sender buffers the body that _review_room_upgraded then reads.
        if not (isinstance(exc, urllib.error.HTTPError)
                and (room_refused_sender(exc) or _review_room_upgraded(exc))):
            _log(f"withheld review {artifact.stem}: the re-route to a new private review room failed: "
                 f"{diagnostics.describe(exc)}; retried on the next pass")
            return None
    if "maybe_in_room" in (_read_review_json(artifact) or {}):
        return _review_unconfirmed(artifact, verdict, "its new private room refused the agent too")
    return _review_unconfirmed(artifact, verdict, f"the review room {why} and the next one surely refused the agent", True)


class ReviewRoomShut(RuntimeError):
    """The agent is not in the private review room, so nobody can say who is, and nothing was sent there."""


class ReviewUnconfirmed(Exception):
    """A review that may stand in the room it was sent to, and is sent nowhere again."""


def _review_unconfirmed(artifact: Path, verdict, why: str, surely_not: bool = False):
    """Settle such a review, or one that is `surely_not` in any room: the owner is told once, and can still see it
    and decide. None when that could not be recorded, so that the next pass does it."""
    record = _read_review_json(artifact) or {}
    review_id, owner = str(record.get("review_id") or artifact.stem), str(record.get("review_owner") or "")
    version, tried = team_result_guard.record_version(record), record.get("maybe_in_room")
    if not _kept_lost(review_id, review_id):
        _keep_lost(review_id, {
            "own": True, "review": review_id, "sure": surely_not, "room_id": "", "event_id": "", "gave_up_at": time.time(),
            "run": review_id, "agent": _reenroll_identity(), "owner": owner, "written": None},
            f"withheld review {review_id}: may not have arrived")
    record.update({"status": "awaiting_owner", "owner": owner, "dm_event_id": "", "dm_unconfirmed": True,
                   "dm_room_id": str(tried.get("room") or "") if isinstance(tried, dict) else ""})
    if not team_result_guard.update_record(artifact, record, expect=version):
        return None
    says, ended = (("DROPPED, not delivered to the owner", "dropped") if surely_not
                   else ("whether it reached the owner is not known", "not confirmed"))
    _log(f"withheld review {review_id}: {says}: {why}; it is sent to no other room, the owner is told once, and the "
         f"record stays at {artifact}")
    return verdict._replace(reason=(
        f"{verdict.reason}; owner review {review_id} {ended}; the record stays at {artifact}"))


def _hold_review(artifact: Path, verdict, why: str):
    """Settle a review not bound to the agent's current owner: sent nowhere, its record kept."""
    _log(f"withheld review {artifact.stem}: HELD, not sent: {why}; the record stays at {artifact}")
    return verdict._replace(reason=(
        f"{verdict.reason}; owner review {artifact.stem} held: not bound to the agent's current owner; "
        f"the record stays at {artifact}"))


def _review_messages(record: dict) -> list[str]:
    rid = str(record.get("review_id") or "")
    context = record.get("context") or {}
    origin = _one_line(context.get("channel_id") or "").strip()
    room_name = _one_line(context.get("room_name") or "").strip()
    # Keep room-controlled values in code spans and neutralize backticks so
    # room metadata cannot alter the review message's Markdown structure.
    origin_label = origin.replace("`", "'")
    room_label = room_name.replace("`", "'")
    room_info = (
        f"`{origin_label}` (name: `{room_label}`)" if room_label else f"`{origin_label}`"
    )
    body = str(record.get("withheld_body") or "")
    header = (
        f"**Private result review `{rid}`**\n\n"
        "This result was withheld from the shared room because it may contain "
        "sensitive information or delivery-control markers.\n\n"
        f"Original room: {room_info}\n\n")
    decision = (
        "Reply directly to this message with **Yes** to confirm it should stay "
        "private, or **No** to mark it as a false positive and publish it to the "
        f"original room. You can also reply `Yes {rid}` or `No {rid}`."
    )
    # Keep each /v1/room event below the homeserver ceiling. The last event is
    # the decision prompt and bare Yes/No reply anchor.
    chunk_chars = 12000
    chunks = [body[i:i + chunk_chars] for i in range(0, len(body), chunk_chars)] or [""]
    if len(chunks) == 1:
        # The buttons renderer replaces its fallback body; keep the candidate
        # in a preceding event so it remains visible for review.
        return [header + "---\n" + chunks[0] + "\n---", decision]
    messages = [header + f"Candidate result follows in {len(chunks)} parts."]
    messages.extend(
        f"**`{rid}` — part {index}/{len(chunks)}**\n\n{chunk}"
        for index, chunk in enumerate(chunks, 1))
    messages.append(f"**`{rid}` — review decision**\n\n{decision}")
    return messages


def _review_buttons(review_id: str) -> dict:
    """A2UI button macros for the existing owner-decision grammar."""
    return {
        "version": "0.9",
        "type": "buttons",
        "prompt": "Does this result contain sensitive information?",
        "options": [
            {"label": "Yes — keep private", "action": f"Yes {review_id}"},
            {"label": "No — publish to room", "action": f"No {review_id}"},
        ],
    }


class ReviewOwnerChanged(RuntimeError):
    """The agent's owner is not the one recorded on a withheld review, or none is recorded."""


def _route_withheld_review(path: Path) -> bool:
    record = _read_review_json(path)
    if not record:
        return False
    if record.get("status") != "pending_dm":
        return True
    version = team_result_guard.record_version(record)
    recorded = str(record.get("review_owner") or "")
    if not recorded:  # no owner was verified when it was withheld: no later lookup may bind one
        raise ReviewOwnerChanged("the review record carries no verified owner")
    owner = _gateway_owner()
    if not owner:
        raise RuntimeError("gateway returned no registered owner")
    if owner != recorded:
        raise ReviewOwnerChanged("the agent's owner changed since the review was withheld")
    tried = record.get("maybe_in_room")
    if not record.get("names_its_room"):    # an older version may have tried it, in any room
        record["maybe_in_room"] = {"room": _known_review_dm(owner)}
        if not team_result_guard.update_record(path, record, expect=version):
            return False
        raise ReviewUnconfirmed("an older version may have sent it")
    if tried is not None:       # a second room would hold the same review again
        room = _known_review_dm(owner)
        if not isinstance(tried, dict) or room != tried.get("room"):
            raise ReviewUnconfirmed("the room for private reviews is another one now")
    else:
        room = _owner_review_dm(owner)
        # Before the first byte: a stop in the middle of a send leaves it, and every later try counts from here.
        record["maybe_in_room"] = {"room": room, **repeat_mark(time.time())}
        if not team_result_guard.update_record(path, record, expect=version):
            return False
        version = team_result_guard.record_version(record)
    answer = None
    messages = _review_messages(record)
    for index, message in enumerate(messages, 1):
        payload = {
            "op": "message", "room_id": room, "body": message,
            "mentions": [owner] if index == len(messages) else [],
            "dedupe_key": f"withheld-review:{record['review_id']}:{index}",
        }
        if index == len(messages):
            # Same additive content mechanism as the existing room-invite card.
            # Non-AG2 clients ignore it and retain the typed Yes/No fallback.
            payload["extra_content"] = {
                "space.ag2.a2ui": _review_buttons(str(record["review_id"]))}
        if too_late_to_repeat({"maybe_posted": record["maybe_in_room"]}, time.time()):
            raise ReviewUnconfirmed("the server may not know a repeat of an earlier try any more")
        # The parts of a long result go one by one; the first message was checked just now, the last holds none of it.
        if 1 < index < len(messages) and not _review_room_is_private(*_dm_members(room, _reenroll_identity(), owner)):
            raise ReviewUnconfirmed("someone else is in its room now, and the rest of it was not sent")
        try:
            answer = _post_room_op(payload)
        except Exception as exc:
            if index == 1 and tried is None and (surely_not_posted(exc) or _review_room_upgraded(exc)):
                del record["maybe_in_room"]
                team_result_guard.update_record(path, record, expect=version)
            raise
        if not isinstance(answer, dict) or not answer.get("ok"):
            raise RuntimeError(f"private review DM part {index}/{len(messages)} was not accepted")
    record.update({"status": "awaiting_owner", "owner": owner, "dm_room_id": room,
                   "dm_event_id": str(answer.get("event_id") or ""),
                   "dm_sent_at": time.time()})
    if team_result_guard.update_record(path, record, expect=version):
        return True
    # Another writer moved the record on while the DM was in flight; its state stands.
    current = _read_review_json(path) or {}
    _log(f"withheld review {path.stem}: routed copy is stale; keeping {current.get('status')}")
    return current.get("status") not in (None, "pending_dm")


_REVIEW_DECISION_RE = re.compile(
    r"^(yes|no)(?:\s+(wr_[0-9a-f]{16}))?[.!]?$", re.IGNORECASE)


class _ReviewsUnreadable(Exception):
    """The reviews could not be inspected, which is not the same as no review matching."""

    def __init__(self, detail, record: str = "", reason: str = ""):
        super().__init__(detail)
        self.record = record  # the review file to inspect, relative to the workspace
        self.reason = reason  # plain words for the owner; never a host path


def _pending_review_records() -> list[tuple[Path, dict]]:
    """Live reviews that own their id; the guard freezes any that conflict with
    their id's reservation or archived decision, and the owner is told."""
    directory = _STATE / team_result_guard.WITHHELD_RESULT_DIR
    for path in _review_paths(directory, False):
        try:
            if team_result_guard.proven_superseded_record(path):
                _defers_to_archive(path)
        except OSError:
            continue
    try:
        actionable, frozen = team_result_guard.actionable_records(directory)
    except OSError:
        return []
    for path in frozen:
        _log(f"withheld review {path.name}: conflicts with its id's decision or reservation; "
             f"frozen in {path.parent.name}/ for the owner, never acted on")
    listed = []
    for path, record in actionable:
        if not (path.name.startswith("wr_") and record.get("status") in (
                "awaiting_owner", "publish_pending", "kept_private", "published", "publish_failed")):
            continue
        if not team_result_guard.decision_is_durable(record):
            # The durability barrier: a decision acts only once it is durably on disk.
            if team_result_guard.establish_decision(path):
                record = _read_review_json(path) or record
        listed.append((path, record))
    return listed


def _archive_resolved_review(path: Path, record: dict) -> bool:
    if record.get("status") not in ("kept_private", "published", "publish_failed"):
        return False
    if record.get("card_resolution_pending"):
        return False
    return team_result_guard.archive_record(path)


def _decision_text(task: dict) -> str:
    text = str(task.get("task") or "").strip()
    # Button replies can follow the broker's quoted context envelope; only the
    # text after it is the decision.
    text = local_task_protocol.reply_action_text(text)
    prefix = local_task_protocol.SENDER_PREFIX_RE.match(text)
    return text[prefix.end() if prefix else 0:].strip()


def _review_paths(directory: Path, strict: bool) -> list[Path]:
    try:
        return team_result_guard.entries(directory, "wr_*.json")
    except OSError as exc:
        if strict:
            raise _ReviewsUnreadable(exc) from exc
        return []


def _check_reviews_readable(directory: Path) -> None:
    # The guard's one read-only preflight, under the ledger lock so no move races it: any entry
    # a reader would refuse makes the reply unknown, never "no matching review".
    if not team_result_guard.present(directory, stat.S_IFDIR):
        return
    with team_result_guard.withheld_decision_lock(directory):  # the lock also refuses an odd issued/
        problems = team_result_guard.namespace_problems(directory)
    if problems:
        path, reason = problems[0]
        workspace = _STATE.parent
        name = str(path.relative_to(workspace)) if path.is_relative_to(workspace) else path.name
        raise _ReviewsUnreadable(f"{name}: {reason}", name, reason)


def _review_answered_in(record: dict, room: str, explicit_id) -> bool:
    """Whether a reply in `room` may decide this review: the room it was sent to, and for one that may never have
    arrived also the owner's DM, where the agent shows it, by its id."""
    return room == str(record.get("dm_room_id") or "") or bool(
        record.get("dm_unconfirmed") and explicit_id and explicit_id == record.get("review_id")
        and room == resolve_destination(OWNER_PRIVATE))


def _match_review_decision(task: dict) -> "tuple[Path, dict, str] | None":
    # Re-resolve the owner tier, require the private room, and bind bare Yes/No
    # to its review message. An explicit review id is still room-bound.
    tier = _tier_for(task.get("user_id"), _normalized_tier(task.get("access_tier")))
    if tier != "owner":
        return None
    match = _REVIEW_DECISION_RE.fullmatch(_decision_text(task))
    if not match:
        return None
    answer, explicit_id = match.group(1).lower(), match.group(2)
    room = str(task.get("channel_id") or "")
    reply_to = str(task.get("reply_to_event") or "")
    candidates = []
    _check_reviews_readable(_STATE / team_result_guard.WITHHELD_RESULT_DIR)
    for path, record in _pending_review_records():
        if not _review_answered_in(record, room, explicit_id):
            continue
        if str(task.get("user_id") or "") != str(record.get("owner") or ""):
            continue
        if explicit_id:
            if explicit_id == record.get("review_id"):
                candidates.append((path, record))
        elif reply_to and reply_to == str(record.get("dm_event_id") or ""):
            candidates.append((path, record))
    if not candidates:
        candidates = _archived_review_candidates(room, task, explicit_id, reply_to)
    return (*candidates[0], answer) if len(candidates) == 1 else None


def _archived_review_candidates(room: str, task: dict, explicit_id, reply_to: str) -> list:
    """Decided reviews a later owner reply names, by id or by replying to their card;
    the reply is answered with the archived outcome and acts on nothing."""
    archive = _STATE / team_result_guard.WITHHELD_RESULT_DIR / "archive"
    found = []
    for archived in _review_paths(archive, strict=True):
        record = _read_review_json(archived) or {}  # the preflight already refused any it cannot read
        if (not _review_answered_in(record, room, explicit_id)
                or str(task.get("user_id") or "") != str(record.get("owner") or "")):
            continue
        if (explicit_id == record.get("review_id")
                or (not explicit_id and reply_to and reply_to == str(record.get("dm_event_id") or ""))):
            found.append((archived.parent.parent / archived.name, record))
    return found


def _released_review_body(raw: str) -> str:
    """Room text for an owner-released result. Markers are stripped, never executed:
    the release posts to the original room only and uploads nothing."""
    parsed = parse_markers(raw)
    dropped = sum(1 for action in parsed.actions if action.kind == "attach")
    if not dropped:
        return parsed.body
    note = f"({dropped} attachment{'' if dropped == 1 else 's'} not published)"
    return f"{parsed.body}\n\n{note}" if parsed.body else note


_REFUSED_REVIEW_PUBLICATIONS: set = set()


def _stale_review_write(path: Path, step: str) -> None:
    current = _read_review_json(path) or {}
    _log(f"withheld review {path.stem}: {step} not recorded, the record changed meanwhile "
         f"(now {current.get('status')}); the next beat retries from it")


# Outbox park reasons that mean the release was never delivered; any other park may have landed.
_DEFINITE_PUBLISH_FAILURES = ("permanent-refusal", "max-attempts", "retry-window-exhausted")


def _post_room_op(payload: dict, deadline: "float | None" = None) -> dict:
    """The one way a message, a card or a change of one goes to a room. Always with a deadline, so that a
    server that stops in the middle holds nothing up."""
    return _req("POST", "/v1/room", payload, timeout=_ROOM_POST_TIMEOUT_S,
                deadline=time.monotonic() + _ROOM_POST_TIMEOUT_S if deadline is None else deadline)


def _post_room_message(room: str, body: str, dedupe_key: str, thread_root: "str | None" = None,
                       deadline: "float | None" = None) -> dict:
    """The room-message send for an outbox provider: one /v1/room message POST, done by
    `deadline` (time.monotonic())."""
    return _post_room_op({"op": "message", "room_id": room, "body": body, "dedupe_key": dedupe_key,
                          **({"thread_root": thread_root} if thread_root else {})}, deadline)


def _record_release_receipt(item_id: str, event_id: str) -> None:
    """The release's durable receipt, written to its review record before the outbox is
    told it was delivered; raises when it cannot be written."""
    review_id, _, claim = item_id.partition(".")
    path = _STATE / team_result_guard.WITHHELD_RESULT_DIR / f"{review_id}.json"
    if not team_result_guard.record_release_receipt(path, claim, event_id):
        raise OSError(f"release receipt for {review_id} not recorded")


def _withheld_outbox() -> DeliveryCore:
    """The outbox that publishes an owner-released body to its room, at most once."""
    return _delivery_core("withheld")


def _publish_review(path: Path, record: dict) -> bool:
    version = team_result_guard.record_version(record)
    claim = record.get("decision_claim_id")
    if not team_result_guard.withheld_claim_publishable(path, claim):
        if str(path) not in _REFUSED_REVIEW_PUBLICATIONS:
            _REFUSED_REVIEW_PUBLICATIONS.add(str(path))
            _log(f"withheld review {path.stem}: publication refused, no matching release "
                 "claim; the body stays private until the owner acts")
        return False
    context = record.get("context") or {}
    room = str(context.get("channel_id") or "")
    raw = record.get("withheld_body")
    # Only a string is a body: str() of a list or an int would publish its repr.
    body = _released_review_body(raw) if isinstance(raw, str) else ""
    if not room.startswith("!") or not body:
        _tell_release_not_there(record, claim, True)
        return _record_publish_failure(path, record, version, "invalid origin/body")
    core, item_id = _withheld_outbox(), f"{record['review_id']}.{claim}"
    landed = _reread_record(path)
    if (landed.get("decision_claim_id") == claim
            and isinstance(landed.get("release_event_id"), str) and landed["release_event_id"]):
        # A recorded event id proves the release landed: settle, never send it again.
        _settle_landed_release(core, item_id, room)
        return _commit_landed(path, record, landed)
    payload = json.dumps({"room_id": room, "body": body}, sort_keys=True).encode("utf-8")
    core.backend.publish(item_id, payload)  # once per claim; the outbox owns every retry
    if (read_item(core.backend.root, item_id) or {}).get("status") not in core.backend.TERMINAL:
        core.deliver_one(item_id, payload)
    item = read_item(core.backend.root, item_id) or {}
    if item.get("status") == "DELIVERED":
        current = _reread_record(path)
        if current.get("status") == "published":
            return True
        event_id = current.get("release_event_id")
        if isinstance(event_id, str) and event_id:
            return _commit_landed(path, record, current)
        if _tell_release_not_there(record, claim, False, int(item.get("resend_epoch") or 0)):
            team_result_guard.update_record(path, record, expect=version)
        if f"no-receipt:{item_id}" not in _REFUSED_REVIEW_PUBLICATIONS:
            _REFUSED_REVIEW_PUBLICATIONS.add(f"no-receipt:{item_id}")
            _log(f"withheld review {path.stem}: the outbox marks the release delivered but no "
                 "event id was recorded; it is left pending for the owner, not marked published")
        return False
    if item.get("status") == "PARKED":
        told = _tell_release_not_there(record, claim, item.get("reason") in _DEFINITE_PUBLISH_FAILURES,
                                       int(item.get("resend_epoch") or 0))
        if item.get("reason") in _DEFINITE_PUBLISH_FAILURES:
            return _record_publish_failure(path, record, version, item.get("reason"))
        if told or not record.get("publish_parked"):
            record.update({"publish_parked": str(item.get("reason")), "card_resolution_pending": True})
            if not team_result_guard.update_record(path, record, expect=version):
                _stale_review_write(path, "parked publication")
        if f"unknown:{item_id}" not in _REFUSED_REVIEW_PUBLICATIONS:
            _REFUSED_REVIEW_PUBLICATIONS.add(f"unknown:{item_id}")
            _log(f"withheld review {path.stem}: the publication may have landed but was not "
                 f"confirmed ({item.get('reason')}); it is not sent again and stays pending. "
                 f"Check the room first; to send it again (a new dedupe key, so it may post "
                 f"twice): {_requeue_command(core.backend.root, item_id)}")
    return False


def _tell_release_not_there(record: dict, claim, surely: bool, epoch: int = 0) -> bool:
    """A review with a card shows there what became of its release; without one the owner gets one line, once for
    each time it was sent (`epoch`). Whether `record` was changed: it remembers that, the list forgets old entries."""
    key, run = f"{record.get('review_id')}.release", f"{claim}.{epoch}"
    if not record.get("dm_unconfirmed") or record.get("release_told") == run:
        return False
    if not _kept_lost(key, run):
        _keep_lost(key, {
            "own": True, "release": str(record.get("review_id") or ""), "sure": surely, "room_id": "", "event_id": "",
            "gave_up_at": time.time(), "run": run, "agent": _reenroll_identity(),
            "owner": str(record.get("owner") or ""), "written": None}, f"withheld review {key}: may not have arrived")
    record["release_told"] = run
    return True


def _commit_landed(path: Path, record: dict, current: dict) -> bool:
    committed = _commit_publication(path, current, team_result_guard.record_version(current),
                                    current["release_event_id"])
    if committed:
        record.clear()
        record.update(current)  # the caller continues from the committed version
    return committed


def _settle_landed_release(core: DeliveryCore, item_id: str, room: str) -> bool:
    """Drive an outbox item whose release a recorded event id proves to DELIVERED, through
    the outbox's own requeue, claim and complete; never sends. False while a claim holds it."""
    root = core.backend.root
    if (read_item(root, item_id) or {}).get("status") == "PARKED":
        requeue_item_with_epoch(root, item_id, operator=core.worker,
                                reason="release proven by a recorded event id")
    token = core.backend.claim(item_id, core.worker)
    if token is None:
        return (read_item(root, item_id) or {}).get("status") == "DELIVERED"
    return core.backend.complete(token, CoreDeliveryOutcome.CONFIRMED,
                                 provider=type(core.provider).__name__, destination=room)


def _settle_landed_releases() -> None:
    """Each beat: an outbox item not yet DELIVERED whose review holds the receipt for its claim
    is driven to DELIVERED until it is, never sent again. Reads every item of this outbox."""
    core = _withheld_outbox()
    directory = _STATE / team_result_guard.WITHHELD_RESULT_DIR
    for item in list_items(core.backend.root):
        item_id = str(item.get("item_id") or "")
        review_id, _, claim = item_id.partition(".")
        if item.get("status") == "DELIVERED" or not claim:
            continue
        record = _settlement_record(directory, review_id)
        if record is None:
            if f"unreadable:{review_id}" not in _REFUSED_REVIEW_PUBLICATIONS:
                _REFUSED_REVIEW_PUBLICATIONS.add(f"unreadable:{review_id}")
                _log(f"withheld review {review_id}: its record could not be read; its outbox "
                     "item is not settled until it can be")
            continue
        if (record.get("decision_claim_id") != claim
                or not isinstance(record.get("release_event_id"), str) or not record["release_event_id"]):
            continue
        room = str((record.get("context") or {}).get("channel_id") or "")
        try:
            if not _settle_landed_release(core, item_id, room) and f"settle:{item_id}" not in \
                    _REFUSED_REVIEW_PUBLICATIONS:
                _REFUSED_REVIEW_PUBLICATIONS.add(f"settle:{item_id}")
                _log(f"withheld review {review_id}: published; its outbox item is still claimed "
                     "and is settled once that claim can be taken")
        except Exception as exc:  # noqa: BLE001 — next beat retries
            _log(f"withheld review {review_id}: outbox settlement deferred ({diagnostics.describe(exc)})")


def _settlement_record(directory: Path, review_id: str) -> "dict | None":
    """The archived decision owns its review, so it is read first and a live copy never hides
    it; None (fail closed) when the record that would decide cannot be read."""
    for path in (directory / "archive" / f"{review_id}.json", directory / f"{review_id}.json"):
        try:
            record = team_result_guard.read_json_strict(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) else None
    return {}


# Set before the exec by an adapter whose RESULTS_DIR sits in the workspace this command prints.
_WORKSPACE_RESOLVER: str = globals().get("_SUTANDO_WORKSPACE_RESOLVER") or ""


def _shell_root(root) -> str:
    """`root` as a logged command names it: behind the workspace resolver, else `$HOME`, so the log
    carries no home path. Run from the engine checkout, as `src/outbox_cli.py` already requires."""
    root = Path(root)
    bases = ([(RESULTS_DIR.parent, f'"$({_WORKSPACE_RESOLVER})"')] if _WORKSPACE_RESOLVER else []) + [
        (Path.home(), '"$HOME"')]
    for base, prefix in bases:
        try:
            rel = root.relative_to(base)
        except ValueError:
            continue
        return prefix if rel == Path(".") else f"{prefix}/{shlex.quote(rel.as_posix())}"
    return shlex.quote(str(root))


def _outbox_cli_command(root, *args: str, program: str = "python3 src/outbox_cli.py",
                        results_dir=None) -> str:
    tail = f" --results-dir {_shell_root(results_dir)}" if results_dir is not None else ""
    return f"{program} --root {_shell_root(root)} {shlex.join(args)}{tail}"


def _requeue_command(root, item_id: str) -> str:
    refused = (read_item(root, item_id) or {}).get("refusals")
    return _outbox_cli_command(root, "requeue", item_id, *(["--reset-attempts"] if refused else []))


def _reread_record(path: Path) -> dict:
    """The live record, read again while it exists but does not read; {} once it is gone."""
    for _attempt in range(5):
        current = _read_review_json(path)
        if current is not None or not team_result_guard.present(path):
            return current or {}
    return {}


def _record_publish_failure(path: Path, record: dict, version: dict, reason) -> bool:
    record.update({"status": "publish_failed", "publish_error": str(reason),
                   "card_resolution_pending": True})
    if not team_result_guard.update_record(path, record, expect=version):
        _stale_review_write(path, "publication failure")
    return False


def _commit_publication(path: Path, record: dict, version: dict, event_id: str) -> bool:
    """Record a confirmed publication on the review; a record that moved meanwhile is left
    to the next beat, which commits it from the durable receipt and never sends again."""
    record.update({"status": "published", "published_at": time.time(),
                   "published_event_id": event_id, "card_resolution_pending": True})
    if team_result_guard.update_record(path, record, expect=version):
        return True
    _stale_review_write(path, "publication")
    return False


def _resolved_review_body(record: dict) -> str:
    rid = str(record.get("review_id") or "")
    decision = str(record.get("decision") or "")
    status = str(record.get("status") or "")
    if decision == "sensitive":
        outcome = "Kept private — the owner confirmed it contains sensitive information."
    elif status == "published":
        outcome = "Published to the original room — the owner marked it as a false positive."
    elif status == "publish_failed":
        outcome = "False positive recorded, but publication failed and requires attention."
    elif record.get("publish_parked"):
        outcome = "False positive recorded, but publication could not be confirmed and requires attention."
    else:
        outcome = "False positive recorded; publication to the original room is pending."
    return f"**Private result review `{rid}` resolved**\n\n✓ {outcome}"


def _edit_review_card(record: dict) -> "dict | None":
    room = str(record.get("dm_room_id") or "")
    event_id = str(record.get("dm_event_id") or "")
    if not room.startswith("!") or not event_id.startswith("$"):
        return None
    answer = _post_room_op({"op": "edit", "room_id": room, "event_id": event_id, "body": _resolved_review_body(record)})
    if (not isinstance(answer, dict) or room_response_refused(answer)
            or not (answer.get("ok") or answer.get("event_id"))):
        return None
    return answer


_RECONCILE_FAILURES: dict = {}
# A reconcile that keeps failing stops re-editing the card after this many tries per process.
_RECONCILE_GIVE_UP_AFTER = 3


def _defers_to_archive(path: Path) -> bool:
    """True when an archived decision owns this review: the live copy never acts. Only a
    proven archived outcome restores the card, then retires the copy; never raises."""
    try:
        archived = team_result_guard.archived_withheld_decision(path)
        if archived is None:
            return False
        if _RECONCILE_FAILURES.get(str(path), 0) >= _RECONCILE_GIVE_UP_AFTER:
            return True
        outcome = team_result_guard.archived_outcome(archived)
        if (outcome is not None
                and _edit_review_card(archived) is not None
                and team_result_guard.retire_superseded_record(path)):
            _log(f"withheld review {path.stem}: a live copy contradicted its archived "
                 f"{outcome} decision; card restored and copy retired")
            return True
        note = ("its archived decision stands" if outcome is not None else
                "its archived decision is not a recognised outcome; left for the owner")
    except Exception as exc:  # noqa: BLE001 — one record's fault must never stop the beat
        note = f"archive reconcile failed ({diagnostics.describe(exc)}); left for the owner"
        failures = _RECONCILE_FAILURES[str(path)] = _RECONCILE_FAILURES.get(str(path), 0) + 1
        if failures == _RECONCILE_GIVE_UP_AFTER:
            _log(f"withheld review {path.stem}: archive reconcile failed {failures} times; "
                 "no further card edits for it until the bridge restarts")
    if f"archived:{path}" not in _REFUSED_REVIEW_PUBLICATIONS:
        _REFUSED_REVIEW_PUBLICATIONS.add(f"archived:{path}")
        _log(f"withheld review {path.stem}: live copy left untouched; {note}")
    return True


def _resolve_review_card(path: Path, record: dict) -> bool:
    if not team_result_guard.decision_is_durable(record) or _defers_to_archive(path):
        return False
    version = team_result_guard.record_version(record)
    # A review that may never have arrived has no card that is known.
    answer = {} if record.get("dm_unconfirmed") else _edit_review_card(record)
    if answer is None:
        return False
    record.update({"card_resolution_pending": False,
                   "card_resolved_at": time.time(),
                   "card_resolution_event_id": str(answer.get("event_id") or "")})
    if not team_result_guard.update_record(path, record, expect=version):
        _stale_review_write(path, "card resolution")
        return False
    _archive_resolved_review(path, record)
    return True


def _handle_hitl_action(task: dict):
    """An owner card click delivered on the task relay (its `hitl_action`, or a
    reply to the card whose text is an action label). Applied to the HITL
    store here so a click never becomes a chat task; the caller closes the
    task with a [no-send] control result. False = an ordinary message."""
    task_id = str(task.get("id") or "")
    # The control record exists only for a task already consumed here (either
    # click form, or a review decision); its form must not be re-derived.
    if task_id and _control_result_path(task_id).is_file():
        return "redelivered"
    local = _handle_claude_local(task)
    if local:
        return local
    if not isinstance(task.get("hitl_action"), dict) and not task.get("reply_to_event"):
        return False
    probe = _hitl_reply_handler("", log=_log)
    if probe is None or probe.task_to_event(task) is None:
        return False  # not a click, or no store on this host: an ordinary task
    owner = _hitl_owner()
    if not owner:
        _log(f"{_HITL_OWNER_UNKNOWN} ({task_id})")
        return False
    handler = _hitl_reply_handler(owner, log=_log)
    try:
        out = handler.offer_task(task)
    except Exception as e:  # noqa: BLE001 — a broken click must not stall the poll loop
        _log(f"hitl: task-relay click {task_id} not applied: {diagnostics.describe(e)}")
        if not getattr(handler, "last_words", ""):
            return False
        out = "applied"
    words = getattr(handler, "last_words", "")
    if words:
        # The owner's own message, not a recorded click. To the card's sender when it recorded one, else
        # to the core: a session card's own session is the stopped one.
        task["task"], task["requested_worker"] = words, getattr(handler, "last_asker", "") or "core"
        return False
    if out == "rejected":
        return "rejected:" + (getattr(handler, "last_reason", "") or "stale or malformed")
    if out == "refused":
        if getattr(handler, "last_branch", None) == "fallback":
            return False
        return "refused:" + (getattr(handler, "last_reason", "") or "not at owner tier")
    if out == "applied" and getattr(handler, "last_turn", False):
        # Recorded, and the requirement asked for a turn: the same relay task goes on to
        # the core (idempotent by id) with a header saying it is a click, not an order.
        task["hitl_click"] = "true"
        task["task"] = handler.turn_text(str(task.get("task") or ""))
        asker = getattr(handler, "last_asker", "")
        if asker:  # the turn is the card's sender's: the router delivers it there, and wakes it
            task["requested_worker"] = asker
        return False
    if out == "ignored" and getattr(handler, "last_branch", None) == "fallback":
        # A non-owner typed a label as a reply: that is a message, not a click
        # to decline; it must reach _write_task like any other text.
        return False
    # A non-owner's real click stays consumed on purpose: a card press is not
    # prose, so it closes [no-send] and is only logged, never a chat task.
    return out or False


def _claim_review_decision(task: dict, path: Path, updates: dict) -> "dict | None":
    # The first durable decision is final; a later or racing reply is closed and logged.
    try:
        claimed = team_result_guard.claim_withheld_decision(path, updates)
        if claimed is None:
            _explain_unclaimed(task, path)
    except Exception as exc:  # noqa: BLE001 — a failed claim is answered, never escapes the beat
        _log(f"withheld review {path.stem}: reply {task.get('id')} could not be processed ({diagnostics.describe(exc)})")
        _queue_review_control_result(task, body=(
            f"Your decision on review `{path.stem}` could not be processed right now. Nothing "
            "changed; please reply again."))
        claimed = None
    if claimed is not None and claimed.get("dm_unconfirmed"):
        body = _resolved_review_body(claimed)       # no card is known to show it, nor how a release ends
        if claimed.get("status") == "publish_pending":
            body += " I'll write again only if it doesn't arrive."
        _queue_review_control_result(task, body=body)
    _queue_review_control_result(task)
    return claimed


def _explain_unclaimed(task: dict, path: Path) -> None:
    current = _read_review_json(path) or {}
    if team_result_guard.decision_lost(path):
        _log(f"withheld review {path.stem}: an earlier decision was lost; reply "
             f"{task.get('id')} not applied, left for the owner")
        _queue_review_control_result(task, body=_lost_decision_notice(path, current))
    elif current.get("status") not in (None, "awaiting_owner") \
            and not team_result_guard.decision_is_durable(current):
        _log(f"withheld review {path.stem}: decision recorded, it acts once it is durable; "
             f"reply {task.get('id')} not applied again")
    elif current.get("status") == "awaiting_owner":
        _log(f"withheld review {path.stem}: decision could not be saved; reply "
             f"{task.get('id')} not applied, the owner can answer again")
        _queue_review_control_result(task, body=(
            f"Your decision on review `{path.stem}` could not be saved. Nothing changed; "
            "please reply again."))
    else:
        _log(f"withheld review {path.stem}: already decided; reply {task.get('id')} ignored")


def _lost_decision_notice(path: Path, record: dict) -> str:
    """What the owner is told about a decision lost after its claim was issued: whether a
    publication was ever attempted, which only the outbox can prove, and how to unlock it."""
    claims = team_result_guard.issued_claims(path)
    root = _withheld_outbox().backend.root
    attempted = any(read_item(root, f"{record.get('review_id') or path.stem}.{c}") is not None
                    for c in claims)
    sent = ("Its publication may already have been sent; check the room before answering."
            if attempted else "Nothing was sent for it.")
    unlock = shlex.join(["rm", "--", *(str(path.parent / "claims" / f"{path.stem}.{c}")
                                       for c in claims)])
    return (f"An earlier decision on review `{path.stem}` was not saved, so this reply was not "
            f"applied. {sent} To answer again, remove its claim: {unlock}")


def _archived_reply(path: Path) -> bool:
    present = team_result_guard.present
    return not present(path) and present(path.parent / "archive" / path.name)


def _handle_review_decision(task: dict) -> bool:
    task_id = str(task.get("id") or "")
    if task_id and _control_result_path(task_id).is_file():
        return True
    try:
        matched = _match_review_decision(task)
        archived_reply = matched is not None and _archived_reply(matched[0])
    except (_ReviewsUnreadable, OSError) as exc:
        _log(f"withheld reviews: reply {task.get('id')} could not be checked ({diagnostics.describe(exc)})")
        record = getattr(exc, "record", "")
        _queue_review_control_result(task, body=(
            f"Your reply could not be checked: the review record `{record}` is not a readable "
            f"review ({exc.reason}). Nothing changed. Inspect or remove that file; then please "
            "reply again."
            if record else
            "Your reply could not be checked against your pending reviews right now. Nothing "
            "changed; please reply again."))
        return True
    if matched is None:
        return False
    path, record, answer = matched
    if archived_reply:
        _log(f"withheld review {path.stem}: already decided; reply {task.get('id')} "
             "answered with the archived outcome")
        outcome = team_result_guard.archived_outcome(record)
        _queue_review_control_result(task, body=_resolved_review_body(record) if outcome else (
            f"Review `{record.get('review_id') or path.stem}` was already decided, but its record "
            "is not a recognised outcome. Nothing was changed; it is left for you to check."))
        return True  # a later reply to a decided review: answered, never acted on
    if record.get("status") in ("kept_private", "published"):
        _queue_review_control_result(task)
        if record.get("card_resolution_pending"):
            _resolve_review_card(path, record)
        return True  # delivery retry of the same owner decision
    if answer == "yes":
        record = _claim_review_decision(task, path, {
            "status": "kept_private", "resolved_at": time.time(),
            "decision": "sensitive", "card_resolution_pending": True})
        if record is None:
            return True
        try:
            _resolve_review_card(path, record)
        except Exception as exc:  # noqa: BLE001 — durable pending state retries
            _log(f"withheld review {record.get('review_id')} card edit deferred: {diagnostics.describe(exc)}")
        return True
    # Persist release before the network call; pending retries use a stable
    # dedupe key so they cannot duplicate the disclosure.
    record = _claim_review_decision(task, path, {
        "status": "publish_pending", "resolved_at": time.time(),
        "decision": "false_positive", "card_resolution_pending": True})
    if record is None:
        return True
    try:
        _resolve_review_card(path, record)
        if _publish_review(path, record):
            _resolve_review_card(path, record)
    except Exception as exc:  # noqa: BLE001 — durable pending state retries
        _log(f"withheld review {record.get('review_id')} publish deferred: {diagnostics.describe(exc)}")
    return True


def _retry_withheld_reviews() -> None:
    """One poll beat's durable review retries, in order."""
    _retry_pending_publications()
    _retry_review_card_resolutions()
    _retry_review_control_results()


def _retry_pending_publications() -> None:
    for path, record in _pending_review_records():
        if record.get("status") != "publish_pending":
            continue
        try:
            if not _publish_review(path, record):
                _log(f"withheld review {record.get('review_id')} publish still pending")
        except Exception as exc:  # noqa: BLE001 — next poll retries
            _log(f"withheld review {record.get('review_id')} publish retry failed: {diagnostics.describe(exc)}")
    try:
        _settle_landed_releases()
    except Exception as exc:  # noqa: BLE001 — next poll retries
        _log(f"withheld release settlement deferred: {diagnostics.describe(exc)}")


def _retry_review_card_resolutions() -> None:
    for path, record in _pending_review_records():
        if _defers_to_archive(path):
            continue
        if not record.get("card_resolution_pending"):
            _archive_resolved_review(path, record)
            continue
        try:
            if not _resolve_review_card(path, record):
                _log(f"withheld review {record.get('review_id')} card edit still pending")
        except Exception as exc:  # noqa: BLE001 — next poll retries
            _log(f"withheld review {record.get('review_id')} card edit retry failed: {diagnostics.describe(exc)}")


def _control_result_path(task_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id)[:160]
    return _WITHHELD_CONTROL_DIR / f"{safe}.json"


def _queue_review_control_result(task: dict, body: str = "[no-send]", extra: "dict | None" = None) -> None:
    task_id = str(task.get("id") or "")
    if not task_id:
        return
    path = _control_result_path(task_id)
    try:
        if not path.is_file():
            _atomic_private_json(path, {**(extra or {}), "id": task_id, "body": body})
    except Exception as exc:  # noqa: BLE001 — the reply is redelivered and answered then
        _log(f"review control result {task_id} not saved: {diagnostics.describe(exc)}")


CONTROL_SCAN_MAX = 4096         # names read in one round
CONTROL_ROUND_MAX = 512         # live records tried in one round
CONTROL_MARK_KEEP_S = 28 * 86400.0


def _held_expired(path: Path, record: dict) -> bool:
    """Whether a held record has waited a day for its task to be served again, counted as tried time (one
    planned pause for a night asleep); the count is kept in the record."""
    now = time.time()
    last = record.get("held_seen")
    waited = float(record.get("held_tried_s") or 0.0)
    if isinstance(last, (int, float)):
        waited += counted_gap(float(last), now, REPLY_RETRY.max_delay_s)
    record["held_seen"], record["held_tried_s"] = now, waited
    try:
        _atomic_private_json(path, record)
    except OSError as exc:
        _log(f"review control result {record.get('id')} wait not noted: {diagnostics.describe(exc)}")
    return waited > REPLY_RETRY.window_s


def _retry_review_control_results() -> None:
    """The periodic round: live records only. Held records wait for their task's second serve (and are given
    up after a day), marks of settled ones are removed after some weeks; neither counts toward the round's cut."""
    try:
        paths = sorted(_WITHHELD_CONTROL_DIR.glob("*.json"))[:CONTROL_SCAN_MAX]
    except OSError:
        return
    live = []
    for path in paths:
        record = _read_private_json(path)
        if not record or not record.get("id"):
            continue
        if record.get("settled"):
            _post_control_result(path, own=False)       # removes the mark once it is old
            continue
        if isinstance(record.get("held_at"), (int, float)):
            if _held_expired(path, record):
                _settle_control_result(path, record, "given up: its task was not served again within a day")
            continue
        live.append(path)
        if len(live) >= CONTROL_ROUND_MAX:
            break
    for path in live:
        if not _post_control_result(path, own=False):
            return


def _post_own_control_result(task: dict) -> None:
    """The task's own saved result, posted first when it is served: held text and settled marks included."""
    _post_control_result(_control_result_path(str(task.get("id") or "")), own=True)


def _settle_control_result(path: Path, record: dict, why: str) -> None:
    """End a saved control result without losing its words: a real text is kept in the undelivered
    folder, and the record stays as a small mark that its task was handled (a task served again finds
    it, as for any saved result). A write that fails keeps the record as it is."""
    try:
        body = str(record.get("body") or "")
        if body.strip() and body.strip() != "[no-send]":
            keep = UNDELIVERABLE_RESULTS_DIR / f"control-{path.name}"
            UNDELIVERABLE_RESULTS_DIR.mkdir(parents=True, exist_ok=True)
            _atomic_private_json(keep, record)
            _log(f"review control result {record.get('id')} {why}; its text is kept in "
                 f"{UNDELIVERABLE_RESULTS_DIR.name}/{keep.name}")
        else:
            _log(f"review control result {record.get('id')} {why}")
        _atomic_private_json(path, {"id": record["id"], "body": "[no-send]", "settled": why[:80],
                                    "settled_at": time.time(),
                                    **({_OWNER_DM_COMMAND_KEY: record[_OWNER_DM_COMMAND_KEY]}
                                       if record.get(_OWNER_DM_COMMAND_KEY) else {})})
    except Exception as exc:  # noqa: BLE001 — the record stays as it was
        _log(f"review control result {record.get('id')} could not be set aside, kept as it is: "
             f"{diagnostics.describe(exc)}")


def _note_control_failure(path: Path, record: dict) -> bool:
    """Count this 5xx into the record's tried time (a night asleep counts as one planned pause,
    outbox.REPLY_RETRY's own rule); True once it has been tried for a day."""
    now = time.time()
    failing = record.get("failing") if isinstance(record.get("failing"), dict) else {}
    last = failing.get("last")
    tried = float(failing.get("tried_s") or 0.0)
    if isinstance(last, (int, float)):
        tried += counted_gap(float(last), now, REPLY_RETRY.max_delay_s)
    record["failing"] = {"first": failing.get("first") or now, "last": now, "tried_s": tried}
    if tried <= REPLY_RETRY.window_s:
        try:
            _atomic_private_json(path, record)
        except OSError as exc:
            _log(f"review control result {record.get('id')} failure not noted: {diagnostics.describe(exc)}")
        return False
    return True


def _post_control_result(path: Path, own: bool = True) -> bool:
    """Post one saved control result; it is deleted once taken, or once the gateway says it knows no such
    task. An answer that did not arrive whole says neither: it is kept, and posting it twice changes nothing.
    A 409 result_room_unknown holds the record, text and all, for the task to be served again (the gateway
    leaves no done mark): that serve (`own`) posts it, whatever its age, and the periodic round does not.
    A settled mark is posted as its `[no-send]` by that serve, and goes once the gateway takes it. A 5xx tried
    for a day ends a record through `_settle_control_result`. False when the gateway took nothing at all (a
    5xx stops the round), so the others wait for the next poll."""
    record = _read_private_json(path)
    if not record or not record.get("id") \
            or not _owner_dm_command_answered(record.get(_OWNER_DM_COMMAND_KEY)):
        return True
    if not own and record.get("settled"):
        if time.time() - float(record.get("settled_at") or time.time()) > CONTROL_MARK_KEEP_S:
            path.unlink(missing_ok=True)
        return True
    if not own and isinstance(record.get("held_at"), (int, float)):
        return True
    kept = UNDELIVERABLE_RESULTS_DIR / f"control-{path.name}"
    said, from_kept = record.get("body") or "[no-send]", False
    if record.get("settled"):
        # The text set aside when it ended goes out with the second serve; the mark's [no-send] only without it.
        aside = _read_private_json(kept)
        if aside and str(aside.get("body") or "").strip() not in ("", "[no-send]"):
            said, from_kept = aside["body"], True
    try:
        answer = _req("POST", "/v1/results", {
            "id": record["id"], "body": said, **_result_contract(False)})
        if not answer and _empty_is_lost():
            _log(f"review control result {record.get('id')} retry deferred: the answer came back empty")
            return True
    except (http.client.IncompleteRead, ValueError) as exc:     # this one's answer broke; the next may arrive
        _log(f"review control result {record.get('id')} retry deferred: {diagnostics.describe(exc)}")
        return True
    except Exception as exc:  # noqa: BLE001 — next poll retries
        code = getattr(exc, "code", None)
        if record.get("settled"):
            return True                         # a mark is only a mark: the next serve tries again
        if code == 409 and task_attempts.http_error_code(exc)[0] == "result_room_unknown":
            if not isinstance(record.get("held_at"), (int, float)):
                record["held_at"] = time.time()
                try:
                    _atomic_private_json(path, record)
                except OSError as err:
                    _log(f"review control result {record.get('id')} hold not saved: {diagnostics.describe(err)}")
                _log(f"review control result {record.get('id')} held: the gateway knows no room for its task; "
                     "it is posted if the task is served again, and kept as text for a day")
            return True
        if isinstance(code, int) and 500 <= code <= 599:
            if _note_control_failure(path, record):
                _settle_control_result(path, record, "given up: the gateway answered HTTP "
                                       f"{code} for a day")
            else:
                _log(f"review control result {record.get('id')} retry deferred: {diagnostics.describe(exc)}")
            return False
        if code not in (404, 410):
            _log(f"review control result {record.get('id')} retry deferred: {diagnostics.describe(exc)}")
            return isinstance(code, int) and code < 500 and code not in (401, 403, 429)
        _log(f"review control result {record.get('id')} dropped: the gateway has no such task (HTTP {code})")
    path.unlink(missing_ok=True)
    if from_kept:
        kept.unlink(missing_ok=True)        # only a text that was read and posted; an unreadable one stays
    return True


def _is_redelivery_control(body: str) -> bool:
    """Compare on stripped text: `read_ready_result` strips, the constant ends
    in a newline, so a raw `==` never matches a body that came off disk."""
    return (body or "").strip() == GATEWAY_REDELIVERY_RESULT.strip()


# The one marker verdict every delivery decision here reads on the guarded body; the
# suppression journal reads it too, so whatever the drain closes silently is recorded.
DELIVERY_SKIP_AFTER_CHANNEL = True


def _team_task_media_root(tid: str, tier) -> "str | None":
    if tier != "team":
        return None
    delivery = _delivery_tid(tid)
    media_modes = _load_task_media() if delivery is not None else None
    if (media_modes is not None
            and (media_modes.get(_broker_tid(delivery)) or {}).get("mode") == "task-media"):
        return str(RESULTS_DIR / delivery)
    return None


def _guard_tier(tid: str, resolve, filter_enabled):
    """(task file, access tier, scan_sensitive_data) the result guard judges a task's output by."""
    tfile = find_task_file(TASKS_DIR, tid) or find_archived_task(TASKS_DIR, tid)
    # Absence is not owner provenance: a month-archived Team task is exactly the
    # case that would otherwise fall open.
    tier = resolve(tfile) if tfile is not None else "guest"
    scan_sensitive_data = filter_enabled(tfile, tier) if tfile is not None else True
    return tfile, tier, scan_sensitive_data


def _guarded_result_labels(tid: str, generation=None) -> dict:
    """The task's Activity title and outcome from its side file, when written for the bytes of
    `generation`; each kept only when the result guard passes it unchanged for the task's tier."""
    labels = result_labels.read(RESULTS_DIR / f"{tid}{result_labels.SUFFIX}",
                                getattr(generation, "digest", None))
    labels.pop(result_labels.PARENT_KEY, None)
    if not labels:
        return {}
    if _only_read(tid) is not False:
        _log(f"result {tid}: its title and outcome are left out: they are of a message that is only read")
        return {}
    try:
        classify, _materialize, resolve, filter_enabled, *_ = _team_guard_fns()
        from .chat_secret_filter import filter_chat_secrets
    except Exception as exc:  # noqa: BLE001 — labels are optional; the result is not held for them
        _log(f"result {tid}: its title and outcome are left out: the result guard is "
             f"unavailable ({diagnostics.describe(exc)})")
        return {}
    _tfile, tier, scan_sensitive_data = _guard_tier(tid, resolve, filter_enabled)
    asked = team_result_guard.request_words(TASKS_DIR, tid)
    kept = {}
    for key, text in labels.items():
        # A label is never a delivery control, so no suppression marker exempts it from the scan.
        verdict = classify(text, tier, None, secret_filter=filter_chat_secrets,
                           scan_sensitive_data=scan_sensitive_data, honor_suppressions=False, asked=asked)
        if verdict.kind == team_result_guard.VERDICT_DELIVER and verdict.body == text:
            kept[key] = text
        else:
            _log(f"result {tid}: its {key} is left out: the result guard withheld it "
                 f"({verdict.reason or 'rewritten'})")
    return kept


def _result_parent(tid: str, generation=None) -> str:
    """The parent task id the side file names for the bytes of `generation`; "" when none."""
    return result_labels.read(RESULTS_DIR / f"{tid}{result_labels.SUFFIX}",
                              getattr(generation, "digest", None)).get(result_labels.PARENT_KEY, "")


# The broker labels a task only once it is closed, which the result POST may finish just after.
PARENT_RETRY_S = (0, 2, 5, 10, 20, 30)


def _send_parent(broker_tid: str, parent: str, sleep=time.sleep) -> str:
    """Ask the broker to group `broker_tid` under `parent`: "applied", else why not. Only a task
    not yet closed is tried again; any other refusal or failure drops the parent alone."""
    path = f"/v1/tasks/{urllib.parse.quote(broker_tid, safe='')}/summary"
    for delay in PARENT_RETRY_S:
        sleep(delay)
        try:
            _req("POST", path, {result_labels.PARENT_KEY: parent}, timeout=10)
        except urllib.error.HTTPError as e:
            code, _ = task_attempts.http_error_code(e)
            if code == "task_not_terminal":
                continue
            why = code or f"HTTP {e.code}"
        except (OSError, ValueError, http.client.HTTPException) as e:
            why = diagnostics.describe(e)
        else:
            _log(f"result {broker_tid}: grouped under {parent}")
            return "applied"
        _log(f"result {broker_tid}: its parent {parent} is left out ({why})")
        return why
    _log(f"result {broker_tid}: its parent {parent} is left out (the task did not close in time)")
    return "task_not_terminal"


def _group_under_parent(broker_tid: str, parent: str) -> None:
    """Send the parent of a delivered result off the drain's thread; it never holds a result."""
    if not parent:
        return
    try:
        threading.Thread(target=_send_parent, args=(broker_tid, parent), daemon=True,
                         name=f"result-parent-{broker_tid}").start()
    except Exception as exc:  # noqa: BLE001 — the result is already committed; only the parent is lost
        _log(f"result {broker_tid}: its parent {parent} is left out ({diagnostics.describe(exc)})")


RECENT_TASKS_MAX = 5
RECENT_TITLE_MAX = 80


def _recent_tasks_value(value) -> str:
    """The broker's `recent_tasks` as one JSON line for the task file: at most RECENT_TASKS_MAX,
    each with a task id the broker could accept as a parent, its fields cleaned to one line and any
    secret in a title redacted."""
    if not isinstance(value, list):
        return ""
    kept = []
    for t in value[:RECENT_TASKS_MAX]:
        tid = result_labels.parent(t.get("task_id")) if isinstance(t, dict) else ""
        if not tid:
            continue
        created = t.get("created_at")
        title = result_labels.clean(t.get("title"))
        kept.append({"task_id": tid,
                     "title": result_labels.fit(filter_chat_secrets(title).text, RECENT_TITLE_MAX),
                     "status": result_labels.fit(t.get("status"), 32),
                     "created_at": created if isinstance(created, int)
                     and not isinstance(created, bool) else None})
    return json.dumps(kept, ensure_ascii=False, separators=(",", ":")) if kept else ""


def _archive_result_labels(stem: str) -> None:
    """Move `<stem>.meta.json` into the results archive; absent is done."""
    try:
        result_labels.archive(RESULTS_DIR, stem, _archive_dir())
    except OSError as exc:
        _log(f"result {stem}: its title and outcome file could not be archived "
             f"({diagnostics.describe(exc)}); the next sweep retries")


def _sweep_orphan_result_labels(now: float) -> None:
    """Archive a side file whose result is gone. A young one may be ahead of its result, which
    the writer publishes after it, so it is left until RESULT_LABELS_ORPHAN_S has passed."""
    try:
        sides = list(RESULTS_DIR.glob(f"*{result_labels.SUFFIX}"))
    except OSError:
        return
    for side in sides:
        stem = side.name[:-len(result_labels.SUFFIX)]
        if (stem.startswith(".") or os.path.lexists(RESULTS_DIR / f"{stem}.txt")
                or os.path.lexists(disposal.pin_path(RESULTS_DIR, stem))
                or any(RESULTS_DIR.glob(f"{glob.escape(stem)}.sending*"))):
            continue
        try:
            if now - side.lstat().st_mtime < RESULT_LABELS_ORPHAN_S:
                continue
        except OSError:
            continue
        _archive_result_labels(stem)


# Task id -> the agent's owner verified when this process accepted it ("" when none was). Only a
# withheld result whose task is here, with that same owner verified again now, may be bound to it.
_ACCEPTED_TASKS: "dict[str, str]" = {}
# Past this many records the oldest are dropped, down to half, but never a task's that is still live.
ACCEPTED_TASKS_KEPT = 1024


def _accepted_task_live(tid: str, held: dict) -> bool:
    """Whether a result of this accepted task may still reach the guard: the task is staged, queued
    or claimed, or a result of it is waiting, being sent or being retired. Unknown reads as live."""
    return (tid in held or tid in _HELD_TASKS or tid in _RETIRING or tid in _SETTLE_PENDING
            or _task_pending(tid)
            or _on_disk(RESULTS_DIR / f"{tid}.txt") is not False
            or _on_disk(disposal.pin_path(RESULTS_DIR, tid)) is not False
            or any(RESULTS_DIR.glob(f"{glob.escape(tid)}.sending*")))


def _mark_accepted(tid: str, owner: str) -> None:
    _ACCEPTED_TASKS.pop(tid, None)  # accepted again: the newest record, so the last to be dropped
    _ACCEPTED_TASKS[tid] = owner
    if len(_ACCEPTED_TASKS) <= ACCEPTED_TASKS_KEPT:
        return
    held = _load_held()
    if held is None:
        return  # the staged tasks cannot be read: nothing is dropped on this pass
    for old in list(_ACCEPTED_TASKS):
        if len(_ACCEPTED_TASKS) <= ACCEPTED_TASKS_KEPT // 2:
            break
        if old != tid and not _accepted_task_live(old, held):
            _ACCEPTED_TASKS.pop(old, None)


def _intake_owner(sender_tier: str, proof: "poll_owner.Challenge | None" = None) -> str:
    """The agent's owner as verified at intake, for a task whose result may be withheld; "" when the
    lookup fails or returns none, which later holds that result."""
    if not team_result_guard.is_guarded_tier(sender_tier):
        return ""
    if proof is not None:
        with contextlib.suppress(Exception):  # An unusable verification still gets a direct lookup.
            if (_local_tid(proof.task_id) not in _ACCEPTED_TASKS
                    and (_ATTEMPTS is None or _ATTEMPTS.entry(proof.task_id) is None)):
                owner = proof.consume(_reenroll_identity(), (_TOKEN_GENERATION, _lane_credential()),
                                      INTAKE_OWNER_TIMEOUT_S)
                if owner:
                    return owner
    try:
        return _GATEWAY_TIMINGS.owner(_gateway_owner, INTAKE_OWNER_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - unverified at intake: its withheld result is held
        return ""


def _room_allows_collaborator_attachments(room_id) -> bool:
    """The owner's per-room attachment opt-in in this channel's access.json; unreadable is off."""
    path = _ag2space_access_path()
    if not path or not room_id:
        return False
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    return team_result_guard.collaborator_attachments_allowed(data, room_id)


def _guarded_result_body(tid: str, body: str, queued: bool = False):
    """Scan a non-owner result BEFORE any marker is interpreted.

    Returns (safe_body, withheld_reason), or (None, reason) when the guard
    cannot be loaded — the caller leaves the file for retry rather than
    honouring redirect/attach actions on unscanned collaborator output.
    """
    # Body equality is NOT provenance; only this process's record is. Reading must
    # not consume it — a deferred POST retries and needs the same provenance.
    if tid in _REDELIVERED and _is_redelivery_control(body):
        return body, None
    # A verdict is about one body: a later, different result of the task is judged anew.
    cached = (tid, source_digest(body))
    if cached in _WITHHELD_TASK_OUTPUT:
        return _WITHHELD_TASK_OUTPUT[cached]
    try:
        (classify, materialize, resolve, filter_enabled, _review_path,
         journal_suppression, suppression_only, guarded_tier, review_artifact) = _team_guard_fns()
        from .chat_secret_filter import filter_chat_secrets
    except Exception as exc:
        return None, f"team_result_guard unavailable: {diagnostics.describe(exc)}"
    tfile, tier, scan_sensitive_data = _guard_tier(tid, resolve, filter_enabled)
    context, asked = {}, ""
    if tfile is not None:
        try:
            headers, asked = account_identity.sender_asked(tfile.read_text(encoding="utf-8", errors="replace"))
            # Who reads it decides, not who asked; they get one plain line, never silence.
            told = functools.partial(account_identity.discloses, body, asked)
            # The owner's DM is looked up over the network, so only for a body that would be stopped.
            if not account_identity.owner_only(
                    body, headers, lambda room: not told() or room == resolve_destination(OWNER_PRIVATE)) and told():
                return _settle_withheld(cached, team_result_guard.TeamResultVerdict(
                    team_result_guard.VERDICT_LEAK, account_identity.FIXED_LINE, account_identity.ACCOUNT_DETAIL))
            context = {key: headers.get(key, "") for key in (
                "source", "channel_id", "room_name", "reply_to_event",
                "source_message_id", "user_id")}
        except OSError:
            pass
    root = _team_task_media_root(tid, tier)
    attach_roots = (root,) if root else ()
    # Filter-off alone admits no attachment: the room also needs the owner's own opt-in.
    allow_attach = (not scan_sensitive_data
                    and _room_allows_collaborator_attachments(context.get("channel_id")))
    verdict = classify(
        body, tier, None, secret_filter=filter_chat_secrets,
        scan_sensitive_data=scan_sensitive_data, attach_roots=attach_roots,
        allow_attach=allow_attach, asked=asked)
    is_leak = verdict.kind == "leak"
    agent_id = _reenroll_identity()
    owner, unverified = "", ""
    if is_leak:  # an owner not verified now is never bound later: the review is held instead
        try:
            owner = _gateway_owner()
        except Exception as exc:  # noqa: BLE001 - held below, unless the record already has its owner
            unverified = f"the owner could not be looked up ({diagnostics.describe(exc)})"
        else:
            unverified = "" if owner else "the gateway returned no owner"
        if _unbindable(tid, body):  # an earlier pass could neither verify the owner nor record a hold
            owner, unverified = "", unverified or "an earlier pass could not verify the owner"
        elif owner and queued:  # bound only to the owner verified when this process accepted the task
            existing = review_artifact(_STATE, tid, body)
            if not (existing.is_file() and (_read_review_json(existing) or {}).get("review_owner")):
                intake = _ACCEPTED_TASKS.get(tid)
                why = ("this bridge did not accept its task" if intake is None
                       else "no owner was verified when its task was accepted" if not intake
                       else "the agent's owner changed since its task was accepted" if intake != owner
                       else "")
                if why:
                    owner, unverified = "", f"{why}, and no owner is bound to it"
    verdict = materialize(
        verdict, body, _STATE, tid, context=context, agent_id=agent_id,
        now=time.time(), owner=owner)
    if guarded_tier(tier) and suppression_only(
            body, skip_after_channel=DELIVERY_SKIP_AFTER_CHANNEL):
        # Honouring a guarded close without recording it is the accountability
        # gap the guard used to answer with a refusal.
        verdict = journal_suppression(
            verdict, body, _STATE, tid, context=context, agent_id=agent_id,
            now=time.time(), task_text=team_result_guard.task_text_of(TASKS_DIR, tid))
    if is_leak:
        artifact = review_artifact(_STATE, tid, body)
        if not artifact.is_file():
            if unverified:
                return None, _mark_unbindable(tid, body, unverified)
            return None, verdict.reason
        if unverified:
            if (_read_review_json(artifact) or {}).get("review_owner"):
                return None, f"{verdict.reason}; {unverified}; retried on the next pass"
            verdict = _hold_review(artifact, verdict, f"{unverified} when the result was withheld")
            return _settle_withheld(cached, verdict)
        refused, due = _REVIEW_ROOM_REFUSALS.get(artifact.stem, (0, 0.0))
        if time.monotonic() < due:
            return None, f"{verdict.reason}; private review room refused the agent, next send not due yet"
        try:
            if not _route_withheld_review(artifact):
                return None, f"{verdict.reason}; private owner review unavailable"
            _REVIEW_ROOM_REFUSALS.pop(artifact.stem, None)
        except ReviewUnconfirmed:
            verdict = _review_unconfirmed(artifact, verdict, "it can't be sent there again safely")
            if verdict is None:
                return None, "private owner review could not be settled; retried on the next pass"
        except ReviewOwnerChanged:
            verdict = _hold_review(artifact, verdict, "the review is not bound to the agent's current owner")
        except (urllib.error.HTTPError, ReviewRoomShut) as exc:
            shut = isinstance(exc, ReviewRoomShut)
            upgraded = not shut and not room_refused_sender(exc) and _review_room_upgraded(exc)
            if not (shut or upgraded or room_refused_sender(exc)):
                return None, f"{verdict.reason}; private owner review failed: {diagnostics.describe(exc)}"
            refused += 1
            if not upgraded and (shut or not may_not_write(exc)) and refused < ROOM_REFUSAL_ATTEMPTS:  # a join may still be landing: 2 s doubling, as the outbox
                _REVIEW_ROOM_REFUSALS[artifact.stem] = (refused, time.monotonic() + 2.0 * 2 ** (refused - 1))
                return None, (f"{verdict.reason}; private review room refused the agent "
                              f"({'read' if shut else 'send'} {refused}/{ROOM_REFUSAL_ATTEMPTS})")
            _REVIEW_ROOM_REFUSALS.pop(artifact.stem, None)
            verdict = _reroute_refused_review(artifact, verdict, refused, upgraded)
            if verdict is None:
                return None, "private owner review failed in its new room; retried on the next pass"
        except Exception as exc:  # noqa: BLE001 — retain result file for retry
            return None, f"{verdict.reason}; private owner review failed: {diagnostics.describe(exc)}"
    return _settle_withheld(cached, verdict)


_UNBINDABLE: "set[str]" = set()


def _unbindable_paths(tid: str, body: str) -> "list[Path]":
    key = hashlib.sha256(f"{tid}\0{source_digest(body)}".encode()).hexdigest()[:32]
    return [_STATE / "withheld-unbindable" / f"{key}.json", RESULTS_DIR / ".withheld-unbindable" / f"{key}.json"]


def _unbindable(tid: str, body: str) -> bool:
    """Whether this result was marked never to be bound to an owner; a mark that cannot be checked
    counts as present."""
    paths = _unbindable_paths(tid, body)
    if paths[0].stem in _UNBINDABLE:
        return True
    for path in paths:
        try:
            os.stat(path)
            return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def _mark_unbindable(tid: str, body: str, why: str) -> str:
    """Neither the owner nor a hold could be recorded: mark the result so that no later pass binds it
    to whoever owns the agent then. Memory, then the state dir, then the results dir."""
    paths = _unbindable_paths(tid, body)
    _UNBINDABLE.add(paths[0].stem)
    for path in paths:
        try:
            _atomic_private_json(path, {"task_id": tid, "at": time.time(), "why": why})
            _log(f"withheld result {tid}: UNBINDABLE: {why}, and its hold could not be recorded; "
                 f"marked so it is never bound to an owner, and left unsettled")
            return f"unbindable: {why}; its hold could not be recorded; nothing sent, retried as a hold only"
        except Exception:  # noqa: BLE001 - try the next location
            continue
    _log(f"withheld result {tid}: UNBINDABLE, NOT RECORDED ON DISK: {why}, and neither its hold nor its "
         "mark could be written; held in memory only, nothing sent, left unsettled")
    return f"unbindable: {why}; nothing could be recorded; nothing sent"


def _settle_withheld(cached: tuple, verdict) -> tuple:
    result = (verdict.body, verdict.reason)
    if verdict.reason is not None:
        _WITHHELD_TASK_OUTPUT[cached] = result
        if len(_WITHHELD_TASK_OUTPUT) > 512:
            _WITHHELD_TASK_OUTPUT.pop(next(iter(_WITHHELD_TASK_OUTPUT)))
    return result


_VAULT_INTERCEPT_FNS: "tuple | None" = None


def _monorepo_src(marker: str) -> str:
    """The monorepo `src/` that holds `marker`, walking up from this file;
    '' when sparrow runs standalone (pyproject install, no monorepo around it)."""
    return gateway_credential_io.monorepo_src(marker, __file__)


# `project()` assigns retry cadence to its caller and the worker drives this
# every ~1s. Skip-until-deadline, not sleep: other drains share this thread.
_HITL_BACKOFF = {"until": 0.0, "delay": 0.0}
_HITL_BACKOFF_MAX_S = 60.0


def _hitl_backoff_bump(log=print) -> None:
    d = min((_HITL_BACKOFF["delay"] or 0.5) * 2, _HITL_BACKOFF_MAX_S)
    _HITL_BACKOFF["delay"] = d
    _HITL_BACKOFF["until"] = time.monotonic() + d
    log(f"hitl: projection refused — backing off {d:g}s")


def _hitl_backoff_reset() -> None:
    _HITL_BACKOFF["delay"] = 0.0
    _HITL_BACKOFF["until"] = 0.0


def _hold_backoff_reset() -> None:
    """Forget every held item's wait. Nothing in the bridge calls this: a wait ends by its own
    clock, by the item being sent, or by a changed owner DM reading (_hold_not_due)."""
    _HOLD_BACKOFF.clear()


# A held owner-private item is checked again after 30 s, doubling to 5 min: each check costs
# the gateway a registry read and a members read, and a hand-back wakes the drain at once.
HOLD_RECHECK_FIRST_S = 30.0
HOLD_RECHECK_MAX_S = 300.0
_HOLD_BACKOFF: "dict[str, tuple]" = {}
_hold_clock = time.monotonic


def _routing_mark() -> tuple:
    return (_ROUTING["owner_dm"], _ROUTING.get("checked_owner") or "")


def _hold_not_due(what: str) -> bool:
    """Whether `what` was found held too recently to check again. Kept in memory only: after a
    restart each held item is checked once and then waits. A changed owner DM reading makes it
    due at once."""
    entry = _HOLD_BACKOFF.get(what)
    return entry is not None and entry[2] == _routing_mark() and _hold_clock() < entry[1]


def _hold_checked(what: str, held: bool) -> None:
    """Record the outcome of one check of `what`: held lengthens its wait, anything else ends it."""
    if not held:
        _HOLD_BACKOFF.pop(what, None)
        return
    now = _hold_clock()
    for name in [n for n, e in _HOLD_BACKOFF.items() if now - e[1] > 4 * HOLD_RECHECK_MAX_S]:
        del _HOLD_BACKOFF[name]  # a file that left some other way is forgotten
    delay = min(max(_HOLD_BACKOFF.get(what, (0.0,))[0] * 2, HOLD_RECHECK_FIRST_S), HOLD_RECHECK_MAX_S)
    _HOLD_BACKOFF[what] = (delay, now + delay, _routing_mark())


def _hitl_modules():
    """(manager, projector, replies) modules: the wheel's own `ag2_sparrow.hitl` first, the monorepo
    `src/hitl` only when the vendored copy is absent, so a standalone install has them."""
    try:
        from .hitl import manager, projector, replies
        return manager, projector, replies
    except ImportError:
        src = _monorepo_src(os.path.join("hitl", "projector.py"))
        if not src:
            return None
        if src not in sys.path:
            sys.path.insert(0, src)
        from hitl import manager, projector, replies
        return manager, projector, replies


def _claude_local_store_root() -> Path:
    """The claude-local cards' own store root beside the default store: what an unmodified gateway
    never reads, so old main neither projects nor accepts them."""
    from .claude_local_card import store_root
    return store_root(_STATE)


def _project_claude_local(mods, room: str, log=print):
    """Project the claude-local root's cards into the owner DM (the room filled on the
    requirement under the store lock when the launcher could not know it)."""
    manager_mod, projector, _ = mods
    root = _claude_local_store_root()
    if not root.is_dir():
        return projector.ProjectionPass([], [], [])
    store = manager_mod.HitlStore(root)
    manager = manager_mod.HitlManager(store, policy=None)
    with store.locked():
        for req in store.all():
            if not req.room and not req.terminal:
                req.room = room
                sub = req.subject.get("claude-local") if isinstance(req.subject, dict) else None
                if isinstance(sub, dict) and not sub.get("room"):
                    sub["room"] = room
                store.save(req, store.projection(req.id))
    if not projector.pending_ids(manager):
        return projector.ProjectionPass([], [], [])
    return projector.project_pass(manager, _hitl_sender(store), room, describe=_http_error_body)


def _private_holds_file() -> Path:
    return _STATE / f"owner-private-holds{_INST_SUFFIX}.json"


_PRIVATE_HOLDS_KEPT = 200
_PRIVATE_HOLD_RESEEN_S = 300
_PRIVATE_HOLDS_OVERFLOW = "+overflow"
_PRIVATE_HOLD_EXPIRES_S = 3600


def _note_private_hold(what: str, reason: str) -> None:
    """Record that `what` is held and why, with when it first was, for the health surface. The
    newest _PRIVATE_HOLDS_KEPT keep their reason; an older one keeps only its name and when it was
    last found held, so a reader can still count it, once, while it lasts."""
    holds = _read_private_json(_private_holds_file()) or {}
    prior = holds.get(what) if isinstance(holds.get(what), dict) else {}
    now = int(time.time())
    if prior.get("reason") == reason and now - int(prior.get("seen") or 0) < _PRIVATE_HOLD_RESEEN_S:
        return
    over = holds.pop(_PRIVATE_HOLDS_OVERFLOW, None)
    over = {k: v for k, v in over.items() if isinstance(v, int)} if isinstance(over, dict) else {}
    over.pop(what, None)
    holds.pop(what, None)
    # `seen` is when it was last found held: a reader drops a record nothing has renewed.
    holds[what] = {"reason": reason, "since": prior.get("since") or now, "seen": now}
    for name in list(holds)[:max(0, len(holds) - _PRIVATE_HOLDS_KEPT)]:
        over[name] = int(holds.pop(name).get("seen") or now)
    over = {k: seen for k, seen in over.items() if now - seen <= _PRIVATE_HOLD_EXPIRES_S}
    if over:
        holds[_PRIVATE_HOLDS_OVERFLOW] = over
    try:
        _atomic_private_json(_private_holds_file(), holds)
    except OSError as e:
        _log_backoff(("private-holds", type(e).__name__), f"held-item record not written ({diagnostics.describe(e)})")


def _clear_private_hold(what: str) -> None:
    holds = _read_private_json(_private_holds_file()) or {}
    over = holds.get(_PRIVATE_HOLDS_OVERFLOW)
    gone = holds.pop(what, None) is not None
    if isinstance(over, dict) and over.pop(what, None) is not None:
        gone = True
        if not over:
            del holds[_PRIVATE_HOLDS_OVERFLOW]
    if not gone:
        return
    try:
        _atomic_private_json(_private_holds_file(), holds)
    except OSError as e:
        _log_backoff(("private-holds", type(e).__name__), f"held-item record not written ({diagnostics.describe(e)})")


def _hitl_payload_ids(payload: dict) -> list:
    """The cards one room post is for: a card's or an edit's own id, a notice's every id."""
    extra = payload.get("extra_content") if isinstance(payload.get("extra_content"), dict) else {}
    card, notice = extra.get(_HITL_WIRE_FIELD), extra.get(_HITL_NOTICE_FIELD)
    ids = [card.get("id")] if isinstance(card, dict) else []
    ids += list(notice.get("ids") or []) if isinstance(notice, dict) else []
    return [i for i in ids if isinstance(i, str) and i]


_HITL_WIRE_FIELD = "space.ag2.hitl"
_HITL_NOTICE_FIELD = "space.ag2.hitl_notice"


def _card_before_owner(payload: dict, store) -> "str | None":
    """Why a card in `payload` that was made before the current owner took over is held, not shown, or None.
    One already shown in the room this send goes to is left as it is; a held one stays open in the store, and its
    ledger says so, so that no other text about it is sent. A creation time that is no number counts as old."""
    why = None
    for cid in _hitl_payload_ids(payload) if store is not None else []:
        req = store.load(cid)
        led = store.projection(cid) if req is not None else {}
        shown_here = bool(led.get("event_id") and led.get("room_id")) and led["room_id"] == payload.get("room_id")
        if req is None:
            continue
        made = req.created_at if isinstance(req.created_at, (int, float)) else 0.0
        kept = not shown_here and bool(_owner_verdict(_hitl_owner(), made))
        if kept != bool(led.get("before_owner")):
            _note_card_hold(store, cid, kept)
        if kept:
            why = why or f"card {cid} was made before this connection's owner took over; held, not shown"
    return why


def _note_card_hold(store, cid: str, kept: bool) -> None:
    with store.locked():
        req = store.load(cid)
        if req is not None:
            store.save(req, {**store.projection(cid), "before_owner": kept})


def _hitl_send_hold(payload: dict) -> "str | None":
    """Why this card, edit or notice must wait, or None. Asked for each send. A card is the
    owner's: it goes only to this connection's current owner DM, and only past the owner-private
    guard read for this send. One addressed to any other room (an owner DM this connection no
    longer reads as its own) is held, never sent unchecked."""
    room = payload.get("room_id")
    if not room or room != _ROUTING["owner_dm"]:
        return f"a card for {room}, which is not this connection's current owner DM; held, not posted"
    return _owner_private_send_hold(room)


def _hitl_sender(store=None):
    """The projection sender. Each card, edit or notice asks _hitl_send_hold right before it is
    posted; a held one gets no answer, so the projector records nothing, charges nothing and
    retries it on a later pass. `send.kept_only()`: every send asked for was of a card kept from this owner."""
    asked = {"kept": 0, "other": 0}

    def send(payload: dict):
        ids = _hitl_payload_ids(payload)
        what = "hitl:" + ",".join(ids or ["unknown"])
        if _hold_not_due(what):
            kept = store is not None and any(store.projection(i).get("before_owner") for i in ids)
            asked["kept" if kept else "other"] += 1
            return {}
        before = None
        hold = _hitl_send_hold(payload)
        if hold is None:
            hold = before = _card_before_owner(payload, store)
        asked["other" if before is None else "kept"] += 1
        _hold_checked(what, hold is not None)
        if hold is not None:
            _note_private_hold(what, hold)
            _log_backoff(("hitl-owner-dm-held", hold), f"hitl: {hold}")
            return {}
        _clear_private_hold(what)
        return _post_room_op(payload)
    send.kept_only = lambda: asked["kept"] > 0 and not asked["other"]
    return send


class _ClaimedStore:
    """A HITL store seen through CARD_CLAIM: this lane drives, archives and re-notifies only its own cards."""

    def __init__(self, store, claims, log=print, scope: str = "", primary: "bool | None" = None):
        self._store, self._claims, self._log, self._scope = store, claims, log, scope
        # The pass's own answer to "is this the primary lane?", for a claim that takes it as a second argument.
        self._role = (primary,) if primary is not None and _takes_body(claims) else ()

    def __getattr__(self, name):
        return getattr(self._store, name)

    def report_archive_failures(self, failures, now):
        # Under its lane's own scope: this view archives only its cards, so it must not clear another's.
        return self._store.report_archive_failures(failures, now, scope=self._scope)

    def all(self):
        return [req for req in self._store.all() if self._mine(req)]

    def entries(self):
        return [(req, ledger) for req, ledger in self._store.entries() if self._mine(req)]

    def _mine(self, req) -> bool:
        try:
            return bool(self._claims(req, *self._role))
        except Exception as e:  # noqa: BLE001 - an unanswerable claim leaves the card to its lane
            _log_backoff(("card-claim", type(e).__name__), f"card claim check failed ({diagnostics.describe(e)})")
            return False


def _project_hitl(log=print) -> int:
    """Push every un-projected HITL requirement out as a card, or 0 when
    `src/hitl` is absent (standalone sparrow) — same optional tier as the
    reply handler, and the outbound half of the same card.

    The projector owns idempotency (a projection ledger per requirement), so
    calling this every pulse re-sends nothing; it is the driver that was
    missing, not the machinery.
    """
    primary = owns_unaddressed()
    if not primary and CARD_CLAIM is None:
        return 0  # only the primary gateway projects the owner's cards
    room = resolve_destination(OWNER_PRIVATE)  # a runtime prompt is the owner's, whatever room raised it
    if not room:
        _held("the runtime prompt card")
        return 0
    if time.monotonic() < _HITL_BACKOFF["until"]:
        return 0
    try:
        mods = _hitl_modules()
        if mods is None:
            return 0
        manager_mod, projector, _ = mods
        HitlManager, HitlStore, default_store = manager_mod.HitlManager, manager_mod.HitlStore, manager_mod.default_store
        pending_ids, project_pass = projector.pending_ids, projector.project_pass
    except Exception as e:  # noqa: BLE001 — an optional tier never breaks the pulse
        log(f"hitl: projector unavailable ({diagnostics.describe(e)}); cards will not be delivered")
        return 0
    workspace = _STATE.parent
    store = HitlStore(default_store(workspace))
    scope = "" if primary else (re.sub(r"[^a-z0-9-]", "-", (GATEWAY_INSTANCE or "").lower())[:64].strip("-")
                                or "lane")
    manager = HitlManager(_ClaimedStore(store, CARD_CLAIM, log, scope, primary) if CARD_CLAIM is not None else store)
    done, refused, gave_up, failed, raised = [], [], [], False, None
    # Each store gets its pass: a stuck card in one never holds back the other's.
    for drive in ("default", "claude-local"):
        try:
            if drive == "claude-local" and not primary:
                continue
            if drive == "claude-local":
                got = _project_claude_local(mods, room, log)
            elif pending_ids(manager):
                sender = _hitl_sender(store)
                got = project_pass(manager, sender, room, describe=_http_error_body)
            else:
                continue
        except Exception as e:  # noqa: BLE001 — re-raised below, after both passes
            failed, raised = True, raised or e
            got = getattr(e, "projection", None)  # a pass that accepted nothing still reports its cards
            if not isinstance(got, projector.ProjectionPass):
                continue
        done += got.done
        refused += got.refused
        gave_up += got.failed
        # A pass whose every send was rejected; one card's own refusal is not the relay's, nor is a card kept here.
        failed = failed or (drive == "default" and not (got.done or got.refused or got.failed or sender.kept_only()))
    for req_id, event_id in done:
        log(f"hitl: projected {req_id} -> {event_id or 'no event id'}")
    for req_id, attempt, error, delay in refused:
        log(f"hitl: card {req_id} refused by the relay ({error}), attempt {attempt}/"
            f"{projector.PROJECTION_MAX_REFUSALS}; retrying it in {delay:g}s")
    for req_id, revision, error in gave_up:
        log(f"hitl: card {req_id} could not be projected at revision {revision}: refused "
            f"({error}); no further retries for this "
            f"revision, health-check reports it")
    if failed:
        _hitl_backoff_bump(log)  # a refusing or raising sender
        if raised is not None:
            raise raised
        return len(done)
    _hitl_backoff_reset()  # idle is not failure; a new card must not wait out a backoff
    return len(done)


def _hitl_reply_handler(owner_mxid: str, log=print):
    """Owner card-click handler for HITL cards, or None when neither the vendored `ag2_sparrow.hitl`
    nor `src/hitl` is around — the chain then simply lacks it, like the vault tier."""
    try:
        mods = _hitl_modules()
        if mods is None:
            return None
        manager_mod, _, replies = mods
        workspace = _STATE.parent
        return replies.HitlReplyHandler(
            manager_mod.HitlManager(manager_mod.HitlStore(manager_mod.default_store(workspace))),
            owner_mxid, workspace=workspace, log=log,
            authorize=lambda ev: _click_owner_problem(
                owner_mxid, str(ev.get("actor_id") or ""), ev.get("access_tier")))
    except Exception as e:  # noqa: BLE001 — an optional handler must never break the chain
        log(f"hitl: reply handler unavailable ({diagnostics.describe(e)}); card clicks will not be applied")
        return None


class _HitlClicks:
    """Event-channel claimant for HITL card clicks, judged against _hitl_owner() at the
    click, so wiring the chain makes no gateway call. Unknown owner: not claimed."""

    def __init__(self, probe, log=print):
        self._probe = probe  # owner-less: used only to recognise a click's shape
        self._log = log
        self._handlers: dict = {}
        self._claimed_owner = ""
        self.last_path = None

    def claims(self, event: dict) -> bool:
        self._claimed_owner = ""
        if not self._probe.claims(event):
            return False
        self._claimed_owner = _hitl_owner()
        if self._claimed_owner:
            return True
        self._log(f"{_HITL_OWNER_UNKNOWN} ({event.get('event_id') or '?'})")
        return False

    def offer(self, event: dict) -> list:
        # The owner read when the click was claimed: a refresh in between must not re-judge it.
        owner = self._claimed_owner or _hitl_owner()
        handler = self._handlers.get(owner)
        if handler is None:
            handler = self._handlers[owner] = _hitl_reply_handler(owner, log=self._log)
        return handler.offer(event) if handler is not None else []


CLAUDE_LOCAL_ID_PREFIX = "hitl_cl_"
REARM_PENDING = "applied:rearm-pending:"
_EXIT_TEXT = "/exit"


def _claude_local_accepter():
    """The bridge-owned claude-local accepter; (None, why) when it cannot be imported."""
    try:
        from . import claude_local_accepter as accepter
    except ImportError as e:  # part of this package; a missing piece is a packaging fault
        return None, f"claude-local accepter unavailable ({e})"
    return accepter, ""


def _owner_dm_text(task: dict) -> bool:
    """The owner's own top-level, unquoted, unforwarded, unrelayed message in the projected owner DM."""
    owner = _hitl_owner()
    uid = str(task.get("user_id") or "")
    if not owner or uid != owner:
        return False
    if _tier_for(uid, _normalized_tier(task.get("access_tier"))) != "owner":
        return False
    room = str(task.get("channel_id") or "")
    if not room or room != resolve_destination(OWNER_PRIVATE):
        return False
    if task.get("reply_to_event") or task.get("thread_root") or task.get("interaction_type") in ("forward", "forwarded"):
        return False
    text = str(task.get("task") or "")
    stripped = text.strip()
    return bool(stripped) and local_task_protocol.reply_action_text(text) == stripped and not stripped.startswith("[")


# What a served task carries when it is not a person's own new message: a trigger, a click, a relay, a re-run.
_NOT_A_NEW_MESSAGE = ("replaces_event_id", "wake", "hitl_action", "hitl_click", "card_click", "picker_command",
                      "event_type", "agent_trigger_id", "playbook", "hook", "summon", "asked_by")


def _task_age_s(task: dict) -> "float | None":
    """Seconds since a served task's message was sent, by its `timestamp`; None when that cannot be read."""
    stamp = str(task.get("timestamp") or "").strip()
    try:
        sent = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return time.time() - sent.timestamp() if sent.tzinfo is not None else None


def _handle_owner_dm_command(task: dict) -> "tuple[str, str] | None":
    """(OWNER_DM_COMMAND's answer, the id the host took the message under) for a message that is
    then never queued; None leaves it an ordinary message. The host asks `eligible` (seconds since
    the owner's own new plain message in the owner DM was sent, else None) only for a message it
    has not taken before. A task's execution generation says nothing here: the first serve is
    generation 1, and a later one of the same task is the host's to recognise by the id."""
    if OWNER_DM_COMMAND is None or task.get("ack_first") is True:
        return None
    if any(task.get(key) not in (None, "", False) for key in _NOT_A_NEW_MESSAGE):
        return None
    if str(task.get("interaction_type") or "message") != "message" or task.get("source") == _VOICE_ASK_SOURCE:
        return None
    broker_tid = str(task.get("id") or "").strip()
    if not broker_tid or not _valid_tid(broker_tid):
        return None
    tid = _local_tid(broker_tid)

    def eligible() -> "float | None":
        # Asked only for words the host knows, so each refusal is worth one line in the log.
        age, why = _task_age_s(task), ""
        if _task_pending(tid) or _task_archived(tid) or _delivered_copy_exists(tid):
            why = "already queued or handled here"
        elif age is None:
            why = "no readable send time"
        elif not _owner_dm_text(task):
            why = "not the owner's own top-level message in the owner DM"
        if why:
            _log(f"owner DM command {broker_tid} left an ordinary message: {why}")
        return None if why else age
    try:
        act = OWNER_DM_COMMAND(str(task.get("task") or "").strip())
        answer = act(tid, eligible) if act is not None else None
        return None if answer is None else ((answer or "[no-send]"), tid)
    except Exception as exc:  # noqa: BLE001 — a broken command must never drop a message
        _log(f"owner DM command failed for {broker_tid}: {diagnostics.describe(exc)}; delivering")
        return None


def _owner_dm_command_answered(message_id) -> bool:
    """Whether a recorded control result may be sent: any but an owner DM command's always, that one
    once the host holds it as answered. A host that cannot say keeps it for the next pass."""
    if not isinstance(message_id, str) or not message_id or OWNER_DM_COMMAND_ANSWERED is None:
        return True
    try:
        return OWNER_DM_COMMAND_ANSWERED(message_id) is True
    except Exception as exc:  # noqa: BLE001 — the answer stays recorded and is retried
        _log(f"owner DM command answer not marked, kept for the next pass: {diagnostics.describe(exc)}")
        return False


def _handle_claude_local(task: dict):
    """A click on a claude-local card (id namespaced hitl_cl_) or the owner's bare `/exit` in the owner
    DM: both go to the adapter's one accepter; the outcome closes the task [no-send]. False = not ours."""
    payload = task.get("hitl_action")
    reply = None
    if isinstance(payload, dict) and str(payload.get("hitl_id") or "").startswith(CLAUDE_LOCAL_ID_PREFIX):
        accepter, problem = _claude_local_accepter()
        if accepter is None:
            return "rejected:" + problem
        from .hitl.schema import ActionReply, MalformedActionError
        try:
            reply = ActionReply.from_wire(dict(payload, room=task.get("channel_id") or "", sender=task.get("user_id") or ""))
        except MalformedActionError as e:
            return f"rejected:{e}"
    elif str(task.get("task") or "").strip() == _EXIT_TEXT and _owner_dm_text(task):
        accepter, _ = _claude_local_accepter()
        if accepter is None or not _claude_local_store_root().is_dir():
            return False  # no claude-local card store here: the text stays a message
        store = accepter.card.HitlStore(_claude_local_store_root())
        reply = accepter.exit_text_reply(store, str(task.get("channel_id") or ""), str(task.get("user_id") or ""))
        if reply == 0:
            return False  # no open card: a bare /exit is an ordinary message
        if isinstance(reply, int):
            return f"rejected:{reply} stop cards are open; use the card's own button"
    else:
        return False
    owner = _hitl_owner()
    uid = str(task.get("user_id") or "")
    owner_ok = bool(owner) and uid == owner and _tier_for(uid, _normalized_tier(task.get("access_tier"))) == "owner"
    try:
        out = accepter.accept(reply, state_dir=_STATE, owner_ok=owner_ok, log=_log)
    except Exception as e:  # noqa: BLE001 — a broken click must not stall the poll loop
        return f"rejected:{e}"
    return out


_CARD_ID_RE = re.compile(r"\bhitl_[A-Za-z0-9_-]+")
# What the owner reads for a click the card did not take, by what the store or the gate said: the
# whole sentence, in order, first match. None of the store's own words (transitions, revisions, ids).
_CARD_SENTENCES = (
    (("malformed action payload",), "That press didn't come through whole. Please press it again."),
    (("not at owner tier", "only the owner may act", "no owner is configured"),
     "Only the owner can answer this card."),
    (("unknown action", "no requirement", "action for ", "vanished"), "I no longer have this card."),
    (("already ", "is terminal"), "That click did not apply: it is already closed."),
)
_CARD_MOVED = ("illegal transition", "guard mismatch", "action against revision")


def _plain_card_reason(reason: str) -> str:
    """The reason a card click was rejected, in words an owner can read: the store's own wording
    (transitions, revisions, ids) is never shown. A reason it has no words for keeps its text with
    any card id taken out."""
    low = reason.lower()
    if any(n in low for n in _CARD_MOVED):
        return "it has changed since you saw it"
    if "another room" in low:
        return "it belongs to another room"
    for needles, sentence in _CARD_SENTENCES:
        if any(n in low for n in needles):
            return sentence.removeprefix("That click did not apply: ").rstrip(".")
    return _CARD_ID_RE.sub("the card", reason)


def _card_click_sentence(reason: str) -> "str | None":
    """The whole sentence for a reason that has one of its own, else None."""
    low = reason.lower()
    if any(n in low for n in _CARD_MOVED) or "another room" in low:
        return None
    for needles, sentence in _CARD_SENTENCES:
        if any(n in low for n in needles):
            return sentence
    return None


def _hitl_control_body(hitl_out) -> str:
    """The control result closing a consumed click: a refusal or cancellation is the owner's to hear;
    applied and commit-unknown (consumed, reconciled by the launcher) send nothing."""
    out = str(hitl_out)
    if out.startswith(REARM_PENDING):
        return (f"Recorded: keep waiting. The new card could not be raised yet ({out[len(REARM_PENDING):]}); "
                "the launcher completes it at its next reconcile.")
    if out.startswith("refused:"):
        return _card_click_sentence(out[8:]) or f"That click did not apply: {_plain_card_reason(out[8:])}."
    if out.startswith("rejected:"):
        why = out[9:]
        if why.startswith(("You already chose ", "Still checking your words.", "The card changed after you wrote.")):
            return why
        return (_card_click_sentence(why)
                or f"That click did not apply: the card had already moved ({_plain_card_reason(why)}). "
                   "Please use the current card.")
    if out.startswith("cancelled:"):
        return f"Cancelled: {_plain_card_reason(out[10:])}"
    return "[no-send]"


def _click_owner_problem(owner: str, actor: str, attested_tier) -> str:
    """'' when a card click is the owner's, else why not. Fails closed: the actor must equal the configured
    owner exactly; an attested tier, when present, must also be owner; the local tier cap always applies."""
    if not owner:
        return "no owner is configured, so no card click is the owner's"
    if actor != owner:
        return "only the owner may act on this card"
    claimed = _normalized_tier(attested_tier) if attested_tier else "owner"
    if _tier_for(actor, claimed) != "owner":
        return "the click is not at owner tier"
    return ""


class _ClaudeLocalClicks:
    """An event-channel click on a claude-local card, claimed ahead of the default store's handler so
    it reaches the adapter's accepter and never the default store or taskify."""

    def __init__(self, owner: "str | None", log=print):
        # None: the owner is _hitl_owner(), read at each click; "" never matches anyone.
        self.owner, self.log, self.last_path, self.last_outcome = owner, log, None, None

    @staticmethod
    def _payload(event: dict):
        content = event.get("content") or {}
        payload = content.get("space.ag2.hitl.action")
        return payload if isinstance(payload, dict) else None

    def claims(self, event: dict) -> bool:
        payload = self._payload(event)
        return (event.get("type") == "message.created" and payload is not None
                and str(payload.get("hitl_id") or "").startswith(CLAUDE_LOCAL_ID_PREFIX))

    def offer(self, event: dict) -> list:
        eid = str(event.get("event_id") or "")
        actor = str(event.get("actor_id") or "")
        accepter, problem = _claude_local_accepter()
        if accepter is None:
            self.last_outcome = "rejected:" + problem
        else:
            from .hitl.schema import ActionReply, MalformedActionError
            try:
                reply = ActionReply.from_wire(dict(self._payload(event), room=str(event.get("room_id") or ""),
                                                   sender=actor))
                owner = _hitl_owner() if self.owner is None else self.owner
                problem = _click_owner_problem(owner, actor, event.get("access_tier"))
                self.last_outcome = (f"rejected:{problem}" if problem else
                                     accepter.accept(reply, state_dir=_STATE, log=self.log, owner_ok=True))
            except MalformedActionError as e:
                self.last_outcome = f"rejected:{e}"
            except Exception as e:  # noqa: BLE001 — a broken click must not stall the drain
                self.last_outcome = f"rejected:{e}"
        self.log(f"hitl: claude-local click {eid or '?'} by {actor or '?'}: {self.last_outcome}")
        return [eid] if eid else []


def _vault_intercept_fns():
    """Lazily locate the monorepo `src/vault_intercept.py` helpers; memoized.
    Returns (None, None) on failure so a caller can fall back to `_local_redact_vault_set`."""
    global _VAULT_INTERCEPT_FNS
    if _VAULT_INTERCEPT_FNS is not None:
        return _VAULT_INTERCEPT_FNS
    try:
        src = _monorepo_src("vault_intercept.py")
        if not src:
            _VAULT_INTERCEPT_FNS = (None, None)
            return _VAULT_INTERCEPT_FNS
        if src not in sys.path:
            sys.path.insert(0, src)
        from vault_intercept import intercept_vault_commands, redact_vault_commands
        _VAULT_INTERCEPT_FNS = (intercept_vault_commands, redact_vault_commands)
    except Exception:
        _VAULT_INTERCEPT_FNS = (None, None)
    return _VAULT_INTERCEPT_FNS


_VAULT_UNAVAILABLE = vault_set_grammar.UNAVAILABLE


def _local_redact_vault_set(text: str) -> str:
    """Last-resort redaction when no monorepo `vault_intercept.py` is found.
    Delegates to this package's own vendored `vault_set_grammar`, not a hand-copied regex."""
    from .vault_set_grammar import redact_vault_commands as _grammar_redact
    return _grammar_redact(text, placeholder=_VAULT_UNAVAILABLE)


def _read_text(path: str) -> str:
    return read_regular_text(path) or ""


# The process's credentials: every candidate registered, the winners chosen by the one owner's table.
_SECRETS = diagnostics.REGISTRY  # the one registry every sink withholds from
# The vault is located only if no earlier source holds a token.
_FOUND = gateway_credential_sources.discover(
    os.environ, _channel_env_candidates(), read_token_file=_read_token_file_text,
    vault_lookup=lambda key: (_vault_lookup() or (lambda _k: ""))(key), registry=_SECRETS)
for _note in _FOUND.notes + ((_FOUND.fatal,) if _FOUND.fatal else ()):
    print(f"[remote-gateway-bridge] {_note}", file=sys.stderr, flush=True)
for _old, _new in _FOUND.deprecated:
    if _old not in _warned_legacy:
        _warned_legacy.add(_old)
        print(f"[remote-gateway-bridge] {_old} is deprecated — rename to {_new} in your .env",
              file=sys.stderr, flush=True)
if _FOUND.token_source == "file":
    _announce_file_token(_FOUND.source_file, _FOUND.source_file_values)
elif _FOUND.token_source == "token_file":
    print(f"[remote-gateway-bridge] token loaded from REMOTE_TASK_TOKEN_FILE {_FOUND.token_file}",
          file=sys.stderr, flush=True)
elif _FOUND.token_source == "vault":
    _announce_vault_token()
_RAW, TOKEN, URL = _FOUND.raw, _FOUND.token, _FOUND.url
_TOKEN_GENERATION = 0
# Every credential this process holds is withheld from logs and status in any rendering.
diagnostics.register_gateway_url(URL)
diagnostics.register_secret(TOKEN)
PROVIDER = os.environ.get("REMOTE_TASK_PROVIDER") or "remote"
POLL_WAIT = int(os.environ.get("REMOTE_TASK_POLL_WAIT") or "25")
# The relay holds an empty poll 31-33 s whatever `wait` asks (#3042), so the read
# budget covers the longer of the two plus room for TLS setup and network jitter.
_RELAY_HOLD_CEILING_S = 35
_POLL_READ_MARGIN_S = 25
POLL_READ_TIMEOUT_S = max(POLL_WAIT, _RELAY_HOLD_CEILING_S) + _POLL_READ_MARGIN_S
ON_TASK_CMD = os.environ.get("REMOTE_TASK_ON_TASK") or ""
# A read timeout on the long poll is indistinguishable from the documented
# `200 {"tasks": []}` hold-window expiry, so it is only an outage once no poll
POLL_TIMEOUT_GRACE_S = 3 * POLL_READ_TIMEOUT_S
# Backoff alone caps at 60s and never gives up, so a relay that stays down
# leaves a live process polling into the void. 0 disables the exit.
POLL_STALL_EXIT_S = float(os.environ.get("REMOTE_TASK_POLL_STALL_EXIT_S") or "600")
# Exiting only helps where something restarts us. startup-runtime.sh launches the
# primary and every named lane as a bare `&`, so the owner must be declared here.
POLL_STALL_RESTART_OWNER = (os.environ.get("SUTANDO_BRIDGE_RESTART_OWNER") or "").strip()
from .exit_codes import POLL_STALL_EXIT_CODE  # noqa: E402
# Proactive-message drain: when REMOTE_PROACTIVE_ROOM names a room id, every
# `results/proactive-*.txt` the agent writes is delivered to that room as a
_PROACTIVE_ROOM_ENV = os.environ.get("REMOTE_PROACTIVE_ROOM")
# A seat never drains the host's proactive room, whatever its environment or its .env names.
PROACTIVE_ROOM = (
    "" if gateway_credential_sources.is_seat(os.environ)
    else _PROACTIVE_ROOM_ENV
    if _PROACTIVE_ROOM_ENV is not None
    else _config_from_channel_env("REMOTE_PROACTIVE_ROOM")
)
# Host-injected claim gate (Path -> bool), consulted per file before the claim
# rename; None (standalone default) claims every routable file unchanged.
PROACTIVE_CLAIM_GATE: Callable[[Path], bool] | None = None
# Host-injected post-claim room gate ((original path, room) -> bool), consulted
# on the CLAIMED body of a `proactive-result-*` naming a room; None allows all.
PROACTIVE_ROOM_GATE: Callable[[Path, str], bool] | None = None
# Host-injected (old_room, replacement_room) -> None, owed once per upgrade of the owner
# DM to a room this agent is not in; raising is a failure and is retried, bounded.
OWNER_DM_UPGRADED_NOTIFY: Callable[[str, str], None] | None = None
# Host-injected task_id -> veto reason or None, asked right before a message about that task
# is sent; None (standalone default) checks only the task's own result.
PROACTIVE_DISPATCH_GATE: Callable[[str], "str | None"] | None = None
# Host-injected (task_id, item_id) -> veto reason or None, asked for the same message with its item id.
PROACTIVE_ACK_GATE: Callable[[str, str], "str | None"] | None = None
# Host-injected () -> bool, asked once right after the poller lease is taken: False drops
# PROACTIVE_ROOM, so a bridge spawned before another became primary never carries it too.
PROACTIVE_ROOM_KEEP: Callable[[], bool] | None = None
# Host-injected () -> bool: whether this bridge owns unaddressed nudges and the owner's cards.
# None (standalone default): only the bridge launched without GATEWAY_INSTANCE does.
OWNS_UNADDRESSED: Callable[[], bool] | None = None
# Host-injected (room) -> bool: whether this lane serves a room id that names no server.
# None (standalone default): the bridge that owns unaddressed nudges does.
SERVES_BARE_ROOM: Callable[[str], bool] | None = None
# Host-injected (path) -> bool: an owner-directed file this lane delivers although it owns no
# unaddressed ones (a worker's lane, its worker's files). None: only `owns_unaddressed` decides.
PROACTIVE_OWN_FILE: Callable[..., bool] | None = None
# Host hook: whether this lane posts a decision card (a HumanRequirement). None: the primary posts every card.
CARD_CLAIM: Callable[[object], bool] | None = None
# Host-injected () -> the worker every task this lane queues is addressed to (`requested_worker`),
# or "". None (standalone default) leaves each task's field as the gateway sent it.
TASK_ADDRESSEE: Callable[[], str] | None = None
# Host-injected (task id, staged file, destination) -> None or a callable run once the file is
# published; a raise is logged and the task is published. None (standalone default) runs nothing.
TASK_PRE_PUBLISH: Callable[[str, Path, Path], "Callable[[], None] | None"] | None = None
# Host-injected () -> the homeserver this lane's connection row names, or "": a secondary lane's
# relay answer on another server is refused. None (standalone default) checks nothing.
LANE_SERVER: Callable[[], str] | None = None
# Host-injected () -> reason or None, asked once right after the poller lease is taken: a reason
# stands this bridge down (exit 75) before it polls. None (standalone default) never stands down.
STAND_DOWN_GATE: Callable[[], "str | None"] | None = None
PROACTIVE_ROUTE_GATE: Callable[[str, str, "str | None"], "str | None"] | None = None
# Host-injected task -> reason or None, asked before a fresh task is queued: a reason settles it
# as a redelivery instead. None queues every fresh task; the standalone default is _own_copies_gate.
TASK_INTAKE_GATE: Callable[[dict], "str | None"] | None = lambda task: _own_copies_gate(task)
# Host-injected words -> None, or act(message id, eligible) -> None (an ordinary message) or the
# line to answer with ("" for none). None (standalone default) offers nothing.
OWNER_DM_COMMAND: Callable[[str], "Callable | None"] | None = None
# Host-injected message id -> whether the host now holds that its answer is recorded; asked before
# that answer is sent, so a message served again after the send is answered with nothing.
OWNER_DM_COMMAND_ANSWERED: Callable[[str], bool] | None = None
_OWNER_DM_COMMAND_KEY = "owner_dm_command"
# The Stop interrupt's switch, set by the loader from the skill's config; off, a stalled attempt
# owes no control task, as before the interrupt existed.
STOP_INTERRUPT = False
# A gate returns INTAKE_DEFER while it would wait on another lane; `defer` makes it answer that at
# once, and `deadline` (monotonic) bounds the whole round's waiting.
INTAKE_DEFER = "\0intake-defer"
_INTAKE_MODE: dict = {"defer": False, "deadline": None}
_INTAKE_ROUND_WAIT_S = 6.0
# A one-pass bridge's intake deadline (monotonic): every relay request, media download and intake
# wait it makes ends by then. None in a long-running bridge.
_PASS: dict = {"deadline": None, "media_deadline": None, "outbound_deadline": None}


def _outbound_spent() -> bool:
    """A one-pass bridge past its outbound deadline starts no new send; what is left waits in the
    outbox for the next pass. A send already started is never cut (a cut send spends an attempt)."""
    end = _PASS["outbound_deadline"]
    return end is not None and time.monotonic() >= end


def _pass_bound(deadline: "float | None") -> "float | None":
    end = _PASS["deadline"]
    return deadline if end is None else end if deadline is None else min(deadline, end)


def _pass_timeout(timeout: float, key: str = "deadline") -> float:
    """`timeout`, cut to what is left of a one-pass bridge's intake; TimeoutError once none is."""
    end = _PASS[key]
    if end is None:
        return timeout
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError("the pass's intake deadline has passed")
    return min(timeout, left)


class _IntakeDeferred(Exception):
    """A fresh task whose intake gate would wait; the round takes it after every sibling's ack."""
# Routing state belongs to the gateway (owner 2026-09-07): the agent row's owner_dm_room is read at
# connect and on a slow cadence and kept while offline; the pinned room is bootstrap, never authority.
_ROUTING: dict = {"owner_dm": "", "persisted": "", "persisted_private": False, "identity": "",
                  "gateway": "", "next": 0.0, "held_logged": 0.0}
ROUTING_REFRESH_S = 300.0
ROUTING_RETRY_S = 30.0
OWNER_PRIVATE = "owner_private"
CURRENT_ROOM = "current_room"
SELECTED_MEMBERS = "selected_members"
SYSTEM = "system"


def _routing_file() -> Path:
    return _STATE / f"owner-routing{_INST_SUFFIX}.json"


def _routing_record(identity: str, gateway_url: str, owner_dm: str, *,
                    private: bool = False, owner: str = "") -> "dict | None":
    """The owner-routing record as persisted: the redacted URL and the keyed binding of the full
    one, never the full URL. None when no binding can be made, so nothing unbound is written.
    `private` only for a room whose membership was checked; a migrated legacy record is not.
    `owner` is the owner that check was made against, kept only beside a checked room."""
    binding = gateway_instance.binding_digest(identity, gateway_url, create=True)
    if not binding:
        return None
    record = {"identity": identity, "gateway": _redact_url(gateway_url), "binding": binding,
              "owner_dm": gateway_instance.owner_room_candidate(owner_dm, identity)}
    if private and owner and record["owner_dm"]:
        record["owner"] = owner
    return {**record, "private": True} if private else record


def _migrate_routing() -> "routing_migrations.Result":
    """The routing state's migrations, on every load: no latch, so what disk still holds (a legacy
    record, a legacy temp still inside its age bound) is handled when it is there."""
    return routing_migrations.migrate_owner_routing(
        _routing_file(), record_for=_routing_record, write=_durable_write,
        log=lambda line: _log_backoff(("owner-routing migration", line), line))


def _load_routing() -> None:
    """Migrate, then rebuild the reading from the disk record, on every load. A gateway reading
    the writer has not committed yet (owner_dm != persisted) is kept until its write commits."""
    _migrate_routing()
    current = (_reenroll_identity(), URL)
    if not _ROUTING["identity"] and not _ROUTING["gateway"]:
        _ROUTING["identity"], _ROUTING["gateway"] = current  # a reading set before any binding adopts this one
    elif (_ROUTING["identity"], _ROUTING["gateway"]) != current:  # re-enrolled: the old reading is not ours
        _ROUTING.update(owner_dm="", persisted="", persisted_private=False, checked_owner="",
                        identity=current[0], gateway=current[1])
    try:
        d = json.loads(_routing_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    # another agent's reading, or this agent's reading from another gateway, authorizes nothing
    bound = isinstance(d, dict) and d.get("identity") == current[0] and bool(d.get("binding")) \
        and hmac.compare_digest(str(d["binding"]).encode("utf-8"),
                                gateway_instance.binding_digest(current[0], URL).encode("utf-8"))
    on_disk = gateway_instance.owner_room_candidate(d.get("owner_dm"), current[0]) if bound else ""
    # unchecked or since found shared: never adopted, and left unequal so the writer overwrites it
    disk = on_disk if d.get("private") is True and on_disk != _ROUTING.get("shared") else ""
    # A reading that came from disk follows the disk; one the writer has not committed yet stays.
    if not _ROUTING["owner_dm"] or not _uncommitted():
        _ROUTING["owner_dm"] = disk
    _ROUTING["persisted"] = on_disk
    _ROUTING["persisted_private"] = d.get("private") is True
    _ROUTING["persisted_owner"] = str(d.get("owner") or "") if on_disk else ""
    if on_disk and d.get("private") is True and d.get("owner"):
        with contextlib.suppress(OSError):  # the first time it is read: this process has not rewritten it yet
            _RECORD_SINCE.setdefault(str(d["owner"]), _routing_file().stat().st_mtime)
    if not _ROUTING.get("checked_owner") and _ROUTING["owner_dm"] and _ROUTING["owner_dm"] == disk:
        _ROUTING["checked_owner"] = _ROUTING["persisted_owner"]  # a reading from disk comes with its owner


def _owners_file() -> Path:
    """The record of whom this bridge's messages were for. Unaddressed messages belong to the install, so the
    connection that delivers them now, whichever it is, reads and writes one record; any other keeps its own."""
    name = "" if owns_unaddressed() else _INST_SUFFIX or ".unnamed"
    return _STATE / "auth" / f"owners-seen{name}.json"  # state/auth/ is kept through resets and restarts


# A slice of the owner scan reads for this long, and the next one waits this long, so the drain is never held longer.
OWNER_SCAN_SLICE_S, OWNER_SCAN_GAP_S = 0.5, 0.5
_OWNER_SCAN: dict = {}
_OWNER_NOTICED: "dict[str, float]" = {}
# When the owner routing record naming an owner was last written, as first read: that owner already was the owner then.
_RECORD_SINCE: "dict[str, float]" = {}
# The person last asked about, and when they took over from another one seen by this process (None: nobody else seen).
_OWNER_TURN: dict = {}
_BEFORE_OWNER = "before-owner"
# The host's answer: (owners of this install's other connections in use, owners of its other connections not in use).
OTHER_OWNERS: "Callable[[], tuple[set, set]] | None" = None


def _sibling_owners() -> "set[str]":
    """The owners of this install's other connections, named by their routing records: no earlier owner."""
    out = set()
    for p in _STATE.glob("owner-routing*.json"):
        if p != _routing_file():
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                out.add(json.loads(p.read_text(encoding="utf-8"))["owner"])
    return out


def _traced_owner(p: Path, item: bool) -> str:
    """The owner an outbox item was made for, or the one a task file's headers name as an owner task; else ""."""
    try:
        if item:
            rec = json.loads(p.read_text(encoding="utf-8"))
            return str((rec.get("made_for") or _payload_binding(rec.get("payload")) or {}).get("owner") or "")
        with p.open(encoding="utf-8", errors="replace") as fh:
            head = local_task_protocol.parse_task_headers_by_layout(fh.read(8192)).headers
    except (OSError, ValueError, AttributeError):
        return ""
    return head.get("user_id", "") if head.get("source") == "ag2space" and head.get("access_tier") == "owner" else ""


def _other_owner(owner: str) -> "bool | None":
    """Whether an owner task or owner outbox item of this install names another person than `owner`, read in
    slices (None until done). A user_id that is not a full address does not count. The owner of another connection in
    use counts too, unless their name is `owner`'s: then it is one person on two servers. Files are listed in the first slice; of a task file only the first 8 KB is read."""
    st = _OWNER_SCAN
    if st.get("owner") != owner:
        tasks = TASKS_DIR / "archive"
        dirs = [(d, False) for d in (TASKS_DIR, tasks, *(tasks / s for s in local_task_protocol.archive_subdirs(tasks)))]
        dirs += [(r / ITEMS_DIR, True) for r in (_proactive_outbox_root(), _delivery_core().backend.root)]
        try:
            live, gone = OTHER_OWNERS() if OTHER_OWNERS is not None else (_sibling_owners(), set())
        except Exception as e:  # noqa: BLE001 - unanswerable: nobody is left out, so more is kept
            _log_backoff(("other-owners", type(e).__name__), f"other connections' owners unknown ({diagnostics.describe(e)})")
            live, gone = set(), set()
        same = {o for o in live if o.split(":", 1)[0] == owner.split(":", 1)[0]}
        st.clear()
        st.update(owner=owner, files=[(p, item) for d, item in dirs for p in sorted(d.glob("*.json" if item else "*.txt"))],
                  i=0, siblings=same, started=time.time(),
                  found=any(_SHAPE_ACCOUNT(o) and o != owner for o in gone | (live - same)), next=0.0)
    if not st["found"] and st["i"] < len(st["files"]) and time.monotonic() >= st["next"]:
        end = time.monotonic() + OWNER_SCAN_SLICE_S
        while st["i"] < len(st["files"]) and not st["found"]:
            who = _traced_owner(*st["files"][st["i"]])
            st["i"] += 1
            st["found"] = bool(_SHAPE_ACCOUNT(who)) and who not in st["siblings"] and who != owner
            if time.monotonic() >= end:
                break
        st["next"] = time.monotonic() + OWNER_SCAN_GAP_S
    return True if st["found"] else (False if st["i"] >= len(st["files"]) else None)


def _keep_damaged_owners() -> bool:
    """Sets the damaged owners record aside under another name; False when that cannot be done."""
    names = (f"{_owners_file().name}.damaged-{time.time_ns() + i}" for i in range(64))
    try:
        aside = undelivered_quarantine.place_as(_owners_file(), _owners_file().parent, names)
    except OSError as e:
        _log(f"owners record is damaged and could not be set aside ({diagnostics.describe(e)}); left as it is")
        return False
    _log(f"owners record was damaged: kept as {aside.name}; rebuilt from the task files and outbox items")
    return True


def _note_owner(owner: str, prior: str = "") -> "tuple[str, float | None]":
    """("set", since) once the latest owner on the record is `owner`. `since` is when it was first recorded, or None
    for the first entry of an install where no other person owned it before: nothing is held then. ("wait", t) when
    that cannot be said (the record cannot be read, set aside or written, or the first scan is not done): a message
    written before t waits. An entry is appended only when `owner` is not the latest, so a person who signs out and
    in again changes nothing; one who returns after another person this process saw, recorded or not, is entered anew.
    The first entry, or one rebuilt after damage, asks whether another person owned the install before: `prior`, the
    routing record's last owner, or its tasks and outbox items."""
    if owner and _OWNER_TURN.get("owner") != owner:
        _OWNER_TURN.update(at=time.time() if _OWNER_TURN else None, owner=owner)
    back = _OWNER_TURN.get("at") if owner else None
    at = _OWNER_NOTICED.setdefault(owner, time.time())  # recorded as of when first noticed, not when written
    try:
        seen = json.loads(_owners_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        seen = []
    except ValueError:
        seen = None
    except OSError:
        return "wait", math.inf
    valid = isinstance(seen, list) and all(isinstance(e, dict) and e.get("owner") for e in seen)
    if not owner or (not valid and not _keep_damaged_owners()):
        return "wait", math.inf
    seen = seen if valid else []
    if seen and seen[-1]["owner"] == owner and (back is None or back <= (seen[-1].get("at") or 0)):
        _OWNER_NOTICED.pop(owner, None)
        return "set", seen[-1].get("at")
    if not seen:
        other = back is not None or bool(prior) and prior != owner or _other_owner(owner)
        if other is None:
            return "wait", _OWNER_SCAN["started"]
        at = min(at, _RECORD_SINCE.get(owner, at)) if other else None
    at = at if back is None else back
    try:
        _owners_file().parent.mkdir(parents=True, exist_ok=True)
        done = _durable_write(_owners_file(), json.dumps(seen + [{"owner": owner, "at": at}]))
    except OSError:
        done = False
    if done:
        _OWNER_SCAN.clear()
        _OWNER_NOTICED.clear()
    return ("set", at) if done else ("wait", math.inf)


def _owner_verdict(owner: str, written: float) -> "str | None":
    """"wait" or "keep" for something written at `written` that would go to `owner`; None to go on. A waiting
    message and a stored card are asked alike."""
    status, since = _note_owner(owner, _ROUTING.get("persisted_owner", ""))
    if status == "wait":
        return "wait" if written < since else None
    return "keep" if isinstance(since, (int, float)) and written < since <= time.time() else None


def _named_time(name: str) -> "float | None":
    """The time in the id part of a proactive file's name (`proactive-<id>.`, `proactive-<word>-<id>.`), when it is
    a plausible one: from 2025 to a day from now."""
    m = re.match(r"proactive-(?:[a-z]+-)*(\d{10,13})\.", name)
    n = int(m[1]) if m else about_task_ts(name) or 0
    t = n / 1000 if n >= 10 ** 12 else n
    return t if 1735689600 <= t <= time.time() + 86400 else None


def _uncommitted() -> bool:
    """The reading differs from the record, or names a room the record has not marked private."""
    return _ROUTING["owner_dm"] != _ROUTING["persisted"] or (
        bool(_ROUTING["owner_dm"]) and not _ROUTING["persisted_private"]) or (
        bool(_ROUTING["owner_dm"]) and bool(_ROUTING.get("checked_owner"))
        and _ROUTING["checked_owner"] != _ROUTING.get("persisted_owner", ""))


def refresh_routing(force: bool = False) -> None:
    """Pull the agent's routing state from the gateway. A failed refresh books a short retry, not the
    window; an answer without a DM (no row, no field) keeps the last reading, which lives on disk.
    A room is the owner DM only while its members are the agent and its owner; a shared room clears it."""
    reenrolled = bool(_ROUTING["identity"] or _ROUTING["gateway"]) and (
        (_reenroll_identity(), URL) != (_ROUTING["identity"], _ROUTING["gateway"]))
    _load_routing()
    force = force or reenrolled
    now = time.time()
    if not force and now < _ROUTING["next"]:
        return
    try:
        owner = _gateway_owner()
    except Exception:  # noqa: BLE001 - offline: the last known owner DM stands
        _ROUTING["next"] = now + ROUTING_RETRY_S
        return
    candidate = _GATEWAY_OWNER_DM_HINT or _ROUTING["owner_dm"]
    private = _owner_dm_is_private(candidate, owner) if candidate else None
    if private is False:
        if now - _ROUTING.get("shared_logged", 0.0) >= ROUTING_REFRESH_S:
            _ROUTING["shared_logged"] = now
            _log(f"owner_dm_room {candidate} has members besides the agent and its owner: not an owner DM")
        _ROUTING["owner_dm"], _ROUTING["shared"], _ROUTING["checked_owner"] = "", candidate, ""
    elif private is True:
        _ROUTING["owner_dm"], _ROUTING["checked_owner"] = candidate, owner
        _note_owner(owner, _ROUTING.get("persisted_owner", ""))
        if _ROUTING.get("shared") == candidate:
            _ROUTING["shared"] = ""
    elif candidate != _ROUTING["owner_dm"]:  # undecided: a new room is not adopted, the checked one stands
        _ROUTING["next"] = now + ROUTING_RETRY_S
        return
    if _uncommitted():  # until durably published, a cleared reading too
        record = _routing_record(_reenroll_identity(), URL, _ROUTING["owner_dm"], private=True,
                                 owner=_ROUTING.get("checked_owner", ""))
        if record is None or not _durable_write(_routing_file(), json.dumps(record)):
            _ROUTING["next"] = now + ROUTING_RETRY_S  # in memory it holds; the write is retried soon
            return
        _ROUTING["persisted"], _ROUTING["persisted_private"] = _ROUTING["owner_dm"], True
        _ROUTING["persisted_owner"] = record.get("owner", "")
    _ROUTING["next"] = now + (ROUTING_REFRESH_S if _ROUTING["owner_dm"] else ROUTING_RETRY_S)


def _held(what: str) -> None:
    """An owner-private message with no owner DM reading is held, and the log says so once per window."""
    now = time.time()
    if now - _ROUTING["held_logged"] >= ROUTING_REFRESH_S:
        _ROUTING["held_logged"] = now
        _log(f"holding {what}: no owner DM reading from the gateway yet (never the pinned room)")


def resolve_destination(audience: str, *, room_id: str | None = None,
                        recipients: list | None = None) -> str | list[str]:
    """The one place an outbound room is chosen. OWNER_PRIVATE is the gateway's owner DM, the last
    reading kept identity-bound on disk across restarts and outages; with no reading it is "" and the
    caller holds the message, never the pinned room. CURRENT_ROOM is the triggering room;
    SELECTED_MEMBERS are explicit recipients (the one list-valued audience); SYSTEM is the
    configured destination. Eligibility is the instance, never the pin: only the primary
    (`owns_unaddressed`) owns unaddressed nudges and projects cards."""
    if audience == OWNER_PRIVATE:
        refresh_routing()
        return _ROUTING["owner_dm"]
    if audience == CURRENT_ROOM:
        return room_id or ""
    if audience == SELECTED_MEMBERS:
        return list(recipients or [])
    if audience == SYSTEM:
        return PROACTIVE_ROOM or ""
    raise ValueError(f"unknown audience {audience!r}")


def owns_unaddressed() -> bool:
    """Whether this bridge is the primary: the host's answer, else launched without GATEWAY_INSTANCE."""
    if OWNS_UNADDRESSED is None:
        return not GATEWAY_INSTANCE
    try:
        return bool(OWNS_UNADDRESSED())
    except Exception as e:  # noqa: BLE001 - an unanswerable host keeps the launch-time rule
        _log_backoff(("owns-unaddressed", type(e).__name__), f"primary check failed ({diagnostics.describe(e)})")
        return not GATEWAY_INSTANCE


def _takes_body(hook) -> bool:
    """Whether the host's own-file hook takes the claimed body beside the path. Read from its signature,
    never from a TypeError: one raised inside the check is a failed check, and the note waits."""
    try:
        params = list(inspect.signature(hook).parameters.values())
    except (TypeError, ValueError):
        return True     # no signature to read: the current two-argument call
    if any(p.kind is p.VAR_POSITIONAL for p in params):
        return True
    return len([p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]) >= 2


def owner_directed_is_mine(path: Path, text: "str | None" = None) -> bool:
    """Whether this lane delivers the owner-directed file `path`: the primary delivers every one
    (`owns_unaddressed`); any other lane only one the host names as its own (PROACTIVE_OWN_FILE).
    `text` is the body already read from a claimed file: its live name is gone while the claim is
    held, so a host that reads the file is given the body instead of a path it cannot open."""
    if owns_unaddressed():
        return True
    if PROACTIVE_OWN_FILE is None:
        return False
    try:
        if text is None or not _takes_body(PROACTIVE_OWN_FILE):
            return bool(PROACTIVE_OWN_FILE(path))
        return bool(PROACTIVE_OWN_FILE(path, text))
    except Exception as e:  # noqa: BLE001 - an unanswerable host keeps the primary-only rule
        _log_backoff(("own-file", type(e).__name__), f"own-file check failed ({diagnostics.describe(e)})")
        return False


def proactive_room() -> str:
    """Owner-directed by default: a proactive message or an owner-private card goes to the owner."""
    return resolve_destination(OWNER_PRIVATE)

# Runtime self-report (#3279 verification layer 3): a host loader may inject
# {build_sha, entrypoint} BEFORE exec'ing this source; standalone stays empty.
RUNTIME_IDENTITY: dict = globals().get("RUNTIME_IDENTITY") or {}
_ENGINE_COUNTS = {"core_confirmed": 0, "legacy_sends": 0}


def _engine_desc() -> str:
    c = _DELIVERY_CORE
    if c is None:
        return "DeliveryCore(unbuilt)"
    return (f"DeliveryCore({type(c.backend).__name__}"
            f"->{type(c.provider).__name__})")
# The ONE auth-header dict shared with long-lived consumers (event channel,
# card poster). They must hold this dict BY REFERENCE (no copy) so a token
_AUTH_HEADERS = {"Authorization": f"Bearer {TOKEN}"}
OUTBOUND_SCAN_S = float(os.environ.get("REMOTE_OUTBOUND_SCAN_S") or "1.0")
# Outbound worker: decouples outbound progress from inbound long-poll
# progress; delivery machinery untouched — owns ONLY lifecycle/scheduling.
_OUTBOUND_WAKE = threading.Event()
_OUTBOUND_STOP = threading.Event()
_INFLIGHT_MUTEX = threading.RLock()
# True when the in-flight restore FAILED rather than finding no file. Both cases
# yield an empty set, but only the second one means "nothing is in flight".
_INFLIGHT_DEGRADED = False
# Same hazard as the in-flight set: these ledgers are read-modify-written by the
# poll loop and the outbound worker, so each load->mutate->write runs under a lock.
_TASK_MEDIA_MUTEX = threading.RLock()
_PENDING_ACK_MUTEX = threading.RLock()
_ACK_FIRST_MUTEX = threading.RLock()


def wake_outbound() -> None:
    """Kick the outbound worker (e.g. right after a local result write)."""
    _OUTBOUND_WAKE.set()


def _outbound_cycle(inflight: "set[str]", first_seen: "dict[str, float]") -> None:
    """One outbound pass: results, proactive, HITL projection, pending acks; each isolated."""
    # tuple(): kept distinct from the drain's test anchor — redundant once
    # the anchor is line-bounded, load-bearing until then.
    for tid in tuple(inflight):
        rfile = RESULTS_DIR / f"{tid}.txt"
        if tid not in first_seen and rfile.exists():
            first_seen[tid] = time.monotonic()
    try:
        _post_ready_results(inflight)
    except Exception as e:  # noqa: BLE001 — failure isolation per cycle
        _log(f"outbound worker: results drain error (isolated): {diagnostics.describe(e)}")
    try:
        _send_watch_notes()
    except Exception as e:  # noqa: BLE001
        _log(f"outbound worker: room-watch notes error (isolated): {diagnostics.describe(e)}")
    try:
        if not _outbound_spent():
            _post_proactive()
    except Exception as e:  # noqa: BLE001
        _log(f"outbound worker: proactive drain error (isolated): {diagnostics.describe(e)}")
    try:
        if not _outbound_spent():
            _project_hitl(log=_log)
    except Exception as e:  # noqa: BLE001
        _log(f"outbound worker: hitl projection error (isolated): {diagnostics.describe(e)}")
    try:
        if not _outbound_spent():
            _retry_pending_acks(inflight)
    except Exception as e:  # noqa: BLE001
        _log(f"outbound worker: pending-ack retry error (isolated): {diagnostics.describe(e)}")
    try:
        _sweep_watched_marks(inflight)
    except Exception as e:  # noqa: BLE001
        _log(f"outbound worker: watched marks error (isolated): {diagnostics.describe(e)}")
    for tid in [t for t in first_seen if t not in inflight]:
        ms = (time.monotonic() - first_seen.pop(tid)) * 1000.0
        _log(f"outbound worker: {tid} seen->retired {ms:.0f}ms (monotonic)")


def _outbound_worker(inflight: "set[str]") -> None:
    first_seen: "dict[str, float]" = {}
    while not _OUTBOUND_STOP.is_set():
        _OUTBOUND_WAKE.wait(OUTBOUND_SCAN_S)
        _OUTBOUND_WAKE.clear()
        if _OUTBOUND_STOP.is_set():
            break                        # graceful: stop taking new items
        _outbound_cycle(inflight, first_seen)


def _start_outbound_worker(inflight: "set[str]") -> threading.Thread:
    t = threading.Thread(target=_outbound_worker, args=(inflight,),
                         name="outbound-worker", daemon=True)
    t.start()
    _log(f"outbound worker started (scan {OUTBOUND_SCAN_S}s + wake-on-kick) — "
         "outbound no longer rides the inbound long-poll")
    return t


OUTBOUND_WATCHER = os.environ.get("REMOTE_OUTBOUND_WATCHER", "auto")  # auto|off


def _start_results_watcher() -> "threading.Thread | None":
    """Advisory wakeups on RESULTS_DIR via inotify or kqueue, never
    delivery state. Correctness stays in the durable drain; the bounded scan
    guarantees progress whenever this thread is degraded or absent."""
    linux = sys.platform == "linux"
    if OUTBOUND_WATCHER == "off" or not (linux or hasattr(select, "kqueue")):
        return None

    def run():
        backoff = 1.0
        while not _OUTBOUND_STOP.is_set():
            fd, kq = -1, None
            try:
                RESULTS_DIR.mkdir(parents=True, exist_ok=True)
                if linux:
                    from ._linux_results_watch import watch
                    watch(RESULTS_DIR, _OUTBOUND_STOP, wake_outbound)
                    backoff = 1.0
                    _OUTBOUND_STOP.wait(backoff)
                    continue
                VNODE_GONE = (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME
                              | select.KQ_NOTE_REVOKE)
                # O_EVTONLY is absent on some supported pythons (Xcode 3.9);
                # kqueue accepts an O_RDONLY fd — it just pins the mount.
                fd = os.open(str(RESULTS_DIR),
                             getattr(os, "O_EVTONLY", os.O_RDONLY))
                kq = select.kqueue()
                kq.control([select.kevent(
                    fd, filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND
                    | VNODE_GONE)], 0, 0)
                backoff = 1.0
                # Full sweep on every (re)registration: files that landed
                # before the watch began are the first sweep's job.
                wake_outbound()
                while not _OUTBOUND_STOP.is_set():
                    events = kq.control(None, 1, 1.0)
                    if not events:
                        continue
                    wake_outbound()
                    if events[0].fflags & VNODE_GONE:
                        # Rate-cap rebuilds like the exception path: a flapping
                        # dir must not spin the register loop.
                        _OUTBOUND_STOP.wait(min(backoff, 30.0))
                        backoff = min(backoff * 2, 30.0)
                        break            # dir vnode gone: rebuild registration
            except Exception as e:  # noqa: BLE001 — degraded, never fatal
                _log(f"results watcher degraded (scan remains the floor): {diagnostics.describe(e)}")
                _OUTBOUND_STOP.wait(min(backoff, 30.0))
                backoff = min(backoff * 2, 30.0)
            finally:
                try:
                    if kq is not None:
                        kq.close()
                finally:
                    if fd >= 0:
                        os.close(fd)

    t = threading.Thread(target=run, name="results-watcher", daemon=True)
    t.start()
    backend = "inotify" if linux else "kqueue"
    _log(f"results watcher started ({backend} doorbell — advisory; scan is the floor)")
    return t


HEARTBEAT_INTERVAL = 60
# A relay without /v1/heartbeat (404/405) is retried on a doubling backoff up to this cap,
# so a broker that deploys or restores the route is picked up without a bridge restart.
HEARTBEAT_UNSUPPORTED_MAX_BACKOFF = 1800.0
# When the gateway lacks /v1/tasks/<id>/ack it returns 404/405; we back off
# instead of hammering it — but only for this cooldown, then retry. A permanent
ACK_UNSUPPORTED_COOLDOWN = int(os.environ.get("REMOTE_ACK_RETRY_COOLDOWN") or "300")
_ack_disabled_until = 0.0   # 0 = enabled; else epoch until which acks are skipped
# Auth-rejection recovery: when the gateway rejects the bearer (401/403 — the
# key was revoked or expired), the historical behavior is an immediate FATAL
TOKEN_FILE = _FOUND.token_file
# A seat that cannot start says why in its status, then waits this long before exiting, so a manager that
# respawns on any exit (launchd KeepAlive, systemd Restart=always) retries it about once a minute, not hot.
SEAT_FATAL_BACKOFF_S = 60
AUTH_RECHECK_INTERVAL = int(os.environ.get("REMOTE_AUTH_RECHECK_INTERVAL") or "30")
# Registry-loss self-claim (backend #595): the code is device-visible only;
# binding requires the owner's concierge approval. Disable: REMOTE_REENROLL=0.
# Does NOT gate _auth_probe() — a token simply being accepted again isn't a relink.
REENROLL_ENABLED = str(os.environ.get("REMOTE_REENROLL", "1")).strip().lower() \
    not in ("0", "false", "no", "off")
REENROLL_PROBE_EVERY = max(1, int(os.environ.get("REMOTE_REENROLL_PROBE_EVERY") or "2"))
REENROLL_CLAIM_RETRY_S = int(os.environ.get("REMOTE_REENROLL_CLAIM_RETRY_S") or "600")
_reenroll_state: dict = {"last_attempt_at": None, "code": None, "claimed_at": None}
# The provision API's answer to a claim for an id its owner deleted (a tombstone): final, never a retry.
AGENT_DELETED_ERROR = "agent_deleted"


def _provision_base() -> str:
    """Gateway base -> provision-api base (…/relay* -> …/api)."""
    return URL.split("/relay")[0].rstrip("/") + "/api"


def _reenroll_identity() -> str:
    """Agent mxid: process env, then the channel .env file — the same fallback
    the token uses (desktop launchers don't export either) — then the durable
    per-host identity enrolment wrote to state/auth/ag2space.json; a launcher's
    pin (agent_identity.PINNED_KEY) leaves only its AGENT_MXID. Re-read per
    call, so an identity that appears mid-episode takes effect without a restart."""
    if not GATEWAY_INSTANCE:
        return agent_identity.resolve(_STATE, _config_from_channel_env)
    return agent_identity.resolve(_STATE, _config_from_channel_env, instance=GATEWAY_INSTANCE,
                                  whoami=_lane_whoami, credential=_lane_credential(), server=_lane_server())


LANE_WHOAMI_RETRY_S = 60.0
_LANE_WHOAMI = {"until": 0.0}


def _lane_credential() -> str:
    """A digest naming this lane's credential (gateway and token), never the token: the lane record
    holds only for the credential it was made with."""
    return hashlib.sha256(f"lane-agent\0{URL}\0{TOKEN}".encode("utf-8", "replace")).hexdigest()[:24]


def _lane_server() -> str:
    if LANE_SERVER is None:
        return ""
    try:
        return str(LANE_SERVER() or "")
    except Exception:  # noqa: BLE001 - an unanswerable host checks nothing
        return ""


def _lane_whoami() -> str:
    """This lane's agent id as its own relay knows its credential (GET /v1/whoami, side-effect free);
    '' when the relay cannot say, and then not asked again for LANE_WHOAMI_RETRY_S: identity is read
    on hot paths. A secondary lane is never the host's primary agent."""
    if time.monotonic() < _LANE_WHOAMI["until"]:
        return ""
    try:
        out = _req("GET", "/v1/whoami", timeout=5)
    except Exception as e:  # noqa: BLE001 - unknown, and said so by the caller
        _log_backoff(("lane-whoami", type(e).__name__), f"lane {GATEWAY_INSTANCE}: whoami failed ({diagnostics.describe(e)})")
        out = None
    v = out.get("agent_mxid") if isinstance(out, dict) else None
    v = v.strip() if isinstance(v, str) else ""
    if not v:
        _LANE_WHOAMI["until"] = time.monotonic() + LANE_WHOAMI_RETRY_S
    return v


def _reenroll_claim() -> None:
    """Best-effort claim: one live code per episode; failed POSTs retry no
    sooner than REENROLL_CLAIM_RETRY_S; never raises into the caller."""
    if not REENROLL_ENABLED or _reenroll_state["code"] or _reenroll_state.get("deleted"):
        return
    last = _reenroll_state["last_attempt_at"]
    # Monotonic: a wall-clock step backward must not suppress claims (review
    # P2); None = never attempted, so a fresh boot claims immediately.
    if last is not None and time.monotonic() - last < REENROLL_CLAIM_RETRY_S:
        return
    agent_id = _reenroll_identity()
    if not agent_id or not TOKEN:
        # No POST issued -> no cadence stamp. The instruction must match what
        # can actually work: file candidates are re-read every cycle, but the
        if not agent_id and os.environ.get(agent_identity.PINNED_KEY):
            _log("reenroll: this bridge's launcher pinned no agent identity, so "
                 "no file or binding supplies one; save the agent's MXID with the "
                 "launcher and RESTART it")
        elif not agent_id:
            pointered = os.environ.get("AG2_DEVICE_ENV") \
                or os.environ.get("CLAUDE_CONFIG_DIR")
            _log("reenroll: agent identity unknown — write "
                 "AGENT_MXID=<agent mxid> into the channel .env; retrying "
                 "(takes effect without restart)" if pointered else
                 "reenroll: agent identity unknown and no channel-env "
                 "pointers (AG2_DEVICE_ENV/CLAUDE_CONFIG_DIR) — set "
                 "AGENT_MXID in the gateway environment and RESTART the "
                 "wrapper/app; holding the connection wait meanwhile")
        else:
            _log("reenroll: no token available — not claiming")
        return
    _reenroll_state["last_attempt_at"] = time.monotonic()
    try:
        with _gateway_call():
            req = urllib.request.Request(
                _provision_base() + "/connect/reenroll",
                data=json.dumps({"agent_id": agent_id, "bearer": TOKEN}).encode(),
                # The prod edge 403s urllib's default UA — same contract as _req().
                headers={"Content-Type": "application/json",
                         "User-Agent": "sutando-gateway-client/1.0"}, method="POST")
            with gateway_instance.urlopen(req, timeout=20) as r:
                body = json.loads(r.read() or b"{}")
        code = diagnostics.code_field(body.get("approval_code"), URL) or ""
        if body.get("pending") and code:
            _reenroll_state["code"] = code
            _reenroll_state["claimed_at"] = int(time.time())
            _reenroll_state.pop("refused", None)
            _log("RELINK PENDING — this agent's server-side registration was "
                 f"lost. RELINK CODE: {code} — the owner approves by DMing the "
                 f"concierge: relink approve {code}")
        else:
            _log("reenroll: claim not parked (the answer carries no usable approval code)")
    except urllib.error.HTTPError as e:
        if redirected(e.code):      # not the server's word on the claim; an earlier refusal stands
            _log(f"reenroll: the claim was redirected (HTTP {e.code}), so it may not have arrived — retrying")
            return
        raw = _http_error_body(e)
        try:
            err = json.loads(raw).get("error")
        except Exception:  # noqa: BLE001 — a non-JSON body still records the status
            err = None
        # The body is the gateway's free text: only an error name that is a safe token leaves here.
        err = diagnostics.code_field(err, URL)
        _reenroll_state["refused"] = {"status": e.code, "error": err, "at": int(time.time())}
        _log(f"reenroll: claim refused HTTP {e.code}" + (f" ({err})" if err else ""))
        if e.code == 410 and err == AGENT_DELETED_ERROR:
            _reenroll_state["deleted"] = {"at": int(time.time()), "agent_id": agent_id}
    except Exception as e:  # noqa: BLE001 — recovery must never crash the loop
        _log(f"reenroll: claim failed: {diagnostics.describe(e)}")


def _reenroll_clear(recovered: bool = False) -> None:
    """End the episode; recovered=True (probe-success path only) leaves the
    explicit terminal — disappearance alone must never read as success."""
    was_pending = bool(_reenroll_state.get("code"))
    prior_attempt = _reenroll_state.get("last_attempt_at")
    _reenroll_state.update({"last_attempt_at": None, "code": None, "claimed_at": None})
    _reenroll_state.pop("refused", None)
    _reenroll_state.pop("deleted", None)
    _reenroll_state.pop("credential", None)
    if not was_pending:
        # No claim was granted this episode — preserve its cadence, or a
        # probe-only resume lets every future episode re-claim immediately.
        _reenroll_state["last_attempt_at"] = prior_attempt
    if recovered and was_pending:
        _reenroll_state["recovered_at"] = int(time.time())
    else:
        _reenroll_state.pop("recovered_at", None)


def _auth_probe() -> bool:
    """True ONLY on a successful authed response — an error proves nothing
    about auth, so every failure keeps waiting."""
    try:
        _req("GET", "/v1/agents", timeout=15)
        return True
    except Exception:  # noqa: BLE001
        return False
_heartbeat_retry_at = 0.0  # 0 = enabled; else epoch before which heartbeats are skipped
_heartbeat_backoff = 0.0
_last_heartbeat_at = 0.0
_last_core_health: "dict | None" = None

# Opaque, 1-256 chars as the ui_* tools accept it; no whitespace or control characters,
# so it stays one header line. Anything else is dropped.
_UI_ORIGIN_RE = re.compile(r"[^\s\x00-\x1f\x7f]{1,256}")
_TASK_FIELDS = ("id", "timestamp", "session_scope",
                # Both ahead of "task": the safe parser stops at the body, so a
                # field written below it is invisible to every task-last reader.
                "requested_worker", "priority",
                # A card click already recorded in the HITL store, passed on for the turn it
                # causes: the core answers [no-send] and lets its Stop hook do the work.
                "hitl_click",
                # Which worker-picker button was pressed. Above "task" for the same
                # reason: the host reads it with the safe parser.
                "picker_command", "picker_args",
                # Also above "task": these carry the picker's authorization, and a
                # task-last reader cannot see a field written below the body.
                "source", "channel_id", "task_id", "execution_generation",
                # Declares the task-mid shape (one-line body, writer-owned trailer) so a
                # verified reader may trust the lines below task:. Above it: a body cannot claim it.
                "task_layout",
                # The broker's word that the message mentioned the owner, not this agent.
                # Above "task" so the strict parser reads it and a body cannot claim it.
                "owner_mentioned",
                # The platform's word on whether this message may be answered in its room.
                "watch_mode", "room_watch", "sender_may_ask",
                # Who asked a relay task; its user_id is the account it runs for. Above "task"
                # so the strict parser reads it, and the dedup fold checks it.
                "asked_by",
                # Commons hook-fire / Summon contexts, each one JSON line. Above "task":
                # the agent's safe parser must see which hook or row change it serves.
                "hook",
                "summon",
                # AgentTrigger context, above "task" so the strict parser reads it: the event
                # behind this task, its idempotency id and the playbook it names.
                "event_type", "agent_trigger_id", "playbook",
                # The guided-setup run behind an onboarding trigger, one JSON line (_CONTEXT_HEADER_KEYS).
                "onboarding",
                # The agent an agent_setup.linked trigger is about, one JSON line (_CONTEXT_HEADER_KEYS).
                "agent_setup",
                # The UI-control handle, present only when the owner's message was stamped.
                # Above "task" so the strict parser reads it and a body cannot claim it.
                "ui_origin",
                # A card click's `space.ag2.card_click`, one JSON line (branch below). Above "task" so a
                # body cannot claim it; the agent acts on a card command only with it.
                "card_click",
                # The edited original's event id (the broker's replaces_event_id) and the edit's own
                # time, both by the branch below. Above "task": a body cannot claim either.
                "edit_of", "edit_ts",
                # The broker's mention and thread facts (true|false branch below). Above "task" so
                # any engine's strict parser reads them and a body cannot claim them.
                "mentions", "mentions_you", "replied_to", "replied_to_you",
                "thread_starter", "you_in_thread",
                # The broker's reply, thread and roster context (room_members is capped; the count
                # is the true total; room_agent_members lists every agent member). Above "task" for the same reason as the facts above.
                "reply_to_me", "reply_to_sender", "addressed_to", "addressed_via",
                # Ingress only: the backend inherits the route by task id, so a
                # reply echoing these back could name a thread it was not asked in.
                "thread_root", "source_room_id",
                "room_agent_members", "room_members", "room_member_count", "channel_kind",
                # The broker's agent-chain run for an agent-sent message (branch below).
                "agent_chain_run",
                # Where the message was sent from: every `sent_*` field (branch below). Above "task":
                # a body cannot claim them.
                "sent_from", "sent_browser",
                "task",
                # Context enrichment (AG2 broker writer side): human room/sender
                # names + reply reference. Serialized only when the gateway sends
                "room_name", "sender_name", "reply_to_event",
                "source_message_id", "user_id", "interaction_type",
                # Platform-signed metadata pointer — serialized as a one-line
                # JSON header by a dedicated branch below (dict, not scalar).
                "platform_card",
                # A room question this agent is asked: one line of quoted room data (branch below).
                "room_question")

# Which engine-specific prelude an owner task carries: "sutando" (default) or "none" for an
# engine without Sutando's skills. Anything else keeps the default, so a typo never drops it.
_TASK_PRELUDE_RAW = str(os.environ.get("SPARROW_TASK_PRELUDE") or "").strip().lower()
TASK_PRELUDE = "none" if _TASK_PRELUDE_RAW == "none" else "sutando"

# The apps the server may name as the one a message was sent from.
SENT_FROM = ("web", "desktop", "iphone")


# Every other `sent_*` field the server names is written if its value fits; a new one needs no release.
_SENT_KEY = re.compile(r"sent_[a-z]{1,16}").fullmatch
_SENT_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,31}").fullmatch
_SENT_OTHERS_MAX = 5
_SENT_SHAPES = {"sent_app": re.compile(r"[A-Za-z][A-Za-z0-9 .]{0,31}").fullmatch,
                "sent_version": re.compile(r"[0-9]{1,4}(?:\.[0-9]{1,6}){0,3}").fullmatch,
                "sent_build": re.compile(r"[0-9]{1,10}").fullmatch}


def _sent_lines(task: dict) -> list:
    """The `sent_*` facts beyond `sent_from` and `sent_browser`: the shaped ones, then a few others."""
    named = [k for k in _SENT_SHAPES if k in task]
    # A header another part of the platform already owns is never written from here.
    other = sorted(k for k in task if isinstance(k, str) and _SENT_KEY(k) and k not in _SENT_SHAPES
                   and k not in local_task_protocol.KNOWN_HEADER_KEYS)
    fits = [k for k in other if isinstance(task[k], str) and _SENT_VALUE(task[k])][:_SENT_OTHERS_MAX]
    named = [k for k in named if isinstance(task[k], str) and _SENT_SHAPES[k](task[k])]
    return [f"{k}: {task[k]}" for k in named + fits]


def _sent_browser(value) -> bool:
    """Whether the browser the server names is one plain word; the list of words is the server's."""
    return isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,31}", value) is not None


# A card click's bounds: the card id as the backend forwards it, the action as the client caps a reply.
_CARD_CLICK_MAX = {"card_id": 200, "action": 1000}


def _click_usable(click) -> bool:
    """Whether a served card click has the shape and bounds the task file passes on."""
    return isinstance(click, dict) and all(isinstance(click.get(k), str) and click[k].strip()
                                           and len(click[k]) <= limit for k, limit in _CARD_CLICK_MAX.items())


# platform_card passes through with exactly these subkeys — a signed pointer
# {card_url, card_sha256, sig, key_id, alg} to the platform's canonical agent
_PLATFORM_CARD_KEYS = ("card_url", "card_sha256", "sig", "key_id", "alg")

# A structured context is written only when it names what it is the context of.
_CONTEXT_HEADER_KEYS = {
    "hook": ("hook_id", "fire_id", "caused_by"),
    "summon": ("task_id", "caused_by", "room_id", "database", "row_id"),
    "onboarding": ("run_id",),
    "agent_setup": ("agent_id",),
}
# Over this the header is dropped whole: a truncated JSON line would not parse.
_CONTEXT_HEADER_MAX_BYTES = 16 * 1024


def _context_header(name: str, value) -> "str | None":
    """`name: {compact json}` for a well-formed context object, else None."""
    if not isinstance(value, dict) or not all(
            isinstance(value.get(k), str) and value[k] for k in _CONTEXT_HEADER_KEYS[name]):
        return None
    line = f"{name}: {json.dumps(value, separators=(',', ':'), default=str)}"
    if len(line.encode("utf-8")) > _CONTEXT_HEADER_MAX_BYTES:
        _log(f"[{name}] context header over {_CONTEXT_HEADER_MAX_BYTES} bytes; omitted")
        return None
    return line

# Remote values outside the shared vocabulary degrade to "message" rather than passing through.
_INTERACTION_TYPES = local_task_protocol.INTERACTION_TYPES
# A value its sanitizer refuses is dropped: an unknown event or a non-token id never reaches the core.
_TRIGGER_SANITIZERS = {"event_type": agent_triggers.event_type_value,
                       "agent_trigger_id": agent_triggers.trigger_id_value,
                       "playbook": agent_triggers.playbook_value}

# Effective access is the lower of the broker-attested tier and the local cap.
# Unset local policy defaults to owner; invalid values fail closed to guest.
LOCAL_TIER = local_task_protocol.canonical_access_tier(
    _env_compat("REMOTE_TASK_TIER", "AG2_REMOTE_TIER") or "owner")
if LOCAL_TIER not in ("owner", "team", "guest"):
    LOCAL_TIER = "guest"


# A local per-sender map can only cap the broker tier; unlisted senders use LOCAL_TIER.
# Cache identity includes mtime, size, and inode so revocations take effect promptly.
_ACCESS_PATH_LOGGED = None


def _ag2space_access_path():
    """Resolve the map only from the launcher-provided active config.
    The desktop .env pointer wins over the config-root fallback."""
    device_env = os.environ.get("AG2_DEVICE_ENV")
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if device_env:
        channel_dir = os.path.dirname(
            os.path.abspath(os.path.expanduser(device_env))
        )
        path = os.path.join(channel_dir, "access.json")
    elif config_dir:
        path = os.path.join(
            os.path.abspath(os.path.expanduser(config_dir)),
            "channels",
            CHANNEL_DIR,
            "access.json",
        )
    else:
        path = ""

    global _ACCESS_PATH_LOGGED
    if path != _ACCESS_PATH_LOGGED:
        detail = path or "disabled (no AG2_DEVICE_ENV or CLAUDE_CONFIG_DIR)"
        print(
            f"[remote-gateway-bridge] access tier map path: {detail}",
            file=sys.stderr,
            flush=True,
        )
        _ACCESS_PATH_LOGGED = path
    return path


# Known tier vocabulary and privilege ordering. `_tier_for` uses this ordering
# to choose the lower of the broker-attested tier and the local cap.
_TIER_RANK = {"guest": 0, "team": 1, "owner": 2}


def _normalized_tier(value):
    tier = local_task_protocol.canonical_access_tier(value)
    return tier if tier in _TIER_RANK else "guest"

_TIER_MAP_CACHE = {"path": None, "ident": None, "map": {}}


def _has_above_local(cached) -> bool:
    """True if the cached map grants anyone a tier ABOVE this node's LOCAL_TIER."""
    local_rank = _TIER_RANK.get(LOCAL_TIER, _TIER_RANK["owner"])
    return any(_TIER_RANK.get(v, 0) > local_rank for v in cached.values())


def _stale_safe(cached):
    """Keep stale caps at or below LOCAL_TIER and drop stale privilege grants.
    Transient demotion is safer than retaining a possibly revoked escalation."""
    local_rank = _TIER_RANK.get(LOCAL_TIER, _TIER_RANK["owner"])
    return {k: v for k, v in cached.items() if _TIER_RANK.get(v, 0) <= local_rank}

# Durable on-disk backup of the last-known-good tierMap, under state/auth/ — the
# cleanup-exempt per-host install-state dir (per CLAUDE.md; never wiped by
_TIER_MAP_BACKUP_FILE = _STATE / "auth" / "ag2space-tiermap-backup.json"


def _validate_tier_map(raw):
    """Coerce a raw {who: tier} dict to a validated {mxid: tier} map (drops any
    entry whose value isn't a recognised tier or whose key isn't a str).

    The accepted set MUST match the live reader's; a tier this drops is a
    down-tier silently lost on restore."""
    tm = {}
    if isinstance(raw, dict):
        for who, tier in raw.items():
            t = local_task_protocol.canonical_access_tier(tier)
            if isinstance(who, str) and t in _TIER_RANK:
                tm[who.strip()] = t
    return tm


def _backup_tier_map_to_disk(tm):
    """Persist the tierMap to the durable backup after a SUCCESSFUL parse of
    access.json. Validates STRUCTURE, not emptiness: a well-formed EMPTY map is a
    legitimate owner state (they removed every down-tier), so it IS persisted and
    a later restart restores *that* — not a stale @rick. The good copy is never
    overwritten by a wipe because a wipe/corrupt access.json never reaches here —
    _load_tier_map() returns on the read error before calling this. Born 0600
    (created already-restricted, never written-at-umask-then-narrowed — the backup
    holds the same authorization data as access.json, so a world-readable copy,
    even for the write window, would be a new exposure introduced by the fix).
    Atomic via per-PID tmp +
    os.replace; best-effort — a backup failure must never break tier resolution
    (mirrors the slack allowlist backup, cd5c5db1 / #2163).

    CHOSEN TRADEOFF (#2354 review): the good copy is preserved by entering the
    caller's safe branch on a PARSE failure, not on "the map looks empty". So a
    zero-byte or truncated access.json (the likely wipe shapes) preserves the
    backup, but a writer that rewrites access.json as VALID JSON with no
    `tierMap` key (or `tierMap: {}`) DOES clear it — byte-identical in effect to
    a deliberate clear. This is unavoidable: "an owner's empty map must persist"
    and "an empty map must never overwrite the backup" are the SAME input; you
    cannot satisfy both by shape alone. A shape-independent fix would require
    PROVENANCE (a generation counter or writer identity), out of scope here. A
    cleared backup after such a write is therefore BY DESIGN, not a bug."""
    if not isinstance(tm, dict):
        return
    try:
        # Create state/auth/ owner-only (0700). It holds only 0600 secrets, so
        # don't rely on the parent's incidental mode: macOS ~/Library/Application
        _TIER_MAP_BACKUP_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = _TIER_MAP_BACKUP_FILE.with_name(
            f"{_TIER_MAP_BACKUP_FILE.name}.{os.getpid()}.tmp"
        )
        payload = json.dumps(tm, indent=2, sort_keys=True) + "\n"
        # Born 0600, NOT written-at-umask-then-chmod'd. A write_text()+os.chmod()
        # sequence leaves a window where the tmp holds the same authorization data
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            if hasattr(os, "fchmod"):
                os.fchmod(fh.fileno(), 0o600)
            fh.write(payload)
        os.replace(tmp, _TIER_MAP_BACKUP_FILE)
    except Exception:
        pass


def _restore_tier_map_from_disk():
    """Return the last durable-backed tierMap, or {} if absent/unreadable/invalid."""
    try:
        raw = json.loads(_TIER_MAP_BACKUP_FILE.read_text())
    except Exception:
        return {}
    return _validate_tier_map(raw)


def _last_known_tier_map(path):
    """The floor returned when access.json is unreadable: the in-memory
    last-known-good if the process has one, else the durable on-disk backup (so a
    wipe+restart restores the down-tier floor instead of failing OPEN to {}).

    Two constraints inherited from the live reader, both load-bearing:
    the backup is NOT restored across a config-path switch (it would reintroduce
    the cross-install trust leak the path check exists to prevent), and whatever
    is returned goes through _stale_safe so a stale grant ABOVE LOCAL_TIER is
    dropped rather than resurrected from disk."""
    # A cold process has NO prior path — that is not a switch, and treating it as
    # one refuses the backup on the first request, the exact window this closes.
    if _TIER_MAP_CACHE["path"] is not None and path != _TIER_MAP_CACHE["path"]:
        _TIER_MAP_CACHE["path"], _TIER_MAP_CACHE["ident"], _TIER_MAP_CACHE["map"] = (
            path, None, {})
        return {}
    _TIER_MAP_CACHE["path"] = path
    if _TIER_MAP_CACHE["map"]:
        return _stale_safe(_TIER_MAP_CACHE["map"])
    backup = _restore_tier_map_from_disk()
    if backup:
        _TIER_MAP_CACHE["map"] = backup
    return _stale_safe(_TIER_MAP_CACHE["map"])


def _load_tier_map():
    """Preserve safe caps on same-path faults, but never across path switches.
    An absent launcher config explicitly clears the cache.

    A fault on the SAME path falls back to the durable on-disk backup when the
    process is cold, so a wipe + restart restores the down-tier floor instead of
    failing OPEN to {}; see _last_known_tier_map for the path/stale constraints."""
    path = _ag2space_access_path()
    if not path:
        _TIER_MAP_CACHE["path"], _TIER_MAP_CACHE["ident"], _TIER_MAP_CACHE["map"] = (
            path,
            None,
            {},
        )
        return {}
    try:
        st = os.stat(path)
    except OSError:
        # Keep last-known-good only for the same configured path. Carrying a
        # map across a path switch would leak trust decisions between installs.
        return _last_known_tier_map(path)
    # Size and inode supplement nanosecond mtime so same-timestamp rewrites are detected.
    ident = (st.st_mtime_ns, st.st_size, st.st_ino)
    # Re-read while an above-default grant is cached so revocation cannot be masked.
    if (
        path == _TIER_MAP_CACHE["path"]
        and ident == _TIER_MAP_CACHE["ident"]
        and not _has_above_local(_TIER_MAP_CACHE["map"])
    ):
        # File present and UNCHANGED — this cache is current, not stale. Return it
        # verbatim: projecting here would drop a legitimate up-tier on every call.
        return _TIER_MAP_CACHE["map"]
    try:
        with open(path) as f:
            raw = (json.load(f) or {}).get("tierMap") or {}
        tm = _validate_tier_map(raw)
    except Exception:
        # As above, fail closed across config switches but retain the same
        # path's safe caps for a malformed or mid-write file.
        return _last_known_tier_map(path)
    _TIER_MAP_CACHE["path"], _TIER_MAP_CACHE["ident"], _TIER_MAP_CACHE["map"] = (
        path,
        ident,
        tm,
    )
    _backup_tier_map_to_disk(tm)  # refresh durable copy for a future wipe+restart
    return tm


def _tier_for(user_id, attested_tier=None):
    """Return the lower of broker-attested access and the local sender cap.
    Missing or invalid broker tiers resolve to guest."""
    wire = _normalized_tier(attested_tier)
    local = _normalized_tier(LOCAL_TIER)
    uid = (user_id or "").strip()
    if uid:
        mapped = _load_tier_map().get(uid)
        if mapped is not None:
            local = _normalized_tier(mapped)
    return wire if _TIER_RANK[wire] <= _TIER_RANK[local] else local


# ── inbound media fetch (owner screenshots, file uploads) ────────────────────
# A gateway can hand the task body a media MARKER instead of raw bytes:
MEDIA_MARKER_TAG = re.sub(r"[^A-Za-z0-9_-]", "",
                          os.environ.get("REMOTE_MEDIA_MARKER") or "remote-media")
# AG2 Space's gateway tag: seat bridges set no REMOTE_MEDIA_MARKER, so unset it is resolved too (a live
# Antigravity turn got the raw URL, 2026-11-21); an explicit REMOTE_MEDIA_MARKER is the only tag.
AG2_MEDIA_MARKER_TAG = "ag2space-media"
MEDIA_MARKER_TAGS = ((MEDIA_MARKER_TAG,) if os.environ.get("REMOTE_MEDIA_MARKER")
                     else (MEDIA_MARKER_TAG, AG2_MEDIA_MARKER_TAG))
MEDIA_MARKER_RE = re.compile(r"\[(?:" + "|".join(map(re.escape, MEDIA_MARKER_TAGS)) + r"):([^\]]*)\]")

HS_MEDIA_TOKEN = _FOUND.media_token
diagnostics.register_secret(HS_MEDIA_TOKEN)
# The homeserver token is attached ONLY to media URLs on this exact origin
# (scheme+host+port). Without it configured, Matrix media URLs are never
HS_MEDIA_ORIGIN = (os.environ.get("REMOTE_MEDIA_HS_ORIGIN") or "").rstrip("/")
MEDIA_DIR = Path(os.environ.get("REMOTE_MEDIA_DIR") or str(_STATE / "remote-media"))
MAX_MEDIA_BYTES = int(os.environ.get("REMOTE_MEDIA_MAX_BYTES") or str(25 * 1024 * 1024))
# How many markers one task may make us download (its own and the replied-to message's together).
MAX_MEDIA_PER_TASK = 10
_EXT_BY_MIME = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg",
    "image/gif": ".gif", "image/webp": ".webp", "image/svg+xml": ".svg",
    "application/pdf": ".pdf",
}

# Bridges-as-siblings: discord/telegram/slack bridges write
# `state/last-owner-activity.json` whenever the owner messages them, so the
OWNER_ACTIVITY_FILE = _STATE / "last-owner-activity.json"  # sutando-only; harmless if unused


# Blocker (review 2026-06-13): the gateway is untrusted, so a task `id` flows
# into filesystem paths (task write + result read-back/POST). Reject anything
_TID_RE = local_task_protocol.BROKER_ID_RE


def _valid_tid(tid: str) -> bool:
    return local_task_protocol.valid_broker_id(tid)


def _one_line(value) -> str:
    """Header-safe single-line value: CR/LF stripped so a gateway-controlled
    field can't inject extra `key: value` lines (e.g. forge a second
    access_tier). Applied to every field — task content is single-line in
    practice and a stray newline only ever indicates an injection attempt.

    Load-bearing: this producer does no body defanging, so the flatten is the
    only thing stopping a field from forging a registered header line.

    Folds on str.splitlines()' own set, not on CR/LF: readers split with
    splitlines(), so any narrower set leaves a separator that is one line to
    the writer and two to the reader."""
    return " ".join(str(value).splitlines())


def _redact_url(value: str) -> str:
    """Scheme+host+path only — drop userinfo, query, and fragment before a URL
    is persisted. `gateway-status.json` lives under `state/` (which vault-syncs),
    so a gateway configured with `user:pass@` userinfo or a `?token=` query param
    must not land there in plaintext. Fails closed to a placeholder on any parse
    failure (never the raw value, never raise from a best-effort status write)."""
    return gateway_credentials.redact_url(value)


class _NeverFatalStream:
    """Logging must never take the poll loop down.

    Mirrors the merged `src/discord-bridge.py` fix (#2856). This package is
    standalone (`dependencies = []`, imports nothing from sutando's `src/`), so
    the guard is local by necessity rather than duplicated policy.

    The loop's own `except Exception  # keep the loop alive` cannot help here:
    every handler calls `_log()` first, so a `BrokenPipeError` from that print
    is raised *inside* the handler and escapes it. Stdout is a pipe whenever the
    launcher pipes to `tee`, which is how this bridge runs today.

    Swallow ONLY OSError (the EPIPE/EBADF class); anything else still propagates
    so real bugs are not masked.
    """

    __slots__ = ("_stream",)

    def __init__(self, stream):
        self._stream = stream

    def write(self, data):
        try:
            return self._stream.write(data)
        except OSError:
            # Report the write as accepted: callers must not branch on it.
            return len(data)

    def flush(self):
        try:
            self._stream.flush()
        except OSError:
            pass

    def __getattr__(self, name):
        return getattr(self._stream, name)


sys.stdout = _NeverFatalStream(sys.stdout)
sys.stderr = _NeverFatalStream(sys.stderr)


def _escape_unprintable_output() -> None:
    """A log line may name what stdout's code page has no character for: write that escaped, never raise."""
    if getattr(sys.stdout, "errors", None) == "strict" and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(errors="backslashreplace")
        except (OSError, ValueError):
            pass  # a full or closed output stays as it is: the bridge starts without it


def _log(msg: str) -> None:
    safe = diagnostics.scrub(gateway_credentials.redact_text(msg, globals().get("URL") or ""))
    line = f"[remote-gateway-bridge] {safe}"
    try:
        print(line, flush=True)
    except (OSError, ValueError):
        pass  # a line that can't be written never stops the message it is about
    _append_log_file(line)


def _log_unprinted(msg: str) -> None:
    """A line for the log alone, from code that also runs inside commands whose stdout is their answer. Under a
    supervisor stdout is the log."""
    if _LAUNCHED_VIA == "supervised":
        _log(msg)
    else:
        _append_log_file(f"[remote-gateway-bridge] {diagnostics.scrub(gateway_credentials.redact_text(msg, URL))}")


def _append_log_file(line: str) -> None:
    if _LAUNCHED_VIA == "supervised":
        return  # stdout already persisted by the supervisor's redirect
    try:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            if _LOG_FILE.stat().st_size > _LOG_MAX_BYTES:
                _LOG_FILE.replace(_LOG_FILE.with_suffix(".log.1"))
        except FileNotFoundError:
            pass
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(_LOG_FILE, "a") as f:
            f.write(f"{stamp} {line}\n")
    except Exception:  # noqa: BLE001 — logging must never break the bridge
        pass


_REQ_TIMEOUT_S = 35
_ROOM_POST_TIMEOUT_S = 20
_PROACTIVE_POST_TIMEOUT_S = 15
_UPLOAD_TIMEOUT_S = 60
_ACK_TIMEOUT_S = 10
# The longest single request the outbound worker can be waiting on; a stop that
# returns sooner can kill an accepted send whose response is still on the way.
_OUTBOUND_SEND_TIMEOUT_S = max(_REQ_TIMEOUT_S, _ROOM_POST_TIMEOUT_S,
                               _PROACTIVE_POST_TIMEOUT_S, _UPLOAD_TIMEOUT_S, _ACK_TIMEOUT_S)

# urllib wraps only the send in URLError; a socket closed after it raises http.client's
# errors bare (RemoteDisconnected is a ConnectionResetError), and those are outages too.
_NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionResetError,
                   http.client.IncompleteRead)


# When any request to the relay last got an answer; a stuck task poll is only
# told apart from an outage by other requests still succeeding.
_LAST_REQ_OK = {"at": 0.0}


@contextlib.contextmanager
def _gateway_call():
    """Every call that receives the gateway URL runs inside this: what it raises carries only
    its type, the redacted gateway and an HTTP status, so no caller can log or persist the URL."""
    with gateway_instance.gateway_call(URL):
        yield


# The last response's status and edge headers, per thread, for the poll's anomaly line.
_RESP_META = threading.local()


def _read_by(resp, deadline: "float | None", limit: "int | None" = None) -> bytes:
    """The body, read in chunks against a wall-clock deadline: urllib's timeout bounds each
    socket operation, so a body that drips in could otherwise run on past it. With `limit`, it
    returns once that many bytes are in (a caller's size cap reads cap + 1). With no deadline, urllib's
    timeout alone bounds it."""
    chunks, size = [], 0
    while limit is None or size < limit:
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 0:
            raise TimeoutError("response body still arriving at its deadline")
        # Looked up each pass: the response drops its socket once the last byte is read.
        sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
        if sock is not None and left is not None:
            with contextlib.suppress(OSError):
                sock.settimeout(left)
        # read1 returns what one socket read gave; read(n) would wait for all n bytes.
        try:
            chunk = (resp.read1 if hasattr(resp, "read1") else resp.read)(4096)
        except http.client.IncompleteRead as e:  # a chunked body: it names only its last read
            raise http.client.IncompleteRead(b"".join(chunks) + e.partial, e.expected) from None
        if not chunk:
            # read1 ends with b"" when the deadline's shutdown cuts the socket, and when the peer
            # hangs up early: neither is a whole body, which a short read would otherwise pass for.
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("response body still arriving at its deadline")
            if getattr(resp, "length", None):
                raise http.client.IncompleteRead(b"".join(chunks), resp.length)
            return b"".join(chunks)
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


@_GATEWAY_TIMINGS.requests
def _req(method: str, path: str, payload: dict | None = None, timeout: int = _REQ_TIMEOUT_S,
         deadline: "float | None" = None, operation_id: "str | None" = None, origin: bool = False):
    """One authenticated HTTP request. Returns parsed JSON (or {} for empty). With
    `deadline` (time.monotonic()), the whole request must finish by then. `operation_id` is a
    claimed effect's idempotency key, the same on every retry of it."""
    task_attempts.assert_unlocked(f"{method} {path}")
    deadline = _pass_bound(deadline)
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("request deadline already passed")
    with _gateway_call():
        data = json.dumps(payload).encode() if payload is not None else None
        base = urllib.parse.urlunsplit((*urllib.parse.urlsplit(URL)[:2], "", "", "")) if origin else URL
        req = urllib.request.Request(f"{base}{path}", data=data, method=method)
        generation = _TOKEN_GENERATION
        req.add_header("Authorization", f"Bearer {TOKEN}")
        req.add_header("Accept", "application/json")
        # CloudFlare bot-fight (error 1010) rejects python-urllib's default
        # User-Agent with a 403; send an explicit client UA so the gateway's edge
        req.add_header("User-Agent", "sutando-gateway-client/1.0")
        if operation_id:
            req.add_header("Idempotency-Key", operation_id)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if deadline is None:
            try:
                opened = gateway_instance.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as e:
                _log_filter_page(method, path, e)
                raise
            with opened as resp:
                # read() forgets the piece of a chunk it had when the connection ended; the log names every byte.
                return _whole_reply(path, resp, (lambda: _read_by(resp, None)) if getattr(resp, "chunked", None) is True
                                    else resp.read)
        challenge = None
        if (POLL_INTAKE_OWNER and method == "GET" and path.startswith("/v1/tasks?wait=")
                and not origin and req.type == "https"):
            challenge = poll_owner.Challenge(req, (generation, _lane_credential()))
        # Every phase shares the deadline: each step gets the budget left, and a timer shuts
        # every socket made (the wrapped TLS one included) to end a blocked read.
        socks: "list[socket.socket]" = []
        Http, Https = _deadline_handlers(deadline, timeout, socks, http.client.HTTPConnection,
                                         http.client.HTTPSConnection)
        cut = threading.Timer(max(0.0, deadline - time.monotonic()), _shut_sockets, (socks,))
        cut.daemon = True
        cut.start()
        try:
            try:
                opened = urllib.request.build_opener(Http, Https, gateway_instance.SameHostRedirects).open(
                    req, timeout=timeout)
            except urllib.error.HTTPError as e:
                # A buffer, not bytes: gateway_call's scrub keeps objects and empties bytes.
                try:
                    e.sparrow_body = io.BytesIO(e.read() or b"")
                except Exception:  # noqa: BLE001 - a cut or broken error body reads as empty
                    e.sparrow_body = io.BytesIO()
                with contextlib.suppress(Exception):
                    e.close()  # its body is buffered: the connection is released now, not at GC
                _log_filter_page(method, path, e)
                raise
            with opened as resp:
                reply = _whole_reply(path, resp, lambda: _read_by(resp, deadline))
                return challenge.bind(resp, reply) if challenge else reply
        except (OSError, http.client.HTTPException) as e:
            if time.monotonic() >= deadline and not isinstance(e, urllib.error.HTTPError):
                raise TimeoutError("request still unfinished at its deadline") from None
            raise
        finally:
            cut.cancel()


_CF_RAY_RE = re.compile(r"[0-9a-f]{8,32}(?:-[A-Z]{3})?")


def _cf_ray(e: urllib.error.HTTPError) -> str:
    ray = str((e.headers or {}).get("CF-RAY") or "")
    return ray if _CF_RAY_RE.fullmatch(ray) else ""


def _sign_in_refused(e: urllib.error.HTTPError) -> bool:
    """Whether this error speaks of the sign-in. A filter's page never does: the request did not reach the gateway."""
    return e.code in (401, 403) and not filter_page(e)


def _served_by_cloudflare(e: urllib.error.HTTPError) -> bool:
    return str((e.headers or {}).get("Server") or "").strip().lower() == "cloudflare"


def _log_filter_page(method: str, path: str, e: urllib.error.HTTPError) -> None:
    """One line per block page, for whoever runs the filter: when, what was asked, and the filter's own id of the
    event. Never the text, nor a room's id."""
    if filter_page(e):
        by = "Cloudflare" if _served_by_cloudflare(e) else "not given"
        _log_unprinted(f"blocked by the filter in front of the gateway: {method} "
                       f"{'/'.join(path.partition('?')[0].split('/')[:3])} HTTP {e.code} "
                       f"at {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}, cf-ray {_cf_ray(e) or 'not given'}, server {by}")


def _whole_reply(path: str, resp, read):
    """The parsed body `read` returns. One cut on its way or not JSON raises, after one line with its size: a proxy
    that cuts long answers is told by where they end."""
    try:
        return _parse_response(resp, read())
    except (http.client.IncompleteRead, ValueError) as e:
        got = len(e.partial) if isinstance(e, http.client.IncompleteRead) else _RESP_META.last["bytes"]
        length = (getattr(resp, "headers", None) or {}).get("Content-Length")
        _log_unprinted(f"broken answer to {'/'.join(path.partition('?')[0].split('/')[:3])}: {got} bytes arrived, "
                       f"{f'{int(length)} announced' if str(length or '').isdecimal() else 'no length announced'}")
        if path.startswith("/v1/tasks?wait="):
            _note_cut_poll()
        raise


def _deadline_handlers(deadline: float, timeout: float, socks: list, plain, tls) -> tuple:
    """urllib handlers whose connections share `deadline`: each step gets the time left, and every
    socket made (the wrapped TLS one included) is recorded in `socks` for a timer to shut. The
    caller passes the connection classes from inside its gateway_call."""
    def recorded(base):
        class Recorded(base):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self._create_connection = lambda addr, tmo=None, src=None: _connect_by(
                    addr, deadline, tmo, src, socks)

            def connect(self):
                plain.connect(self)
                ctx = getattr(self, "_context", None)
                if ctx is None:
                    return
                # The wrapped socket replaces the raw one, so it is recorded for the timer and
                # its handshake, which the timer must be able to cut, runs after that.
                wrapped = ctx.wrap_socket(self.sock, do_handshake_on_connect=False,
                                          server_hostname=self._tunnel_host or self.host)
                self.sock = wrapped
                socks.append(wrapped)
                wrapped.settimeout(_left(deadline, timeout))
                wrapped.do_handshake()
        return Recorded

    class Http(urllib.request.HTTPHandler):
        def http_open(self, r):
            return self.do_open(recorded(plain), r)

    class Https(urllib.request.HTTPSHandler):
        def https_open(self, r):
            return self.do_open(recorded(tls), r, context=self._context)
    return Http, Https


def _shut_sockets(socks) -> None:
    for sock in list(socks):
        with contextlib.suppress(OSError):
            # The base method: an SSLSocket's own shutdown drops its TLS object under a blocked read.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)


def _left(deadline: float, cap: float) -> float:
    """The seconds to the deadline, at most `cap`; TimeoutError once it has passed."""
    left = min(cap, deadline - time.monotonic())
    if left <= 0:
        raise TimeoutError("request deadline reached")
    return left


def _connect_by(addr, deadline: float, cap, source, socks) -> "socket.socket":
    """A connection to `addr` inside the request's deadline: resolution runs in a helper thread
    we stop waiting for at it, and each address candidate gets only the budget left."""
    host, port = addr
    cap = cap if isinstance(cap, (int, float)) and cap > 0 else _REQ_TIMEOUT_S
    found: "list" = []

    def resolve():
        try:
            found.append(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
        except OSError as e:
            found.append(e)
    t = threading.Thread(target=resolve, daemon=True)
    t.start()
    t.join(_left(deadline, cap))
    if not found:
        raise TimeoutError("name resolution still unfinished at its deadline")
    if isinstance(found[0], OSError):
        raise found[0]
    err: "OSError | None" = None
    for family, kind, proto, _name, sa in found[0]:
        sock = None
        try:
            # Inside the try: a family this host cannot open moves on to the next candidate.
            sock = socket.socket(family, kind, proto)
            socks.append(sock)
            sock.settimeout(_left(deadline, cap))
            if source:
                sock.bind(source)
            sock.connect(sa)
            return sock
        except OSError as e:
            err = e
            if sock is not None:
                sock.close()
            if isinstance(e, TimeoutError) and time.monotonic() >= deadline:
                break
    raise err or OSError("no address to connect to")


def _parse_response(resp, body: bytes):
    headers = getattr(resp, "headers", None) or {}
    _RESP_META.last = {"status": getattr(resp, "status", None),
                       "content_length": headers.get("Content-Length"), "bytes": len(body),
                       "chunked": "chunked" in str(headers.get("Transfer-Encoding") or "").lower(),
                       "cf_ray": headers.get("CF-Ray")}
    raw = body.decode().strip()
    _LAST_REQ_OK["at"] = time.time()
    return json.loads(raw) if raw else {}


def _http_error_body(e) -> str:
    """Best-effort read of an HTTPError's response body, for content-sniffing a
    per-task answer vs an endpoint-unsupported one. Never raises. A deadline-bound request has
    already read it within its deadline."""
    try:
        body = getattr(e, "sparrow_body", None)
        return (body.getvalue() if body is not None else (e.read() or b"")).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""


def _read_token_file(path: str) -> str:
    """The onboarding string from a token file, or "" (missing, refused or empty: no rotation); a
    refused file is named on stderr, path and reason only. token_file_token decides the shape."""
    text, reason = _read_token_file_text(path)
    if reason:
        print(f"[remote-gateway-bridge] {gateway_credential_sources.refusal_note(path, reason)}; "
              "no rotation", file=sys.stderr, flush=True)
    return gateway_credential_sources.token_file_token(text or "")


def _read_token_file_url(path: str) -> str:
    """The URL of a split-layout token file, or "": the reload path needs it so a split file
    rewritten to a DIFFERENT gateway is caught by the cross-gateway guard."""
    return gateway_credential_sources.token_file_url(_read_token_file_text(path)[0] or "")


def _reload_rotated_token() -> bool:
    """Re-read TOKEN_FILE and swap in a rotated SECRET. True only when a
    usable, DIFFERENT secret was found for the SAME gateway: the TOKEN global
    and the shared _AUTH_HEADERS dict are updated in place, so the poll loop,
    every room post and the event channel resume with the new bearer without a
    process restart.

    A rotation NEVER moves URL. The long-lived EventChannel captured the
    base URL at construction, so honoring a new URL
    here would split the process across gateways — the poller on the new
    base, SSE still on the old one, now carrying the freshly
    rotated bearer to the old endpoint (review P1). Changing gateways is a
    reconfiguration, not a key rotation: refuse it loudly and keep waiting —
    a restart picks the new URL up through the normal import-time parse."""
    global TOKEN, _TOKEN_GENERATION
    if not TOKEN_FILE:
        return False
    raw = _read_token_file(TOKEN_FILE)
    if not raw:
        return False
    # Route through the SAME parse used at import time (_parse_onboarding_token)
    # so a rotation written in the URL-encoded form (https://gw/relay%7C<secret>,
    url_from_token, secret = _parse_onboarding_token(raw)
    gateway_credential_sources.register(_SECRETS, [raw, secret])  # read from a file: a credential either way
    # The URL guard must cover BOTH layouts: the combined url|secret form
    # (url_from_token) AND the split form (bare secret + a separate
    file_url = (url_from_token or _read_token_file_url(TOKEN_FILE)).rstrip("/")
    if file_url and file_url != URL:
        _log(f"token file names a DIFFERENT gateway ({_redact_url(file_url)}) "
             f"than the running one ({_redact_url(URL)}) — a URL change is not hot-swappable; "
             "restart the bridge to move gateways")
        return False
    if not secret or secret == TOKEN:
        return False
    TOKEN = secret
    _TOKEN_GENERATION += 1
    _AUTH_HEADERS["Authorization"] = f"Bearer {TOKEN}"
    return True


def _recover_auth(code: int) -> bool:
    """Auth-rejection recovery. An immediate re-read catches a rotation that
    already happened (the bridge lagged behind a re-onboard); otherwise hold
    in a slow re-check loop — keeping the poller singleton heartbeated so a
    supervisor sees ONE live waiting process instead of a crash-loop — until
    the token file rotates. Returns True once a rotated token is live; False
    when no TOKEN_FILE is configured (caller keeps the historical FATAL
    exit)."""
    # A new rejection episode invalidates any prior recovered or refused terminal.
    _reenroll_state.pop("recovered_at", None)
    _reenroll_state.pop("refused", None)
    _reenroll_state.pop("credential", None)
    if _reload_rotated_token():
        _log("auth rejected but token file already rotated — resuming with new token")
        _reenroll_clear()
        return True
    credential = _credential_verdict()
    cycle = 0
    while credential == _NO_VERDICT_YET:
        # A 429 on the mint is no answer: a relink claim now could be wrong, so ask again later.
        if cycle == 0:
            _log(f"gateway auth rejected (HTTP {code}) — the key check is rate-limited; asking the "
                 f"server again in {AUTH_RECHECK_INTERVAL}s before any relink claim")
        _emit_gateway_status(False, error=f"auth rejected HTTP {code} — checking the key with the server")
        cycle += 1
        if _recheck_refused_key(cycle, "checking the key"):
            return True
        credential = _credential_verdict()
    if credential:
        return _wait_for_new_credential(code, credential)
    _reenroll_claim()
    if _reenroll_state.get("deleted"):
        return _wait_after_deletion(code)
    if not TOKEN_FILE and not _reenroll_state["code"] \
            and not (REENROLL_ENABLED and TOKEN):
        # Historical FATAL contract survives ONLY where recovery is truly
        # impossible: reenroll off, or no bearer to claim with (#2924).
        return False
    _log(f"gateway auth rejected (HTTP {code}) — waiting for token rotation"
         + (f" in {TOKEN_FILE}" if TOKEN_FILE else "")
         + (" or re-link approval" if _reenroll_state["code"]
            else " or re-link identity/claim")
         + f" (re-check every {AUTH_RECHECK_INTERVAL}s)")
    cycle = 0
    while True:
        pending = _reenroll_state["code"]
        refused = _reenroll_state.get("refused")
        # `backoff_s` means "retryable TRANSPORT backoff"; this loop is waiting on
        # a human, so it stays 0 — the re-check cadence is not a reconnect estimate.
        if pending:
            wait = f"relink pending (code {pending})"
        elif refused:
            wait = (f"re-link claim refused (HTTP {refused['status']}"
                    + (f" {refused['error']})" if refused["error"] else ")"))
        else:
            wait = "waiting for re-connect"
        _emit_gateway_status(False, error=f"{AUTH_REJECTED} HTTP {code} — {wait}")
        time.sleep(AUTH_RECHECK_INTERVAL)
        if not _heartbeat_singleton():
            sys.exit("FATAL: lost poller singleton while waiting for token rotation")
        if _reload_rotated_token():
            _log("rotated token detected — resuming")
            _reenroll_clear()
            return True
        if not pending:
            # A transient failure isn't a lost episode: retry stays in the
            # loop, cadence-bounded internally (safe while nothing is parked).
            _reenroll_claim()
            if _reenroll_state.get("deleted"):
                return _wait_after_deletion(code)
        cycle += 1
        if cycle % REENROLL_PROBE_EVERY == 0 and _auth_probe():
            # Re-read: `pending` above predates this iteration's own claim,
            # which can park a code the log line must not miss (review).
            fresh_pending = bool(_reenroll_state["code"])
            _log("token accepted again — resuming"
                 + (" (re-link approved)" if fresh_pending else ""))
            # _reenroll_clear re-reads current state for was_pending, so this
            # is correct whether or not a code was parked when we got here.
            _reenroll_clear(recovered=True)
            return True


def _retire_deleted_binding(agent_id: str) -> bool:
    """Move the deleted agent's bearer and id out of every file it may sit in
    (gateway_credential_sources.retirement_paths, deleted_binding.retire); True when anything moved. A file moves lines only when it names that
    id beside this bearer; once one did, the same bearer's lines also leave the others (a lane's
    key in the primary .env). An env-only token with no such file retires nothing."""
    if not TOKEN or not agent_id:
        return False
    paths = gateway_credential_sources.retirement_paths(os.environ, TOKEN_FILE)
    moved: "dict[str, list]" = {}
    for proven in (False, True):
        for path in paths:
            if path in moved or (proven and not moved):
                continue
            try:
                keys = deleted_binding.retire(path, secret=TOKEN, agent_id=agent_id, bearer_proven=proven)
            except OSError as e:
                _log_backoff(("retire-deleted", path, type(e).__name__),
                             f"agent deleted: could not retire its binding from {path} ({diagnostics.describe(e)})")
                continue
            if keys:
                moved[path] = keys
                _log(f"agent deleted: moved {', '.join(keys)} from {path} to {path}{deleted_binding.RETIRED_SUFFIX}")
    return bool(moved)


def _forget_deleted_identity(agent_id: str) -> None:
    """A deleted id the launcher exported must not name the next agent's claims: drop it from this
    process, or, where the launcher pinned it, exit so the launcher starts over from the new file."""
    if not agent_id:
        return
    named = [k for k in ("AGENT_MXID", "AGENT_ID") if os.environ.get(k) == agent_id]
    if named and os.environ.get(agent_identity.PINNED_KEY):
        _log("new credential after the agent's deletion, but the launcher pinned the deleted id — restarting")
        sys.exit(POLL_STALL_EXIT_CODE)
    for k in named:
        os.environ.pop(k, None)


# The mint's 401 codes for a bearer the registry retired: the agent's record is intact and holds
# another key, so a fresh sign-in is the remedy; a relink is only for a record that is gone.
_RETIRED_CREDENTIAL = {"AGENT_CREDENTIAL_STALE": "replaced", "AGENT_CREDENTIAL_REVOKED": "revoked"}
_NO_VERDICT_YET = "rate-limited"
# Where a new relay token comes from, named the way the owner finds it.
_NEW_KEY_SOURCE = "issue a new relay token from the agent's Access token card (or relay.token.issue)"


def _credential_verdict() -> "str | None":
    """Why the server refuses this bearer, asked of the MCP access-token mint: "replaced" or
    "revoked" when the registry retired it, _NO_VERDICT_YET on a 429, None when it cannot say (a
    bearer it never knew, any other answer, or no answer)."""
    try:
        _req("POST", AGENT_ACCESS_MINT_PATH, None, timeout=10, origin=True)
        return None
    except urllib.error.HTTPError as e:
        try:
            if e.code == 429:
                return _NO_VERDICT_YET
            if e.code != 401:
                return None
            try:
                code = json.loads(_http_error_body(e) or "{}").get("code")
            except (ValueError, AttributeError):
                return None
            return _RETIRED_CREDENTIAL.get(code) if isinstance(code, str) else None
        finally:
            e.close()
    except Exception:  # noqa: BLE001 - no answer is no verdict
        return None


def _wait_for_new_credential(code: int, credential: str) -> bool:
    """The server retired this key (`credential`): wait for a new one in the token file, or for this
    one to be accepted again; no relink claim. False with no token file: the new key can only arrive
    through a restart, so after SEAT_FATAL_BACKOFF_S the caller takes its exit, keeping this status."""
    if TOKEN_FILE:
        remedy = f"{_NEW_KEY_SOURCE} and save it in {TOKEN_FILE}; the bridge picks it up without a restart"
    else:
        remedy = f"{_NEW_KEY_SOURCE}, put it in REMOTE_TASK_TOKEN, then restart the bridge"
    error = f"auth rejected HTTP {code} — key {credential} on the server: {remedy}"
    _reenroll_state["credential"] = {"state": credential, "at": int(time.time()), "error": error}
    _log(f"AUTH REJECTED — the server {credential} this agent's key (a newer key was issued or the "
         f"sign-in that issued it was revoked). Its registration is intact, so no relink is needed: {remedy}")
    if not TOKEN_FILE:
        _emit_gateway_status(False, error=error)
        # A supervisor that respawns on any exit would otherwise mint and exit in a hot loop.
        time.sleep(SEAT_FATAL_BACKOFF_S)
        return False
    cycle = 0
    while True:
        _emit_gateway_status(False, error=error)
        cycle += 1
        if _recheck_refused_key(cycle, "waiting for a new credential"):
            return True


def _recheck_refused_key(cycle: int, waiting: str) -> bool:
    """One re-check of a refused key after AUTH_RECHECK_INTERVAL: True once a rotated token is live or,
    every REENROLL_PROBE_EVERY cycles, the gateway accepts this key again."""
    time.sleep(AUTH_RECHECK_INTERVAL)
    if not _heartbeat_singleton():
        sys.exit(f"FATAL: lost poller singleton while {waiting}")
    if _reload_rotated_token():
        _log("rotated token detected — resuming")
    elif cycle % REENROLL_PROBE_EVERY == 0 and _auth_probe():
        _log("token accepted again — resuming")
    else:
        return False
    _reenroll_clear()
    return True


def _bearer_check() -> str:
    """This bearer, tested now: "accepted" on an authed answer, "refused" only on a 401, "unknown" on
    anything else. A 403 can be an edge's WAF or rate rule answering a valid bearer, so it proves nothing."""
    try:
        _req("GET", "/v1/agents", timeout=15)
        return "accepted"
    except urllib.error.HTTPError as e:
        return "refused" if e.code == 401 else "unknown"
    except Exception:  # noqa: BLE001 - unknown, never a refusal
        return "unknown"


def _wait_after_deletion(code: int) -> bool:
    """The owner deleted this agent: no further claims. The server's answer names an id, not this
    bearer, so the binding is retired only on a 401, only when the file ties the two, and only right
    after this bearer is itself refused again with a 401; until then it is tested every cycle, and an accepted
    bearer resumes, since the stale id may sit beside another, live agent's token. A new credential
    resumes too; True either way, like a rotation."""
    deleted = _reenroll_state["deleted"]
    agent_id = deleted.get("agent_id") or ""
    if "retired" not in deleted:
        deleted["retired"] = False
        _log(f"AGENT DELETED — {agent_id or 'this agent'} was deleted by its owner; no longer "
             "reconnecting. Set up a new agent to use this machine again")
    while True:
        if not deleted["retired"]:
            check = _bearer_check()
            if check == "accepted":
                _log("token accepted again — the deleted id was not this bearer's; resuming")
                _forget_deleted_identity(agent_id)
                _reenroll_clear()
                return True
            if check == "refused" and code == 401:
                deleted["retired"] = _retire_deleted_binding(agent_id)
        _emit_gateway_status(False, error=f"{AUTH_REJECTED} HTTP {code} — agent deleted by its owner")
        time.sleep(AUTH_RECHECK_INTERVAL)
        if not _heartbeat_singleton():
            sys.exit("FATAL: lost poller singleton while waiting after the agent's deletion")
        if _reload_rotated_token():
            _log("new credential detected after the agent's deletion — resuming")
            _forget_deleted_identity(agent_id)
            _reenroll_clear()
            return True


def _ack_lease_file() -> Path:
    # Beside the ledger, not in it: an older Sparrow reads each ledger value as bool(v).
    return PENDING_ACK_FILE.with_name(f"{PENDING_ACK_FILE.stem}-leases.json")


def _read_ack_json(path: Path):
    """One pending-ack file as a dict; {} when there is none. Without the ledger a damaged file reads
    as {} and is rewritten. With it, the ledger's claims are the authority: a damaged file is set
    aside and reads as {}, and one that cannot be read now is UNKNOWN, so nothing overwrites it."""
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("not a map")
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001
        _TAKE_FAULTS["acks_unread"] = True      # an ack it held may be overwritten: from here on no message is rejected
        if _ATTEMPTS is None:
            _log_backoff((path.name, "unreadable"), f"pending-ack file {path.name} unreadable "
                         f"({diagnostics.describe(e)}) — read as empty")
            return {}
        if isinstance(e, ValueError):
            aside = path.with_name(f"{path.name}.damaged-{int(time.time())}")
            try:
                os.replace(path, aside)
            except OSError:
                return task_attempts.UNKNOWN
            _log(f"pending-ack file {path.name} damaged ({diagnostics.describe(e)}) — set aside as "
                 f"{aside.name}; the ledger's claims retry its acks")
            return {}
        _log_backoff((path.name, "unreadable"), f"pending-ack file {path.name} unreadable "
                     f"({diagnostics.describe(e)}) — left as it is")
        return task_attempts.UNKNOWN
    return {str(k): v for k, v in data.items()}


def _lease_id_of(d: dict) -> "str | None":
    """The broker's lease generation when the dict names a usable one."""
    lease = d.get("lease_id")
    return lease if isinstance(lease, str) and 0 < len(lease) <= LEASE_ID_MAX else None


def _load_pending_acks() -> "dict[str, bool]":
    """Acks the gateway never confirmed, mapped to the durability each may
    claim; UNKNOWN when the file cannot be read."""
    acks = _read_ack_json(PENDING_ACK_FILE)
    return acks if acks is task_attempts.UNKNOWN else {k: bool(v) for k, v in acks.items()}


def _load_pending_leases() -> "dict[str, str]":
    """The lease generation each pending ack was served under, where known; UNKNOWN when either file
    cannot be read."""
    acks, stored = _read_ack_json(PENDING_ACK_FILE), _read_ack_json(_ack_lease_file())
    if task_attempts.UNKNOWN in (acks, stored):
        return task_attempts.UNKNOWN
    leases = {k: _lease_id_of({"lease_id": v}) for k, v in stored.items() if k in acks}
    return {k: v for k, v in leases.items() if v}


def _record_pending_acks(pending: "list[tuple]") -> bool:
    """Commit this round's acks before any of them is posted, so a crash between
    ack and confirmation still leaves a ledger to retry from. Each entry is
    (tid, durable) or (tid, durable, lease_id). The lease file commits first, so
    the ledger never names a leased task whose generation is not on disk."""
    with _PENDING_ACK_MUTEX:
        acks = _load_pending_acks()
        stored = _read_ack_json(_ack_lease_file())
        if task_attempts.UNKNOWN in (acks, stored):
            return False                        # never overwrites what an unreadable file holds
        leases = dict(stored)
        for entry in pending:
            tid, durable, lease = (tuple(entry) + (None,))[:3]
            acks[tid] = bool(durable)
            if lease:
                leases[tid] = lease
            else:
                leases.pop(tid, None)
        leases = {k: v for k, v in leases.items() if k in acks}
        if leases != stored and not _durable_write(
                _ack_lease_file(), json.dumps(leases, sort_keys=True)):
            return False
        return _durable_write(PENDING_ACK_FILE, json.dumps(acks, sort_keys=True))


def _forget_pending_ack(tid: str, lease_id: "str | None" = None) -> None:
    """Retire tid's record only while it still names `lease_id`: a newer serve
    re-recorded under another generation keeps its own record."""
    with _PENDING_ACK_MUTEX:
        acks = _load_pending_acks()
        leases = _read_ack_json(_ack_lease_file())
        if task_attempts.UNKNOWN in (acks, leases) or tid not in acks \
                or _lease_id_of({"lease_id": leases.get(tid)}) != lease_id:
            return
        acks.pop(tid)
        if _durable_write(PENDING_ACK_FILE, json.dumps(acks, sort_keys=True)) \
                and leases.pop(tid, None) is not None:
            _durable_write(_ack_lease_file(), json.dumps(leases, sort_keys=True))


def _retry_pending_acks(inflight: "set[str]") -> None:
    """Re-post acks the gateway never confirmed. An id no longer in flight had
    its lease closed by the result POST, so its record is retired unposted.
    That inference needs a TRUSTWORTHY in-flight set. When the restore degraded
    the set is empty-because-unknown, so post instead and let the gateway's
    'not leased' 404 retire the lease it actually closed."""
    done = _retry_claimed_acks()
    with _PENDING_ACK_MUTEX:        # both of one moment: an ack retired in between would be posted without its lease
        acks, leases = _load_pending_acks(), _load_pending_leases()
    if task_attempts.UNKNOWN in (acks, leases):
        return                                  # an unreadable index is neither retried nor retired
    for tid, durable in sorted(acks.items()):
        if tid in done:
            continue
        if tid not in inflight and not _INFLIGHT_DEGRADED:
            _forget_pending_ack(tid, leases.get(tid))
            continue
        lease = leases.get(tid)
        if lease is None and _ATTEMPTS is not None:
            rec = _ATTEMPTS.entry(_broker_tid(tid))
            if rec is task_attempts.UNKNOWN:
                continue                        # its lease cannot be proved: kept, never posted as None
            lease = rec.get("lease_id") if isinstance(rec, dict) else None   # served without one: acked without
        _post_task_ack(tid, durable, lease)


def _retry_claimed_acks() -> "set[str]":
    """Re-post every ordinary ack the ledger holds an open claim for, under the claim's own lease
    and operation id, whatever the pending-ack files say. An `ack_first` claim is the held-task
    pass's. The local ids posted."""
    if _ATTEMPTS is None:
        return set()
    claims = _ATTEMPTS.open_claims("ack")
    if claims is task_attempts.UNKNOWN:
        return set()
    held, done = _load_held(), set()
    for _wire, c in claims:
        data = c.get("data") or {}
        local = data.get("local_tid") or c.get("run")
        if data.get("retry_owner") == "ack_first" or not isinstance(local, str) or not _valid_local_tid(local):
            continue
        if not data.get("retry_owner") and (held is None or local in held):
            continue                            # an older claim the held manifest may own: never guessed
        _post_task_ack(local, bool(data.get("durable")), c.get("serve"))
        done.add(local)
    return done


ACK_DROP_RETRY_S = 0.5
# Dropped acks are retried only while this long since the poll answered remains: well
# inside the broker's 15 s delivery lease. Past it they are left to the pending-ack retry.
ACK_RETRY_BUDGET_S = 10.0


def _connection_dropped(e: BaseException) -> bool:
    """The peer closed or reset the connection: the request may never have been read."""
    reason = e.reason if isinstance(e, urllib.error.URLError) else e
    return isinstance(reason, (ConnectionResetError, http.client.IncompleteRead))


# Tasks whose ack a thread is posting now: the poll's round and the outbound worker's
# pending-ack retry both post acks, and one never posts a task the other holds.
_ACKS_POSTING: "set[str]" = set()
_ACKS_POSTING_LOCK = threading.Lock()
# The lease each task's last accepted ack named: a poster with an older list skips it (with lifecycle v2 its claim decides).
# It rests on a lease that is fresh on every serve: the same one served twice would get no second ack.
_ACKS_LANDED: "dict[str, str]" = {}
_ACKS_LANDED_MAX = 512


def _post_task_ack(tid: str, durable: bool = False, lease_id: "str | None" = None, **kwargs) -> bool:
    """`_post_one_ack`, unless another thread is posting this task's ack right now (False) or this very
    serve's ack was accepted already (True). A serve without a lease can't be told from the next one."""
    with _ACKS_POSTING_LOCK:
        if tid in _ACKS_POSTING:
            if kwargs.get("fates") is not None:
                kwargs["fates"][_broker_tid(tid)] = "posting"
            return False
        landed = _ATTEMPTS is None and bool(lease_id) and _ACKS_LANDED.get(tid) == lease_id
        if not landed:
            _ACKS_POSTING.add(tid)
    if landed:
        _forget_pending_ack(tid, lease_id)
        return True
    posted = False
    try:
        posted = _post_one_ack(tid, durable, lease_id, **kwargs)
        return posted
    finally:
        if posted and lease_id and _ATTEMPTS is None:
            with _ACKS_POSTING_LOCK:
                _ACKS_LANDED.pop(tid, None)
                _ACKS_LANDED[tid] = lease_id
                if len(_ACKS_LANDED) > _ACKS_LANDED_MAX:
                    _ACKS_LANDED.pop(next(iter(_ACKS_LANDED)))
        with _ACKS_POSTING_LOCK:
            _ACKS_POSTING.discard(tid)


def _result_preceded_ack(raw: str) -> bool:
    """Only a normal reply or silent completion makes this late ACK redundant."""
    try:
        code, body = task_attempts.error_code_of(raw)
    except RecursionError:
        return False
    return (code == "task_already_terminal" and body.get("execution_phase") in ("responded", "suppressed")
            and "terminal_reason" in body and body["terminal_reason"] is None)


def _post_one_ack(tid: str, durable: bool = False, lease_id: "str | None" = None,
                  dropped: "list | None" = None, deadline: "float | None" = None,
                  retry_inline: bool = True, fates: "dict | None" = None) -> bool:
    """Tell the gateway a task made it safely into the local queue. `durable`
    says the task file, its media sidecar and the in-flight set are all fsync'd,
    which is the only thing that lets the relay call the task accepted.
    `lease_id` echoes the generation the task was served under; absent for a
    broker that served none. With `dropped`, an ack lost to a dropped connection is
    appended there for the caller to retry; without it, it is retried once inline unless
    `retry_inline` is False. `deadline` (time.monotonic()) bounds the whole request."""
    global _ack_disabled_until
    # Validate the WIRE id (post-conversion): a named instance's LOCAL id may
    # legitimately exceed the 64-char wire bound (review P1 #1) — refusing on
    if not _valid_tid(_broker_tid(tid)):
        return False
    if _ack_disabled_until and time.time() < _ack_disabled_until:
        return False  # gateway recently 404'd /ack — retry after the cooldown
    claim = None
    try:
        wire_tid = _broker_tid(tid)
        safe_tid = urllib.parse.quote(wire_tid, safe="")
        if _ATTEMPTS is not None:
            claim = _claim_ack(wire_tid, lease_id, local=tid, durable=durable)
            if claim == "elsewhere":
                _forget_pending_ack(tid, lease_id)
                _log(f"task ack for {tid}: its attempt no longer holds this serve — not posted")
                return False
            if claim is None:
                _log_backoff((tid, "ack-unclaimed"), f"task ack for {tid}: not claimed on disk "
                             "— the pending ack is kept and retried")
                return False
        body = {"id": wire_tid}
        if lease_id:
            body["lease_id"] = lease_id
        if durable:
            body["durable"] = True
        if _ATTEMPTS is not None:
            body.update(_ATTEMPTS.ack_fields())
        bound = {} if deadline is None else {"deadline": deadline}   # a healthy ack's call is unchanged
        if claim is not None:
            bound["operation_id"] = claim["op"]
        try:
            doc = _req("POST", f"/v1/tasks/{safe_tid}/ack", body, timeout=_ACK_TIMEOUT_S, **bound)
        except _NETWORK_ERRORS as e:
            if not _connection_dropped(e) or (dropped is None and not retry_inline):
                raise
            if dropped is not None:
                dropped.append((tid, durable, lease_id))
                _log(f"task ack for {tid} lost to a dropped connection ({diagnostics.describe(e)}) — set aside for retry")
                return False
            # A dropped link loses the ack; one prompt retry lands it inside the delivery lease.
            time.sleep(ACK_DROP_RETRY_S)
            doc = _req("POST", f"/v1/tasks/{safe_tid}/ack", body, timeout=_ACK_TIMEOUT_S, **bound)
        _ack_disabled_until = 0.0  # success (or re-enablement) → clear any backoff
        if claim is not None:
            recorded = _commit_ack(wire_tid, claim, doc, open_turn=_task_pending(tid))
            if recorded == "unrecorded":
                _log_backoff((tid, "ack-unrecorded"), f"task ack for {tid}: accepted, but its generation "
                             "could not be recorded — the pending ack is kept and retried")
                return False
            if _ack_unlanded(wire_tid, lease_id):
                _log_backoff((tid, "ack-unlanded"), f"task ack for {tid}: accepted, but its generation has "
                             "no run here yet — the pending ack is kept and retried")
                return False
        _forget_pending_ack(tid, lease_id)
        return True
    except urllib.error.HTTPError as e:
        raw = _http_error_body(e) if e.code in (404, 409) else ""
        if _ack_fenced(tid, claim, raw, published=True):
            return False
        if e.code == 409 and _ATTEMPTS is None and lease_id and _result_preceded_ack(raw):
            # A terminal response proves neither lease acceptance nor delivery. Retire only this lease's ACK.
            _forget_pending_ack(tid, lease_id)
            if fates is not None:
                fates[wire_tid] = "obsolete"
            _log(f"task ack for {tid}: result already recorded (HTTP 409), late ack obsolete")
            return False
        if e.code in (404, 405):
            # A 404/405 is ambiguous. The pre-/ack broker returns a bare no-route
            # 404/405 → the endpoint is UNSUPPORTED: back off (cooldown) and retry
            reason = raw.lower()
            if "not leased" in reason:
                if claim is not None and not _ack_settled(wire_tid, claim):
                    _log_backoff((tid, "ack-unsettled"), f"task ack for {tid}: not leased, but its "
                                 "ack wait could not be ended on disk — the pending ack is kept")
                    return False
                if "stale lease generation" in reason:
                    _log(f"task ack for {tid} named a superseded lease generation "
                         "— the broker re-serves it; not retrying")
                _forget_pending_ack(tid, lease_id)  # terminal: the lease is gone for good
                return False   # per-task lease gone — keep acking the rest
            _ack_disabled_until = time.time() + ACK_UNSUPPORTED_COOLDOWN
            _log(f"gateway does not support task ack — retrying in "
                 f"{ACK_UNSUPPORTED_COOLDOWN}s")
            return False
        if e.code in (401, 403):
            raise
        _log(f"task ack failed for {tid}: HTTP {e.code} — gateway may redeliver")
        return False
    except _NETWORK_ERRORS as e:
        # The ack may have landed: its claim stays open, and the retry reuses its operation id.
        _log(f"task ack network error for {tid}: {diagnostics.describe(e)} — gateway may redeliver")
        return False


# Times each waiting line recurred in this process, for `_log_backoff`.
_LOG_COUNTS: "dict[tuple, int]" = {}


def _log_backoff(key: tuple, line: str) -> None:
    """Log `line` the 1st, 2nd, 4th, 8th ... time `key` recurs in this process, with the count:
    a wait with no ceiling would otherwise log every second for as long as it lasts."""
    n = _LOG_COUNTS[key] = _LOG_COUNTS.get(key, 0) + 1
    if not n & (n - 1):
        _log(line + (f" (seen {n} times)" if n > 1 else ""))


def _log_backoff_forget(first: str) -> None:
    """Drop every count keyed by `first` (a task or item id) once it is done, so the counts
    stay bounded; the keys are copied first because another thread may be adding one."""
    for key in [k for k in list(_LOG_COUNTS) if k[:1] == (first,)]:
        _LOG_COUNTS.pop(key, None)


def _post_ack_first(tid: str, lease_id: "str | None") -> str:
    """The durable ack of a staged `ack_first` task: "accepted" (a repeat answers
    `duplicate`); "stale", a newer serve holds the lease, so this one was never accepted;
    "gone", no lease at all; or "retry" for any other answer. Never raises: the poll
    meets an auth failure."""
    wire_tid = _broker_tid(tid)
    claim = None
    if _ATTEMPTS is not None:
        claim = _claim_ack(wire_tid, lease_id, local=tid, durable=True, owner="ack_first")
        if claim == "elsewhere":
            return "stale"
        if claim is None:
            _log_backoff((tid, "ack-unclaimed"), f"ack_first task {tid}: not claimed on disk — kept staged, retrying")
            return "retry"
    body = {"id": wire_tid, "durable": True}
    if lease_id:
        body["lease_id"] = lease_id
    if _ATTEMPTS is not None:
        body.update(_ATTEMPTS.ack_fields())
    bound = {"operation_id": claim["op"]} if claim is not None else {}
    try:
        doc = _req("POST", f"/v1/tasks/{urllib.parse.quote(wire_tid, safe='')}/ack", body,
                   timeout=_ACK_TIMEOUT_S, **bound)
        recorded = _commit_ack(wire_tid, claim, doc) if claim is not None else "recorded"
        if recorded != "unrecorded" and claim is not None and _ack_unlanded(wire_tid, lease_id):
            recorded = "unrecorded"             # accepted, but its generation has no run here yet
        if recorded == "stale":
            return "stale"
        if recorded == "unrecorded":
            _log_backoff((tid, "ack-unrecorded"), f"ack_first task {tid}: accepted, but its generation "
                         "could not be recorded — kept staged, retrying")
            return "retry"
        return "accepted"
    except urllib.error.HTTPError as e:
        raw = _http_error_body(e) if e.code in (404, 409) else ""
        if _ack_fenced(tid, claim, raw, published=False):
            return "stale"
        reason = raw.lower() if e.code == 404 else ""
        if "not leased" in reason:
            if claim is not None:
                _ack_settled(wire_tid, claim)
            return "stale" if "stale lease generation" in reason else "gone"
        _log_backoff((tid, "ack-retry"), f"ack_first task {tid}: ack answered HTTP {e.code} "
                     "— kept staged, retrying")
        return "retry"
    except (OSError, ValueError, http.client.HTTPException) as e:
        # A re-ack of an accepted task answers `duplicate`, so retrying is always safe.
        _log_backoff((tid, "ack-retry"), f"ack_first task {tid}: ack failed "
                     f"({diagnostics.describe(e)}) — kept staged, retrying")
        return "retry"


def _ack_first_state(tid: str) -> "str | None":
    """The broker's state for the ask behind a staged task (`GET /v1/tasks/<id>/status`),
    or None when it cannot be read."""
    wire_tid = _broker_tid(tid)
    try:
        doc = _req("GET", f"/v1/tasks/{urllib.parse.quote(wire_tid, safe='')}/status", timeout=_ACK_TIMEOUT_S)
    except (OSError, ValueError, http.client.HTTPException) as e:
        _log_backoff((tid, "ack-status"), f"ack_first task {tid}: status unreadable "
                     f"({diagnostics.describe(e)}) — kept staged")
        return None
    state = doc.get("state") if isinstance(doc, dict) else None
    return state if isinstance(state, str) else None


_CORE_STEP_MAX = 500


def _core_str(v) -> str | None:
    """A core-status field → bounded non-empty str, or None. core-status.json is
    written by another process and may be malformed; a non-string field must not
    be forwarded (the broker calls .lower() on it)."""
    if not isinstance(v, str):
        return None
    v = v.strip()
    return v[:_CORE_STEP_MAX] if v else None


def _core_status_written_at() -> float | None:
    """When core-status.json was last written: its `ts` stamp, else the file mtime; None
    when neither can be read. Never raises."""
    path = _STATE / "core-status.json"
    try:
        with open(path) as f:
            ts = json.load(f).get("ts")
        if type(ts) in (int, float) and ts == ts:
            return float(ts)
    except Exception:  # noqa: BLE001 — fall back to the mtime
        pass
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _read_core_status() -> tuple[str | None, str | None]:
    """Read this node's core-status.json → (status, step) for the presence layer.
    core-status is written by the proactive loop / task handlers (status =
    running|idle, step = human 'what it's doing'). The broker derives the agent's
    presence badge from it.

    MUST NOT raise: this runs in the main loop BEFORE the /v1/tasks poll, so an
    exception here would back the loop off and stall task delivery — a malformed
    presence side-channel must never become a delivery blocker. So we guard the
    JSON shape (a valid-JSON non-object would AttributeError on .get) and coerce
    every field to a bounded str-or-None; any surprise → (None, None) and the
    heartbeat still fires as a plain liveness ping."""
    try:
        with open(_STATE / "core-status.json") as f:
            cs = json.load(f)
        if not isinstance(cs, dict):
            return (None, None)
        status = _core_str(cs.get("status"))
        step = _core_str(cs.get("step"))
        # An idle status carries no meaningful step — send status only so the
        # sweep reads 'available' rather than stale 'what it was last doing'.
        return (status, None if status == "idle" else step)
    except Exception:  # noqa: BLE001 — best-effort; never stall the main loop
        return (None, None)


_POOL_ADVERTISEMENT_FILE = _STATE / "pool-advertisement.json"
# A roster row is ~100 bytes, so this is >10k workers; past it the loop would
# re-read and re-parse a runaway file every pass before it can poll for tasks.
_POOL_ADVERTISEMENT_MAX_BYTES = 1 << 20
_workers_pushed_identity = ""
_workers_push_retry_at = 0.0
# The broker wants a report at least every 60 s (rows go stale at 120 s); the push runs between
# polls, which return in ~33 s (#3042) and at worst POLL_READ_TIMEOUT_S, inside the 120 s.
WORKERS_REFRESH_S = 20.0
_workers_pushed_at: "float | None" = None
_advertisement_unavailable_logged = False

# 404/405/501 are the broker saying "this endpoint does not exist here"; every
# other status is a live endpoint failing, which a short retry can clear.
_UNSUPPORTED_ENDPOINT_STATUS = frozenset({404, 405, 501})


def _read_pool_advertisement() -> "tuple[str, dict | None]":
    """The pool's roster-derived advertisement -> (identity, record), or
    ("", None) when the record is UNAVAILABLE — absent, unreadable, mid-write,
    malformed, or carrying only one of its two halves.

    The identity is a digest of the record's canonical content and is the ONE
    change signal both publications key on. mtime is not: a restore that lands
    below the prior file's mtime is new content the picker must see, and the
    two halves keyed on different signals disagreed on exactly that record.

    Availability is a tri-state, and None is the only "cannot read it" value: a
    record whose maps are empty is AVAILABLE and means "the pool is empty", an
    intentional clear the callers must push. Collapsing the two (the pre-fix
    (0.0, {})) is what let a deleted or half-written file PUT a profile card
    with no `workers`, and the broker REPLACES that document.

    Both halves are validated from this one read so a one-sided record cannot
    POST a status map whose labels never ship. This runs in the task loop
    BEFORE the /v1/tasks poll and may never raise: the outer handler backs off
    and retries the same file, so any exception here — a RecursionError from a
    deeply nested value, not only OSError/ValueError — would stall intake for
    as long as that file stays. The path is opened ONCE, non-blocking, and
    everything is decided on that descriptor: a FIFO with no writer would park
    a blocking open forever, and a size read from a second lookup can be
    stale by the time the content is read, so the bound is enforced on the
    bytes actually read (MAX+1: one more than allowed proves the overflow)."""
    fd = -1
    try:
        fd = os.open(str(_POOL_ADVERTISEMENT_FILE), os.O_RDONLY | os.O_NONBLOCK)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ("", None)
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(_POOL_ADVERTISEMENT_MAX_BYTES + 1)
        if len(data) > _POOL_ADVERTISEMENT_MAX_BYTES:
            return ("", None)
        rec = json.loads(data.decode("utf-8"))
        canonical = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    except Exception:  # noqa: BLE001 — a parser/resource failure is UNAVAILABLE, never a stalled poll
        return ("", None)
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(rec, dict):
        return ("", None)
    if not isinstance(rec.get("workers"), dict):
        return ("", None)
    if not isinstance(rec.get("profile_workers"), dict):
        return ("", None)
    return (hashlib.sha256(canonical.encode()).hexdigest(), rec)


def _advertisement_or_none() -> "tuple[str, dict | None]":
    """_read_pool_advertisement, logging the availability edge once per edge so
    an absent producer cannot fill the log at the loop's cadence."""
    global _advertisement_unavailable_logged
    identity, rec = _read_pool_advertisement()
    if rec is None:
        if not _advertisement_unavailable_logged:
            _advertisement_unavailable_logged = True
            _log(f"pool advertisement unavailable ({_POOL_ADVERTISEMENT_FILE.name}"
                 " missing or unreadable) — keeping the last pushed pool state")
    elif _advertisement_unavailable_logged:
        _advertisement_unavailable_logged = False
        _log("pool advertisement readable again")
    return (identity, rec)


def _defer_push(what: str, e: "urllib.error.HTTPError", now: float) -> float:
    """The retry taxonomy both pushes share -> the absolute retry-at."""
    if e.code in _UNSUPPORTED_ENDPOINT_STATUS:
        _log(f"{what} deferred 1h: broker has no such endpoint (HTTP {e.code})")
        return now + 3600
    _log(f"{what} failed, retrying in 5m: endpoint exists, HTTP {e.code}")
    return now + 300


# The broker's copy is a replica: a broker restart empties it, and nothing on
# our side changes, so resend both halves on a cadence even when unchanged.
_REPUSH_EVERY_S = 600.0
_last_full_push_at = 0.0
_now = time.monotonic


_PUSH_THREAD: "threading.Thread | None" = None
_PUSH_LOCK = threading.Lock()
# The profile PUT is unversioned and REPLACES the broker document, so a request
# landing after a successor took the lock overwrites the successor's card.
_OWNERSHIP_RELINQUISHED = threading.Event()


def _publication_permitted() -> bool:
    """False once ownership is being handed over: no request may START, because
    its completion could land after a successor owns the document."""
    return not _OWNERSHIP_RELINQUISHED.is_set()


def _push_pool_advertisement() -> None:
    """Hand the beat's publications to a daemon thread and return at once: both
    requests carry 15 s timeouts and the intake poll must never wait on them.
    A push still in flight from the last beat is left to finish; this beat's is
    skipped, not queued, since the next beat re-reads the advertisement."""
    global _PUSH_THREAD
    with _PUSH_LOCK:
        if _PUSH_THREAD is not None and _PUSH_THREAD.is_alive():
            return
        _PUSH_THREAD = threading.Thread(target=_push_pool_advertisement_now,
                                        name="pool-advertisement", daemon=True)
        _PUSH_THREAD.start()


def _join_push_thread(timeout: float = 5.0) -> bool:
    """A normal exit finishes the snapshot+card pair (bounded): the broker must
    not be left holding a snapshot and a card from different revisions.

    True when nothing is in flight — ownership may only be handed over then.
    """
    t = _PUSH_THREAD
    if t is None or not t.is_alive():
        return True
    t.join(timeout)
    return not t.is_alive()


atexit.register(_join_push_thread)


def _push_pool_advertisement_now() -> None:
    """One read of the advertisement per beat, handed to BOTH publications:
    two reads let a sibling writer's atomic rename land between them, and the
    broker would then hold a snapshot and a card from different revisions."""
    global _workers_pushed_identity, _profile_pushed_identity, _last_full_push_at
    if _now() - _last_full_push_at >= _REPUSH_EVERY_S:
        _workers_pushed_identity = ""
        _profile_pushed_identity = ""
        _last_full_push_at = _now()
    try:
        record = _advertisement_or_none()
        _maybe_push_workers_snapshot(record)
        _maybe_push_agent_profile(record)
        _maybe_pull_worker_labels(record)
    except Exception as e:  # noqa: BLE001 — a background push fails loudly, never silently
        _log(f"pool advertisement push failed: {diagnostics.describe(e)}")


def _workers_body(ad: dict) -> dict:
    """The per-worker report when the record carries one: only it tells the broker
    a worker is retired; the legacy snapshot has no per-worker state."""
    rep = ad.get("report")
    if isinstance(rep, dict) and isinstance(rep.get("workers"), list):
        return rep
    return ad["workers"]


HEALTH_FIELDS = health_command.FIELDS
HEALTH_TTL_S = 15.0
_health_cache: dict = {"at": None, "value": None, "error": None}
# An adapter's own core row, when it injects one; it outranks the monorepo snapshot's.
_HEALTH_COMMAND = health_command.HealthCommand(
    os.environ.get("REMOTE_HEALTH_COMMAND") or "", HEARTBEAT_INTERVAL, lambda m: _log(m),
    env=lambda: _on_task_env())


def _health_snapshot() -> "dict | None":
    """The workspace health summary, reused for HEALTH_TTL_S; None where the monorepo
    src/ is absent or the snapshot fails, so a standalone sparrow reports no health."""
    at = _health_cache["at"]
    if at is not None and time.monotonic() - at < HEALTH_TTL_S:
        return _health_cache["value"]
    value, error = None, None
    try:
        src = _monorepo_src("health_snapshot.py")
        if src:
            if src not in sys.path:
                sys.path.insert(0, src)
            import health_snapshot
            value = health_snapshot.snapshot(_STATE.parent)
    except Exception as e:  # noqa: BLE001 — health is optional; it never breaks a push
        error = diagnostics.describe(e)
    if error and error != _health_cache["error"]:
        _log(f"health snapshot unavailable: {error}")
    _health_cache.update(at=time.monotonic(), value=value, error=error)
    return value


def _health_row(agent: dict) -> dict:
    """The wire row, its `reason` made a slug the broker accepts."""
    row = {k: agent.get(k) for k in HEALTH_FIELDS}
    row["reason"] = health_command.slug(row["reason"])
    return row


def _core_health(snap: "dict | None") -> "dict | None":
    core = next((a for a in (snap or {}).get("agents") or [] if a.get("role") == "core"), None)
    return _health_row(core) if core else None


def _with_health(body: dict, snap: "dict | None") -> dict:
    """The report plus each worker's health and the pool suspension. The legacy body has
    no worker rows, so it and a missing snapshot pass through unchanged."""
    if snap is None or not isinstance(body.get("workers"), list):
        return body
    health = {a.get("id"): _health_row(a) for a in snap.get("agents") or [] if a.get("role") == "worker"}
    rows = [{**r, "health": health[r["id"]]} if isinstance(r, dict) and r.get("id") in health else r
            for r in body["workers"]]
    return {**body, "workers": rows, "suspended": _suspended_row(snap.get("suspended"))}


def _suspended_row(value) -> "dict | None":
    """The pool suspension as summary fields: its reason a slug like any health reason."""
    if not isinstance(value, dict):
        return None
    reason = _health_row({"reason": value.get("reason")})["reason"]
    at = value.get("at")
    numeric = isinstance(at, (int, float)) and not isinstance(at, bool)
    return {"reason": reason or "suspended", "at": at if numeric else None}


def _resolve_host_label() -> None:
    """Fix the process's host label at startup, from the monorepo src/ when present, so the
    lock holder and the profile host_id agree for the whole run; gethostname() drifts with DHCP."""
    src = _monorepo_src("util_paths.py")
    if src and src not in sys.path:
        sys.path.insert(0, src)
    _profile_host_id()


def _profile_host_id() -> str:
    """The host's stable label, as resolved once at startup; never edits sys.path."""
    try:
        return _stable_host_label()
    except OSError:
        return "unknown-host"


def _maybe_push_workers_snapshot(record) -> bool:
    """Push-on-change relay of the pool's workers snapshot (the worker
    picker's read path). An unavailable advertisement pushes NOTHING and
    leaves the broker holding the last snapshot we sent; an unsupported
    endpoint backs the push off an hour and any other HTTP status 5m;
    nothing here may ever break the task loop."""
    global _workers_pushed_identity, _workers_push_retry_at, _workers_pushed_at
    if not _publication_permitted():
        return False
    now = time.time()
    if now < _workers_push_retry_at:
        return False
    identity, ad = record  # one read per beat, shared with the other publication
    if ad is None:
        return False
    base = _workers_body(ad)
    body = _with_health(base, _health_snapshot())
    if body is not base:
        # Health changes between advertisements, so it joins the change signal.
        identity += ":" + hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
    # Only a body carrying health has the broker's 120 s staleness; others keep the 600 s re-push.
    fresh = body is base or (_workers_pushed_at is not None and _now() - _workers_pushed_at < WORKERS_REFRESH_S)
    if identity == _workers_pushed_identity and fresh:
        return False
    try:
        _req("POST", "/v1/workers", body, timeout=15)
    except urllib.error.HTTPError as e:
        _workers_push_retry_at = _defer_push("workers-snapshot push", e, now)
        return False
    except Exception as e:  # noqa: BLE001 — relay must never kill the loop
        _workers_push_retry_at = now + 300
        _log(f"workers-snapshot push failed, retrying in 5m: {diagnostics.describe(e)}")
        return False
    _workers_pushed_identity = identity
    _workers_pushed_at = _now()
    _log("workers-snapshot pushed")
    return True


_profile_pushed_identity = ""
_profile_push_retry_at = 0.0

# The host injects this optional adapter before executing the standalone bridge.
# AG2 Space owns overrides; the skill owns the roster.
_WORKER_LABEL_APPLIER = globals().get("_SUTANDO_WORKER_LABEL_APPLIER")
_PROFILE_LABEL_REFRESH_S = 60.0
_profile_labels_checked_at = 0.0
_profile_labels_retry_at = 0.0


def _build_agent_profile(workers: "dict") -> "dict":
    """The instance's identity card for PUT /v1/agents/{mxid}/profile.
    Only instance-authoritative fields — appearance is user/platform-owned
    and the broker drops it from instance PUTs anyway.

    `workers` comes from an advertisement the caller already established is
    AVAILABLE: the broker REPLACES the profile document, so this function must
    never be reached with a map it could not read."""
    name = (os.environ.get("SUTANDO_DISPLAY_NAME") or "Sutando").strip()
    host = {"host_id": _profile_host_id(), "kind": "local"}
    # Display-only hint; any value but "desktop" is dropped so the broker never sees junk.
    if (os.environ.get("SUTANDO_PLACEMENT") or "").strip().lower() == "desktop":
        host["placement"] = "desktop"
    return {"display": {"name": name}, "host": host, "workers": workers}


def _maybe_push_agent_profile(record) -> bool:
    """Push-on-change relay of the agent's profile card. An unavailable
    advertisement pushes NOTHING: the card carries the `workers` map the
    picker draws and the broker REPLACES the document, so a card built from
    a record we could not read would erase the pool. Same retry taxonomy as
    the workers-snapshot push; nothing here may break the task loop."""
    global _profile_pushed_identity, _profile_push_retry_at
    if not _publication_permitted():
        return False
    now = time.time()
    if now < _profile_push_retry_at:
        return False
    mxid = _reenroll_identity()
    if not mxid:
        return False  # identity may appear mid-episode; recheck next loop
    identity, ad = record  # one read per beat, shared with the other publication
    if ad is None:
        return False
    # The same record identity the workers push keys on, so the two halves
    # can never disagree on whether a record is new; mxid may change mid-run.
    key = f"{mxid}\n{identity}"
    if key == _profile_pushed_identity:
        return False
    card = _build_agent_profile(ad["profile_workers"])
    try:
        _req("PUT", f"/v1/agents/{urllib.parse.quote(mxid, safe='')}/profile",
             card, timeout=15)
    except urllib.error.HTTPError as e:
        _profile_push_retry_at = _defer_push("agent-profile push", e, now)
        return False
    except Exception as e:  # noqa: BLE001 — relay must never kill the loop
        _profile_push_retry_at = now + 300
        _log(f"agent-profile push failed, retrying in 5m: {diagnostics.describe(e)}")
        return False
    _profile_pushed_identity = key
    _log(f"agent-profile pushed for {mxid}")
    return True


def _maybe_pull_worker_labels(record) -> bool:
    """Apply explicit owner label overrides after our profile is published."""
    global _profile_labels_checked_at, _profile_labels_retry_at
    if not callable(_WORKER_LABEL_APPLIER) or not _publication_permitted():
        return False
    now = time.time()
    if now < max(_profile_labels_retry_at,
                 _profile_labels_checked_at + _PROFILE_LABEL_REFRESH_S):
        return False
    mxid = _reenroll_identity()
    identity, ad = record
    if not mxid or ad is None or _profile_pushed_identity != f"{mxid}\n{identity}":
        return False
    path = f"/v1/agents/{urllib.parse.quote(mxid, safe='')}/profile"
    try:
        profile = _req("GET", path, timeout=15)
    except urllib.error.HTTPError as e:
        _profile_labels_retry_at = _defer_push("worker-label read", e, now)
        return False
    except Exception as e:  # noqa: BLE001 — optional read cannot stop task intake
        _profile_labels_retry_at = now + 300
        _log(f"worker-label read failed, retrying in 5m: {diagnostics.describe(e)}")
        return False

    _profile_labels_checked_at = now
    config = profile.get("config") if isinstance(profile, dict) else None
    display = profile.get("display") if isinstance(profile, dict) else None
    version = config.get("version") if isinstance(config, dict) else None
    labels = display.get("worker_labels") if isinstance(display, dict) else None
    if (not isinstance(profile, dict)
            or type(profile.get("schema_version")) is not int
            or profile.get("schema_version") != 1
            or profile.get("mxid") != mxid or type(version) is not int
            or version < 0 or not isinstance(labels, dict)
            or len(labels) > 10000
            or any(not isinstance(wid, str) or not _is_worker_id(wid)
                   or not isinstance(label, str) or not label
                   or label != label.strip() or len(label) > 120
                   or any(ord(ch) < 32 or ord(ch) == 127 for ch in label)
                   for wid, label in labels.items())):
        _profile_labels_retry_at = now + 300
        _log("worker-label read returned an invalid profile; keeping local labels")
        return False
    if _reenroll_identity() != mxid:
        return False
    try:
        result = _WORKER_LABEL_APPLIER(labels, version, mxid)
    except Exception as e:  # noqa: BLE001 — local pool may be absent or upgrading
        _profile_labels_retry_at = now + 300
        _log(f"worker-label apply failed, retrying in 5m: {diagnostics.describe(e)}")
        return False
    if isinstance(result, dict) and result.get("changed"):
        _log(f"worker labels applied from owner profile config v{int(version)}")
    return True


_HEALTH_REPORT_MAX_AGE = 35 * 60


# A self-report older than this needs a live beat to stand: a dead core leaves its last
# "idle" behind, while an idle core rewrites nothing, so a beating core keeps it.
_CORE_STATUS_MAX_AGE = 60 * 60


def _liveness_status(alive) -> str | None:
    """The status the core's beat alone supports: idle when it beats, offline when it
    stopped, nothing when there is no beat to judge (a standalone sparrow, or a core
    that has not started its heartbeat yet)."""
    return {True: "idle", False: "offline"}.get(alive)


def _core_stopped_at() -> float | None:
    """mtime of this host's graceful-stop tombstone (core_heartbeat.mark_stopped), or None.
    The next beat run deletes it, so it cannot outlive a core that came back and beat."""
    try:
        return (_STATE / "cores" / f"{_profile_host_id()}.stopped").stat().st_mtime
    except OSError:
        return None


def _reported_core_status(core_health: "dict | None" = None) -> tuple[str | None, str | None]:
    """Keep stale or gracefully stopped cores from advertising obsolete work."""
    status, step = _read_core_status()
    alive = core_health.get("alive") if isinstance(core_health, dict) else None
    written_at = _core_status_written_at() if status is not None else None
    stopped_at = _core_stopped_at() if core_health is not None and alive is not True else None
    if stopped_at is not None and (written_at is None or written_at < stopped_at):
        # A stop newer than the self-report outranks it; a later start supersedes the stop.
        status, step = "offline", None
    elif core_health is not None and (written_at is None or (
            alive is not True and time.time() - written_at > _CORE_STATUS_MAX_AGE)):
        # A stopped core deletes its beat, so a missing beat vouches for nothing; omitting the
        # field would leave the broker's last presence status standing.
        status, step = _liveness_status(alive), None
        if status is None:
            status, step = "unknown", "Core liveness unavailable"
    return status, step


# Abnormal reasons that only a person ends; a failing local check never replaces one of them.
PERSON_REASONS = frozenset({"needs-login", "login", "quota-limit", "usage-limit", "session-limit",
                            "out-of-credits", "permission", "awaiting-input", "selection",
                            "fable-limit-unfocused", "turn-rejected", "session-account"})


def _diagnostic_health(health: "dict | None") -> "dict | None":
    """A fresh failing independent check is a quiet structured health warning."""
    if health and health.get("condition") == "abnormal" and health.get("reason") in PERSON_REASONS:
        return health
    try:
        report = json.loads((_STATE / "agent-health.json").read_text())
        ts, total, failures = (report[k] for k in ("checked_at", "total", "failures"))
        if (report.get("version") != 1 or type(ts) not in (int, float)
                or not 0 <= time.time() - ts <= _HEALTH_REPORT_MAX_AGE
                or type(total) is not int or total <= 0
                or type(failures) is not int or not 0 < failures <= total):
            return health
    except (OSError, ValueError, KeyError, TypeError):
        return health
    row = health or {"alive": None, "motion": "unknown"}
    return {**row, "condition": "abnormal", "reason": "health-check", "since": ts}


# The core's recovery record (core_recovery.v1), read by the adapter's injected reader; a
# standalone sparrow and a pool worker's lane have none, and their beats carry no such block.
_CORE_RECOVERY_READER = globals().get("_SUTANDO_CORE_RECOVERY_READER")
CORE_RECOVERY_CAPABILITY = "core_recovery.v1"
CORE_RECOVERY_MAX_BYTES = 4096
# A broker that refuses the beat with the block gets beats without it for this long.
CORE_RECOVERY_REFUSED_BACKOFF_S = 3600.0
_core_recovery_refused_until = 0.0
_core_recovery_logged = None


def _log_recovery_sent(payload: dict) -> None:
    """One log line per change of the record the broker accepted: its state and incident, the
    proof a live run reads that health.recovery left the Mac. Nothing else of it is logged."""
    global _core_recovery_logged
    rec = (payload.get("health") or {}).get("recovery")
    key = (rec.get("state"), rec.get("incident")) if isinstance(rec, dict) else None
    if key is not None and key != _core_recovery_logged:
        _log(f"heartbeat carried {CORE_RECOVERY_CAPABILITY}: state={key[0]} incident={key[1]}")
    _core_recovery_logged = key


def _core_recovery() -> "dict | None":
    """The adapter's record when it has one and it fits the bound, else None. Never raises."""
    if not callable(_CORE_RECOVERY_READER) or time.time() < _core_recovery_refused_until:
        return None
    try:
        rec = _CORE_RECOVERY_READER()
        if isinstance(rec, dict) and len(json.dumps(rec)) <= CORE_RECOVERY_MAX_BYTES:
            return rec
    except Exception:  # noqa: BLE001 -- the record is advisory; the beat goes out without it
        pass
    return None


def _with_recovery(health: "dict | None") -> "dict | None":
    rec = _core_recovery()
    if rec is None:
        return health
    return {**(health or {"alive": None, "motion": "unknown"}), "recovery": rec}


# The agent's runtime profile (runtime_profile.v1). An injected reader always wins (None too); else a bridge
# serving a claude-local job's root reads that agent's own (claude_local_profile), any other sends none.
def _runtime_profile_reader(scope: dict):
    """The injected reader when the start script defined one (None included), else the claude-local one."""
    if "_SUTANDO_RUNTIME_PROFILE_READER" in scope:
        return scope["_SUTANDO_RUNTIME_PROFILE_READER"]
    return claude_local_profile.Reader(lambda: TASKS_DIR)


_RUNTIME_PROFILE_READER = _runtime_profile_reader(globals())
RUNTIME_PROFILE_CAPABILITY = "runtime_profile.v1"
RUNTIME_PROFILE_MAX_BYTES = 8192
# Between beats the profile is re-read this often; a change sends the beat early.
RUNTIME_PROFILE_CHECK_S = 15.0
_runtime_profile_refused_until = 0.0
_runtime_profile_checked_at = 0.0
_runtime_profile_sent = None


def _runtime_profile() -> "dict | None":
    """The adapter's profile when it has one and it fits the bound, else None. Never raises."""
    if not callable(_RUNTIME_PROFILE_READER) or time.time() < _runtime_profile_refused_until:
        return None
    try:
        block = _RUNTIME_PROFILE_READER()
        if isinstance(block, dict) and len(json.dumps(block)) <= RUNTIME_PROFILE_MAX_BYTES:
            return block
    except Exception:  # noqa: BLE001 -- the profile is advisory; the beat goes out without it
        pass
    return None


# The core's Claude quota (quota_status.v1) for the agent sidebar, through the adapter's injected
# reader, which debounces it; like the recovery block, absent on a standalone sparrow.
_QUOTA_STATUS_READER = globals().get("_SUTANDO_QUOTA_STATUS_READER")
QUOTA_STATUS_CAPABILITY = "quota_status.v1"
QUOTA_STATUS_MAX_BYTES = 1024
_quota_status_refused_until = 0.0
# The block's optional model-scoped lanes; a broker that refuses them gets the block without them.
QUOTA_SCOPED_LANES_KEY = "weekly_scoped"
_quota_scoped_refused_until = 0.0


# Why there is no quota block (quota_state.v1), sent in its place; a broker that refuses it gets none.
_QUOTA_STATE_READER = globals().get("_SUTANDO_QUOTA_STATE_READER")
QUOTA_STATE_CAPABILITY = "quota_state.v1"
QUOTA_STATES = {"unconfirmed": ("account_changed",)}
_quota_state_refused_until = 0.0
# The account's own reading a quota state may carry (never a limit state); a broker that refuses it gets none.
QUOTA_ACCOUNT_READING_KEY = "account_reading"
# What the broker lists in `accepts` when it takes the reading; one place, the name may still change.
QUOTA_ACCOUNT_READING_ACCEPT = "quota_state.account_reading"
QUOTA_ACCOUNT_READING_MAX_BYTES = 768
_QUOTA_READING_WINDOWS = ("five_hour", "seven_day")
_quota_reading_refused_until = 0.0
# What the LAST heartbeat answer said the broker accepts: empty at start and for an answer without `accepts`.
_broker_accepts: "frozenset[str]" = frozenset()
# What the account reading was taken for (opaque to the bridge), re-checked by the adapter at the moment of sending.
_quota_reading_basis = None
_QUOTA_READING_CHECK = globals().get("_SUTANDO_QUOTA_READING_CHECK")


def _note_broker_accepts(reply) -> None:
    """Keep what the heartbeat answer lists as accepted, replacing the last answer's list."""
    global _broker_accepts
    listed = reply.get("accepts") if isinstance(reply, dict) else None
    _broker_accepts = frozenset(x for x in listed if isinstance(x, str)) if isinstance(listed, list) else frozenset()


def _quota_num(value) -> "float | None":
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return float(value) if ok else None


def _quota_account_reading(got) -> "dict | None":
    """The account reading in exactly its contract shape, else None (it is dropped, not repaired)."""
    if not isinstance(got, dict) or got.get("scope") != "account" or _quota_num(got.get("checked_at")) is None:
        return None
    if not set(got) <= {"scope", "checked_at", *_QUOTA_READING_WINDOWS}:
        return None  # the broker takes exact keys
    out = {"scope": "account", "checked_at": min(int(got["checked_at"]), int(time.time()))}  # never ahead of now
    for name in _QUOTA_READING_WINDOWS:
        win = got.get(name)
        if win is None:
            continue
        if not isinstance(win, dict) or set(win) != {"used_pct", "resets_at"}:
            return None
        used = _quota_num(win.get("used_pct")) if isinstance(win, dict) else None
        reset = _quota_num(win.get("resets_at")) if isinstance(win, dict) else None
        if used is None or reset is None or not 0 <= used <= 100:
            return None
        out[name] = {"used_pct": used, "resets_at": int(reset)}
    return out if len(out) > 2 and len(json.dumps(out)) <= QUOTA_ACCOUNT_READING_MAX_BYTES else None


def _without_stale_reading(payload: dict) -> dict:
    """`payload` carrying, at the moment of sending, the account reading the adapter rebuilds now for
    the basis the captured one was taken for (its own date and windows checked now, never the captured
    ones): the payload's reading is replaced by it, or dropped when the last answer no longer lists the
    field, the basis changed, or the adapter has no current reading in the contract's shape."""
    state = (payload.get("health") or {}).get("quota_state")
    if not isinstance(state, dict) or QUOTA_ACCOUNT_READING_KEY not in state:
        return payload
    fresh = None
    try:
        if QUOTA_ACCOUNT_READING_ACCEPT in _broker_accepts and callable(_QUOTA_READING_CHECK):
            fresh = _quota_account_reading(_QUOTA_READING_CHECK(_quota_reading_basis))
    except Exception:  # noqa: BLE001 -- unsure is not current
        fresh = None
    kept = {k: v for k, v in state.items() if k != QUOTA_ACCOUNT_READING_KEY}
    return {**payload, "health": {**payload["health"], "quota_state": (
        kept if fresh is None else {**kept, QUOTA_ACCOUNT_READING_KEY: fresh})}}


def _quota_state() -> "dict | None":
    """The adapter's reason for no quota block, only in the contract's exact shape. Never raises."""
    if not callable(_QUOTA_STATE_READER) or time.time() < _quota_state_refused_until:
        return None
    try:
        got = _QUOTA_STATE_READER()
        state, reason = got.get("state"), got.get("reason")
        if got.get("v") == 1 and isinstance(state, str) and reason in QUOTA_STATES.get(state, ()):
            out = {"v": 1, "state": state, "reason": reason}
            reading = None if (time.time() < _quota_reading_refused_until
                               or QUOTA_ACCOUNT_READING_ACCEPT not in _broker_accepts) \
                else _quota_account_reading(got.get(QUOTA_ACCOUNT_READING_KEY))
            global _quota_reading_basis
            if reading is not None:
                out[QUOTA_ACCOUNT_READING_KEY] = reading
                _quota_reading_basis = got.get("_basis")
            return out
    except Exception:  # noqa: BLE001 -- advisory; the beat goes out without it
        pass
    return None


def _without_scoped_lanes(block: dict) -> dict:
    return {k: v for k, v in block.items() if k != QUOTA_SCOPED_LANES_KEY}


def _quota_status() -> "dict | None":
    """The adapter's quota block when it has one and it fits the bound, else None. Never raises."""
    if not callable(_QUOTA_STATUS_READER) or time.time() < _quota_status_refused_until:
        return None
    try:
        block = _QUOTA_STATUS_READER()
        if isinstance(block, dict) and time.time() < _quota_scoped_refused_until:
            block = _without_scoped_lanes(block)
        if isinstance(block, dict) and len(json.dumps(block)) <= QUOTA_STATUS_MAX_BYTES:
            return block
    except Exception:  # noqa: BLE001 -- the block is advisory; the beat goes out without it
        pass
    return None


def _profile_key(profile: "dict | None") -> "str | None":
    return None if profile is None else json.dumps({k: v for k, v in profile.items() if k != "reported_at"},
                                                   sort_keys=True)


def _send_heartbeat(payload: dict, base: "dict | None") -> tuple:
    """POST the beat; a 400/422 drops the quota state first, then the quota block's scoped lanes,
    then the profile, then the recovery and quota blocks."""
    global _core_recovery_refused_until, _runtime_profile_refused_until, _quota_status_refused_until
    global _quota_scoped_refused_until, _quota_state_refused_until, _quota_reading_refused_until
    while True:
        try:
            payload = _without_stale_reading(payload)
            return _req("POST", "/v1/heartbeat", payload, timeout=10), payload
        except urllib.error.HTTPError as e:
            extra = [k for k in ("recovery", "quota") if k in (payload.get("health") or {})]
            if e.code not in (400, 422):
                raise
            quota = (payload.get("health") or {}).get("quota")
            held_state = (payload.get("health") or {}).get("quota_state")
            if isinstance(held_state, dict) and QUOTA_ACCOUNT_READING_KEY in held_state:
                _quota_reading_refused_until = time.time() + CORE_RECOVERY_REFUSED_BACKOFF_S
                _log(f"heartbeat refused with the quota state's {QUOTA_ACCOUNT_READING_KEY}: HTTP {e.code}"
                     " — sending the state without it")
                payload = {**payload, "health": {**payload["health"], "quota_state": {
                    k: v for k, v in held_state.items() if k != QUOTA_ACCOUNT_READING_KEY}}}
            elif "quota_state" in (payload.get("health") or {}):
                _quota_state_refused_until = time.time() + CORE_RECOVERY_REFUSED_BACKOFF_S
                _log(f"heartbeat refused with {QUOTA_STATE_CAPABILITY}: HTTP {e.code} — sending without it")
                payload = {**payload, "health": {k: v for k, v in payload["health"].items() if k != "quota_state"},
                           "capabilities": [c for c in payload["capabilities"] if c != QUOTA_STATE_CAPABILITY]}
            elif isinstance(quota, dict) and QUOTA_SCOPED_LANES_KEY in quota:
                _quota_scoped_refused_until = time.time() + CORE_RECOVERY_REFUSED_BACKOFF_S
                _log(f"heartbeat refused with the quota block's {QUOTA_SCOPED_LANES_KEY}: HTTP {e.code}"
                     " — sending the block without them")
                payload = {**payload, "health": {**payload["health"], "quota": _without_scoped_lanes(quota)}}
            elif "runtime_profile" in payload:
                _runtime_profile_refused_until = time.time() + CORE_RECOVERY_REFUSED_BACKOFF_S
                _log(f"heartbeat refused with {RUNTIME_PROFILE_CAPABILITY}: HTTP {e.code} — sending without it")
                payload = {k: v for k, v in payload.items() if k != "runtime_profile"}
                payload["capabilities"] = [c for c in payload["capabilities"] if c != RUNTIME_PROFILE_CAPABILITY]
            elif extra:
                if "recovery" in extra:
                    _core_recovery_refused_until = time.time() + CORE_RECOVERY_REFUSED_BACKOFF_S
                if "quota" in extra:
                    _quota_status_refused_until = time.time() + CORE_RECOVERY_REFUSED_BACKOFF_S
                _log(f"heartbeat refused with the {' and '.join(extra)} block: HTTP {e.code} — sending without it")
                drop = ({CORE_RECOVERY_CAPABILITY, QUOTA_STATUS_CAPABILITY}
                        | (set() if base is not None else {"worker_health.v1"}))
                payload = {k: v for k, v in payload.items() if k != "health"}
                payload["capabilities"] = [c for c in payload["capabilities"] if c not in drop]
                if base is not None:
                    payload["health"] = base
            else:
                raise


def _with_quota(health: "dict | None") -> "dict | None":
    block = _quota_status()
    if block is not None:
        return {**(health or {"alive": None, "motion": "unknown"}), "quota": block}
    state = _quota_state()  # only ever in place of the block, never beside it
    return health if state is None else {**(health or {"alive": None, "motion": "unknown"}), "quota_state": state}


def _post_heartbeat(inflight: set[str], force: bool = False) -> bool:
    """Best-effort liveness + core-status ping. Liveness feeds hosted dashboards;
    the status/step feed the broker's presence sweep (agent working/available/…)."""
    global _heartbeat_retry_at, _heartbeat_backoff, _last_heartbeat_at, _last_core_health
    global _runtime_profile_checked_at, _runtime_profile_sent
    now = time.time()
    # Ahead of every early return: a Stop reaches a running task only through these beats.
    _post_task_beats(inflight, force=force)
    _publish_task_steps(inflight)
    if _heartbeat_retry_at and now < _heartbeat_retry_at:
        return False
    health = (health_command.with_motion(_HEALTH_COMMAND.row(), bool(inflight))
              if _HEALTH_COMMAND else _core_health(_health_snapshot()))
    core_health = health
    if not _HEALTH_COMMAND:
        # A connector says itself why it cannot answer; the core's files are not about it.
        health = health_command.with_motion(stop_report.row(_STATE, now), bool(inflight)) or health
    base = _diagnostic_health(health)
    health = _with_quota(_with_recovery(base))
    changed = health is not None and health != _last_core_health
    due = force or changed or now - _last_heartbeat_at >= HEARTBEAT_INTERVAL
    if not due and now - _runtime_profile_checked_at < RUNTIME_PROFILE_CHECK_S:
        return False
    _runtime_profile_checked_at = now
    profile = _runtime_profile()
    if not due and _profile_key(profile) == _runtime_profile_sent:
        return False
    _last_heartbeat_at = now
    _last_core_health = health
    # Diagnostics stay separate; liveness still invalidates obsolete work reports.
    _status, _step = _reported_core_status(None if _HEALTH_COMMAND else core_health)
    try:
        payload = {
            "client": "sutando-gateway-client",
            "protocol_version": 1,
            "provider": PROVIDER,
            "tier": LOCAL_TIER,
            "inflight": len(inflight),
            "package_version": _PACKAGE_VERSION,
            "capabilities": ["task-ack", "heartbeat", "result-skip-markers",
                             "core-status", "team-collaborator", *_declared_contracts()],
        }
        installed = installed_package.version()
        if installed is not None:
            payload["installed_version"] = installed
        # Only include when present so a status-less node never clobbers the
        # broker's last-known core-status (the broker only records on presence).
        if _status is not None:
            payload["status"] = _status
        if _step is not None:
            payload["step"] = _step
        if health is not None:
            payload["health"] = health
            payload["capabilities"].append("worker_health.v1")
            if "recovery" in health:
                payload["capabilities"].append(CORE_RECOVERY_CAPABILITY)
            if "quota" in health:
                payload["capabilities"].append(QUOTA_STATUS_CAPABILITY)
            if "quota_state" in health:
                payload["capabilities"].append(QUOTA_STATE_CAPABILITY)
        if profile is not None:
            payload["runtime_profile"] = profile
            payload["capabilities"].append(RUNTIME_PROFILE_CAPABILITY)
        card_input.sweep(_STATE)        # a card value nobody took goes within its TTL, with or without clicks
        reply, payload = _send_heartbeat(payload, base)
        _note_broker_accepts(reply)
        _runtime_profile_sent = _profile_key(payload.get("runtime_profile"))
        _log_recovery_sent(payload)
        _heartbeat_retry_at, _heartbeat_backoff = 0.0, 0.0
        _record_setup_hint(reply)
        _refresh_served_setup(reply)
        return True
    except urllib.error.HTTPError as e:
        if e.code in (404, 405):
            _heartbeat_backoff = min(max(_heartbeat_backoff * 2, HEARTBEAT_INTERVAL),
                                     HEARTBEAT_UNSUPPORTED_MAX_BACKOFF)
            _heartbeat_retry_at = time.time() + _heartbeat_backoff
            _log(f"gateway does not support heartbeat — retrying in {_heartbeat_backoff:.0f}s")
            return False
        if e.code in (401, 403):
            raise
        _log(f"heartbeat failed: HTTP {e.code} — continuing")
        return False
    except _NETWORK_ERRORS as e:
        _log(f"heartbeat network error: {diagnostics.describe(e)} — continuing")
        return False


# Room Actions go as the agent's MCP proxy sends them: a delegation minted from the relay credential,
# then one stateless tools/call on the lane's MCP endpoint (the relay bearer is refused there).
AGENT_ACCESS_MINT_PATH = "/api/v1/mcp/agent-access-tokens"
MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_AUTH_CODE = "AUTHENTICATION_FAILED"  # the proxy's in-band auth failure, read from content[0]
MINT_RATE_LIMIT_S = 60.0  # the mint allows 30 per 60 s per agent, shared with its MCP tools
TOKEN_TTL_MAX_S = 3600.0
MCP_REPLY_MAX = 1 << 20
_AGENT_ACCESS = {"token": "", "until": 0.0, "penalty_until": 0.0}
_AGENT_ACCESS_LOCK = threading.Lock()


class MintRateLimited(RuntimeError):
    """The mint answered 429: no mint for MINT_RATE_LIMIT_S."""


def _agent_access_token(refresh: bool = False) -> str:
    """This lane's MCP delegation: minted with the relay bearer (POST, no body -> {access_token,
    expires_in}), reused until a minute before it expires; `refresh` mints again."""
    with _AGENT_ACCESS_LOCK:
        now = time.monotonic()
        if not refresh and _AGENT_ACCESS["token"] and now < _AGENT_ACCESS["until"]:
            return _AGENT_ACCESS["token"]
        if now < _AGENT_ACCESS["penalty_until"]:
            raise MintRateLimited("the mint is rate limited; not minting yet")
        _AGENT_ACCESS.update(token="", until=0.0)
        try:
            out = _req("POST", AGENT_ACCESS_MINT_PATH, None, timeout=10, origin=True)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                exc.close()
                _AGENT_ACCESS["penalty_until"] = now + MINT_RATE_LIMIT_S
                raise MintRateLimited("the mint answered 429; backing off") from None
            raise
        token = out.get("access_token") if isinstance(out, dict) else None
        if not isinstance(token, str) or not token:
            raise ValueError("the mint endpoint returned no access token")
        _SECRETS.register(token)
        try:
            ttl = float(out.get("expires_in") or 900)
        except (TypeError, ValueError):
            ttl = 900.0
        ttl = min(ttl, TOKEN_TTL_MAX_S) if math.isfinite(ttl) else 900.0
        _AGENT_ACCESS.update(token=token, until=now + max(30.0, ttl - 60.0))
        return token


def _lane_mcp_url() -> str:
    """This lane's MCP endpoint, from its gateway's DotSpace (no fetch: a hot path)."""
    return _dotspace_for(urllib.parse.urlsplit(URL).hostname or "", fetch=_NO_FETCH).mcp_url


def _mcp_envelope(result: dict) -> dict:
    """A tool result's JSON: its structuredContent, else the last content text that is a JSON object
    (a success carries a sentence first, an error its envelope alone)."""
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    for item in reversed(result.get("content") or []):
        try:
            value = json.loads(item.get("text") or "")
        except (ValueError, AttributeError, TypeError):
            continue
        if isinstance(value, dict):
            return value
    return {}


def _mcp_tool(name: str, arguments: dict, timeout: int = 10) -> dict:
    """One MCP tools/call on this lane's endpoint with its delegation; the tool's envelope, with
    `is_error` set on a tool error. A rejected delegation (HTTP 401 or an auth envelope) is minted once
    more. Raises HTTPError on any other HTTP failure, ValueError on a reply that is not JSON-RPC."""
    url = _lane_mcp_url()
    if not url:
        raise LookupError("this lane's homeserver names no MCP endpoint")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": arguments}}).encode()
    for attempt in (0, 1):
        token = _agent_access_token(refresh=attempt > 0)
        try:
            with gateway_instance.gateway_call(url):
                req = urllib.request.Request(url, data=body, method="POST")
                for key, value in (("Authorization", f"Bearer {token}"), ("Content-Type", "application/json"),
                                   ("Accept", "application/json"), ("MCP-Protocol-Version", MCP_PROTOCOL_VERSION),
                                   ("User-Agent", "sutando-gateway-client/1.0")):
                    req.add_header(key, value)
                with gateway_instance.urlopen(req, timeout=timeout) as resp:
                    rpc = json.loads(resp.read(MCP_REPLY_MAX))
        except urllib.error.HTTPError as exc:
            # The safe diagnostic (an error code, never the body) is read here, the one place the
            # response is still open; _send_task_step and the publisher log it (#6116).
            try:
                code, err_body = task_attempts.error_code_of(exc.read(65536).decode("utf-8", "replace"))
                error = err_body.get("error")
                code = code or err_body.get("code") or (error.get("code") if isinstance(error, dict) else None)
                exc.task_step_error_code = diagnostics.code_field(code, URL)
            except (OSError, ValueError):
                exc.task_step_error_code = None
            finally:
                exc.close()
            if exc.code == 401 and attempt == 0:
                continue
            raise
        result = rpc.get("result") if isinstance(rpc, dict) else None
        if not isinstance(result, dict):
            raise ValueError("the MCP endpoint did not answer the call")
        envelope = _mcp_envelope(result)
        if result.get("isError"):
            if envelope.get("code") == MCP_AUTH_CODE and attempt == 0:
                continue
            return {**envelope, "is_error": True}
        return envelope


def _send_task_step(payload: dict):
    """room.task.progress as room.action.execute through this lane's MCP endpoint. Not deployed (a 404
    from the mint or the endpoint, no MCP endpoint, or the Action not available here) is a skip."""
    try:
        out = _mcp_tool("room.action.execute", payload)
    except LookupError:
        return {"status": "not_deployed"}
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code != 404:
            raise
        return {"status": "not_deployed", "http_status": exc.code,
                "error_code": getattr(exc, "task_step_error_code", None)}
    if out.get("is_error") and out.get("code") in ("NOT_FOUND", "ACTION_NOT_FOUND"):
        return {"status": "not_deployed"}
    return out


# Host-injected (local task id) -> its published status (phase_line.published_status), whose typed
# fields are all a published step carries. None (standalone default): the latest activity row's text.
TASK_STATUS: Callable[[str], "dict | None"] | None = None
_STEP_PUBLISHER = task_step_publisher.StepPublisher(_STATE, _send_task_step, _log)


TASK_STEP_PUBLICATION_ENABLED = None
_STEP_PUSH_THREAD = None
_STEP_PUSH_LOCK = threading.Lock()


def _step_publication_enabled() -> bool:
    try:
        return callable(TASK_STEP_PUBLICATION_ENABLED) and TASK_STEP_PUBLICATION_ENABLED() is True
    except Exception:
        return False


def _publish_task_steps(inflight: set[str]) -> None:
    global _STEP_PUSH_THREAD
    if not _step_publication_enabled() or not inflight or not _publication_permitted():
        return
    with _STEP_PUSH_LOCK:
        if _STEP_PUSH_THREAD is not None and _STEP_PUSH_THREAD.is_alive():
            return
        _STEP_PUSH_THREAD = threading.Thread(target=_publish_task_steps_now, args=(set(inflight), inflight),
                                             name="task-step-publisher", daemon=True)
        _STEP_PUSH_THREAD.start()


def _publish_task_steps_now(inflight: set[str], live: "set[str] | None" = None) -> None:
    """One snapshot now and, while `live` (the outbound worker's own set) still holds tasks, another
    every INTERVAL: a step then reaches the ledger within the publisher's own throttle, not after
    the next relay poll (up to POLL_WAIT later). Ends with the set, the switch or the ownership."""
    try:
        _publish_task_steps_snapshot(inflight, live)
        while live:
            time.sleep(task_step_publisher.INTERVAL)
            if not live or not _step_publication_enabled() or not _publication_permitted():
                return
            try:
                now = set(live)
            except RuntimeError:  # the outbound worker changed the set mid-copy: next INTERVAL
                continue
            _publish_task_steps_snapshot(now, live)
    except Exception as exc:
        _log(f"task step publisher failed ({type(exc).__name__}); continuing")


def _publish_task_steps_snapshot(inflight: set[str], live: "set[str] | None" = None) -> None:
    """`inflight` is the snapshot to publish for; `live` the outbound worker's own set, re-read right
    before each send so a task retired meanwhile (its result delivered) is never stepped again."""
    tasks = {}
    for tid in inflight:
        if not gateway_instance.owns(tid, GATEWAY_INSTANCE):
            continue
        wire = _broker_tid(tid)
        if not _valid_tid(wire) or (RESULTS_DIR / f"{tid}.txt").exists():
            continue
        if _ATTEMPTS is not None:
            rec = _ATTEMPTS.entry(wire)
            if (rec is task_attempts.UNKNOWN or isinstance(rec, dict) and
                    (rec.get("finished") or rec.get("fenced") or _run_tid(wire, rec) != tid)):
                continue
        path = find_task_file(TASKS_DIR, tid) or find_archived_task(TASKS_DIR, tid)
        if path is None:
            continue
        try:
            headers = local_task_protocol.parse_task_headers(path.read_text()).headers
            gen = int(headers.get("execution_generation", ""))
        except (OSError, ValueError):
            continue
        if _ATTEMPTS is not None and isinstance(rec, dict) and rec.get("execution_generation") != gen:
            continue
        if headers.get("task_id") != wire or headers.get("id") != tid or _only_read(tid) is not False:
            continue
        tasks[tid] = {"task_id": wire, "execution_generation": gen,
                      "room_id": headers.get("source_room_id") or headers.get("channel_id")}
    _STEP_PUBLISHER.status_of = TASK_STATUS
    _STEP_PUBLISHER.publish(tasks, open_now=lambda tid: (live is None or tid in live)
                            and not (RESULTS_DIR / f"{tid}.txt").exists())


def _claim_ack(wire_tid: str, lease_id: "str | None", local: "str | None" = None, durable: bool = False,
               owner: str = "pending_ack"):
    """The ack's claim on the serve under `lease_id`, the run's own or one held pending: "elsewhere"
    when the attempt holds neither, None when it cannot be read or the claim could not be saved. The
    claim carries who retries it, so an open claim alone is enough to recover the ack."""
    with _ATTEMPTS.transition(wire_tid) as t:
        rec = t.rec
        if rec is task_attempts.UNKNOWN:
            return None
        pending = rec.get("pending_serve") if isinstance(rec, dict) else None
        held = isinstance(pending, dict) and pending.get("lease") == lease_id
        if not rec or not (rec.get("lease_id") == lease_id or held):
            return "elsewhere"
        return t.claim("ack", serve=lease_id, data={"retry_owner": owner, "local_tid": local or wire_tid,
                                                    "durable": bool(durable)})


def _superseded_by_held(rec, claim) -> bool:
    """Whether `claim` is the ack of the run's own lease while a newer serve is held: an answer that
    the lease is gone is about the lease, not the run, until the held serve's ack names a generation."""
    return (isinstance(rec, dict) and isinstance(rec.get("pending_serve"), dict)
            and rec.get("lease_id") == claim.get("serve"))


def _held_serve(rec, claim) -> bool:
    """Whether `claim` is the ack of the serve held pending, not of the run's own."""
    pending = rec.get("pending_serve") if isinstance(rec, dict) else None
    return (isinstance(pending, dict) and pending.get("lease") == claim.get("serve")
            and rec.get("lease_id") != claim.get("serve"))


def _ack_recorded_by_its_twin(rec, claim, gen) -> bool:
    """Whether another post of this same claim (same operation id) already recorded its serve's ack,
    for the generation this answer names; an answer naming none keeps the bound one, as record_ack does."""
    return (isinstance(rec, dict) and rec.get("ack_op") == claim["op"] and rec.get("lease_id") == claim.get("serve")
            and rec.get("awaiting_ack") is False and (gen is None or rec.get("execution_generation") == gen))


def _commit_ack(wire_tid: str, claim, doc, open_turn: bool = True) -> str:
    """Commit what the ack claimed by `claim` settles: "recorded" once its generation, the end of
    the ack wait and the broker's lease contract are on disk; "stale" when the claim no longer owns
    the attempt (another serve or a retirement came first), so nothing is moved; else "unrecorded".
    The ack of a held serve decides its generation: the run's own is adopted, a newer one replaces it."""
    gen = doc.get("execution_generation") if isinstance(doc, dict) else None
    gen = gen if type(gen) is int and gen >= 1 else None
    if _held_serve(_ATTEMPTS.entry(wire_tid), claim):
        return _decide_held_serve(wire_tid, claim, doc, gen, open_turn)
    with _ATTEMPTS.transition(wire_tid) as t:
        if t.rec is task_attempts.UNKNOWN:
            return "unrecorded"
        if not t.holds_claim(claim):
            t.release_claim(claim)
            if not _ack_recorded_by_its_twin(t.rec, claim, gen):
                _log(f"task {wire_tid}: ack for a serve this attempt no longer holds — not recorded")
            return "stale"
        rec = t.record_ack(claim, doc, _reenroll_identity() or None, open_turn=open_turn)
        if rec == "generation":
            t.release_claim(claim)
    if rec in ("stale", "generation"):
        return "stale"
    return _ack_recorded(rec, gen)


def _ack_unlanded(wire_tid: str, lease: "str | None") -> bool:
    """Whether an ack the broker accepted for `lease` has left its generation no way to reach the
    core: its serve still held, or the record holding it with its run neither on disk nor owed a
    publish. A record now holding another serve, or none, superseded or settled it."""
    rec = _ATTEMPTS.entry(wire_tid)
    if rec is task_attempts.UNKNOWN:
        return True
    if not isinstance(rec, dict) or not lease:
        return False
    pending = rec.get("pending_serve")
    if isinstance(pending, dict):
        return pending.get("lease") == lease
    if rec.get("lease_id") != lease or rec.get("finished"):
        return False
    run = rec.get("run")
    return not (isinstance(run, str) and (rec.get("owed_publish") == run or _run_id_used(run)))


def _ack_recorded(rec, gen) -> str:
    if not isinstance(rec, dict) or rec.get("awaiting_ack"):
        return "unrecorded"
    ok = gen is None or (rec.get("execution_generation") == gen and _ATTEMPTS.broker_names_leases() is True)
    return "recorded" if ok else "unrecorded"


def _decide_held_serve(wire_tid: str, claim, doc, gen, open_turn: bool) -> str:
    """The held serve's ack named its generation. The run's own generation (a lost ack) is adopted:
    the lease rotates onto the run and nothing re-executes. A newer one gets its own run: the earlier
    run is stopped, its open effects reconciled under their own operation ids, and its result never
    posted for the newer generation."""
    with _ATTEMPTS.transition(wire_tid) as t:
        if t.rec is task_attempts.UNKNOWN:
            return "unrecorded"
        if not t.holds_claim(claim):
            t.release_claim(claim)
            return "stale"
        adoptable = t.serve_adoptable(gen)
        if adoptable is task_attempts.UNKNOWN:
            return "unrecorded"
        pending = t.rec.get("pending_serve") if isinstance(t.rec.get("pending_serve"), dict) else {}
        ref = pending.get("reserve")
        if adoptable:
            # A run never published is owed, from this serve's own saved copy.
            owed = {} if _run_id_used(t.rec["run"]) else {"owed_publish": t.rec["run"], "owed_reserve": ref}
            rec = t.adopt_serve(claim, doc, _reenroll_identity() or None, open_turn=open_turn, owed=owed)
            adopted = True
        elif t.rec.get("finished") and (gen is None or gen == t.rec.get("execution_generation")):
            # The run already settled this generation: the re-serve has nothing left to run.
            rec, adopted = ({"execution_generation": gen} if t.abandon_serve() else None), True
        elif gen is None:
            rec, adopted = (t.rec if t.abandon_serve() and t.release_claim(claim) else None), True
        else:
            adopted = False
    if adopted:
        if isinstance(rec, dict):
            if not rec.get("owed_publish"):
                _drop_reserve(wire_tid, ref)
            _log(f"task {wire_tid}: re-served under the generation its run holds — the lease moves to the "
                 "run; nothing re-executes")
        return "stale" if rec in ("stale", "generation") else _ack_recorded(rec, gen)
    if not _reconcile_earlier_run(wire_tid):
        _log_backoff((wire_tid, "earlier-run-effects"), f"task {wire_tid}: its newer generation waits while "
                     "the earlier run's effects may still be under way")
        return "unrecorded"
    try:
        context = task_attempts.serve_context(_read_reserve(wire_tid, ref, pending.get("run"), pending.get("lease")))
    except _ReserveLost:
        context = {}                            # its publish fails the generation
    except OSError as e:
        _log_backoff((wire_tid, "reserve-unread"), f"task {wire_tid}: its held serve cannot be read now "
                     f"({diagnostics.describe(e)}) — its ack is retried")
        return "unrecorded"
    with _ATTEMPTS.transition(wire_tid) as t:
        if t.rec is task_attempts.UNKNOWN or not t.holds_claim(claim):
            return "unrecorded"
        earlier = t.rec.get("run")
        if not _stop_run(t, earlier, "a newer generation of this task runs as its own run"):
            return "unrecorded"
        root = _delivery_core().backend.root
        context = {**context, "earlier_run": earlier, "earlier_delivered": any(
            _really_delivered(_outbox_record(root, item))
            for c in t.claims("result") for item in c.get("items") or ())}
        rec = t.switch_run(claim, doc, context, _reenroll_identity() or None, open_turn=open_turn)
    if not isinstance(rec, dict):
        return "unrecorded"
    _log(f"task {wire_tid}: generation {rec['execution_generation']} gets its own run {rec['run']}; the "
         f"earlier run {earlier} is stopped and its result is never posted for it")
    return _ack_recorded(rec, gen)


def _reconcile_earlier_run(wire_tid: str) -> bool:
    """Before a newer generation replaces a run: every effect the run claimed is settled under its own
    operation id. A result the outbox never sent is taken back; one sent or refused is final; one that
    may be sending now waits. Its cancel-acks are sent again. False while any may still be under way."""
    rec = _ATTEMPTS.entry(wire_tid)
    if not isinstance(rec, dict):
        return False
    if any(c.get("kind") == "cancel-ack" for c in (rec.get("claims") or {}).values()):
        _drive_cancel_acks(wire_tid)
        rec = _ATTEMPTS.entry(wire_tid)
        if not isinstance(rec, dict) or any(c.get("kind") == "cancel-ack" for c in (rec.get("claims") or {}).values()):
            return False
    if not _end_unpublished_claims(wire_tid):
        return False                            # claimed, its file still there, not yet in the outbox
    rec = _ATTEMPTS.entry(wire_tid)
    if not isinstance(rec, dict):
        return False
    root = _delivery_core().backend.root
    for op, c in (rec.get("claims") or {}).items():
        if c.get("kind") != "result":
            continue
        published = _claim_published(wire_tid, op, c)
        if not published or published == task_attempts.UNKNOWN:
            return False
        for item in published:
            record = _outbox_record(root, item)
            if record == task_attempts.UNKNOWN:
                return False
            if (record or {}).get("status") in ("DELIVERED", "PARKED"):
                continue
            try:
                if not withdraw_unsent(root, item, lambda _payload: True):
                    return False
            except OSError as e:
                _log(f"task {wire_tid}: its earlier run's result could not be checked ({diagnostics.describe(e)})")
                return False
    return True


def _on_disk(path: Path) -> "bool | None":
    """Whether a name exists: None when it cannot be told, which no caller may read as absent."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None
    return True


def _outbox_record(root, item_id: str):
    """An outbox item's record, None when there is none, UNKNOWN when it exists and cannot be read."""
    try:
        record = read_item(root, item_id)
    except OSError:
        return task_attempts.UNKNOWN
    return task_attempts.UNKNOWN if isinstance(record, dict) and record.get("unreadable") else record


def _claim_published(wire_tid: str, op: str, claim: dict):
    """The outbox items a result claim's operation reached, among those the claim recorded before each
    publish; UNKNOWN when any of them cannot be read. A claim with none recorded published nothing."""
    root = _delivery_core().backend.root
    published = []
    for item in claim.get("items") or ():
        record = _outbox_record(root, item)
        if record == task_attempts.UNKNOWN:
            return task_attempts.UNKNOWN
        if ((record or {}).get("lifecycle") or {}).get("op") == op:
            published.append(item)
    return published


def _claimed_copy_present(tid: str, claim: dict) -> "bool | None":
    """Whether the exact reply a result claim was taken for is still at its name or its pin, by the
    identity the claim recorded; None when either name cannot be told."""
    file = claim.get("file")
    present = False
    for path in (RESULTS_DIR / f"{tid}.txt", disposal.pin_path(RESULTS_DIR, tid)):
        try:
            st = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return None
        present = present or not file or [st.st_dev, st.st_ino, st.st_mtime_ns] == list(file)[:3]
    return present


def _end_unpublished_claims(wire_tid: str) -> bool:
    """End every result claim whose exact reply the drain has durably disposed of without publishing it:
    nothing was sent. Files are read before the outbox, which a publish writes before the file goes.
    False while one's reply is still there with no item: its delivery may be under way."""
    with _ATTEMPTS.transition(wire_tid) as t:
        if not isinstance(t.rec, dict):
            return False
        open_ = True
        for c in t.claims("result"):
            tid = str((c.get("data") or {}).get("tid") or "")
            copy = _claimed_copy_present(tid, c) if tid else True
            published = _claim_published(wire_tid, c["op"], c)
            if copy is None or published == task_attempts.UNKNOWN:
                _log_backoff((wire_tid, "claim-unknown"), f"task {wire_tid}: result claim {c['op']} is kept — "
                             f"its {'reply' if copy is None else 'outbox item'} cannot be read; a newer "
                             "generation waits until read access is restored or the operator removes it")
                open_ = False
            elif copy:
                if not published:
                    _log_backoff((wire_tid, "claim-unsent"), f"task {wire_tid}: result claim {c['op']} is kept — "
                                 "its reply is still at its name, unsent; a newer generation waits until it is "
                                 "delivered or, if it cannot be read, moved to results/undelivered/")
                open_ = open_ and bool(published)
            elif not published:
                open_ = t.release_claim(c) and open_
        return open_


def _seat_took(tid: str, since: float) -> bool:
    """A live Codex app-server seat is running this generation of the task: it works on its own copy
    (<state>/codex-seat/<session>/payloads/<tid>.txt) and writes no agent-activity rows, so the activity
    test alone would withdraw the inbox file mid-turn. Evidence is a copy written no earlier than the inbox
    file (`since`, its mtime) in a seat folder whose `taking.lock` a running seat holds. The seat takes
    that lock only after clearing the copies an earlier seat left, so a copy an exited seat left behind,
    one a restarted seat inherited, or one of an older generation, takes nothing."""
    try:
        copies = list((_STATE / "codex-seat").glob(f"*/payloads/{glob.escape(tid)}.txt"))
    except OSError:
        return False
    for copy in copies:
        try:
            seen = copy.stat()
            if seen.st_mtime < since or not _seat_lock_held(copy.parent.parent / "taking.lock"):
                continue
            # The lock was read after the copy: a seat restarted in between holds it over a copy it did
            # not write. The seat replaces a copy whole, so the same file still there is the holder's.
            still = copy.stat()
        except OSError:
            continue
        if (still.st_ino, still.st_mtime_ns) == (seen.st_ino, seen.st_mtime_ns):
            return True
    return False


def _seat_lock_held(path: Path) -> bool:
    """Whether a running seat holds this lock (seat.py holds `taking.lock` exclusively once it serves)."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        from .file_lock import FLOCK as fcntl
        if fcntl is None:
            return False
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _core_took(tid: str, activity: "float | None", since: float) -> bool:
    """Whether a turn has worked on this task since `since`, its file's mtime. `activity` is the live log's answer; a
    turn's rows are gone from there within hours on a busy machine, so without one the older rows are asked too."""
    return (activity is not None and activity >= since or _seat_took(tid, since)
            or task_attempts.last_touched(_STATE, tid, since) is not None)


def _stop_run(t, run: "str | None", why: str) -> bool:
    """Stop a run a newer generation replaces: its untaken task file is withdrawn; once the core has
    taken it, a cancel naming that run asks the core to stop it. Its result, whenever it comes, has no
    live run and is quarantined. False when neither could be done."""
    answered = _on_disk(RESULTS_DIR / f"{run}.txt") if run else True
    if answered is None:
        return False                            # its result cannot be told: stopped next pass
    if answered or _own_copy_exists(run):
        return True
    activity = task_attempts.last_activity(_STATE, run)
    for path in [TASKS_DIR / f"{run}.txt", *TASKS_DIR.glob(f"{glob.escape(run)}.assigned-*")]:
        try:
            mtime = path.stat().st_mtime
            if _core_took(run, activity, mtime):
                break                           # the core's turn has touched it: taken
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as e:
            _log(f"task {run}: {why}, its task file could not be withdrawn ({diagnostics.describe(e)})")
            return False
        _log(f"task {run}: {why} — its untaken task file was withdrawn")
        return True
    if not (_task_pending(run) or activity is not None):
        return True                             # never taken and gone: nothing runs
    ctl = _queue_cancel_instruction(run, why)
    if ctl:
        _log(f"task {run}: {why} — its turn is asked to stop")
    return ctl is not None


def _ack_settled(wire_tid: str, claim) -> bool:
    """The ack claimed by `claim` answered `not leased`: the wait of its own serve ends; a held serve
    whose lease is gone ends without a run; an answer about another serve moves nothing. False when
    that could not be recorded."""
    with _ATTEMPTS.transition(wire_tid) as t:
        if t.rec is task_attempts.UNKNOWN:
            return False
        if not t.holds_claim(claim) or _superseded_by_held(t.rec, claim):
            return t.release_claim(claim)
        return t.ack_settled(claim.get("serve")) and t.release_claim(claim)


def _ack_fenced(tid: str, claim, raw: str, published: bool) -> bool:
    """An ack refused with a fencing code: the attempt is fenced, its pending ack retired and,
    when the task was published, its file withdrawn if untaken, else the core stopped. A refusal
    of an ack whose claim no longer owns the attempt moves nothing. False for any other answer."""
    if _ATTEMPTS is None or claim is None:
        return False
    code, err = task_attempts.error_code_of(raw)
    if code not in task_attempts.FENCING_CODES:
        return False
    wire_tid, lease_id = _broker_tid(tid), claim.get("serve")
    with _ATTEMPTS.transition(wire_tid) as t:
        if t.rec is task_attempts.UNKNOWN:
            return True                         # its pending ack is kept: the retry is refused again
        if not t.holds_claim(claim):
            t.release_claim(claim)
            _forget_pending_ack(tid, lease_id)
            _log(f"task ack for {tid}: refused ({code}) for a serve this attempt no longer holds — ignored")
            return True
        if code == "stale_execution_generation" and _superseded_by_held(t.rec, claim):
            t.release_claim(claim)
            _forget_pending_ack(tid, lease_id)
            _log(f"task ack for {tid}: refused ({code}) for the lease a held re-serve replaces — its own ack decides")
            return True
        if _held_serve(t.rec, claim):
            # The held serve never ran: it ends without a run. Only a task-wide answer fences the run.
            ref = (t.rec.get("pending_serve") or {}).get("reserve")
            if not (t.abandon_serve() and t.release_claim(claim)):
                return True
            _forget_pending_ack(tid, lease_id)
            _drop_reserve(wire_tid, ref)
            if code == "stale_execution_generation":
                _log(f"task ack for {tid}: its held re-serve was refused ({code}) — the run goes on")
                return True
        owed = _fence_owes(wire_tid, code, {**err, "error_code": code}) if published else {}
        verdict = t.fence({**err, "error_code": code}, **owed)
        if verdict.get("unsaved") or not t.release_claim(claim):
            return True                         # its pending ack is kept: the retry is fenced again
        _forget_pending_ack(tid, lease_id)
        if published:
            _settle_current(t)                  # idempotent: a repeated fence finds its work done
        _want_cancel_ack(t)
    _drive_cancel_acks(wire_tid)
    return True


def _fence_owes(wire_tid: str, code: str, error: dict) -> dict:
    """What a new fence owes the core, saved in the fence's own write: a closed task's withdrawal,
    else a cancel under an id fixed now (kept in `fence_ctl`: the control that stops this run)."""
    if code in CLOSED_CODES or code == "task_cancelled":
        return {"owed_close": {"why": _closed_why(error), "lost": closed_unread.lost_reason({**error, "error_code": code})}}
    ctl = _new_ctl_id()
    return {"owed_ctl": {"id": ctl, "reason": code}, "fence_ctl": ctl}


def _new_ctl_id() -> str:
    return f"task-ctl-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}{_INST_SUFFIX.replace('.', '-')}"


def _queue_cancel_instruction(tid: str, reason: str, ctl: "str | None" = None) -> "str | None":
    """Ask the core to stop its work on a task through its own cancel signal; the control
    task's id, or None when it could not be written."""
    now = time.time()
    ctl = ctl or _new_ctl_id()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    _make_tasks_dir()
    if not _durable_write(TASKS_DIR / f"{ctl}.txt",
                          task_attempts.cancel_task_text(tid, ctl, stamp, reason)):
        _log(f"task {tid}: cancel instruction not written — retried next beat")
        return None
    return ctl


def _ctl_written(ctl: str) -> "bool | None":
    """The control task is queued, taken, answered, archived or withdrawn: writing it again would
    repeat it. None when a name cannot be told: neither written nor cleared this pass."""
    marks = [_on_disk(TASKS_DIR / f".{ctl}.withdrawn"), _on_disk(RESULTS_DIR / f"{ctl}.txt")]
    if True in marks or _task_pending(ctl) or _archived_task_file(ctl) is not None or _delivered_copy_exists(ctl):
        return True
    return None if None in marks else False


def _run_tid(wire_tid: str, rec) -> str:
    """The local id of the run the record holds: the one its task file and result are named by."""
    run = rec.get("run") if isinstance(rec, dict) else None
    return run if isinstance(run, str) and run else _local_tid(wire_tid)


def _run_item(tid: str):
    """The outbox item of a woken run's own result (its episode's), None for any other run, UNKNOWN
    when the ledger cannot be read."""
    return _ATTEMPTS.run_item(tid) if _ATTEMPTS is not None else None


def _settle_ledger(inflight: "set[str]") -> None:
    """The retry owner of owed work is the ledger, not the in-flight set: every record that owes is
    held in flight (its failure result is posted from there) and settled each pass. One newly held
    is settled only once the in-flight set naming it is on disk."""
    _tell_closed_unread()                       # a note a crash or a full disk kept back
    owing = _ATTEMPTS.owing()
    if not owing:
        return
    records = _ATTEMPTS.records() or {}
    adopted = {_run_tid(w, records.get(w)) for w in owing} - inflight
    if adopted:
        if _hold_in_flight(inflight, adopted):
            _log(f"held in flight while their records owe work: {', '.join(sorted(adopted))}")
        else:
            owing = {w for w in owing if _run_tid(w, records.get(w)) not in adopted}
            _log_backoff(("owed", "unheld"), "records that owe work could not be held in flight yet "
                         f"({', '.join(sorted(adopted))}) — settled once they are")
    for wire_tid in sorted(owing):
        _settle_owed(wire_tid)
        _publish_owed_run(wire_tid, inflight)


def _publish_owed_run(wire_tid: str, inflight: "set[str]") -> None:
    """Publish the run a newer generation was given, from the serve held for it; the debt clears
    once the run is queued and in flight. A serve whose text is lost fails that generation instead."""
    view = _ATTEMPTS.owed_view(wire_tid)      # one snapshot: the run is published with its line, or not at all
    if view is task_attempts.UNKNOWN:
        _log_backoff((wire_tid, "rerun-unread"), f"task {wire_tid}: its owed run and what became of the "
                     "earlier attempt cannot be read — not published yet, retried next beat")
        return
    rec, earlier = view
    run = rec.get("owed_publish") if isinstance(rec, dict) else None
    if not isinstance(run, str) or run not in inflight and not _hold_in_flight(inflight, {run}):
        return
    rerun = _earlier_attempt(wire_tid, rec, earlier)
    ref = rec.get("owed_reserve")
    try:
        # An adopted run publishes the copy saved for the serve's candidate run, under the run's own id.
        owner = ref.get("run") if isinstance(ref, dict) else run
        task = {**_read_reserve(wire_tid, ref, owner, rec.get("lease_id")), "id": wire_tid}
        intake = task.pop(RESERVE_INTAKE_OWNER, "")  # from the copy just validated; none in a legacy one
    except _ReserveLost as e:
        with _ATTEMPTS.transition(wire_tid) as t:
            if isinstance(t.rec, dict) and t.rec.get("owed_publish") == run and _fail_unanswered(
                    t, run, DISPATCH_LOST_RESULT, f"its served task could not be read ({diagnostics.describe(e)})"):
                t.put(owed_publish=None, owed_reserve=None)
        return
    except OSError as e:
        _log_backoff((run, "reserve-unread"), f"task {run}: its served task cannot be read now "
                     f"({diagnostics.describe(e)}) — not published yet, retried next beat")
        return
    if not _write_task(task, run=run, rerun=rerun, woken=rec.get("wake_episode"),
                       intake_owner=intake if isinstance(intake, str) else ""):
        _log_backoff((run, "unpublished"), f"task {run}: its run is not published yet — retried next beat")
        return
    with _ATTEMPTS.transition(wire_tid) as t:
        if (isinstance(t.rec, dict) and t.rec.get("owed_publish") == run and t.rec.get("owed_reserve") == ref
                and t.put(owed_publish=None, owed_reserve=None)):
            pending = t.rec.get("pending_serve") if isinstance(t.rec.get("pending_serve"), dict) else {}
            if ref is not None or "reserve" in pending or not pending:
                _drop_reserve(wire_tid, ref)    # a legacy file another held serve still names stays


def _inflight_add(inflight: "set[str]", tid: str) -> None:
    with _INFLIGHT_MUTEX:                       # result workers and the poll loop share the set
        inflight.add(tid)


def _inflight_discard(inflight: "set[str]", tid: str) -> None:
    with _INFLIGHT_MUTEX:
        inflight.discard(tid)


def _hold_in_flight(inflight: "set[str]", tids: "set[str]") -> bool:
    """Add `tids` to the in-flight set only once a write holding them has committed."""
    with _INFLIGHT_MUTEX:
        if not _save_inflight(set(inflight) | tids):
            return False
        inflight |= tids
        return True


def _settle_owed(wire_tid: str) -> None:
    """Carry out what a saved fence, Stop or failure still owes, in the task's transition: no ack,
    wake or retirement moves the record between the read, the effect and the marker's clear. Only
    debts of the generation the record holds are carried out, never while a newer serve awaits its
    ack (the ack retracts them). Each marker is cleared only once its work is found done, so any
    failure or crash repeats the step."""
    with _ATTEMPTS.transition(wire_tid) as t:
        _settle_current(t)
    _drive_cancel_acks(wire_tid)


def _settle_current(t) -> None:
    rec = t.rec
    if not isinstance(rec, dict) or rec.get("awaiting_ack"):
        return
    tid, gen = _run_tid(t.wire, rec), rec.get("execution_generation")

    def due(debt):
        return isinstance(debt, dict) and debt.get("gen") == gen

    if due(rec.get("owed_close")):
        _withdraw_closed(t, str(rec["owed_close"].get("why")))
        rec = t.rec
        if not isinstance(rec, dict):
            return
    owed = rec.get("owed_ctl")
    if due(owed) and isinstance(owed.get("id"), str):
        ctl = owed["id"]
        written = _ctl_written(ctl)
        if written or written is False and _queue_cancel_instruction(str(owed.get("run") or tid), str(owed.get("reason")), ctl):
            t.put(owed_ctl=None)
    lost = rec.get("dispatch_lost")
    body = lost.get("body") if due(lost) else None
    if isinstance(body, str) and _on_disk(RESULTS_DIR / f"{tid}.txt") is False and not _own_copy_exists(tid):
        # The file is named in the record before it is published: only it is ever this failure.
        written = _write_if_absent(RESULTS_DIR / f"{tid}.txt", body, claim=lambda identity: t.put(
            dispatch_lost={**lost, "file": identity}))
        if written:
            _log(f"task {tid}: its owed failure result is written — posting it as failed")
            wake_outbound()
        elif written is False:
            _log_backoff((tid, "lost-unwritten"), f"task {tid}: its failure result could not be "
                         "written — retried next beat")
    _want_cancel_ack(t)


def _want_cancel_ack(t) -> None:
    """Claim the cancel-ack the attempt owes, once; `_drive_cancel_acks` sends it with no lock held."""
    body = t.cancel_ack_body()
    if body is not None and not t.claims("cancel-ack"):
        t.claim("cancel-ack", body=body)


def _drive_cancel_acks(wire_tid: str) -> None:
    """Send each claimed cancel-ack under its operation id, then commit it only while its claim
    still owns the attempt. A failed or unknown send leaves the claim for the next pass."""
    if _ATTEMPTS is None:
        return
    with _ATTEMPTS.transition(wire_tid) as t:
        claims = t.claims("cancel-ack")
    for c in claims:
        try:
            _req("POST", f"/v1/tasks/{urllib.parse.quote(wire_tid, safe='')}/cancel-ack",
                 _thawed(c.get("body")), timeout=10, operation_id=c["op"])
        except urllib.error.HTTPError as e:
            code, _ = task_attempts.http_error_code(e)
            if code not in ("no_cancel_pending", "task_not_found", "stale_execution_generation"):
                _log(f"task {wire_tid}: cancel-ack HTTP {e.code} {code} — retried next beat")
                continue
        except (OSError, ValueError, http.client.HTTPException) as e:
            _log(f"task {wire_tid}: cancel-ack failed ({diagnostics.describe(e)}) — retried next beat")
            continue
        with _ATTEMPTS.transition(wire_tid) as t:
            if not t.cancel_acked(c):
                t.release_claim(c)


def _thawed(value):
    return json.loads(json.dumps(value))


def _fence_attempt(wire_tid: str, error: dict) -> None:
    """A beat's fencing answer, acted on only while the record still holds the attempt the beat was
    sent for (its token): a newer serve, even one still awaiting its ack, is decided by its own ack."""
    with _ATTEMPTS.transition(wire_tid) as t:
        if t.beat_holds(error.get("token")):
            _fence_current(t, error)
    _drive_cancel_acks(wire_tid)


def _fence_current(t, error: dict) -> None:
    if error.get("error_code") == "task_cancelled":
        # A Stop on a running attempt is cooperative: a result the core still writes is delivered.
        if t.request_stop(error, stop_ctl=_new_ctl_id()):
            _settle_current(t)
        return
    code = str(error.get("error_code"))
    owed = _fence_owes(t.wire, code, error) if code in CLOSED_CODES or code == "stale_execution_generation" else {}
    if t.fence(error, **owed)["new"]:
        _settle_current(t)
    _want_cancel_ack(t)


CLOSED_CODES = ("task_already_terminal", "task_not_found")


def _closed_why(error: dict) -> str:
    reason = error.get("reason") or error.get("terminal_reason")
    return f"closed on the server ({error.get('error_code')}{f', {reason}' if reason else ''})"


def _earlier_run_at_work(tid: str) -> "str | bool | None":
    """The latest earlier run of this task the core took and has not answered: its turn goes on after a newer
    run replaced it. False when there is none, None when that cannot be told."""
    try:
        base, seq = local_task_protocol.split_run_id(tid)
    except ValueError:
        return False
    for n in range(seq - 1, 0, -1):
        run = base if n == 1 else f"{base}{local_task_protocol.RUN_SEPARATOR}{n}"
        answered = _on_disk(RESULTS_DIR / f"{run}.txt")
        if answered is None:
            return None
        if answered or _own_copy_exists(run) or _archived_task_file(run) is not None:
            continue
        if _task_pending(run) or task_attempts.last_activity(_STATE, run) is not None:
            return run
    return False


def _holder_of(tid: str, text: str) -> str:
    """The worker a closed task was for, "" for the inbox's own agent: whom the router gave it to, else whom it would have
    given it to, by the worker the task names or the one its room is bound to. The router decides about the note anew."""
    if TASK_ADDRESSEE is not None:
        return TASK_ADDRESSEE() or ""
    held, _blind = _delivery_recipient(tid)
    if held:
        return held
    if any((_STATE.parent / "deliveries" / _CORE_RECIPIENT / f"{tid}{state}").exists() for state in _DELIVERY_SUFFIXES):
        return ""
    headers = local_task_protocol.parse_task_headers_by_layout(text).headers
    if headers.get("requested_worker"):
        named = _one_line(headers["requested_worker"]).strip()
        return "" if named == _CORE_RECIPIENT else named
    try:
        bound = json.loads((_STATE / "bindings.json").read_text(encoding="utf-8"))["bindings"].get(headers.get("channel_id"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    first = bound[0] if isinstance(bound, list) and bound else bound
    return first if isinstance(first, str) and first != _CORE_RECIPIENT else ""


# A note the agent took up and gave no result to is done with this long after its last activity.
NOTE_QUIET_S = 1800


def _note_open(tid: str) -> bool:
    """Whether the agent still has this note before it: in the inbox, without a result, and not left lying."""
    if not _task_pending(tid) or _on_disk(RESULTS_DIR / f"{tid}.txt") or _delivered_copy_exists(tid):
        return False
    activity = task_attempts.last_activity(_STATE, tid) or task_attempts.last_touched(_STATE, tid, _queued_at(tid) or 0.0)
    return activity is None or time.time() - activity < NOTE_QUIET_S


def _note_known(tid: str) -> bool:
    """Whether this note was ever written: it is in the inbox or an archive, or there is a result for it."""
    return (_task_pending(tid) or _task_archived(tid) or _on_disk(RESULTS_DIR / f"{tid}.txt") is not False
            or _delivered_copy_exists(tid))


def _tell_closed_unread() -> None:
    for note in closed_unread.tell(CLOSED_UNREAD_FILE, TASKS_DIR, _new_note_id, _task_pending, _note_open, _note_known,
                                   _durable_write):
        _log(f"note {note}: names the messages the server closed before they were taken up")


def _new_note_id() -> str:
    return _new_ctl_id().replace("task-ctl-", "task-closed-", 1)


def _withdraw_closed(t, why: str) -> None:
    """A task the broker closed leaves the inbox if the core has not taken it up; once taken, or while the core
    is still on an earlier run of it, the core is asked to stop. Its result is settled by the fence either way, never posted. Its
    `owed_close` marker goes only when that is done, or with the cancel it becomes."""
    tid = _run_tid(t.wire, t.rec)
    answered = _on_disk(RESULTS_DIR / f"{tid}.txt")
    if answered is None:
        return                                  # cannot be told: its marker stays for the next pass
    if answered or _own_copy_exists(tid):
        closed_unread.forget(CLOSED_UNREAD_FILE, tid, _durable_write)
        t.put(owed_close=None)
        return
    earlier = _earlier_run_at_work(tid)
    if earlier is None:
        return
    # While the core is still on an earlier run of it, the message was taken up: the stop tells it, and no note does.
    lost = None if earlier else (t.rec.get("owed_close") or {}).get("lost")
    queued = [TASKS_DIR / f"{tid}.txt", *TASKS_DIR.glob(f"{glob.escape(tid)}.assigned-*")]
    activity = task_attempts.last_activity(_STATE, tid)
    for path in queued:
        try:
            mtime = path.stat().st_mtime
            if _core_took(tid, activity, mtime):
                break                           # the core's turn has touched it: taken
            # The record first: once the file is gone, nothing else here names the room and the sender.
            text = path.read_text(encoding="utf-8", errors="replace") if isinstance(lost, str) else ""
            if isinstance(lost, str) and not closed_unread.note(CLOSED_UNREAD_FILE, tid, text, lost, _holder_of(tid, text), _durable_write):
                if not closed_unread.may_go_unrecorded(tid):
                    _log_backoff((tid, "closed-unrecorded"), f"task {tid}: {why}, and could not be recorded as lost — "
                                 "its task file stays for now")
                    return
                _log(f"task {tid}: {why}; it was never taken up and could not be recorded as lost")
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as e:
            _log(f"task {tid}: {why}, its task file could not be withdrawn ({diagnostics.describe(e)})")
            break
        _log(f"task {tid}: {why} — its untaken task file was withdrawn")
        ctl = _new_ctl_id()
        if not earlier:
            t.put(owed_close=None)
        elif t.put(owed_close=None, owed_ctl={"id": ctl, "reason": why, "run": earlier}, fence_ctl=ctl):
            _log(f"task {tid}: {why} — the core is still on {earlier} and is asked to stop")
        _tell_closed_unread()
        return
    closed_unread.forget(CLOSED_UNREAD_FILE, tid, _durable_write)
    if t.rec.get("answer_offered"):
        answered = t.answered_here()
        if answered is None:
            return                              # cannot be told: its marker stays for the next pass
        if answered:
            t.settle_answer(owed_close=None)    # closed by its own answer: recorded, no stop
            return
    ctl = _new_ctl_id()
    if t.put(owed_close=None, owed_ctl={"id": ctl, "reason": why}, fence_ctl=ctl):
        _log(f"task {tid}: {why} — the core has taken it up and is asked to stop")


_last_task_beat_at = 0.0

# The fields that name the question: one a redaction would change is not the question it names.
_QUESTION_IDENTITY = ("question_id", "expected_revision")


# Fields and text openings the server sets only on a task it builds itself, never on a person's message.
_SERVER_BUILT_FIELDS = ("agent_trigger", "agent_trigger_id", "playbook", "automation_event", "summon", "hook",
                        "hook_id", "fire_id", "caused_by", "card_click", "hitl_action", "hitl_click", "asked_by",
                        "source_agent")
_SERVER_BUILT_TEXT = re.compile(
    r"\s*\[[\w. ]{1,20} (?:answer to your room question|approval outcome|outcome of the Action"
    r"|answer on the screen|Desktop remote action)", re.I)
# Any opening of the server's, also one this version cannot read, after invisible marks and sender prefixes. A
# prefix is the name in one word and a sender, in whatever form; an opening has a semicolon after its kind.
_SERVER_OPENING = re.compile(
    r"[\s\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]*(?:\[AG2Space\s[^\];]+\]\s*)*\[\s*(?:(?:"
    + "|".join(map(re.escape, local_task_protocol._MARKER_PRODUCTS)) + r")\b|AG2Space\b(?!\s[^\];]+\]))", re.I)


# The mention path adds these to a person's own message; unlike _NOT_A_NEW_MESSAGE (which keeps edits
# out and mentions out), they do not count against it there.
_MENTION_PATH_FIELDS = ("agent_trigger", "agent_trigger_id", "playbook")


def _event_task(task: dict) -> bool:
    """Whether the task is a trigger's, whatever its event type looks like: room.mention is a person's message."""
    return task.get("event_type") not in (None, "", "room.mention")


def _command_in_own_words_only(task: dict) -> bool:
    """Whether a command in this task's text is never acted on: only a task that is positively a
    person's own message (no event type but room.mention, a message interaction, no server mark, and
    no server opening left after the quoted blocks this version reads) is."""
    if _event_task(task):
        return True
    mention = task.get("event_type") == "room.mention"
    if task.get("interaction_type") not in (None, "", "message", *(("system_event",) if mention else ())):
        return True
    if any(task.get(k) not in (None, "", False, {}, []) for k in _SERVER_BUILT_FIELDS
           if not (mention and k in _MENTION_PATH_FIELDS)):
        return True
    text = str(task.get("task") or "")
    own = text[local_task_protocol.quoted_block_spans(text)[0] or 0:]
    return bool(_SERVER_BUILT_TEXT.match(text) or _SERVER_OPENING.match(own))


def _vault_handled(text: str, sender_tier: str, in_place: bool = False, store: bool = True) -> str:
    """`text` with each `vault set KEY VALUE` handled once: intercepted and stored for the owner,
    redacted for anyone else or when interception fails; never neither. Quoted text is redacted.
    `in_place`: nothing is stored, and only the command's own line or string is removed.
    `store=False`: the owner's text is cleaned as at its first serve, and nothing is stored."""
    quoted, own = _quoted_block_cleaned(text)
    return quoted + _own_words_vault_handled(own, sender_tier, in_place, store)


def _quoted_block_cleaned(text: str) -> "tuple[str, str]":
    """(the broker's quoted blocks, vault commands removed from the message they quote; the rest)."""
    start, reply = local_task_protocol.quoted_block_spans(text)
    redact = _vault_intercept_fns()[1] or _local_redact_vault_set
    if not start or reply is None:
        return redact(text[:start or 0]), text[start or 0:]
    begin, end, record, _label = reply
    cleaned = {k: redact(v) if isinstance(v, str) else v for k, v in record.items()}
    block = text[begin:end] if cleaned == record else json.dumps(cleaned, ensure_ascii=False)
    return redact(text[:begin]) + block + redact(text[end:start]), text[start:]


def _own_words_vault_handled(text: str, sender_tier: str, in_place: bool = False, store: bool = True) -> str:
    if in_place:
        return vault_set_grammar.redact_commands_in_place(text)
    intercept_fn, redact_fn = _vault_intercept_fns()
    fallback = redact_fn or _local_redact_vault_set
    if sender_tier != "owner" or intercept_fn is None:
        return fallback(text)
    try:
        result = intercept_fn(text) if store else intercept_fn(text, store=False)
    except Exception as e:  # noqa: BLE001 — a broken interceptor still redacts
        _log(f"[vault] intercept errored ({diagnostics.describe(e)}) — redacted, NOT stored")
        return fallback(text)
    if result.stored:
        _log(f"[vault] stored keys: {result.stored}")
    if result.failed:
        _log(f"[vault] store failed (still redacted): {result.failed}")
    return result.text


def _sender_tier_and_collaborator(task: dict) -> "tuple[str, bool]":
    """(effective sender tier, whether the collaborator engage rulebook applies): the ONE
    broker-attestation decision for a task, so task-write routing, vault handling and
    owner-activity recording can never read it differently from each other. A sender asking
    for team (`requested_access_tier: team`) whose broker attestation did not promote it is
    logged here — distinct from a plain guest message — on every call this function gets for
    that task (so a held-then-served task logs twice), since that gap (wire access_tier still
    `guest`, collaborator not `True`) is exactly what a not-yet-landed cross-homeserver
    collaborator attestation looks like, and this is the only place that otherwise swallows it."""
    attested, broker_collaborator = local_task_protocol.broker_attested_tier(
        task.get("access_tier"), task.get("requested_access_tier"), task.get("collaborator"))
    sender_tier = _tier_for(task.get("user_id"), attested)
    collaborator_enabled = broker_collaborator and sender_tier == "team"
    if (not collaborator_enabled and local_task_protocol.canonical_access_tier(
            task.get("requested_access_tier")) == "team" and task.get("collaborator") is not True):
        _log(f"task {task.get('id')}: requested team but the broker's collaborator attestation "
             f"was not True on this delivery (sender {task.get('user_id')!r}, room "
             f"{task.get('channel_id')!r}) — serving as {sender_tier}; a later redelivery with "
             "collaborator: true would be the attestation catching up")
    return sender_tier, collaborator_enabled


def _sender_tier(task: dict) -> str:
    return _sender_tier_and_collaborator(task)[0]


def _redact_quoted(value, found: set, redact=None):
    """`value` with every string in it, dict keys included, redacted: the vault grammar, which only
    redacts here and never intercepts or stores, then the signature scanner. Adds what it found."""
    if isinstance(value, str):
        unvaulted = (redact or _vault_intercept_fns()[1] or _local_redact_vault_set)(value)
        if unvaulted != value:
            found.add("vault command")
        r = filter_chat_secrets(unvaulted)
        found.update(r.secret_types)
        return r.text
    if isinstance(value, dict):
        return {_redact_quoted(k, found, redact): _redact_quoted(v, found, redact) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_quoted(v, found, redact) for v in value]
    return value


def _redacted_wake(wake: dict, found: set) -> dict:
    """`wake` with each of its texts redacted by itself, so that one answer never costs another or the request."""
    return _redact_quoted(wake, found, lambda text: vault_set_grammar.redact_vault_commands(
        text, placeholder=vault_set_grammar.IN_ANSWER))


def _redacted_question(question) -> "tuple[dict | None, tuple]":
    """(the question with every string redacted, the secret types found); (None, found) when a
    redaction would change a field that identifies it, so it is withheld whole."""
    if not isinstance(question, dict):
        return None, ()
    found: set = set()
    out = _redact_quoted(question, found)
    if any(out.get(k) != question.get(k) for k in _QUESTION_IDENTITY):
        return None, tuple(sorted(found))
    return out, tuple(sorted(found))


def _post_task_beats(inflight: "set[str]", force: bool = False) -> None:
    """Every attempt this bridge holds beats once per TASK_HEARTBEAT_INTERVAL_S, for as long as it is held."""
    global _last_task_beat_at
    if _ATTEMPTS is None or (not force and time.time() - _last_task_beat_at
                             < task_attempts.TASK_HEARTBEAT_INTERVAL_S):
        return
    _last_task_beat_at = time.time()
    if _ATTEMPTS.unowned() and _ATTEMPTS.take_ownership():
        _log("attempt ledger: ownership taken — attempts are recorded and served again")
    _settle_ledger(inflight)
    wire = {_broker_tid(t) for t in inflight}
    for wire_tid in sorted(wire):
        with _ATTEMPTS.transition(wire_tid) as t:   # each reads the record, acts, then writes it
            _resolve_stop(t)
            _want_cancel_ack(t)
            _watch_dispatch(t)
        _drive_cancel_acks(wire_tid)
    for err in _send_task_beats(wire):
        _fence_attempt(err["task_id"], err)


def _send_task_beats(wire_tids) -> list:
    """One beat for every live attempt, sent with no transition held; each fencing answer carries
    the token of the attempt its beat was sent for."""
    tasks, tokens = _ATTEMPTS.beat_snapshot(wire_tids)
    if not tasks:
        return []
    try:
        resp = _req("POST", task_attempts.TASK_HEARTBEAT_PATH,
                    {"worker_id": _ATTEMPTS.worker_id(), "tasks": tasks}, timeout=10)
    except urllib.error.HTTPError as e:
        if e.code in (404, 405):
            _ATTEMPTS.task_beat_disabled = True
            _log("gateway has no per-task heartbeat — continuing without")
        else:
            _log(f"per-task heartbeat: HTTP {e.code}")
        return []
    except (OSError, ValueError, http.client.HTTPException) as e:
        _log(f"per-task heartbeat failed ({diagnostics.describe(e)})")
        return []
    errors = resp.get("task_errors") if isinstance(resp, dict) else None
    return [{**e, "token": tokens[e["task_id"]]} for e in errors or []
            if isinstance(e, dict) and e.get("error_code") in task_attempts.FENCING_CODES
            and e.get("task_id") in tokens]


def _poll_wait(inflight: "set[str]") -> int:
    """The long poll returns when the next per-task beat is due, so a held task beats on time."""
    if _ATTEMPTS is None or not _ATTEMPTS.beating({_broker_tid(t) for t in inflight}):
        return POLL_WAIT
    due = _last_task_beat_at + task_attempts.TASK_HEARTBEAT_INTERVAL_S - time.time()
    return max(1, min(POLL_WAIT, math.ceil(due)))


def _watch_dispatch(t) -> None:
    """Fail an attempt the core will never answer: its task file left the queue with no result,
    no claim and no turn activity for DISPATCH_LOST_S, or the core engaged its queued task file and
    then went quiet for STALLED_S with no result. Its beats stop; the failure is posted."""
    tid = _run_tid(t.wire, t.rec)
    pending = _task_pending(tid)
    answered = _on_disk(RESULTS_DIR / f"{tid}.txt") is not False or _own_copy_exists(tid)
    activity = task_attempts.last_activity(_STATE, tid)
    if t.dispatch_lost_due(pending or answered, activity):
        _fail_unanswered(t, tid, DISPATCH_LOST_RESULT, "its task file left the queue unanswered, "
                         f"with no turn activity for {task_attempts.DISPATCH_LOST_S // 60} min")
    elif pending and not answered and t.stalled_due(_queued_at(tid), activity, (motion := _core_motion())):
        window = task_attempts.STALLED_S if motion == "idle" else task_attempts.STALLED_UNOBSERVED_S
        # With the Stop interrupt on, the core is told to stop the turn it walked away from.
        stop = {"owed_ctl": {"id": _new_ctl_id(), "reason": "stalled"}} if STOP_INTERRUPT else {}
        _fail_unanswered(t, tid, STALLED_RESULT, "the core took it up, then wrote no turn "
                         f"activity or result for {window // 60} min and is not mid-turn", **stop)


def _core_motion() -> "str | None":
    """The core's own motion reading (moving while its pane is mid-turn), not Sparrow's fill-in. A
    core read as dead or abnormal is not trusted to be working, so it counts as idle."""
    row = _HEALTH_COMMAND.row() if _HEALTH_COMMAND else _core_health(_health_snapshot())
    motion = row.get("motion") if isinstance(row, dict) else None
    if motion == "moving" and (row.get("alive") is False or row.get("condition") == "abnormal"):
        return "idle"
    return motion if motion in ("moving", "idle") else None


def _queued_at(tid: str) -> "float | None":
    try:
        return (TASKS_DIR / f"{tid}.txt").stat().st_mtime
    except OSError:
        return None


def _fail_unanswered(t, tid: str, body: str, why: str, **extra) -> bool:
    """The failure is recorded with its result body before the result is written, so a result
    that cannot be written yet is owed and retried by every beat until it is; `extra` debts ride
    the same write. False when the failure could not be recorded."""
    if not t.mark_dispatch_lost(body, **extra):
        _log_backoff((tid, "lost-unrecorded"), f"task {tid}: {why}, but that could not be "
                     "recorded — retried next beat")
        return False
    _log(f"task {tid}: {why} — recorded as failed")
    _settle_current(t)
    return True


def _resolve_stop(t) -> None:
    """Once the core has handled a Stop's control task: stopped (no result of its own) or finished."""
    rec = t.rec
    ctl = rec.get("stop_ctl") if isinstance(rec, dict) else None
    if not (ctl and rec.get("stop_requested")):
        return
    if not ((RESULTS_DIR / f"{ctl}.txt").exists() or _delivered_copy_exists(ctl)):
        return                                  # the core has not reached the control task yet
    tid = _run_tid(t.wire, rec)
    if _on_disk(RESULTS_DIR / f"{tid}.txt") is not False:
        return                                  # delivery rules: a reply posts, nothing to send stops
    t.stop_outcome(stopped=not _own_copy_exists(tid))


def _own_copy_exists(tid: str) -> bool:
    """An archived copy of this run's own result. A woken run's is its own outbox item."""
    item = _run_item(tid)
    if item == task_attempts.UNKNOWN:
        return True                             # unknown: never judged stopped with no reply
    if not item:
        return _delivered_copy_exists(tid)
    root = getattr(_delivery_core().backend, "root", None)
    return root is not None and _outbox_record(root, item) is not None


def _close_stale_turns(inflight: "set[str]") -> None:
    """At start, before anything settles or sweeps: bring back into flight every attempt still live
    on disk (its task file queued or its result waiting; every attempt when the in-flight set could
    not be read), then settle owed work, reconcile claimed effects and retire what left flight.
    Unknown retires nothing: an unreadable ledger or in-flight set, or a recovery that could not be
    saved. Runs before any worker thread starts."""
    if _ATTEMPTS is None:
        return
    _ATTEMPTS.report_superseded()
    records = _ATTEMPTS.records()
    runs = None if records is None else {_run_tid(w, r) for w, r in records.items()}
    live = None if runs is None else _live_on_disk(runs)
    if live is None:
        _log("attempt ledger, task queue or results unreadable — nothing settled or retired at start")
        return
    live = (runs if _INFLIGHT_DEGRADED else live) - inflight
    if live:
        if not _hold_in_flight(inflight, live):
            _log(f"attempts still live ({', '.join(sorted(live))}) could not be saved in flight "
                 "— nothing settled or retired at start")
            return
        _log(f"attempts still live brought back in flight: {', '.join(sorted(live))}")
    _settle_ledger(inflight)
    _recover_claims()
    if (dropped := _sweep_reserves()):
        _log(f"saved serves no attempt names: {dropped} dropped")
    if _INFLIGHT_DEGRADED:
        _log("attempt records not all known — no attempt or turn retired at start")
        return
    closed = _ATTEMPTS.sweep({_broker_tid(t) for t in inflight})
    if closed:
        _log(f"closed {closed} turn file(s) whose task is no longer in flight")


def _sweep_reserves() -> int:
    """At start: drop each saved serve no record names, once every record was read. With any record
    unreadable nothing goes; a legacy task-wide file is never swept."""
    def sweep(named: set) -> int:
        try:
            names = [p for p in _reserve_dir().iterdir() if _RESERVE_ID_RE.fullmatch(p.stem) and p.suffix == ".json"]
        except OSError:
            return 0
        dropped = 0
        for p in names:
            if p.stem not in named and _unlink_reserve(p):
                dropped += 1
        return dropped
    return _ATTEMPTS.with_reserves(sweep, "the saved-serve sweep")[1] or 0


def _unlink_reserve(path: Path) -> bool:
    """Remove one saved copy; a failure is logged and left for the next start's sweep."""
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as e:
        _log_backoff((path.name, "reserve-undropped"), f"saved serve {path.name} could not be removed "
                     f"({diagnostics.describe(e)}) — left for the next start")
        return False


def _recover_claims() -> None:
    """Every effect claimed before this start and not committed: its outcome is unknown. Each is
    reconciled by the pass that owns it, under its own operation id: an ack by the pending-ack
    retry, an ack_first ack by the held-task pass, a result by the drain, a cancel-ack here."""
    for wire_tid, rec in sorted((_ATTEMPTS.records() or {}).items()):
        if not isinstance(rec, dict) or not rec.get("claims"):
            continue
        if not isinstance(rec["claims"], dict):
            _log(f"task {wire_tid}: its claims cannot be read — held, not reconciled")
            continue
        ops = ", ".join(f"{c.get('kind')} {op}" for op, c in sorted(rec["claims"].items()))
        _log(f"task {wire_tid}: effects claimed before this start, outcome unknown: {ops} — reconciled "
             "under the same operation ids")
        _drive_cancel_acks(wire_tid)


def _live_on_disk(tids: "set[str]") -> "set[str] | None":
    """The ids whose task file is queued or claimed, or whose result is waiting; None when the
    queue or a result cannot be read: a read fault is not evidence that nothing is there."""
    try:
        names = os.listdir(TASKS_DIR)
    except FileNotFoundError:
        names = []
    except OSError:
        return None
    found = set()
    for tid in tids:
        try:
            os.lstat(RESULTS_DIR / f"{tid}.txt")
            found.add(tid)
        except FileNotFoundError:
            # The same three names `_task_pending` accepts.
            if any(n == f"{tid}.txt" or n.startswith((f"{tid}.assigned-", f"{tid}.claimed-")) for n in names):
                found.add(tid)
        except OSError:
            return None
    return found


_last_turn_close_pass = 0.0


def _retry_turn_closes(inflight: "set[str]") -> None:
    """Close the turns a busy journal lock left open once their task settled or was re-served."""
    global _last_turn_close_pass
    if _ATTEMPTS is None or time.time() - _last_turn_close_pass < task_attempts.TASK_HEARTBEAT_INTERVAL_S:
        return
    _last_turn_close_pass = time.time()
    closed = _ATTEMPTS.close_finished_turns({_broker_tid(t) for t in inflight})
    if closed:
        _log(f"closed {closed} finished turn file(s) a busy journal lock had left open")


_LEDGER_RECONCILE_EVERY_S = 300.0
_last_ledger_reconcile = 0.0
OUTSTANDING_TASKS_FILE = _STATE / f"relay-outstanding-tasks{_INST_SUFFIX}.json"


def _reconcile_ledger(inflight: "set[str]") -> None:
    """Log local attempts the server does not list as outstanding (their beats or acks fence them on an
    explicit terminal answer); list server tasks this node does not hold."""
    global _last_ledger_reconcile
    if _ATTEMPTS is None or time.time() - _last_ledger_reconcile < _LEDGER_RECONCILE_EVERY_S:
        return
    _last_ledger_reconcile = time.time()
    server = _active_tasks()
    if server is None:
        return
    wire = {_broker_tid(t) for t in inflight}
    found = task_attempts.compare_with_server(_ATTEMPTS.records(), wire, server, _ATTEMPTS.now())
    for wire_tid in found["not_listed"]:
        _log_backoff((wire_tid, "not-listed"), f"ledger: {wire_tid} is not listed as outstanding — "
                     "left to its beats and acks, which fence it only on an explicit terminal answer")
    _durable_write(OUTSTANDING_TASKS_FILE, json.dumps(
        {"checked_at": _last_ledger_reconcile, "tasks": found["missing_locally"]}, sort_keys=True))
    if found["missing_locally"]:
        _log(f"ledger: {len(found['missing_locally'])} outstanding server task(s) not held here "
             f"— listed in {OUTSTANDING_TASKS_FILE.name}")


def _active_tasks() -> "list | None":
    """Every outstanding server task for this agent, or None when the list is incomplete. One page
    only: the broker pages by update time, so a task that changes mid-walk can drop off a later page."""
    q = {"status": "outstanding", "limit": task_attempts.ACTIVE_TASKS_LIMIT}
    try:
        resp = _req("GET", f"{task_attempts.ACTIVE_TASKS_PATH}?{urllib.parse.urlencode(q)}", None, timeout=15)
    except urllib.error.HTTPError as e:
        if e.code not in (404, 405):
            code, _ = task_attempts.http_error_code(e)
            _log(f"active tasks: HTTP {e.code} {code} — reconcile skipped")
        return None
    except (OSError, ValueError, http.client.HTTPException) as e:
        _log(f"active tasks unreadable ({diagnostics.describe(e)}) — reconcile skipped")
        return None
    page = resp.get("tasks") if isinstance(resp, dict) else None
    if not isinstance(page, list):
        return None
    if resp.get("next_cursor"):
        _log(f"active tasks: more than {task_attempts.ACTIVE_TASKS_LIMIT} outstanding — reconcile skipped")
        return None
    return [t for t in page if isinstance(t, dict) and t.get("task_id")]


def _record_setup_hint(reply) -> None:
    """Keep the heartbeat reply's setup_revision and versions for an adapter to read;
    best-effort, like the heartbeat itself."""
    if not isinstance(reply, dict):
        return
    # Gateway values: the revision only as a revision_field token, the versions only as PEP 440.
    hint = {k: (diagnostics.revision_field(reply.get(k), URL) if k == "setup_revision"
                else diagnostics.version_field(reply.get(k))) for k in SETUP_HINT_FIELDS if k in reply}
    if "setup_revision" in hint and hint["setup_revision"] is None:
        # A refused announcement still retires the cache it replaces: no revision is never "any".
        hint[SETUP_REVISION_WITHHELD] = True
    hint = {k: v for k, v in hint.items() if v is not None}
    if not hint:
        return
    payload = diagnostics.safe_status(dict(hint, ts=int(time.time())),
                                      lambda text: gateway_credentials.redact_text(text, URL))
    try:
        text = json.dumps(payload, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as e:
        _log(f"setup hint not recorded: {diagnostics.describe(e)}")
        return
    if not _durable_write(SETUP_HINT_FILE, text):
        _log("setup hint not recorded")


_SETUP_REFRESHER: "setup_fetch.Refresher | None" = None


def _broken_reply() -> str:
    meta = getattr(_RESP_META, "last", None) or {}
    return setup_fetch.broken_reply(meta.get("bytes"), meta.get("content_length"), meta.get("chunked"))


def _refresh_served_setup(reply) -> None:
    """Fetch the served setup when the reply announces a revision Sparrow does not hold; never
    raises, and a failed fetch keeps the last good copy (setup_fetch.Refresher)."""
    global _SETUP_REFRESHER
    if not isinstance(reply, dict):
        return
    if _SETUP_REFRESHER is None:
        _SETUP_REFRESHER = setup_fetch.Refresher(
            lambda path, t: _req("GET", path, timeout=t, deadline=time.monotonic() + t),
            _durable_write, _STATE, GATEWAY_INSTANCE, log=_log, gateway_url=URL, broken=_broken_reply)
    try:
        agent = _reenroll_identity()
    except Exception as e:  # noqa: BLE001 - an unread identity only skips the agent_mxid check
        _log(f"served setup: identity unread ({diagnostics.describe(e)})")
        agent = ""
    _SETUP_REFRESHER.maybe_refresh(diagnostics.revision_field(reply.get("setup_revision"), URL), agent)


_OWN_PROC_START: dict = {}


def _own_proc_start() -> "str | None":
    """This process's precise start (workspace_lock.proc_start), the generation its lock names."""
    pid = os.getpid()
    if pid not in _OWN_PROC_START:
        _OWN_PROC_START.clear()
        _OWN_PROC_START[pid] = _ws_proc_start(pid)
    return _OWN_PROC_START[pid]


def _emit_gateway_status(connected: bool, *, error: str | None = None,
                         backoff_s: int = 0, poll_ok_ts: float | None = None) -> None:
    """Write `state/gateway-status.json` — the connection's own liveness, for a
    local supervisor to render connected-vs-reconnecting.

    Best-effort: a status-write failure MUST NOT disturb the poll loop, so all
    errors are swallowed. Only explicit poll-success evidence advances
    `last_ok_ts`; other writes preserve the prior value from disk.
    """
    try:
        last_ok = None
        try:
            with open(GATEWAY_STATUS_FILE) as f:
                last_ok = (json.load(f) or {}).get("last_ok_ts")
        except (FileNotFoundError, ValueError, OSError):
            last_ok = None
        written_at = time.time()
        now = int(written_at)
        if poll_ok_ts is not None:
            last_ok = int(poll_ok_ts)
        payload = {
            "connected": bool(connected),
            "ts": now,
            # Which process wrote it, and exactly when: a supervisor binds a restart's success to them.
            "pid": os.getpid(),
            "start": agent_identity.own_start(),
            "proc_start": _own_proc_start(),
            "written_at": written_at,
            "last_ok_ts": last_ok,
            # Read by an adapter's health: a refused token is told from a lost connection by this.
            "auth_rejected": bool(error) and str(error).startswith(AUTH_REJECTED),
            "backoff_s": int(backoff_s),
            "error": _one_line(gateway_credentials.redact_text(error, URL)) if error else None,
            "gateway": _redact_url(URL),
            # Re-read on every write, so a lane switch or re-login shows at the next poll.
            "agent_id": (_reenroll_identity() or None) if connected else None,
            # Keyed digest of identity + full URL: a reader matches a saved reading's binding.
            "gateway_binding": (gateway_instance.binding_digest(_reenroll_identity(), URL)
                                or None) if connected else None,
            "launched_via": _LAUNCHED_VIA,
            # The version this process loaded; an adapter compares it with the installed one.
            "package_version": _PACKAGE_VERSION,
            # Read by an adapter's verify: which inbox this bridge actually feeds.
            "tasks_dir": os.path.realpath(TASKS_DIR),
            "results_dir": os.path.realpath(RESULTS_DIR),
            "schema_version": 1,
            "runtime": {**RUNTIME_IDENTITY, "engine": _engine_desc(),
                        **_ENGINE_COUNTS},
        }
        if _GATEWAY_TIMINGS.enabled:
            payload["gateway_timings"] = _GATEWAY_TIMINGS.snapshot()
        if _POLL_STREAK["timeouts"]:
            payload["consecutive_poll_timeouts"] = _POLL_STREAK["timeouts"]
        cut = _cut_polls_lately()
        if cut:
            payload["cut_polls"] = cut
        quick = _quick_polls_told()
        if quick:
            payload["quick_polls"] = quick
        repeats = _repeats_told()
        if repeats:
            payload["repeats"] = repeats
        if _POLL_STREAK["stuck_since"] is not None:
            payload["stuck_poll"] = True
            payload["stuck_since"] = int(_POLL_STREAK["stuck_since"])
        if _HELD_UNRESOLVED:
            # Staged relay asks the bridge can neither publish nor clear without a person.
            payload["ack_first_unresolved"] = sorted(_one_line(t)[:128] for t in _HELD_UNRESOLVED)[:20]
        retrying = _relay_results_retrying(time.time())
        if retrying:
            payload["relay_results_retrying"] = retrying
        # Recovery surface: recovered ONLY via the probe-success terminal; a
        # missing block means "no episode known", never success.
        deleted = _reenroll_state.get("deleted")
        if deleted:
            # Final: the server deleted the agent; readers stop offering Reconnect for it.
            payload["binding"] = "deleted"
            payload["reenroll"] = {
                "pending": False,
                "deleted": True,
                "agent_id": deleted.get("agent_id") or None,
                "deleted_at": deleted["at"],
                "credential_retired": bool(deleted.get("retired")),
            }
        elif _reenroll_state.get("credential"):
            # The key was retired, not the registration: readers offer a new sign-in, never a relink.
            c = _reenroll_state["credential"]
            payload["reenroll"] = {"pending": False, "credential": c["state"], "credential_at": c["at"]}
        elif _reenroll_state.get("code"):
            payload["reenroll"] = {
                "pending": True,
                "approval_code": _reenroll_state["code"],
                "claimed_at": _reenroll_state["claimed_at"],
            }
        elif _reenroll_state.get("recovered_at"):
            payload["reenroll"] = {
                "pending": False,
                "recovered": True,
                "recovered_at": _reenroll_state["recovered_at"],
            }
        elif _reenroll_state.get("refused"):
            # The server answered the claim; without this the owner sees only a 401.
            r = _reenroll_state["refused"]
            payload["reenroll"] = {
                "pending": False,
                "refused": True,
                "refused_status": r["status"],
                "refused_error": r["error"],
                "refused_at": r["at"],
            }
        # AWP P0 per-channel health: the task connection is `connected` above; the
        # additive event channel (if running) reports its own status, so a
        _ch = _EVENT_CHANNEL
        if _ch is not None:
            payload["channels"] = {
                "tasks": "connected" if connected else "reconnecting",
                "events": _ch.health.get("status"),
            }
            payload["events"] = {k: _ch.health.get(k) for k in
                                 ("status", "last_cursor", "last_event_at", "retry_count")}
        GATEWAY_STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        # Per-PID staging (sonichi/sutando#2222 follow-up): single-writer today,
        # but a shared temp name collides if a second sparrow instance ever runs;
        tmp = GATEWAY_STATUS_FILE.with_suffix(f".json.{os.getpid()}.tmp")
        payload = diagnostics.safe_status(payload, lambda text: gateway_credentials.redact_text(text, URL))
        with open(tmp, "w") as f:
            json.dump(payload, f)
        os.replace(tmp, GATEWAY_STATUS_FILE)
    except Exception:  # noqa: BLE001 — never let status I/O break the poll loop
        pass


def _marker_attr(attrs: str, key: str) -> str:
    """Pull a `key=value` (value = non-space run) out of the marker attr tail."""
    m = re.search(rf"\b{re.escape(key)}=([^\s\]]+)", attrs)
    return m.group(1) if m else ""


def _to_authed_media_url(url: str) -> str:
    """Upgrade a legacy unauthenticated Matrix media route to the MSC3916
    authenticated client route (Matrix v1.11+). Leaves other URLs untouched.
      /_matrix/media/(r0|v3)/download/<server>/<id>
        → /_matrix/client/v1/media/download/<server>/<id>"""
    return re.sub(r"/_matrix/media/(?:r0|v3)/download/",
                  "/_matrix/client/v1/media/download/", url, count=1)


def _same_origin(url: str, base: str) -> bool:
    """True iff `url` shares scheme+host+port with `base` (exact origin match —
    parsed, never string-prefix: `https://relay.example.evil` must NOT match
    a base of `https://relay.example`). Whole body is guarded: `.port` raises
    ValueError at ACCESS time for a malformed port (`https://h:bad/`), and a
    gateway-controlled URL must never crash task intake — malformed ⇒ False."""
    try:
        u, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(base)
        if not u.scheme or not u.hostname or u.scheme != b.scheme:
            return False
        default = {"https": 443, "http": 80}.get(u.scheme)
        return (u.hostname.lower() == (b.hostname or "").lower()
                and (u.port or default) == (b.port or default))
    except ValueError:
        return False


# One Matrix server name and one media id, raw: no `%`, so no encoded dot or slash can pass.
_MEDIA_SERVER = r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,253}[A-Za-z0-9])?(?::[0-9]{1,5})?"
_MEDIA_ID = r"[A-Za-z0-9_=-]{1,255}"
_HS_MEDIA_PATH = re.compile(r"/_matrix/(?:client/v1/media/(download|thumbnail)|media/(?:r0|v3)/(download))/"
                            + _MEDIA_SERVER + "/" + _MEDIA_ID)
_THUMBNAIL_KEYS = frozenset({"width", "height", "method", "animated"})


def _query_only(query: str, allowed: "frozenset[str]") -> bool:
    """True iff every key of `query` is in `allowed`, each at most once, with plain values."""
    try:
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query))
    except ValueError:
        return False
    keys = [k for k, _ in pairs]
    return (all(k in allowed for k in keys) and len(set(keys)) == len(keys)
            and all(v and v.isprintable() and not any(c.isspace() for c in v) for _, v in pairs))


def _media_route(url: str) -> "str | None":
    """The route: "gateway" for `<gateway base>/v1/media/<server>/<id>` (only `room_id` in the query) on the exact
    gateway origin, "homeserver" for a Matrix media download/thumbnail on the exact homeserver origin, else None.
    Matched on the raw URL, so `.`/`..` segments and percent-encoded dots or slashes never match."""
    if not re.fullmatch(r"[\x21-\x7e]+", url or ""):
        return None
    try:
        u = urllib.parse.urlsplit(url)
        _ = u.port                         # raises ValueError on a malformed port
    except ValueError:
        return None
    if u.username is not None or u.password is not None or "#" in url or "\\" in url:
        return None
    if URL and _same_origin(url, URL):
        base = urllib.parse.urlsplit(URL).path.rstrip("/")
        if (re.fullmatch(re.escape(base) + "/v1/media/" + _MEDIA_SERVER + "/" + _MEDIA_ID, u.path)
                and _query_only(u.query, frozenset({"room_id"}))):
            return "gateway"
    if HS_MEDIA_TOKEN and HS_MEDIA_ORIGIN and _same_origin(url, HS_MEDIA_ORIGIN):
        m = _HS_MEDIA_PATH.fullmatch(u.path)
        if m and _query_only(u.query, _THUMBNAIL_KEYS if m.group(1) == "thumbnail" else frozenset()):
            return "homeserver"
    return None


class _MediaCut(ValueError):
    """The connection itself showed that this is not the whole file; `counts` says how much came."""

    def __init__(self, got: "int | None", announced: "int | None"):
        self.got, self.announced = got, announced  # numbers: a scrubbed exception keeps no text
        super().__init__(f"media body is short: {self.counts or 'a chunked body broke off'}")

    @property
    def counts(self) -> str:
        if self.got is None:
            return ""  # a broken chunked body: how much of it came cannot be told
        if not self.got and not self.announced:
            return "empty answer"
        return f"{self.got}{'' if self.announced is None else f' of {self.announced}'} bytes arrived"


# The media route has no Range and always sends the whole file, so a cut one is asked for again from the start.
MEDIA_TRIES = 3
MEDIA_RETRY_WAIT_S = 1.0


class _UnboundedBody(bytes):
    """A body whose answer named neither a length nor chunks: it ends wherever the connection did."""


def _download_bytes(url: str, headers: dict, cap: int) -> bytes:
    """`_download_once`, asked again for a file the connection cut, within the pass's media deadline."""
    for attempt in range(1, MEDIA_TRIES + 1):
        try:
            return _download_once(url, headers, cap)
        except _MediaCut as cut:
            wait, end = MEDIA_RETRY_WAIT_S * attempt, _PASS["media_deadline"]
            if attempt == MEDIA_TRIES or (end is not None and time.monotonic() + wait >= end):
                raise
            _log(f"{cut}; asking for the file again")
            time.sleep(wait)


def _download_once(url: str, headers: dict, cap: int) -> bytes:
    """GET raw bytes with an explicit size cap (reads cap+1 then rejects if
    over, so a missing/lying Content-Length can't OOM us). When an
    Authorization header is present, redirects are NOT followed — a
    gateway-controlled URL must not bounce our bearer to another host — and a
    3xx is treated as a FAILURE (raise) so the redirect page's body is never
    saved as if it were the media. Redirects are never followed, credentials or not."""
    with gateway_instance.gateway_call(url):  # a gateway-supplied URL, maybe under the gateway's
        req = urllib.request.Request(url, method="GET")
        for k, v in headers.items():
            req.add_header(k, v)

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **kw):  # noqa: D401
                return None
        timeout = _pass_timeout(30, "media_deadline")  # leaves the task's ack its share of the intake
        end = _PASS["media_deadline"]
        try:
            if end is None:
                with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as resp:
                    status = getattr(resp, "status", 200)
                    if 300 <= status < 400:
                        raise ValueError(f"authenticated media fetch got a redirect ({status})")
                    announced = _announced_length(resp)
                    data = _body(resp, resp.read(cap + 1))
            else:
                data, announced = _download_by(req, _NoRedirect, timeout, end, cap + 1), None  # raises if short
        except http.client.IncompleteRead as e:
            data, announced = None, getattr(e, "announced", None)
            got = None if announced is None else getattr(e, "got", len(e.partial))
    if data is None:  # raised out here, where nothing rewrites its text
        raise _MediaCut(got, announced)
    if len(data) > cap:
        raise ValueError(f"media exceeds {cap}-byte cap")
    # read(amt) returns a short body without raising when the connection ends early.
    if (announced is not None and len(data) < announced) or not data:
        raise _MediaCut(len(data), announced)
    return data


def _body(resp, data: bytes) -> bytes:
    bounded = getattr(resp, "chunked", False) or _announced_length(resp) is not None
    return data if bounded else _UnboundedBody(data)


def _announced_length(resp) -> "int | None":
    """The body length a response declared, or None when it is chunked or declares none."""
    if getattr(resp, "chunked", False):
        return None
    value = (resp.headers.get("Content-Length") or "").strip()
    return int(value) if value.isdigit() else None


def _download_by(req, no_redirect, timeout: float, end: float, limit: int) -> bytes:
    """A one-pass bridge's download, the whole of it (connect, TLS, headers, body) ending by `end`
    as `_req` does: a timer shuts its sockets, and the body is read against the deadline."""
    socks: list = []
    with gateway_instance.gateway_call(req.full_url):
        Http, Https = _deadline_handlers(end, timeout, socks, http.client.HTTPConnection,
                                         http.client.HTTPSConnection)
        cut = threading.Timer(max(0.0, end - time.monotonic()), _shut_sockets, (socks,))
        cut.daemon = True
        cut.start()
        try:
            with urllib.request.build_opener(no_redirect, Http, Https).open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if 300 <= status < 400:
                    raise ValueError(f"authenticated media fetch got a redirect ({status})")
                announced = _announced_length(resp)
                try:
                    return _body(resp, _read_by(resp, end, limit=limit))
                except http.client.IncompleteRead as e:
                    e.got, e.announced = len(e.partial), announced  # numbers outlive the scrub
                    raise
        except (OSError, http.client.HTTPException) as e:
            if time.monotonic() >= end and not isinstance(e, urllib.error.HTTPError):
                raise TimeoutError("the pass's deadline cut the download") from None
            raise
        finally:
            cut.cancel()


# (name, what to say) of each attachment of the task being resolved that was lost or may be incomplete; the
# name is None for one in its quoted reply.
_MEDIA_NOTES: list = []


def _is_timeout(e: BaseException) -> bool:
    reason = getattr(e, "reason", None) if isinstance(e, urllib.error.URLError) else e
    return isinstance(reason, (TimeoutError, socket.timeout))


def _cut_media_note(name: "str | None", says: str = "couldn't be downloaded in time") -> str:
    """What the worker reads beside the task about an attachment. A quoted one gets one neutral line: its sender
    is not the asker, its name is quoted data."""
    if name is None:
        return f"Note: an attachment in the quoted message {says}."
    quoted = json.dumps(_one_line(name)[:120], ensure_ascii=False)
    what = f"an attachment named {quoted}" if name.strip() else "an attachment"
    return f"Note: {what} {says}; ask the sender to resend it if you need it."


# A marker's file name up to its size and kind, or the rest of a line that holds none: read in one pass.
_SHOWN_NAME_RE = re.compile(r"(?:^|\s)name=(?:(.(?:.*?(?<=\S))??)(?:\s+size=[0-9]{1,15})?(?:\s+kind=\S+)?\s*$|.*)")


def _fetch_media_marker(inner: str) -> "tuple[str, Path, object] | None":
    """Download the attachment one marker's inner text names; (label, local path,
    AttachmentRef) on success, None on any failure (the caller leaves the marker)."""
    inner = inner.strip()
    if not inner:
        return None
    parts = inner.split(None, 1)
    url = parts[0]
    attrs = parts[1] if len(parts) > 1 else ""
    mime = _marker_attr(attrs, "mime")
    name = _marker_attr(attrs, "name")
    kind = _marker_attr(attrs, "kind")
    # The server writes the size last but for the kind; a file name before it may hold anything.
    size = re.search(r"(?:^|\s)size=([0-9]{1,15})(?:\s+kind=\S+)?\s*$", attrs)
    shown = next((m[1] for m in _SHOWN_NAME_RE.finditer(attrs) if m[1] is not None), name)

    if not url.startswith(("https://", "http://")):
        return None
    headers = {"User-Agent": "sutando-gateway-client/1.0"}
    # Credential routing is by PARSED exact origin and exact media path, never string prefix or substring.
    route = _media_route(url)
    if route == "gateway":
        headers["Authorization"] = f"Bearer {TOKEN}"            # gateway media-proxy
    elif route == "homeserver":
        url = _to_authed_media_url(url)
        headers["Authorization"] = f"Bearer {HS_MEDIA_TOKEN}"
    else:
        # Only a media path on the configured gateway or homeserver origin is fetched.
        _log("media URL is not a gateway or homeserver media path — leaving marker as-is")
        return None

    try:
        data = _download_bytes(url, headers, MAX_MEDIA_BYTES)
    except Exception as e:  # noqa: BLE001 — drop-in safe
        counts = f"; {e.counts}" if isinstance(e, _MediaCut) and e.counts else ""
        _log(f"media fetch failed ({diagnostics.describe(e)}{counts}) — leaving marker as-is")
        how = (" in time" if _PASS["media_deadline"] is not None and _is_timeout(e)
               else " completely" + (f" ({e.counts})" if e.counts else "") if isinstance(e, _MediaCut) else "")
        _MEDIA_NOTES.append((shown, f"couldn't be downloaded{how}"))
        return None
    try:
        MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        ext = _EXT_BY_MIME.get(mime.lower(), "")
        if not ext and "." in name:
            ext = "." + re.sub(r"[^A-Za-z0-9]", "", name.rsplit(".", 1)[1])[:8]
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "attachment"
        if ext and safe.endswith(ext):
            safe = safe[: -len(ext)]
        # Exclusive create (mkstemp) — two same-name saves in the same
        # millisecond must get distinct paths, never overwrite (review
        fd, path_str = tempfile.mkstemp(prefix=f"{safe}-", suffix=ext, dir=MEDIA_DIR)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        path = Path(path_str)
    except Exception as e:  # noqa: BLE001
        _log(f"media save failed ({diagnostics.describe(e)}) — leaving marker as-is")
        _MEDIA_NOTES.append((shown, "couldn't be downloaded"))
        return None
    _log(f"fetched media → {path} ({len(data)} bytes)")
    # The sender's app wrote the size, so it can be wrong: it raises a doubt and refuses nothing.
    said = int(size.group(1)) if size else 0
    if said and said != len(data):
        _MEDIA_NOTES.append((shown, f"may be incomplete (the message says {said:,} bytes, {len(data):,} arrived)"))
    elif not said and isinstance(data, _UnboundedBody):
        _MEDIA_NOTES.append((shown, "may be incomplete (nothing says how many bytes it has)"))
    ref = local_task_protocol.AttachmentRef(
        locator=str(path), mime=mime, filename=(name or path.name), size=len(data))
    return ("Photo attached" if str(kind) == "m.image" else "File attached"), path, ref


def _media_markers(body: str, is_event: bool = False):
    """Where media markers are followed: (tail_at, reply, own row, replied row, markers left as text).
    Only the row of markers that starts the message's own text, or the quoted record's `body`, counts;
    an event task follows none. tail_at is None when a quoted block is malformed."""
    if not body:
        return 0, None, [], [], 0
    tail_at, reply = local_task_protocol.quoted_block_spans(body)
    if tail_at is None:
        return None, None, [], [], 0
    texts = [body[tail_at:]] + ([reply[2]["body"]] if reply is not None else [])
    rows = [[] if is_event else local_task_protocol.leading_markers(t, MEDIA_MARKER_RE, after_prefix=not i)
            for i, t in enumerate(texts)]
    # Counted only up to the last "]": past it an opening is looked at for nothing.
    total = sum(len(MEDIA_MARKER_RE.findall(t, 0, t.rfind("]") + 1)) for t in texts)
    return tail_at, reply, rows[0], rows[1] if reply is not None else [], total - sum(map(len, rows))


def _maybe_fetch_media(body: str, _refs_out: "list | None" = None, task_id: str = "", is_event: bool = False) -> str:
    """Download the row of media markers that starts `body`'s own text (up to MAX_MEDIA_PER_TASK)
    to a local file and rewrite each to `[File attached: <path>]` (`[Photo attached: …]` for an
    image). The broker's quoted reply-context record is the replied-to message's: when its `body`
    starts with markers they are fetched the same way, rewritten in place to
    `[… attached (from replied-to message): <path>]` (the record re-encoded, so it stays
    well-formed quoted data) and listed after the message's own. A marker that cannot
    be fetched, or sits anywhere else, is left as it was (drop-in safe).

    When `_refs_out` is provided, each fetched file's `AttachmentRef`
    (interaction-model 4D, step 1.5) is appended to it — so _write_task can stamp
    structured `attachments:` headers alongside the legacy body lines."""
    tail_at, reply, own_row, replied_row, left = _media_markers(body, is_event)
    if tail_at is None:
        # A malformed quoted block: no part of it can be told from the sender's own text, so nothing is fetched.
        if MEDIA_MARKER_RE.search(body, 0, body.rfind("]") + 1):
            _log("malformed quoted block — no media fetched")
        return body
    if left:
        _log(f"media marker(s) not followed: {task_id}, {left} marker(s), {'event task' if is_event else 'not at the start'}")
    if not own_row and not replied_row:
        return body
    # Every other quoted field stays inert. Each attempt, failed or not, spends one budget slot.
    budget = [MAX_MEDIA_PER_TASK]

    def resolve(segment: str, row: list, quoted: bool, refs: list) -> str:
        def one(m: "re.Match") -> str:
            if budget[0] <= 0:
                return m.group(0)
            budget[0] -= 1
            noted = len(_MEDIA_NOTES)
            got = _fetch_media_marker(m.group(1))
            if quoted and len(_MEDIA_NOTES) > noted:
                _MEDIA_NOTES[-1] = (None, _MEDIA_NOTES[-1][1])      # its name stays inside the quoted record
            if got is None:
                return m.group(0)
            label, path, ref = got
            refs.append(ref)
            return f"[{label} (from replied-to message): {path}]" if quoted else f"[{label}: {path}]"
        out, at = [], 0
        for m in row:
            out.append(segment[at:m.start()] + one(m))
            at = m.end()
        return "".join(out) + segment[at:]

    own_refs: list = []
    replied_refs: list = []
    del _MEDIA_NOTES[:]
    tail = resolve(body[tail_at:], own_row, False, own_refs)    # the message's own first
    head = body[:tail_at]
    if reply is not None:
        start, end, record, _label = reply
        quoted = resolve(record["body"], replied_row, True, replied_refs)
        if quoted != record["body"]:
            record = {**record, "body": quoted}
            head = body[:start] + json.dumps(record, ensure_ascii=False) + body[end:tail_at]
    if _refs_out is not None:
        _refs_out.extend(own_refs + replied_refs)
    # In the message text, where the worker reads it.
    for note in dict.fromkeys(_cut_media_note(*n) for n in _MEDIA_NOTES):
        tail += "\n\n" + note
    del _MEDIA_NOTES[:]
    return head + tail


# Fleet-agent directory cache — peer agents (in the broker's /v1/agents) are
# NEVER the human owner, so their messages must not set owner-presence. Only the
_FLEET_AGENTS_TTL_S = 300.0
_fleet_agents_cache: dict = {"ts": 0.0, "ids": set()}


def _fleet_agent_ids() -> set[str]:
    """Broker-attested set of fleet agent mxids (from GET /v1/agents), cached
    ~5 min. FAIL-OPEN: on any fetch/parse error keep (and return) the last good
    set — never an empty set that would mistake a real peer for the owner. Before
    the first successful fetch the set is empty, so behavior is exactly today's
    (record) until the directory is known — presence must never SWALLOW genuine
    owner activity, only decline to record a KNOWN peer."""
    now = time.time()
    if now - _fleet_agents_cache["ts"] < _FLEET_AGENTS_TTL_S and _fleet_agents_cache["ids"]:
        return _fleet_agents_cache["ids"]
    try:
        resp = _req("GET", "/v1/agents")
        ids = {a.get("id") for a in (resp.get("agents") or []) if isinstance(a, dict) and a.get("id")}
        if ids:
            _fleet_agents_cache["ts"] = now
            _fleet_agents_cache["ids"] = ids
    except Exception:
        pass  # keep the prior good set (fail-open)
    return _fleet_agents_cache["ids"]


def _write_owner_activity(task: dict, sender_tier: str | None = None) -> None:
    """Record owner activity only for resolved owner-tier human senders.
    Reuse the task's resolved tier so routing and presence cannot diverge.
    A message that is only read records nothing: a notice may be sent to the room recorded here."""
    if agent_triggers.read_only_served(task):
        return
    if sender_tier is None:
        sender_tier = _tier_for(task.get("user_id"), task.get("access_tier"))
    if sender_tier != "owner":
        return
    # Agent peers may have owner task authority but must not count as human-owner presence.
    # The broker-attested directory is authoritative for peer identity.
    _uid = (task.get("user_id") or "").strip()
    if _uid and _uid in _fleet_agent_ids():
        return
    try:
        OWNER_ACTIVITY_FILE.parent.mkdir(parents=True, exist_ok=True)
        # Strip a bracket prefix a gateway may add (e.g. "[Provider @user] body").
        body = (task.get("task") or "").lstrip()
        if body.startswith("[") and "]" in body:
            body = body[body.index("]") + 1:].lstrip()
        # Presence summaries are persisted, so redact secrets before writing them.
        body = filter_chat_secrets(body).text
        payload = {
            "ts": int(time.time()),
            "channel": task.get("source") or PROVIDER,
            "summary": body[:80],
        }
        # Propagate the routable room id so the core-supervisor relay can escalate
        # BACK into the AG2Space room the owner was last active in (resolve_active_
        _cid = str(task.get("channel_id") or "").strip()
        if _cid:
            payload["channel_id"] = _cid
        # Per-PID staging: last-owner-activity.json is written by FOUR processes
        # (this sparrow bridge + slack/discord/telegram). A shared ".json.tmp"
        tmp = OWNER_ACTIVITY_FILE.with_suffix(f".json.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, OWNER_ACTIVITY_FILE)
    except Exception as e:  # noqa: BLE001
        _log(f"owner-activity write failed: {diagnostics.describe(e)}")


def _fsync_in_place(tid: str, *targets: Path) -> bool:
    """Fsync existing files and directories where supported."""
    try:
        for target in targets:
            if os.name == "nt" and target.is_dir():
                continue
            flags = os.O_RDWR if os.name == "nt" else os.O_RDONLY
            fd = os.open(target, flags)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError as exc:
        _log(f"durability repair failed for {tid} ({diagnostics.describe(exc)})")
        return False
    return True


def _repair_pending_task(tid: str, task: dict) -> bool:
    """A task the gateway redelivered while it is still queued here: fsync the
    queued file and its directory and (re)commit the media sidecar, so a task
    written by a pre-durability client can still earn a `durable` ack."""
    tfile = find_task_file(TASKS_DIR, tid)
    if tfile is None:
        return False
    if not _fsync_in_place(tid, tfile, TASKS_DIR):
        return False
    return _record_task_media(tid, task)



# Signal Room tasks (5G ⑤a-cap), AG2 Space adapter edge: names the ONE directory a
# Team result may attach from; `attach_markers_confined` withholds anything else.
def _signal_task_media_lines(media_dir: str) -> list[str]:
    """Prose lines (no fence, no header-shaped line) appended after the Team
    guardrail of a Signal Room task, naming the task's own media directory."""
    output_q = shlex.quote(f"{media_dir}/<name>.png")  # a workspace path may hold spaces
    return [
        "",
        "Signal Room media: this request came from a live Signal Room call. If it asks for "
        "an image, illustration, chart or diagram, you MAY create ONE with the "
        "image-generation skill (python3 skills/image-generation/scripts/generate.py "
        f"--prompt \"...\" --output {output_q}), and you may save images you "
        f"actually found. Save such files ONLY under {media_dir}/ (create the directory), "
        f"then reference each on its own line as [file: {media_dir}/<name>.png] -- an "
        "absolute path, up to 10 files. A file anywhere else is withheld from the room. "
        "Write the prose answer first; a picture is garnish, never the answer.",
    ]

def _on_task_env() -> "dict[str, str]":
    """The bridge's environment minus every relay credential."""
    secrets = [v for v in (TOKEN, _RAW, HS_MEDIA_TOKEN) if v]
    return {k: v for k, v in os.environ.items()
            if not (k.startswith(("REMOTE_", "AG2_")) and "TOKEN" in k)
            and not any(sec in v for sec in secrets)}


# Header fields handed to the wake command's environment, as SPARROW_<NAME>.
_ON_TASK_ENV_FIELDS = (("SPARROW_SOURCE", "source"), ("SPARROW_ROOM_ID", "channel_id"),
                       ("SPARROW_THREAD_ROOT", "thread_root"),
                       ("SPARROW_SOURCE_MESSAGE_ID", "source_message_id"),
                       ("SPARROW_SENDER", "user_id"), ("SPARROW_SENDER_NAME", "sender_name"),
                       ("SPARROW_ACCESS_TIER", "access_tier"))
_ON_TASK_ENV_MAX = 512
# How long a wake command that does not read stdin may hold the pipe open.
_ON_TASK_STDIN_TIMEOUT_S = 30.0


_CONTROL_TO_SPACE = {c: " " for c in (*range(0x20), *range(0x7F, 0xA0))}


def _env_safe(value) -> str:
    """_one_line, then every C0/C1 control character (ESC, BEL, TAB, DEL...) as a space."""
    return _one_line(value).translate(_CONTROL_TO_SPACE)


def _on_task_header_env(text: str) -> "dict[str, str]":
    """SPARROW_* variables for the task file's routing headers; single-line, bounded."""
    headers = local_task_protocol.parse_task_headers_trusted(text).headers
    secrets = [v for v in (TOKEN, _RAW, HS_MEDIA_TOKEN) if v]
    env = {}
    for name, key in _ON_TASK_ENV_FIELDS:
        value = _env_safe(headers.get(key) or "").strip()
        if value and not any(sec in value for sec in secrets):
            env[name] = value[:_ON_TASK_ENV_MAX]
    return env


def _feed_on_task_stdin(proc: "subprocess.Popen", data: bytes, tid: str) -> None:
    """Write `data` to the child's stdin and close it, giving up after a bounded wait."""
    pipe = proc.stdin
    if pipe is None:
        return
    try:
        if os.name == "nt":  # pragma: no cover  # no select() on Windows pipes: blocking write
            pipe.write(data)
            return
        fd = pipe.fileno()
        os.set_blocking(fd, False)
        view = memoryview(data)
        deadline = time.monotonic() + _ON_TASK_STDIN_TIMEOUT_S
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _log(f"on-task command did not read its stdin for {tid}; closed it")
                break
            _, ready, _ = select.select([], [fd], [], min(remaining, 1.0))
            if ready:
                try:
                    view = view[os.write(fd, view):]
                except BlockingIOError:
                    continue
    except (BrokenPipeError, ConnectionResetError):
        pass  # the command exited or closed stdin without reading: it ignores the payload
    except (OSError, ValueError) as exc:
        _log(f"on-task stdin write failed for {tid}: {diagnostics.describe(exc)}")
    finally:
        with contextlib.suppress(OSError):
            pipe.close()


def _feed_and_reap(proc: "subprocess.Popen", data: bytes, tid: str) -> None:
    """Hand the wake command its task on stdin, then reap it."""
    _feed_on_task_stdin(proc, data, tid)
    code = proc.wait()
    if code != 0:
        _log(f"on-task command exited {code} for {tid}")


def _fire_on_task(tid: str, path: Path, text: "str | None" = None) -> None:
    """Start REMOTE_TASK_ON_TASK for one newly published task file; never waits on it.
    The command gets the task's bytes on stdin and its routing headers in env."""
    if not ON_TASK_CMD:
        return
    try:
        if text is None:
            text = path.read_text(encoding="utf-8")
        data = text.encode("utf-8")
        argv = shlex.split(ON_TASK_CMD) + [str(path)]
        # A declared bridge's wake command acts as the agent: the owner sets its token, never the host's.
        env = {**gateway_credential_sources.wake_environ(_on_task_env(), _RAW, URL), **_on_task_header_env(text),
               "SPARROW_TASK_ID": tid, "SPARROW_TASK_FILE": str(path)}
        proc = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    except Exception as exc:  # noqa: BLE001 — a bad wake command never stops the pull loop
        _log(f"on-task command failed to start for {tid}: {diagnostics.describe(exc)}")
        return

    threading.Thread(target=_feed_and_reap, args=(proc, data, tid),
                     name=f"on-task-{tid}", daemon=True).start()


# (task id, episode) pairs already logged as left unacked: a wake re-serves for a day.
_WAKES_LEFT_UNACKED: "set[tuple]" = set()
# Held across opening a wake and across retiring an id, so a wake never opens mid-retirement;
# _RETIRING also stops a wake admitted on the retiring thread itself.
_WAKE_HANDOFF = threading.RLock()
_RETIRING: "set[str]" = set()


@contextlib.contextmanager
def _retiring(tid: str):
    with _WAKE_HANDOFF:
        _RETIRING.add(tid)
        try:
            yield
        finally:
            _RETIRING.discard(tid)


def _settle_as_handled(tid: str) -> bool:
    """Answer a task this node will not queue with the redelivery control result; True when durable."""
    rfile = RESULTS_DIR / f"{tid}.txt"
    if rfile.exists():
        # A reply the local core wrote with a plain write_text: this process
        # has committed nothing yet, so fsync before claiming durable.
        return _fsync_in_place(tid, rfile, RESULTS_DIR)
    durable = _durable_write(rfile, GATEWAY_REDELIVERY_RESULT)
    # Provenance the result BODY cannot carry: a Team runtime controls
    # the body and can emit these exact bytes, but not this process's set.
    if durable:
        _REDELIVERED.add(tid)
    return durable


# A copy is a second task id for a message whose first task is still known: one is enough not to run it, since the
# broker derives a task's id from the message and the agent, so no redelivery has another.
COPIES_TOLD, COPY_NOTICE = 5, "message-copies"
# One run is served at most 8 times before an ack and never after one; this leaves room for restarts and lost acks.
SERVES_ANSWERED = 20
REPEATS_TOLD_S = 3600.0
_REPEATS: dict = {"messages": {}, "tasks": set(), "copies": 0, "at": -math.inf}


def _own_copies_gate(task: dict) -> "str | None":
    """TASK_INTAKE_GATE of a bridge no host gave one: lane_dedupe's rule for copies on one lane. An edit is its own
    message, even one back to words sent before: only the same edit again is its copy."""
    if task.get("replaces_event_id"):
        if not isinstance(task.get("edit_event_id"), str) or not task["edit_event_id"]:
            return None
        task = {**task, "source_message_id": task["edit_event_id"]}
    reason = lane_dedupe.duplicate_reason(_STATE, task, GATEWAY_INSTANCE, log=_log, held=_task_held,
                                          group=lane_dedupe.lane_scope(GATEWAY_INSTANCE))
    if reason:
        messages, key = _REPEATS["messages"], lane_dedupe.key_of(task)
        messages[key] = messages.pop(key, 0) + 1
        while len(messages) > _SERVED_KEPT:
            del messages[next(iter(messages))]
        _REPEATS.update(copies=_REPEATS["copies"] + 1, at=time.monotonic())
        if messages[key] >= COPIES_TOLD:
            try:
                _tell_owner_of_copies()
            except Exception as e:  # noqa: BLE001 - the copy is refused whatever becomes of the notice
                _log(f"message copies: the owner's notice was not queued ({diagnostics.describe(e)})")
    return reason


def _tell_owner_of_copies() -> None:
    """One line in the owner's DM a day (UTC): its name is the day, and its own traces say whether it was queued."""
    plain = Path(proactive_filename(f"{COPY_NOTICE}-{time.strftime('%Y%m%d', time.gmtime())}"))
    notice = RESULTS_DIR / _own_proactive_name(plain.name)
    if any(RESULTS_DIR.glob(f"{plain.stem}*")) or any(
            _delivery_destination.lane_items(RESULTS_DIR, stem) for stem in dict.fromkeys((notice.stem, plain.stem))):
        return
    relay = _dotspace_for(urllib.parse.urlsplit(URL).hostname or "", fetch=_NO_FETCH)
    to = f"{relay.server[:1].upper()}{relay.server[1:]} support" if relay.is_dotspace else "whoever runs the server"
    _durable_write(notice, "The server keeps sending me the same message as if it were a new one. I run it only once. "
                           f"Nothing is lost. If it keeps happening, report it to {to}.\n")


def _without_repeats(tasks: list, fates: dict) -> list:
    """`tasks` without each run served more than SERVES_ANSWERED times that is known here. It was acked and closed
    every time before, so once more would change nothing. A relay ask keeps its own rule."""
    kept = []
    for task in tasks:
        key = _served_key(task)
        if (task.get("ack_first") is True or _QUICK_POLLS["served"].get(_served_run(task), 0) <= SERVES_ANSWERED
                or not _task_held(_local_tid(key))):
            kept.append(task)
            continue
        fates[key] = "ignored"
        if key not in _REPEATS["tasks"]:
            _REPEATS["tasks"].add(key)
            _log(f"task {key} was served over {SERVES_ANSWERED} times though it is acked and closed — no longer answered")
        _REPEATS["at"] = time.monotonic()
    return kept


def _repeats_told() -> "dict | None":
    """For the status: what the relay kept sending though it was handled, until an hour passed without any."""
    told = {"tasks": len(_REPEATS["tasks"]), "copies": _REPEATS["copies"]}
    return told if any(told.values()) and time.monotonic() - _REPEATS["at"] < REPEATS_TOLD_S else None


def _task_intake_veto(task: dict) -> "str | None":
    """TASK_INTAKE_GATE's reason to settle a fresh task unqueued; a gate that raises delivers it."""
    if TASK_INTAKE_GATE is None:
        return None
    try:
        reason = TASK_INTAKE_GATE(task)
    except Exception as exc:  # noqa: BLE001 — a broken gate must never drop a message
        _log(f"task intake gate failed for {task.get('id')}: {diagnostics.describe(exc)}; delivering")
        return None
    if reason == INTAKE_DEFER:
        raise _IntakeDeferred()
    return reason


def _edited_original(task: dict) -> str:
    """The event id of the message a served task is an edit of (`replaces_event_id`), else ''."""
    original = task.get("replaces_event_id")
    if isinstance(original, str) and len(original) <= 255 and _EVENT_ID_RE.fullmatch(original):
        return original
    return ""


def _edit_ts(value) -> "int | None":
    """An edit's time (ms) as the broker sends it: a plain non-negative integer, else None."""
    return value if type(value) is int and 0 <= value < 10 ** 16 else None


def _write_task(task: dict, hold: bool = False, run: "str | None" = None,
                rerun: "str | None" = None, woken: "str | None" = None,
                intake_owner: "str | None" = None) -> "tuple[str, bool] | None":
    """Serialize a gateway task into tasks/task-<id>.txt (same schema as bridges).
    Returns (task id, durable) — `durable` says the queue write and its sidecar
    committed, which is what an ack may claim — or None when nothing was queued.
    With `hold` (an `ack_first` task) a fresh task is staged, not published:
    `_advance_held` publishes it once its ack is accepted."""
    proof = poll_owner.take_task(task)
    broker_tid = str(task.get("id") or "").strip()
    if not broker_tid:
        _log("dropping task with no id")
        return None
    if not _valid_tid(broker_tid):
        _log(f"dropping task with unsafe id {broker_tid!r}")
        return None
    # Everything from here down — filenames, ledgers, archives, the serialized
    # id: header the core echoes back as the result filename — uses the LOCAL
    tid = _local_tid(broker_tid)
    task = {**task, "id": tid}
    if TASK_ADDRESSEE is not None:
        # The lane's own recipient, whatever the gateway's copy says: an addressee this lane did
        # not name never reaches the router through it.
        task["requested_worker"] = TASK_ADDRESSEE() or task.get("requested_worker")
        if not task["requested_worker"]:
            task.pop("requested_worker")
    if run is None:
        task.pop(RESERVE_CLEANED, None)         # only a saved serve's own copy carries it
    task.pop(poll_owner.FIELD, None)
    task.pop(RESERVE_INTAKE_OWNER, None)        # handed over as `intake_owner`, never read from the task
    task.pop(RESERVE_OWNER_VERIFIED, None)
    task.pop(QUESTION_REDACTED, None)
    # Before any durable writer (the reserve, the task file, the one-time store): a card's typed value
    # that did not come sealed for the agent is dropped here, where the task arrives.
    task = _sealed_click_only(task)
    if type(task.get("execution_generation")) is int and task["execution_generation"] > 0:
        task["task_id"] = broker_tid
    question_found: tuple = ()
    if "room_question" in task and not isinstance(task.get(RESERVE_CLEANED), list):
        # Sanitized once, before any durable writer; a redacted saved copy's question already was.
        task["room_question"], question_found = (_redacted_question(task["room_question"])
                                                 if TURN_CONTEXT else (None, ()))
        task[QUESTION_REDACTED] = list(question_found)
    # One helper decides the tier, once per task, so no tier read can disagree (_sender_tier_and_collaborator).
    # From the values as served: cleaning below must never change who the sender is taken to be.
    sender_tier, collaborator_enabled = _sender_tier_and_collaborator(task)
    served_sender = task.get("user_id")
    # Before any durable writer, as the question is: the task carries only the cleaned rules.
    task = _with_cleaned_owner_rules(task)
    # Every other text field, before the task file and the saved copy part ways.
    task, served_found = _cleaned_served_fields(task)
    if task.get("user_id") != served_sender:
        # Every later reader has only the cleaned id, which names no one: the lowest tier, here too.
        sender_tier, collaborator_enabled = "guest", False
    if served_found:
        task[QUESTION_REDACTED] = sorted({*(task.get(QUESTION_REDACTED) or ()), *served_found})
    # Verified once, at acceptance; a saved generation published later carries it, never a new lookup.
    intake_owner = (_intake_owner(sender_tier, None if hold else proof)
                    if run is None else (intake_owner or ""))
    wake_answer = None                          # added after the request's own text is cleaned
    if run is not None:
        tid = run                               # a run its generation's ack owed a publication
        task = {**task, "id": tid}
        if woken and isinstance(task.get("wake"), dict):
            wake_answer = task["wake"]
        else:
            woken = None
    elif _ATTEMPTS is not None:
        # Decided before any local shortcut: running a wake without its answer, or closing it as a
        # redelivery, would lose the answer.
        served = _serve_attempt(broker_tid, tid, task, hold, intake_owner)
        if served is None:
            return None
        tid, woken, held = served
        if held:
            return tid, True                    # recorded durably; its ack decides the generation
        task = {**task, "id": tid}
        if woken:
            wake_answer = task["wake"]
            _log(f"wake for {tid}: episode {woken} queued as a new turn")
    dest = TASKS_DIR / f"{tid}.txt"
    # Idempotent: don't re-write a task already queued, claimed, or archived —
    # but a pre-S1 queue file still has to earn its durability before the ack.
    if _task_pending(tid):
        _mark_published(tid)
        return tid, _repair_pending_task(tid, task)
    # Relay redelivery of already-handled work: on reconnect the gateway replays
    # its unacked pool, including tasks this node long since processed (the
    if not woken and (_task_archived(tid) or _delivered_copy_exists(tid)):
        durable = _settle_as_handled(tid)
        _log(f"dedup: {tid} already handled — not re-queued")
        return tid, durable
    duplicate = _task_intake_veto(task)
    if duplicate:
        durable = _settle_as_handled(tid)
        _log(f"{duplicate} ({tid})")
        return tid, durable
    _make_tasks_dir()
    edit_of = _edited_original(task)
    lines = []
    # Which instance took delivery (shared-room fan-out: each Sutando writes its own
    # task file). Emitted just after id: below; KNOWN_HEADER_KEYS defangs a forged body copy.
    _recv = _reenroll_identity()
    _secret_types: tuple = tuple(served_found)
    if served_found:
        _log(f"redacted pasted secret(s) in {tid} fields: {', '.join(served_found)}")
    for f in _TASK_FIELDS:
        if f == "session_scope":
            if task.get(f) == "room":
                lines.append("session_scope: room")
        elif f == "source":
            lines.append(f"source: {_one_line(task.get('source') or PROVIDER)}")
        elif f == "timestamp":
            if task.get(f) not in (None, ""):
                lines.append(f"timestamp: {_one_line(task[f])}")
            lines.append(f"local_time: {local_task_protocol.local_time_value()}")
        elif f == "interaction_type":
            # Pass through when the gateway sends it; default to "message" —
            # all current gateway traffic is Matrix room messages. Whitelisted:
            it = str(task.get("interaction_type") or "")
            if it not in _INTERACTION_TYPES:
                it = "message"
            lines.append(f"interaction_type: {it}")
        elif f in _TRIGGER_SANITIZERS:
            val = _TRIGGER_SANITIZERS[f](task.get(f))
            if val:
                lines.append(f"{f}: {val}")
        elif f == "task" and (task.get("task") not in (None, "") or wake_answer is not None):
            # Keep the established id/timestamp prefix stable, but place this
            # trusted execution-policy header before all untrusted body text.
            if woken:
                lines.append(f"wake_episode: {_one_line(woken)}")
            recent = _recent_tasks_value(task.get("recent_tasks")) if sender_tier == "owner" else ""
            if recent:
                lines.append(f"recent_tasks: {recent}")
            blocked = _take_blocked_answer(str(task.get("channel_id") or "")) if sender_tier == "owner" else ""
            if blocked:
                lines.append(f"blocked_answer: {blocked}")
            owner_rules = _owner_rules_line(task.get("owner_rules"))
            if owner_rules:
                lines.append(f"owner_rules: {owner_rules}")
            if collaborator_enabled:
                lines.append("collaborator: true")
                if task.get("sensitive_data_filter") is False:
                    lines.append("sensitive_data_filter: false")
            _raw_task = str(task.get("task") or "")
            # Resolve an inbound media marker to a local file the core can read.
            _media_refs: list = []
            _fetched = _maybe_fetch_media(_raw_task, _media_refs, tid, _event_task(task))
            # Intercept `vault set KEY VALUE` before ordinary redaction, owner-tier only.
            # Every path below intercepts-and-stores or falls through to a redactor — never neither.
            _cleaned = task.get(RESERVE_CLEANED)
            if isinstance(_cleaned, list):
                # Its vault commands were handled when it was saved; intercepting the placeholder
                # would report a key as not stored.
                _secret_types = tuple(sorted(set(_secret_types) | {str(t) for t in _cleaned}))
            else:
                # A message served again with a wake is cleaned as at its first serve, and stores nothing.
                _fetched = _vault_handled(_fetched, sender_tier, _command_in_own_words_only(task),
                                          store=task.get("wake") is None)
            if wake_answer is not None:
                # After the clean-up of the request, which could take the answer with it.
                _found: set = set()
                _fetched = task_attempts.render_wake(_fetched, _redacted_wake(wake_answer, _found))
                _secret_types = tuple(sorted(set(_secret_types) | _found))
            # Redact pasted secrets BEFORE the body is persisted (#2267 parity
            # with the discord/slack/telegram bridges): a token pasted into a
            _filtered = filter_chat_secrets(_fetched)
            if _filtered.secret_types:
                _secret_types = tuple(sorted(set(_secret_types) | set(_filtered.secret_types)))
                _log(f"redacted pasted secret(s) in {tid} body: "
                     f"{', '.join(sorted(_secret_types))}")
            # Every sender, the owner included: a body may quote text that is not the sender's own.
            _body = local_task_protocol.defang_owner_rules_markers(_filtered.text)
            lines.append(f"task: {_one_line(_body)}")
            # Make the sanitized body authoritative everywhere, not just this task file —
            # _write_owner_activity() re-reads task["task"] independently and isn't vault-aware.
            task["task"] = _body
            # interaction-model 4D, step 1.5: if a media marker was fetched,
            # stamp structured attachments[]/content_modalities/media_form
            if _media_refs:
                _txt = re.sub(r"\[(?:File|Photo) attached: [^\]]*\]", "", _fetched).strip()
                if _txt.startswith("[") and "]" in _txt:
                    _txt = _txt.split("]", 1)[1]
                _mh = local_task_protocol.media_attachment_headers(_media_refs, bool(_txt.strip()))
                if _mh:
                    lines.extend(_mh.rstrip("\n").split("\n"))
        elif f == "task_layout":
            lines.append("task_layout: mid")
        elif f == "ui_origin":
            uo = task.get(f)
            if isinstance(uo, str) and _UI_ORIGIN_RE.fullmatch(uo):
                lines.append(f"ui_origin: {uo}")
        elif f == "card_click":
            card_input.sweep(_STATE)        # a value nobody took goes within TTL, clicks or not
            click = task.get(f)
            if _click_usable(click):
                passed = {"card_id": click["card_id"], "action": click["action"]}
                typed = agent_card.click_input(click.get("input"))
                if typed and not all(card_seal.sealed(v) for v in typed.values()):
                    # A value that is not sealed for the agent is never written anywhere: the tap goes on without it.
                    _log("card input dropped unread: it did not come sealed")
                    typed = {}
                if typed:
                    # Typed into the card (a sign-in code): kept one-time beside the task, never in the task file.
                    try:
                        passed["input_ref"] = card_input.put(_STATE, typed, passed)
                    except OSError as e:
                        _log(f"card input not kept ({type(e).__name__}); the tap goes on without it")
                lines.append("card_click: " + json.dumps(passed, separators=(",", ":")))
            elif click not in (None, ""):
                # A click that cannot be used stays a click: the agent refuses it, never reads it as chat.
                lines.append("card_click: invalid")
        elif f == "edit_of":
            if edit_of:
                lines.append(f"edit_of: {edit_of}")
        elif f == "edit_ts":
            if edit_of and _edit_ts(task.get(f)) is not None:
                lines.append(f"edit_ts: {_edit_ts(task.get(f))}")
        elif f == "owner_mentioned":
            if task.get(f) == "true":  # the broker's exact string only; nothing else is a claim
                lines.append("owner_mentioned: true")
        elif f == "addressed_via":
            if task.get(f) == "owner":  # the broker's one value; anything else is no claim
                lines.append("addressed_via: owner")
        elif f == "agent_chain_run":
            _run = task.get(f)
            # Length first: int() raises past ~4300 digits, which would wedge the task.
            if (isinstance(_run, str) and 0 < len(_run) <= 6 and _run.isascii()
                    and _run.isdigit() and int(_run) > 0):
                lines.append(f"agent_chain_run: {int(_run)}")
        elif f == "sent_from":
            if task.get(f) in SENT_FROM:  # one of the server's words; anything else says nothing
                lines.append(f"sent_from: {task[f]}")
        elif f == "sent_browser":
            if task.get("sent_from") == "web" and _sent_browser(task.get(f)):
                lines.append(f"sent_browser: {task[f]}")
            lines.extend(_sent_lines(task))
        elif f in ("watch_mode", "room_watch", "sender_may_ask"):
            lines.extend(f"{k}: {_one_line(v)}" for k, v in agent_triggers.served_facts(task).items() if k == f)
            if f == "sender_may_ask" and agent_triggers.read_only_served(task):
                lines.append(f"watched_for: {_one_line(_watched_for(task))}")
        elif f in ("mentions_you", "replied_to_you", "you_in_thread"):
            _mv = task.get(f)
            _mv = ("true" if _mv else "false") if isinstance(_mv, bool) else _mv
            if _mv in ("true", "false"):
                lines.append(f"{f}: {_mv}")
        elif f == "picker_args":
            # Present-but-unusable is preserved as a refusing stamp, like
            # picker_command: dropping it makes `add` + bad args a valid add.
            if f in task:
                pa = task[f]
                if isinstance(pa, (dict, list)):
                    # json.loads reads this, so re-serialize — _one_line would
                    # emit a Python repr the reader cannot parse.
                    lines.append(f"picker_args: {json.dumps(pa, separators=(',', ':'))}")
                else:
                    lines.append(f"picker_args: {'' if pa is None else _one_line(pa)}")
        elif f in _CONTEXT_HEADER_KEYS:
            _ctx = _context_header(f, task.get(f))
            if _ctx:
                lines.append(_ctx)
        elif f == "platform_card":
            # Signed platform-metadata pointer: re-serialize only the expected
            # subkeys as one compact JSON line (dict repr or extra keys never
            pc = task.get("platform_card")
            if isinstance(pc, dict) and all(k in pc for k in _PLATFORM_CARD_KEYS):
                card = {k: str(pc[k]) for k in _PLATFORM_CARD_KEYS}
                lines.append(f"platform_card: {json.dumps(card, separators=(',', ':'))}")
        elif f == "room_question":
            question = task.get(f)
            if question_found:
                _secret_types = tuple(sorted(set(_secret_types) | set(question_found)))
                _log(f"redacted pasted secret(s) in {tid} room question: {', '.join(question_found)}")
            rq_line = task_attempts.render_room_question(question)
            if rq_line:
                lines.append(rq_line)
        elif f == "picker_command":
            # Present but unusable (empty OR null) reaches the parser as a
            # refused stamp; dropping it lets prose decide an unstamped action.
            if f in task:
                _pc = task[f]
                lines.append(f"picker_command: {'' if _pc is None else _one_line(_pc)}")
        elif f in task and task[f] not in (None, ""):
            lines.append(f"{f}: {_one_line(task[f])}")
            # After id: so the canonical id-first / HMAC-stamp prefix stays line 0.
            if f == "id" and _recv:
                lines.append(f"receiving_instance: {_one_line(_recv)}")
    # sender_tier is resolved once, ahead of the field loop above (needed there
    # for the "task" field's vault interception), and reused here unchanged.
    lines.append(f"access_tier: {sender_tier}")
    # The fixed prose notice follows access_tier without introducing recognized headers.
    if _secret_types:
        lines.append(secret_handling_instruction("AG2Space", _secret_types).strip("\n"))
    # Guest keeps the read-only Codex path. Team carries its guardrail IN-BAND:
    # closing the Team session route removed the only thing that used to deliver it.
    lines.extend(ag2space_tier_lines(sender_tier, collaborator_enabled, f"results/{tid}.txt"))
    if "CANCEL_INSTRUCTION" in str(task.get("task") or ""):
        lines.append(NOT_A_STOP_NOTE)
    if edit_of:
        lines.append(EDIT_NOTE)
    if rerun:
        lines.append(task_attempts.rerun_rule(rerun))
    if TURN_CONTEXT:
        if woken:
            lines.append(task_attempts.wake_turn_rule(woken, task.get("wake")))
        lines.append(task_attempts.ask_in_room_rule(broker_tid))
        # An answer is an irreversible room write, which every non-owner rulebook forbids.
        if sender_tier != "owner":
            if task_attempts.render_room_question(task.get("room_question")):
                lines.append(task_attempts.NOT_YOURS_TO_ANSWER_NOTE)
        elif _ATTEMPTS is not None and task_attempts.answer_in_room_rule(broker_tid, task.get("room_question")):
            with _ATTEMPTS.transition(broker_tid) as t:
                lines.append(t.answer_rule(task.get("room_question")))
    # A relay-stamped Signal task may attach from ITS OWN output directory only;
    # name it here (absolute) so the marker written is the one the guard confines.
    if sender_tier == "team" and isinstance(task.get("signal"), dict):
        lines.extend(_signal_task_media_lines(str(RESULTS_DIR / tid)))
    # Every tier: the engine's one rendering of the owner_rules header written above.
    rules_at, rules_block = len(lines), []
    if TASK_PRELUDE == "sutando":
        rules_block = local_task_protocol.render_owner_rules_block(next(
            (ln[len("owner_rules: "):] for ln in lines if ln.startswith("owner_rules: ")), ""))
    # ===SKILL INSTRUCTIONS=== (owner-tier only): prose/numbered lines only, no
    # header-shaped lines, so appending after access_tier keeps it the last one.
    if sender_tier == "owner" and TASK_PRELUDE == "sutando":
        # Template lives in result_markers.render_skill_prelude (single owner):
        # a dedup requeue re-renders it there from the stored header (#3613).
        lines.extend(render_skill_prelude(
            _one_line(task.get("channel_id") or ""), CHANNEL_DIR, tid,
            _one_line(task.get("addressed_to") or "")))
    if sender_tier == "owner" and any(line.startswith("ui_origin: ") for line in lines):
        lines.append(UI_ORIGIN_NOTE)
    # Last, after every tier block: it keeps their limits and replaces their reply step.
    if agent_triggers.read_only_message(dict(
            ln.split(": ", 1) for ln in lines if ln.startswith(_READ_ONLY_FACTS))):
        if not _mark_watched(tid, _watched_for(task)):
            return None
        lines.extend(read_only_lines(f"results/{tid}.txt"))
    elif task.get("owner_mentioned") == "true":
        lines.extend(owner_mention_lines(f"results/{tid}.txt"))
    from .local_task_protocol import apply_task_stamper
    # Every line, whichever field wrote it: names and quoted context are member-written too.
    lines = [local_task_protocol.defang_owner_rules_markers(ln) for ln in lines]
    lines[rules_at:rules_at] = rules_block
    task_text = apply_task_stamper("\n".join(lines) + "\n")
    tmp = _stage_durable(_held_dir() / dest.name if hold else dest, task_text)
    if tmp is None:
        _log(f"task write FAILED for {tid} — not queued, not acked")
        return None
    # The sidecar has to be visible BEFORE the task is: the results watcher is
    # already running, so a sidecar written after the publish can lose the race.
    if not _record_task_media(tid, task):
        tmp.unlink(missing_ok=True)
        _log(f"media sidecar FAILED for {tid} — not queued, not acked")
        return None
    if hold:
        staged = _hold_staged(tid, tmp, task_text, task, sender_tier)
        if staged:
            _mark_accepted(tid, intake_owner)
        return staged
    if not _publish_task(tid, tmp, dest):  # atomic publish: never a partial file
        tmp.unlink(missing_ok=True)
        return None
    _mark_published(tid)
    _mark_accepted(tid, intake_owner)
    _on_published(tid, dest, task_text, task, sender_tier)
    return tid, True


def _task_archived(tid: str) -> bool:
    """Flat `tasks/archive/<tid>.txt` or month-partitioned `tasks/archive/YYYY-MM/<tid>.txt`."""
    return _archived_task_file(tid) is not None


def _staged_live(tid: str) -> bool:
    """An `ack_first` entry that will still run: its staged file exists and it is neither refused nor ending."""
    entry = (_load_held() or {}).get(tid)
    return (_held_entry_ok(tid, entry) and entry.get("refused") is not True
            and entry.get("ending") is not True and (_held_dir() / entry["staged"]).exists())


def _task_held(tid: str) -> bool:
    """Is this local task still held here: queued, claimed, staged, archived or answered?"""
    return (_task_pending(tid) or _staged_live(tid) or _task_archived(tid)
            or (RESULTS_DIR / f"{tid}.txt").exists() or _delivered_copy_exists(tid))


def _serve_attempt(broker_tid: str, first: str, task: dict, hold: bool,
                   intake_owner: str = "") -> "tuple[str, str | None, bool] | None":
    """In the task's transition: the local run this serve publishes under, the wake episode it
    opens, and whether it is held unpublished (a new lease for a run that may already execute);
    None, with the serve left unacked, when it is not run here or cannot be recorded. A run is
    allocated and saved before its task file is published."""
    wake = task.get("wake")
    lease = _lease_id_of(task)
    with _ATTEMPTS.transition(broker_tid) as t:
        woken = None
        if wake is not None:
            episode = wake.get("blocker_episode_id") if isinstance(wake, dict) else None
            opened = None
            if TURN_CONTEXT and not hold:
                rec = t.rec
                if (isinstance(rec, dict) and episode and rec.get("wake_episode") == episode
                        and rec.get("run") and rec.get("lease_id") != lease):
                    return _hold_reserve(t, first, task, lease, intake_owner)   # the same episode under a new lease
                if _earlier_run_settling(t, first, episode):
                    _log_backoff((first, "wake-settling"), f"wake for {first}: its earlier run is still "
                                 "settling here — left unacked until the broker serves it again")
                    return None
                replay = isinstance(t.rec, dict) and bool(episode) and t.rec.get("wake_episode") == episode
                opened = t.open_wake(wake, first, used=_run_id_used)
                published = t.run_published(opened[1]) if opened and replay else False
                if published is task_attempts.UNKNOWN:
                    _log_backoff((first, "wake-unread"), f"wake for {first}: whether its run was published "
                                 "cannot be read — left unacked until the broker serves it again")
                    return None
                if (published and not _task_pending(opened[1])
                        and opened[1] not in (_load_held() or {})):
                    opened = None               # its run has left the queue: a replay publishes nothing
            if not opened:
                if (first, episode) not in _WAKES_LEFT_UNACKED:
                    _WAKES_LEFT_UNACKED.add((first, episode))
                    why = ("an ack_first wake is not run" if hold else "turn context is off"
                           if not TURN_CONTEXT else "already run here, or no usable episode")
                    _log(f"wake for {first}: not run here ({why}) — left unacked; logged once per episode")
                return None
            woken, tid = opened
        else:
            if t.revive_finished(first, lease, used=_run_id_used) in (None, task_attempts.UNKNOWN):
                _log_backoff((first, "unrecorded"), f"task {first}: its attempt could not be recorded "
                             "— left unacked for a re-serve")
                return None
            rec = t.rec
            if isinstance(rec, dict) and rec.get("run") and rec.get("lease_id") != lease:
                return _hold_reserve(t, first, task, lease, intake_owner)   # never rebound to the earlier run
            tid = _serve_run(t, first)
            if tid is None:
                _log_backoff((first, "unrecorded"), f"task {first}: its attempt could not be recorded "
                             "— left unacked for a re-serve")
                return None
        if not t.remember_task(task, lease=lease):
            _log_backoff((tid, "unrecorded"), f"task {tid}: its attempt could not be recorded "
                         "— left unacked for a re-serve")
            return None
    return tid, woken, False


def _reserve_dir() -> Path:
    return _STATE / f"relay-reserves{_INST_SUFFIX}"


def _reserve_path(wire_tid: str) -> Path:
    """The task-wide saved serve of a ledger written before envelopes; read, never written."""
    return _reserve_dir() / f"{wire_tid}.json"


class _ReserveLost(Exception):
    """The saved serve is missing, damaged, or not the one its reference names."""


# v1: a raw copy (an earlier bridge's); v2: a redacted one, a name an earlier bridge refuses.
_RESERVE_ID_RE = re.compile(r"v[12]-[0-9a-f]{32}")


# A saved serve's copy whose envelope says it was redacted: its render must not redact it again.
RESERVE_CLEANED = "reserve_cleaned"
# Inside a saved serve's hashed body: the agent's owner verified when that serve was accepted.
RESERVE_INTAKE_OWNER = "reserve_intake_owner"
# Beside it in the hashed body, so the hash covers what makes that owner authoritative.
RESERVE_OWNER_VERIFIED = "reserve_owner_verified"
# 2: the copy is redacted, and the envelope's `cleaned` lists what was found.
_RESERVE_FORMAT = 2
# The envelope's copy of that mark; earlier readers ignore both, so a rollback still reads every copy.
_RESERVE_OWNER_FLAG = "owner_verified"
# What the cleaning where a task comes in found, in its question and its other text fields; carried
# to the saved copy's `cleaned`, never rendered.
QUESTION_REDACTED = "room_question_redacted"

# The shapes a value that is not text may have. A value at a listed place that is not of its
# shape is text, and is cleaned like any other.
_SHAPE_ID = re.compile(r"[A-Za-z0-9_.:@!$#+=/~%-]{1,256}").fullmatch
_SHAPE_EVENT = re.compile(r"\$[A-Za-z0-9_-]{43}|\$[^\s:]{1,200}:[^\s:]{1,200}(?::\d{1,5})?").fullmatch
_ADDRESS = r"[A-Za-z0-9._=/+-]{1,255}:[A-Za-z0-9.-]{1,255}(?::\d{1,5})?"
_SHAPE_ROOM = re.compile(rf"!{_ADDRESS}|![A-Za-z0-9_-]{{43}}").fullmatch
_SHAPE_ACCOUNT = re.compile(rf"@{_ADDRESS}").fullmatch
_SHAPE_ROSTER = re.compile(rf"@{_ADDRESS}(?:, @{_ADDRESS})*(?: \(\+\d{{1,9}} more\))?").fullmatch
# A whole, well-formed account id, room id or roster is a name people chose: kept as it is, and
# never searched for a credential, which an ordinary name can resemble at any length.
_SHAPES_UNSEARCHED = frozenset({_SHAPE_ROOM, _SHAPE_ACCOUNT, _SHAPE_ROSTER})
_SHAPE_WORD = re.compile(r"[A-Za-z0-9_.:-]{1,64}").fullmatch
_SHAPE_COUNT = re.compile(r"\d{1,6}").fullmatch
_SHAPE_URL = re.compile(r"https?://\S{1,2000}").fullmatch
_SHAPE_SIGNED = re.compile(r"[A-Za-z0-9+/=_.:-]{1,2048}").fullmatch
_SHAPE_FLAG = frozenset({"true", "false"}).__contains__
_SHAPE_TIER = frozenset({"owner", "team", "guest", "other", "ambient"}).__contains__
# The event ids, and the two values that are random by nature: none is tested against the named
# credential patterns, because a random run can spell such a pattern's prefix by chance.
_SERVED_EVENTS = ("event_id", "source_event_id", "source_message_id", "reply_to_event",
                  "replaces_event_id", "edit_of", "thread_root")
_SERVED_EVENT_PLACES = frozenset({*((k,) for k in _SERVED_EVENTS), ("signal", "source_root")})
_SERVED_OPAQUE = _SERVED_EVENT_PLACES | {("lease_id",), ("platform_card", "sig")}
_SHAPE_EVENT_RANDOM = re.compile(r"\$[A-Za-z0-9_-]{43}").fullmatch
# Where in a served task a string is not text, by its exact place (the names from the top; a list
# does not add one) and the shape or the exact words it must have there. Every other string is cleaned.
_SERVED_AS_IS = {
    **{(k,): _SHAPE_ID for k in ("id", "task_id", "channel_id", "lease_id", "requested_worker", "ui_origin",
                                 "timestamp")},
    **{(k,): _SHAPE_EVENT for k in _SERVED_EVENTS},
    **{(k,): _SHAPE_ACCOUNT for k in ("user_id", "asked_by", "addressed_to", "reply_to_sender", "replied_to",
                                      "thread_starter", "mentions", "watched_for", RESERVE_INTAKE_OWNER)},
    **{(k,): _SHAPE_ROSTER for k in ("room_members", "room_agent_members")},
    **{(k,): _SHAPE_WORD for k in ("source", "channel_kind", "source_kind", "picker_command")},
    **{(k,): _SHAPE_FLAG for k in ("mentions_you", "replied_to_you", "you_in_thread", "reply_to_me")},
    **{(k,): _SHAPE_TIER for k in ("access_tier", "requested_access_tier")},
    ("session_scope",): frozenset({"room"}).__contains__,
    ("priority",): frozenset({"urgent", "normal", "low"}).__contains__,
    ("task_layout",): frozenset({"mid"}).__contains__,
    ("addressed_via",): frozenset({"owner"}).__contains__,
    ("owner_mentioned",): frozenset({"true"}).__contains__,
    ("watch_mode",): frozenset({agent_triggers.WATCH_OBSERVE, agent_triggers.WATCH_ANSWER}).__contains__,
    ("room_watch",): frozenset({agent_triggers.WATCH_OBSERVE}).__contains__,
    ("interaction_type",): _INTERACTION_TYPES.__contains__,
    ("agent_chain_run",): _SHAPE_COUNT,
    ("sent_from",): frozenset(SENT_FROM).__contains__,
    ("sent_browser",): _sent_browser,
    **{(k,): (lambda v, ok=ok: ok(v) == v) for k, ok in _TRIGGER_SANITIZERS.items()},
    ("source_room_id",): _SHAPE_ROOM,
    ("mentions", "id"): _SHAPE_ACCOUNT,
    ("recent_tasks", "task_id"): _SHAPE_ID,
    **{("hook", k): _SHAPE_ID for k in ("hook_id", "fire_id", "caused_by")},
    **{("summon", k): _SHAPE_ID for k in ("task_id", "caused_by", "room_id", "database", "row_id")},
    ("onboarding", "run_id"): _SHAPE_ID,
    ("agent_setup", "agent_id"): _SHAPE_ID,
    ("card_click", "card_id"): _SHAPE_ID,
    ("platform_card", "card_url"): _SHAPE_URL,
    ("platform_card", "card_sha256"): _SHAPE_ID,
    ("platform_card", "sig"): _SHAPE_SIGNED,
    ("platform_card", "key_id"): _SHAPE_ID,
    ("platform_card", "alg"): _SHAPE_WORD,
    ("signal", "cid"): _SHAPE_ID,
    ("signal", "source_root"): _SHAPE_EVENT,
    ("signal", "source_room"): _SHAPE_ROOM,
}
# Places listed under an id's shape that often hold an account or a room id: one is kept unsearched too.
_SERVED_ADDRESS_TOO = {("channel_id",): _SHAPE_ROOM, ("summon", "room_id"): _SHAPE_ROOM,
                       ("hook", "caused_by"): _SHAPE_ACCOUNT, ("summon", "caused_by"): _SHAPE_ACCOUNT}
# The one object kept whole: a card click's typed values, and only while every one is sealed.
_SERVED_SEALED_INPUT = ("card_click", "input")
# Text with a cleaning step of its own: the body (the only place a vault command is stored from),
# the wake rendered into it, the question and the owner's rules.
_SERVED_OWN_CLEANING = frozenset({"task", "wake", "room_question", "owner_rules"})
# A whole value of one of these shapes names a thing (a commit, a digest, an id): not a pasted secret.
_WHOLE_ID_RE = re.compile(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}"
                          r"|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
# No served task nests this deep; a value that does is not walked, so cleaning never fails on depth.
_SERVED_DEPTH_MAX = 100
_TOO_DEEP = "[not kept: nested too deep]"


# The shortest credential a named pattern describes in full; a shorter match is a prefix in an id.
_CREDENTIAL_MIN = 20
_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}").fullmatch


def _named_credential(text: str) -> bool:
    """Whether a credential a named pattern knows (a prefixed token, a signed web token and the
    like) sits in `text`: a match of at least _CREDENTIAL_MIN characters with no letter or digit
    against either end, so an id that only contains a pattern's prefix is not one."""
    for _name, pattern in _FALLBACK_PATTERNS:
        for m in pattern.finditer(text):
            before = text[max(m.start() - 3, 0):m.start()]
            # A percent-escape ends in a letter or digit and is still a separator.
            glued = before[-1:].isalnum() and not _PERCENT_ESCAPE(before)
            if m.end() - m.start() >= _CREDENTIAL_MIN and not glued and not text[m.end():m.end() + 1].isalnum():
                return True
    return False


def _opaque(path: tuple, text: str) -> bool:
    """Whether the value at `path` is random by nature, so never tested against the named patterns:
    a lease, a signature, and an event id only in its fixed-length random form."""
    return path in _SERVED_OPAQUE and (path not in _SERVED_EVENT_PLACES or bool(_SHAPE_EVENT_RANDOM(text)))


def _cleaned_string(text: str, found: set, path: tuple = ()) -> str:
    """`text` redacted (_redact_quoted), unless it has the shape listed for its place and is no
    named credential, or the whole of it is one id, commit or digest shape."""
    shape, address = _SERVED_AS_IS.get(path), _SERVED_ADDRESS_TOO.get(path)
    if address is not None and address(text):
        return text
    if shape is not None and shape(text) and (shape in _SHAPES_UNSEARCHED or _opaque(path, text)
                                              or not _named_credential(text)):
        return text
    if _WHOLE_ID_RE.fullmatch(text):
        return text
    return _redact_quoted(text, found)


def _cleaned_entries(entries: dict, found: set, path: tuple, depth: int, own=frozenset()) -> dict:
    """`entries` with each name and value cleaned, but for the fields in `own`. Two names that
    clean to the same text are both kept, the later one numbered."""
    out: dict = {}
    for key, value in entries.items():
        if key in own:
            out[key] = value
            continue
        name = base = _cleaned_string(key, found) if isinstance(key, str) else key
        n = 1
        while name in out:
            n += 1
            name = f"{base} ({n})"
        out[name] = _cleaned_text(value, found, (*path, key), depth + 1)
    return out


def _cleaned_text(value, found: set, path: tuple = (), depth: int = 0):
    """`value` with every string in it cleaned, names included, to _SERVED_DEPTH_MAX levels. `path`
    is where it sits in the served task; only a string of the shape listed for that place is kept."""
    if isinstance(value, (dict, list)) and depth >= _SERVED_DEPTH_MAX:
        return _TOO_DEEP
    if isinstance(value, dict):
        if path == _SERVED_SEALED_INPUT and value and all(card_seal.sealed(v) for v in value.values()):
            return value
        return _cleaned_entries(value, found, path, depth)
    if isinstance(value, list):
        return [_cleaned_text(v, found, path, depth + 1) for v in value]
    return _cleaned_string(value, found, path) if isinstance(value, str) else value


def _cleaned_served_fields(task: dict) -> "tuple[dict, list]":
    """(`task` with the text of every field cleaned, the secret types found). A string is text
    unless it sits at a place listed in _SERVED_AS_IS with the shape listed for it, or its field has
    a cleaning step of its own. A task with nothing to redact comes back equal to what was served."""
    found: set = set()
    out = _cleaned_entries(task, found, (), 0, own=_SERVED_OWN_CLEANING)
    # A click is judged as served: cleaning that shortens its action must not make it usable.
    if _click_usable(out.get("card_click")) and not _click_usable(task.get("card_click")):
        out["card_click"] = "invalid"
    # A sender id that cleaning changed names no one: a later read of this copy gives the lowest tier.
    if out.get("user_id") != task.get("user_id"):
        out = {k: v for k, v in out.items() if k not in ("requested_access_tier", "collaborator")}
        out["access_tier"] = "guest"
    return out, sorted(found)


# A re-sent copy never stores: a late store could put an old value over a newer one.
_RESENT_VAULT = vault_set_grammar.RESENT


def _sealed_click_only(task: dict) -> dict:
    """`task` with its card click's typed `input` kept only when every value has the sealed shape
    (card_seal.sealed); anything else is removed, so no plaintext a client sent is stored anywhere."""
    click = task.get("card_click")
    typed = click.get("input") if isinstance(click, dict) else None
    if typed is None:
        return task
    if isinstance(typed, dict) and typed and all(card_seal.sealed(v) for v in typed.values()):
        return task
    _log("card input dropped unread: it did not come sealed")
    return {**task, "card_click": {k: v for k, v in click.items() if k != "input"}}


def _owner_rules_line(value) -> str:
    """A served task's owner rules as the one line that may be written anywhere: bounded, each
    rule's text with pasted secrets redacted; '' for none."""
    return local_task_protocol.owner_rules_value(value, lambda text: filter_chat_secrets(text).text)


def _with_cleaned_owner_rules(task: dict) -> dict:
    """`task` with its `owner_rules` replaced by what `_owner_rules_line` keeps of them, or without
    the field when nothing is kept, so no durable writer is handed the rules as they were served."""
    if "owner_rules" not in task:
        return task
    line = _owner_rules_line(task["owner_rules"])
    rest = {k: v for k, v in task.items() if k != "owner_rules"}
    return {**rest, "owner_rules": json.loads(line)} if line else rest


def _cleaned_for_reserve(task: dict) -> "tuple[dict, list]":
    """(the copy of a held serve that may be saved, what its redaction found): its body, media
    markers included, its wake, its owner rules and every other text field redacted, never storing
    a vault command (the owner's is told to resend); its room question was redacted as the task
    came in."""
    found = {str(t) for t in task.get(QUESTION_REDACTED) or ()}
    out = {k: v for k, v in _sealed_click_only(task).items()
           if k not in (RESERVE_CLEANED, QUESTION_REDACTED, RESERVE_INTAKE_OWNER, RESERVE_OWNER_VERIFIED)}
    if isinstance(out.get("task"), str):
        from .vault_set_grammar import redact_vault_commands
        quoted, own = _quoted_block_cleaned(out["task"])
        in_place = _command_in_own_words_only(out)
        handled = quoted + (redact_vault_commands(own, placeholder=_RESENT_VAULT)
                            if _sender_tier(out) == "owner" and not in_place
                            else _own_words_vault_handled(own, "other", in_place))
        if handled != out["task"]:
            found.add("vault command")
        r = filter_chat_secrets(handled)
        found.update(r.secret_types)
        out["task"] = r.text
    if "wake" in out:
        out["wake"] = _redacted_wake(out["wake"], found)
    out, served_found = _cleaned_served_fields(_with_cleaned_owner_rules(out))
    return out, sorted(found | set(served_found))


def _save_reserve(wire_tid: str, run: str, lease: "str | None", task: dict,
                  intake_owner: str = "") -> "dict | None":
    """Save one held serve as an immutable envelope owned by (task, candidate run, lease); the
    reference the ledger keeps for it, or None when it could not be saved or a different one holds
    its name. The same lease is the same serve: a copy already there is kept."""
    rid = _reserve_id(wire_tid, run, lease)
    path = _reserve_dir() / f"{rid}.json"

    def kept() -> dict:
        # Durable before it is named: it may be from a write whose fsync failed.
        task_attempts.make_durable(path)
        ref = {"id": rid, "run": run, "lease": lease, "sha256": json.loads(path.read_text()).get("sha256")}
        _read_reserve(wire_tid, ref, run, lease)
        return ref
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(path):
            return kept()
        body, cleaned = _reserve_body(wire_tid, task, intake_owner)
        digest = _digest(body)
        text = json.dumps({"format": _RESERVE_FORMAT, "owner": {"task": wire_tid, "candidate_run": run, "lease": lease},
                           "sha256": digest, "cleaned": cleaned, "task": body,
                           **({_RESERVE_OWNER_FLAG: True} if intake_owner else {})}, sort_keys=True)
        if task_attempts.write_if_absent(path, text, mode=0o600) is None:
            return kept()
    except (OSError, ValueError, _ReserveLost) as e:
        _log_backoff((wire_tid, "reserve-unsaved"), f"task {wire_tid}: its held serve could not be saved "
                     f"({diagnostics.describe(e)})")
        return None
    return {"id": rid, "run": run, "lease": lease, "sha256": digest}


def _reserve_body(wire_tid: str, task: dict, intake_owner: str = "") -> "tuple[dict, list]":
    """The body a held serve's copy is saved with, and its redaction record; nothing is written."""
    body, cleaned = _cleaned_for_reserve({**task, "id": wire_tid})
    if intake_owner:
        body[RESERVE_INTAKE_OWNER] = intake_owner
        body[RESERVE_OWNER_VERIFIED] = True
    return body, cleaned


def _digest(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _reserve_id(wire_tid: str, run, lease, version: int = 2) -> str:
    """The one name a serve's copy has: its owner (task, candidate run, lease), under `version`."""
    return f"v{version}-" + hashlib.sha256(f"{wire_tid}\0{run}\0{lease}".encode()).hexdigest()[:32]


def _read_reserve(wire_tid: str, ref, run: str, lease: "str | None") -> dict:
    """The task a held serve saved, for exactly this owner. _ReserveLost when it is missing, damaged
    or another owner's; OSError when it cannot be read now. A ledger written before envelopes names
    no reference: the task-wide file, owned only when its id and lease are this serve's."""
    try:
        if ref is None:
            task = json.loads(_reserve_path(wire_tid).read_text())
            if not isinstance(task, dict) or task.get("id") != wire_tid or _lease_id_of(task) != lease:
                raise _ReserveLost("the task-wide saved serve is not this serve's")
            return {k: v for k, v in task.items()
                    if k not in (RESERVE_CLEANED, RESERVE_INTAKE_OWNER, RESERVE_OWNER_VERIFIED)}
        if (not isinstance(ref, dict) or type(ref.get("id")) is not str or not _RESERVE_ID_RE.fullmatch(ref["id"])
                or ref.get("run") != run or ref.get("lease") != lease):
            raise _ReserveLost("its reference is not this serve's")
        env = json.loads((_reserve_dir() / f"{ref['id']}.json").read_text())
        body = env.get("task") if isinstance(env, dict) else None
        owner = {"task": wire_tid, "candidate_run": run, "lease": lease}
        if (not isinstance(body, dict) or env.get("owner") != owner or env.get("sha256") != ref.get("sha256")
                or _digest(body) != ref.get("sha256")):
            raise _ReserveLost("the saved serve is not the one its reference names")
        # Verified only when the hashed body and the envelope both say so; any other copy: owner unknown.
        verified = (ref["id"].startswith("v2-") and env.get(_RESERVE_OWNER_FLAG) is True
                    and body.get(RESERVE_OWNER_VERIFIED) is True)
        body = {k: v for k, v in body.items() if k not in (RESERVE_CLEANED, RESERVE_OWNER_VERIFIED)
                and (verified or k != RESERVE_INTAKE_OWNER)}
        if ref["id"].startswith("v2-"):
            if env.get("format") != _RESERVE_FORMAT or not isinstance(env.get("cleaned"), list):
                raise _ReserveLost("a redacted serve's copy without its redaction record")
            body[RESERVE_CLEANED] = env["cleaned"]
        return body
    except FileNotFoundError as e:
        raise _ReserveLost("the saved serve is gone") from e
    except ValueError as e:
        raise _ReserveLost(f"the saved serve is damaged ({e})") from e


def _drop_reserve(wire_tid: str, ref) -> None:
    """The held serve `ref` names is decided: its own saved copy goes, and only while it is this
    task's and no record names it. Anything else stays for the start's sweep."""
    if ref is None:
        _unlink_reserve(_reserve_path(wire_tid))
        return
    if not (isinstance(ref, dict) and ref.get("id") in {_reserve_id(wire_tid, ref.get("run"), ref.get("lease"), v)
                                                         for v in (1, 2)}):
        _log(f"task {wire_tid}: a saved-serve reference not its own — nothing removed")
        return
    _ATTEMPTS.with_reserves(lambda named: ref["id"] in named or _unlink_reserve(_reserve_dir() / f"{ref['id']}.json"),
                            f"task {wire_tid}: the removal of its saved serve")


def _same_held_copy(t, pending: dict, lease: "str | None", task: dict, intake_owner: str = "") -> bool:
    """Whether the held serve's saved copy is this serve's, rebuilt when it is lost or damaged: under
    its reference only when the rebuild reproduces it exactly, else re-pointed with no owner (held)."""
    ref, run = pending["reserve"], pending["run"]
    try:
        _read_reserve(t.wire, ref, run, lease)
        return True
    except _ReserveLost:
        pass
    except OSError:
        return False
    rid = _reserve_id(t.wire, run, lease)
    if isinstance(ref, dict) and ref.get("id") == rid:
        for owner in dict.fromkeys([intake_owner, ""]):  # the legacy copy recorded no owner
            if _digest(_reserve_body(t.wire, task, owner)[0]) == ref.get("sha256"):
                _unlink_reserve(_reserve_dir() / f"{rid}.json")  # a damaged copy under its name
                return _save_reserve(t.wire, run, lease, task, intake_owner=owner) == ref
    _unlink_reserve(_reserve_dir() / f"{rid}.json")
    new = _save_reserve(t.wire, run, lease, task)  # the original owner cannot be shown: held
    return new is not None and bool(t.put(pending_serve={**pending, "reserve": new}))


def _hold_reserve(t, first: str, task: dict, lease: "str | None",
                  intake_owner: str = "") -> "tuple[str, None, bool] | None":
    """A new lease for a run that may already be executing: the run keeps its generation and nothing
    is published. The serve, with a run allocated for it, waits for its ack to name the generation:
    the same one rotates the lease onto the run, a newer one replaces the run."""
    rec = t.rec
    pending = rec.get("pending_serve") if isinstance(rec.get("pending_serve"), dict) else {}
    if pending.get("lease") == lease and pending.get("run"):
        # The same held serve, delivered again: its saved copy is checked, or made again, first.
        if "reserve" not in pending or _same_held_copy(t, pending, lease, task, intake_owner):
            return rec["run"], None, True
        _log_backoff((first, "unrecorded"), f"task {first}: its held serve's saved copy is not this serve "
                     "— left unacked for a re-serve")
        return None
    # A newer generation's answer rides its run's own outbox item, never the earlier run's.
    cand = pending.get("run") or t.new_run(first, item=f"{t.wire}.run-{{n}}", current=False, used=_run_id_used)
    if cand is None:
        _log_backoff((first, "unrecorded"), f"task {first}: its re-serve could not be recorded "
                     "— left unacked for a re-serve")
        return None
    ref = _save_reserve(t.wire, cand, lease, task, intake_owner=intake_owner)
    if ref is None or not t.hold_serve(lease, cand, task_attempts.serve_context(task)["source_event_id"],
                                       _wake_episode_of(task), reserve=ref):
        _log_backoff((first, "unrecorded"), f"task {first}: its re-serve could not be recorded "
                     "— left unacked for a re-serve")
        return None
    if pending.get("reserve") not in (None, ref):
        _drop_reserve(t.wire, pending["reserve"])   # the hold it replaced
    _log(f"task {first}: served again under a new lease while its run may be executing — nothing is "
         "published until the ack names the generation")
    return rec["run"], None, True


def _wake_episode_of(task: dict) -> "str | None":
    wake = task.get("wake")
    ep = wake.get("blocker_episode_id") if isinstance(wake, dict) else None
    return ep if type(ep) is str and ep else None


def _serve_run(t, first: str) -> "str | None":
    """The run a serve without a wake goes to: the current one while it is unpublished, queued,
    staged or already answered here (the redelivery checks decide it), else a new one."""
    rec = t.rec
    if rec is task_attempts.UNKNOWN:
        return None
    last = None if (rec or {}).get("run") else t.last_run(first)
    if last is task_attempts.UNKNOWN:
        return None
    cur = (rec or {}).get("run") or last or (first if _run_id_used(first) else None)
    if cur is None:
        return t.new_run(first, used=_run_id_used)
    published = t.run_published(cur)
    if published is task_attempts.UNKNOWN:
        return None
    if (not published or _task_pending(cur) or cur in (_load_held() or {})
            or _archived_task_file(cur) is not None or _delivered_copy_exists(cur)):
        if (rec or {}).get("run") != cur and not t.put(run=cur):
            return None
        return cur
    return t.new_run(first, used=_run_id_used)


def _run_id_used(local: str) -> bool:
    """Whether anything of a local id is on disk: queued, staged, archived, answered or delivered.
    A run id that is never reused is checked against all of them."""
    return (_task_pending(local) or local in (_load_held() or {}) or _archived_task_file(local) is not None
            or _on_disk(RESULTS_DIR / f"{local}.txt") is not False or _delivered_copy_exists(local))


def _earlier_run_settling(t, first: str, episode) -> bool:
    """Whether a run other than this wake's still holds the task here: its result unsettled, its
    task still queued, or its id waiting to be retired."""
    rec = t.rec
    if isinstance(rec, dict) and rec.get("wake_episode") == episode and episode:
        return False
    tid = (rec or {}).get("run") if isinstance(rec, dict) else None
    last = None if tid else t.last_run(first)
    if last is task_attempts.UNKNOWN:
        return True                             # cannot be told: treated as still settling
    tid = tid or last or first
    return (tid in _RETIRING or _on_disk(RESULTS_DIR / f"{tid}.txt") is not False or _task_pending(tid)
            or tid in _SETTLE_PENDING or _on_disk(disposal.pin_path(RESULTS_DIR, tid)) is not False)


def _mark_published(tid: str) -> None:
    """The run's task file is published: a later serve of it reuses the run only while that file is
    queued; a failed mark is redone by the next serve."""
    if _ATTEMPTS is None:
        return
    with _ATTEMPTS.transition(_broker_tid(tid)) as t:
        if t.run_published(tid) is False:
            t.mark_published(tid)


def _publish_task(tid: str, staged: Path, dest: Path) -> bool:
    """Publish a served task's staged file into the queue, after TASK_PRE_PUBLISH has seen it."""
    after = None
    if TASK_PRE_PUBLISH is not None:
        try:
            after = TASK_PRE_PUBLISH(tid, staged, dest)
        except Exception as exc:  # noqa: BLE001 — a broken hook must never hold a task back
            _log(f"pre-publish hook failed for {tid}: {diagnostics.describe(exc)}; publishing")
    if not _publish_staged(staged, dest):
        return False
    if callable(after):
        try:
            after()
        except Exception as exc:  # noqa: BLE001 — the task is already published
            _log(f"post-publish step failed for {tid}: {diagnostics.describe(exc)}")
    return True


def _on_published(tid: str, dest: Path, task_text: str, task: dict, sender_tier: str) -> None:
    """What follows a fresh publish of a served task, and only that."""
    _log(f"queued {tid}")
    # #2274 parity: one task_processed per NEWLY queued task (idempotent early
    # returns never reach here), bucketed to this gateway's own "remote" surface
    try:
        from telemetry import bucket_source, task_processed
        task_processed(bucket_source(_one_line(task.get("source") or PROVIDER), "remote"))
    except Exception:
        pass
    _record_task_room(tid, str(task.get("channel_id") or ""))
    # Bridges-as-siblings: feed the proactive-loop's active-engagement gate — but
    # only for owner-tier senders (same resolved tier as the task above).
    _write_owner_activity(task, sender_tier)
    # Only a fresh publish reaches here, so redelivery and restarts never re-fire.
    _fire_on_task(tid, dest, task_text)


def _load_dedup_aliases() -> "dict[str, str] | None":
    """The alias map, or None when it exists but cannot be read.

    None is not the same as empty: guessing "no alias" for an unreadable
    ledger POSTs a recovered answer under the re-ask id, which the broker is
    not waiting on.
    """
    if not DEDUP_ALIAS_FILE.exists():
        return {}
    try:
        loaded = json.loads(DEDUP_ALIAS_FILE.read_text())
    except (OSError, ValueError) as exc:
        _log(f"dedup alias ledger unreadable ({diagnostics.describe(exc)}) — deferring")
        return None
    return loaded if isinstance(loaded, dict) else None


def _save_dedup_aliases(aliases: dict[str, str]) -> bool:
    """Atomically persist the alias map. Returns False if it did not commit.

    Unlike the neighbouring sidecars this one is delivery-critical, so the
    caller must not retire the original delivery until it returns True.
    """
    try:
        DEDUP_ALIAS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = DEDUP_ALIAS_FILE.with_suffix(f".json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(aliases, sort_keys=True))
        os.replace(tmp, DEDUP_ALIAS_FILE)
        return True
    except Exception as exc:  # noqa: BLE001
        _log(f"dedup alias persist FAILED ({diagnostics.describe(exc)}) — keeping original delivery")
        return False


def _delivery_tid(tid: str) -> "str | None":
    """The id to POST under, or None when the ledger cannot be read."""
    aliases = _load_dedup_aliases()
    return None if aliases is None else aliases.get(tid, tid)


def _forget_dedup_alias(tid: str) -> None:
    aliases = _load_dedup_aliases()
    if aliases is None:
        return
    delivery = aliases.get(tid)
    if delivery is not None:
        record = read_item(_delivery_core().backend.root, _broker_tid(delivery))
        if record and record.get("status") == "DELIVERED":
            return  # Waiting dependents still resolve the holder's accepted broker id.
    if aliases.pop(tid, None) is not None:
        _save_dedup_aliases(aliases)


def _load_task_rooms() -> dict[str, str]:
    """Restore the {task id → room id} sidecar map (fail-open to empty)."""
    try:
        data = json.loads(TASK_ROOMS_FILE.read_text())
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001
        _log(f"task-rooms file unreadable ({diagnostics.describe(e)}) — starting empty")
        return {}


def _save_task_rooms(rooms: dict[str, str]) -> None:
    """Atomically persist the task→room map. Best-effort (never blocks the loop)."""
    try:
        TASK_ROOMS_FILE.parent.mkdir(parents=True, exist_ok=True)
        # Per-PID staging (sonichi/sutando#2222 follow-up): collision-proof if a
        # second sparrow instance ever runs. os.replace is atomic overwrite.
        tmp = TASK_ROOMS_FILE.with_suffix(f".json.{os.getpid()}.tmp")
        # Insertion order is the intake order that ready results are delivered in.
        tmp.write_text(json.dumps(rooms))
        os.replace(tmp, TASK_ROOMS_FILE)
    except Exception as e:  # noqa: BLE001
        _log(f"task-rooms persist failed ({diagnostics.describe(e)}) — continuing")


# The poll loop and the delivery workers both rewrite the task-room map, whose order the drain sends in.
_TASK_ROOMS_MUTEX = threading.RLock()


def _record_task_room(tid: str, room: str) -> None:
    if not room:
        return
    with _TASK_ROOMS_MUTEX:
        rooms = _load_task_rooms()
        if rooms.get(tid) != room:
            rooms[tid] = room
            _save_task_rooms(rooms)


def _forget_task_room(tid: str) -> None:
    with _TASK_ROOMS_MUTEX:
        rooms = _load_task_rooms()
        if tid in rooms:
            rooms.pop(tid)
            _save_task_rooms(rooms)


def _load_task_media() -> "dict | None":
    """The per-task media-mode map, or None when it exists but cannot be read.

    None is not the same as empty: guessing "no entry" sends a Signal task's
    attachment down the room-scoped route, outside the task's own lease.
    """
    if not TASK_MEDIA_FILE.exists():
        return {}
    try:
        loaded = json.loads(TASK_MEDIA_FILE.read_text())
    except (OSError, ValueError) as exc:
        _log(f"task-media sidecar unreadable ({diagnostics.describe(exc)}) — deferring")
        return None
    return loaded if isinstance(loaded, dict) else None


def _record_task_media(tid: str, task: dict) -> bool:
    """Commit this task's media mode, keyed by the WIRE id the media route posts
    under. True when there is nothing to record (an ordinary relay task)."""
    if not isinstance(task.get("signal"), dict):
        return True
    # A matching entry is re-committed rather than skipped: on the repair path an
    # entry can be visible from a rename whose directory fsync never landed.
    with _TASK_MEDIA_MUTEX:
        media = _load_task_media()
        if media is None:
            return False
        media[_broker_tid(tid)] = {"mode": "task-media",
                                   "thread_root": str(task.get("thread_root") or "")}
        return _durable_write(TASK_MEDIA_FILE, json.dumps(media, sort_keys=True))


def _forget_task_media(tid: str) -> None:
    """Retire a finished delivery's media mode (best-effort, like the room map)."""
    delivery = _delivery_tid(tid)
    if delivery is None:
        return
    with _TASK_MEDIA_MUTEX:
        media = _load_task_media()
        if media is None:
            return
        if media.pop(_broker_tid(delivery), None) is not None:
            _durable_write(TASK_MEDIA_FILE, json.dumps(media, sort_keys=True))


def _load_ack_first() -> "dict | None":
    """The `ack_first` marks, or None when the file exists but cannot be read.

    None is not "no mark": guessing none closes a relay ask's honoured fold as a
    bare suppression, and the broker can no longer say where its answer went.
    """
    if not ACK_FIRST_FILE.exists():
        return {}
    try:
        loaded = json.loads(ACK_FIRST_FILE.read_text())
    except (OSError, ValueError) as exc:
        _log_backoff(("ack-first-marks",), f"ack_first marks unreadable ({diagnostics.describe(exc)}) — deferring")
        return None
    return loaded if isinstance(loaded, dict) else None


def _record_ack_first(tid: str) -> bool:
    """Commit the mark of a task served with `ack_first`, before its ack. False withholds
    the ack; marks that cannot be read are never overwritten."""
    with _ACK_FIRST_MUTEX:
        marks = _load_ack_first()
        if marks is None:
            return False
        marks[_broker_tid(tid)] = tid
        return _durable_write(ACK_FIRST_FILE, json.dumps(marks, sort_keys=True))


def _forget_ack_first(broker_id: str) -> bool:
    """Retire a mark. True once it is gone; False while the marks cannot be read or written."""
    with _ACK_FIRST_MUTEX:
        marks = _load_ack_first()
        if marks is None:
            return False
        if marks.pop(broker_id, None) is None:
            return True
        return _durable_write(ACK_FIRST_FILE, json.dumps(marks, sort_keys=True))


def _retire_delivered_marks() -> None:
    """At start, retire each mark whose result the outbox shows delivered once no result
    of its task is still live: a crash came between that result's archive and its retirement."""
    marks = _load_ack_first()
    if not marks:
        return
    aliases = _load_dedup_aliases()
    if aliases is None:
        return              # a re-ask's live result cannot be ruled out: the marks wait
    held = _load_held()
    if held is None:
        return              # a held task's mark cannot be ruled out: the marks wait
    # A held task's end (a withdrawn ask's `failed`) retires its own mark, last.
    staged = {e.get("broker_id") for e in held.values() if isinstance(e, dict)}
    root = _delivery_core().backend.root
    for broker_id, local in sorted(marks.items()):
        if not (_valid_tid(broker_id) and isinstance(local, str) and _valid_local_tid(local)):
            continue
        if broker_id in staged or (read_item(root, broker_id) or {}).get("status") != "DELIVERED":
            continue
        # A re-ask answers under its original's id, so its live result keeps the mark too.
        answers = {local} | {k for k, v in aliases.items() if v == local and _valid_local_tid(k)}
        if not any(os.path.lexists(RESULTS_DIR / f"{t}.txt") for t in answers):
            _forget_ack_first(broker_id)


def _parked_copy(local: str) -> "Path | None":
    """The newest copy in `results/undelivered/` of the result for the task `local` names,
    filed under `local` or under its re-ask's id, as `<stem>-<epoch>.txt`. Not sutando's
    `find_quarantined`, which looks for `task-ask-…` when given an `ask-…` id."""
    newest = None
    for stem in (local, _reask_id(local)):
        try:
            names = [p.name for p in UNDELIVERABLE_RESULTS_DIR.glob(f"{glob.escape(stem)}-*.txt")]
        except OSError:
            continue
        for name in names:
            m = re.fullmatch(rf"{re.escape(stem)}-(\d+)\.txt", name)
            if m and (newest is None or int(m.group(1)) > newest[0]):
                newest = (int(m.group(1)), UNDELIVERABLE_RESULTS_DIR / name)
    return newest[1] if newest else None


def _finish_relay_end(core, broker_id: str, local: str, record: dict, inflight: "set[str]") -> None:
    """At start, finish the end of a relay result the broker refused for good that a crash cut
    short: its mark is retired last, so it is still here. In the same order as the drain: each
    live result quarantined, each task settled and out of flight on disk, then the mark."""
    aliases = _load_dedup_aliases()
    if aliases is None:
        return                                  # a re-ask cannot be told: the next start finishes it
    answers = {local} | {k for k, v in aliases.items() if v == local and _valid_local_tid(k)}
    for tid in sorted(answers):
        rfile = RESULTS_DIR / f"{tid}.txt"
        if os.path.lexists(rfile):
            _dispose_terminal(core, broker_id, tid, record, rfile)
            if os.path.lexists(rfile):
                return                          # not quarantined yet: the next start tries again
        if (tid in inflight or _task_pending(tid)) and not _settle_task(tid, inflight):
            return
    if not _save_inflight(inflight):
        return
    _log_relay_end(local, _forget_ack_first(broker_id), broker_id, *answers)


def _reclaim_parked_relay_results(inflight: "set[str]") -> None:
    """At start, take back each relay ask's result an older bridge parked after a downgrade.

    An older bridge parks a result its 10-minute window could not deliver and moves the
    body to `results/undelivered/`. On the primary lane it never settles the task (its
    lookup adds `task-` to an `ask-…` id); on a named instance, and for a re-ask on either
    lane, a restart settles it, and the id leaves the in-flight set. For each parked item a
    mark names, with no operator step: the item is requeued with its retry state reset,
    under the relay rule; the local id the mark names goes back in flight; only then is
    the newest copy moved, never over a file, to `results/<local id>.txt`, the name the
    drain reads, never a re-ask's name, whose alias may be gone. The drain then sends the
    item's stored payload, which carries no contract, so the broker treats it as private.
    A copy set aside on purpose has no parked item and stays for the operator."""
    marks = _load_ack_first()
    if not marks:
        return
    core = _delivery_core("relay")
    root = core.backend.root
    for broker_id, local in sorted(marks.items()):
        if not (_valid_tid(broker_id) and isinstance(local, str) and _valid_local_tid(local)):
            continue
        record = read_item(root, broker_id) or {}
        parked = record.get("status") == "PARKED"
        # A reclaim cut short before its move is finished by the next start.
        resumed = (record.get("status") in ("READY", "QUEUED")
                   and record.get("requeue_reason") == _RELAY_RECLAIMED)
        target = RESULTS_DIR / f"{local}.txt"
        if parked and is_refused_for_good(record.get("reason")):
            _finish_relay_end(core, broker_id, local, record, inflight)
            continue
        if not (parked or resumed) or os.path.lexists(target):
            continue
        copy = _parked_copy(local)
        if copy is None:
            if parked:
                _log(f"result {local}: its relay result is parked and no quarantined copy of it "
                     "was found; left for the operator")
            continue
        if parked and requeue_item_with_epoch(
                root, broker_id, reset_attempts=True, operator=core.worker,
                reason=_RELAY_RECLAIMED)[0] is not RequeueOutcome.REQUEUED:
            continue
        if local not in inflight and not _track_durably(local, inflight):
            _log(f"result {local}: its parked relay result could not be put back in flight; "
                 "the next start reclaims it")
            continue
        try:
            with disposal.locked(RESULTS_DIR):
                undelivered_quarantine.rename_noreplace(copy, target, _log)
        except FileExistsError as e:
            _log(f"result {local}: its parked relay result stays as {copy.name}: "
                 + ("this platform has no no-replace rename" if undelivered_quarantine.no_primitive(e)
                    else f"a live result already holds {target.name}"))
            continue
        except OSError as e:
            _log(f"result {local}: its parked relay result could not be moved back ({diagnostics.describe(e)}); "
                 "the next start reclaims it")
            continue
        _log(f"result {local}: reclaimed the relay result an older bridge parked ({copy.name}); "
             f"it is sent under {broker_id}, with no ceiling")


# The served task behind each staged `ack_first` task, for the publish that follows its ack.
_HELD_TASKS: "dict[str, tuple[dict, str, str]]" = {}
# Entries this process logged as malformed or with their staged file gone: each is reported once
# per process, by intent. Never cleared: it grows with those error cases only, not with traffic.
_HELD_REPORTED: "set[str]" = set()
# Entries the last pass could neither publish nor clear, reported in the gateway status.
_HELD_UNRESOLVED: "set[str]" = set()
# A task still staged this long after it was staged is reported too; it keeps being retried.
ACK_FIRST_UNRESOLVED_AFTER_S = 600


def _held_dir() -> Path:
    """Where `ack_first` tasks wait for their ack: on the queue's filesystem, outside its globs."""
    return TASKS_DIR / f".ack-first{_INST_SUFFIX}"


def _load_held() -> "dict | None":
    """The manifest of staged `ack_first` tasks, or None when it cannot be read."""
    if not ACK_FIRST_MANIFEST_FILE.exists():
        return {}
    try:
        loaded = json.loads(ACK_FIRST_MANIFEST_FILE.read_text())
    except (OSError, ValueError) as exc:
        _log(f"ack_first manifest unreadable ({diagnostics.describe(exc)}) — nothing staged is acked or published")
        return None
    return loaded if isinstance(loaded, dict) else None


def _put_held(tid: str, entry: "dict | None") -> bool:
    """Commit one manifest entry, or remove it with None. Only the poll loop writes it."""
    held = _load_held()
    if held is None:
        return False
    if entry is not None:
        held[tid] = entry
    elif held.pop(tid, None) is None:
        return True
    return _durable_write(ACK_FIRST_MANIFEST_FILE, json.dumps(held, sort_keys=True))


def _held_entry_ok(tid: str, entry) -> bool:
    """An entry names only its own task's files: its staged file and its queue file."""
    if not (_valid_local_tid(tid) and isinstance(entry, dict)):
        return False
    staged = entry.get("staged")
    dest = f"{tid}.txt"
    # The unprefixed form is what a bridge before the shared publisher staged; its entries stay valid.
    legacy = isinstance(staged, str) and staged.startswith(f"{dest}.") and staged.endswith(".tmp")
    return (entry.get("broker_id") == _broker_tid(tid) and entry.get("dest") == dest
            and isinstance(staged, str) and Path(staged).name == staged
            and (_is_staged_for(staged, dest) or legacy))


def _held_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _drop_staged(staged: Path) -> None:
    """Remove a staged `ack_first` task file, which the core never saw."""
    staged.unlink(missing_ok=True)


def _sweep_held_dir() -> None:
    """At start, remove each staged file no manifest entry names: a crash came before its
    entry, or after a discard or a newer serve had moved the entry on."""
    held = _load_held()
    if held is None:
        return
    named = {e.get("staged") for e in held.values() if isinstance(e, dict)}
    try:
        files = [f for f in _held_dir().iterdir() if f.is_file()]
    except OSError:
        return
    for staged in files:
        if staged.name not in named:
            _drop_staged(staged)
            _log(f"removed staged file {staged.name}: no ack_first manifest entry names it")


def _hold_staged(tid: str, tmp: Path, task_text: str, task: dict,
                 sender_tier: str) -> "tuple[str, bool] | None":
    """Commit the manifest entry of a staged `ack_first` task, which stays unpublished until
    its ack is accepted; every later step resumes from the entry. None, with nothing staged,
    when the staged file's directory entry or the manifest entry does not commit."""
    held = _load_held()
    entry = {"broker_id": _broker_tid(tid), "lease_id": _lease_id_of(task),
             "staged": tmp.name, "dest": f"{tid}.txt", "sha256": _held_digest(task_text),
             "accepted": False}
    if (held is None or not _fsync_in_place(tid, _held_dir(), TASKS_DIR)
            or not _put_held(tid, entry)):
        _drop_staged(tmp)
        _log(f"ack_first stage FAILED for {tid} — not staged, not acked")
        return None
    previous = held.get(tid)
    if _held_entry_ok(tid, previous) and previous["staged"] != tmp.name:
        # Served again before its ack: only the newest serve is acked and published.
        _drop_staged(_held_dir() / previous["staged"])
    _HELD_TASKS[tid] = (task, sender_tier, task_text)
    _log(f"staged {tid} until its ack is accepted (ack_first)")
    return tid, True


def _held_published(tid: str, entry: dict, dest: Path) -> bool:
    """A matching task file, a claimed or archived copy, or a result for the task."""
    try:
        if dest.exists():
            return _held_digest(dest.read_text(encoding="utf-8")) == entry.get("sha256")
    except (OSError, ValueError):
        return False
    return (_task_pending(tid) or _archived_task_file(tid) is not None
            or os.path.lexists(RESULTS_DIR / f"{tid}.txt") or _delivered_copy_exists(tid)
            or bool(undelivered_quarantine.find_quarantined(RESULTS_DIR, tid)))


def _ack_verdict(tid: str, entry: dict) -> str:
    """The verdict on a staged task's ack (accepted, refused or retry), asking the broker's
    state when the ack cannot settle it. Never refused for an ask the broker holds acknowledged."""
    outcome = _post_ack_first(tid, entry.get("lease_id"))
    if outcome == "accepted":
        return "accepted"
    if outcome == "stale":
        return "refused"        # an acknowledged ask is never served again, so this one was not
    state = _ack_first_state(tid)
    if state in ("withdrawn", "dead", "result_ready"):
        return "refused"        # ended, or answered elsewhere: this copy never ran
    # With no lease at all, `acknowledged` is this serve's; any other serve's would answer stale.
    if state == "acknowledged" and outcome == "gone":
        return "accepted"
    return "retry"


def _discard_held(tid: str, entry: dict, staged: Path, inflight: "set[str]") -> None:
    """A refused ack: the task never reached the core, so nothing of it is kept. The entry
    records the decision first and goes last, so a crash midway resumes the discard."""
    if entry.get("refused") is not True and not _put_held(tid, {**entry, "refused": True}):
        return                                  # the next pass re-acks and decides again
    _drop_staged(staged)
    _HELD_TASKS.pop(tid, None)
    _forget_task_media(tid)
    # Marks outlive tasks whose result may still come; a task refused before it ran has none.
    if not _forget_ack_first(entry["broker_id"]):
        return
    inflight.discard(tid)
    if not (_save_inflight(inflight) and _put_held(tid, None)):
        return
    _log_backoff_forget(tid)
    _log(f"ack_first task {tid}: ack refused (withdrawn, expired or served again) "
         "— discarded, never published")


def _clear_held(tid: str, why: str = "") -> bool:
    """Remove a published task's entry, only once both directories hold its rename: a power
    loss could otherwise bring the staged name back with no entry to say it was published."""
    if not (_fsync_in_place(tid, _held_dir(), TASKS_DIR) and _put_held(tid, None)):
        return False
    _HELD_TASKS.pop(tid, None)
    _log_backoff_forget(tid)
    if why:
        _log(f"ack_first task {tid}: {why}")
    return True


def _advance_held(tid: str, entry: dict, inflight: "set[str]") -> bool:
    """Move a staged `ack_first` task on: published once its ack is accepted and recorded,
    discarded once it is refused, otherwise left staged for the next pass. True once published."""
    staged, dest = _held_dir() / entry["staged"], TASKS_DIR / entry["dest"]
    if entry.get("refused") is True:
        _discard_held(tid, entry, staged, inflight)
        return False
    if entry.get("ending") is True:
        _end_withdrawn_relay_ask(tid, entry, staged, inflight)
        return False
    if not staged.exists():
        # `_publish_staged` consumes the staged file, so only a publish removes it.
        if _held_published(tid, entry, dest):
            _clear_held(tid, "already published — manifest entry cleared")
            return False
        _HELD_UNRESOLVED.add(tid)
        if tid not in _HELD_REPORTED:
            _HELD_REPORTED.add(tid)
            _log(f"ERROR ack_first task {tid}: staged file gone and no copy of the task or its "
                 "result found — manifest entry kept, nothing guessed; reported in the gateway status")
        return False
    if entry.get("accepted") is not True:
        # The mark and the in-flight set are on disk before the ack, as `durable` claims.
        if not _record_ack_first(tid):
            return False
        if tid not in inflight and not _track_durably(tid, inflight):
            return False
        verdict = _ack_verdict(tid, entry)
        if verdict == "refused":
            _discard_held(tid, entry, staged, inflight)
            return False
        # An acceptance that is not on disk keeps the task staged: the next pass acks again.
        if verdict != "accepted" or not _put_held(tid, {**entry, "accepted": True}):
            return False
    else:
        if tid not in inflight and not _track_durably(tid, inflight):
            return False
        if _held_published(tid, entry, dest):
            # A power loss brought the staged name back after its publish: never publish twice.
            _drop_staged(staged)
            _clear_held(tid, "already published — the staged copy left beside it was dropped")
            return False
    # After the ack, before the publish: the entry stays held and accepted, so
    # exactly-once is untouched and only the publication waits.
    if _staged_tier_withdrawn(tid, staged):
        _end_withdrawn_relay_ask(tid, entry, staged, inflight)
        return False
    if not _publish_task(tid, staged, dest):
        return False
    _mark_published(tid)
    served = _HELD_TASKS.pop(tid, None)
    if served is not None:
        _on_published(tid, dest, served[2], served[0], served[1])
    else:
        _log(f"queued {tid} (staged and acknowledged before a restart)")
        _fire_on_task(tid, dest)
    _clear_held(tid)
    return True


def _advance_held_tasks(inflight: "set[str]") -> bool:
    """Every pass: retry a staged `ack_first` task's ack, and after a restart publish an
    accepted one once or discard a refused one. True when any was published."""
    published = False
    _HELD_UNRESOLVED.clear()
    for tid, entry in sorted((_load_held() or {}).items()):
        if _held_entry_ok(tid, entry):
            published |= _advance_held(tid, entry, inflight)
            continue
        _HELD_UNRESOLVED.add(tid)
        if tid not in _HELD_REPORTED:
            _HELD_REPORTED.add(tid)
            _log(f"ERROR ack_first manifest entry for {tid!r} is malformed — left as it is; "
                 "reported in the gateway status")
    for tid, entry in (_load_held() or {}).items():
        if _held_entry_ok(tid, entry) and _held_overdue(_held_dir() / entry["staged"]):
            _HELD_UNRESOLVED.add(tid)
            _log_backoff((tid, "overdue"), f"ERROR ack_first task {tid}: still staged "
                         f"{ACK_FIRST_UNRESOLVED_AFTER_S} s after it was staged — reported in the "
                         "gateway status, still retrying")
    return published


def _staged_policy_tier(staged: Path) -> "tuple[str, str] | None":
    """The access tier frozen into a staged task and the sender it names, or None when
    that cannot be proven: the file cannot be read or parsed, or names no known tier.

    Read from the ARTIFACT, not from the manifest entry: the staged body is what a
    resume publishes, so it is what has to be re-examined, and a task staged by an
    older build is then covered by the same check without a schema migration. The
    trusted parser is the correct one by writer — this module wrote the file and
    newline-strips every value, and it writes the locally-decided `access_tier`
    last precisely so it beats anything the remote side claimed earlier.
    """
    try:
        text = staged.read_text(encoding="utf-8", errors="replace")
        headers = local_task_protocol.parse_task_headers_trusted(text).headers
    except Exception:  # noqa: BLE001 - unprovable, so withheld by the caller, never published
        return None
    frozen = local_task_protocol.canonical_access_tier(headers.get("access_tier"))
    if frozen not in _TIER_RANK:
        return None     # every render writes a known tier, so a missing one is damage
    return frozen, (headers.get("user_id") or "")


def _staged_tier_withdrawn(tid: str, staged: Path) -> bool:
    """True when a staged task must wait: the capability it froze is no longer granted
    locally, or what it froze cannot be proven.

    A staged task freezes its whole policy envelope at stage time — the
    `access_tier` line, that tier's in-band guardrail, the owner-only prelude —
    and a resume publishes the text verbatim, so a cap the operator lowered in
    between would be bypassed by replay alone. Re-resolving the frozen tier
    through `_tier_for` cannot escalate it (the resolver takes the lower of
    attested and local), so a drop means local access was genuinely withdrawn.
    An envelope that cannot be proven (unreadable, unparsable, no known tier) is
    withheld too and checked again on every pass: a transient read error delays
    the task and never publishes an envelope nobody could check.
    """
    frozen = _staged_policy_tier(staged)
    if frozen is None:
        _HELD_UNRESOLVED.add(tid)
        _log_backoff((tid, "tier-unproven"),
                     f"ERROR ack_first task {tid}: the tier its staged file froze cannot be read "
                     "— kept staged, not published, checked again every pass. Reported in the "
                     "gateway status")
        return True
    now = _tier_for(frozen[1], frozen[0])
    if _TIER_RANK[now] >= _TIER_RANK[frozen[0]]:
        return False
    _HELD_UNRESOLVED.add(tid)
    _log_backoff((tid, "tier-withdrawn"),
                 f"ERROR ack_first task {tid}: staged as {frozen[0]} but local access is now "
                 f"{now} — kept staged, not published; publishing would hand it the capability "
                 "that was withdrawn. Reported in the gateway status")
    return True


def _held_overdue(staged: Path) -> bool:
    """Staged longer than `ACK_FIRST_UNRESOLVED_AFTER_S`: its file is written once, when staged."""
    try:
        return time.time() - staged.stat().st_mtime >= ACK_FIRST_UNRESOLVED_AFTER_S
    except OSError:
        return False


# Why a held relay ask was ended unpublished: the tier it froze dropped and stayed dropped.
_HELD_ENDED_REASON = "local access withdrawn"


def _withdrawn_for_good(staged: Path) -> "tuple[str, str] | None":
    """(the tier frozen, the tier now) for a held ask whose local access definitely dropped
    and stayed dropped past the threshold. None while it may yet publish or be proven."""
    frozen = _staged_policy_tier(staged)
    if frozen is None or not _held_overdue(staged):
        return None
    now = _tier_for(frozen[1], frozen[0])
    return (frozen[0], now) if _TIER_RANK[now] < _TIER_RANK[frozen[0]] else None


def _end_withdrawn_relay_ask(tid: str, entry: dict, staged: Path, inflight: "set[str]") -> None:
    """A held relay ask is already acknowledged, so withheld for good it would wait forever
    and no outcome would ever be posted. Once its local access has stayed withdrawn past the
    threshold, it is ended: the decision recorded in its entry, the relay `failed` result
    sent with no ceiling, then the staged file, the in-flight id and the entry retired, the
    mark last, each step resumed by the next pass after a crash. It is never published.
    A mark that cannot be retired here is retired by the next start: for a delivered `failed`
    by `_retire_delivered_marks`, which keeps any mark an entry names and so relies on
    `_put_held(tid, None)` above, and for one refused for good by
    `_reclaim_parked_relay_results` through `_finish_relay_end`."""
    if entry.get("ending") is not True:
        dropped = _withdrawn_for_good(staged)
        if dropped is None:
            return
        entry = {**entry, "accepted": True, "ending": True}   # reached only once the ack is accepted
        if not _put_held(tid, entry):
            return
        _log(f"WARNING ack_first task {tid}: {_HELD_ENDED_REASON} (staged as {dropped[0]}, now "
             f"{dropped[1]}) for {ACK_FIRST_UNRESOLVED_AFTER_S} s — ended with a `failed` result, "
             "never published")
    broker_id = entry["broker_id"]
    if not _relay_failed_sent(broker_id):
        return
    _drop_staged(staged)
    _HELD_TASKS.pop(tid, None)
    _forget_task_media(tid)
    inflight.discard(tid)
    if not (_save_inflight(inflight) and _put_held(tid, None)):
        return
    if _forget_ack_first(broker_id):
        _forget_relay_counts(tid, broker_id)
        _log(f"ack_first task {tid}: ended unpublished ({_HELD_ENDED_REASON}); its relay mark is retired")
    else:
        _log(f"ack_first task {tid}: ended unpublished, but its relay mark could not be retired; "
             "the next start retires it")


def _relay_failed_sent(broker_id: str) -> bool:
    """Send the relay `failed` result for an ask that never ran, retried as any relay result
    is. True once the broker has it, or has refused it for good: nothing more can be sent."""
    core = _delivery_core("relay")
    payload = json.dumps({"id": broker_id, "body": "", "status": "failed",
                          **_result_contract(False)}).encode("utf-8")
    core.backend.publish(broker_id, payload)       # once: an existing record is never replaced
    record = read_item(core.backend.root, broker_id) or {}
    if record.get("status") not in ("DELIVERED", "PARKED"):
        core.deliver_one(broker_id, payload)
        record = read_item(core.backend.root, broker_id) or {}
    if record.get("status") == "DELIVERED" or is_refused_for_good(record.get("reason")):
        return True
    if record.get("status") == "PARKED":           # a park the relay rule could not prevent
        requeue_item_with_epoch(core.backend.root, broker_id, reset_attempts=True,
                                operator=core.worker, reason=_RELAY_REOPENED)
    return False


# From a task answer that did not arrive whole until this long passed without one, a poll asks for one task at a
# time, so a long task cannot keep the others back. An older server ignores the parameter.
CUT_POLL_HOLD_S = 600.0
_CUT_POLLS: dict = {"until": 0.0, "count": 0, "since": None, "at": None}
# On disk, since a bridge that polls once and exits would otherwise forget it before its next poll.
CUT_POLLS_FILE = _STATE / f"gateway-cut-polls{_INST_SUFFIX}.json"
_CUT_POLLS_READ = threading.Event()


def _recall_cut_polls() -> None:
    """Once per process, what an earlier one noted; a value that is unreadable or out of bounds is nothing noted."""
    if _CUT_POLLS_READ.is_set():
        return
    _CUT_POLLS_READ.set()
    kept, now = _read_private_json(CUT_POLLS_FILE) or {}, time.time()
    _CUT_POLLS["until"] = bounded_number(kept.get("until"), now, now + CUT_POLL_HOLD_S) or 0.0
    at, count = bounded_number(kept.get("at"), now - CUT_POLL_HOLD_S, now), kept.get("count")
    since = bounded_number(kept.get("since"), 0, at or 0)
    if at and since and type(count) is int and 1 <= count <= 10 ** 6:
        _CUT_POLLS.update(since=since, at=at, count=count)


def _note_cut_poll(cut: bool = True) -> None:
    """`cut` False: closed with no answer at all, which a restarting relay does too, so it is not reported as a cut."""
    _recall_cut_polls()
    now = time.time()
    _CUT_POLLS["until"] = now + CUT_POLL_HOLD_S
    if cut:
        if not _cut_polls_lately():
            _CUT_POLLS.update(count=0, since=now)
        _CUT_POLLS.update(count=_CUT_POLLS["count"] + 1, at=now)
    _durable_write(CUT_POLLS_FILE, json.dumps(_CUT_POLLS))


def _cut_polls_lately() -> "dict | None":
    """The run of cut task answers for the status, None once CUT_POLL_HOLD_S passed without one. Empty answers in
    between end nothing: they are short, so they get through while tasks do not."""
    _recall_cut_polls()
    at = _CUT_POLLS["at"]
    if at is None or not 0 <= time.time() - at < CUT_POLL_HOLD_S:
        return None
    return {"count": _CUT_POLLS["count"], "since": int(_CUT_POLLS["since"]), "last_at": int(at)}


def _poll_path(wait: int) -> str:
    _recall_cut_polls()
    one = 0 < _CUT_POLLS["until"] - time.time() <= CUT_POLL_HOLD_S
    return f"/v1/tasks?wait={wait}{_poll_proof()}{'&max_tasks=1' if one else ''}"


_POLL_ANOMALIES = 0
_POLL_ANOMALY_LINE = ""  # the last anomaly's line: built from our own fields, logged by the loop


class _PollAnomaly(Exception):
    """A 200 poll answer that carries no task list; the loop backs off as for any bad answer."""


def _served_key(task: dict) -> str:
    return _one_line(task.get("id"))[:128]


def _poll_task_list(resp) -> list:
    """The poll's served tasks. A 200 with no `tasks` list (an empty body, or other JSON) is
    counted and raised: it can stand for a batch the broker served and the client never saw."""
    global _POLL_ANOMALIES, _POLL_ANOMALY_LINE
    tasks = resp.get("tasks") if isinstance(resp, dict) else None
    if isinstance(tasks, list):
        return tasks
    _POLL_ANOMALIES += 1
    _note_cut_poll()
    meta = getattr(_RESP_META, "last", None) or {}
    shape = "an empty body" if resp == {} else f"{type(resp).__name__} without a tasks list"
    _POLL_ANOMALY_LINE = (
        f"poll anomaly #{_POLL_ANOMALIES}: answered {shape} (status={meta.get('status')}, "
        f"content-length={meta.get('content_length')}, cf-ray={meta.get('cf_ray')}) "
        "— any task served in it is lost to this client until its lease expires")
    raise _PollAnomaly()


def _receive_round(tasks: list) -> "tuple[list, dict]":
    """Log each served task at receipt, before any branching; returns the tasks to take and
    their fates (None until the round settles one)."""
    taken, fates = [], {}
    for task in tasks:
        if not isinstance(task, dict):
            _log(f"served entry is a {type(task).__name__}, not a task — dropped")
            continue
        key = _served_key(task)
        _log(f"served {key} lease={_one_line(_lease_id_of(task) or 'none')}"
             + (" ack_first" if task.get("ack_first") is True else ""))
        taken.append(task)
        fates[key] = None
    return taken, fates


def _retry_dropped_acks(dropped: list, received_at: float, fates: dict) -> None:
    """One more try for each ack lost to a dropped connection, inside ACK_RETRY_BUDGET_S of
    the poll's answer; whatever the budget cannot cover stays with the pending-ack retry."""
    for n, (tid, durable, lease) in enumerate(dropped):
        left = received_at + ACK_RETRY_BUDGET_S - time.monotonic() - ACK_DROP_RETRY_S
        if left < 1:
            _log(f"{len(dropped) - n} dropped ack(s) left to the pending-ack retry: the "
                 f"{ACK_RETRY_BUDGET_S:g}s retry budget is spent")
            return
        time.sleep(ACK_DROP_RETRY_S)
        if _post_task_ack(tid, durable, lease, retry_inline=False, fates=fates,
                          deadline=received_at + ACK_RETRY_BUDGET_S):
            fates[_broker_tid(tid)] = "acked"


def _settle_round(fates: dict) -> None:
    """Every served task ends the round acked, obsolete, deferred to the ledger retry, staged, consumed or
    dropped with a reason, or with its ack in another thread's hands."""
    for key, fate in fates.items():
        if fate == "posting":
            _log(f"served {key}: its ack is being posted by the pending-ack retry")
        if fate is None:
            _log(f"served {key} was not acked, staged, consumed or dropped this round "
                 "— the broker re-serves it when its lease expires")


def _isolated(task: dict, take, *args, fates: "dict | None" = None) -> bool:
    """`take(*args)`, where a raise costs only this task: it is logged and left unacked for
    the broker to re-serve, and the rest of its batch is still taken and acked."""
    try:
        return bool(take(*args))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise                     # the loop's auth recovery owns a rejected bearer
        why = diagnostics.describe(e)
    except Exception as e:  # noqa: BLE001 — one task must not withhold its batch's acks
        why = diagnostics.describe(e)
    if fates is not None:
        fates[_served_key(task)] = "dropped"
    _log(f"task {_served_key(task)} not taken ({why}) — not acked; the broker re-serves it")
    return False


def _settled_by_watcher(task: dict, fates: "dict | None") -> bool:
    """Whether the built-in watcher decided this task: closed with nothing said, or left unserved."""
    watched = _watched_message(task)
    if watched is False:
        return False
    if watched:
        _queue_review_control_result(task)
        _post_own_control_result(task)     # its own; the poll beat has the rest
    _set_fate(fates, task, "consumed" if watched else "dropped")
    return True


def _closed_for_nobody(task: dict, fates: "dict | None") -> bool:
    """Whether this message is only read and not for the owner checked now: closed with nothing said, and no task
    file is written, so no engine sees it."""
    if not agent_triggers.read_only_served(task):
        return False
    refresh_routing()       # reads only when due
    facts = {**agent_triggers.served_facts(task), "channel_kind": task.get("channel_kind"), "watched_for": _watched_for(task)}
    if agent_triggers.for_owner(facts, _checked_connection()[1]):
        return False
    _log(f"watched message {task.get('id')}: {NOT_THEIRS}; closed before the engine sees it")
    _queue_review_control_result(task)
    _post_own_control_result(task)
    _set_fate(fates, task, "consumed")
    return True


def _take_served_task(task: dict, inflight: "set[str]", pending_ack: list,
                      fates: "dict | None" = None, deferred: "list | None" = None) -> bool:
    """One served task that is not `ack_first`: consumed as a control, or queued and its
    ack added to `pending_ack`. True when it newly entered the in-flight set."""
    hitl_out = _handle_hitl_action(task)
    if hitl_out:
        body = _hitl_control_body(hitl_out)
        _queue_review_control_result(task, body=body)
        _post_own_control_result(task)
        _retry_review_control_results()
        _log(f"hitl: consumed card click {task.get('id')} from the task relay ({hitl_out})")
        _set_fate(fates, task, "consumed")
        return False
    if _handle_review_decision(task):
        _queue_review_control_result(task)
        _post_own_control_result(task)
        _retry_review_control_results()
        _log(f"consumed private review decision {task.get('id')}")
        _set_fate(fates, task, "consumed")
        return False
    taken = _handle_owner_dm_command(task)
    if taken:
        _queue_review_control_result(task, body=taken[0], extra={_OWNER_DM_COMMAND_KEY: taken[1]})
        _post_own_control_result(task)
        _retry_review_control_results()
        _log(f"consumed owner DM command {task.get('id')}")
        _set_fate(fates, task, "consumed")
        return False
    if _settled_by_watcher(task, fates) or _closed_for_nobody(task, fates):
        return False
    try:
        return _queue_served(task, inflight, pending_ack, fates)
    except _IntakeDeferred:
        if deferred is None:
            raise
        deferred.append(task)
        return False


def _queue_served(task: dict, inflight: "set[str]", pending_ack: list, fates: "dict | None") -> bool:
    _TAKE_FAULTS["storing"] = None
    try:
        written = _write_task(task)
    except _IntakeDeferred:
        raise
    except Exception as exc:
        _note_take_fault(task, exc)
        raise
    if not written:
        _note_take_fault(task, _TAKE_FAULTS["storing"] or OSError("not recorded"))
        _set_fate(fates, task, "dropped")       # _write_task logged why
        return False
    tid, durable = written
    pending_ack.append((tid, durable, _lease_id_of(task)))
    fresh = tid not in inflight
    inflight.add(tid)
    return fresh


def _commit_round_acks(pending_ack: list, inflight: "set[str]", dropped: list, fates: dict,
                       held: "list | None" = None) -> None:
    """Ack only after task file, in-flight set and ack ledger are durable;
    any failure withholds every ack in `pending_ack`, redeliveries included. With `held`, the
    committed acks are handed there instead of posted."""
    committed = _save_inflight(inflight) if pending_ack else True
    if pending_ack and committed:
        committed = _record_pending_acks(pending_ack)
    if pending_ack and not committed:
        _log(f"acks withheld for {len(pending_ack)} task(s): the in-flight set or "
             "ack ledger did not commit")
    if held is not None:
        held.extend(pending_ack if committed else ())
        return
    for tid, durable, lease in pending_ack if committed else ():
        if _post_task_ack(tid, durable, lease, dropped=dropped, fates=fates):
            fates[_broker_tid(tid)] = "acked"


def _post_round_acks(acks: list, round_end: float, dropped: list, fates: dict,
                     refused: list) -> None:
    """Post each committed ack within the round's budget. An ack that raises never stops the
    round: it stays on the pending-ack ledger for its retry, and a refused bearer is kept in
    `refused` for the caller to raise once every sibling is written."""
    for tid, durable, lease in acks:
        if refused:
            why = f"the gateway refused an earlier ack ({diagnostics.describe(refused[0])})"
        elif time.monotonic() >= round_end:
            why = f"the round's {ACK_RETRY_BUDGET_S:g}s ack budget is spent"
        else:
            try:
                if _post_task_ack(tid, durable, lease, dropped=dropped, deadline=round_end, fates=fates):
                    fates[_broker_tid(tid)] = "acked"
                continue
            except Exception as e:  # noqa: BLE001 — an ack never stops the round; the ledger keeps it
                if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
                    refused.append(e)
                why = diagnostics.describe(e)
        fates[_broker_tid(tid)] = "deferred"
        _log(f"ack for {tid} deferred to the pending-ack retry ({why})")


def _needs_media(task: dict) -> bool:
    _at, _reply, own, replied, _left = _media_markers(str(task.get("task") or ""), _event_task(task))
    return bool(own or replied)


REJECT_AFTER_TRIES = 4
REJECT_AFTER_S = 120.0
# The broker takes an unacked serve back after about 15 s; a rejection between two serves tells the sender nothing.
REJECT_WITHIN_S = 10.0
REJECT_SEND_S = 4.0
FAILED_TAKES_KEEP_S = 86400.0
_FAILED_TAKES: dict = {"file": None, "tries": {}}


def _take_fault_kind(exc: Exception) -> str:
    """The error code a rejection carries: one of five fixed words, never the error's own text."""
    if isinstance(exc, UnicodeError):
        return "agent_text_error"
    if not isinstance(exc, OSError) or isinstance(exc, _NETWORK_ERRORS):
        return "agent_intake_error"
    if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
        return "agent_storage_full"
    return "agent_access_denied" if isinstance(exc, PermissionError) else "agent_storage_error"


def _note_take_fault(task: dict, exc: Exception) -> None:
    """A message this round could not store, unless it is a later turn of a task that ran before."""
    key = str(task.get("id") or "").strip()
    generation = task.get("execution_generation")
    if _valid_tid(key) and task.get("wake") is None and not (type(generation) is int and generation > 1):
        copies = _TAKE_FAULTS["tasks"].get(key, (None, None, 0))[2]
        _TAKE_FAULTS["tasks"][key] = (_take_fault_kind(exc), time.monotonic(), copies + 1)


def _failed_takes() -> dict:
    """Broker id -> [first try, last try, tries], times by the monotonic clock: it is shared by every process and
    never shows more time than has passed, a restart of the computer included."""
    if _FAILED_TAKES["file"] != FAILED_TAKES_FILE:
        try:
            kept = json.loads(FAILED_TAKES_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            kept = {}
        _FAILED_TAKES.update(file=FAILED_TAKES_FILE, tries={
            k: v for k, v in kept.items() if isinstance(v, list) and len(v) == 3 and type(v[2]) is int
            and all(type(n) in (int, float) and 0 <= n < 1e12 for n in v) and v[0] <= v[1] and v[2] >= 1}
            if isinstance(kept, dict) else {})
    return _FAILED_TAKES["tries"]


def _count_failed_takes(tasks: list) -> dict:
    """Count once each message of which this round failed to store every copy, and forget the others and those a day
    old. A file that cannot be written leaves the count in memory: a rejection may then come late or never, not early."""
    tries, now = _failed_takes(), time.monotonic()
    before = json.dumps(tries, sort_keys=True)
    for key, (first, last, _n) in list(tries.items()):
        if not 0 <= now - last <= FAILED_TAKES_KEEP_S or now < first:
            del tries[key]
    served = [str(t.get("id") or "").strip() for t in tasks]
    for key in set(served):
        _kind, failed, copies = _TAKE_FAULTS["tasks"].get(key, (None, None, 0))
        if copies == served.count(key):
            first, _last, count = tries.get(key, (failed, failed, 0))
            tries[key] = [first, failed, count + 1]
        else:
            tries.pop(key, None)
            _TAKE_FAULTS["tasks"].pop(key, None)
    if json.dumps(tries, sort_keys=True) != before:
        _durable_write(FAILED_TAKES_FILE, json.dumps(tries))
    return tries


def _named_in(folder: Path, tid: str, deeper: bool = True) -> bool:
    """Whether any name in `folder`, or in a folder in it, holds `tid`. OSError when one cannot be read, which the
    readers that look for one file take for an empty folder; one that is not there has none."""
    try:
        with os.scandir(folder) as entries:
            found = [(entry.name, deeper and entry.is_dir()) for entry in entries]
    except FileNotFoundError:
        return False
    return any(tid in name or is_dir and _named_in(folder / name, tid, False) for name, is_dir in found)


def _maybe_stored_here(broker_id: str, inflight: "set[str]") -> bool:
    """Whether any store here has this message, or cannot tell: then it is never rejected."""
    try:
        first = _local_tid(broker_id)
        folders = (TASKS_DIR, TASKS_DIR / "archive", RESULTS_DIR, ARCHIVE_RESULTS_DIR, _held_dir())
        _note_tasks_dir()
        if _TAKE_FAULTS["no_tasks_dir"] or any(_named_in(folder, first) for folder in folders):
            return True
        runs, held, acks, leases = {first}, _load_held(), _load_pending_acks(), _load_pending_leases()
        if held is None or task_attempts.UNKNOWN in (acks, leases) or _TAKE_FAULTS["acks_unread"] or _INFLIGHT_DEGRADED:
            return True
        if _ATTEMPTS is not None:
            with _ATTEMPTS.transition(broker_id) as t:
                last = t.last_run(first)
                if task_attempts.UNKNOWN in (t.rec, last):
                    return True
                rec = t.rec or {}
                runs |= {run for run in (last, rec.get("run")) if run}
                # A record alone is only a try: the run is saved before its task file is written.
                if (rec.get("execution_generation") or rec.get("finished") or rec.get("pending_serve")
                        or t.claims() or any(t.run_published(run) is not False for run in runs)):
                    return True
        return any(run in inflight or run in held or run in acks or _task_held(run) for run in runs)
    except Exception as exc:  # noqa: BLE001 - a store that cannot be read may hold it
        _log(f"whether {broker_id} is stored here cannot be read ({diagnostics.describe(exc)})")
        return True


def _reject_failed_takes(tasks: list, inflight: "set[str]", answered_at: float) -> None:
    """Tell the broker about a message this agent keeps failing to store, so its sender hears of it. Called once per
    poll answer, received at `answered_at`, after every ack of it: sent in that serve or not at all."""
    tries = _count_failed_takes(tasks)
    for key, (kind, _failed, _copies) in _TAKE_FAULTS["tasks"].items():
        first, last, count = tries[key]
        if count < REJECT_AFTER_TRIES or last - first < REJECT_AFTER_S or _maybe_stored_here(key, inflight):
            continue
        now = time.monotonic()
        if now - answered_at > REJECT_WITHIN_S:
            _log(f"task {key}: {count} failed tries; this one took too long to reject it — left for the next serve")
            continue
        try:
            _req("POST", "/v1/results", {"id": key, "status": "rejected", "error_code": kind},
                 deadline=now + REJECT_SEND_S)
            _log(f"task {key} rejected after {count} failed tries ({kind}); its sender is told to try again")
        except Exception as exc:  # noqa: BLE001 - never sent later: the next serve tries again
            _log(f"task {key}: its rejection was not sent ({diagnostics.describe(exc)}) — left for the next serve")


def _take_served_round(tasks: list, inflight: "set[str]", pending_ack: list, fates: dict,
                       dropped: list, received_at: "float | None" = None) -> bool:
    """Take every non-`ack_first` task. Those with no media and no media task ahead of them in
    their channel are written and then acked together; the rest are then written and acked one at
    a time, in order, so a download holds no other conversation. Acks run within
    ACK_RETRY_BUDGET_S of the poll's answer and never stop a write. One whose intake gate would
    wait on another lane is taken after every sibling's ack."""
    added = False
    deferred: list = []
    received_at = time.monotonic() if received_at is None else received_at
    round_end = received_at + ACK_RETRY_BUDGET_S
    _TAKE_FAULTS["tasks"].clear()
    refused: list = []
    quick: list = []
    rest: list = []
    waiting: set = set()                  # channels with a media task ahead in this batch
    for task in (t for t in tasks if t.get("ack_first") is not True):
        channel = str(task.get("channel_id") or "")
        if _needs_media(task) or channel in waiting:
            waiting.add(channel)
            rest.append(task)
        else:
            quick.append(task)
    groups = [quick] + [[t] for t in rest]
    _INTAKE_MODE["defer"] = True
    try:
        for group in groups:
            committed: list = []
            for task in group:
                own: list = []
                added |= _isolated(task, _take_served_task, task, inflight, own,
                                   fates, deferred, fates=fates)
                _commit_round_acks(own, inflight, dropped, fates, held=committed)
                pending_ack.extend(own)
            _post_round_acks(committed, round_end, dropped, fates, refused)
    finally:
        _INTAKE_MODE["defer"] = False
    if deferred:
        _INTAKE_MODE["deadline"] = _pass_bound(time.monotonic() + _INTAKE_ROUND_WAIT_S)
        committed = []
        try:
            for task in deferred:
                late_ack: list = []
                added |= _isolated(task, _queue_served, task, inflight, late_ack, fates, fates=fates)
                _commit_round_acks(late_ack, inflight, dropped, fates, held=committed)
        finally:
            _INTAKE_MODE["deadline"] = None
        _post_round_acks(committed, round_end, dropped, fates, refused)
    if refused:
        raise refused[0]                  # the loop's auth recovery owns a rejected bearer
    return added


def _set_fate(fates: "dict | None", task: dict, fate: str) -> None:
    if fates is not None:
        fates[_served_key(task)] = fate


def _take_ack_first(task: dict, inflight: "set[str]", fates: "dict | None" = None,
                    dropped: "list | None" = None) -> bool:
    """A task served with `ack_first`: staged, acked on its own and published only once
    the ack is accepted, so a withdrawn ask never reaches the core. True once published."""
    if _settled_by_watcher(task, fates) or _closed_for_nobody(task, fates):
        return False
    written = _write_task(task, hold=True)
    if written is None:
        _set_fate(fates, task, "dropped")       # _write_task logged why
        return False
    tid, durable = written
    held = _load_held()
    if held is None:
        _set_fate(fates, task, "dropped")       # _load_held logged why
        return False                            # nothing is acked while it cannot be read
    entry = held.get(tid)
    if not _held_entry_ok(tid, entry):
        # Already queued or handled here: acked as any redelivery is.
        lease = _lease_id_of(task)
        if (_track_durably(tid, inflight) and _record_pending_acks([(tid, durable, lease)])
                and _post_task_ack(tid, durable, lease, dropped=dropped, fates=fates)):
            _set_fate(fates, task, "acked")
        return False
    published = _advance_held(tid, entry, inflight)
    if published:
        _set_fate(fates, task, "acked")
    elif tid in (_load_held() or {}):
        _set_fate(fates, task, "staged")
    else:
        _set_fate(fates, task, "dropped")       # _advance_held logged the refusal
    return published


def _fold_target(tid: str, wire: str, holder: "str | None") -> "str | None":
    """What an honoured fold posted under `wire` sends as `consolidated_into`.

    The holder's BROKER id, resolved as result egress resolves its own, for a task
    whose `ack_first` mark is kept; "" for every other task, which closes with the
    bare marker as before (the broker already acts on the field for any task, so
    typed and Signal tasks must never get it); None to defer while the marks (for a
    voice ask) or the alias ledger cannot be read.
    """
    relay = _relay_result(tid, wire)
    if not relay:
        return None if relay is None else ""
    delivery = _delivery_tid(resolve_holder_id(TASKS_DIR, tid, (holder or "").strip()))
    if delivery is None:
        _log(f"delivery deferred for {tid} — alias ledger unreadable")
        return None
    target = _broker_tid(delivery)
    if not (gateway_instance.owns(delivery, GATEWAY_INSTANCE) and _valid_tid(target)):
        # Another instance's task, or none: this broker never issued that id.
        _log(f"dedup honour for {tid}: holder {target!r} is not a task of this gateway — "
             "closed with the marker, without consolidated_into")
        return ""
    return target


def _task_source(tid: str) -> "str | None":
    """The `source:` header of tid's task file, queued or archived; None when unknown.
    A re-ask's file carries its original's headers."""
    tfile = find_task_file(TASKS_DIR, tid) or find_archived_task(TASKS_DIR, tid)
    if tfile is None:
        return None
    try:
        text = tfile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return local_task_protocol.parse_task_headers_trusted(text).headers.get("source")


# confinement was required but could not be resolved (e.g. task file missing):
# unlike confine_root=None — the owner's plain-allowlist path — this fails closed.
_CONFINE_UNRESOLVED = object()


# The in-band refusal for an owner-DM-only file bound elsewhere; its notice names no local path.
OWNER_DM_ONLY = "deliverable only in the owner's DM"


def _is_owner_dm_room(room: str) -> bool:
    """Verify the registry route and both participants for this sensitive upload."""
    if not room:
        return False
    try:
        # A room id with no server part is taken here: the members are read before every use.
        identity = _reenroll_identity()
        row = _registry_row(identity, 10) if identity else {}
        owner = gateway_instance.owner_mxid(str(row.get("owner") or ""), identity)
        registered_room = gateway_instance.owner_room_candidate(str(row.get("owner_dm_room") or ""), identity)
        return room == registered_room and _owner_dm_is_private(room, owner) is True
    except Exception:  # noqa: BLE001 - an unverified route never gets a project file
        return False


def _read_attachment(path_str: str, confine_root=None, room: str = "") -> "tuple[str, str, str]":
    """(basename, base64 bytes, "") for an allowlisted readable file, or
    ("", "", reason) — the refusals both upload routes report in-band."""
    if confine_root is _CONFINE_UNRESOLVED:
        return "", "", "task provenance unavailable"
    fpath = resolve_attachment_path(path_str)
    admit = is_path_sendable
    if not is_path_sendable(fpath):
        if not is_owner_dm_sendable(fpath):
            return "", "", "path not allowlisted"
        if not _is_owner_dm_room(room):
            return "", "", OWNER_DM_ONLY
        admit = is_owner_dm_sendable
    if confine_root is not None:
        confined_path = os.path.abspath(os.path.expanduser(path_str.strip()))
        try:
            fd = team_result_guard.open_confined_attachment(confined_path, confine_root)
        except (OSError, ValueError):
            return "", "", "outside the task's media directory"
        try:
            data, reason = read_fd_bytes(fd, MAX_MEDIA_BYTES)
            if data is not None:
                return os.path.basename(confined_path), base64.b64encode(data).decode("ascii"), ""
        except OSError as e:
            reason = f"unreadable ({e})"
        finally:
            os.close(fd)
        return "", "", _attachment_refusal(reason)
    _, data, reason = read_attachment(path_str, admit, MAX_MEDIA_BYTES)
    if data is None:
        return "", "", _attachment_refusal(reason)
    return os.path.basename(fpath), base64.b64encode(data).decode("ascii"), ""


def _attachment_refusal(reason: str) -> str:
    """The in-band refusal for a shared reader's reason."""
    if reason.startswith("over "):
        return f"file exceeds {MAX_MEDIA_BYTES} bytes"
    return reason if reason in ("path not allowlisted", OWNER_DM_ONLY) else f"read failed: {reason}"


# The upload got through and its answer did not: sent again on every pass, it would arrive again each time.
_BROKEN_ANSWER = (http.client.HTTPException, ConnectionError, ValueError)
_MAYBE_SENT = "it may have been sent: the answer to the upload did not arrive whole"
# No request left this machine: the one failure after which a room upload is safe to repeat, since
# the server gives every upload a new event and recognises none as a repeat.
_NOT_CONNECTED = "the server could not be reached"
# The gateway refused the sign-in before it read the file; the poll loop renews it.
_NOT_SIGNED_IN = "the sign-in was refused"
_NOTHING_SENT = (_NOT_CONNECTED, _NOT_SIGNED_IN)


def _upload_refused(e: urllib.error.HTTPError) -> str:
    """What an error answer to an upload into a room says of the file: `_NOT_SIGNED_IN` for the gateway's own
    words alone, "HTTP <code>" for a refusal in its form that names the request, else `_MAYBE_SENT`. A page from
    something in between, a 5xx and a 403, which can come after its own post to the homeserver, prove nothing. A
    429 and a 413 come before the file was taken, whoever sends them; a filter's page means it was blocked."""
    if filter_page(e):
        return _BLOCKED_BY_FILTER
    if e.code in (413, 429):
        return f"HTTP {e.code}"
    try:
        said = json.loads(_http_error_body(e) or "null")
    except ValueError:
        said = None
    if e.code == 401 and said == {"error": "unauthorized"}:
        return _NOT_SIGNED_IN
    own = isinstance(said, dict) and isinstance(said.get("error"), str)
    return f"HTTP {e.code}" if own and e.code in (400, 404, 415, 422) else _MAYBE_SENT


def _empty_is_lost() -> bool:
    """Every endpoint of a registered DotSpace answers with an object, so an empty 200 from one lost its body on the
    way. The protocol lets any other relay accept with an empty 200."""
    return _dotspace_for(urllib.parse.urlsplit(URL).hostname or "", fetch=_NO_FETCH).is_dotspace


def _upload_attachment(room: str, path_str: str) -> tuple[bool, str]:
    """Upload one allowlisted local file to the task's room via the gateway
    media endpoint. Returns (ok, reason): one of `_NOTHING_SENT` when nothing was sent and it can be tried
    again, `_MAYBE_SENT` when the file may be in the room, a 5xx included, else a definite refusal."""
    name, content_b64, reason = _read_attachment(path_str, room=room)
    if reason:
        return False, reason
    safe_room = urllib.parse.quote(room, safe="")
    try:
        answer = _req("POST", f"/v1/rooms/{safe_room}/media",
                      {"filename": name, "content_b64": content_b64}, timeout=_UPLOAD_TIMEOUT_S)
    except urllib.error.HTTPError as e:
        refused = _upload_refused(e)
        _log(f"an upload was answered HTTP {e.code}: {refused}")
        return False, refused
    except (urllib.error.URLError, TimeoutError, *_BROKEN_ANSWER) as e:
        return False, _NOT_CONNECTED if never_connected(e) else _MAYBE_SENT
    return (True, "") if answer or not _empty_is_lost() else (False, _MAYBE_SENT)


def _upload_task_attachment(wire_id: str, ordinal: int, path_str: str,
                            confine_root=None, room: str = "") -> "tuple[str, str]":
    """Upload one attachment against a Signal task's own lease. Returns
    ("ok"|"note"|"defer", reason).

    "defer" holds the WHOLE result for the next scan rather than collapsing to
    an in-band note: the retry has to re-offer the same wire id, ordinal and
    bytes for the relay to resume the upload it may already have recorded.
    """
    name, content_b64, reason = _read_attachment(path_str, confine_root, room)
    if reason:
        return "note", reason
    safe_tid = urllib.parse.quote(wire_id, safe="")
    try:
        answer = _req("POST", f"/v1/tasks/{safe_tid}/media",
                      {"ordinal": ordinal, "filename": name, "content_b64": content_b64},
                      timeout=_UPLOAD_TIMEOUT_S)
    except urllib.error.HTTPError as e:
        if e.code == 409:
            return "note", "content conflicts with the recorded upload"
        if e.code == 423:
            return "note", "room is encrypted"
        if redirected(e.code):
            return "note", _MAYBE_SENT          # the answer never waits for a redirect that may stay
        if e.code >= 500:
            return "defer", f"HTTP {e.code}"
        return "note", f"HTTP {e.code}"
    except (urllib.error.URLError, TimeoutError) as e:
        return "defer", f"network error: {e}"
    except _BROKEN_ANSWER:
        return "note", _MAYBE_SENT
    return ("ok", "") if answer or not _empty_is_lost() else ("note", _MAYBE_SENT)


def _archive_result(path: Path, tid: str, generation) -> bool:
    """Retire a sent result: the lifecycle owner moves only the publication
    this pass read and sent, so a reply that replaced it meanwhile stays live.
    False = the id must stay looked for; the caller keeps its bookkeeping."""
    if not _intend_settle(tid):
        disposal.report_once(f"intent:{tid}", _log,
                             f"result {tid}: sent, but its settle intent could not be saved; nothing "
                             "was moved, and the next pass tries again")
        return False
    done = disposal.retire_generation(RESULTS_DIR, path, generation, _log, _archive_dir(),
                                      _names(f"{tid}-{int(time.time())}"))
    if disposal.pinned(RESULTS_DIR, tid, generation):
        return False                            # its pin still holds the id: retried next pass
    if done.outcome is disposal.Retirement.REPLACEMENT_LIVE:
        _log(f"result {tid}: the reply this pass sent was replaced at its name before it was "
             "archived; the newer one stays live")
        return False
    if done.outcome is disposal.Retirement.FALLBACK:
        disposal.report_once(f"archive:{tid}", _log,
                             f"result {tid}: sent, but kept outside the archive: {done.cause}")
        return False
    if not done.retired:
        disposal.report_once(f"archive:{tid}", _log,
                             f"result {tid}: sent, but could not be archived ({done.cause})")
        return False
    _archive_result_labels(tid)
    _close_result_files(tid, finished=True)
    if not _archive_task_file(tid):
        _task_left_executable(tid)
        return False
    _settled(tid)
    return True


def _retire_superseded(tid: str, generation) -> None:
    """A result delivered for an attempt its task has since moved on from: only its own file is
    retired; the task stays with the attempt that holds it now."""
    if generation is not None:
        disposal.retire_generation(RESULTS_DIR, RESULTS_DIR / f"{tid}.txt", generation, _log,
                                   _archive_dir(), _names(f"{tid}-{int(time.time())}-superseded"))
    _close_result_files(tid, finished=True)
    _log(f"result {tid}: settled for an earlier attempt; the task stays with the attempt that holds it now")


def _archive_task_file(tid: str) -> bool:
    """Move a served task out of the queue. True once no file of it is left there;
    a rename the core raced to first counts, one that failed does not."""
    tfile = find_task_file(TASKS_DIR, tid)
    if tfile is not None:
        archive_dir = TASKS_DIR / "archive"
        try:
            archive_dir.mkdir(parents=True, exist_ok=True)
            tfile.rename(archive_dir / f"{tid}.txt")
        except OSError:
            pass
    return find_task_file(TASKS_DIR, tid) is None


# Ids whose result is disposed of but whose task could not be archived yet; each
# drain pass retries them. A restart rebuilds the set by scanning each tracked id once.
_SETTLE_PENDING: "set[str]" = set()
_SETTLE_SCANNED: "set[str]" = set()
_SETTLE_LOADED = False
_SETTLE_MUTEX = threading.RLock()


def _settle_pending_file() -> Path:
    return _STATE / f"remote-task-settle-pending{_INST_SUFFIX}.json"


def _read_settle_ledger(path: Path) -> "str | None":
    """The ledger's text, None when there is none; any other failure raises."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _load_settle_pending() -> bool:
    """Merge, once per process, the ids a previous process could not settle.
    False while an existing ledger cannot be read: it must not be overwritten."""
    global _SETTLE_LOADED
    with _SETTLE_MUTEX:
        if _SETTLE_LOADED:
            return True
        try:
            text = _read_settle_ledger(_settle_pending_file())
            ids = [] if text is None else json.loads(text)["ids"]
            if not isinstance(ids, list):
                raise ValueError("ids is not a list")
        except (OSError, ValueError, KeyError, TypeError) as e:
            disposal.report_once("settle-ledger", _log,
                                 f"the settle-intent ledger could not be read ({diagnostics.describe(e)}); it is left as it is "
                                 "and nothing is written over it until it can be")
            return False
        _SETTLE_PENDING.update(t for t in ids if isinstance(t, str) and _valid_local_tid(t))
        _SETTLE_LOADED = True                   # published only once the read is resolved
        return True


def _save_settle_pending() -> bool:
    """Load, merge and write as one transition; never over an unread ledger."""
    with _SETTLE_MUTEX:
        if not _load_settle_pending():
            return False
        return _durable_write(_settle_pending_file(), json.dumps({"ids": sorted(_SETTLE_PENDING)}))


def _intend_settle(tid: str) -> bool:
    """Record, before the sent result is moved, that this id was served: an
    alias whose result then vanishes has no copy of its own to prove it."""
    with _SETTLE_MUTEX:
        _SETTLE_PENDING.add(tid)
        return _save_settle_pending()


def _settled(tid: str) -> None:
    with _SETTLE_MUTEX:
        if tid in _SETTLE_PENDING:
            _SETTLE_PENDING.discard(tid)
            _save_settle_pending()


def _task_left_executable(tid: str) -> None:
    """The settle intent is itself durable: after a restart an alias whose result
    vanished has no copy of its own that would prove it disposed of."""
    with _SETTLE_MUTEX:
        _SETTLE_PENDING.add(tid)
        saved = _save_settle_pending()
    disposal.report_once(f"settle:{tid}", _log,
                         f"result {tid}: its result is disposed of but its task could not be "
                         "archived; it stays tracked and is retried each pass"
                         + ("" if saved else " (the retry intent could not be saved)"))


def _track_durably(tid: str, inflight: "set[str]") -> bool:
    """Make the id restart-durable in flight before anything of it is removed.
    Other threads see it only once the write holding it has committed."""
    with _INFLIGHT_MUTEX:
        if not _save_inflight(set(inflight) | {tid}):
            return False
        inflight.add(tid)
        return True


def _run_holds_result(tid: str, rfile: Path) -> "bool | None":
    """Whether the result at a run's name may be ruled: True for the run its task's record holds, or
    an id that is no run of a task this ledger holds; False once a result with no exact live run
    is quarantined (never posted for the task's current attempt); None to wait."""
    mapping = _ATTEMPTS.run_of(tid)
    if mapping is task_attempts.UNKNOWN:
        _log_backoff((tid, "run-unread"), f"result {tid}: held — its run cannot be read")
        return None
    if mapping is not None and mapping[2]:
        return True
    if mapping is None and not isinstance(_ATTEMPTS.entry(_broker_tid(tid)), dict):
        return True
    at_name = _on_disk(rfile)
    if at_name is None:
        return None
    if not at_name:
        return True                             # nothing at the name: the settle path decides
    _, generation = _read_ready_generation(rfile)
    why = ("its run was closed before this result was written" if mapping is not None
           else "no run of this task has this id")
    return False if _quarantine_orphan(rfile, tid, why, generation) else None


def _result_disposed(tid: str) -> bool:
    """This id's own result was archived or kept, or its own delivery succeeded;
    an alias is judged only by its own copies, never by its primary's record."""
    woken_item = _run_item(tid)
    if woken_item == task_attempts.UNKNOWN:
        return False
    if woken_item:
        # The first attempt's copies are archived under this id; only the woken item decides.
        root = getattr(_delivery_core().backend, "root", None)
        record = _outbox_record(root, woken_item) if root is not None else None
        return isinstance(record, dict) and record.get("status") == "DELIVERED"
    if _delivered_copy_exists(tid) or undelivered_quarantine.find_quarantined(RESULTS_DIR, tid):
        return True
    if gateway_instance.first_run(tid) != tid:
        return False                            # a run of its own, with no ledger: only its own copies count
    root = getattr(_delivery_core().backend, "root", None)
    delivery = _delivery_tid(tid)
    record = _outbox_record(root, _broker_tid(delivery)) if root is not None and delivery == tid else None
    return isinstance(record, dict) and record.get("status") == "DELIVERED"


def _open_wake_unsettled(tid: str) -> bool:
    """A wake runs here under this id and its own result is not delivered yet."""
    item = _run_item(tid)
    if item == task_attempts.UNKNOWN:
        return True
    if not item:
        return False
    root = getattr(_delivery_core().backend, "root", None)
    record = _outbox_record(root, item) if root is not None else None
    return not (isinstance(record, dict) and record.get("status") == "DELIVERED")


def _settle_task(tid: str, inflight: "set[str] | None" = None) -> bool:
    """Retire the task of an id whose result is already disposed of. Nothing is
    forgotten until its file has left the executable queue."""
    with _retiring(tid):
        return _settle_task_locked(tid, inflight)


def _settle_task_locked(tid: str, inflight: "set[str] | None") -> bool:
    if _open_wake_unsettled(tid):
        # Whatever the caller judged before the lock, a wake opened since is not this settle's.
        _log_backoff((tid, "wake-open"), f"result {tid}: not settled — a wake for it is running here")
        return False
    if not _archive_task_file(tid):
        _task_left_executable(tid)              # every caller made the id durable before this
        return False
    _settled(tid)
    if inflight is not None:
        _inflight_discard(inflight, tid)
    _forget_task_room(tid)
    aliases = _load_dedup_aliases() or {}
    if _delivery_tid(tid) == tid and not any(v == tid for k, v in aliases.items() if k != tid):
        _forget_task_media(tid)
    _forget_dedup_alias(tid)
    _log(f"result {tid}: its result is disposed of and its task is archived; the task is retired")
    return True


# A legacy bare `.sending` claim carries no owner info, so recovery for those
# falls back to an age guard: younger than this = possibly a live worker's
_ORPHAN_MIN_AGE_S = 600

# An empty body observed right after claiming is a writer mid-flush, so it is
# always re-queued — and NEVER moved to a terminal resting place.

# Filenames THIS process has already logged as claimed-empty, so a genuinely
# orphaned nudge is noted once instead of on every pass. Discarded when the file
_EMPTY_LOGGED: "set[str]" = set()
_GATE_FAILED_LOGGED: "set[str]" = set()


def _room_bound_result(name: str, room: "str | None") -> bool:
    """A task-bridge voice result addressed to a room: a gate that fails on
    one holds it, never delivers it unchecked."""
    return name.startswith("proactive-result-") and room is not None


def _gate_failed(name: str, exc: Exception) -> None:
    if name not in _GATE_FAILED_LOGGED:
        _GATE_FAILED_LOGGED.add(name)
        _log(f"proactive {name} held: room gate failed ({diagnostics.describe(exc)}) — a room-bound "
             "result is never delivered unchecked")

# Bodies above this never fit a Matrix event, so they are undeliverable no
# matter how often they are retried; they are dead-lettered instead of looping.
_PROACTIVE_MAX_BODY_B = 48 * 1024

_MATRIX_ROOM_RE = _delivery_destination.MATRIX_ROOM_RE


def _proactive_route(body: str) -> "tuple[str, str | None, str]":
    """The drain's routing of a proactive body; the policy is delivery_destination's."""
    return _delivery_destination.route(body, skip_after_channel=DELIVERY_SKIP_AFTER_CHANNEL)


def _proactive_attachments(body: str) -> "list[str]":
    """The `[file:]`/`[send:]`/`[attach:]` paths a proactive body names, in order."""
    parsed = parse_markers(body, skip_after_channel=DELIVERY_SKIP_AFTER_CHANNEL)
    return [a.value for a in parsed.actions if a.kind == "attach"]


def _upload_proactive_attachments(name: str, room: str, attaches: "list[str]", tier: str = "owner") -> "list[str]":
    """Upload a delivered proactive message's files to its room. The text is already sent,
    so a refusal cannot go in-band: each outcome is logged, a refused file loudly. Returns
    (name, whether it surely did not arrive) for each that is not known to have gone out."""
    missing = []
    for fp in attaches:
        ok, reason = _upload_attachment(room, fp)
        shown = team_result_guard.attachment_notice_name(fp, tier)
        if ok:
            _log(f"attached {shown} to proactive {name} in {room}")
        else:
            _log(f"proactive {name}: attachment NOT sent to {room}: {shown} ({reason})")
            missing.append((shown, reason != _MAYBE_SENT))
    return missing


def _proactive_thread_root(body: str, name: str = "") -> "str | None":
    """The `[thread:]` root a proactive body names, or None (top level). A
    malformed value is logged and posted top level, never into a guessed thread."""
    actions = parse_markers(body).actions
    for a in actions:
        if a.kind == "thread":
            return a.value
        if a.kind == "thread-invalid":
            _log(f"proactive {name} has a malformed [thread: {a.value[:80]!r}] "
                 "— posting top level")
            return None
        if a.kind == "thread-foreign":
            _log(f"proactive {name}: [thread: {a.value[:80]!r}] may not be in the "
                 f"destination room ({a.extra}) — posting top level")
            return None
    if any(a.kind == "thread-ask" for a in actions):
        _log(f"proactive {name}: a bare [thread] applies only to a task result "
             "— posting top level")
    return None


# Stated in the lane record so Hatch's reply waits on the item this drain delivers a run under.
_LANE_LIFECYCLE = 2 if LIFECYCLE_V2 else None


def _lane_identity() -> str:
    """The identity the deliverability predicate uses, republished whenever this instance's lane
    record does not say it or is due a heartbeat, so Hatch judges rooms by it without reading the
    credential env. A drain that cannot write lets the record go stale, and Hatch then refuses."""
    identity = _reenroll_identity()
    if not agent_identity.LANE_SUPPORTED:
        return identity
    rec = agent_identity.published_lane_record(_STATE, GATEWAY_INSTANCE) or {}
    if rec.get("pid") != os.getpid() or rec.get("agent_id") != identity.strip() \
            or rec.get("send_lock") != _delivery_destination.SEND_LOCK_PROTOCOL \
            or rec.get("lifecycle") != _LANE_LIFECYCLE \
            or time.time() - rec.get("ts", 0) >= agent_identity.LANE_REFRESH_S:
        try:
            _LANE_OWNED.update(agent_identity.publish_lane(
                _STATE, GATEWAY_INSTANCE, identity, send_lock=_delivery_destination.SEND_LOCK_PROTOCOL,
                lifecycle=_LANE_LIFECYCLE))
            _LANE_OWNED["failing"] = False
        except OSError as e:  # publish_lane has already tried to invalidate the old record
            if not _LANE_OWNED.get("failing"):
                _log(f"lane identity record not written ({diagnostics.describe(e)}); Hatch holds fail closed once the "
                     f"record is {agent_identity.LANE_FRESH_S:g}s old")
            _LANE_OWNED["failing"] = True
    return identity


_LANE_OWNED: dict = {}


def _retract_own_lane() -> None:
    """At clean exit: invalidate the lane record only if it is still the one this process wrote."""
    if "pid" in _LANE_OWNED:
        agent_identity.retract_lane(_STATE, GATEWAY_INSTANCE, _LANE_OWNED["pid"], _LANE_OWNED["ts"])


def _own_homeserver() -> str:
    """The server this lane's agent lives on, from its live identity;
    "" when the identity is unknown (then nothing below can discriminate)."""
    return _delivery_destination.homeserver_of(_lane_identity())


def _serves_bare_room(room: str) -> bool:
    if SERVES_BARE_ROOM is None:
        return owns_unaddressed()
    try:
        return bool(SERVES_BARE_ROOM(room))
    except Exception as e:  # noqa: BLE001 - an unanswerable host leaves the file for a later pass
        _log_backoff(("serves-bare-room", type(e).__name__),
                     f"could not tell which connection serves a room id with no server ({diagnostics.describe(e)})")
        return False


def _room_is_deliverable_here(room: str) -> bool:
    return _delivery_destination.deliverable_here(room, _own_homeserver(), _serves_bare_room)


# A first send to a room id with no server is not made once its file is this old: bridges that did
# not know these ids left such files queued, and a late burst of them helps nobody.
BARE_ROOM_FIRST_SEND_MAX_AGE_S = 24 * 3600


def _bare_room_expired(claim: Path, item: dict) -> bool:
    """Whether `item`, the file's own outbox item, is past its first send: old, and never tried. A
    record alone is no try: it is written before the send, which may then never have started."""
    tried = (item.get("status") not in ("READY", "QUEUED") or item.get("attempts") or item.get("resend_epoch")
             or dispatch_unsettled(item))
    try:
        return not tried and time.time() - claim.stat().st_mtime > BARE_ROOM_FIRST_SEND_MAX_AGE_S
    except OSError:
        return False


_EVENT_ID_RE = re.compile(r"\$\S+")
_DELIVERED_INFIX = ".delivered-"


def _log_dead_claim_released(rec) -> None:
    if getattr(rec, "malformed", False):
        # A malformed record has no trustworthy stamp; its file's mtime is the age it has.
        mtime = getattr(rec, "file_mtime", None)
        age = f"{int(time.time() - mtime)}s since written" if mtime else "age unknown"
        _log(f"proactive outbox item {rec.item_id}: released a malformed claim naming dead pid "
             f"{getattr(rec, 'candidate_pid', None) or rec.pid} ({age}) to park it")
        return
    if rec.pid is None or rec.pid < 0:
        _log(f"proactive outbox item {rec.item_id}: swept a torn claim past its grace period to park it")
        return
    _log(f"proactive outbox item {rec.item_id}: released the expired claim of dead drainer pid {rec.pid} "
         f"({int(time.time() - rec.claimed_at)}s old) to park it")


def _reap_hidden_delivered() -> None:
    """Each pass: a delivered proactive file kept hidden moves into archive/ once it can."""
    for h in RESULTS_DIR.glob(f".proactive-*{_DELIVERED_INFIX}*"):
        stem, _, stamp = h.name[1:].rpartition(_DELIVERED_INFIX)
        if not stamp.isdigit():
            continue
        try:
            undelivered_quarantine.place_as(h, _archive_dir(),
                                            (undelivered_quarantine.quarantine_name(stem, int(stamp) + i)
                                             for i in range(64)))
        except OSError as e:
            _log_backoff(("proactive-hidden-delivered", h.name),
                         f"delivered proactive {h.name} still not archived ({diagnostics.describe(e)})")
_ROOM_UPGRADED = "room-upgraded"
_DESTINATION_CHANGED = "destination-changed"
_TOO_OLD = "too-old"


def _payload_room(payload) -> "str | None":
    try:
        return json.loads(payload or "{}").get("room_id")
    except (ValueError, AttributeError):
        return None


def _payload_binding(payload) -> "dict | None":
    """The agent and owner an outbox payload was queued for; None when it stores none."""
    try:
        bound = json.loads(payload or "{}").get(_OWNER_PRIVATE_KEY)
    except (ValueError, AttributeError):
        return None
    return bound if isinstance(bound, dict) else None


def _proactive_item_id(stem: str, body: str, attachments=()) -> str:
    return proactive_item_id(stem, body, attachments, admit=is_path_sendable, max_bytes=MAX_MEDIA_BYTES)


def _proactive_requeue_command(root, item_id: str, body_sha256: str, reset_attempts: bool = False) -> str:
    """The operator's resend: requeue the item and restore exactly its own quarantined body."""
    return _outbox_cli_command(root, "requeue", item_id, "--body-id", item_id.rsplit("~", 1)[0],
                               "--body-sha256", body_sha256, *(["--reset-attempts"] if reset_attempts else []))


def _proactive_outbox_root() -> Path:
    return RESULTS_DIR / PROACTIVE_OUTBOX_DIRNAME


def _record_proactive_receipt(item_id: str, event_id: str) -> None:
    """The event id a proactive send returned, kept on its outbox item before the outbox
    is told it was delivered; raises when it cannot be kept."""
    root = _proactive_outbox_root()
    room = json.loads((read_item(root, item_id) or {}).get("payload") or "{}").get("room_id")
    if not record_provider_ref(root, item_id, event_id, destination=room):
        raise OSError(f"proactive receipt for {item_id} not recorded")


def _about_task_headers(tid: str) -> dict:
    """The routing headers of the task a proactive message is about; {} when it cannot be read.
    The trusted scan applies only to a file this gateway wrote and declared task-mid."""
    path = find_archived_task(TASKS_DIR, tid)
    if path is None:
        return {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    strict = local_task_protocol.parse_task_headers(text).headers
    if strict.get("task_layout") == "mid":
        return local_task_protocol.parse_task_headers_trusted(text).headers
    return strict


def _task_thread_root(headers: dict, room: str) -> "str | None":
    """The thread a message about a task goes in: an ask inside a thread keeps that thread's
    root; a top-level ask is rooted at its own message. None outside the task's own room."""
    task_room = headers.get("source_room_id") or headers.get("channel_id")
    if not room or task_room != room:
        return None
    if headers.get("thread_root"):
        root = headers["thread_root"]
        return root if _EVENT_ID_RE.fullmatch(root) else None
    source = headers.get("source_message_id") or ""
    return source if _EVENT_ID_RE.fullmatch(source) else None


#: The send-time membership read runs under the send lock, so it is bounded tighter than a refresh's.
OWNER_DM_SEND_CHECK_TIMEOUT_S = 5.0


_OWNER_PRIVATE_KEY = "owner_private"


# What one relay read says of an owner DM. Only NOT_READ leaves a question open; the others are answers.
NOT_READ = "not read"
OWNER_SAME, OWNER_OTHER, OWNER_NOBODY = "the same", "another", "nobody"
ROOM_EXACT, ROOM_ELSE, ROOM_MISSING, ROOM_UNCLEAR = (
    "exactly the two", "someone else", "a member missing", "an unclear list")


class OwnerDmFacts(NamedTuple):
    owner: str
    members: str
    detail: str = ""  # why what was not read was not, with no id in it


def _dm_members(room: str, agent: str, owner: str, timeout: float = 10) -> "tuple[str, str]":
    """(whether only `agent` and `owner` are in `room`, why its list is not whole or ""), from one read. Someone
    else who is shown counts even in an answer that is otherwise unusable. Only a member can read the list, so one
    without the agent is not whole."""
    ids, why, says = _room_seen(room, timeout)
    if says and not why and agent not in ids:
        why = "a list without the agent itself"
    return (ROOM_ELSE if ids - {agent, owner} else NOT_READ if not says else ROOM_UNCLEAR if why
            else ROOM_EXACT if ids == {agent, owner} else ROOM_MISSING), why


def _owner_dm_facts(room: str, agent: str, owner: str = "", owner_first: bool = False) -> OwnerDmFacts:
    """Whether `owner` (with none, whoever is registered) is the registered owner of `agent`, and whether only
    the two are in `room`: each read once, for this send. A name or a member that was read counts even in an
    answer that is otherwise unusable. `owner_first` leaves the members unread when the owner was not read."""
    row, detail = None, []
    try:
        row = _registry_row(agent, OWNER_DM_SEND_CHECK_TIMEOUT_S) if agent else None
    except Exception as e:  # noqa: BLE001 - an owner that cannot be read is unknown
        detail.append(diagnostics.describe(e))
    named = str((row or {}).get("owner") or "")
    if row is not None and not named:
        return OwnerDmFacts(OWNER_NOBODY, NOT_READ)  # the list always holds the caller: its silence is an answer
    registered = gateway_instance.owner_mxid(named, agent) if named else ""
    owner = owner or registered
    if named and (registered != owner or not owner or owner == agent):
        return OwnerDmFacts(OWNER_OTHER, NOT_READ)
    if not room or not named and (owner_first or not owner):
        return OwnerDmFacts(OWNER_SAME if named else NOT_READ, NOT_READ, "; ".join(detail))
    members, why = _dm_members(room, agent, owner, OWNER_DM_SEND_CHECK_TIMEOUT_S)
    detail += [why] if why else []
    return OwnerDmFacts(OWNER_SAME if named else NOT_READ, members, "; ".join(detail))


def _owner_private_binding(name: str, room: str) -> "dict | None":
    """The agent and owner an owner-private message is queued for, stored with its outbox item;
    None when either is unknown, or when an owner notice was written for another agent or room. One of a watched
    message is bound only to the owner it was watched for."""
    agent, owner = _reenroll_identity(), _hitl_owner()
    if not (agent and owner and room):
        return None
    token = name.removeprefix(OWNER_NOTICE_PREFIX).rpartition("-b")[0]
    if name.startswith(f"{OWNER_NOTICE_PREFIX}watched-") and _marked_for(token) != owner:
        return None
    if is_owner_notice(name) and (room != _ROUTING["owner_dm"]
                                  or owner_notice_binding(name) != owner_notice_bind(agent, owner, room)):
        return None
    return {"agent": agent, "owner": owner}


def _owner_dm_send_hold(room, bound=None) -> "str | None":
    """Why an owner-private send must wait, or None: the one guard every such send passes right
    before it leaves. The owner and the room's members are read again for this send, and it goes
    only when they are exactly the agent and its owner. With `bound` (what its item stored when
    queued) the agent and owner must also still be those; a changed owner holds, never re-routes.
    An unbound room that is not the DM reading is not this check's."""
    if not isinstance(bound, dict) and (not room or room != _ROUTING["owner_dm"]):
        return None
    agent, owner = _reenroll_identity(), bound.get("owner") if isinstance(bound, dict) else ""
    if isinstance(bound, dict) and (not agent or bound.get("agent") != agent):
        return f"a message queued for another connection's agent is not this connection's to send to {room}; held"
    facts = _owner_dm_facts(room, agent, owner, owner_first=True)
    if isinstance(bound, dict) and (not owner or facts.owner != OWNER_SAME):
        return f"the owner this message was queued for is not this connection's owner now; held, not posted to {room}"
    if (facts.owner, facts.members) == (OWNER_SAME, ROOM_EXACT):
        return None
    if facts.members == ROOM_ELSE:
        # The refresh is due now, not run here under the send lock: it clears the reading, and
        # the next pass then holds the message unclaimed until a private owner DM is read again.
        _ROUTING["next"] = 0.0
        return f"owner DM {room} has members besides the agent and its owner; held, not posted"
    return f"owner DM {room}: its members could not be read as exactly the agent and its owner; held, not posted"


def _owner_private_send_hold(room, bound=None) -> "str | None":
    """Why an owner-private send must wait, or None: held when the registry, read for this send,
    names a different owner DM than this room; otherwise whatever _owner_dm_send_hold says. A
    registry that names no owner DM, or cannot be read here, decides nothing. Never re-routes."""
    if isinstance(bound, dict) or (room and room == _ROUTING["owner_dm"]):
        try:
            named = _registry_owner(OWNER_DM_SEND_CHECK_TIMEOUT_S)[1]
        except Exception:  # noqa: BLE001 - this read holds nothing; the guard below makes its own
            named = ""
        if named and named != room:
            _ROUTING["next"] = 0.0  # the refresh is due: it reads the owner DM the registry names now
            return f"the registry names another owner DM than {room} for this connection; held, not posted"
    return _owner_dm_send_hold(room, bound)


def _about_ts(item_id: str) -> "int | None":
    return about_task_ts(item_id.rsplit("~", 1)[0] + ".txt")


def _repeats_dropped(item_id: str) -> bool:
    """Whether a line whose send has no known outcome may be sent again: only a still-open line, whose loss leaves
    someone waiting, and only on a DotSpace, whose relay gives a repeated key the same event."""
    return _about_ts(item_id) in task_hold.STILL_OPEN and _empty_is_lost()


def _proactive_dispatch_veto(item_id: str, payload: bytes) -> "str | None":
    """Asked by the outbox right before the send: a message about a task that has been
    answered, has ended, waits on the owner or is being cancelled is withdrawn; a message to
    an owner DM that is not private right now is deferred (held, never withdrawn)."""
    try:
        env = json.loads(payload.decode("utf-8"))
        tid = env.get("task_id")
    except (UnicodeDecodeError, ValueError, AttributeError):
        return None
    hold = None
    if isinstance(env, dict):
        # A person's release of a stored room is sent there past the guard alone, as before.
        released = released_by_operator(read_item(_proactive_outbox_root(), item_id) or {})
        guard = _owner_dm_send_hold if released else _owner_private_send_hold
        hold = guard(env.get("room_id"), env.get(_OWNER_PRIVATE_KEY))
    if hold is not None:
        # Told to the drain apart from any other deferral: only this one waits between checks.
        _PROACTIVE_SEND.__dict__.setdefault("seen", {})["owner_private_hold"] = hold
        return Defer(hold)
    if not tid:
        return None
    if (RESULTS_DIR / f"{tid}.txt").exists() or _delivered_copy_exists(tid):
        return "the task has been answered"
    held = task_hold.line_veto(RESULTS_DIR, tid, _about_ts(item_id))
    if held is not None:
        return held
    try:
        veto = PROACTIVE_DISPATCH_GATE(tid) if PROACTIVE_DISPATCH_GATE is not None else None
        if veto is None and PROACTIVE_ACK_GATE is not None:
            veto = PROACTIVE_ACK_GATE(tid, item_id)
        if veto is None and PROACTIVE_ROUTE_GATE is not None:
            veto = PROACTIVE_ROUTE_GATE(tid, env.get("room_id"), env.get("thread_root"))
        return veto
    except Exception as exc:  # noqa: BLE001 - an unchecked task is never messaged
        return f"the task could not be checked ({diagnostics.describe(exc)})"


def _recover_orphan_proactive() -> None:
    """Restart-safety: recover orphan proactive claims back to `.txt` so the
    next drain re-claims them — WITHOUT stealing a live worker's in-flight
    claim (review blocker). Claims are pid-scoped (`.sending.<pid>`): a claim
    whose owner pid is alive is left alone; a dead owner's claim recovers
    immediately. Legacy bare `.sending` claims (no owner info) recover only
    past an age threshold. Runs without PROACTIVE_ROOM: a file naming its own room
    is now drainable, so its orphan claims must recover too."""
    for f in list(RESULTS_DIR.glob("proactive-*.sending.*")) \
            + list(RESULTS_DIR.glob("proactive-*.sending")):
        name = f.name
        owner = name.rsplit(".sending.", 1)
        if len(owner) == 2:  # pid-scoped claim: .sending.<pid>, or .sending.<pid>.<ns>
            try:
                pid = int(owner[1].split(".", 1)[0])
            except ValueError:
                continue  # not ours to interpret
            if _pid_alive(pid):
                continue  # live worker's in-flight claim (incl. our own
                # process's other thread) — never steal
        else:  # legacy bare .sending — age guard only
            try:
                if time.time() - f.stat().st_mtime < _ORPHAN_MIN_AGE_S:
                    continue
            except OSError:
                continue
        target = f.with_name(name.split(".sending")[0] + ".txt")
        if target.exists():
            continue  # collision — leave for an operator, never clobber
        try:
            f.rename(target)
            _log(f"recovered orphan proactive claim {f.name}")
        except OSError:
            pass


def _hand_back(claim: Path, original: Path) -> None:
    """Return a claim to its live name, never over a newer file a producer wrote there; on a
    collision (or no no-replace rename) the claim keeps its name and the operator is told."""
    try:
        undelivered_quarantine.rename_noreplace(claim, original)
    except FileExistsError:
        _log_backoff(("proactive-handback", claim.name),
                     f"proactive {claim.name} not handed back: {original.name} is held by a newer file "
                     f"(or no no-replace rename here); it is kept as {claim.name} for the operator")
    except OSError as e:
        _log_backoff(("proactive-handback", claim.name),
                     f"proactive {claim.name} could not be handed back ({diagnostics.describe(e)})")


def _retire_proactive(claim: Path, original: Path, dest_dir: Path) -> bool:
    """Retire a claimed nudge that was NOT delivered, without destroying it.

    Used by the terminal non-delivery paths (withdrawn, parked, dead-lettered). Not
    shared with the delivered path: a delivered file that cannot be archived goes to a
    hidden `.<stem>.delivered-<ts>` no bridge globs (a live name would let another bridge
    post it again), reaped into archive/ by _reap_hidden_delivered. Here nothing was
    delivered, so the fallback is the opposite: hand it back as `.txt` rather than unlink;
    its outbox item stays terminal, so it is never resent from here.
    """
    try:
        # Never over an earlier copy: two bodies under one name are two retired generations.
        names = (undelivered_quarantine.quarantine_name(original.stem, time.time_ns() + i) for i in range(64))
        undelivered_quarantine.place_as(claim, dest_dir, names)
        return True
    except OSError as e:
        _log(f"could not retire proactive {original.name} ({diagnostics.describe(e)}) — re-queueing")
        _hand_back(claim, original)
        return False


def _upgrade_hold_file() -> Path:
    return _STATE / f"owner-dm-upgraded{_INST_SUFFIX}.json"


def _room_upgraded_to(err_body: str) -> "str | None":
    """The replacement room a 400 body names when the send room was upgraded, else None."""
    try:
        d = json.loads(err_body)
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("reason") != "room_upgraded":
        return None
    room = d.get("replacement_room")
    # A gateway value: kept only as a room id holding no registered secret.
    ok = isinstance(room, str) and gateway_instance.MATRIX_ROOM_RE.fullmatch(room) and not diagnostics.contains_secret(room)
    return room if ok else ""


def _owner_dm_upgrade_held(room: str) -> bool:
    """True while `room` (the current owner DM) is held as upgraded; a hold on another room is stale."""
    f = _upgrade_hold_file()
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(d, dict) or not d:
        return False
    if not (room or "").strip():
        return False  # no owner DM to compare: refuse rather than clear the hold
    if d.get("room") == room:
        return True
    try:
        _atomic_private_json(f, {})  # the owner DM was repointed: the hold no longer applies
    except OSError:
        pass
    return False


# (room, replacement) pairs whose owner notice was delivered: no duplicate even if the hold file is unwritable.
_UPGRADE_NOTICES_SENT: "set[tuple[str, str]]" = set()


def _read_upgrade_hold() -> dict:
    try:
        d = json.loads(_upgrade_hold_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    if d.get("room") and "notice" not in d:
        d.update(notice="pending", notice_attempts=0)  # a pre-notice-state hold still owes its notice
    return d


def _hold_owner_dm_upgrade(room: str, replacement: str, noticed: "set | None" = None) -> None:
    """Record the hold (later passes skip the room), then try the owner notice if still owed."""
    d = _read_upgrade_hold()
    if (d.get("room"), d.get("replacement")) != (room, replacement):
        d = {"room": room, "replacement": replacement, "at": time.time(),
             "notice": "pending", "notice_attempts": 0}
        try:
            _atomic_private_json(_upgrade_hold_file(), d)
        except OSError as e:
            _log(f"could not record owner-DM upgrade hold ({diagnostics.describe(e)})")
        _log(f"owner DM {room} was upgraded to {replacement or '(unknown)'}, which this agent "
             "has not joined — holding owner-DM nudges until the owner DM is repointed")
    _notify_owner_dm_upgrade(d, noticed)


def _notify_owner_dm_upgrade(d: dict, noticed: "set | None" = None) -> None:
    """Deliver a pending owner notice; failures retry on later passes up to MAX_TRANSIENT_ATTEMPTS."""
    room, replacement = str(d.get("room") or ""), str(d.get("replacement") or "")
    if d.get("notice") != "pending" or (room, replacement) in _UPGRADE_NOTICES_SENT:
        return
    if noticed is not None:
        if (room, replacement) in noticed:
            return  # one attempt per (room, replacement) per drain pass, however many files it holds
        noticed.add((room, replacement))
    tried = int(d.get("notice_attempts") or 0) + 1
    d["notice_attempts"] = tried
    try:
        if OWNER_DM_UPGRADED_NOTIFY is not None:
            OWNER_DM_UPGRADED_NOTIFY(room, replacement)
        # "delivered" means the ask-owner hook was spawned, not that the owner received the question.
        d["notice"] = "delivered"
        _UPGRADE_NOTICES_SENT.add((room, replacement))
    except Exception as exc:  # noqa: BLE001
        if tried >= MAX_TRANSIENT_ATTEMPTS:
            d["notice"] = "gave_up"
            _log(f"owner-DM upgrade notify GAVE UP after {tried} attempt(s) ({diagnostics.describe(exc)}) — the owner was "
                 f"NOT told that {room} was upgraded to {replacement or '(unknown)'}")
        else:
            _log(f"owner-DM upgrade notify failed ({diagnostics.describe(exc)}) — will retry ({tried}/{MAX_TRANSIENT_ATTEMPTS})")
    try:
        _atomic_private_json(_upgrade_hold_file(), d)
    except OSError as e:
        _log(f"could not record owner-DM upgrade notice state ({diagnostics.describe(e)})")


def _post_proactive() -> None:
    """Deliver `results/proactive-*.txt` to PROACTIVE_ROOM as room messages.

    Claim-by-rename (`.txt` → `.sending`) so a concurrent drain (or a racing
    legacy bridge on a multi-channel host) can't double-deliver; a delivered
    file archives beside task results; a failed POST renames the claim back
    to `.txt` for retry on the next loop pass. Auth errors propagate to the
    caller (the poll loop owns auth handling); everything else is per-file
    fail-open — one malformed nudge never blocks the rest. A file naming its own
    Matrix room is delivered whether or not PROACTIVE_ROOM is set; only a file
    with no target needs it. A host-injected PROACTIVE_CLAIM_GATE may defer a file
    that belongs to another bridge (cross-bridge routing stays host policy); a
    PROACTIVE_ROOM_GATE re-judges the room the CLAIMED body names, since the
    peek may have read a body still being written."""
    noticed: "set[tuple[str, str]]" = set()
    _lane_identity()  # published each pass, before any file needs it
    _reap_hidden_delivered()
    for f in sorted(RESULTS_DIR.glob("proactive-*.txt")):
        if _outbound_spent():
            break                       # a one-pass bridge's budget is spent: the rest waits, unclaimed
        home = _home_of_unsent(f.name)  # asked before anything of the file is read or claimed
        if home is not False:
            aside = f.with_suffix(f".sending.{os.getpid()}.{time.time_ns()}")
            with contextlib.suppress(OSError):      # another process took it: it is theirs
                if home is not None:
                    f.rename(aside)
                    _retire_proactive(aside, f, home)
                    _no_longer_unreadable(f.name)
            continue
        # PEEK before claiming: a file explicitly routed to a non-Matrix
        # destination ([channel: <discord/slack id>]) belongs to that bridge —
        try:
            route, peek_room, _ = _proactive_route(f.read_text(encoding="utf-8"))
        except OSError:
            continue  # racing consumer already claimed it
        if route == "foreign":
            continue
        if f.name in _HOLD_BACKOFF:
            refresh_routing()  # reads only when a refresh is due; a changed reading makes the item due
        if _hold_not_due(f.name):
            continue  # found held a moment ago: not claimed, and no read is made for it yet
        if route == "send" and peek_room is not None and GATEWAY_INSTANCE and not _own_homeserver():
            _log_backoff(("proactive-lane-unknown", f.name),
                         f"proactive {f.name} held: lane {GATEWAY_INSTANCE}'s own identity is unknown, so it "
                         "cannot tell which rooms it serves (no lane record, relay whoami gave none)")
            continue
        if route == "send" and peek_room is not None and not _room_is_deliverable_here(peek_room):
            where = (f"on {peek_room.split(':', 1)[1]}, this lane is {_own_homeserver() or '?'}"
                     if ":" in peek_room else "an id that names no server, which another connection serves")
            _log_backoff(("proactive-other-lane", f.name),
                         f"proactive {f.name} left for another lane: its room is {where}")
            continue  # another homeserver's lane owns it; a claim here can only park it
        # No target of its own AND no default: skip BEFORE claiming. Claiming it
        # would spin (claim -> no destination -> hand back) on every pass.
        if route == "send" and peek_room is None and not owner_directed_is_mine(f):
            continue  # a secondary owns no unaddressed nudge, only a file the host names as its own
        if route == "send" and peek_room is None and not proactive_room():
            _held(f"owner-directed {f.name}")
            continue
        if route == "send" and peek_room is None and _owner_dm_upgrade_held(proactive_room()):
            _notify_owner_dm_upgrade(_read_upgrade_hold(), noticed)
            continue  # each claim would only cost another room_upgraded 400
        if PROACTIVE_CLAIM_GATE is not None:
            try:
                if not PROACTIVE_CLAIM_GATE(f):
                    continue  # another bridge's file right now; retry next pass
            except Exception as exc:  # noqa: BLE001
                # A plain owner nudge still claims; a room-bound result waits for the gate.
                if _room_bound_result(f.name, peek_room):
                    _gate_failed(f.name, exc)
                    continue
        # pid-scoped claim: recovery can tell a live worker's in-flight claim
        # from a dead one's (review blocker: bare .sending was stealable).
        claim = f.with_suffix(f".sending.{os.getpid()}.{time.time_ns()}")  # unique: a retained claim is never replaced
        try:
            f.rename(claim)  # atomic claim; loser of a race just misses
        except OSError:
            continue
        # Re-read and re-route AFTER the claim, and act only on THIS result: the
        # peek may have seen a writer mid-write, so the read goes through the readiness gate.
        claimed_text = read_ready_result(claim)
        if claimed_text is None:
            # Unreadable, empty, or still growing: hand back, never post a prefix or strand the claim.
            if f.name not in _EMPTY_LOGGED:
                _EMPTY_LOGGED.add(f.name)
                _log(f"proactive {f.name} not ready (empty, unreadable or still "
                     f"being written) — handing back for a later pass")
            _hand_back(claim, f)
            continue
        route, room_override, routed_body = _proactive_route(claimed_text)
        if route == "foreign" or (
                route == "send" and room_override is not None
                and not _room_is_deliverable_here(room_override)) or (
                route == "send" and room_override is None
                and (not owner_directed_is_mine(f, claimed_text) or not proactive_room())):
            # Hand back rather than eat: a foreign target seen only post-claim, or one that vanished
            # and left an unaddressed body this instance may not own or cannot place.
            _hand_back(claim, f)
            continue
        if PROACTIVE_ROOM_GATE is not None and route == "send" and _room_bound_result(f.name, room_override):
            try:
                allowed = PROACTIVE_ROOM_GATE(f, room_override)
            except Exception as exc:  # noqa: BLE001
                _gate_failed(f.name, exc)
                allowed = False
            if not allowed:
                # Hand back under its own name: the claim gate holds it from here.
                _hand_back(claim, f)
                continue
            _GATE_FAILED_LOGGED.discard(f.name)
        if route == "send" and room_override and f.name.startswith(watched_tasks.OWNER_MENTION_PREFIX):
            # Its room was the owner DM when queued; send to the owner DM read now, or hold.
            room_override = resolve_destination(OWNER_PRIVATE)
            if not room_override:
                _held(f"owner-mention result {f.name}")
                _hand_back(claim, f)
                continue
        if route == "drop":
            # Skip marker ([no-send]/[REPLIED]/[deduped:]) — the protocol says
            # archive silently, deliver nothing. Nothing was delivered, so on
            _log(f"proactive {f.name} carries a skip marker — archiving, no send")
            _retire_proactive(claim, f, _archive_dir())
            continue
        attaches = _proactive_attachments(claimed_text)
        body = routed_body.strip() or ("(file attached)" if attaches else "")
        if not body:
            # An empty claim means the producer has not flushed the body yet.
            # NEVER move this inode: no observable signal proves the writer is
            if f.name not in _EMPTY_LOGGED:
                _EMPTY_LOGGED.add(f.name)
                _log(f"proactive {f.name} claimed empty — producer has not "
                     f"flushed yet; handing back (never dead-lettered, a late "
                     f"flush must still deliver)")
            _hand_back(claim, f)
            continue
        # Non-empty now — drop any prior empty observation so a file that merely
        # flushed late can log again if it is ever re-observed empty.
        _EMPTY_LOGGED.discard(f.name)
        if len(body.encode("utf-8")) > _PROACTIVE_MAX_BODY_B:
            # Every failure branch below re-queues unconditionally, so a body
            # that can NEVER be delivered would retry and log on every loop
            _log(f"proactive {f.name} body is "
                 f"{len(body.encode('utf-8'))}B (> {_PROACTIVE_MAX_BODY_B}B) "
                 "— dead-lettering, it can never be delivered")
            _retire_proactive(claim, f, UNDELIVERABLE_RESULTS_DIR)
            continue
        dest_room = resolve_destination(CURRENT_ROOM, room_id=room_override) if room_override else resolve_destination(OWNER_PRIVATE)
        tier = "owner"
        if room_override:
            body, withheld = _guard_proactive_for_room(f.name, claimed_text, body, dest_room)
            tier = "owner" if dest_room == resolve_destination(OWNER_PRIVATE) else "guest"
            if withheld and attaches:
                # A withheld body's files are the owner's output too: none reach that room.
                _log(f"[team-guard] proactive {f.name}: {len(attaches)} attachment(s) withheld from {dest_room}: "
                     + ", ".join(team_result_guard.attachment_notice_name(a, tier) for a in attaches))
                attaches = []
        thread_root = _proactive_thread_root(claimed_text, f.name)
        about = about_task(f.name)
        if about:
            thread_root = _task_thread_root(_about_task_headers(about), dest_room) or thread_root
        envelope = {"room_id": dest_room, "body": body,
                    **({"thread_root": thread_root} if thread_root else {}),
                    **({"task_id": about} if about else {}),
                    **({"attachments": attaches} if attaches else {})}
        if _outbound_spent():
            _hand_back(claim, f)            # the budget ran out while it was prepared: queued, unsent
            break
        if (dest_room and dest_room == _ROUTING["owner_dm"]) or is_owner_notice(f.name):
            bound = _owner_private_binding(f.name, dest_room)
            if bound is None and _notice_of_another(f.name):
                _log(f"proactive {f.name}: {NOT_THEIRS}; it goes nowhere")
                _retire_proactive(claim, f, _archive_dir())
                continue
            if bound is None:
                _hold_checked(f.name, True)
                _note_private_hold(f.name, "it cannot be bound to this connection's agent, owner and owner DM")
                _log_backoff(("owner-private-unbound", f.name),
                             f"proactive {f.name} held: it cannot be bound to this connection's agent, owner and "
                             "owner DM right now; nothing was queued or sent")
                _hand_back(claim, f)
                continue
            envelope[_OWNER_PRIVATE_KEY] = bound
        _send_proactive(claim, f, envelope, room_override is None, noticed, tier)


def _guard_proactive_for_room(name: str, text: str, body: str, room: str) -> "tuple[str, bool]":
    """(the body a redirected proactive may post in `room`, whether the guard withheld it). No room
    record states its audience tier, so every room but the owner DM guards as a non-owner one."""
    _, withheld = team_result_guard.guard_proactive_for_destination(
        text, room, resolve_destination(OWNER_PRIVATE), "guest", None, secret_filter=filter_chat_secrets)
    if withheld is None:
        return body, False
    _log(f"[team-guard] withheld proactive {name} for {room}: {withheld}")
    return team_result_guard.HELD_BACK_MESSAGE, True


def _send_proactive(claim: Path, f: Path, envelope: dict, owner_dm: bool, noticed: set,
                    tier: str = "owner") -> None:
    """Hand one claimed proactive file to the outbox, which owns the claim, the send and its
    outcome, then move the file as that outcome says. An uncertain send is parked, not resent:
    the server keeps a message's key in memory only, so a repeat may post twice. The owner is told once."""
    core = _delivery_core("proactive")
    item_id = _proactive_item_id(f.stem, envelope["body"], envelope.get("attachments") or ())
    first_bound = _payload_binding((read_item(core.backend.root, item_id) or {}).get("payload"))
    if first_bound is not None:
        # Whatever is resolved now, the item stays bound to the agent and owner it was first queued for.
        envelope = {**envelope, _OWNER_PRIVATE_KEY: first_bound}
    payload = json.dumps(envelope, sort_keys=True).encode("utf-8")
    seen = _PROACTIVE_SEND.__dict__.setdefault("seen", {})
    seen.clear()
    try:
        # A notice's words are made anew at each send, so they are never old.
        _PROACTIVE_SEND.written = None if is_owner_notice(f.name) else claim.stat().st_mtime
    except OSError:
        _PROACTIVE_SEND.written = None
    bound = envelope.get(_OWNER_PRIVATE_KEY)
    if bound and not is_owner_notice(f.name) and read_item(core.backend.root, item_id) is None:
        written = min(_PROACTIVE_SEND.written or 0.0, _named_time(f.name) or math.inf)
        verdict = _owner_verdict(bound["owner"], written)
        if verdict == "wait":
            _hand_back(claim, f)
            _hold_checked(f.name, True)  # not claimed again before its next check is due
            _log_backoff(("owner-wait", f.name), f"proactive {f.name} waits: the record of owners cannot yet say "
                         "since when this connection's owner has been the owner")
            return
        if verdict == "keep":
            names = (f"{f.stem}.{_BEFORE_OWNER}.{time.time_ns() + i}.txt" for i in range(64))
            try:
                undelivered_quarantine.place_as(claim, UNDELIVERABLE_RESULTS_DIR, names)
            except OSError as e:
                _hand_back(claim, f)
                _log_backoff(("owner-kept", f.name), f"proactive {f.name} waits: it could not be set aside "
                             f"({diagnostics.describe(e)})")
                return
            _log(f"proactive {f.name} kept in {UNDELIVERABLE_RESULTS_DIR.name}/, not sent: "
                 "it was written before this owner took over this connection")
            return
    # An owner notice names whom it is for itself, and nothing is ever said about it.
    first = not is_owner_notice(f.name) and read_item(core.backend.root, item_id) is None
    core.backend.publish(item_id, payload, **(
        {"made_for": dict(zip(("agent", "owner"), _verified_connection()))} if first else {}))
    if (read_item(core.backend.root, item_id) or {}).get("reason") == _ROOM_UPGRADED:
        # Refused for an upgraded room, so it never posted: resent to the room resolved now.
        requeue_item_with_epoch(core.backend.root, item_id, reset_attempts=True, operator=core.worker,
                                reason="the room is no longer held", payload=payload.decode("utf-8"))
    stored = read_item(core.backend.root, item_id) or {}
    stored_room = _payload_room(stored.get("payload"))
    if (stored.get("status") in ("READY", "QUEUED") and stored_room != envelope["room_id"]
            and not dispatch_unsettled(stored) and not released_by_operator(stored)):
        # Held, never re-routed; only a person's release of this stored room sends it there.
        if not core.backend.park_unclaimed(item_id, _DESTINATION_CHANGED, on_release=_log_dead_claim_released):
            again = read_item(core.backend.root, item_id) or {}
            if again.get("status") not in core.backend.TERMINAL and not dispatch_unsettled(again):
                _hand_back(claim, f)  # another drainer holds it: nothing is sent from here
                _log_backoff(("proactive-held-claimed", item_id),
                             f"proactive {f.name} not sent: its destination moved from {stored_room} to "
                             f"{envelope['room_id']} and another drainer holds it; handed back")
                return
        else:
            _log(f"proactive {f.name} HELD: it was queued for {stored_room} and its destination now "
                 f"resolves to {envelope['room_id']}; it is not re-routed")
    elif not owner_dm and is_bare_room(envelope["room_id"]) and _bare_room_expired(claim, stored) \
            and not core.backend.park_unclaimed(item_id, _TOO_OLD, on_release=_log_dead_claim_released):
        _hand_back(claim, f)  # a claim still holds it: a later pass sets it aside
        _log_backoff(("proactive-expired-claimed", item_id),
                     f"proactive {f.name} not sent: it is too old for a first send and its item is still claimed")
        return
    # The send and its dispatch-time recheck run under the send lock a producer takes to commit
    # an answer, so a message about a task is sent before its answer is queued or never.
    try:
        with _delivery_destination.send_lock(RESULTS_DIR, _delivery_destination.DRAIN_LOCK_WAIT_S):
            result = core.deliver_one(item_id, payload)
    except _delivery_destination.SendLockUnavailable as e:
        _hand_back(claim, f)
        _log(f"proactive {f.name} not sent: the send lock could not be taken ({diagnostics.describe(e)})")
        return
    item = read_item(core.backend.root, item_id) or {}
    status, room = item.get("status"), stored_room or envelope["room_id"]
    if status == "DELIVERED":
        _hold_checked(f.name, False)
        _clear_private_hold(f.name)
        dest_dir = _archive_dir()
        dest_dir.mkdir(parents=True, exist_ok=True)
        try:
            claim.rename(dest_dir / f"{f.stem}-{int(time.time())}.txt")
        except OSError as e:
            # Hidden, never live and never unlinked: no bridge globs it; a later pass archives it.
            _log(f"delivered proactive {f.name} could not be archived ({diagnostics.describe(e)}); kept hidden")
            try:
                claim.rename(f.with_name(f".{f.stem}{_DELIVERED_INFIX}{time.time_ns()}"))
            except OSError as e2:
                _log(f"delivered proactive {f.name} could not be hidden either ({diagnostics.describe(e2)}); "
                     f"it stays as {claim}; if a restart's orphan recovery returns it to its live "
                     f"name, its DELIVERED outbox item stops any resend")
        if result.status is DrainStatus.ATTEMPTED and result.detail != "settled by a recorded receipt":
            _ENGINE_COUNTS["core_confirmed"] += 1
            _log(f"delivered proactive {f.name} to {room} ({item.get('provider_ref')})")
            # Only after this pass's own send: a resend never repeats an upload.
            missing = _upload_proactive_attachments(f.name, room, envelope.get("attachments") or [], tier)
            _note_unsure_message(f.name, item_id, item, files=missing)
        else:
            _log(f"proactive {f.name} was already delivered to {room} "
                 f"({item.get('provider_ref') or 'receipt recorded'}) — archived, not sent again")
            if result.status is DrainStatus.ATTEMPTED:  # stopped after the text: its files may not have gone out
                _note_unsure_message(f.name, item_id, item, files=[
                    (team_result_guard.attachment_notice_name(fp, tier), False)
                    for fp in envelope.get("attachments") or []])
        return
    replacement = seen.get("room_upgraded")
    if replacement is not None and status != "PARKED":
        if not core.backend.park_unclaimed(item_id, _ROOM_UPGRADED, on_release=_log_dead_claim_released):
            _hand_back(claim, f)
            _log(f"proactive {f.name}: {room} was upgraded, but its item changed meanwhile "
                 f"({(read_item(core.backend.root, item_id) or {}).get('status')}); handed back, not held")
            return
        if owner_dm:
            _hand_back(claim, f)  # stays pending: the room moved, the DM's repointing sends it
            _hold_owner_dm_upgrade(room, replacement, noticed)
            return
        status, item = "PARKED", read_item(core.backend.root, item_id) or {}
    if status == "PARKED":
        reason = str(item.get("reason") or "")
        if reason.startswith(f"{WITHDRAWN}:"):
            # Nothing is owed: archived like a skip marker; the outbox item says it was not sent.
            _retire_proactive(claim, f, _archive_dir())
            _log(f"proactive {f.name} withdrawn before its send: {reason[len(WITHDRAWN) + 1:]} — not sent")
            return
        try:
            body_sha256 = hashlib.sha256(claim.read_bytes()).hexdigest()
        except OSError:
            body_sha256 = ""
        lost = reason in ("retry-window-exhausted", "permanent-refusal")
        if lost or reason == "outcome-unknown":
            _note_unsure_message(f.name, item_id, item, lost=lost)
        retired = _retire_proactive(claim, f, UNDELIVERABLE_RESULTS_DIR)
        # No digest, no command: an unfiltered restore can install another generation's body.
        # A refusal spent its whole budget: a requeue that keeps the count gets one try.
        how = (f"{_proactive_requeue_command(core.backend.root, item_id, body_sha256, reason == 'permanent-refusal' or bool(item.get('refusals')))}"
               if body_sha256
               else f"NO recovery command: its body could not be read to pin which parked copy "
                    f"is its own; requeue {item_id} by hand with --body-sha256 of that copy")
        where = (f"PARKED to {UNDELIVERABLE_RESULTS_DIR.name}/" if retired
                 else "PARKED, but its file could not be moved and stays pending")
        if reason == "outcome-unknown":
            _log(f"proactive {f.name} may have reached {room} but the send was not confirmed "
                 f"({result.detail or 'no outcome'}); {where}, not sent again. Check the room first; "
                 f"to send it again (it may post twice): {how}")
        elif reason == _TOO_OLD:
            _log(f"proactive {f.name} NOT sent to {room}: it was written over "
                 f"{BARE_ROOM_FIRST_SEND_MAX_AGE_S // 3600}h ago and never tried, too late for a first send to a "
                 f"room id with no server; {where}. To send it, run (moving or copying the file back does not): {how}")
        elif reason == _DESTINATION_CHANGED:
            _log(f"proactive {f.name} held for {room}, its stored room ({where}); not re-routed. "
                 f"To send it to {room}: {how}")
        else:
            _log(f"proactive {f.name} PARKED to {UNDELIVERABLE_RESULTS_DIR.name}/ ({reason}"
                 f"{': ' + result.detail if result.detail else ''}) — it will NOT be re-sent. "
                 f"To send it again: {how}")
        if reason == "retry-window-exhausted" and "auth" in seen:
            raise seen["auth"]                  # the last try's refused sign-in reaches the poll loop as each did
        return
    _hand_back(claim, f)  # still owed: the outbox's retry schedule decides when it is tried again
    if result.status is DrainStatus.ATTEMPTED:
        _log(f"proactive send for {f.name} was not delivered ({result.detail}) — will retry")
    elif result.status is DrainStatus.DEFERRED and seen.get("owner_private_hold"):
        _hold_checked(f.name, True)
        _note_private_hold(f.name, result.detail)
        _log_backoff(("proactive-deferred", f.name), f"proactive {f.name} deferred ({result.detail}) — not sent yet")
    elif result.status is DrainStatus.DEFERRED:
        _log_backoff(("proactive-deferred", f.name), f"proactive {f.name} deferred ({result.detail}) — not sent yet")
    if "auth" in seen:
        raise seen["auth"]


# Per thread, what the proactive sender saw that the drain acts on once the outbox has
# settled the send: an auth refusal to re-raise, and the room a 400 says replaced the target.
_PROACTIVE_SEND = threading.local()


def _post_proactive_message(room: str, body: str, dedupe_key: str, thread_root: "str | None" = None) -> dict:
    """The proactive lane's sender: one room message POST, read for the two refusals the drain
    handles itself. Both are definite non-deliveries, so neither is ever parked as uncertain."""
    try:
        body = _lost_notice_at_send(dedupe_key.rsplit("#", 1)[0].rsplit("~", 1)[0], body)
        note = late_reply_note(_PROACTIVE_SEND.__dict__.get("written"), time.time())
        # Sent under the send lock producers wait on, so the whole request is bounded.
        return _post_room_message(room, f"{note}\n\n{body}" if note else body, dedupe_key, thread_root,
                                  time.monotonic() + _delivery_destination.SEND_DEADLINE_S)
    except urllib.error.HTTPError as e:
        seen = _PROACTIVE_SEND.__dict__.setdefault("seen", {})
        if e.code in (401, 403):
            # A room's refusal, or a filter's, is the message's, never the bearer's.
            if _sign_in_refused(e) and not room_refused_sender(e):
                seen["auth"] = e
        elif e.code == 400:
            replacement = _room_upgraded_to(_http_error_body(e))
            if replacement is not None:
                seen["room_upgraded"] = replacement
                raise ProviderRefused(f"room {room} was upgraded") from e
        raise


def _load_inflight() -> set[str]:
    """Restore the in-flight set from disk (fail-open to empty).
    A failed restore also sets _INFLIGHT_DEGRADED: the empty set it returns then
    means "unknown", which is not what FileNotFoundError's empty set means."""
    global _INFLIGHT_DEGRADED
    try:
        data = json.loads(INFLIGHT_FILE.read_text())
        if isinstance(data, list):
            return {str(t) for t in data}
        _INFLIGHT_DEGRADED = True
        _log(f"inflight file is {type(data).__name__}, not a list — starting empty")
        return set()
    except FileNotFoundError:
        return set()
    except Exception as e:  # noqa: BLE001
        _INFLIGHT_DEGRADED = True
        _log(f"inflight file unreadable ({diagnostics.describe(e)}) — starting empty")
        return set()


def _save_inflight(inflight: set[str]) -> bool:
    """Durably persist the in-flight set; False when it did not commit, which
    withholds the ack that would have claimed it.
    The mutex covers snapshot+write: the poll loop and the outbound worker both
    save, and an unguarded interleave could persist a state missing the other
    thread's mutation (resurrecting a delivered id or dropping a fresh one)."""
    with _INFLIGHT_MUTEX:
        return _durable_write(INFLIGHT_FILE, json.dumps(sorted(inflight)))


# (tid, path) pairs of Signal tasks already uploaded this process: their route recognises a repeat.
_uploaded_attachments: set[tuple[str, str]] = set()

_WAITING, _ANSWER_CLOSED = "it waits for its next try", "answer-closed"
_BLOCKED_BY_FILTER = "it was blocked by a filter in front of s.space"


def _file_prefix(tid: str, digest: str = "") -> str:
    return f"file~{tid}~" + (f"{digest[:16]}~" if digest else "")


def _file_item(tid: str, digest: str, path: str, kept: "list[dict]", room: str = "") -> str:
    """One file of one answer, told apart by the answer's words, the path and what is in the file. While an answer
    is not finished, the first item made for that path is the one, whatever the file holds by now: one that may have
    arrived is never followed by another. `kept`: the items there are for the path."""
    prefix = _file_path_prefix(tid, digest, path)
    first = next((i for i in kept if not i.get("done_at")), None)
    if first is not None:
        return first["item_id"]
    _name, content, _reason = _read_attachment(path, room=room)
    return prefix + hashlib.sha256(content.encode("ascii", "replace")).hexdigest()[:16]


def _file_path_prefix(tid: str, digest: str, path: str) -> str:
    return _file_prefix(tid, digest) + hashlib.sha256(path.encode("utf-8", "surrogatepass")).hexdigest()[:16] + "~"


def _upload_result_file(tid: str, digest: str, room: str, path: str) -> "tuple[str, str]":
    """("ok"|"note"|"defer", reason) for one file of a result, an item of the outbox of its own: sent to the room at
    most once, tried again only when nothing was sent, and what became of it is there after a restart."""
    core = _delivery_core("file")
    kept = items_of(core.backend.root, _file_path_prefix(tid, digest, path))
    if any("item_id" not in i for i in kept):
        return "note", _MAYBE_SENT                      # a record that cannot be read may be of a file that left
    item_id, payload = _file_item(tid, digest, path, kept, room), json.dumps({"room_id": room, "path": path}).encode("utf-8")
    try:
        core.backend.publish(item_id, payload)
    except (OSError, ValueError) as e:
        # Without its record a file could go out twice, and waiting for the disk would hold the text for nothing.
        _log(f"attachment for {tid}: its upload could not be recorded ({diagnostics.describe(e)}) — not sent")
        return "note", "its upload could not be recorded first"
    try:
        core.deliver_one(item_id, payload)
        item = read_item(core.backend.root, item_id) or {}
    except (OSError, ValueError) as e:
        # Its mark is on disk: the next claim settles it as unclear, so this process must not keep the claim.
        _log(f"attachment for {tid}: what became of its upload could not be recorded ({diagnostics.describe(e)})")
        with contextlib.suppress(OSError, ValueError):
            core.backend.force_release(item_id)
        return "defer", _WAITING
    if item.get("status") == "DELIVERED":
        return "ok", ""
    if item.get("status") != "PARKED":
        return "defer", _WAITING
    reason = str(item.get("reason") or "")
    if reason.startswith("refused: "):
        return "note", reason[len("refused: "):]
    return "note", {"retry-window-exhausted": "it could not be sent in a day of trying",
                    _ANSWER_CLOSED: "the answer was closed before it was sent"}.get(reason, _MAYBE_SENT)


def _close_result_files(tid: str, finished: bool = False) -> None:
    """An answer is archived or set aside: a file that never left is not to go out without it. The files of an
    answer that is live under the same id by now stay open. `finished`: the answer is not coming back."""
    try:
        newer = read_ready_result_with_identity(RESULTS_DIR / f"{tid}.txt")
        if newer is None and os.path.lexists(RESULTS_DIR / f"{tid}.txt"):
            return                              # which answer that is cannot be told now, and nothing sends the files
        keep = _file_prefix(tid, _answer_digest(newer.body)) if newer is not None else None
        backend = _delivery_core("file").backend
        for item in items_of(backend.root, _file_prefix(tid)):
            item_id = str(item.get("item_id") or "")
            # `file~<id>~~<n>~...` is a file of a later run (local_task_protocol), an answer of its own.
            if (not item_id or item_id.startswith(_file_prefix(tid) + "~")
                    or keep is not None and item_id.startswith(keep)):
                continue
            if item.get("status") not in backend.TERMINAL:
                backend.park_unclaimed(item_id, _ANSWER_CLOSED)
            if finished:
                note_done(backend.root, item_id, time.time())
    except (OSError, ValueError) as e:
        _log(f"result {tid}: its open files could not be closed ({diagnostics.describe(e)}); nothing sends them")


def _answer_digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


# What the owner reads for a reason that is worded for the log.
_FILE_REASONS = {
    "path not allowlisted": team_result_guard.NOT_ALLOWED,
    "outside the task's media directory": team_result_guard.NOT_ALLOWED,
    "HTTP 413": "it is too big",
    "HTTP 429": "the server had too much to do",
    "content conflicts with the recorded upload": "another file was already sent in its place",
    "room is encrypted": "this chat is encrypted",
    "origin room unknown": "I don't know which chat it belongs to",
    "its upload could not be recorded first": "something went wrong on my computer",
    "task provenance unavailable": "something went wrong on my computer",
    OWNER_DM_ONLY: "I couldn't confirm this chat is private to you",
}


def _attachment_note(path: str, reason: str, owner_alone: bool = False, task_text: str = "") -> str:
    """The line a reply carries about a file that is not known to have arrived. The words, and who may read the file's
    name, are `team_result_guard`'s; the reason as it is goes to the log."""
    if reason == _MAYBE_SENT:
        return for_asker(team_result_guard.file_unsure_line(path, owner_alone), task_text)
    if reason.startswith("file exceeds"):
        why = "it is too big"
    elif reason.startswith("read failed") or "/" in reason or "\\" in reason:
        why = "it couldn't be read"
    elif reason.startswith("HTTP "):
        why = "the server refused it"
    else:
        why = reason
    return team_result_guard.file_left_out_line(path, _FILE_REASONS.get(reason, why), owner_alone)


def _holder_delivery_state(holder_id: str) -> str:
    """Gateway acceptance evidence comes from the outbox, never archive location."""
    if not _valid_local_tid(holder_id):
        return "failed"
    delivery = _delivery_tid(holder_id)
    if delivery is None:
        return "failed"
    record = read_item(_delivery_core().backend.root, _broker_tid(delivery))
    candidates = [local_task_protocol.find_result(RESULTS_DIR, holder_id)]
    candidates.extend(reversed(undelivered_quarantine.find_quarantined(RESULTS_DIR, holder_id)))
    body = None
    if record and record.get("payload"):
        try:
            stored = json.loads(record["payload"])
            folded = stored.get("consolidated_into")
            # A fold is stored with an empty body: read it as the marker it replaces.
            body = f"[deduped: {folded}]" if folded else stored.get("body")
        except (ValueError, TypeError, AttributeError):
            return "failed"
    if body is None:
        for path in candidates:
            if path is not None:
                body = read_ready_result(path)
                if body:
                    break
    return classify_holder_delivery(record, body,
                                    (RESULTS_DIR / f"{holder_id}.txt").exists())


def _reask_id(tid: str) -> str:
    """One re-ask per task: a pass that retries the decision reuses it."""
    return "task-" + hashlib.sha256(f"dedup-reask\0{tid}".encode()).hexdigest()[:18]


def _dedup_plan(tid: str, holder_id: str | None, inflight: "set[str] | None" = None):
    """Shared dedup recovery, bound to this adapter's directories.

    A requeue carries the delivery forward: the re-ask keeps the room, stays
    in flight, and aliases back to the id the broker is waiting on. Without
    that the re-ask is written and its answer is never looked for. With
    `inflight`, the re-ask is durably in flight before it is published.
    """
    room = _load_task_rooms().get(tid, "")
    known = _only_read(tid)
    if known is not False:              # only read: nobody waits for an answer, so none is asked for again
        return "honour" if known else "defer", None, room

    def _commit(new_id: str) -> bool:
        """Persist routing for the re-ask before it becomes visible."""
        delivery = _delivery_tid(tid)
        aliases = _load_dedup_aliases()
        if delivery is None or aliases is None:
            return False
        aliases[new_id] = delivery
        if not _save_dedup_aliases(aliases):
            return False
        with _TASK_ROOMS_MUTEX:
            rooms = _load_task_rooms()
            rooms[new_id] = room
            _save_task_rooms(rooms)
        if inflight is not None and new_id not in inflight:
            inflight.add(new_id)
            if not _save_inflight(inflight):
                inflight.discard(new_id)
                return False
        return True

    # One planner at a time: the published check and the link are not atomic
    # across a watcher that claims or archives the re-ask in between.
    try:
        with disposal.locked(RESULTS_DIR):
            action, payload = plan_dedup_recovery(
                RESULTS_DIR, TASKS_DIR, tid, holder_id, room,
                _reask_id(tid), commit_identity=_commit,
                channel_dir=CHANNEL_DIR, holder_delivery_state=_holder_delivery_state)
    except OSError as e:
        _log(f"dedup decision for {tid} deferred: {diagnostics.describe(e)}")
        return "defer", None, room
    return action, payload, room


def _lease_close_body(skip) -> str:
    """Canonical bytes for a lease close — the marker, never the sender's prose.

    The guard decides THAT a result is suppressed; what rides this wire is the
    transport's own choice, and nobody reads a suppressed body.
    """
    if skip.value == "deduped":
        extra = (skip.extra or "").strip()
        return (f"[deduped: {extra}]"
                if local_task_protocol.valid_archive_lookup_id(extra) else "[no-send]")
    return "[REPLIED]" if skip.value == "REPLIED" else "[no-send]"


_DELIVERY_CORE: "DeliveryCore | None" = None


_WITHHELD_OUTBOX: "DeliveryCore | None" = None


# Proactive messages: at most one send each, an uncertain one parked for the operator.
_PROACTIVE_CORE: "DeliveryCore | None" = None


# The results outbox again, under the relay rule: a relay ask's result.
_RELAY_CORE: "DeliveryCore | None" = None

# A relay ask's result is retried until the broker accepts it. `RetrySchedule` requires a
# finite window, so this one is a century, and a park the rule still meets is reopened.
_RELAY_RETRY = RetrySchedule(window_s=100 * 365 * 86400.0)
# Why a relay ask's parked result was requeued: by the drain, or at start after a downgrade.
_RELAY_REOPENED = "relay result: retried until the broker accepts it"
_RELAY_RECLAIMED = "relay result an older bridge parked: reclaimed at start"
# A relay result this long into its retry run without an accept is reported in the gateway
# status, and still retried.
RELAY_RESULTS_RETRYING_AFTER_S = 600


def _relay_results_retrying(now: float) -> "dict | None":
    """How many relay results the broker has not accepted `RELAY_RESULTS_RETRYING_AFTER_S` or
    more into their retry run, and the oldest one's age in seconds, both from the outbox
    record's `retry.started_at`, which a requeue or a reclaim at start resets. None when none
    has, and when it cannot be worked out (logged on a backoff), so the rest of the status is
    still written. Read from the kept marks and their records; an unreadable one is skipped.
    While the marks file cannot be read (`_load_ack_first` returns None and logs that on its
    own backoff) the field is left out too, so its absence does not prove nothing is retrying."""
    try:
        root = _delivery_core("relay").backend.root
        ages = []
        for broker_id in filter(_valid_tid, _load_ack_first() or {}):
            try:
                record = read_item(root, broker_id) or {}
            except (OSError, ValueError):
                continue
            retry = record.get("retry") if isinstance(record, dict) else None
            started = retry.get("started_at") if isinstance(retry, dict) else None
            if (isinstance(started, (int, float))
                    and record.get("status") not in ("DELIVERED", "PARKED")
                    and now - started >= RELAY_RESULTS_RETRYING_AFTER_S):
                ages.append(now - started)
        return {"count": len(ages), "oldest_age_s": int(max(ages))} if ages else None
    except Exception as e:  # noqa: BLE001 - this field never costs the rest of the status write
        _log_backoff(("relay-results-retrying",), f"relay_results_retrying not reported "
                     f"({diagnostics.describe(e)}); the rest of the gateway status is written")
        return None


def _failed_in_place_of(stored: str) -> "str | None":
    """The minimal `failed` result for the task whose stored payload the broker refused for
    good: the outbox stores it in place of that payload and retries it the same way, so the
    broker ends the ask and posts "couldn't finish". None, which ends the result, for a
    payload that names no task or is itself a `failed`."""
    try:
        doc = json.loads(stored)
    except (TypeError, ValueError):
        doc = None
    rid = doc.get("id") if isinstance(doc, dict) else None
    if not (isinstance(rid, str) and rid) or doc.get("status") == "failed":
        return None
    _log(f"result {rid}: the broker refused it for good — a `failed` result for the same task "
         "is sent in its place, retried until the broker accepts it")
    return json.dumps({"id": rid, "body": "", "status": "failed", **_result_contract(False)})


# What stands in an answer's place when a content filter in front of the gateway blocks its text.
BLOCKED_LINE = ("My answer was blocked by a filter in front of s.space, so I couldn't send it here. I kept it. "
                "Ask me again and I'll put it in other words.")
BLOCKED_TRIES = 3
BLOCKED_ANSWERS_KEPT = 200
_BLOCKED_MUTEX = threading.RLock()
# Result id -> the block that ended it, from the refusal to the note about it in the same call.
_BLOCKED_FOR_GOOD: "dict[str, str]" = {}


def _relay_answered_since(when: float) -> bool:
    """Whether the gateway answered this computer after `when`: a poll, or any request of a one-pass bridge."""
    if ONCE_BUDGET_S and time.time() - _stamp_age(_PASS_ANSWERED_STAMP) > when:
        return True
    try:
        answered = json.loads(GATEWAY_STATUS_FILE.read_text(encoding="utf-8")).get("last_ok_ts")
    except (OSError, ValueError, AttributeError):
        return False
    return _is_time(answered) and answered > when


def _answer_blocked(item_id: str, envelope: dict, e: urllib.error.HTTPError) -> bool:
    """Whether the text itself is what is blocked: BLOCKED_TRIES block pages, and an answer of the gateway since
    the first. With none the filter may block this whole computer, and waiting is right."""
    root = _delivery_core().backend.root
    tries, first = note_block(root, item_id, time.time())
    if (tries < BLOCKED_TRIES or "refused_payload" in (read_item(root, item_id) or {})
            or not str(envelope.get("body") or "").strip() or not _relay_answered_since(first)):
        return False
    with _BLOCKED_MUTEX:
        _BLOCKED_FOR_GOOD[str(envelope["id"])] = _cf_ray(e)
    return True


def _blocked_in_place_of(stored: str) -> "str | None":
    """The same result with BLOCKED_LINE for its text, when that text was given up as blocked: same task, room,
    thread and privacy, without the labels, which are the agent's words too. None for any other refusal."""
    try:
        doc = json.loads(stored)
    except (TypeError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("id") not in _BLOCKED_FOR_GOOD:
        return None
    to = team_result_guard.redirect_destination(str(doc.get("body") or ""))
    kept = {k: v for k, v in doc.items() if k not in result_labels.LIMITS}
    return json.dumps({**kept, "body": (f"[channel: {to}]\n" if to else "") + BLOCKED_LINE})


def _relay_in_place_of(stored: str) -> "str | None":
    return _blocked_in_place_of(stored) or _failed_in_place_of(stored)


def _load_blocked_answers() -> dict:
    try:
        doc = json.loads(BLOCKED_ANSWERS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in doc.items() if isinstance(v, dict) and _is_time(v.get("at"))} if isinstance(doc, dict) else {}


def _note_blocked_answer(tid: str, broker_tid: str, private: bool) -> None:
    """Keep, beside the kept answer, which block ended it, once its replacement is stored."""
    with _BLOCKED_MUTEX:
        ray = _BLOCKED_FOR_GOOD.pop(broker_tid, None)
        if ray is None:
            return
        noted = {**_load_blocked_answers(), tid: {"room": _load_task_rooms().get(tid, ""), "at": time.time(), "cf_ray": ray,
                                                   "private": private}}
        newest = sorted(noted.items(), key=lambda n: n[1]["at"])[-BLOCKED_ANSWERS_KEPT:]
        _durable_write(BLOCKED_ANSWERS_FILE, json.dumps(dict(newest)))
    _log(f"result {tid}: a filter in front of the gateway blocks its text (cf-ray {ray or 'not given'}) — one line "
         "saying so is sent in its place; the text is kept")


def _take_blocked_answer(room: str) -> str:
    """What the owner's next task in `room` tells the agent about its latest blocked answer there, once. One that
    was not for the room its question came from is only told in the owner's own DM."""
    with _BLOCKED_MUTEX:
        noted = _load_blocked_answers()
        own_dm = room == _ROUTING["owner_dm"]
        here = [t for t, n in noted.items() if room and not n.get("told")
                and (own_dm if n.get("private") is not False else n.get("room") == room)]
        if not here:
            return ""
        for t in here:
            noted[t]["told"] = True
        _durable_write(BLOCKED_ANSWERS_FILE, json.dumps(noted))
    tid = max(here, key=lambda t: noted[t]["at"])
    return (f"{tid} (your answer to it never arrived: a filter in front of the server blocked its text, and a line said "
            "so instead. Its text is in results/archive. Don't send the same text again: say it in other words)")


# When the reply of the outbox item being sent was written, by item id.
_WRITTEN_AT: "dict[str, float]" = {}


def _dated_when_late(item_id: str, envelope: dict) -> dict:
    """The result as it is sent now: a late reply's text starts with when it was written. A lease
    close, a fold and an empty body show no text, and a recovered reply says it is late already."""
    body = envelope.get("body")
    note = late_reply_note(_WRITTEN_AT.get(item_id), time.time())
    if (not note or not isinstance(body, str) or not body.strip()
            or envelope.get("no_send") or envelope.get("consolidated_into")):
        return envelope
    head = f"[channel: {team_result_guard.redirect_destination(body)}]\n"
    at = len(head) if body.startswith(head) else 0   # the broker reads a redirect at the very start
    if body.startswith(_RECOVERED_LABEL, at) or (not at and parse_markers(body).actions):
        return envelope                 # a marker the note would push off the first line stays there
    return {**envelope, "body": f"{body[:at]}{note}\n\n{body[at:]}"}


# The outbox of the files that go with results.
_FILE_CORE: "DeliveryCore | None" = None


def _delivery_core(lane: str = "result") -> DeliveryCore:
    """The one construction site of a delivery outbox: gateway results over idempotent
    result POSTs (`relay`: the same outbox under the relay rule), or an owner-released
    withheld result or a proactive message over an at-most-once room send."""
    global _DELIVERY_CORE, _WITHHELD_OUTBOX, _RELAY_CORE, _PROACTIVE_CORE, _FILE_CORE
    withheld, relay, proactive, file = (lane == name for name in ("withheld", "relay", "proactive", "file"))
    root = (RESULTS_DIR / f".outbox-withheld-review{_INST_SUFFIX}" if withheld
            else RESULTS_DIR / f"{RESULT_FILES_ROOT}{_INST_SUFFIX}" if file
            else _proactive_outbox_root() if proactive
            else gateway_instance.outbox_root(RESULTS_DIR, GATEWAY_INSTANCE))
    current = (_WITHHELD_OUTBOX if withheld else _RELAY_CORE if relay
               else _PROACTIVE_CORE if proactive else _FILE_CORE if file else _DELIVERY_CORE)
    if current is None or current.backend.root != root:
        # Late-bound senders, so token rotation and a test's _req double reach them mid-process.
        # A relay result's room send is the broker's, with its own dead letter: its accept is
        # final here, or a send the broker dead-letters would be retried with no ceiling.
        provider = (AG2SpaceRoomMessageProvider(lambda *a: _post_room_message(*a),
                                                lambda *a: _record_release_receipt(*a)) if withheld
                    else AG2SpaceRoomMessageProvider(lambda *a: _post_proactive_message(*a),
                                                     lambda *a: _record_proactive_receipt(*a),
                                                     lambda item_id: _repeats_dropped(item_id))
                    if proactive
                    else AG2SpaceRoomFileProvider(lambda *a: _upload_attachment(*a), _NOTHING_SENT, _MAYBE_SENT) if file
                    else AG2SpaceResultProvider(lambda *a, **k: _req(*a, **k), read_back=not relay,
                                                 empty_is_lost=_empty_is_lost,
                                                 blocked=lambda *a: _answer_blocked(*a),
                                                 **({} if relay else {"at_send": _dated_when_late})))
        current = DeliveryCore(
            DesignAClaimBackend(root, retry_schedule=_RELAY_RETRY if relay else REPLY_RETRY,
                                republish_delivered=False,
                                replace_refused=(_relay_in_place_of if relay else None if withheld or proactive or file
                                                 else _blocked_in_place_of), marks_refused=relay, dates_unclear=withheld or proactive),
            provider,
            policy=RetryPolicy(max_attempts=MAX_TRANSIENT_ATTEMPTS,
                               defer_idempotent_resend=not (withheld or proactive or file),
                               park_interrupted_send=withheld or proactive or file),
            worker=("withheld-review-publication" if withheld else "gateway-proactive-drain"
                    if proactive else "gateway-file-drain" if file else "gateway-result-drain"),
            revalidate=(lambda *a: _proactive_dispatch_veto(*a)) if proactive else None)
        if withheld:
            _WITHHELD_OUTBOX = current
        elif relay:
            _RELAY_CORE = current
        elif proactive:
            _PROACTIVE_CORE = current
        elif file:
            _FILE_CORE = current
        else:
            _DELIVERY_CORE = current
    return current


def _read_ready_generation(rfile) -> "tuple[str | None, ResultIdentity | None]":
    """The body the drain will send and the identity of the file it came from."""
    ready = read_ready_result_with_identity(rfile)
    return (ready.body, ready.identity) if ready else (None, None)


def _pinned_result(tid: str) -> "tuple[str | None, ResultIdentity | None]":
    """With lifecycle v2: the reply this delivery works on, pinned before any step of it (the lifecycle
    owner's `pin`): the one already pinned, else the ready file at its name. A retraction that withdraws
    a failure result retires its name, then its pin: the pin is made before or fails after."""
    if not os.path.lexists(disposal.pin_path(RESULTS_DIR, tid)):
        if _read_ready_generation(RESULTS_DIR / f"{tid}.txt")[0] is None:
            return None, None
        try:
            disposal.pin(RESULTS_DIR, tid)
        except FileNotFoundError:
            return None, None
        except OSError as e:
            _log_backoff((tid, "unpinned"), f"result {tid}: not pinned ({diagnostics.describe(e)}) — retried")
            return None, None
    return _read_ready_generation(disposal.pin_path(RESULTS_DIR, tid))


def _pin_and_claim(tid: str) -> "tuple[str | None, ResultIdentity | None]":
    """In the task's transition: pin the result and claim its delivery for the attempt the record
    holds now, so the bytes and the attempt are bound before any effect of the delivery."""
    with _ATTEMPTS.transition(_broker_tid(tid)) as t:
        raw, generation = _pinned_result(tid)
        if raw is not None and isinstance(t.rec, dict) and not t.rec.get("pending_serve"):
            t.claim("result", sole=True, file=list(generation) if generation else None,
                    data={"digest": task_attempts.digest(raw), "tid": tid})
        return raw, generation


def _pin_holds(tid: str, generation) -> bool:
    return _live_source(disposal.pin_path(RESULTS_DIR, tid), generation) is not None


def _recover_disposing_claims() -> None:
    """Every drain pass and sweep: the lifecycle owner recovers stranded
    claims. Recovery serves the operator; it never gates ordinary delivery."""
    try:
        disposal.recover_abandoned_claims(RESULTS_DIR, _log)
    except Exception as e:  # noqa: BLE001 - the adapter boundary fails open
        disposal.report_once(f"recovery:{RESULTS_DIR}", _log,
                             f"result disposal: recovery failed ({diagnostics.describe(e)}); delivery continues")


def _disposed_copy_exists(tid: str, generation) -> bool:
    """The lifecycle owner's verdict; a lock it cannot take is no verdict, and
    the loser then reports rather than staying quiet."""
    try:
        return disposal.disposed_copy_exists(RESULTS_DIR, tid, generation, _log)
    except OSError as e:
        _log(f"result {tid}: could not check for a disposed copy ({diagnostics.describe(e)})")
        return False


def _quarantine_undelivered(rfile, tid: str, why: str, outbox_item_id=None,
                            generation=None, requeueable: bool = True,
                            not_requeueable_because: str = "") -> None:
    """Move a result the outbox has finally refused into results/undelivered/,
    the same quarantine the proactive path uses. Without this the file is
    rescanned every pass and the refusal is invisible.

    The printed command must carry BOTH ids on a named instance: the record is
    keyed by the broker id and the body file by the local one, so neither alone
    recovers both halves.
    """
    try:
        if generation is None:
            disposal.quarantine_current(RESULTS_DIR, rfile, _log)
        else:
            disposal.quarantine_generation(RESULTS_DIR, rfile, generation, _log)
        _close_result_files(tid)
        if not requeueable:
            _log(f"result {tid}: {why} — quarantined to {UNDELIVERABLE_RESULTS_DIR.name}/; "
                 f"{not_requeueable_because}")
            return
        how = _outbox_cli_command(gateway_instance.outbox_root(RESULTS_DIR, GATEWAY_INSTANCE), "requeue",
                                  outbox_item_id or _broker_tid(_delivery_tid(tid) or tid), "--reset-attempts",
                                  "--body-id", tid, program="ag2-sparrow-outbox", results_dir=RESULTS_DIR)
        _log(f"result {tid}: {why} — quarantined to {UNDELIVERABLE_RESULTS_DIR.name}/ — `{how}` restores it")
    except disposal.KeptQuarantined:
        return                                          # the lifecycle owner named where it waits
    except disposal.GenerationReplaced:
        # The file this pass read is already disposed of, or a newer reply took
        # its name and stays live; either way nothing of this pass is lost.
        if _disposed_copy_exists(tid, generation):
            return
        _log(f"result {tid}: {why} but the reply this pass read was replaced by a "
             "newer one at its name, which stays live")
    except FileNotFoundError:
        # Two observers can reach a terminal item at once; the loser is quiet
        # only when the very file it read is already disposed of.
        if generation is not None and _disposed_copy_exists(tid, generation):
            return
        _log(f"result {tid}: {why} but the result file vanished before "
             "quarantine and no quarantined copy of the body this pass read was found")
    except OSError as e:
        _log(f"result {tid}: {why} but quarantine failed ({diagnostics.describe(e)}) — "
             "leaving it in place")


def _is_worker_id(value: str) -> bool:
    """The pool's instance-id grammar, restated here for the same reason the
    path conventions below are: this package cannot import the optional skill
    that owns it. `core` is not a worker and never satisfies this."""
    return len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def _assigned_worker(task_id: str) -> str:
    """Which pool worker this task was ASSIGNED to, read from the router's
    assignment record. Provenance is fixed before the task runs, so it does
    not depend on the worker finishing, on residue surviving, or on the
    producer remembering to stamp itself.

    Path convention (state/attribution/<task_id>) is owned by the pool's own
    recorder in an optional local skill this standalone PyPI package cannot
    import or name (docs/architecture-boundaries.md, "Optional adapter
    capabilities") — the same arrangement _worker_of() has with the done-flag
    writer. tests/gateway-result-worker-attribution.test.py builds its
    fixtures through that recorder's own path function, so a drift fails a
    test instead of silently losing attribution.

    FAILS CLOSED, for the reason _worker_of does: a wrong worker id labels a
    reply with another worker's identity. Anything unreadable, not a regular
    file, or outside the instance-id grammar yields "" rather than a guess.
    """
    if not task_id or "/" in task_id or task_id in (".", ".."):
        return ""
    path = _STATE / "attribution" / task_id
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return ""
    except OSError:
        return ""  # unreadable: no reading, not "never assigned"
    if not stat.S_ISREG(st.st_mode):
        return ""  # malformed record the recorder would itself refuse
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return value if _is_worker_id(value) else ""


# The core is a delivery recipient like any worker, but the router records
# attribution only for workers — so a core sentinel with no record is normal.
_CORE_RECIPIENT = "core"
_DELIVERY_SUFFIXES = (".txt", ".accepted", ".claimed")


def _delivery_recipient(task_id: str) -> tuple[str, bool]:
    """`(recipient, blind)` — which worker this task was DELIVERED to, read
    from the pool's delivery sentinel. Used ONLY to tell "this was a worker's
    task" from "this was the core's" when attribution is missing — never as an
    attribution source.

    Path convention (deliveries/<recipient>/<task_id>.{txt,accepted,claimed})
    is owned by the pool's own delivery writer, an optional local skill this
    standalone package cannot import or name; the test builds its fixtures
    through that writer so a drift fails there instead of silently reading
    nothing, and asserts this module's recipient/suffix constants still cover
    what that writer produces.

    The core NEVER counts as a claimant: the router writes a sentinel for every
    recipient but records attribution only for workers, so "core sentinel, no
    record" is the ordinary shape of a task the core answered itself, not an
    invariant violation.

    `blind` is the second outcome because a read failure and "never delivered"
    are different facts that both have no recipient, and the caller WITHHOLDS on
    one and sends on the other. Logging the difference was not enough: the send
    decision could not see a log. An ABSENT tree is not blind — a host with no
    pool has no deliveries dir, and that is knowledge, not failure.
    """
    if not task_id or "/" in task_id or task_id in (".", ".."):
        return "", False
    root = _STATE.parent / "deliveries"
    try:
        recipients = sorted(p.name for p in root.iterdir())
    except FileNotFoundError:
        return "", False
    except OSError as exc:
        _log(f"attribution: cannot read {root} ({type(exc).__name__}) - the "
             f"delivery discriminator is BLIND for {task_id}, which is not the "
             f"same as this task never having been delivered.")
        return "", True
    claimants = set()
    for name in recipients:
        if name == _CORE_RECIPIENT:
            continue
        for suffix in _DELIVERY_SUFFIXES:
            try:
                st = os.lstat(root / name / f"{task_id}{suffix}")
            except (FileNotFoundError, NotADirectoryError):
                # Reading through a stray file at the root raises
                # NotADirectoryError: a non-recipient, not a read failure.
                continue
            except OSError as exc:
                _log(f"attribution: cannot read delivery sentinel for "
                     f"{task_id} under {name} ({type(exc).__name__}) - the "
                     f"delivery discriminator is BLIND for this task, which is "
                     f"not the same as it never having been delivered.")
                return "", True
            if not stat.S_ISREG(st.st_mode):
                # Malformed, not unreadable: the writer would never make one,
                # so this is refusal to believe it, not absence of a reading.
                return "", False
            claimants.add(name)
            break
    if len(claimants) == 1:
        return claimants.pop(), False
    if claimants:
        # Sentinels under several recipients prove a worker owned this task
        # without saying which, which is the refusal condition, not its absence.
        _log(f"attribution: {task_id} has delivery sentinels under "
             f"{len(claimants)} recipients ({', '.join(sorted(claimants))}) - "
             f"ownership is AMBIGUOUS, so refusing rather than relaying a "
             f"worker's reply as the core's own.")
        return "", True
    return "", False


def _attribution(task_id: str) -> tuple[str, bool]:
    """`(worker, refused)` for one result: assignment truth first, completion
    residue only as the migration fallback.

    A task routed before assignment records existed has none, so residue still
    answers for it; once no such task is in flight the residue arm can go. A
    result with residue but no assignment record is precisely the anomaly the
    assignment store exists to surface — an author nobody recorded at routing
    time — so it is logged rather than passed over.

    `refused` is the second outcome, and it is why this returns a pair: a
    worker's result with no attribution and an ordinary core result BOTH have
    no worker id, so a bare "" cannot tell a caller to withhold one and send
    the other. Refused means the sentinel proves a worker owned the task while
    nothing recorded who — publishing it would relay a worker's reply as the
    core's own.
    """
    assigned = _assigned_worker(task_id)
    if assigned:
        return assigned, False
    residue = _worker_of(task_id)
    if residue:
        _log(f"attribution: {task_id} has no assignment record; using "
             f"completion residue ({residue}). Assignment-time recording "
             f"did not run for this task.")
        return residue, False
    # FAILS CLOSED, LOUDLY. A delivery sentinel proves this was a worker's task,
    # so silence here would relay it as if the core had produced it.
    delivered, blind = _delivery_recipient(task_id)
    if blind:
        # The evidence store is exactly what decides worker-vs-core here, so an
        # unreadable one is not a licence to assume core and send.
        _log(f"attribution: {task_id} cannot be classified - the delivery "
             f"evidence is unreadable, so whether a worker owned this task is "
             f"UNKNOWN. Withholding rather than assuming the core produced it.")
        return "", True
    if delivered:
        _log(f"attribution: {task_id} was DELIVERED to {delivered} but has no "
             f"assignment record and no completion residue - refusing to stamp "
             f"rather than attribute it to the core. The record is written under "
             f"the same lock as the sentinel, so this is an invariant violation.")
        return "", True
    return "", False


def _result_worker(task_id: str) -> str:
    """The worker id alone, for callers that only label and never withhold.
    A refusal reads as "" here, so anything deciding whether to SEND must use
    _attribution() instead."""
    return _attribution(task_id)[0]


def _worker_of(task_id: str) -> str:
    """Which pool worker finished this task, read from the per-worker
    completion record. `task_id` is the result stem, prefix included.

    SUPERSEDED as the primary signal by _assigned_worker(): this infers the
    author from completion residue after the fact, which is exactly the
    fragility assignment-time provenance removes. Kept as the transition
    fallback in _result_worker() for tasks routed before that record existed.

    The recipient grammar, the record layout, the stage order and the "is this
    a record?" predicate all come from pool_record, which the pool's own
    writer binds too — an optional local skill this standalone package can
    neither import nor name (docs/architecture-boundaries.md, "Optional
    adapter capabilities"). No second predicate lives here, so the reader
    cannot accept state the writer would refuse.

    FAILS CLOSED. A wrong worker id is worse than none — it labels a reply
    with another worker's identity — so anything unreadable, or any record the
    writer's own predicate would reject, yields "". Entries PROVEN not to be
    recipients are skipped instead: a stray file beside the recipient folders
    is not an unreadable claimant, and must not suppress valid attribution.
    `Path.glob` is deliberately not used: it reports an unreadable subtree as
    absent, which would let one unreadable claimant hand the answer to another.
    """
    root = pool_record.workers_root(_STATE)
    try:
        recipients = pool_record.iter_recipients(root)
    except FileNotFoundError:
        return ""
    except OSError:
        return ""  # unreadable root: no reading, not "nobody claimed it"
    claimants = set()
    for name in recipients:
        for stage in pool_record.STAGES:
            try:
                state = pool_record.read_record_state(
                    pool_record.record_path(root, name, task_id, stage))
            except OSError:
                return ""  # unreadable claim tree: abstain, never fall through
            if state is pool_record.RecordState.ABSENT:
                continue
            if state is not pool_record.RecordState.PRESENT:
                return ""  # malformed record the writer would itself refuse
            claimants.add(name)
            break
    return claimants.pop() if len(claimants) == 1 else ""


_RECOVERED_LABEL = "(recovered result — original delivery was lost)\n"


def _live_source(result_file, generation) -> "str | None":
    """The ready body of the generation this pass read, or None when the file
    no longer holds it: the digest an outbox record keeps is of this text."""
    if result_file is None:
        return None
    ready = read_ready_result_with_identity(result_file)
    if ready is None or (generation is not None and ready.identity != generation):
        return None
    return ready.body


def _delivered_wire_body(item_id: str) -> "str | None":
    """The reply body the delivered record says went out; None when unknown."""
    root = getattr(_delivery_core().backend, "root", None)
    record = read_item(root, item_id) if root is not None else None
    try:
        stored = json.loads((record or {}).get("payload") or "")
    except (TypeError, ValueError):
        return None
    body = stored.get("body") if isinstance(stored, dict) else None
    return body if isinstance(body, str) else None


REVIEW_UNSENT = "review it; it may already have been sent"


def _body_ref(text: "str | None") -> str:
    """A reference an operator can compare without the body in the log."""
    if text is None:
        return "unknown"
    return f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()[:12]} ({len(text)} chars)"


def _quarantine_unsent(result_file, tid: str, item_id: str, generation=None) -> None:
    """The outbox owner ruled this live reply never provably sent. It goes through
    the same owner-mention and result-guard policy as a delivery, never resent; the
    guarded body's markers decide what the operator is told. A failed move leaves
    it live and the next pass rules again."""
    why = "a different reply was published after this id was delivered"
    if result_file is None:
        _log(f"result {tid}: {why} — not retrying")
        return
    ready = read_ready_result_with_identity(result_file)
    if ready is None:
        _log(f"result {tid}: {why}; it is not readable now, left for the next pass")
        return
    if generation is not None and ready.identity != generation:
        # The ruling was about the reply the caller read; this is another one.
        _log(f"result {tid}: the reply changed after it was ruled on; left for the next pass")
        return
    # Every decision below is about this generation, and only it is moved.
    raw, generation = ready.body, ready.identity
    mention = _owner_mention_disposition(tid, raw)
    if mention is None:
        _log(f"result {tid}: {why}; its owner-mention routing is unavailable, left for the next pass")
        return
    if mention:
        # The owner-mention leg queues one DM per task; a later reply stays visible.
        _quarantine_undelivered(result_file, tid, why, outbox_item_id=item_id, generation=generation,
                                requeueable=False, not_requeueable_because=(
                                    f"{REVIEW_UNSENT}; it answers an owner-mention task, so it may "
                                    "only ever reach the owner's DM, never a room"))
        return
    body, withheld = _guarded_result_body(tid, raw, queued=True)
    if body is None:
        _log(f"result {tid}: {why}; the result guard is unavailable ({withheld}), left for the next pass")
        return
    parsed = parse_markers(body, skip_after_channel=DELIVERY_SKIP_AFTER_CHANNEL)
    actions = parsed.actions
    skip = next((a for a in actions if a.kind == "skip"), None)
    if skip is not None:
        done = disposal.retire_generation(RESULTS_DIR, result_file, generation, _log,
                                          _archive_dir(), _names(f"{tid}-{int(time.time())}-suppressed"))
        what = (f"withheld by the result guard ({withheld})" if withheld
                else f"suppressed ([{skip.value}])")
        if done.retired:
            _log(f"result {tid}: {why}; it is {what}, owes no room delivery, and is archived")
        elif done.outcome is not disposal.Retirement.REPLACEMENT_LIVE:
            _log(f"result {tid}: {why}; it is {what} but could not be archived "
                 f"({done.cause}); the next pass retries")
        return
    # Whether this reply already went out cannot be told from what is stored (delivery
    # transforms the wire body), so the operator is always told to review, never to send.
    markers = [f"[{a.kind}]" if a.kind == "dm-only" else
               f"[channel: {a.value}]" if a.kind == "redirect" else f"[file: {a.value}]"
               for a in actions if a.kind in ("dm-only", "redirect", "attach")]
    because = (REVIEW_UNSENT
               + (f"; marked {' '.join(markers)}" if markers else "")
               + (f"; the result guard withheld it ({withheld})" if withheld else "")
               + f"; delivered wire body {_body_ref(_delivered_wire_body(item_id))}"
               + f", this reply {_body_ref(ready.body)}")
    _quarantine_undelivered(result_file, tid, why, outbox_item_id=item_id, generation=generation,
                            requeueable=False, not_requeueable_because=because)


def _result_contract(dm_only: bool) -> dict:
    """The voice-outcome contract every result carries, with an explicit `dm_only`.

    The broker reads them only for a relay ask, and treats a relay ask's result
    without them as private: that is how an older bridge's answer, its `[dm-only]`
    line stripped, still reaches only the owner. A broker without the contract
    ignores both keys.
    """
    return {"capabilities": [VOICE_OUTCOME_CONTRACT], "dm_only": bool(dm_only)}


def _dm_only(parsed) -> bool:
    """Whether the body carries `[dm-only]` anywhere. A standalone marker line is
    stripped from the body sent, so this is how the broker learns the answer is private."""
    return any(a.kind == "dm-only" for a in parsed.actions)


def _retired(tid: str, broker_tid: str, claim=None, delivered: "bool | None" = None):
    """Retire the settled attempt (the one `claim` was made for). False keeps the result live (not
    archived, still in flight), so the next drain retries; "kept" when another attempt holds the
    task now: only this result's file is then retired."""
    if _ATTEMPTS is None:
        return True
    with _ATTEMPTS.transition(broker_tid) as t:
        done = t.finish(claim, delivered=delivered)
    if done is False:
        _log_backoff((tid, "retire"), f"result {tid}: settled, but its attempt could not be retired yet "
                     "— the result stays live and is retried")
    return done


class _Ruling:
    """What the result's transition decided: hold it, settle it unposted, or post it under `claim`."""

    def __init__(self, action: str, claim=None, doc=None, no_send=False, woken_item=None, why=""):
        self.action, self.claim, self.doc, self.no_send = action, claim, doc, no_send
        self.woken_item, self.why = woken_item, why


def _rule_result(tid: str, broker_tid: str, body: str, no_send: bool, pinned: bool, generation) -> _Ruling:
    """In the task's transition: the result's ruling, and for a post its claim, which binds the
    attempt it is made for and the pinned result it carries. Every state it reads is read here."""
    with _ATTEMPTS.transition(broker_tid) as t:
        rec = t.rec
        if rec is task_attempts.UNKNOWN:
            return _Ruling("hold", why="its attempt records cannot be read")
        if pinned and not _pin_holds(tid, generation):
            # Only a retraction ends a pin mid-pass: the reply it pinned is withdrawn.
            return _Ruling("hold", why="its pinned reply was withdrawn — not published")
        hold = t.result_hold()
        if hold:
            if isinstance(rec, dict) and rec.get("pending_serve"):
                # Nothing is sent while a held serve decides the generation: its claim is let go.
                for c in t.claims("result"):
                    if (c.get("data") or {}).get("tid") == tid:
                        t.release_claim(c)
            return _Ruling("hold", why=hold)
        stopped = t.stop_by_result(body, no_send)
        if stopped is False:
            return _Ruling("hold", why="the Stop it confirms could not be recorded")
        if stopped:
            _want_cancel_ack(t)
            return _Ruling("stopped")
        decision = t.result_decision(body, no_send, generation)
        if decision is not None and decision.action == task_attempts.agent_turn.DEFER:
            return _Ruling("hold", why=decision.reason)
        if decision is not None and decision.action == task_attempts.agent_turn.SETTLE:
            done = t.finish(None)
            return _Ruling("settled" if done else "hold", why=decision.reason if done else
                           "settled, but its attempt could not be retired yet")
        doc = {}
        if decision is not None:
            _log(f"result {tid}: {decision.reason} -> {decision.fields}")
            no_send = no_send or bool(decision.fields.get("no_send"))
            if decision.fields.get("status"):
                doc["status"] = decision.fields["status"]
        gen = rec.get("execution_generation") if isinstance(rec, dict) else None
        if type(gen) is int:
            doc.update(execution_generation=gen, worker_id=_ATTEMPTS.worker_id())
        # A woken run's result goes under its own item, kept with the run after its record is gone.
        woken_item = _run_item(tid)
        if woken_item == task_attempts.UNKNOWN:
            return _Ruling("hold", why="its run's records cannot be read")
        if not isinstance(rec, dict):
            return _Ruling("post", None, doc, no_send, woken_item)
        ident = list(generation) if generation else None
        if pinned and broker_tid == _broker_tid(tid) and not any(
                list(c.get("file") or []) == (ident or []) for c in t.claims("result")):
            # Claimed at its pin for an attempt the record has since moved on from: ruled again next pass.
            return _Ruling("hold", why="its attempt moved on after the result was pinned")
        claim = t.claim("result", sole=True, file=ident, data={"digest": task_attempts.digest(body), "tid": tid})
        if claim is None:
            return _Ruling("hold", why="its delivery could not be claimed on disk")
        return _Ruling("post", claim, doc, no_send, woken_item)


def _deliver_result_payload(tid: str, broker_tid: str, body: str,
                            no_send: bool = False, result_file=None,
                            generation=None, thread_ask: bool = False,
                            dm_only: bool = False, consolidated_into: str = ""):
    """One outbound result POST through the delivery core. True = the
    gateway confirmed (server lease closed; caller archives). False = not
    confirmed this pass; leave the result file for the next one. "kept" = delivered, but another
    attempt holds the task now: only this result's file is retired.
    `generation` is the file the caller read; disposal touches only that."""
    core = _delivery_core()
    # Decided before anything moves: a voice ask's result waits while its rule cannot be read.
    relay = _relay_result(tid, broker_tid)
    if relay is None:
        return False
    pinned = _ATTEMPTS is not None and result_file is not None
    ruling = (_rule_result(tid, broker_tid, body, no_send, pinned, generation) if _ATTEMPTS is not None
              else _Ruling("post", no_send=no_send))
    if ruling.action == "hold":
        _log_backoff((tid, "held"), f"result {tid}: held — {ruling.why}")
        return False
    if ruling.action == "settled":
        _log(f"result {tid}: settled without a post ({ruling.why})")
        return True
    if ruling.action == "stopped":
        _drive_cancel_acks(broker_tid)
        with _ATTEMPTS.transition(broker_tid) as t:
            if t.claims("cancel-ack"):
                _log_backoff((tid, "stop-ack"), f"result {tid}: held — the Stop it confirms awaits its cancel-ack")
                return False
        _log(f"result {tid}: settled without a post (the Stop is confirmed)")
        return _retired(tid, broker_tid)
    claim, no_send = ruling.claim, ruling.no_send
    # `no_send` is the broker's STRUCTURED suppression field: the lease must
    # close without a user-facing send. It rides the payload, not the body.
    doc = {"id": broker_tid, "body": body, **(ruling.doc or {})}
    if no_send:
        doc["no_send"] = True
    if consolidated_into:
        # An honoured fold of a relay ask: the broker records it as merged into
        # that task and posts nothing for it, so no marker and no `no_send` ride along.
        doc["consolidated_into"] = consolidated_into
    doc.update(_result_contract(dm_only))
    # Activity labels ride the doc that carries dm_only; a broker without them ignores the keys.
    doc.update(_guarded_result_labels(tid, generation))
    # Only a reply closes the task with this body; a no_send or a fold is grouped by nobody.
    parent = "" if no_send or consolidated_into else _result_parent(tid, generation)
    if thread_ask:
        # The broker roots it on this task's own ask; a broker without it ignores the key.
        doc[RESULT_THREAD_FIELD] = RESULT_THREAD_ASK
    # Structured attribution, not the "— core-N" prose in the body: the
    # signature is for humans and reformatting it must not change routing.
    worker, refused = _attribution(tid)
    if refused:
        # ENFORCED, not just logged: this is a worker's reply that nothing
        # recorded, so sending it would publish it as the core's own.
        why = ("attribution refused: delivered to a worker but no assignment "
               "record and no completion residue - withholding rather than "
               "publishing an unattributed result as the core's own")
        if result_file is not None:
            _quarantine_undelivered(result_file, tid, why, generation=generation)
        else:
            _log(f"result {tid}: {why} - not published, not delivered")
        return False
    if worker:
        doc["metadata"] = {"worker_id": worker}
        _log(f"result {tid}: attributed to worker {worker}")
    payload = json.dumps(doc).encode("utf-8")
    woken_item = ruling.woken_item
    # A fold posts nothing either, so it closes an already-accepted id the same way.
    item_id = _effective_item_id(core, woken_item or broker_tid, no_send or bool(consolidated_into))
    # The task's own result item only: a close of an id already accepted keeps today's policy.
    relay = relay and item_id == broker_tid
    parent = parent if item_id == broker_tid else ""
    if relay:
        core = _delivery_core("relay")
    live = _live_source(disposal.pin_path(RESULTS_DIR, tid) if pinned else result_file, generation)
    # With no result file there is nothing live to protect; the body sent is this call's.
    ruled = live if result_file is not None else body
    extra = ({"source_ready_sha256": source_digest(live)}
             if live is not None and getattr(core.backend, "records_source_digest", False) else {})
    if claim is not None and getattr(core.backend, "records_lifecycle", False):
        with _ATTEMPTS.transition(broker_tid) as t:
            noted = t.note_item(claim, item_id)
        if noted is None:
            _log_backoff((tid, "item-unrecorded"), f"result {tid}: its outbox item could not be recorded "
                         "on its claim — not published, retried next pass")
            return False
        claim = noted
        extra["lifecycle"] = _lifecycle_of(broker_tid, claim)
    if getattr(core.backend, "records_made_for", False) and read_item(core.backend.root, item_id) is None:
        extra["made_for"] = dict(zip(("agent", "owner"), _verified_connection()))
    if item_id != broker_tid and not woken_item:
        # A wake's item is its episode's own, so a delivered one is this result: re-offered, not re-sent.
        core.backend.publish(item_id, payload, republish_delivered=True, **extra)
    else:
        core.backend.publish(item_id, payload, **extra)
    if generation is not None:
        _WRITTEN_AT[item_id] = generation.mtime_ns / 1e9
    try:
        res = core.deliver_one(item_id, payload)
    finally:
        _WRITTEN_AT.pop(item_id, None)
        _note_blocked_answer(tid, broker_tid, dm_only or bool(team_result_guard.redirect_destination(body)))
    if res.status is DrainStatus.TERMINAL:
        record = read_item(core.backend.root, item_id) or {}
        if record.get("status") == "DELIVERED":
            if delivered_body_differs(core.backend.root, item_id, ruled):
                _quarantine_unsent(result_file, tid, item_id, generation)
                return False
            return _grouped(_committed(tid, broker_tid, claim, record), broker_tid, parent, record)
        if relay:
            _reopen_relay_result(core, item_id, tid, record, result_file, generation)
            return False
        # The outbox has decided this item; no pass will ever claim it again,
        # so retrying logs forever and hides the failure behind "will retry".
        _dispose_terminal(core, item_id, tid, record, result_file, generation)
        return False
    if res.status is DrainStatus.NOT_CLAIMED:
        # A dead prior incarnation's claim; reclaim-TTL recovers it, and
        # with an idempotent provider nothing parks on ambiguity.
        record = read_item(core.backend.root, item_id) or {}
        retry = record.get("retry", {})
        line = (f"result {tid}: pending retry or delivery claim "
                f"(attempts={core.backend.attempts(item_id)}, "
                f"next={retry.get('next_attempt_at')}, tried_s={round(retry.get('spent_s', 0))})")
        _log_backoff((item_id, "pending"), line)        # a day or more of waiting: not once a second
        return False
    if res.outcome is CoreDeliveryOutcome.CONFIRMED:
        root = getattr(core.backend, "root", None)
        if root is not None and delivered_body_differs(root, item_id, ruled):
            # The outbox sent its stored body, not this one.
            _quarantine_unsent(result_file, tid, item_id, generation)
            return False
        _ENGINE_COUNTS["core_confirmed"] += 1
        # Only the broker's own `delivered` read-back may be logged as delivered;
        # an accept alone is recorded, not posted.
        ref = getattr(res, "provider_ref", None)
        what = ("delivered" if ref == "delivered" else
                f"accepted by the broker, room delivery unconfirmed "
                f"({ref or 'accepted'}),")
        _log(f"result {tid} {what} via DeliveryCore "
             f"(provider={type(core.provider).__name__}, "
             f"backend={type(core.backend).__name__}, worker={core.worker})")
        record = read_item(root, item_id) if root is not None else None
        return _grouped(_committed(tid, broker_tid, claim, record), broker_tid, parent, record)
    record = read_item(core.backend.root, item_id) or {}
    if record.get("status") == "PARKED":
        if relay:
            _reopen_relay_result(core, item_id, tid, record, result_file, generation)
            return False
        # Parked by this very attempt: dispose now, or the next pass logs the
        # refusal a second time before the file leaves the drain's view.
        _dispose_terminal(core, item_id, tid, record, result_file, generation)
        return False
    retry = record.get("retry", {})
    line = (f"result POST not confirmed for {tid} "
            f"({res.outcome.value if res.outcome else '?'}: {res.detail}) — "
            f"status={record.get('status')}, reason={record.get('reason')}, "
            f"next={retry.get('next_attempt_at')}, tried_s={round(retry.get('spent_s', 0))}")
    if relay:
        _log_backoff((item_id, "unconfirmed"), line)
    else:
        _log(line)
    return False


def _grouped(committed, broker_tid: str, parent: str, record=None):
    """`committed`, after sending the parent of a result this attempt delivered as the answer; a
    delivery with no outbox record to show that sends none."""
    if parent and committed is True and _really_delivered(record):
        _group_under_parent(broker_tid, parent)
    return committed


def _lifecycle_of(broker_tid: str, claim) -> dict:
    """The attempt identity an outbox item is published under: its claim's operation id and token."""
    return {"op": claim["op"], "task": broker_tid, "run": claim.get("run"), "execution_generation": claim.get("execution_generation"),
            "wake_episode": claim.get("wake_episode"),
            "digest": (claim.get("data") or {}).get("digest")}


def _committed(tid: str, broker_tid: str, claim, record):
    """The delivery is confirmed: commit it to the attempt the claim was made for. An item published
    under another claim for another attempt was that attempt's answer: only this file is retired."""
    lc = record.get("lifecycle") if isinstance(record, dict) else None
    if claim is not None and isinstance(lc, dict) and lc.get("op") != claim["op"] \
            and any(lc.get(k) != claim.get(k) for k in ("run", "execution_generation", "wake_episode")):
        _log(f"result {tid}: its outbox item was delivered under {lc.get('op')} for another attempt — "
             "its claim is released; the task stays with the attempt that holds it")
        with _ATTEMPTS.transition(broker_tid) as t:
            t.release_claim(claim)
        return "kept"
    return _retired(tid, broker_tid, claim, delivered=_really_delivered(record))


_really_delivered = is_really_delivered


def _earlier_attempt(wire_tid: str, rec, earlier) -> "str | None":
    # `earlier`: the replaced run's entry, None when it replaced none, UNKNOWN when pruned or damaged.
    """What became of the attempt a newer generation's run replaced, from what this bridge recorded
    (`rec` and the replaced run's `earlier` entry, read together): its answer delivered, its result
    undelivered but its own room messages sent, or neither; None for a run that replaced nothing."""
    if earlier is None:
        return None
    if rec.get("earlier_delivered"):
        return "answered"
    if earlier is task_attempts.UNKNOWN:
        return "unknown"                        # aged out or damaged: never taken for known non-delivery
    if earlier.get("delivered") is True:
        return "answered"
    records = task_attempts.agent_turn.read_turn_records(_STATE, "", task_id=wire_tid)
    if not records.readable:
        return "unknown"
    return "posted_in_room" if records.sibling_sends else "not_delivered"


def _relay_result(tid: str, broker_id: str) -> "bool | None":
    """Whether a result posted under `broker_id` answers a task served with `ack_first`
    (its mark is kept), so its delivery has no ceiling. A re-ask answers under its
    original's id. None while the marks cannot be read and the task may be marked, which
    then waits. Only a voice ask (`ask-…`, the lane's `ask_sutando` id) can be: the
    session-end task (`voice-end-…`) and every other task go on under today's policy."""
    marks = _load_ack_first()
    if marks is None:
        if not (broker_id.startswith(_RELAY_ASK_PREFIX) and _task_source(tid) == _VOICE_ASK_SOURCE):
            return False
        _log_backoff((tid, "deferred"), f"delivery deferred for {tid} — ack_first marks unreadable")
        return None
    return broker_id in marks


def _reopen_relay_result(core, item_id: str, tid: str, record: dict, result_file=None,
                         generation=None) -> None:
    """A park the relay rule could not prevent (the 10-minute window an older bridge started
    before the Mac updated, or a refusal it recorded) is requeued under the rule; a refused
    payload, sent again, is refused again and swapped for `failed` then. The rule's own end,
    the broker refusing the `failed` too, is never reopened: see `_end_relay_result`."""
    if record.get("status") != "PARKED":
        return
    if is_refused_for_good(record.get("reason")):
        _end_relay_result(core, item_id, tid, record, result_file, generation)
        return
    outcome, _ = requeue_item_with_epoch(core.backend.root, item_id, reset_attempts=True,
                                         operator=core.worker, reason=_RELAY_REOPENED)
    _log(f"result {tid}: a relay ask's result was parked ({record.get('reason')}); "
         f"it is retried until the broker accepts it ({outcome.value})")


def _end_relay_result(core, item_id: str, tid: str, record: dict, result_file, generation) -> None:
    """The broker refused the answer and the `failed` in its place for good: no retry can
    change that. The result is quarantined as any park is; the drain then settles the task and
    its in-flight id, and retires the mark last (`_settle_delivered`), so a crash between the
    steps leaves the mark for start-up to finish the end by (`_finish_relay_end`)."""
    _dispose_terminal(core, item_id, tid, record, result_file, generation)
    _log(f"ERROR result {tid}: the broker refused the answer and the `failed` sent in its place "
         f"for good ({record.get('reason')}); it is quarantined and not retried")


def _settle_delivered(tid: str, item_id: str, rfile, inflight: "set[str] | None" = None) -> bool:
    """A delivered id whose remaining reply the owner kept for a person or
    archived has nothing left to deliver: its task is settled. So is a relay
    result the broker refused for good, whose result is quarantined."""
    root = getattr(_delivery_core().backend, "root", None)
    if root is None or _on_disk(rfile) is not False:
        return False                            # something is, or may be, live at the name: keep looking
    record = _outbox_record(root, item_id)
    if record == task_attempts.UNKNOWN:
        return False
    record = record or {}
    if not _delivered_for_current_attempt(record):
        return False
    if record.get("status") == "DELIVERED":
        return _settle_task(tid, inflight)
    if record.get("status") != "PARKED" or not is_refused_for_good(record.get("reason")):
        return False
    # A relay result's end: its task and in-flight id retired on disk, the mark last.
    settled = _settle_task(tid, inflight)
    if settled and (inflight is None or _save_inflight(inflight)):
        _log_relay_end(tid, _forget_ack_first(item_id), item_id)
    return settled


def _delivered_for_current_attempt(record: dict) -> bool:
    """Whether an item delivered under a claim belongs to the attempt its task's record holds (or the
    record is gone): one delivered for an attempt since moved on settles nothing of the newer one."""
    lc = record.get("lifecycle")
    if _ATTEMPTS is None or not isinstance(lc, dict):
        return True
    rec = _ATTEMPTS.entry(str(lc.get("task") or ""))
    if rec is task_attempts.UNKNOWN:
        return False
    return not isinstance(rec, dict) or all(rec.get(k) == lc.get(k) for k in
                                            ("run", "execution_generation", "wake_episode"))


def _forget_relay_counts(*ids: str) -> None:
    """A relay result retired: its waiting lines' counts go, by broker and local id."""
    for first in ids:
        _log_backoff_forget(first)


def _log_relay_end(tid: str, mark_retired: bool, *ids: str) -> None:
    """Say how the end of a relay result refused for good closed, once its steps ran; a
    complete end drops the backoff counts of `tid` and `ids`, as a delivery does."""
    if mark_retired:
        _forget_relay_counts(tid, *ids)
        _log(f"result {tid}: its relay result's end is complete; its task is settled and its relay mark retired")
    else:
        _log(f"result {tid}: its task is settled, but its relay mark could not be retired; "
             "the next start finishes the end")


def _effective_item_id(core, broker_tid: str, no_send: bool) -> str:
    """The item a result goes under; the outbox is read only for a suppressed close."""
    return effective_item_id(core.backend.root, broker_tid, True) if no_send else broker_tid


def _dispose_terminal(core, item_id: str, tid: str, record: dict, result_file,
                      generation=None) -> None:
    why = (f"outbox item is terminal: {record.get('reason')} after "
           f"{core.backend.attempts(item_id)} attempt(s)")
    if record.get("reason") in ("retry-window-exhausted", "permanent-refusal"):
        _note_lost_reply(tid, record, generation)
    if result_file is not None:
        _quarantine_undelivered(result_file, tid, why, outbox_item_id=item_id,
                                generation=generation)
    else:
        _log(f"result {tid}: {why} — not retrying")


LOST_REPLIES_KEPT = 200
# Entries the list could not take: kept here, and in a file beside the list, until it can.
_LOST_UNSAVED: "dict[str, dict]" = {}
_LOST_UNSAVED_READ = False
_LOST_REPLIES_MUTEX = threading.RLock()         # each room's delivery thread may give a reply up
# An entry's `state`: absent while the owner is owed a notice. An unknown or refused one is never sent again.
_NOTICE_QUEUED, _NOTICE_TOLD, _NOTICE_UNKNOWN, _NOTICE_REFUSED = "queued", "told", "unknown", "refused"
# The entry that stands for a list that was damaged: no task id starts with it.
_DAMAGED = "#damaged"


def _read_record(path: Path, sound: "Callable[[dict], bool]", mark: "Callable[[], dict]") -> "dict | None":
    """id -> entry; {} when there is no file, None when it cannot be read now. A damaged file is never
    read as an empty one: it is kept as `<name>.damaged-<time>`, and `mark()` takes its place."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as e:
        _log_backoff((path.name,), f"{path.name} not read ({diagnostics.describe(e)})")
        return None
    with contextlib.suppress(ValueError):
        doc = json.loads(raw)
        if isinstance(doc, dict) and all(isinstance(v, dict) and sound(v) for v in doc.values()):
            return doc
    aside, doc = path.with_name(f"{path.name}.damaged-{time.time_ns()}"), {_DAMAGED: mark()}
    # Both writes are whole or not at all, the copy first.
    if not (_durable_write(aside, raw.decode("utf-8", "backslashreplace")) and _durable_write(path, json.dumps(doc))):
        _log_backoff((path.name,), f"{path.name} is damaged and could not be set aside")
        return None
    _log(f"{path.name} was damaged; kept as {aside.name}")
    return doc


def _is_time(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _verified_connection() -> "tuple[str, str]":
    """(agent, owner) as last verified, also while the server is away; "" for what is not known."""
    _load_routing()
    return _reenroll_identity() or "", _ROUTING.get("checked_owner") or ""


def _load_lost_replies() -> "dict[str, dict] | None":
    def mark() -> dict:
        agent, owner = _verified_connection()
        return {"gave_up_at": time.time(), "agent": agent, "owner": owner, "list_damaged": True}
    with _LOST_REPLIES_MUTEX:
        return _read_record(LOST_REPLIES_FILE, lambda e: _is_time(e.get("gave_up_at")), mark)


def _change_lost_replies(entries: "dict[str, dict]") -> bool:
    """The file's one writer: `entries` added or replaced. At most LOST_REPLIES_KEPT keep their details;
    past that a settled entry goes, and one the owner is still owed stays as a bare mark."""
    with _LOST_REPLIES_MUTEX:
        lost = _load_lost_replies()
        if lost is None:
            return False
        newest = sorted({**lost, **entries}.items(), key=lambda e: e[1]["gave_up_at"], reverse=True)
        settled = (_NOTICE_TOLD, _NOTICE_UNKNOWN, _NOTICE_REFUSED)
        owed = [(k, v if n < LOST_REPLIES_KEPT else {f: v[f] for f in v if f not in ("room", "room_id", "event_id")})
                for n, (k, v) in enumerate((k, v) for k, v in newest if v.get("state") not in settled)]
        done = [(k, v) for k, v in newest if v.get("state") in settled][:max(0, LOST_REPLIES_KEPT - len(owed))]
        return _durable_write(LOST_REPLIES_FILE, json.dumps(dict(owed + done)))


def _unsaved_lost_file() -> Path:
    return LOST_REPLIES_FILE.with_name(f"{LOST_REPLIES_FILE.name}.unsaved")


def _save_unsaved_lost() -> None:
    """Put what the list could not take into it, now that it may; a restart finds it in the file beside the list."""
    global _LOST_UNSAVED_READ
    with _LOST_REPLIES_MUTEX:
        if not _LOST_UNSAVED_READ:
            with contextlib.suppress(OSError, ValueError, AttributeError):
                kept = json.loads(_unsaved_lost_file().read_text(encoding="utf-8"))
                for tid, entry in kept.items():
                    if isinstance(entry, dict) and _is_time(entry.get("gave_up_at")):
                        _LOST_UNSAVED.setdefault(tid, entry)
            _LOST_UNSAVED_READ = True
        if _LOST_UNSAVED and _change_lost_replies(_LOST_UNSAVED):
            _LOST_UNSAVED.clear()
            _durable_write(_unsaved_lost_file(), "{}")      # left behind, it only puts the same entries in again


def _keep_lost(key: str, entry: dict, what: str) -> None:
    """Into the list, or, while it cannot take the entry, into the file beside it: the caller never waits for it."""
    if _change_lost_replies({key: entry}):
        return
    with _LOST_REPLIES_MUTEX:
        _save_unsaved_lost()                            # reads what an earlier process left, before it is written over
        _LOST_UNSAVED[key] = entry
        kept = _durable_write(_unsaved_lost_file(), json.dumps(_LOST_UNSAVED))
    _log(f"{what}, and the list of lost replies could not take it; the owner is told once it "
         f"can{'' if kept else ', unless the bridge restarts first'}")


def _kept_lost(key: str, run) -> bool:
    """Whether this retry run is noted already, in the list or beside it."""
    entry = (_load_lost_replies() or {}).get(key) or _LOST_UNSAVED.get(key)
    return entry is not None and entry.get("run") == run


def _note_lost_reply(tid: str, record: dict, generation) -> None:
    """Keep what the owner is told about a reply given up on: which message it was for (its room and event id,
    never its words), when it was written, and the agent and owner it was for when it first entered delivery.
    A lease close or a fold had nothing to show, so nothing was lost."""
    try:
        doc = json.loads(record.get("payload") or "")
    except (TypeError, ValueError):
        doc = {}
    if not isinstance(doc, dict) or doc.get("no_send") or doc.get("consolidated_into"):
        return
    # A result whose file cannot be moved comes here every pass: one retry run is told once.
    run = (record.get("retry") or {}).get("started_at")
    if _kept_lost(tid, run):
        return
    made_for = record.get("made_for") if isinstance(record.get("made_for"), dict) else {}
    agent, owner = (str(made_for.get(k) or "") for k in ("agent", "owner"))
    room = room_id = event_id = ""
    tfile = find_task_file(TASKS_DIR, tid) or find_archived_task(TASKS_DIR, tid)
    if tfile is not None and agent and owner:       # nobody it is known to be for: kept without its words
        try:
            task = local_task_protocol.parse_task_headers_trusted(
                tfile.read_text(encoding="utf-8", errors="replace"))
            room, room_id, event_id = (str(task.headers.get(k) or "")
                                       for k in ("room_name", "channel_id", "source_message_id"))
        except OSError:
            pass
    entry = {"room": _short(room), "room_id": room_id, "event_id": event_id, "gave_up_at": time.time(), "run": run,
             "agent": agent, "owner": owner, "written": generation.mtime_ns / 1e9 if generation is not None else None}
    _keep_lost(tid, entry, f"result {tid}: given up on")
    if not (agent and owner):
        _log(f"result {tid}: given up on, and whose it was is not known; the notice is held")


def _note_unsure_message(name: str, item_id: str, item: dict, *, lost: bool = False, files=()) -> None:
    """Keep what the owner is told about a message of the agent's own: that it may not have arrived, that it
    surely did not (`lost`), or how many of `files` ((name, surely) each) are missing below it; its room, never
    its words. Nothing is ever said about a notice."""
    if is_owner_notice(name) or (not files and item.get("status") == "DELIVERED"):
        return
    # A resend may be set aside again without a retry run of its own.
    key, run = item_id.replace("~", "-"), [(item.get("retry") or {}).get("started_at"), item.get("resend_epoch")]
    if _kept_lost(key, run):
        return
    made_for = item.get("made_for") if isinstance(item.get("made_for"), dict) else {}
    agent, owner = (str(made_for.get(k) or "") for k in ("agent", "owner"))
    room_id = ""
    if agent and owner:                                 # nobody it is known to be for: kept without its room
        with contextlib.suppress(TypeError, ValueError, AttributeError):
            room_id = str(json.loads(item.get("payload") or "").get("room_id") or "")
    _keep_lost(key, {
        "own": True, "files": len(files), "sure": lost or bool(files) and all(surely for _n, surely in files),
        "room_id": room_id, "event_id": str(item.get("provider_ref") or "") if files and room_id else "",
        "gave_up_at": time.time(), "run": run, "agent": agent, "owner": owner,
        "written": _PROACTIVE_SEND.__dict__.get("written")}, f"proactive {name}: may be missing")


# One notice names this many lost replies and counts the rest.
LOST_REPLIES_SHOWN = 5


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 80 else text[:79].rstrip() + "…"


def _lost_reply_line(entry: dict, now: float) -> str:
    if entry.get("list_damaged"):
        return "some earlier answers, whose list was damaged"
    if entry.get("review"):
        return f"a private review of a result I held back from a shared room (`{entry['review']}`)"
    if entry.get("release"):
        return f"the result you released from review `{entry['release']}`"
    room, written, files = str(entry.get("room") or ""), entry.get("written"), entry.get("files") or 0
    when = written_at(written, now) if isinstance(written, (int, float)) else ""
    return ((f"{files} files for " if files > 1 else "a file for " if files else "")
            + ("one of my messages" if entry.get("own") else "one of my answers") + (f" in {room}" if room else "")
            + (f", written {'on' if ' at ' in when else 'at'} {when}" if when else ""))


def _about_link(entry: dict, owner_dm: str = "") -> str:
    """A link to the message an entry is about, else to the room a message of the agent's own was for; the
    server decides who can open it."""
    room_id, event_id = str(entry.get("room_id") or ""), str(entry.get("event_id") or "")
    if room_id and re.fullmatch(r"\$[^\s/?#]+", event_id):
        return room_link(room_id, event_id)
    return room_link(room_id) if room_id and entry.get("own") and room_id != owner_dm else ""


def _owner_reads(owner: str, room_id: str, owner_dm: str, timeout: float) -> bool:
    """Whether `owner` is shown, now, to be in the room. Unknown is no."""
    return bool(room_id) and (room_id == owner_dm or timeout > 0 and owner in (_room_roster(room_id, timeout) or ()))


def _lost_notice_text(entries: "list[dict]", now: float, reads: "Callable[[str], bool]", owner_dm: str = "") -> str:
    """The notice, or its second telling, which says so."""
    told = _lost_notice_words(entries, now, reads, owner_dm)
    if any(e.get("again") for e in entries):
        return f"You may have read this already, I couldn't confirm that it arrived the first time:\n\n{told}"
    return told


def _lost_notice_words(entries: "list[dict]", now: float, reads: "Callable[[str], bool]", owner_dm: str) -> str:
    """What the owner reads: what surely did not arrive, then what may not have, in the words the other bridges use
    (src/unsent_message.py). It never quotes a question, a message or a file's name, and names nobody: being in a
    room does not prove that its older messages may be read. For a room the owner `reads` it gives the room's name
    and a link, else neither. A text is offered only for the owner's own DM."""
    if all(e.get("list_damaged") for e in entries):
        return "I couldn't get some answers through to the server, and my list of them was damaged."
    parts, left = [], LOST_REPLIES_SHOWN
    for unsure in (False, True):
        group = sorted((e for e in entries if bool(e.get("own") and not e.get("sure")) is unsure),
                       key=lambda e: not e.get("room_id"))
        if not group:
            continue
        shown = [e if e.get("room_id") and reads(str(e["room_id"])) else {**e, "room": "", "room_id": "", "event_id": ""}
                 for e in group[:max(1, left)]]
        left -= len(shown)
        more = len(group) - len(shown)
        offered = not more and all(e.get("review") or e.get("release") or owner_dm and e.get("room_id") == owner_dm for e in shown)
        lines = [(_lost_reply_line(e, now), _about_link(e, owner_dm)) for e in shown]
        if len(entries) == 1:
            (line, link), = lines
            files, comma = shown[0].get("files"), "," if ", written " in line else ""
            text = (f"I couldn't confirm that {line}{comma} arrived." if unsure else f"I couldn't send {line}." if files else
                    f"I couldn't get {line}{comma} through to the server, so it probably never arrived.")
            about = "this message" if shown[0].get("event_id") else "this room"
            tail = ("If you don't see it, ask me for it again." if unsure else "Ask me for it again if you want it."
                    if files else "I still have the text, so ask me if you want it.")
            return text + (f" It was for {about}: {link}" if link else "") + (f"\n\n{tail}" if offered else "")
        head = ("I couldn't confirm that these arrived:" if unsure else
                "I couldn't get these through to the server, so they probably never arrived:")
        tail = ("If you don't see one of them, ask me for it again." if unsure else
                "I still have the texts, so ask me if you want them.")
        parts.append(head + "\n\n" + "\n".join(f"- {line[0].upper()}{line[1:]}" + (f": {link}" if link else "")
                                                for line, link in lines)
                     + (f"\n- {more} more" if more else "") + (f"\n\n{tail}" if offered else ""))
    return "\n\n".join(parts)


def _lost_notice_at_send(stem: str, body: str) -> str:
    """The text of notice `stem` as it leaves: `body` names nothing; rooms and links are added here, each only
    when the room's members, read now, show the owner. Every read shares one bound: the send lock is held."""
    if not is_owner_notice(stem):
        return body
    entries = [e for e in (_load_lost_replies() or {}).values()
               if e.get("state") == _NOTICE_QUEUED and e.get("notice") == stem]
    end, rooms = time.monotonic() + OWNER_DM_SEND_CHECK_TIMEOUT_S, {}
    if not entries:
        return body
    owner, owner_dm = str(entries[0].get("owner") or ""), str(entries[0].get("dm") or "")

    def reads(room_id: str) -> bool:
        if room_id not in rooms:
            rooms[room_id] = _owner_reads(owner, room_id, owner_dm, end - time.monotonic())
        return rooms[room_id]
    return neutralize_markers(_lost_notice_text(entries, time.time(), reads, owner_dm))


def _notice_outcome(entry: dict) -> "str | None":
    """What became of the notice an entry was put in: _NOTICE_TOLD on the room's own message id only,
    None while it is under way, _NOTICE_REFUSED when it certainly never left, "" when it was never written, else
    _NOTICE_UNKNOWN."""
    stem = str(entry.get("notice") or "")
    if any(RESULTS_DIR.glob(f"{glob.escape(stem)}.*")):
        return None
    items = [r for r in list_items(_proactive_outbox_root())
             if str(r.get("item_id") or "").rsplit("~", 1)[0] == stem]
    sent = next((r for r in items if r.get("status") == "DELIVERED"), None)
    if sent is not None:
        ref = str(sent.get("provider_ref") or "")
        return (_NOTICE_TOLD if ref.startswith("$") and len(ref) > 1 and sent.get("destination") == entry.get("dm")
                else _NOTICE_UNKNOWN)
    if not items:
        return _NOTICE_UNKNOWN if entry.get("published") else ""
    reason = items[0].get("reason")
    refused = items[0].get("status") == "PARKED" and not dispatch_unsettled(items[0]) and (
        is_refused_for_good(reason) or reason in ("permanent-refusal", "retry-window-exhausted", _DESTINATION_CHANGED))
    if refused and reason == _DESTINATION_CHANGED and resolve_destination(OWNER_PRIVATE) not in (None, "", entry.get("dm")):
        return ""                               # never sent, and the owner's DM is another room now: written for that one
    return _NOTICE_REFUSED if refused else _NOTICE_UNKNOWN


def _settle_lost_notices(lost: "dict[str, dict]") -> bool:
    """Bring each queued entry to what its notice came to. False when that could not be saved."""
    outcomes, changed = {}, {}
    for tid, e in lost.items():
        if e.get("state") != _NOTICE_QUEUED:
            continue
        name = e.get("notice")
        if name not in outcomes:
            outcomes[name] = _notice_outcome(e)
        if outcomes[name] is None:
            continue
        rest = {k: v for k, v in e.items() if k not in ("state", "notice", "dm", "published")}
        if outcomes[name] == _NOTICE_TOLD:
            changed[tid] = {k: e[k] for k in ("gave_up_at", "run") if k in e} | {"state": _NOTICE_TOLD}
        elif outcomes[name] == _NOTICE_UNKNOWN and not e.get("again"):
            changed[tid] = rest | {"again": time.time()}    # once more, in words that say it may come twice
        else:
            changed[tid] = rest | ({"state": outcomes[name]} if outcomes[name] else {})
    for name, outcome in outcomes.items():
        if outcome == _NOTICE_UNKNOWN:
            _log(f"notice {name}: whether it reached the owner is not known; it is sent once more at most")
        elif outcome == _NOTICE_REFUSED:
            _log(f"notice {name}: it could not be sent; it is not written again. `outbox-parked` in the health check "
                 "lists the replies it was about")
    if changed and not _change_lost_replies(changed):
        return False
    lost.update(changed)
    return True


def _tell_lost_replies() -> None:
    """One message to the owner about the replies given up on, once the server has answered again: sent
    into the outage it would be lost as well. Only to the owner each was for, in a notice bound to that
    owner and their DM, which the send checks again; told only once the room confirmed it. The file
    names no room: rooms and links are added at the send, for an owner who is in that room then."""
    _save_unsaved_lost()
    if not LOST_REPLIES_FILE.exists():
        return
    lost = _load_lost_replies()
    if not lost or not _settle_lost_notices(lost):
        return
    now = time.time()
    # Without the agent and owner it was for, an entry is held; it costs no question to the server.
    owed = {tid: e for tid, e in lost.items() if not e.get("state") and (e.get("agent") and e.get("owner"))}
    again = {tid: e for tid, e in owed.items() if e.get("again")}
    owed = again or owed                        # the second telling goes alone, it says so
    if not owed or not _relay_answered_since(max(e.get("again") or e["gave_up_at"] for e in owed.values())):
        return
    known = _verified_connection()
    if all(known) and known not in {(e["agent"], e["owner"]) for e in owed.values()}:
        _log_backoff(("lost-replies-owner",), f"{len(owed)} notice(s) about lost replies held: "
                     "they were for another agent or owner than the one verified now")
        return
    room = resolve_destination(OWNER_PRIVATE)
    agent, owner = _verified_connection()
    if not (room and agent and owner):
        _held("the notice about replies that were given up on")
        return
    mine = {tid: e for tid, e in owed.items() if (e.get("agent"), e.get("owner")) == (agent, owner)}
    if len(mine) < len(owed):
        _log_backoff(("lost-replies-owner",), f"{len(owed) - len(mine)} notice(s) about lost replies held: "
                     "they were for another agent or owner than the one verified now")
    if not mine:
        return
    text = _lost_notice_text(list(mine.values()), now, lambda _room: False)     # named only as it is sent
    # Named for what it is about, so writing it again is never a second notice.
    about = hashlib.sha256(json.dumps(
        [bool(again), sorted((tid, e["gave_up_at"]) for tid, e in mine.items())]).encode()).hexdigest()
    name = _own_proactive_name(owner_notice_filename(f"lost-replies-{about[:16]}", agent, owner, room))
    queued = {tid: {**e, "state": _NOTICE_QUEUED, "notice": name[:-len(".txt")], "dm": room} for tid, e in mine.items()}
    # Recorded before it is written: a crash in between finds no file and no receipt, and queues it anew.
    if _change_lost_replies(queued) and _durable_write(
            RESULTS_DIR / name, f"[channel: {room}]\n{neutralize_markers(text)}\n"):
        _change_lost_replies({tid: {**e, "published": True} for tid, e in queued.items()})


def _result_tier(tid: str) -> "str | None":
    """Resolve the task tier; unknown provenance stays on the guarded path."""
    try:
        tfile = find_task_file(TASKS_DIR, tid) or find_archived_task(TASKS_DIR, tid)
        return (team_result_guard.resolve_access_tier(tfile)
                if tfile is not None else "guest")
    except Exception:
        return None


def _owner_mention_refused(tid: str, body: str) -> "bool | None":
    """Whether the room must not get this result (team_result_guard owns the rule).
    None = the task file could not be read or looked up; the caller retries."""
    known = _only_read(tid)
    if known:
        return not team_result_guard.is_suppression_only(body)
    if known is None:
        return None
    try:
        tfile = find_task_file(TASKS_DIR, tid) or find_archived_task(TASKS_DIR, tid)
        if tfile is None:
            return False
        text = tfile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return team_result_guard.result_refused_by_room(text, body)


def _mark_watched(tid: str, watched_for: str) -> bool:
    """Note, before its file is published, that this task is of a message that is only read, and the owner the
    server wrote on it. The mark outlives the file: a task that is gone, or whose file cannot be read, stays one
    whose room gets nothing. What was noted first stands; a new use of it starts its days again (_sweep_watched_marks)."""
    mark = watched_tasks.mark_path(_STATE, tid)
    with _WATCHED_MARKS_LOCK:
        try:
            if os.path.lexists(mark):
                os.utime(mark)
                return True
            if _durable_write(mark, json.dumps({"task": tid, "watched_for": watched_for})):
                return True
        except OSError as e:
            _log(f"watched message {tid}: its mark cannot be renewed ({diagnostics.describe(e)})")
    _log(f"watched message {tid}: not noted as one — not queued, not acked")
    return False


_WATCHED_MARKS_LOCK = threading.Lock()
WATCHED_MARK_KEEP_S = 7 * 86400.0
_WATCHED_MARK_SWEEP_S = 3600.0
_WATCHED_MARKS_A_SWEEP = 200
_watched_marks_next = 0.0


def _sweep_watched_marks(inflight: "set[str]") -> None:
    """Remove the marks that are no longer needed, each as the last thing of its task: unused for
    WATCHED_MARK_KEEP_S, its result settled (an archived copy, so no later one is ever sent), nothing of it left to
    send, and its archived task file saying the same as the mark. Whatever cannot be told keeps its mark."""
    global _watched_marks_next
    now = time.time()
    if now < _watched_marks_next:
        return
    _watched_marks_next = now + _WATCHED_MARK_SWEEP_S
    with _WATCHED_MARKS_LOCK:
        try:
            with os.scandir(watched_tasks.marks_dir(_STATE, _INST_SUFFIX)) as found:
                old = [e.name for e in found if now - e.stat(follow_symlinks=False).st_mtime > WATCHED_MARK_KEEP_S]
            if not old:
                return
            waiting = [n for d in (RESULTS_DIR, UNDELIVERABLE_RESULTS_DIR) if d.exists() for n in os.listdir(d)]
            items = [p for box in RESULTS_DIR.glob(".outbox*") if (box / ITEMS_DIR).exists()
                     for p in (box / ITEMS_DIR).iterdir()]
            held = _load_held()
        except FileNotFoundError:
            return
        except OSError as e:
            _log(f"watched marks: not swept ({diagnostics.describe(e)})")
            return
        gone = 0
        for token in old:
            tid = (_read_private_json(watched_tasks.marks_dir(_STATE, _INST_SUFFIX) / token) or {}).get("task")
            if (isinstance(tid, str) and watched_tasks.token(tid) == token and tid not in inflight
                    and held is not None and not _accepted_task_live(tid, held)
                    and not any(tid in n or token in n for n in waiting)
                    and not _unsent_item(items, token, tid)
                    and _delivered_copy_exists(tid) and _archive_says_the_same(tid)):
                watched_tasks.remove_mark(_STATE, tid)
                gone += 1
                if gone == _WATCHED_MARKS_A_SWEEP:
                    _watched_marks_next = now
                    break
    if gone:
        _log(f"watched marks: {gone} removed, their archived tasks say the same")


def _unsent_item(items: "list[Path]", token: str, tid: str) -> bool:
    """Whether an outbox item of this task was not delivered: waiting, parked for a person, or not to be read."""
    # An item's file name starts with its id, cleaned and cut (outbox._safe_key).
    parts = {token} | {re.sub(r"[^\w.-]", "_", t)[:48] for t in (tid, _broker_tid(tid))}
    for item in items:
        if any(part in item.name for part in parts):
            try:
                if json.loads(item.read_text(encoding="utf-8")).get("status") != "DELIVERED":
                    return True
            except FileNotFoundError:
                continue
            except (OSError, ValueError, AttributeError):
                return True
    return False


def _archive_says_the_same(tid: str) -> bool:
    """Whether the task is archived and out of the queue, and its file alone tells what its mark does."""
    if find_task_file(TASKS_DIR, tid) is not None:
        return False
    try:
        headers = local_task_protocol.parse_task_headers(
            _archived_task_file(tid).read_text(encoding="utf-8", errors="replace")).headers
    except (OSError, AttributeError):
        return False
    said = agent_triggers.read_only_message(headers) or headers.get("only_read") == "true"
    return said and headers.get("watched_for", "") == _marked_for(watched_tasks.token(tid))


def _marked_for(token: str) -> str:
    """The owner noted for a watched message, "" when none was or the mark cannot be read."""
    owner = (_read_private_json(watched_tasks.marks_dir(_STATE, _INST_SUFFIX) / token) or {}).get("watched_for")
    return owner if isinstance(owner, str) else ""


def _only_read(tid: str) -> "bool | None":
    """Whether this task is of a message that is only read, by its mark or its headers; None when its file is there
    and cannot be read, or a folder it may be in cannot be looked into."""
    return watched_tasks.only_read(_STATE, TASKS_DIR, tid)


def _is_only_read(tid: str) -> bool:
    """Known to be one. Where nothing may go out while that is not known, ask `_only_read(tid) is not False`."""
    return _only_read(tid) is True


TASK_UNREADABLE = "its task file cannot be read, so whether the message was only read is not known"
UNREADABLE_ASIDE_S = 86400.0
_UNREADABLE_HELD: "set[str]" = set()


def _held_as_unreadable(what: str) -> bool:
    """Record that `what` waits for its task file (the health check lists it); True once it has for a day."""
    now = time.time()
    entry = (_read_private_json(_private_holds_file()) or {}).get(what)
    if not (isinstance(entry, dict) and entry.get("reason") == TASK_UNREADABLE
            and now - float(entry.get("seen") or 0) <= _PRIVATE_HOLD_EXPIRES_S):
        _clear_private_hold(what)       # held for something else, or long ago: its day starts now
        entry = {}
    _UNREADABLE_HELD.add(what)
    _note_private_hold(what, TASK_UNREADABLE)
    return now - float(entry.get("since") or now) >= UNREADABLE_ASIDE_S


TASK_FOLDER = "the task folder"
TASK_FOLDER_UNREADABLE = "it cannot be read, so every answer whose task file is not found waits, however long"
_TASK_FOLDER_HELD = {"noted": True}     # a record of an earlier process is cleared by the first good look


def _task_folder_unreadable() -> bool:
    """Whether a folder of tasks cannot be looked into now. That holds every answer at once, so it is noted once, for
    the health check, and never sets one aside."""
    if watched_tasks.folder_unreadable(TASKS_DIR):
        _TASK_FOLDER_HELD["noted"] = True
        _note_private_hold(TASK_FOLDER, TASK_FOLDER_UNREADABLE)
        _log_backoff(("task-folder",), f"{TASK_FOLDER} {TASK_FOLDER_UNREADABLE}")
        return True
    if _TASK_FOLDER_HELD["noted"]:
        _TASK_FOLDER_HELD["noted"] = False
        _clear_private_hold(TASK_FOLDER)
    return False


def _held_by_its_folder(what: str) -> bool:
    """For an answer that cannot be told: whether a folder is why. The day of a single task file does not run then."""
    if not _task_folder_unreadable():
        return False
    _clear_private_hold(what)
    return True


def _no_longer_unreadable(what: str) -> None:
    if what in _UNREADABLE_HELD:
        _UNREADABLE_HELD.discard(what)
        _clear_private_hold(what)


def _about_only_read(name: str) -> "bool | None":
    """_only_read for the task a proactive file's name says it is about, whatever address it has; False when it names none."""
    return watched_tasks.names_watched_task(name, _STATE, TASKS_DIR)


def _home_of_unsent(name: str) -> "Path | bool | None":
    """Where the drain puts this proactive file instead of sending it; False to go on with it. One about a message
    that is only read goes to the archive: its room gets nothing, and its result goes only as a notice bound to its
    owner. While that is not known: None, it waits as it is. After a day it goes to undelivered/, when it is its own
    task file that cannot be read; a folder that cannot be looked into is waited out."""
    told = _about_only_read(name)
    if told is False:
        _no_longer_unreadable(name)
        if _TASK_FOLDER_HELD["noted"]:
            _task_folder_unreadable()
        return False
    if told:
        _log(f"proactive {name}: it is about a message that is only read; it goes nowhere")
        return _archive_dir()
    if _held_by_its_folder(name) or not _held_as_unreadable(name):
        return None
    _log(f"proactive {name}: {TASK_UNREADABLE}, for a day now; set aside in {UNDELIVERABLE_RESULTS_DIR.name}/")
    return UNDELIVERABLE_RESULTS_DIR


def _result_held_for_its_task(tid: str, rfile: Path) -> bool:
    """Whether a written result waits because its task file cannot be read (after a day it goes to undelivered/) or
    a folder of tasks cannot be looked into (it waits as long as that lasts)."""
    if not os.path.lexists(rfile) or _only_read(tid) is not None:
        _no_longer_unreadable(f"result {tid}")
        if _TASK_FOLDER_HELD["noted"]:
            _task_folder_unreadable()
        return False
    if _held_by_its_folder(f"result {tid}"):
        return True
    if _held_as_unreadable(f"result {tid}"):
        _quarantine_undelivered(rfile, tid, f"{TASK_UNREADABLE}, for a day now", requeueable=False,
                                not_requeueable_because="it was not sent; read it there")
        _no_longer_unreadable(f"result {tid}")
    return True


def _connection_for(tid: str) -> tuple:
    """(agent, owner, owner DM) as checked now, when what comes of this watched message may reach that owner
    (agent_triggers.for_owner); three empty words when not, or when the task is gone or cannot be read. One
    reading: whoever queues for the owner binds these three, and nobody asks again who the owner is."""
    try:
        tfile = find_task_file(TASKS_DIR, tid) or find_archived_task(TASKS_DIR, tid)
        text = tfile.read_text(encoding="utf-8", errors="replace")
    except (OSError, AttributeError):
        return ("", "", "")
    refresh_routing()       # reads only when due
    now = _checked_connection()
    return now if team_result_guard.watched_result_reaches_owner(text, now[1]) else ("", "", "")


def _own_proactive_name(name: str) -> str:
    """`name` as this lane must write a proactive file to send it itself: a worker's own lane claims only names
    with its worker's tag. Every proactive file the bridge writes is named through here."""
    return stamp_worker(name, (TASK_ADDRESSEE() or "") if TASK_ADDRESSEE is not None else "")


def _untagged_waiting(names) -> bool:
    """Whether these files, waiting in results/, all lack the tag this lane sends by: an older version wrote them,
    and this lane never sends them. Never so on a lane that adds no tag."""
    names = list(names)
    return bool(names) and all(_own_proactive_name(name) != name for name in names)


HELD_UNTAGGED = ("a notice an older version wrote without this lane's tag is waiting, and this lane does not send it. "
                 "Its owner was not told, and no other notice is queued")


# No receipt is read where this is logged, so it never says sent.
MENTION_QUEUED = "result queued for the owner's DM, not the room; delivery not confirmed"


def _owner_mention_untagged_name(tid: str) -> str:
    return proactive_filename(f"owner-mention-{tid}", "ag2space")


def _owner_mention_dm_name(tid: str) -> str:
    return _own_proactive_name(_owner_mention_untagged_name(tid))[:-len(".txt")]


def _owner_mention_held(tid: str) -> bool:
    """Whether all there is of this mention's notice is an untagged file this lane never sends."""
    old = RESULTS_DIR / _owner_mention_untagged_name(tid)
    return old.exists() and _untagged_waiting([old.name]) and not _dm_copy_exists(_owner_mention_dm_name(tid))


def _queue_watched_dm(tid: str, text: str) -> bool:
    """Hand the result of a message that is only read to its owner, as an owner notice: its name is bound to the
    agent, the owner the server wrote on the message, and that owner's DM, and the send checks all three. When it
    is not for the owner of now it goes nowhere. False = the write failed; retried next pass."""
    stem = f"{OWNER_NOTICE_PREFIX}{watched_tasks.token(tid)}-b"
    if not text.strip():
        return True
    if _proactive_handed_over(stem):
        if _untagged_waiting(p.name for p in RESULTS_DIR.glob(f"{glob.escape(stem)}*.txt")):
            _log(f"read-only {tid}: {HELD_UNTAGGED}")
        return True
    agent, owner, room = _connection_for(tid)
    if not (agent and owner and room) and _task_folder_unreadable():
        return False
    if not (agent and owner and room):
        _log(f"{tid}: {NOT_THEIRS}; its result goes nowhere")
        return True
    if not _mark_watched(tid, owner):
        return False
    name = _own_proactive_name(owner_notice_filename(watched_tasks.token(tid), agent, owner, room))
    if not _durable_write(RESULTS_DIR / name, f"[channel: {room}]\n{neutralize_markers(text).strip()}\n"):
        return False
    _log(f"read-only {tid}: its result is queued for the owner it was read for, not the room")
    return True


def _notice_of_another(name: str) -> bool:
    """Whether this owner notice is of a watched message and was bound to another agent, owner or owner DM than
    the ones checked now. Not while none is checked: it waits."""
    now = _checked_connection()
    return (name.startswith(f"{OWNER_NOTICE_PREFIX}watched-") and all(now)
            and owner_notice_binding(name) != owner_notice_bind(*now))


def _proactive_handed_over(name: str) -> bool:
    """Whether a proactive file whose name starts so was handed to that leg (pending, claimed, sent or parked)."""
    stem = glob.escape(name)
    return (any(RESULTS_DIR.glob(f"{stem}*")) or any(UNDELIVERABLE_RESULTS_DIR.glob(f"{stem}*"))
            or any(local_task_protocol.archive_names_with_prefix(d, name) for d in _archive_dirs()))


def _owner_mention_dm_queued(tid: str) -> bool:
    """A copy already handed to the proactive leg (pending, claimed, sent or parked), under this lane's own name
    or the untagged one."""
    untagged = _owner_mention_untagged_name(tid)[:-len(".txt")]
    return any(_dm_copy_exists(name) for name in dict.fromkeys((_owner_mention_dm_name(tid), untagged)))


def _dm_copy_exists(name: str) -> bool:
    stem = glob.escape(name)
    return ((RESULTS_DIR / f"{name}.txt").exists() or (RESULTS_DIR / f"{name}.sending").exists()
            or any(_delivery_destination.claim_base(p.name) == name
                   for p in RESULTS_DIR.glob(f"{stem}.sending.*"))
            or any(n.endswith(".txt") for d in _archive_dirs()
                   for n in local_task_protocol.archive_names_with_prefix(d, f"{name}-"))
            or any(UNDELIVERABLE_RESULTS_DIR.glob(f"{stem}-*.txt")))


def _queue_owner_mention_dm(tid: str, text: str) -> bool:
    """Hand an owner-mention result to the proactive leg, addressed to the owner's DM.
    False = not queued (no owner DM reading yet, or the write failed); retried next pass."""
    if not text.strip() or _owner_mention_dm_queued(tid):
        return True
    room = resolve_destination(OWNER_PRIVATE)
    if not room:
        _held(f"owner-mention result {tid}")
        return False
    # Addressed to a Matrix room, so every other bridge's drain leaves this file alone.
    body = f"[channel: {room}]\n{neutralize_markers(text).strip()}\n"
    return _durable_write(RESULTS_DIR / f"{_owner_mention_dm_name(tid)}.txt", body)


def _owner_mention_disposition(tid: str, raw: str) -> "bool | None":
    """Every result consumer asks this first, before the tier guard.

    True = an owner-mention or read-only result the room must not get: its DM is queued, unless it is not
    for the owner of now, and the caller closes the room lease silently. False = deliver as usual. None = retry.
    """
    refused = _owner_mention_refused(tid, raw)
    if not refused:
        return refused
    if _is_only_read(tid):
        return True if _queue_watched_dm(tid, parse_markers(raw).body) else None
    if _owner_mention_held(tid):
        _log(f"owner mention {tid}: {HELD_UNTAGGED}")
        return True
    body = parse_markers(raw).body
    if not _queue_owner_mention_dm(tid, body):
        return None
    if body.strip():
        _log(f"owner mention {tid}: {MENTION_QUEUED}")
    return True


# A room's results go out one at a time in intake order on that room's worker; rooms run in parallel.
DELIVERY_PASS_WAIT_S = 5.0
_DELIVERING: "set[str]" = set()
_DELIVERING_ROOMS: "set[str]" = set()
ROOM_ORDER_MAX_WAIT_S = 120.0
_DELIVERING_MUTEX = threading.Lock()


def _delivering(tid: str) -> bool:
    with _DELIVERING_MUTEX:
        return tid in _DELIVERING


def _start_delivery(items: list, inflight: "set[str]", room: "str | None" = None) -> threading.Thread:
    """One worker delivering `items` ((tid, rfile, raw, generation), in order) one after another;
    with `room`, that room is busy until the last of them is done."""
    with _DELIVERING_MUTEX:
        _DELIVERING.update(item[0] for item in items)
        if room:
            _DELIVERING_ROOMS.add(room)

    def run():
        n = 0
        try:
            for n, (tid, rfile, raw, generation) in enumerate(items):
                if _outbound_spent():          # checked before every send, the first included
                    _release_unsent(items[n:])
                    break
                _delivery_worker(tid, rfile, raw, generation, inflight)
                if room and _holds_room(tid, rfile, inflight):
                    _release_unsent(items[n + 1:])
                    _log(f"room order: {tid} is still in flight — its room's later replies wait")
                    break
        except Exception as e:  # noqa: BLE001 — the rest go back to be offered again, in order
            _log(f"room order: the worker failed at {items[n][0]} ({diagnostics.describe(e)}) — "
                 f"{len(items) - n} repl{'y' if len(items) - n == 1 else 'ies'} offered again next pass")
            _release_unsent(items[n:])
        finally:
            if room:
                with _DELIVERING_MUTEX:
                    _DELIVERING_ROOMS.discard(room)
    th = threading.Thread(target=run, name=f"result-{items[0][0]}", daemon=True)
    th.start()
    return th


def _result_settled(tid: str, inflight: "set[str]") -> bool:
    """Whether tid's result is done for ordering: its task left the in-flight set, or its outbox
    item is terminal (delivered or parked). Anything else may still post later."""
    if tid not in inflight:
        return True
    try:
        core = _delivery_core()
        return (read_item(core.backend.root, _broker_tid(tid)) or {}).get("status") in core.backend.TERMINAL
    except Exception as e:  # noqa: BLE001 — an unreadable record is not proof it went out
        _log(f"room order: {tid}'s outbox record unreadable ({diagnostics.describe(e)})")
        return False


def _release_unsent(items: list) -> None:
    """Hand back a room's later replies unsent, so the next pass offers them again in order."""
    for tid, _rfile, _raw, _generation in items:
        try:
            _end_unpublished_claims(_broker_tid(tid))
        except Exception as e:  # noqa: BLE001 — a claim left open is ended by the next reconcile
            _log(f"result {tid}: its claim could not be ended yet ({diagnostics.describe(e)})")
        with _DELIVERING_MUTEX:
            _DELIVERING.discard(tid)


def _room_busy(room: str) -> bool:
    with _DELIVERING_MUTEX:
        return room in _DELIVERING_ROOMS


def _reply_room(tid: str, rfile: Path, rooms: "dict[str, str]") -> "str | None":
    """The room tid's written reply takes a place in; None with no reply yet or one that posts nothing."""
    if not rooms.get(tid):
        return None
    try:
        raw = rfile.read_text(errors="replace")
    except OSError:
        return None
    return _ordered_room(tid, raw, rooms)


def _first_send_attempt(tid: str, rfile: Path) -> "float | None":
    """When the drain first tried to send tid's reply (kept in the outbox across restarts); the
    reply's write time when that stamp cannot be kept."""
    try:
        at = note_first_attempt(_delivery_core().backend.root, _broker_tid(tid))
    except Exception:  # noqa: BLE001 — falls back to the write time below
        at = None
    if at is not None:
        return at
    try:
        return rfile.stat().st_mtime
    except OSError:
        return None


def _holds_room(tid: str, rfile: Path, inflight: "set[str]") -> bool:
    """Whether tid's reply, not yet settled, still holds its room's later replies back; past
    ROOM_ORDER_MAX_WAIT_S from its first send attempt it stops, so one stuck reply never
    silences a room."""
    if _result_settled(tid, inflight):
        with contextlib.suppress(Exception):
            forget_first_attempt(_delivery_core().backend.root, _broker_tid(tid))
        return False
    first = _first_send_attempt(tid, rfile)
    if first is None:
        return True
    waited = time.time() - first
    if waited <= ROOM_ORDER_MAX_WAIT_S:
        return True
    _log_backoff((tid, "room-order"), f"room order: {tid} unsent after {int(waited)}s — "
                 "its room's later replies go on without it")
    return False


def _intake_ordered(tids, rooms: "dict[str, str]") -> list:
    """`tids` in intake order (the task-room map's insertion order); unrecorded ones last, by id."""
    pos = {t: n for n, t in enumerate(rooms)}
    return sorted(tids, key=lambda t: (pos.get(t, len(pos)), t))


def _ordered_room(tid: str, raw: str, rooms: "dict[str, str]") -> "str | None":
    """The room whose reply order this result takes a place in; None for one that posts nothing."""
    if has_skip_action(parse_markers(raw).actions):
        return None
    return rooms.get(tid) or None


def _delivery_worker(tid: str, rfile: Path, raw: str, generation, inflight: "set[str]") -> None:
    try:
        if _deliver_ready(tid, rfile, raw, generation, inflight):
            _save_inflight(inflight)
    except Exception as e:  # noqa: BLE001 — one result's failure never stops another's
        _log(f"result {tid}: delivery error (isolated): {diagnostics.describe(e)}")
    finally:
        try:
            _end_unpublished_claims(_broker_tid(tid))
        except Exception as e:  # noqa: BLE001 — a claim left open is ended by the next reconcile
            _log(f"result {tid}: its claim could not be ended yet ({diagnostics.describe(e)})")
        with _DELIVERING_MUTEX:
            _DELIVERING.discard(tid)


def _await_deliveries(started: "list[threading.Thread]") -> None:
    """Wait for this pass's deliveries up to DELIVERY_PASS_WAIT_S; one still sending goes on alone."""
    # A one-pass bridge waits them out: nothing of its own may run past its save and lock release.
    deadline = math.inf if _PASS["outbound_deadline"] is not None else time.monotonic() + DELIVERY_PASS_WAIT_S
    for th in started:
        th.join(None if deadline == math.inf else max(0.0, deadline - time.monotonic()))


def _post_ready_results(inflight: set[str]) -> None:
    """For each in-flight task, if its result file exists, POST it + archive."""
    _recover_disposing_claims()
    _load_settle_pending()
    _tell_lost_replies()
    changed, started = False, []
    rooms = _load_task_rooms()
    queued: "dict[str, list]" = {}
    held: "set[str]" = set()                    # rooms with an earlier reply still unsent
    for tid in _intake_ordered(list(inflight), rooms):
        if _outbound_spent():
            break
        if not _valid_local_tid(tid):  # defense-in-depth: never read an unsafe path (local ids may carry the instance encoding)
            inflight.discard(tid); changed = True
            continue
        rfile = RESULTS_DIR / f"{tid}.txt"
        if _result_held_for_its_task(tid, rfile):
            continue                            # and no later reply of its room waits for it
        reply_room = _reply_room(tid, rfile, rooms)
        if reply_room and (reply_room in held or _room_busy(reply_room)):
            held.add(reply_room)
            continue                            # an earlier reply in its room is not out yet
        if reply_room:
            _first_send_attempt(tid, rfile)
        try:
            changed |= _offer_result(tid, rfile, inflight, rooms, queued, started)
        finally:
            if (reply_room and not any(i[0] == tid for i in queued.get(reply_room, ()))
                    and _holds_room(tid, rfile, inflight)):
                held.add(reply_room)
    started += [_start_delivery(items, inflight, room) for room, items in queued.items()]
    _await_deliveries(started)
    if changed:
        _save_inflight(inflight)


def _offer_result(tid: str, rfile: Path, inflight: "set[str]", rooms: "dict[str, str]",
                  queued: "dict[str, list]", started: list) -> bool:
    """One in-flight task's turn in the drain: delivered now (ledger off), queued on its room's
    worker, started on its own, or left; whether the in-flight set changed."""
    changed = False
    if _ATTEMPTS is not None:
        run = _run_holds_result(tid, rfile)
        if run is None:
            return changed
        if run is False:
            inflight.discard(tid)
            return True
    if _ATTEMPTS is not None and _delivering(tid):
        return changed                          # its delivery is still under way on its own worker
    raw, generation = _pin_and_claim(tid) if _ATTEMPTS is not None else _read_ready_generation(rfile)
    if raw is None:
        # A disposed-of id whose task could not be archived earlier is retried here.
        if not os.path.lexists(rfile):
            with _retiring(tid):  # the judgement and the settle are one step to a wake
                if tid in _SETTLE_PENDING or (tid not in _SETTLE_SCANNED and _result_disposed(tid)):
                    changed |= _settle_task(tid, inflight)
            _SETTLE_SCANNED.add(tid)
        return changed
    if _ATTEMPTS is None:
        return _deliver_ready(tid, rfile, raw, generation, inflight)
    room = _ordered_room(tid, raw, rooms)
    if room is None:
        started.append(_start_delivery([(tid, rfile, raw, generation)], inflight))
    else:
        queued.setdefault(room, []).append((tid, rfile, raw, generation))
    return changed


# Why the files of a result stay unsent when its text is redirected, and how to get them.
_REDIRECTED_NO_FILES = "a redirected reply carries no files; ask for it in this room"


def _reply_waits(broker_tid: str, tid: str, generation) -> "str | None":
    """The text this very reply is stored with in the outbox, not yet delivered or refused; None otherwise."""
    core = _delivery_core()
    held = read_item(core.backend.root, broker_tid) or {}
    pinned = _ATTEMPTS is not None
    live = _live_source(disposal.pin_path(RESULTS_DIR, tid) if pinned else RESULTS_DIR / f"{tid}.txt", generation)
    if (held.get("status") in (None, *core.backend.TERMINAL) or live is None
            or held.get("source_ready_sha256") != source_digest(live)):
        return None
    try:
        return str(json.loads(held.get("payload") or "")["body"])
    except (ValueError, KeyError, TypeError):
        return None


def _deliver_ready(tid: str, rfile: Path, raw: str, generation, inflight: "set[str]") -> bool:
    """Deliver one ready result and retire it; whether the in-flight set changed."""
    changed = False
    # Before the tier guard: a withheld review would name the shared room as its release target.
    mention = _owner_mention_disposition(tid, raw)
    if mention is None:
        return changed
    # The guard honours suppression on every tier now, so there is no stub
    # to pre-apply; the ordinary guarded path returns the body unchanged.
    body, _withheld = ("[no-send]", None) if mention else _guarded_result_body(tid, raw, queued=True)
    if body is None:
        _log_backoff((tid, "guard-unavailable"),
                     f"result guard unavailable for {tid} — leaving for retry: {_withheld}")
        return changed
    if _withheld:
        _log(f"withheld non-owner result for {tid}: {_withheld}")
    # Route marker decisions through the unified parser (#873); the guard has run,
    # so a skip after [channel:] is a skip here, not text posted into that room.
    parsed = parse_markers(body, skip_after_channel=DELIVERY_SKIP_AFTER_CHANNEL)
    skip = next((a for a in parsed.actions if a.kind == "skip"), None)
    # Every dedup marker routes through the shared plan, malformed included:
    # it owns the reject-and-report policy (dedup_recovery.plan_dedup_recovery).
    if skip and skip.value == "deduped":
        action, payload, room = _dedup_plan(tid, skip.extra, inflight)
        if action == "wait":
            _inflight_add(inflight, payload)
            changed = True
            _log(f"dedup {tid} waiting for holder {payload} gateway acceptance")
            return changed
        if action == "defer":
            # Nothing was retired; the next pass retries the whole decision.
            _log(f"dedup deferred for {tid} — alias not committed")
            return changed
        if action != "honour":
            if action == "report":
                # The results endpoint is keyed by delivery id; an empty
                # room map must not turn the report into a silent drop.
                _delivery = _delivery_tid(tid)
                if _delivery is None:
                    _log(f"dedup report deferred for {tid} — ledger unreadable")
                    return changed
                # The report IS the delivery: archiving before confirm
                # would strand the ask exactly as the unreported dedup did.
                mention = _owner_mention_disposition(tid, payload)
                if mention is None:
                    return changed
                delivered = _deliver_result_payload(tid, _broker_tid(_delivery),
                                                    "[no-send]" if mention else payload,
                                                    no_send=bool(mention), result_file=rfile,
                                                    generation=generation)
                if not delivered:
                    changed |= _settle_delivered(tid, _broker_tid(_delivery), rfile, inflight)
                    return changed
                if delivered == "kept":
                    _retire_superseded(tid, generation)
                    return changed
            _log(f"dedup {action} for {tid} (holder {shown_holder(skip.extra)} is not a valid delivery for this task)")
            with _retiring(tid):  # the archive and the id's retirement are one step to a wake
                if not _archive_result(rfile, tid, generation):
                    return changed
                _inflight_discard(inflight, tid)
                _forget_task_room(tid)
                # A requeue carries the SAME delivery forward under a fresh local
                # id, so only a retired delivery gives up its media mode.
                if action != "requeue":
                    _forget_task_media(tid)
                if action == "report":
                    _forget_ack_first(_broker_tid(_delivery))
                    _forget_relay_counts(_broker_tid(_delivery), tid)
                _forget_dedup_alias(tid)
                if action == "requeue":
                    _inflight_add(inflight, payload)
                changed = True
            return changed
    if skip:
        # Skip markers still POST: only add_result closes the server lease;
        # the server suppresses their user-facing delivery.
        _delivery = _delivery_tid(tid)
        if _delivery is None:
            _log(f"delivery deferred for {tid} — alias ledger unreadable")
            return changed
        _wire = _broker_tid(_delivery)
        # A `deduped` skip reaches here only once the planner honoured the fold.
        _folded = _fold_target(tid, _wire, skip.extra) if skip.value == "deduped" else ""
        if _folded is None:
            return changed
        delivered = _deliver_result_payload(tid, _wire,
                                            "" if _folded else _lease_close_body(skip),
                                            no_send=not _folded, consolidated_into=_folded,
                                            result_file=rfile, generation=generation)
        if not delivered:
            changed |= _settle_delivered(tid, _wire, rfile, inflight)
            return changed
        if delivered == "kept":
            _retire_superseded(tid, generation)
            return changed
        with _retiring(tid):  # the archive and the id's retirement are one step to a wake
            if not _archive_result(rfile, tid, generation):
                return changed
            # Retire the provenance WITH the result, never at read: this line is
            # only reached once the lease-closing POST has actually succeeded.
            _REDELIVERED.discard(tid)
            _inflight_discard(inflight, tid)
            _forget_task_room(tid)
            _forget_task_media(tid)
            # After the archive, so a re-run of an accepted fold still names its holder.
            _forget_ack_first(_wire)
            _forget_relay_counts(_wire, tid)
            changed = True
        _log(f"archived {tid} (marker {skip.value}, lease closed, not sent"
             + (f", folded into {_folded})" if _folded else ")"))
        return changed
    out_body = parsed.body
    redirect = next((a for a in parsed.actions if a.kind == "redirect"), None)
    if redirect:
        # Cross-room redirect is handled GATEWAY-side for this transport —
        # re-stitch the marker the parser stripped so the server still
        out_body = f"[channel: {redirect.value}]\n{out_body}"
    attaches = [a.value for a in parsed.actions if a.kind == "attach"]
    # Resolved before the uploads: a Signal task posts its media under the
    # DELIVERY id, and an unreadable ledger must defer rather than guess.
    _delivery = _delivery_tid(tid)
    if _delivery is None:
        _log(f"delivery deferred for {tid} — alias ledger unreadable")
        return changed
    _wire = _broker_tid(_delivery)
    stored = _reply_waits(_wire, tid, generation) if attaches else None
    if stored is not None:
        attaches, out_body = [], stored         # what goes out and is ruled on: its files were settled first
    if attaches:
        _media = _load_task_media()
        if _media is None:
            _log(f"delivery deferred for {tid} — media sidecar unreadable")
            return changed
        task_media = (_media.get(_wire) or {}).get("mode") == "task-media"
        confine_root = None
        if task_media:
            task_file = find_task_file(TASKS_DIR, tid) or find_archived_task(TASKS_DIR, tid)
            if task_file is None:
                # No provenance to resolve confinement from — fail closed.
                confine_root = _CONFINE_UNRESOLVED
            else:
                tier = team_result_guard.resolve_access_tier(task_file)
                confine_root = _team_task_media_root(tid, tier)
        room = _load_task_rooms().get(tid, "")
        # A redirect not proven to name the task's own room: the text, and any note in it,
        # is read in another room.
        away = redirect is not None and redirect.value != room
        owner_alone = bool(room) and not away and room == _ROUTING["owner_dm"]
        task_text = team_result_guard.task_text_of(TASKS_DIR, tid)
        digest = _answer_digest(raw)
        sent = 0
        deferred = False
        for ordinal, fp in enumerate(attaches):
            # Uploads happen before the result POST (so failures can be
            # annotated in-band); if that POST then fails and this loop
            if task_media and (tid, fp) in _uploaded_attachments:
                sent += 1
                continue
            if task_media:
                status, reason = _upload_task_attachment(
                    _wire, ordinal, fp, confine_root=confine_root, room=room)
            elif room and away:
                # The broker sends this text to the room it names, once the result is accepted:
                # no file goes to this room.
                status, reason = "note", _REDIRECTED_NO_FILES
            elif room:
                status, reason = _upload_result_file(tid, digest, room, fp)
            else:
                status, reason = "note", "origin room unknown"
            if status == "defer":
                # A retryable upload failure holds the whole result: the next
                # scan re-offers the same wire id, ordinal and bytes.
                _log_backoff((tid, "attachment-deferred"), f"attachment deferred for {tid}: {fp} ({reason})")
                deferred = True
                if task_media:
                    break
                continue                        # a room's files wait side by side, one day in all
            if status == "ok":
                sent += 1
                if task_media:
                    _uploaded_attachments.add((tid, fp))
                _log(f"attached {fp} for {tid}")
            else:
                # Keep the information in-band rather than dropping the
                # file silently — mirrors the other bridges' rejection UX.
                # Who is in the chat was read some minutes ago: once more, right before a name is shown.
                owner_alone = owner_alone and _owner_dm_send_hold(room) is None
                out_body += f"\n{_attachment_note(fp, reason, owner_alone, task_text)}"
                _log(f"attachment skipped for {tid}: {fp} ({reason})")
        if deferred:
            return changed
        if not out_body.strip() and sent:
            out_body = "(file attached)"
    # A redirected answer leaves the asking room, so it never asks for a thread there.
    thread_ask = redirect is None and any(a.kind == "thread-ask" for a in parsed.actions)
    delivered = _deliver_result_payload(tid, _wire, out_body, result_file=rfile,
                                        generation=generation, thread_ask=thread_ask,
                                        dm_only=_dm_only(parsed))
    if not delivered:
        changed |= _settle_delivered(tid, _wire, rfile, inflight)
        return changed
    if delivered == "kept":
        _retire_superseded(tid, generation)
        return changed
    with _retiring(tid):  # the archive and the id's retirement are one step to a wake
        if not _archive_result(rfile, tid, generation):
            return changed
        _inflight_discard(inflight, tid)
        _forget_task_room(tid)
        _forget_task_media(tid)
        _forget_ack_first(_wire)
        _forget_relay_counts(_wire, tid)
        _forget_dedup_alias(tid)
        changed = True
    _log(f"archived result for {tid}")
    return changed


def _reconcile_abandoned(inflight: set[str], suspects: set[str]) -> set[str]:
    """Drop in-flight ids that can never complete through this loop: the task
    file is no longer pending in tasks/ AND no result file is waiting. That
    combination means the task was completed elsewhere (a concurrent core
    racing the same workspace, a manual sweep to tasks/processed/, or history
    from before a restart) — this client will never see a result to POST, so
    the id would otherwise strand in the ledger forever. Stranded ids inflate
    the heartbeat's `inflight` count monotonically until the broker's presence
    sweep marks the agent unassignable (observed 2026-07-09: 175 stranded ids,
    0 with any pending work).

    Two consecutive sightings are required before dropping (`suspects` carries
    the previous pass's candidates): a result landing between the task-file
    check and the discard is then picked up by the next `_post_ready_results`
    instead of being raced. Returns the new suspects set for the next pass."""
    staged = _load_held() or {}                 # no task file until their ack is accepted
    gone = {tid for tid in inflight
            if _valid_local_tid(tid) and tid not in staged
            and not _task_pending(tid)
            and not (RESULTS_DIR / f"{tid}.txt").exists()
            and not _task_archived_recently(tid)
            and not _broker_holds(tid)}
    confirmed = gone & suspects
    if confirmed:
        for tid in sorted(confirmed):
            inflight.discard(tid)
            _log(f"dropped abandoned in-flight id {tid} (no task/result file — completed elsewhere)")
        _save_inflight(inflight)
    return gone - confirmed


def _broker_holds(tid: str) -> bool:
    """An attempt still beating (the dispatch watch fails it with a posted result, never silently),
    one whose record still owes work, or any while the attempt ledger cannot be read."""
    if _ATTEMPTS is None:
        return False
    run = _ATTEMPTS.run_of(tid)
    if isinstance(run, tuple) and not run[2]:
        return False                            # a run its task has moved on from holds nothing
    return _ATTEMPTS.holds(_broker_tid(tid))


# A task archived here minutes ago was completed HERE, not elsewhere — its
# result may still be seconds away (measured 7-minute gap, sonichi/sutando#3009).
ARCHIVE_COMPLETION_GRACE_S = 1800.0


def _archived_task_file(tid: str):
    """The archived task file for tid, or None — flat and month-partitioned."""
    base = TASKS_DIR / "archive"
    flat = base / f"{tid}.txt"
    if flat.exists():
        return flat
    for sub in reversed(local_task_protocol.archive_subdirs(base)):
        hit = base / sub / f"{tid}.txt"
        if hit.exists():
            return hit
    return None


def _task_archived_recently(tid: str) -> bool:
    f = _archived_task_file(tid)
    if f is None:
        return False
    try:
        return (time.time() - f.stat().st_mtime) < ARCHIVE_COMPLETION_GRACE_S
    except OSError:
        return False


# ── orphan-result reconciler (sonichi/sutando#3009) ─────────────────────────
# Results whose tid left the in-flight ledger have no consumer.
ORPHAN_SWEEP_EVERY_S = 600.0
ORPHAN_GRACE_S = 600.0
# Beyond this, an automatic sweep must not replay into a live room.
ORPHAN_MAX_AGE_S = 86400.0
_last_orphan_sweep = 0.0
_orphan_quarantine_logged: set = set()


# Exactly what the writers emit after `{tid}`: ONE epoch, optionally tagged,
# optionally uniquified. A second `-\d+` would re-admit a longer id's entry.
_ARCHIVE_SUFFIX = re.compile(r"-\d+(?:-late-duplicate)?(?:\.\d+)?\.txt\Z")


def _delivered_copy_exists(tid: str) -> bool:
    """Both archive conventions: flat `<tid>-<ts>.txt` AND month-partitioned
    `YYYY-MM/<tid>.txt` (bare name) — a flat-only probe mis-routes real
    replies to re-delivery (peer-measured 4/50 on a live corpus)."""
    # The id boundary must be unambiguous: a bare `{tid}-*` glob also matches
    # a LONGER valid id's archive entry, so `task-a` reads as delivered.
    # Cached listings, not globs: each glob listed the whole archive root.
    def suffixed(d: Path) -> bool:
        return any(_ARCHIVE_SUFFIX.fullmatch(name[len(tid):])
                   for name in local_task_protocol.archive_names_with_prefix(d, f"{tid}-"))

    root = ARCHIVE_RESULTS_DIR
    if suffixed(root):
        return True
    if (root / f"{tid}.txt").exists():   # flat bare: retired writer
        return True
    subs = local_task_protocol.archive_subdirs(root)
    if any((root / sub / f"{tid}.txt").exists() for sub in subs):
        return True
    return any(suffixed(root / sub) for sub in subs)


def _names(base: str, tries: int = 64):
    """`<base>.txt`, then `<base>.<ns>.txt`: the shapes the archive and
    quarantine readers already parse."""
    yield f"{base}.txt"
    ns = time.time_ns()
    for i in range(tries - 1):
        yield f"{base}.{ns + i}.txt"


def _retire_orphan(rfile, directory, base: str, generation) -> bool:
    """The lifecycle owner moves the generation this pass classified; a reply
    that replaced it since stays live. True only for the requested disposition."""
    stem = Path(rfile).stem
    try:
        done = disposal.retire_generation(RESULTS_DIR, rfile, generation, _log, directory, _names(base))
    except OSError as e:
        _log(f"orphan sweep: {stem} could not be moved ({diagnostics.describe(e)}); left in place")
        return False
    if done.outcome is disposal.Retirement.FALLBACK:
        where = Path(directory).relative_to(RESULTS_DIR) if Path(directory).is_relative_to(RESULTS_DIR) \
            else Path(directory).name
        _log(f"orphan sweep: {stem} was not moved to {where}/: {done.cause}")
    elif done.outcome is disposal.Retirement.FAILED:
        _log(f"orphan sweep: {stem} could not be moved ({done.cause}); left in place")
    return done.retired


def _quarantine_orphan(rfile, tid: str, reason: str, generation) -> bool:
    """Never replaces prior quarantined evidence, under collision."""
    return _retire_orphan(rfile, UNDELIVERABLE_RESULTS_DIR, f"{tid}.{reason}.{int(time.time())}",
                          generation)


def _relay_orphan(tid: str, inflight: "set[str]") -> "bool | None":
    """A result outside the in-flight set that answers a relay ask: True once its id is back
    in flight, None while that cannot be told for a voice ask, False for any other result."""
    delivery = _delivery_tid(tid)
    if delivery is None:
        return None if _task_source(tid) == _VOICE_ASK_SOURCE else False
    relay = _relay_result(tid, _broker_tid(delivery))
    if relay and _track_durably(tid, inflight):
        _log(f"orphan sweep: {tid} answers a relay ask — back in flight for the drain, not handled here")
    return relay


def _keep_relay_results_in_flight(inflight: "set[str]") -> bool:
    """Put back in flight each live result a kept mark names, a re-ask's included, so the
    drain posts it under the relay rule. Its id leaves flight when the task is dropped as
    abandoned before the result lands, or when the ledger is lost; on the primary lane no
    other pass ever reads an `ask-…` result. True when an id was added."""
    marks = _load_ack_first()
    if not marks:
        return False
    aliases = _load_dedup_aliases() or {}
    added = False
    for broker_id, local in sorted(marks.items()):
        if not (_valid_tid(broker_id) and isinstance(local, str) and _valid_local_tid(local)):
            continue
        answers = {local} | {k for k, v in aliases.items() if v == local and _valid_local_tid(k)}
        for tid in sorted(answers - set(inflight)):
            if os.path.lexists(RESULTS_DIR / f"{tid}.txt") and _track_durably(tid, inflight):
                _log(f"result {tid}: a relay ask's result outside the in-flight set — back in flight")
                added = True
    return added


def _reconcile_orphan_results(inflight: "set[str]") -> None:
    global _last_orphan_sweep
    now = time.time()
    if now - _last_orphan_sweep < ORPHAN_SWEEP_EVERY_S:
        return
    _last_orphan_sweep = now
    _recover_disposing_claims()
    _sweep_orphan_result_labels(now)
    try:
        candidates = sorted(RESULTS_DIR.glob("task-*.txt"))
    except OSError:
        return
    for rfile in candidates:
        tid = rfile.stem
        if not _valid_local_tid(tid) or tid in inflight:
            continue
        # Before any orphan policy: a relay ask's result goes back in flight for the drain,
        # and waits while that cannot be told; it is never relabelled or quarantined here.
        if _relay_orphan(tid, inflight) is not False:
            continue
        if _result_held_for_its_task(tid, rfile):
            continue
        task = find_task_file(TASKS_DIR, tid) or _archived_task_file(tid)
        if task is not None:
            try:
                headers = local_task_protocol.parse_task_headers(
                    task.read_text(encoding="utf-8", errors="replace")).headers
            except OSError:
                _result_held_for_its_task(tid, rfile)
                continue
            # Cron completions belong to the local scheduler, not a gateway lease.
            # Leave their delivery and retirement to the local consumers.
            if headers.get("source") == "cron":
                continue
            if headers.get("source") == task_attempts.CONTROL_SOURCE:
                try:
                    _retire_orphan(rfile, _archive_dir(), tid, identity_of(rfile)[1])
                except OSError:
                    pass
                continue
        # One open decides every arm below, and only that generation is retired.
        try:
            data, generation = identity_of(rfile)
        except OSError:
            continue
        age = now - generation.mtime_ns / 1e9
        if age < ORPHAN_GRACE_S:
            continue                            # young: normal path may claim it
        if age > ORPHAN_MAX_AGE_S:
            # A minimum age alone lets an automatic pass replay an unbounded
            # historical backlog into live rooms; backfill must be deliberate.
            if _quarantine_orphan(rfile, tid, "too-old", generation):
                if tid not in _orphan_quarantine_logged:
                    _orphan_quarantine_logged.add(tid)
                    _log(f"orphan sweep: {tid} is {int(age)}s old (>{int(ORPHAN_MAX_AGE_S)}s) "
                         "— quarantined rather than replayed")
            continue
        # Delivered copy = double-write. NEVER re-deliver: the sweep would
        # post agent narration about having answered into the room.
        if _delivered_copy_exists(tid):
            _delivery = _delivery_tid(tid)
            raw = ready_body_of(data)
            if _delivery is None or raw is None:
                continue                        # ledger unreadable or not ready: a later sweep decides
            _item = _broker_tid(_delivery)
            if find_task_file(TASKS_DIR, tid) is not None and not _track_durably(tid, inflight):
                _log(f"orphan sweep: {tid} could not be saved as in flight; its reply stays "
                     "live for a later sweep")
                continue                        # the live reply is the only restart-durable trace
            _root = getattr(_delivery_core().backend, "root", None)
            if _root is not None and delivered_body_differs(_root, _item, raw):
                _quarantine_unsent(rfile, tid, _item, generation)
            elif _retire_orphan(rfile, _archive_dir(), f"{tid}-{int(now)}-late-duplicate",
                                generation):
                _log(f"orphan sweep: {tid} is a post-delivery duplicate — moved aside")
            if _settle_delivered(tid, _item, rfile, inflight):
                _save_inflight(inflight)
            continue
        # No task anywhere: nothing resolves a destination — quarantine,
        # never a labeled re-delivery (permanent sweep error otherwise).
        if task is None:
            if not _quarantine_orphan(rfile, tid, "no-task", generation):
                continue
            if tid not in _orphan_quarantine_logged:
                _orphan_quarantine_logged.add(tid)
                _log(f"orphan sweep: {tid} has no task file — quarantined")
            continue
        # Genuinely undelivered: ONE labeled attempt — at-least-once by
        # design; the label makes the rare duplicate self-explaining.
        raw = ready_body_of(data)
        if raw is None:
            continue                            # blank or a partial write: readable on a later pass
        delivery = _delivery_tid(tid)
        if delivery is None:
            continue                            # alias ledger unreadable: retry later
        mention = _owner_mention_disposition(tid, raw)
        if mention is None:
            continue
        # Recovery is still a delivery: the ordinary path's guard runs BEFORE
        # any marker is interpreted, so tier + suppression cannot be skipped.
        body, _withheld = ("[no-send]", None) if mention else _guarded_result_body(tid, raw, queued=True)
        if body is None:
            _log_backoff((tid, "orphan-guard-unavailable"),
                         f"orphan sweep: result guard unavailable for {tid} — leaving for retry: {_withheld}")
            continue
        if _withheld:
            _log(f"orphan sweep: withheld non-owner result for {tid}: {_withheld}")
        parsed = parse_markers(body, skip_after_channel=DELIVERY_SKIP_AFTER_CHANNEL)
        if [a for a in parsed.actions if a.kind == "attach"]:
            # Delivering without the files would silently drop them — park
            # for a human instead of composing a partial delivery.
            if _quarantine_orphan(rfile, tid, "has-attachments", generation):
                _log(f"orphan sweep: {tid} carries attachments — quarantined")
            continue
        skip = next((a for a in parsed.actions if a.kind == "skip"), None)
        if skip and skip.value == "deduped":
            # _dedup_plan reports or requeues when the holder delivered
            # nothing; posting here would retire the ask without that check.
            if _quarantine_orphan(rfile, tid, "deduped-orphan", generation):
                _log(f"orphan sweep: {tid} defers to its dedup holder — quarantined")
            continue
        if skip:
            # A suppression marker moves no data: the canonical close rides the
            # wire, not the sender's prose, and no_send gates delivery.
            labeled = _lease_close_body(skip)
        else:
            labeled = _RECOVERED_LABEL + parsed.body
            _r = next((a for a in parsed.actions if a.kind == "redirect"), None)
            if _r:
                labeled = f"[channel: {_r.value}]\n{labeled}"
        # Same outcome owner as the live drain: a 2xx {"ok": false} is a
        # refusal, and an unconfirmed close must keep its retryable result.
        _btid = _broker_tid(delivery)
        # Delivery may move the result; the id is restart-durable before anything can.
        if not _track_durably(tid, inflight):
            _log(f"orphan sweep: {tid} could not be saved as in flight; its result stays "
                 "live for a later sweep")
            continue
        if _deliver_result_payload(tid, _btid, labeled, no_send=bool(skip), result_file=rfile,
                                   generation=generation, dm_only=_dm_only(parsed)):
            _log(f"orphan sweep: recovered + gateway accepted {tid}; Matrix delivery unconfirmed")
            with _retiring(tid):  # the archive and the id's retirement are one step to a wake
                if _archive_result(rfile, tid, generation):
                    inflight.discard(tid)           # settled: the in-flight entry was only a marker
                    _save_inflight(inflight)
                    _forget_ack_first(_btid)
                continue
        _item = _effective_item_id(_delivery_core(), _btid, bool(skip))
        if _delivery_core().backend.is_terminal(_item):
            if _settle_delivered(tid, _btid, rfile, inflight):
                _save_inflight(inflight)        # disposed and logged by the delivery call
            continue
        inflight.discard(tid)                   # a retryable failure: the sweep tries again
        _save_inflight(inflight)
        _tries = _delivery_core().backend.attempts(_item)
        _log(f"orphan sweep: {tid} close not confirmed (attempt {_tries}) — will retry")


# ── MC1 per-workspace singleton (dual-poller guard) ─────────────────────────
# Exactly one gateway-bridge may poll a given workspace's relay bearer. A second
_LOCK_ROLE = f"gateway-bridge{_INST_SUFFIX}"  # per-instance: dual-poller guard stays per-gateway
_LOCK_WS = _STATE.parent  # _STATE = <workspace>/state (injected) or ~/.ag2-sparrow/state


_LOCK_STALE_S = _WS_STALE_SECONDS
# A loop pass (long poll + backoff + retries) can outlast the stale window, so
# the lock is refreshed off-loop; the loop only reads the verdict.
_LOCK_LOST = threading.Event()
_LOCK_HB_MUTEX = threading.Lock()
_POLL_BACKOFF_MAX_S = 60
NAMED_WAIT_MAX_S = 300.0


def _named_wait(e: urllib.error.HTTPError) -> "float | None":
    """The seconds a 429 asks to wait, from 1 to NAMED_WAIT_MAX_S; None when it names none."""
    named = str((e.headers or {}).get("Retry-After") or "").strip() if e.code == 429 else ""
    try:
        seconds = float(named) if named.isdecimal() else (
            email.utils.parsedate_to_datetime(named).timestamp() - time.time() if named else math.nan)
    except (ValueError, TypeError, OverflowError):
        return None
    return min(max(seconds, 1.0), NAMED_WAIT_MAX_S) if seconds == seconds else None


def _wait_out(seconds: float, why: str, poll_ok_ts: "float | None") -> None:
    """Sleep `seconds`, writing the status meanwhile: one that is not renewed reads as a stopped bridge."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        _stamp_loop_progress()
        _emit_gateway_status(False, error=why, backoff_s=math.ceil(left), poll_ok_ts=poll_ok_ts)
        time.sleep(min(left, 30.0))


# A relay that answers at once with nothing new would be asked again without a pause. AG2's own hold a poll, so there
# it is a fault and the pause may grow; the protocol lets any other relay answer at once, so there it stays short.
QUICK_EMPTY_MAX_S, QUICK_EMPTY_MAX_ELSEWHERE_S = 30, 2
# While new tasks have been arriving, the next one must not wait that long.
QUICK_EMPTY_BUSY_MAX_S, BUSY_FOR_S = 5, 600.0
QUICK_POLLS_TOLD = 10           # in a row, before the status says so: a few prove nothing
_SERVED_KEPT = 4096
_QUICK_POLLS: dict = {}


def _reset_quick_polls() -> None:
    _QUICK_POLLS.update(pause=0, count=0, since=None, new_at=-math.inf, served={})


_reset_quick_polls()


def _served_run(task: dict) -> tuple:
    return _served_key(task), str(task.get("execution_generation"))


def _brought_news(tasks: list) -> bool:
    """Whether a poll brought a task, or a run of one, that none before it did: a task that only comes back is none.
    Counts how often each was served."""
    served, new = _QUICK_POLLS["served"], False
    for task in tasks:
        key = _served_run(task)
        new |= key not in served
        served[key] = served.pop(key, 0) + 1
    while len(served) > _SERVED_KEPT:
        del served[next(iter(served))]
    return new


# "At once" for an answer with nothing new, whatever wait was asked: the relay holds a poll for about 30 s.
AT_ONCE_S = 5.0


def _quick_empty_pause(news: bool, elapsed: float, asked: float, now: float) -> float:
    """How long to wait before the next poll, given whether this one, which took `elapsed` of the `asked` seconds,
    brought news: 0 for anything new and for a poll the relay held, as it does whenever nothing is wrong; else a
    little longer each time."""
    q = _QUICK_POLLS
    if news:
        q["new_at"] = now
    elif elapsed < min(asked / 2, AT_ONCE_S):
        most = (QUICK_EMPTY_MAX_ELSEWHERE_S if not _empty_is_lost()
                else QUICK_EMPTY_BUSY_MAX_S if now - q["new_at"] < BUSY_FOR_S else QUICK_EMPTY_MAX_S)
        q.update(pause=min(q["pause"] * 2 or 1, most), count=q["count"] + 1, since=q["since"] or int(time.time()))
        return q["pause"]
    q.update(pause=0, count=0, since=None)
    return 0


def _quick_polls_told() -> "dict | None":
    """For the status: the run of answers that came at once with nothing new, on a relay that should hold a poll."""
    q = _QUICK_POLLS
    return {"count": q["count"], "since": q["since"]} if q["count"] >= QUICK_POLLS_TOLD and _empty_is_lost() else None
# Typical worst case for one pass (a queued retry backlog can exceed it): the
# long poll at its timeout, the largest backoff and two requests, doubled.
_LOCK_PASS_MAX_S = 2 * (POLL_READ_TIMEOUT_S + _POLL_BACKOFF_MAX_S + 2 * _REQ_TIMEOUT_S)
_LOOP_TICK = {"at": time.monotonic()}


def _stamp_loop_progress() -> None:
    _LOOP_TICK["at"] = time.monotonic()


def _lock_on() -> bool:
    return os.environ.get("SUTANDO_BRIDGE_LOCK", "1") != "0"


def _release_singleton() -> None:
    if not _lock_on():
        return
    # The ORDER is the invariant, not the registration order of two atexit hooks
    # (atexit runs them in reverse, so that ordering released the lock first).
    _OWNERSHIP_RELINQUISHED.set()
    if not _join_push_thread():
        # Still in flight, and the request cannot be recalled. Holding the lock
        # costs a successor the stale window; releasing costs it its card.
        _log("singleton: a publication is still in flight — holding the lock so "
             "a successor waits for it to go stale instead of having its "
             "advertisement overwritten by this generation")
        try:
            _ws_retain(_LOCK_ROLE, _LOCK_WS)  # else our dead pid gets it reaped at once
        except Exception as e:
            _log(f"singleton: retain failed ({diagnostics.describe(e)}) — the held lock can be reaped once this pid exits")
        return
    # Identity first: a successor that takes the freed poller lock then finds the identity free too.
    try:
        identity_lock.release(_IDENTITY_LOCK["name"])
    except Exception:  # noqa: BLE001 — a dead pid's lock is reaped by the next bridge
        pass
    try:
        _ws_release(_LOCK_ROLE, _LOCK_WS)
    except Exception:
        pass


AUTH_REJECTED = "auth rejected"
_IDENTITY_LOCK = {"name": ""}    # the host-wide lock of the agent this bridge polls as, once held
# A live bridge for this agent, found once the agent was known: stand down, as at the start, not restart.
_IDENTITY_TAKEN = threading.Event()
STAND_DOWN_EXIT_CODE = 75


def _acquire_identity() -> bool:
    """False → another live bridge on this host already polls as this agent (from another folder or
    install), so this one must not. True when the lock is held, or cannot be known yet (fail-open)."""
    if not _lock_on() or _IDENTITY_LOCK["name"]:
        return True
    try:
        verdict, name, holder = identity_lock.take(_reenroll_identity(), URL, stale_seconds=_LOCK_STALE_S,
                                                   declares={"serving": str(_LOCK_WS), **_hook_pass_declares()})
    except Exception as e:  # noqa: BLE001 — fail-open, as the workspace lock is
        _log(f"identity lock: acquire error ({diagnostics.describe(e)}) — proceeding without it")
        return True
    if verdict == identity_lock.TAKEN:
        words = identity_lock.taken_words(holder)
        _log(f"identity lock: {words}")
        _emit_gateway_status(False, error=words)
        return False
    if verdict == identity_lock.HELD:
        _IDENTITY_LOCK["name"] = name
        _log("identity lock: acquired (one bridge per agent on this computer)")
    return True


def _heartbeat_identity() -> bool:
    """Take the identity lock once the agent is known, then keep it fresh. False → another bridge has it."""
    try:
        if not _IDENTITY_LOCK["name"]:
            if _acquire_identity():
                return True
            _IDENTITY_TAKEN.set()
            return False
        if identity_lock.beat(_IDENTITY_LOCK["name"]):
            return True
    except Exception:  # noqa: BLE001 — fail-open
        return True
    _log("identity lock: lost to another bridge for this agent — exiting to avoid dual-poll")
    return False


def _heartbeat_singleton() -> bool:
    """Refresh the poller lock. Returns False ONLY when we have definitively LOST
    ownership — a replacement reaped our lock after we were deemed stale (the
    stale-takeover race). The caller MUST stop polling on False, or the reaped
    process and the new owner both pull the same relay bearer (the dual-poll this
    slice closes). Fail-open on everything else (lock disabled / heartbeat error
    → True) so a lock bug never wedges task delivery."""
    if not _lock_on():
        return True
    with _LOCK_HB_MUTEX:
        try:
            held = bool(_ws_heartbeat(_LOCK_ROLE, _LOCK_WS))
        except Exception:
            return True
        if held and not _heartbeat_identity():
            held = False
        if not held:
            _LOCK_LOST.set()
        return held


def _lock_heartbeat_loop() -> None:
    """Refresh the lock only while the main loop keeps making passes. A loop
    stuck past the pass bound is a hung holder, and the lock must go stale for
    it exactly as it did when the loop refreshed the lock itself."""
    interval = max(0.5, _LOCK_STALE_S / 3)
    stalled = False
    while not _OWNERSHIP_RELINQUISHED.wait(interval):
        idle = time.monotonic() - _LOOP_TICK["at"]
        if idle > _LOCK_PASS_MAX_S:
            if not stalled:
                stalled = True
                _log(f"singleton: main loop has made no progress for {idle:.0f}s "
                     f"(bound {_LOCK_PASS_MAX_S:.0f}s) — letting the lock go stale "
                     "so a successor can take over")
            continue
        stalled = False
        if not _heartbeat_singleton():
            return


def _start_lock_heartbeat() -> None:
    _stamp_loop_progress()
    if _lock_on():
        threading.Thread(target=_lock_heartbeat_loop, name="sparrow-lock-heartbeat",
                         daemon=True).start()


# Not 0 (a supervisor reads it as a deliberate stop) and not 75 (stand-down): restart me.
LOCK_LOST_EXIT_CODE = 70
# Exit hooks wait on flocks and a push join; past this the process ends without them.
_EXIT_HOOKS_BOUND_S = 30.0


def _exit_bounded(code: int) -> None:
    """sys.exit(code), but no hung exit hook or interpreter shutdown can hold the process open."""
    # The deadline does no I/O: a full output pipe must not block the forced exit.
    t = threading.Timer(_EXIT_HOOKS_BOUND_S, os._exit, args=(code,))
    t.daemon = True
    t.start()
    _log(f"exiting {code}; forced after {_EXIT_HOOKS_BOUND_S:g}s if an exit hook or shutdown hangs")
    sys.exit(code)


def _exit_on_signal(signum, _frame) -> None:
    """Exit 0 as before, but say which signal ended the process."""
    line = f"[remote-gateway-bridge] received {signal.Signals(signum).name} — exiting"
    # Each sink on its own: a signal that lands inside print makes the next
    # print raise, and that must cost neither the file line nor the exit.
    try:
        _append_log_file(line)
    except Exception:  # noqa: BLE001
        pass
    try:
        print(line, flush=True)
    except Exception:  # noqa: BLE001 — the raw fd is reentrancy-safe
        try:
            os.write(1, (line + "\n").encode())
        except Exception:  # noqa: BLE001
            pass
    sys.exit(0)


def _lock_declares() -> dict:
    """What this drain states in its lock as it takes it: the proactive send-lock protocol it
    honours and its process start, so a reader judges the holder by its lock alone."""
    return {"send_lock": _delivery_destination.SEND_LOCK_PROTOCOL,
            "start": agent_identity.own_start(), **_hook_pass_declares()}


def _acquire_singleton() -> bool:
    """True → we hold the poller lock (or it is disabled / errored → fail-open).
    False → a live bridge already owns this workspace and the caller must NOT poll."""
    if not _lock_on():
        return True
    try:
        r = _ws_acquire(_LOCK_ROLE, _LOCK_WS, stale_seconds=_LOCK_STALE_S, declares=_lock_declares())
    except Exception as e:  # fail-open — never wedge task delivery on a lock bug
        _log(f"singleton: acquire error ({diagnostics.describe(e)}) — proceeding without lock")
        return True
    if r.status == "deferred":
        h = r.holder or {}
        _log(f"singleton: another live gateway-bridge owns this workspace "
             f"(host={h.get('host')} pid={h.get('pid')}) — exiting to avoid dual-poll")
        return False
    _LOCK_LOST.clear()
    atexit.register(_release_singleton)
    for _sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(_sig, _exit_on_signal)
        except Exception:
            pass  # non-main-thread or platform without the signal — atexit still covers exit
    _log(f"singleton: acquired workspace poller lock ({r.status})")
    return True


def _stand_down_if_asked() -> None:
    """Exit 75 (a supervising wrapper does not relaunch) when the host says this bridge must not run."""
    if STAND_DOWN_GATE is None:
        return
    try:
        reason = STAND_DOWN_GATE()
    except Exception as e:  # noqa: BLE001 — an unanswerable host keeps the bridge running
        _log(f"stand-down check failed ({diagnostics.describe(e)}) — running")
        return
    if reason:
        _log(f"standing down: {reason}")
        sys.exit(75)


def _settle_proactive_room() -> None:
    """Ask the host whether this bridge keeps PROACTIVE_ROOM now that it holds the lease."""
    global PROACTIVE_ROOM
    if not PROACTIVE_ROOM or PROACTIVE_ROOM_KEEP is None:
        return
    try:
        keep = PROACTIVE_ROOM_KEEP()
    except Exception as e:  # noqa: BLE001 — the room stays as launched
        _log(f"proactive room: keep check failed ({diagnostics.describe(e)}) — keeping it")
        return
    if not keep:
        PROACTIVE_ROOM = ""
        _log("proactive room: another bridge is primary — this one carries no proactive room")


def _react_sender(timeout: int = 10):
    """The 👀 receipt's room-verb call. Lives here because the room-verb
    endpoint surface is frozen to this adapter edge, not to sparrow modules."""
    def _react(room_id, message_id, key) -> None:
        # safe="" — the default safe="/" would split a room id containing "/"
        # across path segments and misroute the react.
        safe_room = urllib.parse.quote(str(room_id), safe="")
        _req("POST", f"/v1/rooms/{safe_room}/react",
             {"event_id": message_id, "key": key}, timeout=timeout)
    return _react


def _maybe_start_event_channel() -> None:
    """AWP P0: start the persistent Workspace-Event channel in its OWN daemon
    thread, ISOLATED from task delivery. Opt-in (SPARROW_EVENTS truthy) and
    fully guarded — any startup failure is logged and swallowed so it can NEVER
    affect task polling. Off by default = zero change to existing deployments;
    the task loop below is untouched whether this runs or not."""
    global _EVENT_CHANNEL
    if str(os.environ.get("SPARROW_EVENTS", "")).strip().lower() not in ("1", "true", "yes", "on"):
        return
    try:
        from .event_inbox import EventInbox
        from .event_channel import EventChannel
        inbox = EventInbox(str(_STATE / "event-inbox.db"))
        ch = EventChannel(inbox, URL, _AUTH_HEADERS, log=_log,
                          auth_retry=bool(TOKEN_FILE))
        threading.Thread(target=ch.run, name="sparrow-event-channel", daemon=True).start()
        _EVENT_CHANNEL = ch
        # P1: drain the inbox into the Core's attention (taskify → tasks/) on a
        # timer, in ITS OWN daemon thread, fully guarded — task delivery unaffected.
        from .event_consumer import EventConsumer, TaskifyHandler
        handler = TaskifyHandler(str(TASKS_DIR), os.environ.get("AGENT_MXID"), log=_log)
        # Human-action bridge (v1 steps 2+3): when an owner + room are configured,
        # route the owner's answers to pending actions BEFORE taskify sees them,
        poster = None
        ha_owner = os.environ.get("SPARROW_HA_OWNER")
        ha_room = os.environ.get("SPARROW_HA_ROOM")
        claimants = []
        if ha_owner:
            from .human_action import ActionStore, CardPoster, DecisionHandler
            store = ActionStore(str(_STATE / "human-actions"))
            claimants.append(DecisionHandler(store, ha_owner, log=_log))
        # HITL card clicks ride owner-only claimants ahead of taskify; their owner falls
        # back to the registry (_hitl_owner), so they are wired whether or not ha_owner is set.
        claimants.append(_ClaudeLocalClicks(ha_owner or None, log=_log))
        probe = _hitl_reply_handler("", log=_log)
        if probe is not None:
            claimants.append(_HitlClicks(probe, log=_log))
        if claimants:
            from .human_action import HandlerChain
            handler = HandlerChain(claimants + [handler])
        if ha_owner and ha_room:
            poster = CardPoster(store, _post_room_op, ha_room, log=_log,
                                include_a2ui=os.environ.get("SPARROW_HA_A2UI", "")
                                .strip().lower() in ("1", "true", "yes", "on"))
        # 👀 receipt: OPT-IN because it scopes by room_id alone, so default-on
        # would react in shared rooms. Wrapped OUTERMOST, chain-transparent.
        if (str(os.environ.get("SPARROW_OBSERVE_REACT", "")).strip().lower()
                in ("1", "true", "yes", "on")):
            mxid = os.environ.get("AGENT_MXID") or os.environ.get("AGENT_ID")
            if mxid:
                from .default_observer import ReactObserverHandler
                handler = ReactObserverHandler(handler, _react_sender(), mxid,
                                               log=_log)
            else:
                _log("react-observer: AGENT_MXID/AGENT_ID unset — observed-receipt off")
        consumer = EventConsumer(inbox, handler)

        def _drain_loop():
            while True:
                try:
                    consumer.drain()
                    if poster is not None:
                        poster.sweep()
                except Exception as e:  # noqa: BLE001 — drain must never break anything
                    _log(f"event drain error (isolated): {diagnostics.describe(e)}")
                time.sleep(2.0)
        threading.Thread(target=_drain_loop, name="sparrow-event-drain", daemon=True).start()
        _log("event channel + consumer started (SPARROW_EVENTS enabled) — isolated "
             "daemon threads, task delivery unaffected")
    except Exception as e:  # noqa: BLE001 — event startup must NEVER break tasks
        _log(f"event channel start failed (task delivery unaffected): {diagnostics.describe(e)}")


AGENT_CARD_SWEEP_S = 2.0


def _start_agent_cards() -> None:
    """Post the agent panel cards this agent's connector queued (connector_cards), on a daemon
    thread of its own: a card that cannot be posted never touches task delivery."""
    try:
        from .connector_cards import Poster
        poster = Poster(_STATE, lambda payload: _post_room_op(payload), log=_log)
    except Exception as e:  # noqa: BLE001 - cards are additive
        _log(f"agent-card: sweep not started: {diagnostics.describe(e)}")
        return

    # Its own timer, never time.sleep: the poll loop's stall accounting counts every sleep it sees.
    idle = threading.Event()

    def _loop():
        while not idle.wait(AGENT_CARD_SWEEP_S):
            try:
                poster.sweep()
            except Exception as e:  # noqa: BLE001 - one bad sweep is not the last
                _log(f"agent-card: sweep error (isolated): {diagnostics.describe(e)}")
    threading.Thread(target=_loop, name="sparrow-agent-cards", daemon=True).start()


def _poll_timeout_is_empty(last_ok: float, now: float,
                           grace: float = POLL_TIMEOUT_GRACE_S) -> bool:
    """Whether a long-poll read timeout should be read as `{"tasks": []}`.

    False once no poll has succeeded within `grace`, so a wedged relay still
    reaches the outage path instead of looping quietly forever.
    """
    return (now - last_ok) <= grace


# A relay that holds every task poll past the read timeout while answering the
# rest is a stuck session; every request already opens a new connection.
STUCK_POLL_TIMEOUTS = 5
# Shortest streak that can be judged stuck: N polls, each held to the read timeout.
STUCK_POLL_DETECTION_WINDOW_S = STUCK_POLL_TIMEOUTS * POLL_READ_TIMEOUT_S
STUCK_POLL_RECOVERY_INTERVAL_S = 600
# A live relay answers a heartbeat at least once per pass: one held poll, one
# back-off and one heartbeat interval. An older success says nothing about now.
STUCK_POLL_OTHER_OK_WITHIN_S = POLL_READ_TIMEOUT_S + _POLL_BACKOFF_MAX_S + HEARTBEAT_INTERVAL
# A restart stamp further ahead than this is a clock that moved back, not a restart.
_STUCK_POLL_CLOCK_SKEW_S = 60
# The stall exit's code and restart-owner gate: one relaunch contract for both exits.
STUCK_POLL_EXIT_CODE = POLL_STALL_EXIT_CODE
_POLL_TIMED_OUT = "poll timed out: the relay held the task poll past the read timeout"
_POLL_STREAK = {"timeouts": 0, "since": None, "stuck_since": None, "held_logged": False,
                "stamp_logged": False, "unrecorded_logged": False, "unowned_logged": False}
# When this process first found the restart stamp unreadable; one hold per episode.
_BAD_STAMP = {"seen_at": None}


def _poll_streak_reset() -> None:
    if _POLL_STREAK["stuck_since"] is not None:
        _log(f"stuck relay poll cleared after {_POLL_STREAK['timeouts']} timeouts")
    _POLL_STREAK.update(timeouts=0, since=None, stuck_since=None, held_logged=False,
                        stamp_logged=False, unrecorded_logged=False, unowned_logged=False)


def _log_stamp_once(msg: str) -> None:
    if not _POLL_STREAK["stamp_logged"]:
        _POLL_STREAK["stamp_logged"] = True
        _log(f"stuck relay poll: {msg}")


def _write_stuck_stamp(now: float) -> bool:
    try:
        written = _durable_write(STUCK_POLL_RECOVERY_FILE, json.dumps({"at": int(now)}))
    except Exception:  # noqa: BLE001 — a state write must never break the poll loop
        return False
    if written:
        _BAD_STAMP["seen_at"] = None
    return written


def _last_stuck_recovery(now: float) -> "float | None":
    """When the last stuck-poll restart ran, or None when none did. An unreadable
    stamp counts as a restart when first seen, so it holds for one interval only."""
    try:
        at = json.loads(STUCK_POLL_RECOVERY_FILE.read_text())["at"]
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not abs(at) < float("inf"):
            raise ValueError(f"bad stamp {at!r}")
    except FileNotFoundError:
        _BAD_STAMP["seen_at"] = None
        return None
    except (OSError, ValueError, TypeError, KeyError) as e:
        if _BAD_STAMP["seen_at"] is None:
            _log(f"stuck relay poll: restart stamp unreadable ({type(e).__name__}) — holding "
                 f"the next restart for {STUCK_POLL_RECOVERY_INTERVAL_S}s")
            _write_stuck_stamp(now)
            _BAD_STAMP["seen_at"] = now
        return _BAD_STAMP["seen_at"]
    _BAD_STAMP["seen_at"] = None
    if at > now + _STUCK_POLL_CLOCK_SKEW_S:
        _log_stamp_once(f"restart stamp is {int(at - now)}s in the future (clock moved back) "
                        "— ignoring it")
        return None
    return float(at)


def _stuck_poll_restart_due(now: float) -> bool:
    """Count one timed-out task poll; True when the bridge should exit and be
    relaunched, which happens at most once per STUCK_POLL_RECOVERY_INTERVAL_S."""
    s = _POLL_STREAK
    if not s["timeouts"]:
        s["since"] = now
    s["timeouts"] += 1
    other_ok = _LAST_REQ_OK["at"]
    if (s["timeouts"] < STUCK_POLL_TIMEOUTS or other_ok <= s["since"]
            or now - other_ok > STUCK_POLL_OTHER_OK_WITHIN_S):
        s["stuck_since"] = None  # the rest stopped answering too: an outage, not a stuck poll
        return False
    if s["stuck_since"] is None:
        s["stuck_since"] = now
        _log(f"stuck relay poll: {s['timeouts']} consecutive task polls timed out while "
             f"other requests to {_redact_url(URL)} succeed — the relay is not serving this agent")
    if not POLL_STALL_RESTART_OWNER:
        if not s["unowned_logged"]:
            s["unowned_logged"] = True
            _log("stuck relay poll: no restart owner declared (SUTANDO_BRIDGE_RESTART_OWNER "
                 "unset) — staying up, since nothing would relaunch this lane")
        return False
    last = _last_stuck_recovery(now)
    if last is not None and now - last < STUCK_POLL_RECOVERY_INTERVAL_S:
        if not s["held_logged"]:
            s["held_logged"] = True
            _log(f"stuck relay poll: the last restart was {int(now - last)}s ago — next one "
                 f"allowed in {int(STUCK_POLL_RECOVERY_INTERVAL_S - (now - last))}s")
        return False
    # The stamp is what bounds the restarts; unwritten, restarting could loop.
    if not _write_stuck_stamp(now):
        if not s["unrecorded_logged"]:
            s["unrecorded_logged"] = True
            _log("stuck relay poll: could not record the restart — staying up")
        return False
    return True


# Set once a stuck-poll exit has begun: the loop then only waits for the outbound worker.
_STUCK_EXIT_PENDING = False
# Set when that exit may proceed: main() returns the code so run() exits through _exit_bounded.
_STUCK_EXIT_READY = False


def _on_poll_timeout(inflight: set[str], before_exit: Callable[[], bool]) -> bool:
    """Count one held task poll; mark the exit ready once that makes a stuck session.
    True while the exit waits or is ready: the caller must skip the beat."""
    global _STUCK_EXIT_PENDING, _STUCK_EXIT_READY
    if not _STUCK_EXIT_PENDING:
        if not _stuck_poll_restart_due(time.time()):
            return False
        _STUCK_EXIT_PENDING = True
        _emit_gateway_status(False, error="stuck relay poll — restarting the bridge")
    if not before_exit():
        _log("stuck relay poll: exit held — the outbound worker is still finishing a send")
        return True
    _save_inflight(inflight)  # claimed tasks reload from it on start
    _log(f"stuck relay poll: exiting {STUCK_POLL_EXIT_CODE} so {POLL_STALL_RESTART_OWNER} "
         "relaunches the bridge")
    _STUCK_EXIT_READY = True
    return True


def _awake_note(wall_s: float, awake_s: float) -> str:
    """`, Ns of it awake` when the host slept through a poll gap, else "": time.time() counts a
    sleeping Mac's hours, time.monotonic() does not, and the gap alone cannot tell the two apart."""
    return f", {int(awake_s)}s of it awake" if wall_s - awake_s >= _ASLEEP_NOTE_MIN_S else ""


# Below this, wall and monotonic readings differ only by clock noise, not by a sleep.
_ASLEEP_NOTE_MIN_S = 30


def _poll_stalled(last_ok: float, now: float,
                  limit: float = POLL_STALL_EXIT_S) -> bool:
    """Whether the poll loop has gone `limit` seconds without a success."""
    return limit > 0 and (now - last_ok) > limit


_STALL_REPORTED_FOR: float | None = None
# Set once the stall exit has stopped the outbound worker: from then on the loop
# only waits for that stop, because a resumed poll would run with no outbound worker.
_STALL_EXIT_PENDING = False
# Set when that exit may proceed: main() returns the code so run() exits through _exit_bounded.
_STALL_EXIT_READY = False


def _worker_stop_budget_s() -> float:
    """One join's wait: a full in-flight request plus the worker's scan slack."""
    return _OUTBOUND_SEND_TIMEOUT_S + OUTBOUND_SCAN_S * 3 + 5


def _stop_background_workers(outbound_thread, results_watcher) -> bool:
    """Stop and join the outbound worker; True only once it has actually stopped.

    Exiting while it is mid-send strands its claim, and the next process resends it.
    The results watcher is only a wake-up doorbell, so its join is best-effort.
    """
    _OUTBOUND_STOP.set(); _OUTBOUND_WAKE.set()
    outbound_thread.join(timeout=_worker_stop_budget_s())
    if results_watcher is not None:
        results_watcher.join(timeout=5)
    return not outbound_thread.is_alive()


def _abort_if_poll_stalled(anchor: float,
                           before_exit: Callable[[], bool] | None = None) -> bool:
    """Record a wedged-but-alive bridge, and exit only if something restarts us.

    `anchor` is a `time.monotonic()` reading: wall time would count a sleeping Mac
    as a stall. The exit is armed only when a restart owner is declared, since an
    unsupervised lane that exits stays down; the status sidecar records it either way.
    `before_exit` stops the workers and reports whether they stopped; until they
    have, this returns True and the caller must skip the beat rather than poll.
    True also once the exit is ready, which main() turns into the returned code.
    """
    global _STALL_REPORTED_FOR, _STALL_EXIT_PENDING, _STALL_EXIT_READY
    now = time.monotonic()
    # Pass the limit explicitly: the parameter default binds at def time,
    # so a reconfigured module global would otherwise never be read.
    if not _STALL_EXIT_PENDING and not _poll_stalled(anchor, now, POLL_STALL_EXIT_S):
        return False
    stalled_s = int(now - anchor)
    if not POLL_STALL_RESTART_OWNER:
        # Once per stall episode, not once per poll: the loop calls this on every
        # iteration and the sidecar is a file write.
        if _STALL_REPORTED_FOR != anchor:
            _STALL_REPORTED_FOR = anchor
            _emit_gateway_status(False, error=(
                f"stalled: no successful poll in {stalled_s}s (limit "
                f"{POLL_STALL_EXIT_S:g}s); retrying -- no restart owner declared, "
                "so exiting would end this lane"))
            _log(f"WARN: no successful poll in {stalled_s}s and no restart owner "
                 "(SUTANDO_BRIDGE_RESTART_OWNER unset) -- continuing to retry")
        return False
    if not _STALL_EXIT_PENDING:
        _STALL_EXIT_PENDING = True
        _emit_gateway_status(False, error=f"stalled: no successful poll in {stalled_s}s")
        # sys.exit's message reaches only stderr; the bridge log is where the backoff
        # lines that preceded this live, so the stall must be stated there too.
        _log(f"stalled: no successful poll in {stalled_s}s (limit {POLL_STALL_EXIT_S:g}s) "
             f"while the process stayed alive -- exiting so {POLL_STALL_RESTART_OWNER} restarts it")
    if before_exit is not None and not before_exit():
        _log("stall exit held: the outbound worker is still finishing a send -- "
             "waiting for it to stop before exiting, without polling")
        return True
    print(f"FATAL: no successful poll in {stalled_s}s (limit {POLL_STALL_EXIT_S:g}s) "
          f"-- exiting so {POLL_STALL_RESTART_OWNER} restarts the bridge.", file=sys.stderr)
    _STALL_EXIT_READY = True
    return True


def _once_budget(raw: "str | None") -> float:
    """REMOTE_TASK_ONCE_S: seconds for one bounded pass instead of the loop; 0 (unset, bad) is the loop."""
    try:
        value = float(raw or 0)
    except ValueError:
        return 0.0
    return min(value, ONCE_BUDGET_MAX_S) if math.isfinite(value) and value > 0 else 0.0


# A host that reaps long-running processes (Hatch) runs one pass from its frequent hook instead.
ONCE_BUDGET_MAX_S = 20.0
ONCE_BUDGET_S = _once_budget(os.environ.get("REMOTE_TASK_ONCE_S"))
# The pass's tail kept for the outbound drain; the poll leaves ONCE_ACK_RESERVE_S of intake for acks.
ONCE_DRAIN_RESERVE_S = 1.5
ONCE_ACK_RESERVE_S = 1.0
# The end of the budget kept for the final save: the drain starts no send in it.
ONCE_SAVE_RESERVE_S = 0.5
# The part of a pass's remaining heartbeat time its health command may use.
PASS_HEALTH_SHARE = 0.5
HOOK_PASS_DECLARE = "hook_fetch"
# How long a starting bridge waits for a hook pass to let go of the locks before standing down.
HOOK_PASS_WAIT_S = 15.0
# A pass's heartbeat is sent at the loop's cadence, its time kept across passes in this stamp.
_PASS_HEARTBEAT_STAMP = _STATE / f"hook-pass-heartbeat{_INST_SUFFIX}"
# A pass whose poll timed out counts as connected while the relay answered a request this recently.
_PASS_ANSWERED_STAMP = _STATE / f"hook-pass-answered{_INST_SUFFIX}"
PASS_ANSWER_FRESH_S = 2 * HEARTBEAT_INTERVAL + 30
_PASS_ROUTING_STAMP = _STATE / f"hook-pass-routing{_INST_SUFFIX}"
PASS_ROUTING_S = 300.0


def _hook_pass_declares() -> dict:
    return {HOOK_PASS_DECLARE: True} if ONCE_BUDGET_S else {}


def _hook_pass_holds() -> bool:
    """A live one-pass fetch holds this install's poller lock or this agent's identity lock."""
    def live_pass(h) -> bool:
        return bool(h and h.get(HOOK_PASS_DECLARE) is True and workspace_lock.lease_is_live(h, _LOCK_STALE_S)
                    and not workspace_lock._holder_is_dead(h, workspace_lock._host_label()))
    try:
        if live_pass(workspace_lock.read_holder(_LOCK_ROLE, _LOCK_WS)):
            return True
        name = identity_lock.role(_reenroll_identity(), URL)
        return bool(name) and live_pass(workspace_lock.read_holder(name, identity_lock.place()))
    except Exception:  # noqa: BLE001 — unreadable: decided by the acquire, as before
        return False


def _take_locks(wait_s: float = HOOK_PASS_WAIT_S) -> bool:
    """Both locks, as main takes them. A long-running bridge that finds a hook pass holding either
    waits for it and tries both again, within `wait_s`; anything else stands down as before."""
    end = time.monotonic() + wait_s
    said = False
    while True:
        if _acquire_singleton() and _acquire_identity():
            return True
        if ONCE_BUDGET_S or not _lock_on() or time.monotonic() >= end:
            return False
        if not _hook_pass_holds():
            # The pass may have let go between the refused take and this read: one more take decides.
            return _acquire_singleton() and _acquire_identity()
        if not said:
            _log("a hook pass holds the poller or identity lock — waiting for it to finish")
            said = True
        time.sleep(0.25)


def _ownership_problem() -> str:
    """'' when this process really holds the poller lock and the identity lock; else why not (a lock
    error, an unknown identity or no per-install key, the kill switch). A one-pass bridge polls only on ''."""
    def holder_words(h) -> str:
        return f"pid {h.get('pid')} on {h.get('host')}" if isinstance(h, dict) else "no holder"
    try:
        if not _lock_on():
            return "the bridge locks are switched off (SUTANDO_BRIDGE_LOCK=0)"
        poller = workspace_lock.read_holder(_LOCK_ROLE, _LOCK_WS)
        if not workspace_lock._is_mine(poller):
            return f"the poller lock is not this pass's ({holder_words(poller)})"
        if not _IDENTITY_LOCK["name"]:
            known = bool(_reenroll_identity())
            return ("no identity lock: no per-install key to name it by" if known
                    else "no identity lock: this agent's identity is unknown")
        held = workspace_lock.read_holder(_IDENTITY_LOCK["name"], identity_lock.place())
        if not workspace_lock._is_mine(held):
            return f"the identity lock is not this pass's ({holder_words(held)})"
        return ""
    except Exception as e:  # noqa: BLE001 — unprovable ownership is no ownership here
        return f"the locks could not be read ({diagnostics.describe(e)})"


def _record_hook_pass(problem: str) -> None:
    """Write HOOK_PASS_STATUS_FILE: whether this pass stood down and why. Best-effort."""
    error = _one_line(gateway_credentials.redact_text(f"hook pass stood down: {problem}", URL)) if problem else None
    try:
        _durable_write(HOOK_PASS_STATUS_FILE, json.dumps(
            {"stood_down": bool(problem), "error": error, "ts": int(time.time()), "pid": os.getpid()}))
    except Exception:  # noqa: BLE001 — a status write never changes what the pass does
        pass


def _owns_both_locks() -> bool:
    return not _ownership_problem()


def _stamp_age(path: Path) -> float:
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return math.inf


def _touch(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError:
        pass


def _serve_once(budget_s: float) -> int:
    """One bounded pass, for a host hook that runs every few seconds where no long-running bridge
    survives: poll once, write and ack what is served, drain outbound once. The caller has proved it
    holds both locks; startup sweeps, the event channel, cards and watchers stay with a long-running
    bridge. Every relay request, media download and intake wait before the outbound drain ends by the
    intake deadline; the drain runs inline, so nothing outlives the pass's save."""
    began, start = time.time(), time.monotonic()
    intake_end = start + budget_s - ONCE_DRAIN_RESERVE_S
    _lane_identity()                       # reply reads the drain's lane while this pass runs
    atexit.register(_retract_own_lane)
    inflight: set[str] = _load_inflight()
    if _ATTEMPTS is not None and not _ATTEMPTS.take_ownership():
        _log("attempt ledger: ownership not taken — no attempt is recorded, served or settled until it is")
    rc, polled = 0, "failed"
    _PASS.update(deadline=intake_end, media_deadline=intake_end - ONCE_ACK_RESERVE_S)
    try:
        _advance_held_tasks(inflight)
        left = intake_end - ONCE_ACK_RESERVE_S - time.monotonic()
        if left >= 1:
            try:
                resp = _req("GET", _poll_path(max(1, int(left))),
                            timeout=POLL_READ_TIMEOUT_S, deadline=time.monotonic() + left)
                answered = True
            except (TimeoutError, socket.timeout):
                # Held past the window: nothing was served, and it is no evidence the relay answers.
                resp, answered = {"tasks": []}, False
            except (http.client.RemoteDisconnected, urllib.error.URLError) as e:
                # Closed with no answer (an upstream ends an empty hold so): nothing was served either.
                if not isinstance(getattr(e, "reason", e), http.client.RemoteDisconnected):
                    raise
                _log("hook pass: the poll was closed with no answer — read as an empty poll")
                _note_cut_poll(cut=False)
                resp, answered = {"tasks": []}, False
            answered_at = time.monotonic()
            tasks, fates = _receive_round(poll_owner.tasks(resp, _poll_task_list(resp)))
            dropped: list = []
            # The round's ack budget ends with the intake; what it cannot cover stays on the ledger.
            received_at = intake_end - ACK_RETRY_BUDGET_S
            for task in tasks:
                if task.get("ack_first") is True:
                    _isolated(task, _take_ack_first, task, inflight, fates, dropped, fates=fates)
            _take_served_round(tasks, inflight, [], fates, dropped, received_at)
            _retry_dropped_acks(dropped, received_at, fates)
            _reject_failed_takes(tasks, inflight, answered_at)
            _settle_round(fates)
            polled = "answered" if answered else "unanswered"
    except urllib.error.HTTPError as e:
        rc = 1
        _log(f"hook pass: poll HTTP {e.code}")
        signed_out = _sign_in_refused(e)
        # The loop's wording, so Hatch's health reads a refused token, not a network failure.
        _emit_gateway_status(False, error=f"{AUTH_REJECTED} HTTP {e.code}" if signed_out
                             else f"HTTP {e.code}")
    except (_PollAnomaly, *_NETWORK_ERRORS) as e:
        rc = 1
        _log(f"hook pass: poll failed ({diagnostics.describe(e)})")
        _emit_gateway_status(False, error=f"network: {diagnostics.describe(e)}")
    except Exception as e:  # noqa: BLE001 — the next pass starts clean
        rc = 1
        _log(f"hook pass: unexpected: {diagnostics.describe(e)}")
    finally:
        _PASS.update(deadline=None, media_deadline=None)
    # Checkpointed first: a slow heartbeat or a drain the hook's hard bound ends cannot cost the intake.
    _save_inflight(inflight)
    _pass_heartbeat(inflight, began, polled, start + budget_s - ONCE_SAVE_RESERVE_S)
    _pass_routing(inflight, start + budget_s - ONCE_SAVE_RESERVE_S)
    _PASS["outbound_deadline"] = start + budget_s - ONCE_SAVE_RESERVE_S
    try:
        _outbound_once(inflight)
    finally:
        _PASS["outbound_deadline"] = None
    _save_inflight(inflight)
    return rc


def _pass_heartbeat(inflight: "set[str]", began: float, polled: str, end: float) -> None:
    """The heartbeat at the loop's cadence, whatever the poll did, then the status: a poll that was
    not answered leaves last_ok_ts alone and reads as connected only on a recent answered request."""
    _PASS["deadline"] = end
    try:
        if _HEALTH_COMMAND and _stamp_age(_PASS_HEARTBEAT_STAMP) >= HEARTBEAT_INTERVAL:
            # Only a share of what is left, so the POST keeps the rest; a cut read sends no row.
            slot = min(health_command.TIMEOUT_S, (end - time.monotonic()) * PASS_HEALTH_SHARE)
            if slot > 0:
                _HEALTH_COMMAND.refresh(slot)
        if _stamp_age(_PASS_HEARTBEAT_STAMP) >= HEARTBEAT_INTERVAL and _post_heartbeat(inflight, force=True):
            _touch(_PASS_HEARTBEAT_STAMP)
            _touch(_PASS_ANSWERED_STAMP)
    except Exception as e:  # noqa: BLE001 — a failed heartbeat is retried next pass
        _log(f"hook pass: heartbeat failed ({diagnostics.describe(e)})")
    finally:
        _PASS["deadline"] = None
    if _LAST_REQ_OK["at"] >= began:
        _touch(_PASS_ANSWERED_STAMP)
    if polled == "answered":
        _emit_gateway_status(True, poll_ok_ts=time.time())
    elif polled == "unanswered":
        fresh = _stamp_age(_PASS_ANSWERED_STAMP) < PASS_ANSWER_FRESH_S
        _emit_gateway_status(fresh, error=None if fresh else _POLL_TIMED_OUT)


def _pass_routing(inflight: "set[str]", end: float) -> None:
    """Who the owner is, before a written answer enters delivery: read from the gateway while no record names one, at
    most every PASS_ROUTING_S, as this process ends with its pass."""
    if (not any((RESULTS_DIR / f"{tid}.txt").exists() for tid in inflight) or all(_verified_connection())
            or _stamp_age(_PASS_ROUTING_STAMP) < PASS_ROUTING_S):
        return
    _touch(_PASS_ROUTING_STAMP)
    _PASS["deadline"] = end
    try:
        refresh_routing()
    except Exception as e:  # noqa: BLE001 — asked again later; the answers go out without it
        _log(f"hook pass: the owner could not be read ({diagnostics.describe(e)})")
    finally:
        _PASS["deadline"] = None


def _outbound_once(inflight: "set[str]") -> None:
    """One outbound cycle, inline, its deliveries waited out: it ends before the pass saves and lets
    go of its locks. Past the pass's budget no new send starts (the rest stays queued); a send that
    overruns is ended with the process by the hook's hard bound, and the next pass recovers its claim."""
    _outbound_cycle(inflight, {})


def main() -> int | None:
    """Serve until the process must end; a returned code is one a supervisor should restart on."""
    # This process holds the gateway URL: nothing uncaught, in any thread, prints it raw.
    gateway_instance.install_scrubbing_excepthooks(lambda: URL)
    _escape_unprintable_output()
    if _FOUND.fatal:
        _emit_gateway_status(False, error=f"FATAL: {_FOUND.fatal}")
        if gateway_credential_sources.is_seat(os.environ):
            time.sleep(SEAT_FATAL_BACKOFF_S)
        sys.exit(f"FATAL: {_FOUND.fatal}")
    if not TOKEN:
        sys.exit("FATAL: set REMOTE_TASK_TOKEN (the onboarding string, or a bare secret with REMOTE_TASK_URL). "
                 "It is this agent's listener token from s.space: the agent's setup steps there issue it "
                 "(relay.token.issue on the agent's linked connection), or its owner gets one from the agent's "
                 "settings in s.space. Enter it in this listener's private environment, never in a chat.")
    if not URL and gateway_credential_sources.credentials_injected(os.environ) \
            and gateway_credential_sources.token_url_shaped(_RAW):
        sys.exit("FATAL: no gateway URL for this declared bridge — its vault token starts with a URL scheme but "
                 "has no url|secret separator. If it is a combined token that lost its '|', store it again under "
                 "its AG2_RELAY_TOKEN_<worker> vault key as 'https://<gateway>|<secret>'; if it is an opaque "
                 "bearer, store the agent's gateway URL under its AG2_RELAY_URL_<worker> key; "
                 "`python3 src/sparrow_agent_bridge.py --preflight` names both keys.")
    if not URL and gateway_credential_sources.credentials_injected(os.environ):
        # A declared bridge's environment URLs are stripped: only the owner's vault entries can supply it.
        sys.exit("FATAL: no gateway URL for this declared bridge — its vault token is a bare secret. Store the "
                 "agent's gateway URL under its AG2_RELAY_URL_<worker> vault key, or the combined "
                 "'https://<gateway>|<secret>' token under its AG2_RELAY_TOKEN_<worker> key; "
                 "`python3 src/sparrow_agent_bridge.py --preflight` names both keys.")
    if not URL:
        # A token that starts with a URL scheme but yielded no URL means the
        # url|secret separator was swallowed (e.g. a %7C survived decoding, or a
        _hint = (" — the token carries a gateway URL but the url|secret separator "
                 "looks missing/corrupted" if gateway_credential_sources.token_url_shaped(_RAW) else "")
        sys.exit("FATAL: no gateway URL — set REMOTE_TASK_URL, or use the combined "
                 f"'https://<gateway>|<secret>' onboarding token{_hint}.")
    _resolve_host_label()
    if not _take_locks():
        # A live bridge already polls this workspace, or polls as this agent from another: stand
        # down. 75 tells a supervising wrapper not to relaunch; a plain exit would loop it.
        sys.exit(STAND_DOWN_EXIT_CODE)
    _note_tasks_dir()                     # before anything here, or another service, makes it again
    if ONCE_BUDGET_S:
        problem = _ownership_problem()
        if problem:
            _log(f"hook pass: both locks are not provably held ({problem}) — standing down without polling")
            _record_hook_pass(problem)
            sys.exit(STAND_DOWN_EXIT_CODE)
        _record_hook_pass("")
        return _serve_once(ONCE_BUDGET_S) or None
    # Heartbeat first: the settle can wait on the connections record lock past the stale window.
    _start_lock_heartbeat()
    _start_archive_partition()
    card_input.sweep(_STATE)        # a card value a crash or a stop left behind goes at start, too
    _stand_down_if_asked()
    _settle_proactive_room()
    _lane_identity()  # published at start, so Hatch's fail-closed window is only startup
    atexit.register(_retract_own_lane)
    inflight: set[str] = _load_inflight()
    _recover_orphan_proactive()
    if _ATTEMPTS is not None and not _ATTEMPTS.take_ownership():
        _log("attempt ledger: ownership not taken — no attempt is recorded, served or settled until it is")
    _close_stale_turns(inflight)
    for sweep in (_retire_delivered_marks, _sweep_held_dir):
        try:
            sweep()
        except Exception as e:  # noqa: BLE001 — what a sweep leaves waits for the next start
            _log(f"{sweep.__name__} failed ({diagnostics.describe(e)}) — continuing")
    try:
        # Before the drain and the orphan sweep, so the body is back in flight under its id.
        _reclaim_parked_relay_results(inflight)
        _keep_relay_results_in_flight(inflight)
    except Exception as e:  # noqa: BLE001 — a parked result left behind waits for the next start
        _log(f"relay result reclaim failed ({diagnostics.describe(e)}) — continuing")
    abandoned_suspects: set[str] = set()
    _log(f"starting — gateway={_redact_url(URL)} provider={PROVIDER} tasks={TASKS_DIR} "
         f"(restored {len(inflight)} in-flight)")
    # Always name where the diagnostics live: after an incident this line is the
    # trailhead (a bare-launched bridge under default dirs writes status to
    _log(f"launched_via={_LAUNCHED_VIA} status={GATEWAY_STATUS_FILE}")
    if _LAUNCHED_VIA == "bare":
        _log(f"running unsupervised — output also logged to {_LOG_FILE}; "
             f"prefer launching through startup.sh for full diagnostics")
    backoff = 1
    poll_grace_since = time.time()
    poll_ok_awake = time.monotonic()  # poll_grace_since on the clock a host sleep does not advance
    last_poll_ok: float | None = None
    poll_failures = 0  # consecutive network failures; the next good poll resets it
    _reset_quick_polls()
    stall_anchor = time.monotonic()  # excludes system sleep on macOS, unlike time.time()
    _emit_gateway_status(False, error="starting — not yet connected")
    refresh_routing(force=True)  # the owner's DM comes from the gateway at connect, not from a pin
    _maybe_start_event_channel()  # additive/opt-in/isolated — never blocks the task loop
    _start_agent_cards()
    _results_watcher = _start_results_watcher()
    _outbound_thread = _start_outbound_worker(inflight)
    stop_workers = lambda: _stop_background_workers(_outbound_thread, _results_watcher)  # noqa: E731
    while True:
        _stamp_loop_progress()
        polled_ok = False  # a failure after this pass's good poll is not a lost connection
        try:
            # Checked before the watchdog, which would otherwise repeat its exit body.
            if _STALL_EXIT_READY:
                _save_inflight(inflight)  # claimed tasks reload from it on start
                return POLL_STALL_EXIT_CODE
            if _abort_if_poll_stalled(stall_anchor, stop_workers):
                continue
            if _STUCK_EXIT_READY:
                return STUCK_POLL_EXIT_CODE
            if _STUCK_EXIT_PENDING and _on_poll_timeout(inflight, stop_workers):
                continue
            if _LOCK_LOST.is_set() or not _heartbeat_singleton():
                # Lost the poller lock (reaped after being deemed stale). Stop
                # polling immediately so we don't dual-poll the relay bearer with
                _log("singleton: lost workspace poller lock (reaped after stale takeover) "
                     "— exiting to avoid dual-poll")
                if not _stop_background_workers(_outbound_thread, _results_watcher):
                    # The successor recovers a dead pid's claim and resends it, so a
                    # send in flight must finish here first; the next pass re-joins.
                    _log("singleton: outbound worker still finishing a send — "
                         "waiting for it to stop before exiting")
                    _LOCK_LOST.set()  # the next pass must come back here, never poll
                    continue
                # A relaunch would only find the same live bridge: tell the supervisor to leave it.
                return STAND_DOWN_EXIT_CODE if _IDENTITY_TAKEN.is_set() else LOCK_LOST_EXIT_CODE
            _post_heartbeat(inflight)
            _retry_withheld_reviews()
            # LAST of the beat's work, on a daemon thread: two optional 15 s
            # requests never delay the next task poll or a durable retry.
            _push_pool_advertisement()
            if _advance_held_tasks(inflight):   # a retried ack, or a publish after a restart
                wake_outbound()
            prev_ok, prev_ok_awake = poll_grace_since, poll_ok_awake
            _RESP_META.last = None
            asked, asked_at = _poll_wait(inflight), time.monotonic()
            try:
                # The whole poll is bounded, not each socket read: a body that drips held it open.
                resp = _req("GET", _poll_path(asked),
                            timeout=POLL_READ_TIMEOUT_S,
                            deadline=time.monotonic() + POLL_READ_TIMEOUT_S)
                last_poll_ok = poll_grace_since = time.time()
                stall_anchor = poll_ok_awake = time.monotonic()
                _poll_streak_reset()
                polled_ok = True
                # A completed poll remains evidence even if accepting its tasks fails.
                _emit_gateway_status(True, poll_ok_ts=last_poll_ok)
            except (TimeoutError, socket.timeout):
                # Read timeout only (URLError takes the outage path below).
                # socket.timeout only aliases TimeoutError on 3.10+, not 3.9.
                if _on_poll_timeout(inflight, stop_workers):  # may mark the exit ready
                    continue
                if not _poll_timeout_is_empty(poll_grace_since, time.time()):
                    raise
                _log(f"poll read timed out after {POLL_READ_TIMEOUT_S}s inside the "
                     f"{POLL_TIMEOUT_GRACE_S:g}s grace — treated as an empty poll")
                resp = {"tasks": []}
            except _NETWORK_ERRORS as e:
                if isinstance(e, http.client.RemoteDisconnected):
                    _note_cut_poll(cut=False)
                # Not a held poll. HTTPError is a URLError, so a poll answered 502 ends the
                # streak too: the relay answered the poll instead of holding it.
                _poll_streak_reset()
                raise
            received_at = time.monotonic()           # the dropped-ack retry budget runs from here
            answered = poll_grace_since != prev_ok   # a real answer, not the grace path
            if poll_failures and answered:
                _log(f"poll recovered after {poll_failures} failures, {int(poll_grace_since - prev_ok)}s"
                     f"{_awake_note(poll_grace_since - prev_ok, poll_ok_awake - prev_ok_awake)}")
                poll_failures = 0
            added = False
            pending_ack = []
            tasks, fates = _receive_round(poll_owner.tasks(resp, _poll_task_list(resp)))
            news = _brought_news(tasks)
            tasks = _without_repeats(tasks, fates)
            # Every task's first ack goes before any retry, so one bad link delays no sibling.
            dropped: list = []
            # First and on its own, so a slow task ahead cannot hold it past its delivery lease.
            for task in tasks:
                if task.get("ack_first") is True:
                    added |= _isolated(task, _take_ack_first, task, inflight, fates, dropped,
                                       fates=fates)
            added |= _take_served_round(tasks, inflight, pending_ack, fates, dropped, received_at)
            _retry_dropped_acks(dropped, received_at, fates)
            _settle_round(fates)
            if added:
                wake_outbound()          # a fresh task often precedes its ack round-trip
            _reject_failed_takes(tasks, inflight, received_at)
            abandoned_suspects = _reconcile_abandoned(inflight, abandoned_suspects)
            if _keep_relay_results_in_flight(inflight):
                wake_outbound()
            _reconcile_orphan_results(inflight)
            _reconcile_ledger(inflight)
            _retry_turn_closes(inflight)
            _post_heartbeat(inflight)
            # The pool's advertisement rides the same beat: push-on-change, never
            # raising, so a broker without the endpoints costs one deferred log.
            _push_pool_advertisement()
            backoff = 1  # healthy round-trip → reset backoff
            # A timed-out poll claims nothing: not connected, last_ok_ts stays at the last answer.
            _emit_gateway_status(answered and last_poll_ok is not None, poll_ok_ts=last_poll_ok,
                                 error=None if answered else _POLL_TIMED_OUT)
            pause = _quick_empty_pause(news, received_at - asked_at, asked, received_at) if answered else 0
            if pause:
                time.sleep(min(pause, _poll_wait(inflight)))  # never past a held task's next beat
        except urllib.error.HTTPError as e:
            if _sign_in_refused(e):
                if _recover_auth(e.code):
                    backoff = 1
                    # The wait was on a human, not a stall: resume with the same
                    # fresh anchor a newly started bridge gets.
                    stall_anchor = time.monotonic()
                    continue
                retired = _reenroll_state.get("credential") or {}
                _emit_gateway_status(False, error=retired.get("error") or f"{AUTH_REJECTED} HTTP {e.code}",
                                     poll_ok_ts=last_poll_ok)
                sys.exit(f"FATAL: gateway auth rejected (HTTP {e.code}) — check REMOTE_TASK_TOKEN.")
            _log(f"poll HTTP {e.code} — backing off {backoff}s")
            _emit_gateway_status(polled_ok, error=f"HTTP {e.code}", backoff_s=backoff, poll_ok_ts=last_poll_ok)
            named = _named_wait(e)
            if named is not None:
                _wait_out(named, f"HTTP {e.code}", last_poll_ok)
                continue
            time.sleep(backoff); backoff = min(backoff * 2, _POLL_BACKOFF_MAX_S)
        except _PollAnomaly:
            # Every anomaly is counted in its line; the log itself thins out a run of them.
            _log_backoff(("poll-anomaly",), f"{_POLL_ANOMALY_LINE} — backing off {backoff}s")
            _emit_gateway_status(False, error="poll answered without a task list", backoff_s=backoff,
                                 poll_ok_ts=last_poll_ok)
            time.sleep(backoff); backoff = min(backoff * 2, _POLL_BACKOFF_MAX_S)
        except _NETWORK_ERRORS as e:
            poll_failures += 1
            _log(f"poll network error: {diagnostics.describe(e)} — {poll_failures} consecutive, "
                 f"{int(time.time() - poll_grace_since)}s since last successful poll"
                 f"{_awake_note(time.time() - poll_grace_since, time.monotonic() - poll_ok_awake)} — "
                 f"backing off {backoff}s")
            _emit_gateway_status(polled_ok, error=f"network: {diagnostics.describe(e)}", backoff_s=backoff,
                                 poll_ok_ts=last_poll_ok)
            time.sleep(backoff); backoff = min(backoff * 2, _POLL_BACKOFF_MAX_S)
        except Exception as e:  # noqa: BLE001 — keep the loop alive
            _log(f"unexpected: {diagnostics.describe(e)} — backing off {backoff}s")
            _emit_gateway_status(polled_ok, error=f"unexpected: {diagnostics.describe(e)}", backoff_s=backoff,
                                 poll_ok_ts=last_poll_ok)
            time.sleep(backoff); backoff = min(backoff * 2, _POLL_BACKOFF_MAX_S)


def run() -> None:
    """Process entry: main(), then a bounded exit with the code it returned. A flag never starts the bridge, which
    has none; a plain word is another launcher's, whose command line this process still carries."""
    bridge_args.check(sys.argv, "Usage: python3 -m ag2_sparrow.remote_gateway_bridge\n\nStarts the listener for one agent; "
                      "the command for it is ag2-sparrow.", flags_only=True)
    code = main()
    if code:
        _exit_bounded(code)


if __name__ == "__main__":
    run()
