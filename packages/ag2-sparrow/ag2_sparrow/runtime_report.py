"""What a connector knows of its own runtime (the model, the sign-in, the usage), for the heartbeat of the gateway
bridge that serves it.

The connector and the bridge are separate processes. The connector writes one small private file when it learns
something, in the bridge's own state dir, where its cards already wait for the bridge (never the agent's state,
which keeps no full address); the bridge only reads it, so a beat never waits on a runtime or a provider:

    <bridge state dir>/runtime-report.json (0600, written whole then renamed in)
    {"v": 1, "runtime": "<the runtime's own name>", "at": <epoch s>,
     "model": {"id", "name"} | null, "plan": str | null, "email": str | null, "signin_at": <epoch s> | null,
     "quota": {"status": "ok" | "not_logged_in" | "token_expired", "checked_at": <epoch s>,
               "windows": [{"label", "used_pct", "resets_at": <epoch s> | null}]} | null,
     "scope": "<hash of all the runtime names of the account>" | null}

`Reader.blocks` makes it the heartbeat's `runtime_profile` (runtime_profile.v1) and `quota_status` (quota_status.v2)
from one read, and `Report.tell_signin` writes an account and its usage in one write, so no beat pairs one account
with another's usage. What a connector does not know is null and is left out: never a guess, never a 0.
`scope` tells whether usage is still this sign-in's: one address can belong to two workspaces, so an address alone
never does. It is only compared here, by the connector, and no block carries it. The report holds no token, code or key, and a connector never puts one in. The email is the owner's: the broker
serves it to the agent's owner alone, as it does every profile's `identity`.

The owner turns it off per agent (`set_on`: the adapter CLI's `runtime-report --set off`, or an install with
`--no-runtime-report`). The choice is kept in the same dir as `runtime-report-setting.json`, which the connector and the
bridge each read at every use, so no launcher or service file has to pass it on. While it is off the report is only
{"v": 1, "runtime", "at", "off": true}, and the bridge sends blocks that name no account, model or usage: a broker keeps
the last block it was sent, so sending none would leave the old one there.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from . import bounded_file_read, claude_signin_rules as rules

VERSION, FILE, SETTING = 1, "runtime-report.json", "runtime-report-setting.json"
SWITCH = "SPARROW_RUNTIME_REPORT"       # over the setting, for a process that has it: _ON or _OFF, else no say
_ON, _OFF = ("on", "1", "true", "yes"), ("off", "0", "false", "no")
QUOTA_CAPABILITY, QUOTA_FIELD = "quota_status.v2", "quota_status"
OK, NOT_LOGGED_IN, TOKEN_EXPIRED = "ok", "not_logged_in", "token_expired"
STATUSES = (OK, NOT_LOGGED_IN, TOKEN_EXPIRED)
MAX_WINDOWS, LABEL_MAX = 12, 64
MAX_BYTES = 64 * 1024
UNKNOWN_MODEL, NOT_REPORTED = "unknown", "Not reported"
AHEAD_S = 60.0
REFRESH_S = 60.0                    # the same facts told again move the report's time no sooner than this
QUOTA_MAX_AGE_S = 86400.0           # usage, and the address, last confirmed longer ago than this is not reported
_EPOCH_MIN, _EPOCH_MAX = 1_500_000_000, 4_102_444_800
_RUNTIME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*(?:\[[A-Za-z0-9._-]+\])?")
_MINUTES = ((1440, "day"), (60, "hour"), (1, "minute"))


def _epoch(value: Any) -> Optional[int]:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and _EPOCH_MIN <= value <= _EPOCH_MAX:
        return int(value)
    return None


def _label(value: Any) -> Optional[str]:
    text = value.strip() if isinstance(value, str) else ""
    return text if 1 <= len(text) <= LABEL_MAX and text.isprintable() else None


def limit_label(value: Any) -> Optional[str]:
    """A limit's name a client may show (a model's name included): one printable line, no address, no id-like run."""
    if isinstance(value, str) and 1 <= len(value) <= 32 and value == value.strip() and value.isprintable() \
            and "@" not in value and not rules._ID_RUN.search(value):
        return value
    return None


def span(minutes: Any) -> Optional[str]:
    """A window's length in words ("5-hour", "7-day"), None for anything but a positive number of minutes."""
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes <= 0:
        return None
    size, word = next((s, w) for s, w in _MINUTES if minutes % s == 0)
    return "%d-%s" % (minutes // size, word)


def window(label: Any, used_pct: Any, resets_at: Any) -> Optional[dict]:
    """One usage window, None when its label or its number is missing or unusable; an unreadable reset is null."""
    name = _label(label)
    if name is None or isinstance(used_pct, bool) or not isinstance(used_pct, (int, float)) \
            or not math.isfinite(used_pct) or used_pct < 0:
        return None
    return {"label": name, "used_pct": min(float(used_pct), 100.0), "resets_at": _epoch(resets_at)}


def scope_of(*named: Any) -> str:
    """One hash of everything a runtime names of an account; the parts themselves are not kept."""
    return hashlib.sha256(json.dumps(named).encode("utf-8")).hexdigest()


class Report:
    """A connector's own side: `tell` what it learned; the file is written when that changed something or was confirmed again.
    Never raises, and never fails a turn: with no bridge state dir nothing is written, and a failed write is logged."""

    def __init__(self, bridge_state, runtime: str, log: Callable = lambda *a: None, clock: Callable[[], float] = time.time):
        self.path = Path(str(bridge_state)) / FILE if bridge_state else None
        self.runtime, self._log, self._clock = runtime, log, clock
        self.held = {"model": None, "plan": None, "email": None, "quota": None, "scope": None, "signin_at": None}
        if self._off():
            self._clear()
        kept = _load(self.path) if self.path else {}
        if kept.get("runtime") == runtime:
            self.held.update({k: kept[k] for k in self.held if k in kept})
        elif kept:
            _remove(self.path)          # another runtime's: nothing of it is this one's to carry
        self._at = 0.0

    def _off(self) -> bool:
        return self.path is not None and self.path.parent.is_dir() and not enabled(self.path.parent)

    def _clear(self) -> None:
        try:
            clear(self.path.parent, self.runtime, self._clock())
        except OSError as e:
            self._log("runtime report not cleared:", type(e).__name__)

    def _tell(self, confirm: bool = False, **changes) -> None:
        """Keep `changes` (model, plan, email, quota) and write the report when they differ from it, or it is REFRESH_S old.
        `confirm`: the sign-in itself was just told, which dates the address (`signin_at`)."""
        now = self._clock()
        due = confirm and bool(changes.get("email")) and not 0 <= now - (self.held.get("signin_at") or 0) < REFRESH_S
        if all(self.held.get(k) == v for k, v in changes.items()) and not due and 0 <= now - self._at < REFRESH_S:
            return
        self.held.update(changes)
        if confirm:
            self.held["signin_at"] = int(now) if changes.get("email") else None
        if not self.path or not self.path.parent.is_dir():
            return
        if self._off():
            self._at = 0.0          # switched on again, the next tell writes
            self._clear()
            return
        try:
            from .detached_login import write_private       # POSIX only, and the bridge imports this module anywhere
            write_private(self.path, {"v": VERSION, "runtime": self.runtime, "at": int(now), **self.held})
            self._at = now
            if self._off():         # switched off while it was written
                self._clear()
        except Exception as e:  # noqa: BLE001 - advisory: the turn goes on without it
            self._at = 0.0          # the file is behind `held`: the next tell writes it, changed or not
            self._log("runtime report not written:", type(e).__name__)

    def tell_model(self, model_id: Any, name: Any = None) -> None:
        if model_id:
            self._tell(model={"id": str(model_id), "name": str(name or model_id)})

    def tell_signin(self, status: str, email: Any = None, plan: Any = None, windows=None,
                    scope: Optional[str] = None) -> None:
        """The account, its plan and its usage, in one write. With `windows` None the usage is not read anew: the held
        one stays only while `scope` (scope_of) is known and is the one it was read on. Dropped usage is told as
        an empty list, so that a receiver drops it too."""
        email, quota = email or None, self.held.get("quota")
        same = self.in_scope(scope) and email == self.held.get("email") and isinstance(quota, dict) and quota.get("status") == status
        if windows is not None or not same:
            quota = self._quota(status, windows or ())
        self._tell(confirm=True, email=email, plan=plan, quota=quota, scope=scope)

    def in_scope(self, scope: Optional[str]) -> bool:
        """Whether what is reported was learned on the sign-in `scope`; False when either is not known."""
        return bool(scope) and scope == self.held.get("scope")

    def tell_usage(self, windows) -> None:
        """Usage read anew on the sign-in already told."""
        self._tell(quota=self._quota(OK, windows))

    def switched(self, status: Optional[str]) -> None:
        """The account changed and the new one has said nothing yet: no account is named, and the old one's usage is
        replaced by an empty list. `status` is OK while a sign-in is there, NOT_LOGGED_IN when none is; None, when
        that is not known, leaves the block out, and a receiver then keeps the last one it was sent."""
        if status is None:
            self.forget_signin()
        else:
            self.tell_signin(status, windows=())

    def forget_signin(self) -> None:
        self._tell(email=None, plan=None, quota=None, scope=None, signin_at=None)

    def _quota(self, status: str, windows) -> dict:
        """A quota part told now; one that replaces windows is dated after them even within the same second."""
        held, now = self.held.get("quota"), int(self._clock())
        last = _epoch(held.get("checked_at")) if isinstance(held, dict) else None
        if last is not None and not windows and held.get("windows") and 0 <= last - now < REFRESH_S:
            now = last + 1
        return {"status": status, "checked_at": now, "windows": list(windows)}


def _load(path) -> dict:
    data, _why = bounded_file_read.read_regular_bytes(str(path), MAX_BYTES, follow=False, private=True)
    try:
        got = json.loads(data.decode("utf-8")) if data is not None else None
    except (UnicodeDecodeError, ValueError, RecursionError):
        got = None
    return got if isinstance(got, dict) and got.get("v") == VERSION and _RUNTIME.fullmatch(str(got.get("runtime"))) else {}


def _model_id(value: Any) -> Optional[str]:
    """The model's id as the block's pattern allows it: other characters (a vendor path, a tag) become `-`."""
    if not isinstance(value, str):
        return None
    mid = re.sub(r"[^A-Za-z0-9._+\[\]-]+", "-", value.strip())
    mid = re.sub(r"^[^A-Za-z0-9]+", "", mid)[:64]
    return mid if mid and _MODEL_ID.fullmatch(mid) else None


def setting(state_dir) -> bool:
    """The owner's choice for the agent whose bridge keeps its state in `state_dir`: on unless recorded as off. One that
    is there and cannot be read counts as off."""
    data, why = bounded_file_read.read_regular_bytes(os.path.join(str(state_dir), SETTING), MAX_BYTES, follow=False,
                                                     private=True)
    if data is None:
        return not why
    try:
        return json.loads(data.decode("utf-8")).get("on") is True
    except (AttributeError, UnicodeDecodeError, ValueError, RecursionError):
        return False


def enabled(state_dir) -> bool:
    """Whether the report is on for `state_dir`: SPARROW_RUNTIME_REPORT where it says so, else the setting."""
    said = str(os.environ.get(SWITCH) or "").strip().lower()
    return said in _ON or said not in _OFF and setting(state_dir)


def _put(path: Path, data: dict) -> None:
    """`data` at `path`, owner-only, in one step; its own name while it is written, since more than one process does."""
    tmp = "%s.%d.%s.tmp" % (path, os.getpid(), os.urandom(4).hex())
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, str(path))
    finally:
        _remove(tmp)


