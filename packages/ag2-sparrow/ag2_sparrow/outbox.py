"""Sparrow Outbox: durable delivery claims for an already-created outbound item.

The production boundary starts at an OutboundItem. Deciding which agents receive
a room event, and which items therefore exist, is upstream server-side semantics
and deliberately invisible here.

Scope is local drainer exclusion, keyed (outbox_instance, item_id): among the
drainers sharing one outbox, exactly one sends any given item. It says nothing
about who owns the originating task.

Two rules, both about not-knowing:
  * process_identity returns ALIVE / DEAD / UNKNOWN, never a bool. EPERM means
    alive-but-opaque; collapsing it to DEAD steals a live owner's claim.
  * An unknown delivery outcome is not a failed delivery. It parks. A bare
    ok-with-no-id may already have been delivered, so retrying duplicates
    rather than repairs.

Malformed claims (a complete record with invalid fields) err toward never
displacing a possibly-live owner: any pid the record plausibly names blocks a
takeover while that pid reads ALIVE or UNKNOWN, whatever its age. The cost is
that a corrupt record naming a live pid (e.g. "pid": true, which is pid 1) never
ages out. No safe manual remedy exists yet: a raw unlink bypasses the item lock and
instance checks, so it can duplicate a live delivery or remove a successor's claim.
Clearing one needs every drainer quiesced, no provider call in flight, any
indeterminate outcome reconciled, then a locked administrative release.

Contracts: tests/sparrow-outbox-claim-protocol.test.py, tests/outbox-race-check.py
"""
from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import errno
import glob
import hashlib
import json
import math
import os
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Callable, Optional

try:
    from .file_lock import lock_fd
    from .tried_time import counted_gap
except ImportError:
    from file_lock import lock_fd
    from tried_time import counted_gap

CLAIMS_DIR = ".claims"
LOCKS_DIR = ".claim-locks"
ITEMS_DIR = ".items"


# -- three-state process identity ---------------------------------------------

class OwnerState(str, Enum):
    ALIVE = "ALIVE"
    DEAD = "DEAD"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    state: OwnerState
    start_usec: Optional[int] = None


# The largest pid any supported OS hands out; native probes narrow a pid to a C int.
PID_MAX = 2**31 - 1


_PROC_PIDTBSDINFO = 3
_PROC_BSDINFO_SIZE = 136          # measured; verified against ctypes.sizeof below


class _ProcBsdInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32), ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32), ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32), ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32), ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32), ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32), ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16), ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32), ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32), ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32), ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64), ("pbi_start_tvusec", ctypes.c_uint64),
    ]


