#!/usr/bin/env python3
"""remote-gateway-bridge.py — sutando loader for the canonical ag2-sparrow client.

Post-#2082 (option A live-switch): the transport implementation lives
canonically in packages/ag2-sparrow/ag2_sparrow/remote_gateway_bridge.py
(published to PyPI as ag2-sparrow). This file keeps the sutando entrypoint +
workspace wiring:

  1. inject sutando's workspace dirs (tasks/, results/, state/) via
     ``set_dirs()`` BEFORE the client module evaluates its import-time config;
  2. pin MEDIA_DIR to ``<workspace>/data/remote-media`` — the transport's
     standalone default is ``STATE_DIR/remote-media``, sutando's pre-switch
     location was under ``data/`` and must not move;
  3. register sutando's extra send-allowed roots (notes/docs/owner asset dirs)
     on top of the transport's result-dir-only default;
  4. execute the canonical module source in THIS module's namespace with
     ``__package__`` pinned, so the package's relative imports resolve and
     every existing loader of this file — startup.sh's ``python3 src/...``,
     runpy via the deprecated remote-relay-bridge name, and the mock-gateway
     test harness (which loads the file several times under different env and
     mutates module attributes) — sees exactly the same module-level API and
     import-time env parsing as the pre-switch monolith. A pool worker's declared
     Sparrow bridge (`sparrow_agent_bridge.py`) runs this file too, as its lane.

Revert: restore this file's previous revision from git (the pre-switch
monolith is the parent commit of the one introducing this shim). No other
consumer changes are needed either way.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parent
_REPO = _SRC.parent

if __name__ == "__main__":  # pragma: no cover — run by tests/bridge-start-args.test.py
    # A declared worker's bridge runs this file under its launcher's command line: only flags are refused.
    sys.path.insert(0, str(_SRC))
    import bridge_args
    bridge_args.check(sys.argv, "Usage: python3 src/remote-gateway-bridge.py\n\nStarts the gateway bridge. It takes no "
                      "arguments; its settings are environment variables (packages/ag2-sparrow/README.md).", flags_only=True)

# src/ first (workspace_default, util_paths), then the in-repo package root so
# ``import ag2_sparrow`` resolves without an install step (same code the PyPI
# dist ships; the in-repo copy is canonical for the live core).
for _p in (str(_SRC), str(_REPO / "packages" / "ag2-sparrow")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from proactive_routing import (BRIDGE_CHANNELS, body_target_channel, is_expired,  # noqa: E402
                               lane_claims_card, lane_claims_proactive, proactive_destination,
                               should_claim_proactive)
from workspace_default import resolve_workspace  # noqa: E402
import worker_lane  # noqa: E402
from util_paths import claude_home_path  # noqa: E402
from voice_room_membership import (CHECK_DIR_NAME, VERDICT_TTL_S,  # noqa: E402
                                   RoomMembershipVerifier, members_from_room_op)

WS = resolve_workspace()

from ag2_sparrow._dirs import set_dirs  # noqa: E402

# A converted worker's lane runs on that worker's own tasks/ and results/; every other lane on the shared ones.
_TASK_DIR, _RESULT_DIR, _OWN_DIRS = worker_lane.lane_dirs(WS, (os.environ.get("GATEWAY_INSTANCE") or "").strip())
set_dirs(task_dir=_TASK_DIR, result_dir=_RESULT_DIR, state_dir=WS / "state")

from task_envelope import stamp_text  # noqa: E402  (adapter-edge stamper)
from ag2_sparrow.local_task_protocol import set_task_stamper  # noqa: E402
set_task_stamper(stamp_text)
os.environ.setdefault("REMOTE_MEDIA_DIR", str(WS / "data" / "remote-media"))

from ag2_sparrow import send_allowlist as _send_allowlist  # noqa: E402

from policy.egress import attachment as _attachment_policy  # noqa: E402

# The transport ships only its result dir; the rest of the policy comes from its one owner.
# Membership guard: the test harness loads this file several times in one process.
for _root in _attachment_policy.gateway_send_roots(WS):
    if str(_root) not in _send_allowlist._EXTRA_ROOTS:
        _send_allowlist.register_extra_roots(_root)
# Module-qualified: the transport exec'd below defines its own is_owner_dm_sendable.
_send_allowlist.set_owner_dm_admit(lambda p, _ws=WS: _attachment_policy.is_owner_dm_sendable(p, _ws))

# Run the canonical client source in-place. exec (not import) is deliberate:
# module-level config (tier fail-closed parsing, URL/TOKEN, dirs) must
# re-evaluate on EVERY load of this file — the mock-gateway test harness loads
# it repeatedly under different env — and attribute reads/writes
# (``rtc._ack_disabled_until = 0.0``) must hit the same namespace the running code
# uses. A cached ``import ag2_sparrow.remote_gateway_bridge`` gives neither.
_IMPL = _REPO / "packages" / "ag2-sparrow" / "ag2_sparrow" / "remote_gateway_bridge.py"
_WORKER_LABEL_SCRIPT = (_REPO / "skills" / "worker-pool" / "scripts"
                        / "apply_profile_label_overrides.py")


def _sutando_apply_worker_label_overrides(labels: dict, config_version: int,
                                          profile_mxid: str) -> dict:
    """Hand validated owner labels to the optional worker-pool skill."""
    import json
    import subprocess

    result = subprocess.run(
        [sys.executable, str(_WORKER_LABEL_SCRIPT), "--workspace", str(WS),
         "--config-version", str(config_version), "--profile-mxid", profile_mxid],
        input=json.dumps(labels), text=True, capture_output=True, timeout=15,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"worker label apply failed (rc={result.returncode}): "
                           f"{result.stderr.strip()[:240]}")
    return json.loads(result.stdout)


# An install without worker-pool has no callback and makes no profile read.
_SUTANDO_WORKER_LABEL_APPLIER = (_sutando_apply_worker_label_overrides
                                 if _WORKER_LABEL_SCRIPT.is_file() else None)

def _sutando_core_recovery():
    """state/core-recovery.json through its one owner (src/core_recovery_state.py)."""
    import core_recovery_state
    return core_recovery_state.read(WS)


# The core's record rides the core's lanes' heartbeats; a pool worker's lane is not the core.
_SUTANDO_CORE_RECOVERY_READER = None if _OWN_DIRS else _sutando_core_recovery


_QUOTA_TRACKER_MANIFEST = _REPO / "skills" / "quota-tracker" / "manifest.json"


def _sutando_quota_status(scoped=False):
    """The core's quota block (src/quota_status.py); a Codex core has none."""
    import core_recovery_state
    import quota_status
    return quota_status.read(WS, runtime=core_recovery_state.recorded_runtime(WS), scoped=scoped)