def clear(state_dir, runtime: str, now: float) -> None:
    """The report of `state_dir` without anything in it but the runtime's name, half-written copies included."""
    path = Path(str(state_dir)) / FILE
    _remove(str(path) + ".tmp")
    old = _load(path)
    if not old.get("off") or old["runtime"] != runtime:
        _put(path, {"v": VERSION, "runtime": runtime, "at": int(now), "off": True})


def set_on(state_dir, runtime: str, on: bool) -> None:
    """Record the owner's choice; off also takes away what was written. Raises OSError when it could not."""
    folder = Path(str(state_dir))
    folder.mkdir(parents=True, exist_ok=True)
    _put(folder / SETTING, {"v": VERSION, "on": bool(on)})
    if not on:
        clear(folder, runtime, time.time())


def command(state_dir, runtime: str, wanted: "Optional[str]", out=print) -> int:
    """The adapter CLI's `runtime-report [--set on|off]`: one JSON line, exit 0, or 1 with `error` when not recorded."""
    problem = ""
    if wanted:
        try:
            set_on(state_dir, runtime, wanted == "on")
        except OSError as e:
            problem = "the choice could not be recorded, or the old report not removed (%s)" % type(e).__name__
    out(json.dumps(dict({"on": setting(state_dir)}, **({"error": problem} if problem else {}))))
    return 1 if problem else 0