def _linux_process_identity(pid: int) -> Optional[ProcessIdentity]:
    """Linux identity from /proc. Returns None when this is not a /proc system.

    Field 22 of /proc/<pid>/stat is the process start time in clock ticks since
    boot; combined with /proc/stat's btime it yields an absolute start instant.
    Resolution is one clock tick (typically 10ms) rather than the microsecond
    Darwin gives, which is coarser but still distinguishes a recycled pid from
    the original in every case a delivery claim cares about.

    The comm field can contain spaces and parentheses, so the fields after it
    are located from the LAST ')' rather than by splitting the whole line.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read().decode("utf-8", "replace")
    except FileNotFoundError:
        if not os.path.isdir("/proc/self"):
            return None                      # not a /proc system at all
        return ProcessIdentity(pid, OwnerState.DEAD)
    except PermissionError:
        return ProcessIdentity(pid, OwnerState.UNKNOWN)
    except OSError:
        return ProcessIdentity(pid, OwnerState.UNKNOWN)
    try:
        after_comm = raw[raw.rindex(")") + 1:].split()
        start_ticks = int(after_comm[19])            # field 22, 1-based
        hz = os.sysconf("SC_CLK_TCK") or 100
        btime = 0
        with open("/proc/stat", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("btime "):
                    btime = int(line.split()[1])
                    break
        usec = (btime + start_ticks / hz) * 1_000_000 if btime else None
        return ProcessIdentity(pid, OwnerState.ALIVE,
                               int(usec) if usec is not None else None)
    except (ValueError, IndexError, OSError):
        # It exists — we just could not parse its birth time. Alive without a
        # token is still ALIVE; claiming UNKNOWN here would block reclamation.
        return ProcessIdentity(pid, OwnerState.ALIVE)


@lru_cache(maxsize=1)
def _windows_api():
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    api.GetProcessTimes.restype = wintypes.BOOL
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    return api


def _listed(pid: int):
    try:
        from .windows_process import creation_usec
    except ImportError:
        from windows_process import creation_usec
    return creation_usec(pid)


def _windows_process_identity(pid: int) -> ProcessIdentity:
    unknown = ProcessIdentity(pid, OwnerState.UNKNOWN)
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or pid > 0xFFFFFFFF:
        return unknown
    try:
        api = _windows_api()
    except (OSError, AttributeError):
        return unknown
    handle = api.OpenProcess(0x101000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:
            return ProcessIdentity(pid, OwnerState.DEAD)
        # A process this user may not open (a service) is still in the system list, with its start.
        listed, usec = _listed(pid)
        if listed is None:
            return unknown
        return ProcessIdentity(pid, OwnerState.ALIVE if listed else OwnerState.DEAD, usec)
    try:
        wait = api.WaitForSingleObject(handle, 0)
        if wait == 0:
            return ProcessIdentity(pid, OwnerState.DEAD)
        if wait != 258:
            return unknown
        from ctypes import wintypes

        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not api.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                   ctypes.byref(kernel), ctypes.byref(user)):
            return unknown
        filetime = (created.dwHighDateTime << 32) | created.dwLowDateTime
        return ProcessIdentity(pid, OwnerState.ALIVE,
                               (filetime - 116444736000000000) // 10)
    finally:
        api.CloseHandle(handle)


def process_identity(pid: int) -> ProcessIdentity:
    """ALIVE / DEAD / UNKNOWN for a pid, with a microsecond birth token when visible.

    Never returns a bool. EPERM means alive-but-opaque, which is UNKNOWN — the
    one case a two-state probe gets catastrophically wrong, because "unknown"
    then reads as "dead" and the claim gets stolen from a running worker.
    """
    if os.name == "nt":
        return _windows_process_identity(pid)
    linux = _linux_process_identity(pid)
    if linux is not None:
        return linux
    return _darwin_process_identity(pid)


def pid_alive(pid: int) -> Optional[bool]:
    """None when neither life nor death is confirmed."""
    state = process_identity(pid).state
    if state == OwnerState.UNKNOWN:
        return None
    return state == OwnerState.ALIVE


def _darwin_process_identity(pid: int) -> ProcessIdentity:  # pragma: no cover - macOS-only; the Linux gate takes the /proc path
    """Darwin fallback; the /proc branch wins wherever /proc exists."""
    try:
        libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib",
                              use_errno=True)
    except OSError:
        return ProcessIdentity(pid, OwnerState.UNKNOWN)

    info = _ProcBsdInfo()
    ctypes.set_errno(0)
    size = ctypes.sizeof(info)
    ret = libproc.proc_pidinfo(ctypes.c_int(pid), ctypes.c_int(_PROC_PIDTBSDINFO),
                               ctypes.c_uint64(0), ctypes.byref(info), ctypes.c_int(size))
    if ret == size:
        return ProcessIdentity(pid, OwnerState.ALIVE,
                               int(info.pbi_start_tvsec) * 1_000_000 + int(info.pbi_start_tvusec))
    err = ctypes.get_errno()
    if err == errno.ESRCH:
        return ProcessIdentity(pid, OwnerState.DEAD)
    # EPERM, and anything else we cannot interpret, are both UNKNOWN. Defaulting
    # an unrecognised errno to DEAD would be the same theft by another route.
    return ProcessIdentity(pid, OwnerState.UNKNOWN)


# -- delivery outcomes --------------------------------------------------------

class DeliveryOutcome(str, Enum):
    CONFIRMED = "CONFIRMED"
    NOT_DELIVERED = "NOT_DELIVERED"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"


class RetrySafety(str, Enum):
    SAFE = "SAFE"          # idempotent destination: a repeat cannot duplicate
    UNSAFE = "UNSAFE"      # a repeat may deliver twice


MAX_ATTEMPTS = 5


def resolve_outcome(outcome: DeliveryOutcome, safety: RetrySafety,
                    attempts: int = 0) -> str:
    """-> "done" | "retry" | "park".

    OUTCOME_UNKNOWN + UNSAFE parks: an accepted send that returns no id may
    already have landed, so every retry delivers again rather than repairing.
    """
    if outcome == DeliveryOutcome.CONFIRMED:
        return "done"
    if outcome == DeliveryOutcome.NOT_DELIVERED:
        return "retry" if attempts < MAX_ATTEMPTS else "park"
    if safety == RetrySafety.SAFE:
        return "retry" if attempts < MAX_ATTEMPTS else "park"
    return "park"


# -- claim records ------------------------------------------------------------

@dataclass(frozen=True)
class ClaimRecord:
    item_id: str
    drainer_id: str
    pid: int
    start_usec: Optional[int]
    claimed_at: float
    state: str = "HELD"          # HELD | UNKNOWN (torn or malformed)
    # Malformed = a complete write with invalid fields; it ages by file mtime, never a sweep.
    malformed: bool = False
    file_mtime: Optional[float] = None
    candidate_pid: Optional[int] = None  # lenient: may refuse a takeover, never authorize one


def _claims_dir(root: Path) -> Path:
    return Path(root) / CLAIMS_DIR


def _safe_key(item_id: str) -> str:
    """Filesystem-safe AND injective: distinct ids never share a path.

    The readable part is lossy ("a/b" and "a_b" both sanitize to "a_b"), so the
    digest of the raw id decides identity; without it two unrelated items share
    one claim and one is denied delivery.
    """
    readable = "".join(c if (c.isalnum() or c in "-._") else "_" for c in item_id)[:80]
    return f"{readable}.{hashlib.sha256(item_id.encode('utf-8')).hexdigest()[:16]}"


def _claim_path(root: Path, item_id: str) -> Path:
    return _claims_dir(root) / f"{_safe_key(item_id)}.claim"


_HELD = threading.local()

# Bounds the lock namespace. Changing it remaps item->stripe, so mixed-value
# processes would not mutually exclude: a migration (restart world), not tuning.
LOCK_STRIPES = 64


def _lock_stripe(item_id: str) -> int:
    return int(hashlib.sha256(item_id.encode("utf-8")).hexdigest(), 16) % LOCK_STRIPES


STRIPES_FENCE = "stripes-active.json"


def _fence_path(root: Path) -> Path:
    return Path(root) / LOCKS_DIR / STRIPES_FENCE


_STRIPE_MODE: dict[str, bool] = {}


def _root_key(root: Path) -> str:
    """Canonical identity for a root. Every cache/guard keyed by root uses
    this: raw path spellings (dot-dot, symlinks) of one directory must never
    occupy separate entries, or aliases straddle lock namespaces."""
    return os.path.realpath(str(root))


def _stripe_mode(root: Path) -> bool:
    """True iff this root has been migrated to striped locking.

    The fence is the enforceable exclusivity proof: pre-striping processes
    lock per-item files, striped ones lock stripe files, and the two cannot
    exclude each other — so stripe mode is entered only via a fence written
    under whole-engine quiescence (activate_lock_striping). No fence = the
    pre-striping namespace, byte-compatible with older writers.

    Memoized per root for the process lifetime: activation happens only
    across a restart, so one process uses exactly one namespace — caching
    enforces that (no mid-flight namespace flip) and keeps lock acquisition
    free of per-call fence I/O. Only successful reads are cached; a corrupt
    fence keeps raising until it is fixed.
    """
    cached = _STRIPE_MODE.get(_root_key(root))
    if cached is not None:
        return cached
    fp = _fence_path(root)
    try:
        data = json.loads(fp.read_text())
    except FileNotFoundError:
        _STRIPE_MODE[_root_key(root)] = False
        return False
    except (OSError, ValueError) as e:
        raise RuntimeError(f"unreadable stripes fence {fp}: {e}") from e
    if data.get("stripes") != LOCK_STRIPES:
        # Mixed stripe counts are the same defect class as mixed namespaces.
        raise RuntimeError(
            f"stripes fence {fp} declares {data.get('stripes')!r}, this build "
            f"uses {LOCK_STRIPES}: migration required, refusing to guess")
    _STRIPE_MODE[_root_key(root)] = True
    return True


def activate_lock_striping(root: Path) -> bool:
    """Migrate this root to striped locking. True if this call activated it.

    CONTRACT: call ONLY while no other consumer of `root` runs (the deploy
    restart window) — the fence asserts that pre-striping lock holders are
    gone for good, which no runtime probe can prove. Idempotent; a fence
    declaring a different stripe count raises instead of being overwritten.
    """
    if _stripe_mode(root):                     # raises on count mismatch
        return False
    d = Path(root) / LOCKS_DIR
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{STRIPES_FENCE}.{os.getpid()}"
    tmp.write_text(json.dumps({"stripes": LOCK_STRIPES}))
    os.replace(str(tmp), str(_fence_path(root)))
    _STRIPE_MODE[_root_key(root)] = True
    return True


def _sweep_legacy_locks(d: Path) -> None:
    """One-shot upgrade sweep: pre-striping code left one `<key>.lock` per item.
    Runs only in stripe mode, whose fence contract guarantees no pre-striping
    process can still hold (or ever re-open) these files."""
    try:
        for f in d.iterdir():
            if f.name.endswith(".lock") and not f.name.startswith("stripe-"):
                f.unlink(missing_ok=True)
    except OSError:
        pass


@contextlib.contextmanager
def _item_lock(root: Path, item_id: str):
    """Serialize every mutation of one item's claim on a single primitive.

    A compare-then-act on a PATH cannot be made safe by narrowing it: the name
    can be rebound between the check and the act. flock closes the window
    outright, and the kernel drops it when the holder dies, so a crash cannot
    leave the item locked.

    Two namespaces, fence-selected: before activate_lock_striping runs, the
    pre-striping per-item files are used (cross-version safe during rolling
    upgrades); after, item -> stripe file bounds the namespace at LOCK_STRIPES
    inodes. Two items sharing a stripe serialize against each other — a
    contention cost, never a correctness one, because the stripe lock strictly
    contains the item lock.
    """
    striped = _stripe_mode(root)
    if striped:
        stripe = _lock_stripe(item_id)
        key = (_root_key(root), "stripe", stripe)
        lock_name = f"stripe-{stripe:02d}.lock"
    else:
        # Pre-migration: same per-item inode as pre-striping builds, so a
        # rolling-upgrade mix still mutually excludes. Unbounded until fenced.
        key = (_root_key(root), "item", item_id)
        lock_name = f"{_safe_key(item_id)}.lock"
    held = getattr(_HELD, "keys", None)
    if held is None:
        held = _HELD.keys = set()
    if key in held:
        # Re-entry (same item, or a stripe-mate) would have to bypass the lock
        # to avoid self-deadlock, and a bypass is the hole this primitive closes.
        raise RuntimeError(f"re-entrant claim operation on {item_id!r} ({key[1]})")
    # Locks live outside the claims directory: a lock file sharing that
    # namespace is picked up by anything globbing claim names.
    d = Path(root) / LOCKS_DIR
    d.mkdir(parents=True, exist_ok=True)
    if striped:
        if not getattr(_HELD, "swept_roots", None):
            _HELD.swept_roots = set()
        if _root_key(root) not in _HELD.swept_roots:
            _HELD.swept_roots.add(_root_key(root))
            _sweep_legacy_locks(d)
    fd = os.open(str(d / lock_name), os.O_CREAT | os.O_RDWR, 0o644)
    held.add(key)
    try:
        lock_fd(fd)
        yield
    finally:
        held.discard(key)
        os.close(fd)                      # closing releases the flock


def acquire_delivery_claim(root: Path, item_id: str, drainer_id: str) -> bool:
    """Take the delivery claim for an item; True only for the caller that won it."""
    with _item_lock(root, item_id):
        return _acquire_locked(root, item_id, drainer_id)


def _acquire_locked(root: Path, item_id: str, drainer_id: str) -> bool:
    """Exactly one drainer wins, via O_CREAT|O_EXCL on one canonical key.

    Local drainer exclusion ONLY. Lifting this to the room layer would make one
    agent's delivery revoke another's eligibility, which the room invariant
    forbids.
    """
    root = Path(root)
    d = _claims_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    p = _claim_path(root, item_id)
    ident = process_identity(os.getpid())
    payload = json.dumps({
        "item_id": item_id, "drainer_id": drainer_id, "pid": os.getpid(),
        "start_usec": ident.start_usec, "claimed_at": time.time(),
    }, sort_keys=True)
    try:
        fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        # Leave the (possibly torn) file in place: read_delivery_claim reports it
        # UNKNOWN. Removing it here would make a crash look like "never claimed".
        raise
    return True


def read_delivery_claim(root: Path, item_id: str) -> Optional[ClaimRecord]:
    """The claim, or None if absent. A TORN claim reads UNKNOWN, never absent.

    Absent means free. Truncated means someone crashed mid-write and we do not
    know what they had done — collapsing that to "free" is how a half-finished
    delivery gets repeated.
    """
    return _read_claim_at(_claim_path(Path(root), item_id), item_id)


def _read_claim_at(p: Path, item_id: str) -> Optional[ClaimRecord]:
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    if not raw.strip():
        return ClaimRecord(item_id, "", -1, None, 0.0, state="UNKNOWN")
    try:
        d = json.loads(raw, parse_int=_bounded_int)
    except json.JSONDecodeError:
        return ClaimRecord(item_id, "", -1, None, 0.0, state="UNKNOWN")
    except (ValueError, OverflowError):
        d = None
    # The writer emits one complete JSON object, so anything that decodes was finished:
    # invalid fields are malformed, not torn, and must not take the torn-write sweep.
    if not isinstance(d, dict):
        return _malformed_claim(p, item_id, {})
    pid, start_usec, claimed_at = d.get("pid"), d.get("start_usec"), d.get("claimed_at")
    if not (valid_pid(pid) is not None and (start_usec is None or _valid_start_usec(start_usec))
            and _valid_claimed_at(claimed_at)):
        return _malformed_claim(p, item_id, d)
    return ClaimRecord(item_id=str(d.get("item_id", item_id)),
                       drainer_id=str(d.get("drainer_id", "")),
                       pid=pid,
                       start_usec=start_usec,
                       claimed_at=float(claimed_at))


_OVERSIZE = object()


def _bounded_int(text: str) -> object:
    """An int no claim field could need decodes as a sentinel every validator rejects,
    so one oversized value spoils only its own field, not the whole record."""
    return int(text) if len(text.lstrip("-")) <= 20 else _OVERSIZE


def _malformed_claim(p: Path, item_id: str, d: dict) -> ClaimRecord:
    """UNKNOWN, keeping whatever still parses: the item id for terminal retirement,
    a valid pid and birth token for the liveness rules."""
    raw_id, raw_drainer, raw_start = d.get("item_id"), d.get("drainer_id"), d.get("start_usec")
    try:
        mtime: Optional[float] = os.stat(str(p)).st_mtime
    except OSError:
        mtime = None
    return ClaimRecord(item_id=raw_id if isinstance(raw_id, str) else item_id,
                       drainer_id=raw_drainer if isinstance(raw_drainer, str) else "",
                       pid=valid_pid(d.get("pid")) or -1,
                       start_usec=raw_start if _valid_start_usec(raw_start) else None,
                       claimed_at=0.0, state="UNKNOWN", malformed=True, file_mtime=mtime,
                       candidate_pid=_candidate_owner_pid(d.get("pid")))


def _candidate_owner_pid(raw: object) -> Optional[int]:
    """valid_pid(int(raw)) for every JSON value the reader can see, None where int() raises.
    Only ever evidence AGAINST a takeover; in a PID namespace pid 1 (true) is a drainer."""
    if type(raw) is bool or (type(raw) is float and math.isfinite(raw)):
        raw = int(raw)
    elif type(raw) is str:
        return _int_string_pid(raw)
    return valid_pid(raw)


# Exactly the characters int() strips: every c with int(c + "1" + c) == 1.
_INT_WHITESPACE = frozenset(map(chr, (
    *range(0x09, 0x0E), 0x20, 0x85, 0xA0, 0x1680, *range(0x20_00, 0x20_0B),
    0x20_28, 0x20_29, 0x20_2F, 0x20_5F, 0x3000)))
_INT_WHITESPACE_CHARS = "".join(sorted(_INT_WHITESPACE))


def _int_string_pid(raw: str) -> Optional[int]:
    """int()'s string grammar (whitespace, one '+', digit groups joined by '_'), read in
    linear time: more than 10 significant digits is past PID_MAX at any length."""
    text = raw.strip(_INT_WHITESPACE_CHARS)
    if text.startswith("+"):
        text = text[1:]
    groups = text.split("_")
    if not all(g and g.isdecimal() for g in groups):
        return None
    digits = "".join(str(unicodedata.decimal(c)) for g in groups for c in g).lstrip("0") or "0"
    return valid_pid(int(digits)) if len(digits) <= 10 else None


_START_USEC_LIMIT = 2**63
_CLAIMED_AT_BOUND = 2**53


def valid_pid(pid) -> Optional[int]:
    """`pid` when it is an int (never a bool) with 0 < pid <= PID_MAX, else None."""
    if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid <= PID_MAX:
        return None
    return pid


def _valid_start_usec(value: object) -> bool:
    return type(value) is int and 0 < value < _START_USEC_LIMIT


def _valid_claimed_at(value: object) -> bool:
    if type(value) is int:
        return -_CLAIMED_AT_BOUND <= value <= _CLAIMED_AT_BOUND
    return (type(value) is float and math.isfinite(value)
            and -_CLAIMED_AT_BOUND <= value <= _CLAIMED_AT_BOUND)


def may_reclaim_delivery(root: Path, item_id: str, ttl_seconds: float) -> bool:
    """May another drainer take this claim?

    TTL alone is never sufficient. A slow delivery is not a dead worker, so the
    owner's liveness is checked first and an ALIVE or UNKNOWN owner is never
    displaced. Only a DEAD owner past the TTL releases the item.
    """
    rec = read_delivery_claim(Path(root), item_id)
    if rec is None:
        return True                       # nothing holds it
    return _record_is_reclaimable(rec, ttl_seconds)


def _record_is_reclaimable(rec: ClaimRecord, ttl_seconds: float) -> bool:
    if rec.state == "UNKNOWN" and not rec.malformed:
        return False                      # torn: we do not know; do not steal
    # Refusing needs only a plausible owner; proving reuse needs the strict pid and token.
    owner_pid = rec.candidate_pid if rec.malformed else rec.pid
    if owner_pid is not None:
        owner = process_identity(owner_pid)
        if owner.state is OwnerState.UNKNOWN:
            return False
        if owner.state is OwnerState.ALIVE and not (
                valid_pid(rec.pid) is not None and _pid_was_reused(rec, owner)):
            return False
    if rec.malformed:
        # claimed_at is untrusted here; the filesystem's mtime is not.
        if rec.file_mtime is None:
            return False
        return (time.time() - rec.file_mtime) >= max(ttl_seconds, SWAP_GRACE_S)
    return (time.time() - rec.claimed_at) >= ttl_seconds


def _pid_was_reused(rec: ClaimRecord, owner: ProcessIdentity) -> bool:
    """Is the pid ALIVE but a DIFFERENT process than the one that claimed?

    Without this the birth token is dead weight: a recycled pid reads ALIVE, the
    liveness check returns early, and the TTL never gets a say — the item stalls
    forever rather than being redelivered.
    """
    if not (_valid_start_usec(rec.start_usec) and _valid_start_usec(owner.start_usec)):
        return False                      # cannot tell: an invalid token proves nothing
    return rec.start_usec != owner.start_usec


def _same_claim(a: ClaimRecord, b: ClaimRecord) -> bool:
    return (a.drainer_id, a.pid, a.start_usec, a.claimed_at) == \
           (b.drainer_id, b.pid, b.start_usec, b.claimed_at)


def _claim_stamp(rec: ClaimRecord) -> str:
    """One name per claim INSTANCE. A unique name per caller would let every
    drainer win its own swap, which is not a compare-and-swap at all."""
    token = f"{rec.drainer_id}|{rec.pid}|{rec.start_usec}|{rec.claimed_at!r}"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def reclaim_delivery_claim(root: Path, item_id: str, ttl_seconds: float,
                           drainer_id: str) -> bool:
    """Take over a reclaimable claim; True if THIS caller now holds it."""
    with _item_lock(root, item_id):
        return _reclaim_locked(root, item_id, ttl_seconds, drainer_id)


def _reclaim_locked(root: Path, item_id: str, ttl_seconds: float,
                    drainer_id: str) -> bool:
    """Atomically take over a reclaimable claim; True if THIS caller now holds it.

    `may_reclaim_delivery` + release + acquire is check-then-act: two drainers
    can both observe the same stale claim, and the second's release deletes the
    first's fresh claim, so both then hold the item. The rename below is the
    compare-and-swap — only one caller can move a given file.
    """
    root = Path(root)
    observed = read_delivery_claim(root, item_id)
    if observed is None:
        return _acquire_locked(root, item_id, drainer_id)
    if observed.state == "UNKNOWN" and not observed.malformed:
        # A torn claim names no owner, so no age of it condemns a live writer —
        # but past the grace period its writer is gone and it would wedge forever.
        if not _sweep_if_abandoned(_claim_path(root, item_id)):
            return False
        return _acquire_locked(root, item_id, drainer_id)
    if not _record_is_reclaimable(observed, ttl_seconds):
        return False
    src = _claim_path(root, item_id)
    # The name is derived from the OBSERVED record, so every drainer judging the
    # same claim competes for one name and O_EXCL-on-link picks a single winner.
    tomb = src.with_name(f"{src.name}.reclaim-{_claim_stamp(observed)}")
    try:
        os.link(str(src), str(tomb))
    except OSError:
        # An honest swap finishes in microseconds, so a token older than the grace
        # period is a crashed reclaim; leaving it would wedge the item forever.
        if not _sweep_if_abandoned(tomb):
            return False                  # another drainer judged this same record
        try:
            os.link(str(src), str(tomb))
        except OSError:
            return False
    taken = _read_claim_at(src, item_id)
    if taken is None or not _same_claim(taken, observed):
        return False                      # it moved on; our observation is stale
    try:
        os.unlink(str(src))
    except FileNotFoundError:
        return False
    return _acquire_locked(root, item_id, drainer_id)


def release_delivery_claim(root: Path, item_id: str, drainer_id: Optional[str] = None,
                           *, force: bool = False) -> bool:
    """Release a claim; True if one was removed.

    Two modes with DIFFERENT concurrency contracts — oracles and tests must
    model them separately, never as one "release" op:

    - Ownership-safe (default, `drainer_id` given): removes only an instance
      this drainer verified at the same serialization point as the removal
      (both under `_item_lock`). May never destroy a peer's live claim.
    - `force=True` is ADMINISTRATIVE DESTRUCTION, not a release: it removes
      whatever claim instance occupies the slot at its own unlink instant,
      a live peer's included — that is its entitlement, not a defect — and
      never one created after it completes. It carries no ownership claim,
      so "force succeeded" tells an oracle the slot was cleared, nothing
      about who owned it.

    A verify-then-unlink whose verification happened at an earlier
    serialization point than its unlink belongs to NEITHER mode; that gap is
    the reclaim-after-preemption defect class the per-item lock closes.
    """
    with _item_lock(root, item_id):
        return _release_locked(root, item_id, drainer_id, force=force)


def _release_locked(root: Path, item_id: str, drainer_id: Optional[str] = None,
                    *, force: bool = False) -> bool:
    """Release a claim; True if one was removed.

    Ownership-checked by default. An unconditional unlink is exactly what let a
    losing drainer delete the winner's claim, so the destructive form is named.
    """
    if drainer_id is None and not force:
        raise ValueError("release_delivery_claim needs a drainer_id, or force=True")
    root = Path(root)
    p = _claim_path(root, item_id)
    released = _force_release(p) if force else _release_own_instance(p, item_id, drainer_id)
    if released:
        # Swap names are CAS tokens, not state: they mean something only while a
        # peer could still hold the observation they encode, which ends here.
        for stale in _claims_dir(root).glob(f"{p.name}.reclaim-*"):
            _discard(stale)
    return released


def _discard(p: Path) -> None:
    try:
        p.unlink()
    except FileNotFoundError:
        pass


# A swap token is held across two syscalls; anything older outlived its process.
SWAP_GRACE_S = 30.0


def _sweep_if_abandoned(tomb: Path, grace_s: float = SWAP_GRACE_S) -> bool:
    """Remove a swap token whose owner died mid-swap; True if one was removed."""
    try:
        age = time.time() - os.stat(str(tomb)).st_mtime
    except OSError:
        return True                       # already gone: the retry is free
    if age < grace_s:
        return False                      # a live peer is mid-swap right now
    try:
        os.unlink(str(tomb))
    except FileNotFoundError:
        pass
    return True


def _force_release(p: Path) -> bool:
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


def _release_own_instance(p: Path, item_id: str, drainer_id: str) -> bool:
    """Release only the claim INSTANCE this caller inspected.

    Link-then-verify, never rename: a rename moves whatever occupies the slot, so
    a stale observation evicts a successor and no later step can undo that.
    """
    observed = _read_claim_at(p, item_id)
    # A torn claim has no readable owner, so nobody can prove they hold it.
    if observed is None or (observed.state == "UNKNOWN" and not observed.malformed) \
            or observed.drainer_id != drainer_id:
        return False
    tomb = p.with_name(f"{p.name}.release-{_claim_stamp(observed)}")
    try:
        os.link(str(p), str(tomb))
    except OSError:
        return False                      # a peer holds this same observation
    try:
        taken = _read_claim_at(tomb, item_id)
        if taken is None or not _same_claim(taken, observed):
            return False                  # never ours; the slot is left untouched

        # Same inode proves the slot did not turn over, so the unlink below
        # cannot remove a successor's claim.
        if not _same_inode(p, tomb):
            return False
        try:
            os.unlink(str(p))
        except FileNotFoundError:
            return False
        return True
    finally:
        _discard(tomb)


def _same_inode(a: Path, b: Path) -> bool:
    try:
        sa, sb = os.stat(str(a)), os.stat(str(b))
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


# -- item lifecycle -----------------------------------------------------------

def _items_dir(root: Path) -> Path:
    return Path(root) / ITEMS_DIR


def _item_path(root: Path, item_id: str) -> Path:
    return _items_dir(root) / f"{_safe_key(item_id)}.json"


UNREADABLE_ITEM = "unreadable-item"


def _read_item(root: Path, item_id: str) -> dict:
    """The stored record, or a fresh one only when no record exists. A record that exists
    but cannot be parsed reads as parked with a send in doubt, so it is never sent again."""
    try:
        d = json.loads(_item_path(root, item_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"item_id": item_id, "attempts": 0, "status": "QUEUED", "reason": None}
    except ValueError:
        d = None
    if isinstance(d, dict):
        return d
    return {"item_id": item_id, "attempts": 0, "status": "PARKED", "reason": UNREADABLE_ITEM,
            "unreadable": True, "dispatching": {"incarnation": None, "at": None}}


def _write_item(root: Path, item_id: str, data: dict) -> None:
    p = _item_path(Path(root), item_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def record_delivered(root: Path, item_id: str, *, provider: Optional[str] = None,
                     destination: Optional[str] = None,
                     provider_ref: Optional[str] = None) -> None:
    """Mark an item delivered and persist WHERE it went and the provider's own reference
    to it (a room message's event id).

    The log line naming provider/destination rotates; a receipt that omits them
    cannot answer "delivered to where" after that. Absent values are not stored,
    so items written before this existed read back as None rather than as a
    destination nobody observed.
    """
    d = _read_item(Path(root), item_id)
    d["status"] = "DELIVERED"
    if provider:
        d["provider"] = provider
    if destination:
        d["destination"] = destination
    if provider_ref:
        d["provider_ref"] = provider_ref
    d.pop("dispatching", None)
    _write_item(Path(root), item_id, d)
    _activity_completed(item_id)


def record_dispatching(root: Path, item_id: str, incarnation: str) -> bool:
    """Under the item lock and its claim: a send is about to leave. A later claim that
    still finds it knows that send may have landed and was never settled. False, and
    nothing written, when the record could not be parsed."""
    d = _read_item(Path(root), item_id)
    if d.get("unreadable"):
        return False
    d["dispatching"] = {"incarnation": incarnation, "at": time.time()}
    _write_item(Path(root), item_id, d)
    return True


def clear_dispatching(root: Path, item_id: str) -> None:
    """Under the item lock: the dispatch has an outcome, so nothing is left in doubt."""
    d = _read_item(Path(root), item_id)
    if d.pop("dispatching", None) is not None:
        _write_item(Path(root), item_id, d)


def released_by_operator(d: dict) -> bool:
    """A person released this item for exactly its stored payload, destination included."""
    mark = d.get("operator_release")
    return isinstance(mark, str) and mark == hashlib.sha256(
        (d.get("payload") or "").encode("utf-8")).hexdigest()


def park_unclaimed(root: Path, item_id: str, reason: str, reclaim_ttl_s: float = 300.0,
                   on_release: "Optional[Callable[[ClaimRecord], None]]" = None) -> bool:
    """Park an item no one holds, under its lock, only while it is still live and unsettled:
    never over DELIVERED, a receipt, a dispatch mark or a live claim. A claim a reclaim may
    take (a dead owner past `reclaim_ttl_s`, a torn one past its grace) goes first. False when it changed."""
    with _item_lock(Path(root), item_id):
        if not _item_path(Path(root), item_id).exists():
            return False
        d = _read_item(Path(root), item_id)
        if d.get("status") in ("DELIVERED", "PARKED") or dispatch_unsettled(d):
            return False
        rec = read_delivery_claim(Path(root), item_id)
        if rec is not None:
            if rec.state == "UNKNOWN" and not rec.malformed:
                # Torn: the same grace-period sweep the claim route uses, never a younger one.
                if not _sweep_if_abandoned(_claim_path(Path(root), item_id)):
                    return False
            elif not _record_is_reclaimable(rec, reclaim_ttl_s):
                return False
            else:
                _release_locked(Path(root), item_id, rec.drainer_id, force=True)
            if on_release is not None:
                on_release(rec)
        _park(d, reason)
        _write_item(Path(root), item_id, d)
        return True


def dispatch_unsettled(d: dict) -> bool:
    """A send that left without a completed outcome: a receipt recorded, or a mark still set."""
    return bool(d.get("provider_ref")) or isinstance(d.get("dispatching"), dict)


def record_provider_ref(root: Path, item_id: str, provider_ref: str,
                        destination: Optional[str] = None) -> bool:
    """The provider's proof that a send landed, and where, kept on the item before it is
    completed, so a crash after the send settles it as delivered instead of sending it again.
    False when the item is missing or already terminal."""
    with _item_lock(Path(root), item_id):
        if not _item_path(Path(root), item_id).exists():
            return False
        d = _read_item(Path(root), item_id)
        if d.get("status") in ("DELIVERED", "PARKED"):
            return False
        d["provider_ref"] = provider_ref
        if destination:
            d["destination"] = destination
        _write_item(Path(root), item_id, d)
        return True


def _activity_completed(item_id: str) -> None:
    """A delivered task result is the scheduler's COMPLETED. Never breaks delivery."""
    if not str(item_id).startswith("task-"):
        return
    try:
        import activity_bus as _bus
        _bus.ActivityStore().apply(_bus.LifecycleTransition(item_id, "COMPLETED", reason="delivered"))
    except Exception:  # noqa: BLE001
        pass


def item_status(root: Path, item_id: str) -> Optional[str]:
    """Public read of an item's lifecycle status (READY/CLAIMED/DELIVERED/
    PARKED...); None when no record exists or it cannot be opened. A record
    that cannot be parsed reads PARKED."""
    try:
        if not _item_path(Path(root), item_id).exists():
            return None
        return _read_item(Path(root), item_id).get("status")
    except Exception:
        return None


def attempts_for(root: Path, item_id: str) -> int:
    return int(_read_item(Path(root), item_id).get("attempts", 0))


@dataclass(frozen=True)
class RetrySchedule:
    """`window_s` is wall-clock time from the first try, or, with `tried_time`, only the time spent trying
    (tried_time.py): asleep, or with the sender off, none passes."""
    window_s: float = 600.0
    initial_delay_s: float = 2.0
    max_delay_s: float = 30.0
    min_attempts: int = 5
    tried_time: bool = False

    def __post_init__(self):
        if not all(math.isfinite(v) for v in (
                self.window_s, self.initial_delay_s, self.max_delay_s)) or not (
                0 < self.initial_delay_s <= self.max_delay_s <= self.window_s):
            raise ValueError("retry delays must be positive and within the window")
        if (not isinstance(self.min_attempts, int) or isinstance(self.min_attempts, bool)
                or self.min_attempts < 1):
            raise ValueError("minimum attempts must be a positive integer")


# A reply sent under an id its server keeps for days, or a message of the agent's own that provably never
# left: a resend cannot post it twice, so it outlasts a long outage. Any other send keeps the short default.
REPLY_RETRY = RetrySchedule(window_s=86400.0, max_delay_s=900.0, tried_time=True)
# A reply that goes out this long after it was written says when that was.
LATE_REPLY_AFTER_S = 3600.0


def written_at(written: float, now: float) -> str:
    """`written` in this machine's local time, with the date when that is not today's: "7:50 PM" or
    "December 24 at 7:50 PM"."""
    then, today = time.localtime(written), time.localtime(now)
    clock = f"{then.tm_hour % 12 or 12}:{then.tm_min:02d} {'PM' if then.tm_hour >= 12 else 'AM'}"
    if then[:3] == today[:3]:
        return clock
    return f"{time.strftime('%B', then)} {then.tm_mday} at {clock}"


def late_reply_note(written: "float | None", now: float) -> str:
    """"(written at 7:50 PM)" for a reply more than LATE_REPLY_AFTER_S old, "" for any other."""
    if written is None or not now - written > LATE_REPLY_AFTER_S:
        return ""
    when = written_at(written, now)
    return f"(written {'on' if ' at ' in when else 'at'} {when})"


def _retry_exhausted(retry: dict, now: float) -> bool:
    over = (retry["spent_s"] >= retry["deadline"] - retry["started_at"] if "spent_s" in retry
            else now >= retry["deadline"])
    return over and retry["failures"] >= retry.get("min_attempts", 5)


def retry_ready_locked(root: Path, item_id: str, schedule: RetrySchedule,
                       now: float) -> bool:
    """Called under the item lock, before acquiring a delivery claim."""
    d = _read_item(root, item_id)
    retry = d.get("retry")
    if retry is None:
        retry = {"started_at": now, "deadline": now + schedule.window_s,
                 "next_attempt_at": now, "failures": 0, "min_attempts": schedule.min_attempts,
                 "initial_delay_s": schedule.initial_delay_s,
                 "max_delay_s": schedule.max_delay_s,
                 **({"spent_s": 0.0, "counted_at": now} if schedule.tried_time else {})}
        d["retry"] = retry
        _write_item(root, item_id, d)
    try:
        valid = (isinstance(retry, dict)
                 and all(math.isfinite(retry[k]) for k in (
                     "started_at", "deadline", "next_attempt_at", "initial_delay_s", "max_delay_s"))
                 and ("spent_s" in retry or retry["started_at"] <= retry["next_attempt_at"])
                 and retry["started_at"] < retry["deadline"]
                 and 0 <= retry.get("spent_s", 0.0) < math.inf and math.isfinite(retry.get("counted_at", now))
                 and 0 < retry["initial_delay_s"] <= retry["max_delay_s"]
                 and isinstance(retry["failures"], int) and retry["failures"] >= 0
                 and isinstance(retry.get("min_attempts", 5), int)
                 and not isinstance(retry.get("min_attempts", 5), bool)
                 and retry.get("min_attempts", 5) >= 1)
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        park_item(root, item_id, "invalid-retry-state")
        return False
    if schedule.tried_time and "spent_s" not in retry:
        # Written before this kind of send counted its time spent trying: once, it gets the schedule of today, and
        # counts from here, as how much of its age was sleep is not known.
        retry.update(deadline=retry["started_at"] + schedule.window_s, min_attempts=schedule.min_attempts,
                     initial_delay_s=schedule.initial_delay_s, max_delay_s=schedule.max_delay_s,
                     spent_s=0.0, counted_at=now)
        _write_item(root, item_id, d)
    if "spent_s" not in retry and _retry_exhausted(retry, now):
        park_item(root, item_id, "retry-window-exhausted")
        return False
    # By the time spent trying it is never parked here: a real try comes before the end. A pause longer than any
    # planned one means the clock was set back.
    return now >= retry["next_attempt_at"] or (
        "spent_s" in retry and retry["next_attempt_at"] - now > retry["max_delay_s"])


def retry_failed_locked(root: Path, item_id: str, now: float) -> None:
    """Persist failure accounting and the next eligible time under the claim lock."""
    d = _read_item(root, item_id)
    retry = d["retry"]
    if "spent_s" in retry:
        last = retry.get("counted_at", now)
        retry["spent_s"] += counted_gap(last, now, retry["next_attempt_at"] - last)
        retry["counted_at"] = now
    retry["failures"] += 1
    delay = min(retry["max_delay_s"],
                retry["initial_delay_s"] * 2 ** min(retry["failures"] - 1, 30))
    left = (retry["deadline"] - retry["started_at"] - retry["spent_s"] if "spent_s" in retry
            else retry["deadline"] - now)
    retry["next_attempt_at"] = now + (min(delay, left) if left > 0 else delay)
    d["attempts"] = int(d.get("attempts", 0)) + 1
    d.pop("dispatching", None)  # a definite refusal: nothing is in doubt, in this same write
    if _retry_exhausted(retry, now):
        _park(d, "retry-window-exhausted")
    _write_item(root, item_id, d)


def note_attempt(root: Path, item_id: str) -> int:
    d = _read_item(Path(root), item_id)
    d["attempts"] = int(d.get("attempts", 0)) + 1
    d.pop("dispatching", None)
    _write_item(Path(root), item_id, d)
    return d["attempts"]


def _park(d: dict, reason: str) -> None:
    """The one way an item ends without a delivery. One that may have been posted never ends as not delivered,
    whatever ended it; `ended_by` keeps that."""
    if "maybe_posted" in d and reason != "outcome-unknown":
        d["ended_by"], reason = reason, "outcome-unknown"
    d.update(status="PARKED", reason=reason)


def park_item(root: Path, item_id: str, reason: str = "") -> None:
    """One write: a parked item carries no dispatch mark, so no crash can leave it unmarked and live."""
    d = _read_item(Path(root), item_id)
    _park(d, reason)
    d.pop("dispatching", None)
    _write_item(Path(root), item_id, d)


def withdraw_unsent(root: Path, item_id: str, matches: Callable[[str], bool]) -> bool:
    """Withdraw a published item whose payload `matches` and that never left: ready or queued, with no
    delivery claim, dispatch mark or receipt. True when no such payload is left to send (withdrawn,
    absent, refused, already delivered, or another payload); False while a send of it may be under way."""
    root = Path(root)
    with _item_lock(root, item_id):
        if not _item_path(root, item_id).exists():
            return True
        d = _read_item(root, item_id)
        if d.get("unreadable") or not matches(str(d.get("payload") or "")):
            return not d.get("unreadable")
        if d.get("status") in ("PARKED", "DELIVERED"):
            return True                             # refused, or already out: nothing left to take back
        if (d.get("status") not in ("READY", "QUEUED") or dispatch_unsettled(d) or "maybe_posted" in d
                or read_delivery_claim(root, item_id) is not None):
            return False
        _item_path(root, item_id).unlink()
        return True


def resend_epoch_for(root: Path, item_id: str) -> int:
    """The item's re-send generation. 0 until an operator requeues it.

    Read by the delivery core to derive the idempotency key, so a requeued item
    presents a NEW logical side effect the provider will not dedupe away.
    """
    try:
        return int(_read_item(Path(root), item_id).get("resend_epoch", 0) or 0)
    except (TypeError, ValueError):
        return 0


def read_item(root: Path, item_id: str) -> Optional[dict]:
    """The whole item record, or None when no record exists. Operator read."""
    if not _item_path(Path(root), item_id).exists():
        return None
    return _read_item(Path(root), item_id)


FIRST_ATTEMPTS_DIR = ".first-attempts"


def _first_attempt_path(root: Path, item_id: str) -> Path:
    return Path(root) / FIRST_ATTEMPTS_DIR / f"{_safe_key(item_id)}.json"


def _read_first_attempt(p: Path) -> Optional[float]:
    at = json.loads(p.read_text(encoding="utf-8")).get("at")
    if type(at) not in (int, float) or not math.isfinite(at):
        raise ValueError("first-attempt stamp is not a time")
    return float(at)


def note_first_attempt(root: Path, item_id: str, now: Optional[float] = None) -> Optional[float]:
    """When a send of `item_id` was first attempted: stamped once, before its item may even exist
    (publish refuses a record it did not write), so a restart keeps it. None when unreadable."""
    p = _first_attempt_path(root, item_id)
    try:
        return _read_first_attempt(p)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError):
        return None
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"item_id": item_id, "at": time.time() if now is None else now}),
                       encoding="utf-8")
        try:
            os.link(tmp, p)                     # create-if-absent: the first writer's stamp stands
        except FileExistsError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
        return _read_first_attempt(p)
    except (OSError, ValueError, AttributeError):
        return None


