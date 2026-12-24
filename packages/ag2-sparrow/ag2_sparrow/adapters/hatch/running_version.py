"""Whether the running Sparrow is the installed one, and the one restart that makes it so.

New files on disk change nothing in a Sparrow that already runs: only a restart loads them. `behind` compares the
proven lock holder with the install; `bring_current` restarts it, at most once per installed version, and waits while
an answer is in progress, for at most DEFER_S. The journal (JOURNAL) is written before the stop, so a crash in between
never adds a second restart. Messages wait on disk and at the relay while Sparrow is stopped."""
from __future__ import annotations

import json
import time
from pathlib import Path

from ... import _dirs, diagnostics, gateway_instance, installed_package, outbox, workspace_lock
from ...persisted_number import bounded_number
from . import cli as _cli, liveness

RESTART_PENDING = "restart-pending"
JOURNAL = "hatch-listener-restart.json"
# An answer in progress holds the restart back this long, then it happens anyway.
DEFER_S = 45 * 60
ACTIVITY_FRESH_S = 5 * 60
KEPT_VERSIONS = 50
# A unit whose Sparrow ended starts the next one by itself after its RestartSec, with some room.
UNIT_RESTART_S = 15


def _began(pid: int) -> "float | None":
    """When `pid` started, read from the system itself: a small host may have no `ps`."""
    started = outbox.process_identity(pid).start_usec
    return started / 1e6 if started else None


def running(cfg: dict) -> "tuple[int, str | None, dict, dict] | None":
    """(pid, version, lock, status) of the Sparrow proven to hold the lock by its command line and exact process
    start; the version None and the status empty when that process wrote none."""
    from . import keepalive
    state, instance = liveness.state_dir(cfg), liveness.instance(cfg)
    lock = _cli._lock_record(state, instance)
    pid = _cli.live_lock_holder(lock)
    if pid is None or not _cli.canonical_lock(lock, state, instance) or keepalive.unproven_holder(lock, pid):
        return None
    status = liveness.read_status(state, instance) or {}
    if status.get("pid") != pid or not workspace_lock.same_start(lock.get("proc_start"), status.get("proc_start")):
        status = {}
    return pid, diagnostics.version_field(status.get("package_version")), lock, status


def behind(cfg: dict) -> "dict | None":
    """{pid, lock, running, installed} when the running Sparrow is not the installed version. One that states no
    version is judged by time: it started before the installed files were put in place. None when that is not shown."""
    installed, found = installed_package.version(), running(cfg)
    if installed is None or found is None:
        return None
    pid, version, lock, _status = found
    if version is None:
        began, changed = _began(pid), installed_package.changed_at()
        # Some clocks give whole seconds, so only a change a full second after the start is later.
        if began is None or changed is None or changed < began + 1:
            return None
    elif version == installed:
        return None
    return {"pid": pid, "lock": lock, "running": version, "installed": installed}


def versions(cfg: dict) -> str:
    """` running=<version> installed=<version>` for the status line; empty for a source tree."""
    installed = installed_package.version()
    if installed is None:
        return ""
    found = running(cfg)
    word = "none" if found is None else found[1] or ("an-older-one" if behind(cfg) else "unknown")
    return f" running={word} installed={installed}"


def answer_in_progress(cfg: dict, now: float) -> "str | None":
    """Why a restart should wait: an answer is queued or being sent, or a worker is on an open task."""
    from . import keepalive
    results = Path(cfg.get("RESULT_DIR") or _dirs.result_dir())
    try:
        if any(p.suffix == ".txt" and not p.name.startswith(".") for p in results.iterdir()):
            return "an answer is waiting to be sent"
        if any(any((root / outbox.CLAIMS_DIR).glob("*.claim")) for root in results.glob(".*outbox*")):
            return "an answer is being sent"
    except FileNotFoundError:
        pass
    except OSError:
        return "the results folder cannot be read, so whether an answer waits is unknown"
    if keepalive._within(now, keepalive._mtime(keepalive._activity_file(cfg)), ACTIVITY_FRESH_S) \
            and keepalive.open_tasks(cfg, now)[0]:
        return "a worker is on an open task"
    return None


def _journal_path(cfg: dict) -> Path:
    return liveness.state_dir(cfg) / JOURNAL.replace(".json", f"{gateway_instance.suffix(liveness.instance(cfg))}.json")


def _journal(cfg: dict) -> "dict | None":
    """{restarted: [versions], version, since}; empty when there is none, None when it cannot be read as one."""
    try:
        got = json.loads(_journal_path(cfg).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"restarted": []}
    except (OSError, ValueError):
        return None
    ok = isinstance(got, dict) and isinstance(got.get("restarted"), list) \
        and all(isinstance(v, str) for v in got["restarted"])
    return got if ok else None


def _save(cfg: dict, journal: dict) -> None:
    _cli._write(_journal_path(cfg), json.dumps(journal, sort_keys=True) + "\n", 0o600)


def pending_since(cfg: dict, installed: str, now: float) -> "float | None":
    """When this installed version was first seen not running, else when its files were put in place."""
    journal = _journal(cfg) or {}
    since = bounded_number(journal.get("since"), 0, now) if journal.get("version") == installed else None
    changed = installed_package.changed_at() if since is None else None
    return since if changed is None else min(now, changed)