def _remove(path) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def runtime_of(command: str) -> Optional[str]:
    """The runtime whose connector writes a report, named by its install command; None for a command that writes none."""
    m = re.fullmatch(r"ag2-sparrow-([a-z0-9]+)-local", str(command))
    return m.group(1) if m else None


def drop_other_runtimes(state_dir, command: str) -> None:
    """The shared installer, connecting `state_dir` for `command`: a report another runtime left there is removed."""
    path = Path(str(state_dir)) / FILE
    kept = _load(path)
    if kept and kept.get("runtime") != runtime_of(command):
        _remove(path)


def nothing(runtime: str, now: float) -> Tuple[dict, dict]:
    """(runtime_profile, quota_status) that replace what a broker holds, naming no account, model, plan or usage."""
    return ({"v": 1, "reported_at": int(now), "switch_options": [], "plan": None, "workers": [],
             "model": {"id": UNKNOWN_MODEL, "display_name": NOT_REPORTED, "runtime": runtime}},
            {"v": 2, "provider": runtime, "status": OK, "checked_at": int(now), "windows": []})


def profile(report: dict, now: float) -> Optional[dict]:
    """The report's runtime_profile.v1 block; None without a usable model, which the block must name. The
    address goes out only while its sign-in was told within QUOTA_MAX_AGE_S, and not when that date is
    more than AHEAD_S ahead of the clock."""
    model, at = report.get("model"), _epoch(report.get("at"))
    mid = (_model_id(model.get("id")) or UNKNOWN_MODEL) if isinstance(model, dict) and isinstance(model.get("id"), str) \
        else None
    if at is None or mid is None:
        return None
    plan = report.get("plan")
    block = {"v": 1, "reported_at": at,
             "model": {"id": mid, "display_name": _label(model.get("name")) or mid, "runtime": report["runtime"]},
             "switch_options": [], "plan": rules.plan(plan, None), "workers": []}
    confirmed = _epoch(report.get("signin_at")) or at
    who = rules.identity(report.get("email"), None) if -AHEAD_S <= now - confirmed < QUOTA_MAX_AGE_S else None
    return {**block, "identity": who} if who else block