def forget_first_attempt(root: Path, item_id: str) -> None:
    """Drop `item_id`'s first-attempt stamp once its result is settled."""
    with contextlib.suppress(OSError):
        _first_attempt_path(root, item_id).unlink(missing_ok=True)


def effective_item_id(root: Path, item_id: str, no_send: bool) -> str:
    """The item a result for `item_id` is delivered under: a suppressed close for an item that is delivered
    or parked rides its own record, so a reply given up on never keeps its task open."""
    settled = (read_item(root, item_id) or {}) if no_send else {}
    return f"{item_id}.lease-close" if settled.get("status") in ("DELIVERED", "PARKED") else item_id


def closed_without_it(root: Path, item_id: str) -> bool:
    """Whether the task of a parked item was closed since by a result that shows nothing: nobody waits for
    the parked text any more."""
    return (read_item(root, f"{item_id}.lease-close") or {}).get("status") == "DELIVERED"


PROOF_VERSION = 1


def new_publication_id() -> str:
    """A fresh identity for one publish or requeue by this writer (never a clock value)."""
    return uuid.uuid4().hex


def _proof_binding(payload: str, publication_id) -> str:
    """What a stamped proof vouches for: this version, the stored payload and the
    publication that wrote them. It only ever decides archive versus quarantine."""
    return hashlib.sha256(json.dumps([PROOF_VERSION, payload, publication_id]).encode("utf-8")).hexdigest()