def _await_current(cfg: dict, old: dict, since: float, installed: str, wait_s: float) -> "tuple[bool, str]":
    """True once another Sparrow than the one that wrote lock `old` holds the lock, is connected after `since` and
    itself states the installed version; else what is missing after `wait_s`. Connected alone is not enough: a
    service may start another copy."""
    deadline = time.monotonic() + wait_s
    while True:
        now = running(cfg)
        if now is None or now[2].get("proc_start") == old.get("proc_start"):
            detail = "no other Sparrow holds the lock"
        else:
            pid, version, _lock, status = now
            at = bounded_number(status.get("written_at"), 0, 1e11)
            if status.get("connected") is not True or at is None or at <= since:
                detail = f"Sparrow pid {pid} is running but not connected"
            elif version != installed:
                detail = f"Sparrow pid {pid} is connected but runs {version or 'an unstated version'}, not {installed}"
            else:
                return True, f"Sparrow pid {pid} now holds the lock, is connected and runs {installed}"
        if time.monotonic() >= deadline:
            return False, f"{installed} is not running {wait_s:g}s later ({detail})"
        time.sleep(0.5)


def _start_only(cfg: dict, owner: "str | None", pid: int) -> str:
    """Start a Sparrow the way `owner` said when `pid` was judged, and say what was done. Nothing here restarts,
    resets or stops anything: a unit gets a bare `start` while it is down, and with no unit a detached Sparrow is
    spawned, which ends by itself when another holds the lock. A manager that changed meanwhile is left to its own."""
    from . import keepalive
    if keepalive._unit_owner() != owner:
        return "who manages Sparrow changed while the old one stopped, so nothing was started"
    if owner is None:
        return keepalive._spawn_sparrow(cfg)[1]
    return keepalive.restart_listener(cfg, bound=("stopped", pid))[1]


def bring_current(cfg: dict, now: float) -> "tuple[bool | None, str] | None":
    """Restart a Sparrow that is not the installed version: None when it is, (True, how) once the installed one is
    connected, (False, why) when a restart failed, (None, why) when nothing was touched and it stays pending.
    Only the process judged here is stopped, through its own handle, and everything is judged again once that
    handle is held; then a start that does nothing to a Sparrow that came up meanwhile (never a unit restart)."""
    from . import keepalive, self_upgrade
    late = behind(cfg)
    if late is None:
        return None
    installed, journal, pid, lock = late["installed"], _journal(cfg), late["pid"], late["lock"]
    what = f"Sparrow (pid {pid}) runs {late['running'] or 'an older version'}, {installed} is installed"
    if journal is None:
        return None, f"{what}; {_journal_path(cfg)} cannot be read, so it is not restarted"
    if installed in journal["restarted"]:
        return None, f"{what}; it was already restarted once for {installed}"
    if journal.get("version") != installed or bounded_number(journal.get("since"), 0, now) is None:
        journal.update(version=installed, since=now)
        _save(cfg, journal)
    since, refused = journal["since"], []

    def waits() -> "str | None":
        held = self_upgrade.recovery_blocked(liveness.state_dir(cfg)) or self_upgrade.env_hold(liveness.state_dir(cfg))
        busy = None if held or now - since >= DEFER_S else answer_in_progress(cfg, now)
        return held or (f"{busy}, so the restart waits (at most {DEFER_S // 60} minutes)" if busy else None)

    def refuse() -> "str | None":
        """Judged with the handle on `pid` held, right before its signal; the journal is the last thing written."""
        refused.append(True)
        if keepalive._unit_owner() != owner:
            return "who manages Sparrow changed since it was judged"
        again = behind(cfg)
        if again is None or again["installed"] != installed \
                or any(again["lock"].get(k) != lock.get(k) for k in keepalive._IDENTITY):
            return f"pid {pid} is no longer the outdated Sparrow holding the lock"
        why = waits()
        if why is None:
            refused.clear()
            _save(cfg, {**journal, "restarted": [*journal["restarted"], installed][-KEPT_VERSIONS:]})
        return why
    why = waits()
    if why:
        return None, f"{what}; {why}"
    owner = keepalive._unit_owner()
    if owner in ("other", keepalive.UNIT_UNREACHABLE):
        return None, f"{what}; {_cli.service_path()} runs it, so restart that service"
    if owner == "ours" and _cli._unit_props() is None:
        return None, f"{what}; systemctl --user show {_cli.service_name()} did not give a well-formed state"
    if owner is None and not _cli._find_console_script(_cli.SPARROW_COMMAND):
        return None, f"{what}; {_cli.SPARROW_COMMAND} is not found, so nothing could be started in its place"
    began = time.time()
    stopped, unproven = keepalive.stop_proven(lock, pid, refuse)
    if unproven:
        by_hand = "" if refused else f". Stop it with: kill -TERM {pid} ; keepawake then starts {installed}"
        return None, f"{what}; {unproven}{by_hand}"
    print(f"replacing: {what}")
    if not stopped:
        return False, f"{what}; it did not stop"
    how = _start_only(cfg, owner, pid)
    # Whichever one came up, by itself or by this start, is left as it is and judged the same way.
    wait_s = keepalive.START_WAIT_S + (UNIT_RESTART_S if owner == "ours" else 0)
    current, detail = _await_current(cfg, lock, began, installed, wait_s)
    return current, f"{how}; {detail}" + ("" if current else f"; the old Sparrow (pid {pid}) was stopped")