_WORKER_FOLDER_SCRIPT = _REPO / "skills" / "worker-pool" / "scripts" / "worker_claude_folder.py"
_WORKER_FOLDER_MODULE: dict = {}


def _sutando_worker_has_own_folder(worker):
    """Whether the pool gave `worker` a Claude folder of its own; None when that cannot be told."""
    import importlib.util
    import core_limit_hold
    core = core_limit_hold.launch_config_dir()
    if not core or not _WORKER_FOLDER_SCRIPT.is_file():
        return None
    mod = _WORKER_FOLDER_MODULE.get("mod")
    if mod is None:
        spec = importlib.util.spec_from_file_location("_sutando_worker_claude_folder", _WORKER_FOLDER_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _WORKER_FOLDER_MODULE["mod"] = mod
    return mod.folder(core, worker).is_dir()


def _sutando_worker_quota_status(worker, scoped=False):
    """A reader of pool worker `worker`'s (identity, quota block), read together (quota_status.read_worker)."""
    import quota_status
    return lambda: quota_status.read_worker(WS, worker, _sutando_worker_has_own_folder, scoped=scoped)


def _sutando_quota_status_reader():
    """The debounced reader, or None; a broken quota module costs the block, never the start."""
    try:
        import skill_config
        if not skill_config.enabled("QUOTA_STATUS_PUBLISH", _QUOTA_TRACKER_MANIFEST):
            return None
        import quota_status
        scoped = skill_config.enabled("QUOTA_SCOPED_WEEKLY_PUBLISH", _QUOTA_TRACKER_MANIFEST)
        if not _OWN_DIRS:
            return quota_status.Debounced(lambda: _sutando_quota_status(scoped))
        import connections
        worker = connections.lane_worker((os.environ.get("GATEWAY_INSTANCE") or "").strip(), WS)
        if not worker:
            return None
        return quota_status.Debounced(_sutando_worker_quota_status(worker, scoped), keyed=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[remote-gateway-bridge] quota status off: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return None


# A pool worker's lane carries its own seat's quota, the core's lanes the core's; off without quota-tracker.
_SUTANDO_QUOTA_STATUS_READER = _sutando_quota_status_reader()


def _sutando_quota_state_reader():
    """A reader of why the lane has no quota block (quota_status.unknown), or None; off with the block."""
    try:
        import skill_config
        if not skill_config.enabled("QUOTA_STATUS_PUBLISH", _QUOTA_TRACKER_MANIFEST):
            return None
        import core_recovery_state
        import quota_status
        if not _OWN_DIRS:
            return lambda: quota_status.unknown(WS, runtime=core_recovery_state.recorded_runtime(WS), with_basis=True)
        import connections
        worker = connections.lane_worker((os.environ.get("GATEWAY_INSTANCE") or "").strip(), WS)
        if not worker:
            return None
        return lambda: quota_status.unknown(WS, worker=worker, own_folder=_sutando_worker_has_own_folder,
                                            with_basis=True)
    except Exception:  # noqa: BLE001 -- the block's own reader already logged a broken module
        return None


_SUTANDO_QUOTA_STATE_READER = _sutando_quota_state_reader()


def _SUTANDO_QUOTA_READING_CHECK(basis):
    """The account reading rebuilt now for the folder's account and switch generation a reading was taken
    for, or None: what is sent is this, never the captured reading."""
    import quota_status
    return quota_status.reading_for_basis(WS, basis)


def _sutando_runtime_profile():
    """The core's runtime_profile.v1 block through its one owner (src/runtime_profile.py)."""
    import runtime_profile
    return runtime_profile.read(WS)


def _sutando_runtime_profile_reader():
    """The core's reader on the core's lanes; a pool worker's lane reads its own worker's block."""
    if not _OWN_DIRS:
        return _sutando_runtime_profile
    try:
        import connections
        worker = connections.lane_worker((os.environ.get("GATEWAY_INSTANCE") or "").strip(), WS)
    except Exception as exc:  # noqa: BLE001
        print(f"[remote-gateway-bridge] runtime profile off: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return None
    if not worker:
        return None
    import runtime_profile
    return lambda: runtime_profile.read_worker(WS, worker, own_folder=_sutando_worker_has_own_folder)


_SUTANDO_RUNTIME_PROFILE_READER = _sutando_runtime_profile_reader()

def _sutando_limit_held_reader():
    """When a usage limit last held the agent this lane serves: the core, or the lane's own pool worker."""
    if not _OWN_DIRS:
        def core():
            import core_limit_hold
            return core_limit_hold.held_until(WS)
        return core

    def seat():
        import connections
        import core_limit_hold
        import quota_status
        worker = connections.lane_worker((os.environ.get("GATEWAY_INSTANCE") or "").strip(), WS)
        run = quota_status.worker_run(WS, worker) if worker else None
        return core_limit_hold.held_until(WS, seat=run["seat"], worker=worker) if run else None
    return seat


_SUTANDO_LIMIT_HELD_READER = _sutando_limit_held_reader()

# Logged recovery commands name the workspace through its resolver, never its absolute path.
_SUTANDO_WORKSPACE_RESOLVER = "bash scripts/sutando-config.sh workspace"

# Runtime self-report, injected BEFORE the exec (anything after it is
# unreachable when the exec'd source's own __main__ guard fires; see #3285).
def _build_sha(repo):
    import subprocess
    from git_binary import git_argv  # resolver: never the bare CLT stub
    try:
        return subprocess.check_output(
            git_argv("-C", str(repo), "rev-parse", "HEAD"),
            text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
    except Exception:
        pass
    # Bundle install: the manifest's `sha` is the revision authority (its
    # built_at is a time, not a revision — never substituted here).
    try:
        import json as _json
        mf = _json.loads((Path(repo) / "ENGINE_MANIFEST.json").read_text())
        m = mf.get("sha") if isinstance(mf, dict) else None
        return m if isinstance(m, str) and len(m) >= 8 else None
    except (OSError, ValueError):
        return None

def _sha256_of(path):
    import hashlib
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None

# BOTH executed source inputs: the loader (this file) and the canonical
# implementation it compiles — a same-HEAD change to either must be visible.
RUNTIME_IDENTITY = {"build_sha": _build_sha(_REPO),
                    "entrypoint": str(Path(__file__).resolve()),
                    "loader_sha256": _sha256_of(__file__),
                    "module_sha256": _sha256_of(_IMPL)}
__package__ = "ag2_sparrow"  # PEP 328: makes the source's relative imports resolve
# The exec'd source's own __main__ guard must not fire mid-file: main() never
# returns, so every assignment below the exec stayed unreached in production.
_RUN_MAIN = __name__ == "__main__"
__name__ = "ag2_sparrow.remote_gateway_bridge"
exec(compile(_IMPL.read_text(encoding="utf-8"), str(_IMPL), "exec"), globals())

_CHANNEL = "ag2space"
# Fallback delay when no bridge for the routed channel exists on this host.
# Longer than a peer bridge's own poll grace so an installed bridge always
# gets first refusal; short enough that a gateway-only host stays responsive.
_PROACTIVE_GRACE_S = 180
# How long a configured bridge may show no sign of life before it is treated
# as gone. Hours, not minutes: it must survive a restart, a token reload and a
# laptop sleep, while still bounding the wait for a bridge that never returns.
_PROACTIVE_ABANDONED_S = 6 * 3600


def _channel_configured(channel: str) -> bool:
    """Whether `channel`'s bridge is installed on this host: a channel dir
    carrying `.env` or `access.json` — the same evidence health-check.py
    requires before it probes a bridge at all."""
    try:
        base = claude_home_path("channels", channel)
    except Exception:
        return False
    return (base / ".env").exists() or (base / "access.json").exists()


def _channel_last_alive(channel: str) -> float | None:
    """Newest of the bridge's own liveness traces, or None if it has never
    left one. Same traces (heartbeat, then log) health-check.py reads."""
    newest = None
    for p in (WS / "state" / f"{channel}-bridge.heartbeat",
              WS / "logs" / f"{channel}-bridge.log"):
        try:
            m = p.stat().st_mtime
        except OSError:
            continue
        newest = m if newest is None else max(newest, m)
    return newest


def _routed_bridge_still_owns(routed: str, path: Path, now: float) -> bool:
    """Whether `routed`'s bridge should keep this file rather than the gateway.

    DOWN is not ABSENT: age alone cannot tell "no telegram bridge here" from
    "the telegram bridge is restarting", and treating the second as the first
    hands a telegram-destined nudge to AG2 Space — the cross-channel
    mis-delivery this module exists to prevent. So configured-ness is asked
    FIRST and liveness only as a late tiebreaker: an installed bridge keeps
    its owner's file across any ordinary outage, but one silent for hours is
    treated as gone so the file cannot wait forever."""
    if not _channel_configured(routed):
        return False
    last = _channel_last_alive(routed)
    if last is None:
        # Installed but never seen running: bound the wait on the file itself
        # rather than assuming the bridge is either coming or gone.
        try:
            return (now - path.stat().st_mtime) < _PROACTIVE_ABANDONED_S
        except OSError:
            return True  # unreadable → leave it alone
    return (now - last) < _PROACTIVE_ABANDONED_S


def _gateway_room_members(room: str):
    """Joined mxids as the gateway reads them for this agent; None on any error."""
    return members_from_room_op(
        _req("POST", "/v1/room", {"op": "members", "room_id": room}, timeout=10))  # noqa: F821


# An unusable owner reading is remembered this long: the gate runs every
# outbound scan, and each re-read is a blocking gateway call on that thread.
VOICE_OWNER_RETRY_S = 5.0
_VOICE_OWNER = {"mxid": "", "at": 0.0, "bad_at": None}
_voice_owner_clock = time.time


def _voice_owner_read_failed(err: Exception) -> None:
    _log(f"voice-room: owner read failed: {err}")  # noqa: F821


def _voice_room_owner() -> str:
    """The owner the gateway registry binds to this agent, cached for one TTL.
    Kept apart from _gateway_owner(): that one also rewrites the DM hint global."""
    now = _voice_owner_clock()
    if _VOICE_OWNER["mxid"] and now - _VOICE_OWNER["at"] < VERDICT_TTL_S:
        return _VOICE_OWNER["mxid"]
    bad_at = _VOICE_OWNER["bad_at"]
    if bad_at is not None and 0 <= now - bad_at < VOICE_OWNER_RETRY_S:
        return ""
    try:
        owner = _registry_owner(timeout=10)[0]  # noqa: F821
    except Exception as e:  # noqa: BLE001
        _voice_owner_read_failed(e)
        owner = ""
    if not owner:
        _VOICE_OWNER.update(mxid="", bad_at=now)
        return ""
    _VOICE_OWNER.update(mxid=owner, at=now, bad_at=None)
    return owner


def _voice_room_served_here(room: str) -> bool:
    """Whether `room` is on this lane's own server, by the rule the drain posts by; a lane that does
    not know its own agent answers for no room, since another lane may be the one that serves it."""
    own = _delivery_destination.homeserver_of(_reenroll_identity())  # noqa: F821
    if not own:
        _log_backoff(("voice-room-lane-unknown",),  # noqa: F821
                     "voice-room: question left unanswered: this lane's own agent is unknown")
        return False
    return _delivery_destination.deliverable_here(room, own, _serves_bare_room)  # noqa: F821


VOICE_ROOM_VERIFIER = RoomMembershipVerifier(
    WS / "state" / CHECK_DIR_NAME, members=_gateway_room_members,
    agent_mxid=lambda: _reenroll_identity(), owner_mxid=_voice_room_owner, log=lambda m: _log(m),  # noqa: F821
    serves=_voice_room_served_here)
_VOICE_ROOM_HELD: "dict[str, float]" = {}  # result name -> monotonic time of its first refusal since it last verified
# A result refused this long goes to the owner's DM. Counted while this bridge runs and the machine is awake.
VOICE_ROOM_HOLD_MAX_S = 600.0
_voice_hold_clock = time.monotonic
_VOICE_DM_NEVER: set = set()  # held results this bridge has found may not go to the DM
VOICE_HELD_DM_LINE = ("This answers something you asked by voice. I couldn't confirm that you and I are both in the "
                      "room it was meant for, so I'm sending it here instead.")
_VOICE_MOVED_TO_DM = "moved-to-owner-dm"


def _voice_result_room(path: Path) -> "str | None":
    """The room a voice result addresses through its own `[channel: !room]`
    line, None for the owner-DM shape, "" for a file that cannot be read or
    decoded (no room verifies as "", so it is held)."""
    try:
        route, room, _ = _proactive_route(path.read_text(encoding="utf-8"))  # noqa: F821
    except (OSError, ValueError):
        return ""
    return room if route == "send" else None


def _voice_room_allowed(name: str, room: str) -> bool:
    """The result named `name` may post into `room` only once the gateway
    confirms owner AND agent are joined; an unreadable room ("") never may."""
    if room and VOICE_ROOM_VERIFIER.verified(room):
        _VOICE_ROOM_HELD.pop(name, None)
        return True
    if name not in _VOICE_ROOM_HELD:
        _VOICE_ROOM_HELD[name] = _voice_hold_clock()
        why = f"{room} is not a verified owner+agent room" if room else "its body could not be read"
        _log(f"voice-room: holding {name} — {why}")  # noqa: F821
    return False


def _voice_result_room_verified(path: Path) -> bool:
    """Pre-claim: the room the file names on disk right now must verify."""
    room = _voice_result_room(path)
    if room is None or _voice_room_allowed(path.name, room):
        return True
    if room and _voice_hold_clock() - _VOICE_ROOM_HELD[path.name] >= VOICE_ROOM_HOLD_MAX_S:
        _move_held_voice_result_to_dm(path, room)
    return False


def _held_voice_dm_ready(path: Path) -> str:
    """The owner DM the lane that delivers owner-directed files has now, or "" to keep holding."""
    if not owner_directed_is_mine(path):  # noqa: F821
        from connections import owner_dm, unaddressed_owner
        row = unaddressed_owner(WS)[0]
        return owner_dm(row, WS) if row is not None else ""
    dm = proactive_room()  # noqa: F821
    return "" if not dm or _owner_dm_upgrade_held(dm) else dm  # noqa: F821


def _held_voice_dm_text(text: str) -> str:
    """The owner-DM shape of a room-bound result: no room, no thread of that room, its files kept."""
    parsed = parse_markers(text, skip_after_channel=DELIVERY_SKIP_AFTER_CHANNEL)  # noqa: F821
    files = [f"[file: {a.value}]" for a in parsed.actions if a.kind == "attach"]
    return "\n".join(["[dm-only]", VOICE_HELD_DM_LINE, "", parsed.body.strip(), *files]).rstrip() + "\n"


def _why_not_to_dm(path: Path, text: str, room: str, dm: str) -> str:
    """Why this result may never take the DM route, or ""."""
    withheld = team_result_guard.guard_proactive_for_destination(  # noqa: F821
        text, room, dm, "guest", None, secret_filter=filter_chat_secrets)[1]  # noqa: F821
    if withheld is not None:
        return f"the result guard withholds it from that room ({withheld})"
    item = read_item(_proactive_outbox_root(), _voice_room_item_id(path, text)) or {}  # noqa: F821
    if item and (dispatch_unsettled(item) or item.get("status") in ("DELIVERED", "PARKED")):  # noqa: F821
        return "a send to that room may have gone through"
    return ""


def _voice_room_item_id(path: Path, text: str) -> str:
    """The outbox item the drain uses for this file while it is addressed to its room."""
    attaches = _proactive_attachments(text)  # noqa: F821
    routed = _proactive_route(text)[2].strip()  # noqa: F821
    body = routed or ("(file attached)" if attaches else "")
    return _proactive_item_id(path.stem, body, attaches)  # noqa: F821


def _move_held_voice_result_to_dm(path: Path, room: str) -> None:
    """Rewrite a held result, under the drain's own claim, so that from here on it names no room:
    it goes to the room or to the DM, never both, whatever verifies or restarts next."""
    if path.name in _VOICE_DM_NEVER:
        return
    dm = _held_voice_dm_ready(path)
    if not dm:
        return
    claim = path.with_suffix(f".sending.{os.getpid()}.{time.time_ns()}")
    try:
        path.rename(claim)
    except OSError:
        return  # another drain has it
    staged = path.with_name(f".{path.name}.dm")  # one name, so a crash's leftover is replaced by the next try
    try:
        text = read_ready_result(claim)  # noqa: F821
        if text is None or _proactive_route(text)[:2] != ("send", room):  # noqa: F821
            return
        why_not = _why_not_to_dm(path, text, room, dm)
        if why_not:
            _VOICE_DM_NEVER.add(path.name)
            _log(f"voice-room: {path.name} stays held, not sent to the owner DM: {why_not}")  # noqa: F821
            return
        staged.write_text(_held_voice_dm_text(text), encoding="utf-8")
        os.replace(staged, claim)
        _VOICE_ROOM_HELD.pop(path.name, None)
        _log(f"voice-room: {path.name} goes to the owner DM: {room} could not be verified for "  # noqa: F821
             f"{int(VOICE_ROOM_HOLD_MAX_S // 60)} min")
        # A send the room refused left an item; parked, so the list says where its answer went.
        _delivery_core("proactive").backend.park_unclaimed(  # noqa: F821
            _voice_room_item_id(path, text), _VOICE_MOVED_TO_DM)
    except Exception as e:  # noqa: BLE001 - it stays held under one name; the next pass tries again
        why = diagnostics.describe(e)  # noqa: F821

        _log_backoff(("voice-room-dm", path.name),  # noqa: F821
                     f"voice-room: {path.name} could not be moved to the owner DM ({why})")
    finally:
        _hand_back(claim, path)  # noqa: F821
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass  # the next try writes over it


def _tagged_voice_result(name: str) -> bool:
    """The task bridge's gateway-tagged room shape. An untagged forward is any
    bridge's to deliver and is never held here."""
    return name.startswith("proactive-result-") and proactive_destination(name) == _CHANNEL


def _ag2space_proactive_room_gate(path: Path, room: str) -> bool:
    """Post-claim: the room the CLAIMED body names must verify as well — the
    pre-claim peek can have read a body still being written."""
    return not _tagged_voice_result(path.name) or _voice_room_allowed(path.name, room)


def _ag2space_proactive_claim_gate(path: Path) -> bool:
    """Claim when routing says the owner lives here; otherwise claim only what
    no other bridge will ever take (see _routed_bridge_still_owns). A file a pool
    worker's session stamped is that worker's own lane's, never a core lane's."""
    if not lane_claims_proactive(path.name) or is_expired(path.name):
        return False
    if _tagged_voice_result(path.name) and not _voice_result_room_verified(path):
        return False
    dest = proactive_destination(path.name)
    # A filename destination outranks everything below, incl. the grace:
    # a destined file strands visibly rather than leak to the gateway room.
    if dest is not None:
        return dest == _CHANNEL
    # A body addressed to a room outranks activity routing;
    # the drain has already refused a room on another homeserver.
    try:
        if body_target_channel(path.read_text(encoding="utf-8", errors="ignore")) == _CHANNEL:
            return True
    except OSError:
        return False  # racing consumer already claimed it
    state = WS / "state" / "last-owner-activity.json"
    if should_claim_proactive(state, _CHANNEL):
        return True
    now = time.time()
    # Ask the SHARED policy which bridge routing prefers — never re-read the
    # state file here, or this becomes a second copy of the routing rule.
    # sorted() only makes the pick deterministic; it is not a priority order.
    routed = next(
        (c for c in sorted(BRIDGE_CHANNELS)
         if c != _CHANNEL and should_claim_proactive(state, c)),
        None,
    )
    if routed and _routed_bridge_still_owns(routed, path, now):
        return False
    try:
        return (now - path.stat().st_mtime) >= _PROACTIVE_GRACE_S
    except OSError:
        return False  # racing consumer already claimed it


def _ag2space_owner_dm_upgraded(room: str, replacement: str) -> None:
    """Ask the owner to re-invite the agent; detached, --unless-open dedupes the row; a failed launch raises."""
    import subprocess
    try:
        subprocess.Popen(
            [sys.executable, str(_REPO / "scripts" / "ask-owner.py"),
             "Your DM with me was upgraded to a new room I'm not in. "
             "Please invite me there and repoint my DM.", "--unless-open"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except OSError as e:
        _log(f"owner-DM upgrade: ask-owner did not start ({e})")  # noqa: F821
        raise


def _ag2space_proactive_dispatch_gate(task_id: str):
    """Right before a message about a task is sent: why it must not be, or None."""
    from proactive_dispatch_gate import dispatch_veto
    return dispatch_veto(task_id, WS)


def _ag2space_worker_holder(workspace, task_id: str):
    """The worker holding the task, through the unanswered-tasks probe's delegation to worker-pool."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("unanswered_tasks_probe", _REPO / "scripts" / "unanswered-tasks.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    return probe._holder(workspace, task_id)


def _ag2space_proactive_ack_gate(task_id: str, item_id: str):
    """Right before a task's initial ack is sent: why a pickup, the card or a progress notice now covers it, or None."""
    from proactive_dispatch_gate import initial_ack_veto
    return initial_ack_veto(task_id, item_id, WS, _ag2space_worker_holder)


def _lane_dedupe_gate(task: dict):
    """A message another of this install's lanes queued, or one the lane its owner names will answer;
    seats are other agents, never asked."""
    import lane_dedupe
    # The startup worker scopes the claim even without a record; else this lane alone (never a drop).
    group = _LANE_WORKER or lane_dedupe.lane_scope(GATEWAY_INSTANCE)  # noqa: F821
    try:
        from connections import event_owner_lanes, lane_agent_group
        agent = _LANE_WORKER or lane_agent_group(GATEWAY_INSTANCE, WS)  # noqa: F821
        if agent is not None:
            group = agent
        owners = event_owner_lanes(task, WS, group=agent)
    except Exception as e:  # noqa: BLE001 - no owner read keeps the first-come guard
        _log(f"lane dedupe: owner lanes unreadable ({type(e).__name__}); first lane answers")  # noqa: F821
        owners = []
    mode = _INTAKE_MODE  # noqa: F821
    deadline = mode["deadline"]
    wait_s = None if deadline is None else max(0.0, deadline - time.monotonic())
    try:
        return lane_dedupe.duplicate_reason(WS / "state", task, GATEWAY_INSTANCE, log=_log,  # noqa: F821
                                            owner_lanes=owners, wait_s=wait_s, defer=mode["defer"],
                                            group=group, held=_task_held)  # noqa: F821
    except lane_dedupe.OwnerPending:
        return INTAKE_DEFER  # noqa: F821


def _intake_gate(task: dict):
    """A task from before this connection was added (its row's `not_before`), else the lane dedupe."""
    from connections import NOT_BEFORE_ENV, backlog_reason
    return backlog_reason(task, os.environ.get(NOT_BEFORE_ENV, "")) or _lane_dedupe_gate(task)


_STATUS_ACK_MANIFEST = _REPO / "skills" / "status-ack" / "manifest.json"
_AGENT_ACTIVITY_MANIFEST = _REPO / "skills" / "agent-activity" / "manifest.json"


def _legacy_keeps_proactive_room() -> bool:
    from connections import legacy_keeps_proactive_room
    return legacy_keeps_proactive_room(WS)


def _legacy_stand_down():
    from connections import legacy_parked
    return "the legacy connection is parked; unpark it to resume" if legacy_parked(WS) else None


def _owns_unaddressed() -> bool:
    from connections import owns_unaddressed, unaddressed_owner
    owner, handed_from = unaddressed_owner(WS)  # noqa: F821
    if handed_from is not None and owner is not None:
        _log_backoff(("unaddressed-handoff", handed_from["instance"], owner["instance"]),  # noqa: F821
                     f"unaddressed owner messages: lane {handed_from['instance'] or 'primary'} has no owner DM, "
                     f"so lane {owner['instance'] or 'primary'} delivers them")
    return owns_unaddressed(GATEWAY_INSTANCE, WS)  # noqa: F821


def _routed_owner(ws: Path, names: list) -> str:
    """The owner the routing record of a bridge running under one of `names` holds, or ""."""
    import json
    for name in names:
        try:
            owner = json.loads((ws / "state" / f"owner-routing{'.' + name if name else ''}.json").read_text()).get("owner")
        except (OSError, ValueError, AttributeError):
            continue
        if owner:
            return str(owner)
    return ""


def _connection_owners() -> "tuple[set, set]":
    """The owners of this install's other core connections: (those in use, the rest). One is in use unless it is
    disabled, parked or its sign-in is refused; one still starting or briefly down is. A row that names no owner
    is read from its bridge's routing record."""
    from connections import alias_instances, read_rows, status_for
    ws, mine = WS, GATEWAY_INSTANCE  # noqa: F821
    live, gone = set(), set()
    for row in read_rows(ws):
        names = [row["instance"], *alias_instances(row)]
        if row.get("worker") or mine in names:
            continue
        owner = row.get("owner_mxid") or _routed_owner(ws, names)
        if owner:
            st = status_for(row, ws)
            (gone if st["state"] == "parked" or st["reason"] == "auth_rejected" else live).add(owner)
    return live, gone


def _stop_interrupt_enabled(environ=None) -> bool:
    """The agent-activity skill's Stop interrupt switch; off when it cannot be read."""
    try:
        from skill_config import enabled
        return enabled("SUTANDO_STOP_INTERRUPT", _AGENT_ACTIVITY_MANIFEST, environ)
    except Exception:  # noqa: BLE001 - a switch that cannot be read is off
        return False


def _status_ack_gate(environ=None):
    """The initial-ack dispatch gate only while status-ack is enabled; off, or unreadable, it is
    not installed, so no status-ack code runs on any proactive send."""
    try:
        from skill_config import enabled
        on = enabled("STATUS_ACK_ENABLED", _STATUS_ACK_MANIFEST, environ)
    except Exception:  # noqa: BLE001 - a switch that cannot be read is off
        return None
    return _ag2space_proactive_ack_gate if on else None


def _ag2space_proactive_route_gate(task_id: str, room: str, thread_root):
    """Right before a message about a task is sent: why its room and thread are not the task's own, or None."""
    from proactive_dispatch_gate import route_veto
    return route_veto(task_id, room, thread_root, WS)


# Assigned AFTER the exec: the canonical module's own `PROACTIVE_CLAIM_GATE =
# None` default runs inside it and would overwrite an earlier assignment.
PROACTIVE_CLAIM_GATE = _ag2space_proactive_claim_gate
PROACTIVE_ROOM_GATE = _ag2space_proactive_room_gate
OWNER_DM_UPGRADED_NOTIFY = _ag2space_owner_dm_upgraded
PROACTIVE_DISPATCH_GATE = _ag2space_proactive_dispatch_gate
PROACTIVE_ACK_GATE = _status_ack_gate()
STOP_INTERRUPT = _stop_interrupt_enabled()
PROACTIVE_ROUTE_GATE = _ag2space_proactive_route_gate
from skill_config import enabled as _skill_enabled
TASK_STEP_PUBLICATION_ENABLED = lambda: _skill_enabled(
    "LEDGER_STEP_PUBLISH_ENABLED", _REPO / "skills" / "agent-activity" / "manifest.json")


def _ag2space_task_status(local_tid: str):
    """A task's published status (agent-activity's phase_line): the Basic fields only, since the
    owner's share_live_status defaults off and is not read here yet."""
    scripts = str(_REPO / "skills" / "agent-activity" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import phase_line
    return phase_line.published_status(WS, local_tid)  # noqa: F821


TASK_STATUS = _ag2space_task_status
# Watching is declared only where its playbook is: without it nothing tells the owner anything.
OBSERVE_PLAYBOOK_INSTALLED = lambda: agent_triggers.observes(_REPO / "skills")  # noqa: E731,F821
TASK_INTAKE_GATE = _intake_gate if not gateway_credential_sources.is_seat(os.environ) else None  # noqa: F821


def _sutando_owner_dm_command(words: str):
    """The owner's "restart core" / "stop core": what claims the message, writes the app's intent and
    gives the line to answer with (src/core_restart_intent.py), or None for any other words."""
    import core_restart_intent as intent
    if not intent.parse_restart_command(words):
        return None

    def act(message_id: str, eligible):
        # A message already claimed is only finished: infinity can never pass the age limit.
        age = float("inf") if intent.is_claimed(str(WS), "ag2space", message_id) else eligible()
        done = None if age is None else intent.chat_request(str(WS), words, "ag2space", age, message_id)
        return (done[1] or "") if done else None
    return act


def _sutando_owner_dm_command_answered(message_id: str) -> bool:
    import core_restart_intent as intent
    return intent.reply_recorded(str(WS), "ag2space", message_id)


# The core's lanes and a pool worker's lane share the core's workspace; a seat is another agent's own.
OWNER_DM_COMMAND = (_sutando_owner_dm_command
                    if not gateway_credential_sources.is_seat(os.environ) else None)  # noqa: F821
OWNER_DM_COMMAND_ANSWERED = _sutando_owner_dm_command_answered if OWNER_DM_COMMAND else None
PROACTIVE_ROOM_KEEP = _legacy_keeps_proactive_room if not GATEWAY_INSTANCE else None  # noqa: F821
OWNS_UNADDRESSED = _owns_unaddressed
OTHER_OWNERS = _connection_owners


def _ag2space_serves_bare_room(room: str) -> bool:
    """A pool worker's claim gate has already picked its one lane; among the core's, its connections do."""
    if _LANE_WORKER:
        return True
    from connections import serves_bare_room
    return serves_bare_room(GATEWAY_INSTANCE, room, WS)  # noqa: F821


SERVES_BARE_ROOM = _ag2space_serves_bare_room


def _ag2space_lane_server() -> str:
    """The homeserver this lane's connection row names: a secondary lane's relay answer on another
    server is refused."""
    from connections import lane_server
    return lane_server(GATEWAY_INSTANCE, WS)  # noqa: F821


LANE_SERVER = _ag2space_lane_server


def _lane_worker() -> str:
    """The pool worker whose own agent this lane runs as, or "": exits rather than start a lane
    that cannot tell, since a worker's lane run as the core's would post the core's messages."""
    from connections import LaneIdentityUnknown, lane_worker_at_start
    try:
        worker, problem = lane_worker_at_start(GATEWAY_INSTANCE, os.environ, WS)  # noqa: F821
    except LaneIdentityUnknown as e:
        _log(f"FATAL: lane {GATEWAY_INSTANCE} refuses to start: {e}")  # noqa: F821
        sys.exit(f"FATAL: lane {GATEWAY_INSTANCE} refuses to start: {e}")  # noqa: F821
    if problem:
        _log(f"ERROR: lane {GATEWAY_INSTANCE}: {problem} (worker {worker})")  # noqa: F821
    return worker


def _lane_route_argv() -> "list[str]":
    return worker_lane.route_argv(WS, RESULTS_DIR)  # noqa: F821


def _lane_router(worker: str, argv: "list[str]"):
    return worker_lane.router(worker, argv, lambda line: _log(line))  # noqa: F821


def _install_worker_lane(worker: str) -> None:
    """This lane runs as `worker`'s own agent: the shared worker wiring, in this module's namespace."""
    worker_lane.install(globals(), worker, workspace=WS, results_dir=RESULTS_DIR,  # noqa: F821
                        log=lambda line: _log(line), who=f"lane {GATEWAY_INSTANCE}", own=_OWN_DIRS)  # noqa: F821


# Read once: a lane's row names its worker for the life of the process (a change relaunches it).
_LANE_WORKER = _lane_worker() if GATEWAY_INSTANCE else ""  # noqa: F821
if _LANE_WORKER:
    _install_worker_lane(_LANE_WORKER)


def _ag2space_card_claim(req, primary: "bool | None" = None) -> bool:
    """A card a worker's session asked is its own lane's to post (one lane of a worker with agents on
    several servers: `worker_lane.is_worker_card_lane`); any other card the primary's. `primary`: whether
    this lane is it, already read for the pass (asking reads the connection record from disk)."""
    primary = owns_unaddressed() if primary is None else primary  # noqa: F821
    subject = getattr(req, "subject", None)
    by_worker = subject.get("by_worker") if isinstance(subject, dict) else None
    if not lane_claims_card(by_worker, _LANE_WORKER, primary=primary):
        return False
    if not _LANE_WORKER:
        return True
    room = getattr(req, "room", "")
    room = room if isinstance(room, str) else ""
    if worker_lane.is_worker_card_lane(GATEWAY_INSTANCE, _LANE_WORKER, WS, room):  # noqa: F821
        return True
    if worker_lane.card_lane(_LANE_WORKER, room, WS) is None:  # noqa: F821
        _card_undeliverable(req, room)
    return False


_CARDS_TOLD_UNDELIVERABLE: set = set()


def _card_undeliverable(req, room: str) -> None:
    """A worker's card no lane of it can post (none serves its room's server): said once per card."""
    rid = str(getattr(req, "id", "") or "")
    if rid in _CARDS_TOLD_UNDELIVERABLE:
        return
    _CARDS_TOLD_UNDELIVERABLE.add(rid)
    _log(f"ERROR: lane {GATEWAY_INSTANCE}: decision card {rid} of worker {_LANE_WORKER} is undeliverable: "  # noqa: F821
         f"no serving lane of it reaches {room or 'the owner DM'}")


def start_voice_room_checks() -> None:
    """Answer the voice session's room questions, for the core's agent: every lane sees the one request
    folder, and a worker's lane would answer for its own agent, which the room need not hold."""
    if not _LANE_WORKER:
        VOICE_ROOM_VERIFIER.start()


CARD_CLAIM = _ag2space_card_claim
STAND_DOWN_GATE = (_legacy_stand_down if not GATEWAY_INSTANCE  # noqa: F821
                   and not gateway_credential_sources.is_seat(os.environ) else None)  # noqa: F821

if _RUN_MAIN:  # pragma: no cover — script-entry tail; the subprocess suite drives it
    __name__ = "__main__"
    start_voice_room_checks()
    run()  # noqa: F821  (defined by the exec above)