def source_proof(record: Optional[dict]) -> Optional[str]:
    """The record's source digest, trusted only from this writer's stamp
    (`proof_version`) and only while its binding still matches the stored payload
    and publish; main's records, earlier heads' and unknown shapes have none."""
    if not record:
        return None
    proof, payload = record.get("source_ready_sha256"), record.get("payload")
    if (record.get("proof_version") != PROOF_VERSION or not proof or not isinstance(payload, str)
            or not record.get("publication_id")
            or record.get("source_payload_sha256") != _proof_binding(payload, record.get("publication_id"))):
        return None
    return proof


def source_proof_fields(source_ready_sha256: Optional[str], payload: str, publication_id: str) -> dict:
    """Every source-proof field, written atomically with the payload and publication they vouch for."""
    fields = {"publication_id": publication_id}
    if source_ready_sha256:
        fields.update(proof_version=PROOF_VERSION, source_ready_sha256=source_ready_sha256,
                      source_payload_sha256=_proof_binding(payload, publication_id))
    return fields


def source_digest(ready_body: str) -> str:
    """The digest an outbox record keeps of the result it was built from: the
    readiness-normalized body, so surrounding whitespace is the same source."""
    return hashlib.sha256(ready_body.encode("utf-8")).hexdigest()


def delivered_body_differs(root: Path, item_id: str, ready_body: Optional[str]) -> bool:
    """True when the id is DELIVERED and a live result whose ready body is
    `ready_body` was never provably what was sent (None: nothing provable).
    Decided on the record's source proof (`source_proof`), valid only while it
    describes the stored payload. A record without a valid proof (an earlier
    `source_sha256`, or a payload replaced without it) proves only a source
    identical to its stored wire body; any marker a path strips or acts on
    ([dm-only], [channel:], [file:]...) makes it unprovable."""
    d = read_item(root, item_id)
    if not d or d.get("status") != "DELIVERED":
        return False
    if ready_body is None:
        return True
    proof = source_proof(d)
    if proof:
        return proof != source_digest(ready_body)
    try:
        stored = json.loads(d.get("payload") or "")
    except (TypeError, ValueError):
        return True
    return not isinstance(stored, dict) or stored.get("body") != ready_body