def quota(report: dict, now: float) -> Optional[dict]:
    """The report's quota_status.v2 block; None when it names no known sign-in state, or one learned too long ago.
    A window that is over is left out, and one that cannot be read is never a 0."""
    kept = report.get("quota")
    kept = kept if isinstance(kept, dict) else {}
    at, status = _epoch(kept.get("checked_at")), kept.get("status")
    if at is None or not -AHEAD_S <= now - at < QUOTA_MAX_AGE_S or status not in STATUSES:
        return None
    rows = {}
    for w in kept.get("windows") if status == OK and isinstance(kept.get("windows"), list) else []:
        row = window(w.get("label"), w.get("used_pct"), w.get("resets_at")) if isinstance(w, dict) else None
        if row and (row["resets_at"] is None or row["resets_at"] > now):
            rows.setdefault(row["label"], row)
    return {"v": 2, "provider": report["runtime"], "status": status, "checked_at": at,
            "windows": list(rows.values())[:MAX_WINDOWS]}


class Reader:
    """The bridge's side: the report in its own state dir. Never raises; (None, None) when there is none, and `nothing`
    while it is off. A report the connector left, not running since it was turned off, is cleared here."""

    def __init__(self, bridge_state: Callable[[], Any], clock: Callable[[], float] = time.time):
        self._state, self._clock = bridge_state, clock

    def blocks(self) -> Tuple[Optional[dict], Optional[dict]]:
        """(the runtime_profile block, the quota_status block) of one and the same report: read once, so a write that
        lands meanwhile is in both or in neither."""
        try:
            folder, now = str(self._state()), self._clock()
            report = _load(os.path.join(folder, FILE))
            if report and (report.get("off") or not enabled(folder)):
                with contextlib.suppress(OSError):
                    clear(folder, report["runtime"], now)
                return nothing(report["runtime"], now)
            return profile(report, now), quota(report, now)
        except Exception:  # noqa: BLE001 -- advisory; the beat goes out without them
            return None, None