# The outbox of the files that go with answers: what became of one is said in its answer, never as a lost reply.
RESULT_FILES_ROOT = ".outbox-result-files"


def items_of(root: Path, prefix: str) -> list[dict]:
    """The item records whose id starts with `prefix`, without reading the others. One that cannot be parsed is
    listed as PARKED `unreadable-item`, without its id."""
    readable = _safe_key(prefix).rsplit(".", 1)[0]
    found = []
    for p in _items_dir(Path(root)).glob(f"{glob.escape(readable)}*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            d = None
        if not isinstance(d, dict):
            found.append({"status": "PARKED", "reason": UNREADABLE_ITEM})
        elif str(d.get("item_id") or "").startswith(prefix):
            found.append(d)
    return found


def note_done(root: Path, item_id: str, now: float) -> None:
    """The work this item belonged to is finished: the same work done again is not this item's."""
    with _item_lock(Path(root), item_id):
        d = _read_item(Path(root), item_id)
        _write_item(Path(root), item_id, {**d, "done_at": now})


def note_block(root: Path, item_id: str, now: float) -> "tuple[int, float]":
    """One more try of this item met a content filter's page. (how many by now, when the
    first came), kept with the item, so a sender that makes one try per process counts on."""
    with _item_lock(Path(root), item_id):
        d = _read_item(Path(root), item_id)
        kept = d.get("blocks")
        count, first = kept if (isinstance(kept, list) and len(kept) == 2 and type(kept[0]) is int
                                and type(kept[1]) in (int, float) and math.isfinite(kept[1])) else (0, now)
        d["blocks"] = [count + 1, first]
        _write_item(Path(root), item_id, d)
    return count + 1, first


# A repeat is safe only while the server still knows its key, which a restart of it ends: so soon, or not at all.
REPEAT_WITHIN_S = 300.0


def _running_clock() -> float:
    """Seconds no clock change moves; they go on while the computer sleeps, and start again when it does.
    On Linux only CLOCK_BOOTTIME counts the sleep, on a Mac CLOCK_MONOTONIC does."""
    clock = getattr(time, "CLOCK_BOOTTIME", getattr(time, "CLOCK_MONOTONIC", None))
    return time.monotonic() if clock is None else time.clock_gettime(clock)


def repeat_mark(now: float) -> dict:
    """The date `too_late_to_repeat` reads, on both clocks."""
    return {"at": now, "running": _running_clock()}


def date_older_tries(d: dict) -> bool:
    """For an item written before unclear answers were dated, which `refusals` tells: what its failed tries met is not
    known, so it may have been posted at the first. Whether `d` was changed."""
    if "refusals" in d:
        return False
    d["refusals"], retry = 0, d.get("retry")
    if isinstance(retry, dict) and retry.get("failures") and "maybe_posted" not in d:
        d["maybe_posted"] = repeat_mark(retry.get("started_at"))
    return True


def note_refusal(root: Path, item_id: str, now: float, maybe_posted: bool, counted: bool = True) -> int:
    """How often this item was refused by now, tries that never connected apart; `maybe_posted`: this answer leaves
    open whether it was posted. The first such one is dated, and its date stays. Not `counted`: no refusal."""
    with _item_lock(Path(root), item_id):
        d = _read_item(Path(root), item_id)
        count = d["refusals"] = int(d.get("refusals", 0)) + counted
        if counted and count == 1 and isinstance(d.get("retry"), dict):
            d["retry"]["failures"] = 0      # somebody answers now: the pauses are short again
        if maybe_posted:
            d.setdefault("maybe_posted", repeat_mark(now))
        _write_item(Path(root), item_id, d)
        return count


def too_late_to_repeat(d: dict, now: float) -> bool:
    """Whether an item that may have been posted must not go out again. Either clock says so, also one that was
    set back or started again, and a date that cannot be read."""
    if "maybe_posted" not in d:
        return False
    try:
        gaps = now - d["maybe_posted"]["at"], _running_clock() - d["maybe_posted"]["running"]
        return not all(0 <= gap <= REPEAT_WITHIN_S for gap in gaps)
    except (TypeError, KeyError):
        return True


def list_items(root: Path, status: Optional[str] = None) -> list[dict]:
    """Every item record, newest id order, optionally filtered by status. A record that
    cannot be read or parsed is listed as PARKED `unreadable-item` by its file name; its
    item id cannot be recovered from that name, so it carries none."""
    d = _items_dir(Path(root))
    if not d.is_dir():
        return []
    out: list[dict] = []
    for p in sorted(d.glob("*.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rec = None
        if not isinstance(rec, dict):
            rec = {"status": "PARKED", "reason": UNREADABLE_ITEM, "unreadable": True, "file": p.name}
        if status is None or rec.get("status") == status:
            out.append(rec)
    return out


class RequeueOutcome(str, Enum):
    """Only REQUEUED means this call moved the item; the others touched
    nothing, which is what makes a repeated requeue safe to script. UNREADABLE:
    the record exists but cannot be parsed, so there is no payload to requeue."""

    REQUEUED = "requeued"
    NOT_PARKED = "not-parked"
    ABSENT = "absent"
    UNREADABLE = "unreadable"


def requeue_item(root: Path, item_id: str, *, reset_attempts: bool = False,
                 operator: Optional[str] = None,
                 reason: Optional[str] = None) -> RequeueOutcome:
    """Operator recovery: PARKED -> QUEUED. See `requeue_item_with_epoch`."""
    return requeue_item_with_epoch(root, item_id, reset_attempts=reset_attempts,
                                   operator=operator, reason=reason)[0]


def requeue_item_with_epoch(root: Path, item_id: str, *, reset_attempts: bool = False,
                            operator: Optional[str] = None,
                            reason: Optional[str] = None,
                            payload: Optional[str] = None,
                            operator_release: bool = False) -> "tuple[RequeueOutcome, Optional[int]]":
    """Operator recovery: PARKED -> QUEUED as ONE atomic transition.

    Refuses anything not PARKED, and a record that could not be parsed (it has no
    payload to send). That is what makes it idempotent AND keeps it
    from creating a second delivery: a live claim only exists on an item that is
    not parked, so this can never destroy one. The force-release below therefore
    clears a residue of the parked attempt, never a peer's in-flight work.

    Ordering is crash-shaped: the claim goes first, the status last. A crash
    between them leaves the item PARKED with no claim -- unchanged from the
    operator's view, and a re-run completes it. The reverse order would publish
    QUEUED while a stale claim still blocked every drain.

    `reset_attempts` is opt-in per the operator brief. Left False on an item
    already at MAX_ATTEMPTS, the next failure re-parks it immediately; that is
    the intended "one more try" semantic, and --reset-attempts is the full
    budget.

    Returns the epoch written under the lock (None unless REQUEUED): a later
    read can see a peer's re-requeue, and a rollback keyed on it undoes theirs.
    A requeue keeps the stored payload unless `payload` replaces it: only for a send that
    provably never left, whose destination has moved since. `operator_release` records that a
    person released exactly the stored payload (see released_by_operator); automation never sets it.
    """
    root = Path(root)
    with _item_lock(root, item_id):
        if not _item_path(root, item_id).exists():
            return RequeueOutcome.ABSENT, None
        d = _read_item(root, item_id)
        if d.get("unreadable"):
            return RequeueOutcome.UNREADABLE, None
        if d.get("status") != "PARKED":
            return RequeueOutcome.NOT_PARKED, None
        _release_locked(root, item_id, force=True)
        if d.get("reason") == "outcome-unknown" or dispatch_unsettled(d):
            d["prior_outcome_unknown"] = True  # an earlier send may be visible; never cleared
        d["resend_epoch"] = int(d.get("resend_epoch", 0) or 0) + 1
        d["status"] = "QUEUED"
        d["reason"] = None
        if reset_attempts:
            d["attempts"] = 0
            d.pop("retry", None)
            d["refusals"] = 0
        d.setdefault("refusals", 0)     # a person asked: not an older item whose tries are dated
        d.pop("dispatching", None)  # the operator's resend is deliberate
        d.pop("maybe_posted", None)     # and goes under a key of its own
        d.pop("ended_by", None)
        d["requeued_at"] = time.time()
        d["requeued_by"] = operator or "unknown"
        d["requeue_reason"] = reason or ""
        if payload is not None:
            d["payload"] = payload
        d.pop("operator_release", None)
        if operator_release:
            d["operator_release"] = hashlib.sha256((d.get("payload") or "").encode("utf-8")).hexdigest()
        proof = source_proof(d)
        for field in ("proof_version", "source_ready_sha256", "source_payload_sha256"):
            d.pop(field, None)
        d.update(source_proof_fields(proof, d.get("payload") or "", new_publication_id()))
        _write_item(root, item_id, d)
        return RequeueOutcome.REQUEUED, d["resend_epoch"]
