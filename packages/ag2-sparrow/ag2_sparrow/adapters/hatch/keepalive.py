"""Keepalive for a Hatch agent: one scheduled task, and the health row Sparrow reports.

Every 15 minutes the agent's scheduler runs `keepalive keepawake` (the run is what keeps
the agent awake); the agent registers that task itself, since Hatch's scheduler does not
run task files on disk. It restarts Sparrow if Sparrow is not running, replaces one no unit
runs whose REMOTE_HEALTH_COMMAND is missing or not this install's, and appends one line
to the keepalive log: `<utc> keepawake listener=up|up-not-connected|down restarted=0|1[ reason=...]`. A scheduler
that stops running the task cannot report that itself, so Sparrow does: it runs
`keepalive health` (REMOTE_HEALTH_COMMAND, which install puts in Sparrow's
environment) and sends the row on its heartbeat. The row is healthy while the last
keepawake line is under two intervals old, unknown while a task that has not run yet
is that young, else abnormal (`keepawake-not-running`). A fresh keepawake line does not
mask the hook: the row is also abnormal when the hook has not run in HOOK_STALE_S
(`hook-not-running`), Sparrow runs but its gateway connection has been down over the
listener_disconnect_age_s tunable (`listener-not-connected`, ranked above a waiting task, which it causes), a task has waited over TASK_PICKUP_S (`task-not-picked-up`)
or past the hook's wake window (`task-overdue`), an answer waits in the outbox over DELIVERY_PENDING_S
(`task-delivery-pending`), or a held task's room line is still queued or parked after HELD_LINE_DELIVER_S (`task-held-line-undelivered`)
or left the queue with no receipt (`task-held-line-unconfirmed`).
`keepalive report` lists the log's gaps, and reads the lines of the earlier
watchdog-and-probe pair too."""
from __future__ import annotations

import calendar
import contextlib
import datetime
import hashlib
import math
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from ... import (_dirs, agent_identity, delivery_destination, diagnostics, gateway_instance, installed_package,
                 task_hold, workspace_lock)
from ...persisted_number import bounded_number
from . import cli as _cli, liveness, running_version, task_fields

TASK, INTERVAL_MIN = "sparrow-keepawake", 15
# Tasks an earlier install wrote; re-running install removes them.
OLD_TASKS = ("sparrow-watchdog", "keepalive-probe")
TASK_MARKER = "<!-- Written by ag2-sparrow-hatch install; re-run install to update it. -->"
STALE_S = 2 * INTERVAL_MIN * 60
NOT_RUNNING = "keepawake-not-running"
HOOK_NOT_RUNNING, HOOK_STALE_S = "hook-not-running", 5 * 60
TASK_NOT_PICKED_UP, TASK_PICKUP_S = "task-not-picked-up", 15 * 60
# The hook's MAX_WAKES and REWAKE_AFTER_MS. A task open longer than their product is past the
# window the hook's wakes span; only its age is known here, not whether its wakes ran out.
HOOK_MAX_WAKES, HOOK_REWAKE_AFTER_S = 3, 30 * 60
TASK_OVERDUE, TASK_OVERDUE_S = "task-overdue", HOOK_MAX_WAKES * HOOK_REWAKE_AFTER_S
# Answered, but the outbox has not delivered the answer and its record has not moved this long.
TASK_DELIVERY_PENDING, DELIVERY_PENDING_S = "task-delivery-pending", 15 * 60
LISTENER_NOT_CONNECTED = "listener-not-connected"
# Its gateway refused the relay token: a restart does not fix that, a new token does.
TOKEN_REJECTED = "token-rejected"
LISTENER_WEDGED = "listener-wedged"
WEDGED_AFTER_S, TOKEN_RETRY_S = liveness.WEDGED_AFTER_S, liveness.TOKEN_RETRY_S
# A healthy row's reason while a task waits on a deliberate hold, never a problem.
TASK_HELD = "task-held-for-owner"
# A hold whose room line the drain has not delivered this long is reported, never acted on: the
# line is queued, being sent, parked or withdrawn (undelivered), or gone with no receipt (unconfirmed).
TASK_HELD_UNDELIVERED, HELD_LINE_DELIVER_S = "task-held-line-undelivered", 10 * 60
TASK_HELD_UNCONFIRMED = "task-held-line-unconfirmed"
UPGRADE_FAILED = "upgrade-failed"
NO_HEALTH_COMMAND, UNKNOWN_ENV = "no-health-command", "unknown-env"
# A running Sparrow from before the send lock: hold refuses for it and keepawake restarts it.
OLD_DRAIN = "drain-predates-send-lock"
# How long a live drain may go without its lane record before it counts as an older drain.
LANE_GRACE_S = 120
# Another install's upgrade of this Python environment is unsettled: nothing is restarted.
UPGRADE_HELD = "upgrade-held"
RESTART_PENDING, UNSUPPORTED_INSTALL = running_version.RESTART_PENDING, "unsupported-install"
# Starts the one line of the scheduled run that asks the agent to do something itself.
HOOK_MISSING = "WAKE-UP MISSING:"
# The scheduler never reads the task file, so whoever registers the task has to be given this too.
TASK_RULE = (f"If its output has a line starting with {HOOK_MISSING}, do what that line says, once. "
             "Change nothing else, retry nothing, and post nothing anywhere.")
REASON_HINTS = {
    UPGRADE_HELD: "another install's ag2-sparrow upgrade of this Python environment is not settled, "
                  "so its files are unverified and Sparrow is not restarted until it settles",
    HOOK_NOT_RUNNING: f"the hook has not run in the last {HOOK_STALE_S // 60} minutes; see "
                      "the hook run line above",
    TASK_NOT_PICKED_UP: f"an s.space task has been open over {TASK_PICKUP_S // 60} minutes: "
                        "the hook is not waking a worker for it, or a worker handed it off "
                        "without running hold",
    TASK_OVERDUE: f"an s.space task has been open over {TASK_OVERDUE_S // 60} minutes, longer than "
                  f"the hook's {HOOK_MAX_WAKES} wakes {HOOK_REWAKE_AFTER_S // 60} minutes apart "
                  "normally take; its hook log shows whether it hit the rewake cap: check its "
                  "thread. The row is healthy with this reason once a later task was answered",
    TASK_DELIVERY_PENDING: f"a task was answered, but Sparrow's outbox has not delivered the answer "
                           f"and has made no progress on it for over {DELIVERY_PENDING_S // 60} "
                           "minutes (queued, retrying or parked): check Sparrow's log and "
                           "RESULT_DIR/undelivered/. The row is healthy with this reason once a later "
                           "answer was delivered. Without a time: a result or an outbox record there cannot be read",
    LISTENER_NOT_CONNECTED: "Sparrow is running but not connected to its gateway, so no task reaches "
                            "this agent; a restart does not fix a rejected token: fix the relay "
                            "token (REMOTE_TASK_TOKEN) or the connection; ag2-sparrow-hatch "
                            "verify names the error",
    TOKEN_REJECTED: "the gateway rejected this agent's relay token (HTTP 401/403), so no "
                    "task reaches this agent and restarting Sparrow does not help: put a valid relay "
                    "token in REMOTE_TASK_TOKEN (the .env file AG2_DEVICE_ENV names); Sparrow tries "
                    "again as soon as that file changes",
    LISTENER_WEDGED: f"Sparrow held its lock with no successful poll for over "
                     f"{liveness.WEDGED_AFTER_S // 60} minutes; keepawake stopped it",
    TASK_HELD: "a worker parked an s.space task for your go (ag2-sparrow-hatch hold)",
    TASK_HELD_UNDELIVERED: f"a task was held over {HELD_LINE_DELIVER_S // 60} minutes ago and its "
                           "room notice is still queued, being sent, was parked after failed "
                           "sends or was withdrawn unsent, so the asker may have heard nothing: check Sparrow's proactive "
                           "drain and the room",
    TASK_HELD_UNCONFIRMED: f"a task was held over {HELD_LINE_DELIVER_S // 60} minutes ago and its "
                           "room notice left the queue, but its delivery can't be confirmed (no "
                           "receipt): check the room and Sparrow's log",
    UPGRADE_FAILED: "an automatic ag2-sparrow upgrade failed; its outcome and the version "
                    "installed now are in hatch-upgrade.json and hatch-upgrade.log in the "
                    "state dir",
    RESTART_PENDING: "a newer ag2-sparrow is installed than the one Sparrow runs, and Sparrow was not "
                     "restarted yet; keepawake says why, and restarts it once per installed version",
    UNSUPPORTED_INSTALL: "a newer ag2-sparrow is served, but this copy cannot update itself (an editable, "
                         "source or web install, or one without its install record); install the served "
                         "version by hand",
}
RUN_TIMEOUT_S = 120
GAP_MINUTES = 16
# How long a spawned Sparrow must stay up to count as started (75 = lock held elsewhere).
SPAWN_SETTLE_S = 3.0
LOG_NAME = "keepalive-probe.log"
TAIL_BYTES = 4096
STOP_WAIT_S = 20.0
START_WAIT_S = 30.0


def task_name() -> str:
    """The keepawake task of this install (cli.instance): a named instance's carries its name."""
    return f"{TASK}{gateway_instance.suffix(_cli.instance())}"


def log_name() -> str:
    return LOG_NAME.replace(".log", f"{gateway_instance.suffix(_cli.instance())}.log")


def default_cron_dir() -> Path:
    return _cli._home() / "workspace" / "cron.d" / "minutely"


def cron_dir(cfg: dict) -> Path:
    return Path(cfg["CRON_DIR"]) if cfg.get("CRON_DIR") else default_cron_dir()


def log_path(cfg: dict, override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    return Path(cfg["KEEPALIVE_LOG"]) if cfg.get("KEEPALIVE_LOG") else _cli._home() / log_name()


def _state_dir(cfg: dict) -> Path:
    return Path(cfg.get("STATE_DIR") or _dirs.state_dir())


def _activity_file(cfg: dict) -> Path:
    return Path(cfg.get("ACTIVITY_FILE") or _cli._home() / ".muse" / "last_active")


def task_file(name: "str | None" = None, minutes: int = INTERVAL_MIN) -> str:
    return f"{name or task_name()}__interval@{minutes}m.md"


def health_command(command: str) -> str:
    """REMOTE_HEALTH_COMMAND for Sparrow: this adapter's health row."""
    return _cli.command_line(command, "keepalive", "health")


def keepawake_command(command: str) -> str:
    return f"timeout {RUN_TIMEOUT_S} {_cli.command_line(command, 'keepalive', 'keepawake')}"


REPAIR_NAME = "keepawake.sh"
REPAIR_MARKER = "# Written by ag2-sparrow-hatch install; re-run install to update it."
REPAIR_TIMEOUT_S = 600
PROBE_TIMEOUT_S = 20
BACKOFF_MIN = 30
# Placeholders are shell words install fills; the script runs with no ag2-sparrow importable.
REPAIR_SCRIPT = """#!/bin/sh
{marker}
# Runs keepawake; when its command no longer runs, first reinstalls the recorded wheels offline.
CMD={cmd}
PY={py}
BASE={base}
VENV={venv}
WHEEL={wheel}
PIN={pin}
HOUSE={house}
REQS={reqs}
LOG={log}
OUT={out}
ENABLED={enabled}
CONFIG={config}
TOKEN={token}
LOCK={lock}
SWITCH={switch}
FAILED={failed}
STAGING={staging}
STATE="$VENV.switching"
NEW=
# Kill a command that ignores the stop signal, where this timeout can.
if timeout -k 1 5 true >/dev/null 2>&1; then KILL="-k 10"; else KILL=; fi

say() {{
  line="$(date -u +%Y-%m-%dT%H:%M:%SZ) repair $*"
  printf '%s\\n' "$line"
  printf '%s\\n' "$line" >>"$LOG" 2>/dev/null
}}
# A failed repair is not tried again for {backoff} minutes; its reason is kept for the line.
fail() {{
  record "$FAILED" "$1" keep
  say "outcome=blocked reason=$1 see=$OUT"
  exit 1
}}
runs() {{
  timeout $KILL {probe_timeout} "$1" --help >/dev/null 2>&1 9>&- 8>&-
}}
# Only the recorded wheels, each by its sha256: no index, no source build, no pip configuration.
pip_install() {{
  python=$1
  shift
  PIP_CONFIG_FILE=/dev/null PYTHONPATH= timeout $KILL {repair_timeout} "$python" -m pip install --isolated --disable-pip-version-check --no-index \\
    --find-links "$HOUSE" --only-binary :all: --require-hashes "$@" -r "$REQS" >>"$OUT" 2>&1 9>&- 8>&-
}}
not_enabled() {{
  [ -n "$NEW" ] && rm -rf "$NEW"
  printf '%s\\n' "keepawake: this install is not enabled; nothing was done"
  exit 0
}}
# Uninstall takes this lock to remove the marker, so a switch or start never follows it.
switch_begin() {{
  exec 8>"$SWITCH"
  flock -w {switch_wait} 8 || fail switch-lock-busy
  [ -f "$ENABLED" ] || not_enabled
}}
switch_end() {{
  exec 8>&-
}}
# Writes one line to a file by replacement and reads it back. A failed rename keeps the old file;
# a wrong read-back is removed, unless $3 is keep: then it stays and the call still fails.
record() {{
  tmp="$1.tmp.$$"
  if ! {{ printf '%s\\n' "$2" >"$tmp"; }} 2>/dev/null; then rm -f "$tmp"; return 1; fi
  timeout $KILL {probe_timeout} sync "$tmp" 2>/dev/null || :
  if ! mv "$tmp" "$1"; then rm -f "$tmp"; return 1; fi
  [ -f "$1" ] && [ "$(cat "$1")" = "$2" ] && return 0
  [ "$3" = keep ] || rm -f "$1"
  return 1
}}
# The journal; nothing moves unless this returns 0. Inside a switch, keep: a failed write leaves the
# journal it replaces, or one cut to nothing that resolve reads through the staging record.
journal() {{
  record "$STATE" "$1" "$2"
}}
# A recorded path is this script's only as <venv>.new.<digits>: prints the digits, or nothing.
suffix_of() {{
  case "$1" in "$VENV".new.*) ;; *) return ;; esac
  digits=${{1#"$VENV".new.}}
  case "$digits" in ''|*[!0-9]*) return ;; esac
  printf '%s\\n' "$digits"
}}
# 0 when only recover may act: a recovery record, or a journal and a staging record no run can read.
stuck() {{
  case $(cat "$STATE" 2>/dev/null) in "recovering "*) return 0 ;; discard|restored) return 1 ;; esac
  [ -z "$(suffix_of "$(cat "$STATE" 2>/dev/null)")" ] && [ -z "$(suffix_of "$(cat "$STAGING" 2>/dev/null)")" ]
}}
# Finishes or undoes a switch from any point. 0: runs, backup and journal gone; 1: a step failed;
# 2: nothing runs, the rest kept; 3: see $why; 4: no marker; 5: backoff; 6: unreadable journal, kept.
resolve() {{
  new=$(cat "$STATE" 2>/dev/null)
  if [ "$new" = discard ]; then
    discard
    return $?
  fi
  stuck && return 6
  # A journal cut or torn to anything else is read from the staging record.
  if [ "$new" != restored ] && [ -z "$(suffix_of "$new")" ]; then new=$(cat "$STAGING" 2>/dev/null); fi
  suffix=$(suffix_of "$new")
  if [ -n "$suffix" ]; then old="$VENV.old.$suffix"; else new= old=; fi
  if ! runs "$CMD"; then
    # The environment, a new one and a backup of this switch's name all at once is no state of
    # this script's: the backup is someone's own, so the switch is dropped and it is left alone.
    if [ -n "$new" ] && [ -d "$new" ] && [ -e "$VENV" ] && [ -e "$old" ]; then
      rm -rf "$new"
      rm -f "$STATE"
      return 2
    fi
    if [ -n "$new" ] && [ -d "$new" ]; then
      if [ -e "$VENV" ]; then mv "$VENV" "$old" || return 1; fi
      mv "$new" "$VENV" || return 1
    fi
  fi
  # The new environment is in place. A venv's commands name the path they were installed at, so
  # pip writes them again here; the switch stands only if that install succeeds and the command runs.
  if [ -n "$new" ] && [ -e "$VENV" ] && ! [ -e "$new" ]; then
    # An in-place step that failed is not tried again before the backoff ends; nothing starts.
    case $(cat "$FAILED" 2>/dev/null) in
      in-place-*) [ -z "$(find "$FAILED" -mmin -{backoff} 2>/dev/null)" ] || return 5 ;;
    esac
    why=
    pip_install "$VENV/bin/python" --force-reinstall --no-deps || why=in-place-install-failed
    [ -n "$why" ] || runs "$CMD" || why=in-place-command-does-not-run
    if [ -n "$why" ]; then
      if [ -e "$old" ]; then
        mv "$VENV" "$new" || return 1
        mv "$old" "$VENV" || return 1
        journal restored keep || return 1
        rm -rf "$new"
        record "$FAILED" "$why" keep || return 4
        return 3
      fi
      # No backup to go back to, and a command that may still answer: it is taken out, so
      # nothing starts it. The staging record and the journal say so before it moves.
      if ! record "$STAGING" "$new" || ! journal discard keep; then
        record "$FAILED" "$why" keep || return 4
        return 3
      fi
      discard
      return $?
    fi
  fi
  runs "$CMD" || return 2
  # Only what the journal names goes: this switch's backup and its new environment.
  [ -n "$new" ] && rm -rf "$old" "$new"
  rm -f "$STATE"
}}
# Takes the environment the staging record names out of the final path and removes it.
discard() {{
  out=$(suffix_of "$(cat "$STAGING" 2>/dev/null)")
  [ -n "$out" ] || return 1
  if [ -e "$VENV" ] && ! [ -e "$VENV.new.$out" ]; then mv "$VENV" "$VENV.new.$out" || return 1; fi
  why=${{why:-in-place-install-failed}}
  record "$FAILED" "$why" keep || return 4
  rm -rf "$VENV.new.$out"
  rm -f "$STATE"
  return 3
}}
# What a run does with resolve's answer; a switch that did not stand ends the run with one line.
resolved() {{
  case $1 in
    0) return 0 ;;
    2) return 2 ;;
    3) NEW=; say "outcome=blocked reason=$why see=$OUT"; exit 1 ;;
    4) NEW=; say "outcome=blocked reason=backoff-marker-not-written see=$OUT"; exit 1 ;;
    6) NEW=; record "$FAILED" journal-unrecognized keep
       say "outcome=blocked reason=journal-unrecognized see=$OUT next=$0 recover"; exit 1 ;;
    5) NEW=; say "outcome=blocked reason=backoff last=$(cat "$FAILED") retry-after={backoff}m"; exit 1 ;;
    *) fail switch-not-finished ;;
  esac
}}

# Refuses unless the pinned wheel and its wheelhouse are there as recorded.
wheel_ok() {{
  if ! [ -f "$WHEEL" ]; then
    say "outcome=refused reason=wheel-missing wheel=$WHEEL"
    exit 1
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    got=$(sha256sum "$WHEEL")
  else
    got=$(shasum -a 256 "$WHEEL")
  fi
  got=${{got%% *}}
  if [ "$got" != "$PIN" ]; then
    say "outcome=refused reason=wheel-sha256-mismatch wheel=$WHEEL"
    exit 1
  fi
  if ! [ -f "$REQS" ] || ! [ -d "$HOUSE" ]; then
    say "outcome=refused reason=wheelhouse-missing wheels=$HOUSE"
    exit 1
  fi
}}
# By hand, under the run lock: the environment in the final path is never trusted, only set
# aside; a fresh offline build replaces it, and only then do the journal and staging record go.
recover() {{
  NEW= Q=
  stop() {{ [ -n "$NEW" ] && rm -rf "$NEW"; say "recover outcome=blocked reason=$1 see=$OUT"; exit 1; }}
  [ -n "$VENV" ] || {{ say "recover outcome=refused reason=not-a-venv-install"; exit 1; }}
  if ! [ -f "$STATE" ] || ! stuck; then say "recover outcome=refused reason=nothing-to-recover"; exit 1; fi
  wheel_ok
  [ -x "$BASE" ] || BASE=$(command -v python3) || stop no-python
  was=$(cat "$STATE") n=
  case "$was" in "recovering "*) n=${{was#recovering }}; case "$n" in ''|*[!0-9]*) n= ;; esac ;; esac
  # A recovery cut short: its own build goes and the environment it set aside comes back first.
  if [ -n "$n" ]; then
    switch_begin
    rm -rf "$VENV.new.$n"
    if [ -e "$VENV.quarantine.$n" ]; then
      if [ -e "$VENV" ]; then mv "$VENV" "$VENV.new.$n" || stop unfinished-recovery; rm -rf "$VENV.new.$n"; fi
      mv "$VENV.quarantine.$n" "$VENV" || stop unfinished-recovery
    fi
    switch_end
  fi
  NEW="$VENV.new.$$" Q="$VENV.quarantine.$$"
  if [ -e "$NEW" ] || [ -e "$Q" ]; then NEW=; stop name-in-use; fi
  timeout $KILL {repair_timeout} "$BASE" -m venv "$NEW" >>"$OUT" 2>&1 9>&- || stop venv
  pip_install "$NEW/bin/python" || stop pip-install
  runs "$NEW/bin/${{CMD##*/}}" || stop new-command-does-not-run
  switch_begin
  # The record names both moves before either is made, and stays until the command has run in place.
  journal "recovering $$" keep || stop record-not-written
  if [ -e "$VENV" ]; then mv "$VENV" "$Q" || stop quarantine-not-moved; fi
  if ! mv "$NEW" "$VENV"; then
    [ -e "$Q" ] && mv "$Q" "$VENV"
    stop switch-not-finished
  fi
  # Commands name the path they were installed at, so pip writes them again in the final path.
  if ! pip_install "$VENV/bin/python" --force-reinstall --no-deps || ! runs "$CMD"; then
    mv "$VENV" "$NEW" && {{ ! [ -e "$Q" ] || mv "$Q" "$VENV"; }} && journal "$was" keep
    stop in-place-install-failed
  fi
  rm -f "$STATE" "$STAGING" "$FAILED"
  switch_end
  say "recover outcome=recovered quarantined=$Q"
  exit 0
}}
# A schedule that outlives the install, its config or its token does nothing.
if ! [ -f "$ENABLED" ] || ! [ -f "$CONFIG" ] || ! [ -f "$TOKEN" ]; then
  not_enabled
fi
# Uninstall's guard on a start is the switch lock, so without flock nothing is started.
for tool in flock timeout; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    say "outcome=blocked reason=$tool-missing needs=$tool"
    exit 1
  fi
done
# One run at a time; the kernel drops the lock when this process ends, however it ends.
exec 9>"$LOCK"
if ! flock -n 9; then
  say "outcome=busy reason=another-run-holds-the-lock"
  exit 0
fi
mkdir -p "${{OUT%/*}}"
[ "${{1-}}" = recover ] && recover

if [ -n "$VENV" ] && [ -f "$STATE" ]; then
  switch_begin
  resolve
  resolved $? || :
  switch_end
fi

if ! runs "$CMD"; then
  wheel_ok
  if [ -n "$(find "$FAILED" -mmin -{backoff} 2>/dev/null)" ]; then
    say "outcome=blocked reason=backoff last=$(cat "$FAILED") retry-after={backoff}m"
    exit 1
  fi
  if [ -n "$VENV" ]; then
    [ -x "$BASE" ] || BASE=$(command -v python3) || fail no-python
    # A run killed while building left what it recorded here; nothing else of that name is touched.
    left=$(suffix_of "$(cat "$STAGING" 2>/dev/null)")
    if [ -n "$left" ]; then
      rm -rf "$VENV.new.$left"
      rm -f "$STATE.tmp.$left" "$STAGING.tmp.$left" "$FAILED.tmp.$left"
    fi
    NEW="$VENV.new.$$"
    if [ -e "$NEW" ] || [ -e "$VENV.old.$$" ]; then NEW=; fail name-in-use; fi
    record "$STAGING" "$NEW" || {{ NEW=; fail staging-not-recorded; }}
    timeout $KILL {repair_timeout} "$BASE" -m venv "$NEW" >>"$OUT" 2>&1 9>&- || {{ rm -rf "$NEW"; fail venv; }}
    pip_install "$NEW/bin/python" || {{ rm -rf "$NEW"; fail pip-install; }}
    # The old environment stays until the new one's command has run where it was built.
    runs "$NEW/bin/${{CMD##*/}}" || {{ rm -rf "$NEW"; fail new-command-does-not-run; }}
    switch_begin
    journal "$NEW" || {{ rm -rf "$NEW"; fail journal-not-written; }}
    resolve
    resolved $? || {{ NEW=; fail command-still-missing; }}
    switch_end
    NEW=
    rm -f "$STAGING"
  else
    switch_begin
    pip_install "$PY" --force-reinstall || fail pip-install
    runs "$CMD" || fail command-still-missing
    switch_end
  fi
  say "outcome=reinstalled wheel=$WHEEL"
fi
rm -f "$FAILED"
switch_begin
{keepawake} 9>&- 8>&-
"""
SWITCH_WAIT_S = 200


def enabled_path() -> Path:
    """Present while this install's keepalive is meant to run; uninstall removes it."""
    return _cli.config_path().with_name("keepawake.enabled")


def repair_lock_path() -> Path:
    return _cli.config_path().with_name("keepawake.lock")


def switch_lock_path() -> Path:
    """Held by a run while it switches the environment or starts keepawake, and by uninstall."""
    return _cli.config_path().with_name("keepawake.switch")


def _take_switch(wait_s: float) -> "int | None":
    """The script's switch lock (flock on one file), or None when it stayed held or cannot be taken."""
    try:
        import fcntl
    except ImportError:
        return None
    path, deadline = switch_lock_path(), time.monotonic() + wait_s
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.1)


def wheelhouse_path() -> Path:
    """The wheels a reinstall may use: the pinned wheel and its dependencies, fetched by install."""
    return _cli.config_path().with_name("keepawake.wheels")


def requirements_path() -> Path:
    """One line per wheel in the wheelhouse, each with its sha256."""
    return _cli.config_path().with_name("keepawake.requirements")


def failed_path() -> Path:
    return _cli.config_path().with_name("keepawake.failed")


def _pip_download(wheel: Path, dest: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "pip", "download", "--disable-pip-version-check",
                           "--only-binary", ":all:", "--dest", str(dest), str(wheel)],
                          capture_output=True, text=True, timeout=REPAIR_TIMEOUT_S)


def build_wheelhouse(wheel: str, pin: str) -> str:
    """Fetch `wheel`'s dependency wheels beside it and record every sha256, so a later
    reinstall needs no index. '' when done, else why not; the wheel itself keeps `pin`."""
    house, source = wheelhouse_path(), Path(wheel).expanduser()
    fresh = house.with_name(house.name + ".new")
    shutil.rmtree(fresh, ignore_errors=True)
    fresh.mkdir(parents=True)
    try:
        fetched = _pip_download(source, fresh)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"the dependency wheels could not be fetched ({diagnostics.describe(e)})"
    if fetched.returncode:
        return f"the dependency wheels could not be fetched (pip download exited {fetched.returncode})"
    lines = []
    for path in sorted(fresh.iterdir()):
        parts = path.name.split("-")
        if path.suffix != ".whl" or len(parts) < 5:
            return f"{path.name} is not a wheel; only wheels are installed by a reinstall"
        digest = file_sha256(path)
        if path.name == source.name and digest != pin:
            return f"the fetched copy of {path.name} has sha256 {digest}, not the pinned {pin}"
        name = re.sub(r"[-_.]+", "-", parts[0]).lower()
        lines.append(f"{name}=={parts[1]} --hash=sha256:{digest}\n")
    if not (fresh / source.name).is_file():
        return f"pip download did not keep {source.name}"
    shutil.rmtree(house, ignore_errors=True)
    fresh.rename(house)
    _cli._write(requirements_path(), "".join(lines), 0o600)
    return ""


def repair_path() -> Path:
    """The home-persistent script the scheduler runs when install recorded a pinned wheel."""
    return _cli.config_path().with_name(REPAIR_NAME)


def pinned_wheel(cfg: dict) -> "tuple[str, str] | None":
    """(wheel path, sha256) install recorded for the keepalive's reinstall, or None."""
    wheel, pin = cfg.get("KEEPAWAKE_WHEEL") or "", cfg.get("KEEPAWAKE_WHEEL_SHA256") or ""
    return (wheel, pin) if wheel and pin else None


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def wheel_problem(wheel: str, pin: str) -> str:
    """Why `wheel` cannot be the keepalive's pinned wheel; '' when its sha256 is `pin`."""
    if not wheel or not pin:
        return "--wheel and --wheel-sha256 go together"
    if not re.fullmatch(r"[0-9a-f]{64}", pin):
        return "--wheel-sha256 is not 64 lowercase hex characters"
    path = Path(wheel).expanduser()
    try:
        got = file_sha256(path)
    except OSError as e:
        return f"{path} cannot be read ({diagnostics.describe(e)})"
    if got != pin:
        return f"{path} has sha256 {got}, not the pinned {pin}; nothing was installed"
    return ""


def render_repair(cfg: dict) -> str:
    wheel, pin = pinned_wheel(cfg)
    venv = sys.prefix if sys.prefix != sys.base_prefix else ""
    base = getattr(sys, "_base_executable", None) or sys.executable
    words = {"cmd": _command(cfg), "py": cfg.get("SPARROW_PYTHON") or sys.executable,
             "base": base if venv else "", "venv": venv, "wheel": wheel, "pin": pin,
             "log": str(log_path(cfg)), "out": str(_state_dir(cfg) / "hatch-keepalive-repair.log"),
             "enabled": str(enabled_path()), "config": str(_cli.config_path()),
             "token": str(_cli.device_env_path()), "lock": str(repair_lock_path()),
             "switch": str(switch_lock_path()), "house": str(wheelhouse_path()),
             "reqs": str(requirements_path()), "failed": str(failed_path()),
             "staging": str(failed_path().with_name("keepawake.staging"))}
    return REPAIR_SCRIPT.format(marker=REPAIR_MARKER, repair_timeout=REPAIR_TIMEOUT_S,
                                switch_wait=SWITCH_WAIT_S, probe_timeout=PROBE_TIMEOUT_S,
                                backoff=BACKOFF_MIN,
                                keepawake=keepawake_command(_command(cfg)),
                                **{k: shlex.quote(v) for k, v in words.items()})


def scheduled_command(cfg: dict) -> str:
    """What the scheduler runs: the repair script when a pinned wheel is recorded, else keepawake."""
    if pinned_wheel(cfg):
        return shlex.quote(str(repair_path()))
    return keepawake_command(_command(cfg))


def disable_repair() -> None:
    """Mark this install's keepalive as not meant to run: a schedule that still fires does nothing."""
    if not enabled_path().exists():
        return
    held = _take_switch(SWITCH_WAIT_S)
    try:
        enabled_path().unlink(missing_ok=True)
    finally:
        if held is not None:
            os.close(held)
    if held is None:
        print(f"NOTE keepalive: a run still held {switch_lock_path()} after {SWITCH_WAIT_S}s; the "
              "marker is removed, so any later switch or start is refused")


def install_repair(cfg: dict) -> None:
    """Write the repair script for a recorded pinned wheel; without one, remove ours."""
    path = repair_path()
    failed_path().unlink(missing_ok=True)
    if pinned_wheel(cfg):
        _cli._write(enabled_path(), "", 0o600)
        _cli._install_file(path, render_repair(cfg), 0o700, refuse_drift=False, force=True)
    elif path.is_file() and REPAIR_MARKER in path.read_text(encoding="utf-8", errors="replace"):
        path.unlink()
        print(f"removed: {path} (no pinned wheel is recorded)")


def register_step(cfg: dict) -> str:
    """What the agent must do: Hatch's scheduler does not run task files dropped on disk."""
    return (f"create a scheduled task through your scheduler (a file on disk is not enough): "
            f"name {task_name()}, every {INTERVAL_MIN} minutes, running exactly: "
            f"{scheduled_command(cfg)} ; with this instruction for the run: {TASK_RULE} "
            "Then confirm it appears in your scheduled task list")


def render_task(command: str, scheduled: str = "") -> str:
    return (f"{TASK_MARKER}\n# {task_name()} (every {INTERVAL_MIN} minutes)\n\n"
            "Run this command once, then stop. It keeps this agent awake, restarts the AG2 "
            "Space listener (Sparrow) only if it is down, and appends one line to the "
            f"keepalive log. {TASK_RULE}\n\n"
            f"```sh\n{scheduled or keepawake_command(command)}\n```\n")


def _command(cfg: dict) -> str:
    return cfg.get("REPLY_COMMAND") or _cli.find_reply_command() or _cli.REPLY_COMMAND


def _utc(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _parse_utc(text: str) -> float | None:
    try:
        dt = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _instance(cfg: dict) -> str:
    return (cfg["GATEWAY_INSTANCE"] if "GATEWAY_INSTANCE" in cfg
            else os.environ.get("GATEWAY_INSTANCE") or "").strip()


def listener_up(cfg: dict, now: float) -> bool:
    """Running, connected or not: a rejected token is not fixed by a restart."""
    code, _ = _cli.check_sparrow(_state_dir(cfg), now=now, instance=_instance(cfg))
    return code != _cli.SPARROW_DOWN


def listener_not_connected(cfg: dict, now: float) -> bool:
    """Running but not connected, judged by verify's own check (check_sparrow)."""
    code, _ = _cli.check_sparrow(_state_dir(cfg), now=now, instance=_instance(cfg))
    return code == _cli.SPARROW_NOT_CONNECTED


def listener_label(cfg: dict, now: float, up: bool) -> str:
    """The `listener=` value for a listener_up result; with HOOK_FETCH=1, judged by the last good poll."""
    if _hook_fetch_on(cfg) and token_rejected(cfg):
        return TOKEN_REJECTED
    if not up:
        return "down"
    if _hook_fetch_on(cfg) and wedged_holder(cfg, now) is not None:
        return "wedged"
    return "up-not-connected" if listener_not_connected(cfg, now) else "up"


def _hook_fetch_on(cfg: dict) -> bool:
    from . import hook_fetch
    return hook_fetch.enabled(cfg)


def token_rejected(cfg: dict) -> bool:
    """Sparrow's last status says the gateway refused the relay token."""
    return liveness.auth_refused(liveness.read_status(_state_dir(cfg), _instance(cfg)))


def token_retry_due(cfg: dict, now: float) -> bool:
    return liveness.token_retry_due(cfg, now)


def wedged_holder(cfg: dict, now: float) -> "int | None":
    """The live lock holder liveness.wedged names, else None."""
    snap = liveness.snapshot(cfg)
    return snap["pid"] if liveness.wedged(snap, now) else None


def disconnected_since(cfg: dict) -> "float | None":
    """The later of Sparrow's last good poll and the start of the Sparrow holding the lock, which
    a restart that has not connected yet still needs; None when neither is known."""
    state, instance = _state_dir(cfg), _instance(cfg)
    last_ok = bounded_number((_status_snapshot(state, instance) or {}).get("last_ok_ts"), 0, 1e11)
    began = bounded_number((_cli._lock_record(state, instance) or {}).get("acquired_at"), 0, 1e11)
    known = [t for t in (last_ok, began) if t is not None]
    return max(known) if known else None


def _found(directory: Path, name: str) -> "list[Path]":
    found = sorted(directory.glob(f"{name}__*.md"))
    return found + ([directory / f"{name}.md"] if (directory / f"{name}.md").exists() else [])


def _ours(path: Path) -> bool:
    return path.read_text(encoding="utf-8", errors="replace").startswith(TASK_MARKER)


def _install_task(directory: Path, text: str, force: bool) -> bool:
    """Write the task; a same-named task install did not write is kept unless `force`.
    False = kept, ours not installed."""
    target = directory / task_file()
    others = [p for p in _found(directory, task_name()) if p != target]
    foreign = [p for p in [target, *others] if p.exists() and not _ours(p)]
    if foreign and not force:
        for p in foreign:
            print(f"NOTE keepalive: {p} was not written by install (a hand-made {task_name()}?), so "
                  f"it was kept and {target.name} was not installed; re-run with --force to "
                  "replace it")
        return False
    for p in others:
        p.unlink()
        print(f"replaced: {p}" + (" (hand-made)" if p in foreign else ""))
    if target in foreign:
        print(f"replaced: {target} (hand-made)")
        _cli._write(target, text, 0o644)
        return True
    return _cli._install_file(target, text, 0o644, refuse_drift=False, force=True)


def _remove_old_tasks(directory: Path, force: bool) -> None:
    for name in OLD_TASKS:
        for p in _found(directory, name):
            ours = _ours(p)
            if ours or force:
                p.unlink()
                print(f"removed: {p} (replaced by {task_name()})" + ("" if ours else " (hand-made)"))
            else:
                print(f"NOTE keepalive: {p} was not written by install, so it was kept; "
                      f"{task_name()} replaces it, so remove it, or re-run with --force")


def install_tasks(cfg: dict, force: bool) -> None:
    """Install the keepawake task and remove the ones it replaces. Never fails the install."""
    directory = cron_dir(cfg)
    install_repair(cfg)
    if _install_task(directory, render_task(_command(cfg), scheduled_command(cfg)), force):
        print(f"keepalive: {directory / task_file()} (install record), log {log_path(cfg)}")
    if not _cli.instance():
        _remove_old_tasks(directory, force)
    _cli.required(f"REQUIRED keepalive: {task_name()} every {INTERVAL_MIN} minutes: "
                  f"{scheduled_command(cfg)} (register it through your scheduler)")


def uninstall_tasks(cfg: dict) -> int:
    directory, rc = cron_dir(cfg), 0
    old = () if _cli.instance() else OLD_TASKS
    found = [p for name in (task_name(), *old) for p in _found(directory, name)]
    if not found:
        print(f"nothing to remove: no {task_name()} task in {directory}")
    for p in found:
        if _ours(p):
            p.unlink()
            print(f"removed: {p}")
        else:
            print(f"error: {p} was not written by install; remove it yourself", file=sys.stderr)
            rc = 1
    for name in ("hatch-keepalive.json", "hatch-keepalive-probe.json"):
        (_state_dir(cfg) / name).unlink(missing_ok=True)
    disable_repair()
    if repair_path().is_file():
        print(f"disabled: {repair_path()} is kept and now does nothing, so a scheduled task that "
              f"still runs it reinstalls and starts nothing; delete the {task_name()} task from "
              "your scheduler")
    print(f"The keepalive log {log_path(cfg)} was kept.")
    return rc


def sparrow_environ(cfg: dict) -> dict:
    """The environment a Sparrow started for this install runs with: its pinned identity, the
    device credential file, its dirs and instance."""
    mxid = _cli.saved_mxid(cfg.get("AGENT_MXID"))
    if not mxid:
        print(_cli.NO_SAVED_MXID, file=sys.stderr)
    env = agent_identity.launch_environ(os.environ, mxid)
    env.update(AG2_DEVICE_ENV=str(_cli.device_env_path()), REMOTE_HEALTH_COMMAND=health_command(_command(cfg)),
               SPARROW_HATCH_CONFIG=str(_cli.config_path()))  # its health command reads this install's config
    for key, var in (("TASK_DIR", "AGENT_CONNECT_TASK_DIR"),
                     ("RESULT_DIR", "AGENT_CONNECT_RESULT_DIR"),
                     ("STATE_DIR", "AGENT_CONNECT_STATE_DIR")):
        if cfg.get(key):
            env[var] = cfg[key]
    if _instance(cfg):
        env["GATEWAY_INSTANCE"] = _instance(cfg)
    else:
        env.pop("GATEWAY_INSTANCE", None)        # a stray one in the caller's shell is another install's
    return env


def _spawn_sparrow(cfg: dict) -> "tuple[bool, str]":
    exe = _cli._find_console_script(_cli.SPARROW_COMMAND)
    if not exe:
        return False, f"{_cli.SPARROW_COMMAND} not found beside {sys.executable} or on PATH"
    env = sparrow_environ(cfg)
    out = _state_dir(cfg) / "hatch-keepalive-sparrow.log"
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with out.open("ab") as fh:
            proc = subprocess.Popen([exe], env=env, stdin=subprocess.DEVNULL, stdout=fh,
                                    stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as e:
        return False, f"{exe} could not start ({e})"
    try:
        code = proc.wait(timeout=SPAWN_SETTLE_S)
    except subprocess.TimeoutExpired:
        return True, f"started {exe} (pid {proc.pid}, output in {out})"
    why = "another Sparrow holds the lock" if code == 75 else f"see {out}"
    return False, f"{exe} exited {code} at once ({why})"


def restart_listener(cfg: dict, bound: "tuple | None" = None) -> "tuple[bool | None, str]":
    """Through the user service install wrote when there is one, else a detached Sparrow. With
    `bound`, only the transition keepawake proved, re-read after the unit's own state: ("running",
    old pid, its lock) restarts the unit only while it runs that generation, else (False, why);
    ("stopped", old pid) starts it (`start` alone) only while it is down and no live
    Sparrow holds the lock, else (None, why), a current generation left untouched. Neither resets
    nor restarts on a mismatch."""
    owner = _unit_owner()
    if owner == UNIT_UNREACHABLE:
        return False, (f"{_cli.service_path()} is installed but systemctl --user did not answer; "
                       "no detached Sparrow is started beside that service")
    if bound is not None and owner != "ours":
        return False, f"{_cli.service_name()} is no longer this install's unit; nothing was restarted"
    if owner == "ours":
        # A unit left failed by its start limit stays down until reset.
        props = _cli._unit_props()
        if props is None:
            return False, (f"systemctl --user show {_cli.service_name()} did not give a well-formed state; "
                           "it was neither reset nor restarted")
        if bound is not None:
            why = _generation_moved(cfg, props, *bound[1:]) if bound[0] == "running" \
                else _not_stopped(cfg, props, bound[1])
            if why:
                return (False if bound[0] == "running" else None), f"{why}; nothing was reset or restarted"
        if bound is not None and bound[0] == "stopped":
            # Only `start`, a no-op for a unit that came up after the check; a failed unit that
            # needs reset-failed is left to the next pass's down-listener restart.
            r = _cli._systemctl(("--user", "start"), unit=_cli.service_name())
            if _cli._ok(r):
                return True, f"systemctl --user start {_cli.service_name()}"
            return False, f"systemctl --user start {_cli.service_name()} failed ({_cli._why(r)})"
        _cli._systemctl(("--user", "reset-failed"), unit=_cli.service_name())
        r = _cli._systemctl(("--user", "restart"), unit=_cli.service_name())
        if _cli._ok(r):
            return True, f"systemctl --user restart {_cli.service_name()}"
        return False, f"systemctl --user restart {_cli.service_name()} failed ({_cli._why(r)})"
    return _spawn_sparrow(cfg)


_IDENTITY = ("pid", "acquired_at", "start", "proc_start", "send_lock")


def _generation_moved(cfg: dict, props: dict, old: int, lock: dict) -> "str | None":
    """Why the unit or the lock no longer runs the legacy generation `old` took as `lock`; None
    while the unit is exactly active with it as MainPID and the lock still proves that drain."""
    if props["ActiveState"] != "active" or props["MainPID"] != old:
        return (f"{_cli.service_name()} no longer runs the old Sparrow (pid {old}): "
                f"ActiveState={props['ActiveState']}, MainPID={props['MainPID']}")
    now = _cli._lock_record(_state_dir(cfg), _instance(cfg)) or {}
    if any(now.get(k) != lock.get(k) for k in _IDENTITY) or drain_predates_send_lock(cfg) != old:
        return f"the lock no longer names the legacy drain (pid {old}) keepawake selected"
    return None


def _not_stopped(cfg: dict, props: dict, old: int) -> "str | None":
    """Why the unit may not be started after `old` stopped: it is not down, or a live Sparrow
    holds the lock (a current generation came up meanwhile). None while both are clear."""
    if props["ActiveState"] not in ("inactive", "failed") or props["MainPID"] != 0:
        return (f"{_cli.service_name()} came up while the old Sparrow (pid {old}) stopped: "
                f"ActiveState={props['ActiveState']}, MainPID={props['MainPID']}")
    holder = _cli.live_lock_holder(_cli._lock_record(_state_dir(cfg), _instance(cfg)))
    if holder is not None:
        return f"Sparrow pid {holder} took the lock while the old Sparrow (pid {old}) stopped"
    return None


def _proc(pid: int, name: str) -> "bytes | None":
    try:
        return Path(f"/proc/{pid}/{name}").read_bytes()
    except OSError:
        return None


def is_sparrow_argv(argv: "list[str]") -> bool:
    """The `ag2-sparrow` console script, run directly or by its Python, or `-m ag2_sparrow`."""
    if any(os.path.basename(a) == _cli.SPARROW_COMMAND for a in argv[:2]):
        return True
    return any(a == "-m" and b in ("ag2_sparrow", "ag2_sparrow.remote_gateway_bridge")
               for a, b in zip(argv, argv[1:]))


def is_sparrow_pid(pid: int) -> bool:
    """Whether `pid` runs a Sparrow command line (/proc, or sysctl on macOS); False when
    that cannot be read."""
    cmd = _proc(pid, "cmdline")
    if cmd is None:
        return is_sparrow_argv(workspace_lock.proc_argv(pid) or [])
    return is_sparrow_argv([a.decode(errors="replace") for a in cmd.split(b"\0") if a])


def sparrow_env(pid: int) -> "dict[str, str] | None":
    """The environment of Sparrow process `pid`; None when it cannot be read (no /proc, or
    another process now has that pid)."""
    env = _proc(pid, "environ")
    if env is None or not is_sparrow_pid(pid):
        return None
    pairs = (p.split(b"=", 1) for p in env.split(b"\0") if b"=" in p)
    return {k.decode(errors="replace"): v.decode(errors="replace") for k, v in pairs}


def proven_sparrow(cfg: dict, pid: int, lock: "dict | None") -> bool:
    """`pid` runs Sparrow now and is the process that took `lock`, this workspace's canonical
    lock (cli.canonical_lock), not a later one given its pid: its start time is the one the lock
    declares or, for a lock that declares none, a bounded epoch no later than the lock's (both
    whole seconds, so the same second passes and the next one does not). False whenever that
    cannot be read."""
    if not _cli.canonical_lock(lock, _state_dir(cfg), _instance(cfg)) or lock.get("pid") != pid \
            or not is_sparrow_pid(pid):
        return False
    start = agent_identity.start_time(pid)
    if start is None:
        return False
    if "start" in lock:
        return lock["start"] == start
    try:
        began = calendar.timegm(time.strptime(start, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return False
    return bounded_number(began, 1, time.time()) is not None and began <= math.floor(lock["acquired_at"])


def stop_holder(cfg: dict, pid: int) -> bool:
    """SIGTERM the lock holder `pid` through a pidfd opened before the lock is re-read and proved
    (proven_sparrow, and the record's precise proc_start where it names one), then wait; nothing
    is signalled without that handle or that proof."""
    try:
        handle = _pidfd_open(pid)
    except ProcessLookupError:
        return True
    except OSError as e:
        print(f"error: no stable process handle for pid {pid} (pidfd_open: {diagnostics.describe(e)}); "
              "it was not signalled", file=sys.stderr)
        return False
    if handle is None:
        print(f"error: no stable process handle for pid {pid} on this platform (no pidfd); it was "
              "not signalled: stop Sparrow by hand", file=sys.stderr)
        return False
    try:
        lock = _cli._lock_record(_state_dir(cfg), _instance(cfg))
        why = None if proven_sparrow(cfg, pid, lock) else \
            f"pid {pid} is not proven to be the Sparrow holding the lock"
        # A legacy lock predates proc_start; one that names it must match it exactly.
        if why is None and "proc_start" in (lock or {}):
            why = unproven_holder(lock, pid)
        if why:
            print(f"error: {why}; it was not signalled", file=sys.stderr)
            return False
        return _stop(pid, handle)
    finally:
        if isinstance(handle, int):
            os.close(handle)


def _pidfd_open(pid: int) -> "int | None":
    """A pidfd naming the process that has `pid` now; None where the platform has none
    (macOS). ProcessLookupError when no process has it; any other failure raises."""
    opener = getattr(os, "pidfd_open", None)
    if opener is None or not hasattr(signal, "pidfd_send_signal"):
        return None
    return opener(pid)


def _stop(pid: int, handle: "int | None" = None) -> bool:
    """SIGTERM to `pid` (through the pidfd `handle` when given), then wait for it to exit;
    never a SIGKILL."""
    try:
        if handle is None:
            os.kill(pid, signal.SIGTERM)
        else:
            signal.pidfd_send_signal(handle, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError as e:
        print(f"error: cannot stop Sparrow (pid {pid}): {diagnostics.describe(e)}", file=sys.stderr)
        return False
    deadline = time.monotonic() + STOP_WAIT_S
    while time.monotonic() < deadline:
        if handle is not None:
            import select
            if select.select([handle], [], [], max(0.0, deadline - time.monotonic()))[0]:
                return True  # the pidfd turns readable when its process exits
            continue
        if _cli.process_gone(pid):
            return True
        time.sleep(0.2)
    print(f"error: Sparrow (pid {pid}) did not exit within {STOP_WAIT_S:g}s of SIGTERM",
          file=sys.stderr)
    return False


def health_env_problem(cfg: dict, pid: "int | None") -> "str | None":
    """None when Sparrow `pid` runs with this install's REMOTE_HEALTH_COMMAND, else
    NO_HEALTH_COMMAND, or UNKNOWN_ENV when its environment cannot be read."""
    env = sparrow_env(pid) if pid is not None else None
    if env is None:
        return UNKNOWN_ENV
    ok = env.get("REMOTE_HEALTH_COMMAND") == health_command(_command(cfg))
    return None if ok else NO_HEALTH_COMMAND


def stale_listener(cfg: dict, pid: int) -> "str | None":
    """Why Sparrow `pid` is not the listener this install configured, which it reads only at its
    start: its drain serves another id than the saved AGENT_MXID, or the token file changed after it
    started. None when neither is shown, including when its start time cannot be read."""
    wrong = _cli.live_identity_mismatch(cfg, _instance(cfg))
    if wrong is not None:
        return f"serves {wrong[1]}, not {cfg.get('AGENT_MXID')}, the AGENT_MXID install saved"
    device_env = _cli.device_env_path()
    try:
        changed = device_env.stat().st_mtime
        began = calendar.timegm(time.strptime(agent_identity.start_time(pid) or "",
                                              "%Y-%m-%dT%H:%M:%SZ"))
    except (OSError, ValueError):
        return None
    # The start time is whole seconds, so only a change a full second after it is later.
    return f"started before {device_env} changed" if changed >= began + 1 else None


def unmanaged_health_problem(cfg: dict) -> "tuple[int | None, str | None]":
    """For a Sparrow no unit runs: the pid holding its lock, and health_env_problem.
    (None, None) when a systemd unit (ours or hand-made) runs Sparrow."""
    if _unit_owner() is not None:
        return None, None
    pid = _cli.live_lock_holder(_cli._lock_record(_state_dir(cfg), _instance(cfg)))
    return pid, health_env_problem(cfg, pid)


def _is_epoch(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def drain_predates_send_lock(cfg: dict, now: "float | None" = None) -> "int | None":
    """The pid of the live, connected Sparrow that is not this package's drain: its own lane
    record, fresh or stale, lacks the send-lock protocol, or it has held its lock past
    LANE_GRACE_S with no record of its own, as a drain from before lane records (the released
    main) does. A drain whose lock declares its protocol is judged by that alone, so a lane record
    it could not write is no evidence against it. A record another process left under a reused
    pid is not its own. None otherwise: when the live pid is not proven to be the Sparrow that
    took the lock (proven_sparrow), and when the record is invalid or cannot be read."""
    state, instance = _state_dir(cfg), _instance(cfg)
    holder = _cli._lock_record(state, instance)
    pid = _cli.live_lock_holder(holder)
    if pid is None or _cli.check_sparrow(state, now=now, instance=instance)[0] != _cli.SPARROW_OK:
        return None
    if not proven_sparrow(cfg, pid, holder):
        return None  # the live pid is not proven to be the Sparrow that took this lock
    acquired = (holder or {}).get("acquired_at")
    if "send_lock" in holder:
        return None if holder["send_lock"] == delivery_destination.SEND_LOCK_PROTOCOL else pid
    lane, rec = agent_identity.lane_state(state, instance)
    if lane in (agent_identity.LANE_INVALID, agent_identity.LANE_UNREADABLE):
        print(f"lane record of Sparrow (pid {pid}) {lane}; not replacing it", file=sys.stderr)
        return None
    # Stale counts too: a drain slowed by its sends still declares what it honours.
    if agent_identity.owned_by(rec, pid, acquired):
        return None if rec.get("send_lock") == delivery_destination.SEND_LOCK_PROTOCOL else pid
    # This package's drain publishes its record on its first pass, every few seconds after.
    now = time.time() if now is None else now
    old = _is_epoch(acquired) and 0 <= now - acquired and now - acquired > LANE_GRACE_S
    return pid if old else None


def replace_sparrow(cfg: dict, pid: int, why: str = "") -> "tuple[bool, str]":
    """Stop Sparrow `pid`, which lacks this install's REMOTE_HEALTH_COMMAND (or `why`), and
    start one that has it."""
    print(f"replacing: Sparrow (pid {pid}) " + (why or "runs without "
          f"REMOTE_HEALTH_COMMAND={health_command(_command(cfg))}"))
    if not stop_holder(cfg, pid):
        return False, f"the old Sparrow (pid {pid}) did not stop"
    ok, how = restart_listener(cfg)
    return ok, (how if ok else
                f"{how}; the old Sparrow (pid {pid}) was stopped, so none is running now")


UNIT_UNREACHABLE = "unreachable"


def _unit_owner() -> "str | None":
    """"ours" for the unit install wrote, "other" for a hand-made one, None for no unit (or no
    systemctl), UNIT_UNREACHABLE for a unit whose user manager did not answer: not "no unit"."""
    unit = _cli.service_path()
    if not unit.is_file() or _cli._systemctl((), locate=True) is None:
        return None
    if not _cli.systemd_user_available():
        return UNIT_UNREACHABLE
    text = unit.read_text(encoding="utf-8", errors="replace")
    return "ours" if text.startswith(_cli.SERVICE_MARKER) else "other"


def _wall_from_monotonic_us(value: "int | str | None") -> "float | None":
    """A systemd *TimestampMonotonic property as wall-clock seconds; None when unset."""
    try:
        us = int(value or 0)
    except ValueError:
        return None
    return time.time() - (time.monotonic() - us / 1e6) if us > 0 else None


def _left_running(pid: int) -> None:
    print(f"NOTE sparrow: pid {pid} holds Sparrow's lock but its command line or environment "
          "cannot be read as Sparrow's, so it was left running as it is")


def _unit_state_unknown(cfg: dict, holder: "int | None", why: str) -> int:
    """Install stops and starts nothing while the unit's state is unknown; 0 only when the lock
    holder is proven to run Sparrow's command line, else 1 saying why."""
    head = (f"{_cli.service_path()} is installed but {why}, so whether that service runs Sparrow is "
            "unknown; install neither stops nor starts a Sparrow")
    if holder is not None and is_sparrow_pid(holder):
        print(f"NOTE sparrow: {head}. Sparrow (pid {holder}) was left as it is; run "
              "ag2-sparrow-hatch verify once the user manager answers")
        return 0
    if holder is not None:
        _left_running(holder)
        print(f"error: Sparrow is not proven running: {head}, and pid {holder} holds Sparrow's lock but "
              "is not proven to be Sparrow", file=sys.stderr)
        return 1
    print(f"error: Sparrow is not running: {head}. Start your user manager (systemctl --user) and "
          f"run install again, or remove {_cli.service_path()} if it is left over", file=sys.stderr)
    return 1


def resolve_sparrow(cfg: dict) -> "tuple[str | None, int | None, bool]":
    """(owner, holder, fresh): the unit's owner (_unit_owner), the pid in Sparrow's lock
    record that is still alive, heartbeat fresh or not, and whether that heartbeat is
    fresh. One reading for install, keepawake and the upgrader."""
    record = _cli._lock_record(_state_dir(cfg), _instance(cfg))
    pid = (record or {}).get("pid")
    alive = (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
             and not _cli.process_gone(pid))
    holder = pid if alive else None
    return _unit_owner(), holder, holder is not None and _cli.live_lock_holder(record) == holder


def process_start(pid: int) -> "str | None":
    return workspace_lock.proc_start(pid)


def unproven_holder(record: "dict | None", pid: int) -> "str | None":
    """Why `pid` is not proven to be the Sparrow that wrote lock `record`; None when it
    runs Sparrow's command line and has the start time the record names."""
    if not is_sparrow_pid(pid):
        return f"pid {pid} holds Sparrow's lock but is not proven to be Sparrow"
    recorded, now = (record or {}).get("proc_start"), process_start(pid)
    if not isinstance(recorded, str) or not recorded:
        why = "the lock record carries no process start time"
    elif not workspace_lock.same_start(recorded, now):
        why = f"it started at {now or 'an unreadable time'}, the record names {recorded}"
    else:
        return None
    return f"pid {pid} is not proven to be the process that wrote Sparrow's lock: {why}"


def stop_proven(record: "dict | None", pid: int,
                refuse: "Callable[[], str | None] | None" = None) -> "tuple[bool, str | None]":
    """SIGTERM the lock holder `pid` and wait: (stopped, why it was not signalled). The
    proof (unproven_holder), and the caller's own `refuse`, are read after a pidfd is opened and
    the signal goes through that pidfd, so it reaches the proven process or none. With no pidfd
    (macOS, or one that could not be opened) nothing is signalled: a bare pid is never trusted."""
    try:
        handle = _pidfd_open(pid)
    except ProcessLookupError:
        return True, None
    except OSError as e:
        return False, (f"no stable process handle for pid {pid} (pidfd_open: "
                       f"{diagnostics.describe(e)})")
    if handle is None:
        return False, (f"no stable process handle for pid {pid} on this platform (no pidfd); "
                       "stop Sparrow by hand to upgrade")
    try:
        why = unproven_holder(record, pid) or (refuse() if refuse is not None else None)
        return (False, why) if why else (_stop(pid, handle), None)
    finally:
        if isinstance(handle, int):
            os.close(handle)


def _wait_gone(pid: int) -> bool:
    deadline = time.monotonic() + STOP_WAIT_S
    while not _cli.process_gone(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)
    return True


def quiesce_sparrow(cfg: dict) -> "tuple[bool, str, str | None]":
    """Stop the Sparrow this install owns and prove it gone: (quiet, how, manager), where
    the manager ("unit" or "detached") is what starts it again. Refused, with nothing
    touched and no manager: a hand-made unit, one whose user manager did not answer, and
    a lock holder beside our unit not proven to be Sparrow. For our unit the unit is
    stopped and its process, and any Sparrow outside it, must be gone; with no unit the
    lock holder is stopped (SIGTERM, then wait), a stale heartbeat notwithstanding, but
    only once proven to be the process that wrote the lock (stop_proven: Sparrow's command
    line and the start time the record names, bound to the signal by a pidfd)."""
    owner, holder, _ = resolve_sparrow(cfg)
    record = _cli._lock_record(_state_dir(cfg), _instance(cfg))
    unit = _cli.service_path()
    if owner == UNIT_UNREACHABLE:
        return False, f"{unit} is installed but systemctl --user did not answer", None
    if owner == "other":
        return False, f"{unit} was not written by install, so its Sparrow is left alone", None
    if owner == "ours":
        props = _cli._unit_props()
        if props is None:
            return False, f"systemctl --user show {_cli.service_name()} did not give a well-formed state", None
        main_pid = props["MainPID"]
        outside = holder if holder is not None and holder != main_pid else None
        unproven = unproven_holder(record, outside) if outside is not None else None
        if unproven:
            return False, f"{unproven}, beside {_cli.service_name()}; nothing was signalled", None
        r = _cli._systemctl(("--user", "stop"), unit=_cli.service_name())
        how = f"systemctl --user stop {_cli.service_name()}"
        if not _cli._ok(r):
            return False, f"{how} failed ({_cli._why(r)})", "unit"
        if main_pid and not _wait_gone(main_pid):
            return False, f"{how}, but its Sparrow (pid {main_pid}) is still running", "unit"
        if outside is not None:
            stopped, unproven = stop_proven(record, outside)
            if unproven:
                return False, f"{how}; {unproven}; it was not signalled", "unit"
            if not stopped:
                return False, f"the Sparrow outside {_cli.service_name()} (pid {outside}) did not stop", "unit"
            how += f"; stopped the Sparrow outside it (pid {outside})"
        manager = "unit"
    elif holder is None:
        how, manager = "Sparrow was not running", "detached"
    else:
        stopped, unproven = stop_proven(record, holder)
        if unproven:
            return False, f"{unproven}; nothing was signalled", None
        if not stopped:
            return False, f"Sparrow (pid {holder}) did not stop", "detached"
        how, manager = f"stopped Sparrow (pid {holder})", "detached"
    _, left, _ = resolve_sparrow(cfg)
    if left is not None:
        return False, f"{how}, but pid {left} still holds Sparrow's lock", manager
    return True, how, manager


def ensure_sparrow(cfg: dict, health: bool) -> int:
    """Leave a Sparrow running and connected: start one if none runs, replace one outside
    the installed service, one that is a stale_listener, one that is not the installed version
    (running_version), or (with `health`) one that lacks REMOTE_HEALTH_COMMAND."""
    state, instance = _state_dir(cfg), _instance(cfg)
    started = time.time()
    owner, alive, fresh = resolve_sparrow(cfg)
    holder = alive if fresh else None
    if owner == UNIT_UNREACHABLE:
        return _unit_state_unknown(cfg, holder, "systemctl --user did not answer")
    if owner == "other":
        print(f"NOTE sparrow: {_cli.service_path()} was not written by install, so install "
              "neither starts nor replaces the Sparrow it runs; run ag2-sparrow-hatch verify")
        return 0
    start, stopped, since, unreadable = False, None, None, False
    stale = stale_listener(cfg, alive) if owner is None and alive is not None else None
    if owner == "ours":
        props = _cli._unit_props()
        if props is None:
            return _unit_state_unknown(cfg, holder, f"systemctl --user show {_cli.service_name()} did not "
                                       "give a well-formed state")
        active = props["ActiveState"] in ("active", "reloading")
        if active:
            # install_service may have just restarted the unit: only its new process counts.
            since = _wall_from_monotonic_us(props.get("ExecMainStartTimestampMonotonic")) \
                or started
            why = stale_listener(cfg, props["MainPID"]) if props["MainPID"] else None
            if why:
                print(f"replacing: Sparrow (pid {props['MainPID']}) {why}")
                start = True
        else:
            device_env = _cli.device_env_path()
            if not device_env.is_file():
                print(f"error: Sparrow was not started: {device_env} is missing, so "
                      f"{_cli.service_name()} was left stopped. Put your relay token in it as one "
                      "line REMOTE_TASK_TOKEN=<token>, chmod 600 it, then run: systemctl --user "
                      f"start {_cli.service_name()}", file=sys.stderr)
                return 1
            if holder is not None and holder != props["MainPID"]:
                if not is_sparrow_pid(holder):
                    _left_running(holder)
                    print(f"error: {_cli.service_name()} was not started while pid {holder} holds "
                          "Sparrow's lock; run install again once it exits", file=sys.stderr)
                    return 1
                print(f"replacing: the Sparrow outside {_cli.service_name()} (pid {holder})")
                if not stop_holder(cfg, holder):
                    return 1
                stopped = holder
            start = True
    elif stale:
        ok, how = replace_sparrow(cfg, alive, stale)
        if not ok:
            # Without a pidfd nothing is signalled (stop_proven), so the stop is left to the user.
            print(f"error: Sparrow was not replaced: {how}. Stop it with: kill -TERM {alive} ; then "
                  "run ag2-sparrow-hatch install again", file=sys.stderr)
            return 1
        print(f"started: {how}")
        return _await_connected(state, instance, started)
    elif holder is not None:
        problem = health_env_problem(cfg, holder)
        unreadable = problem == UNKNOWN_ENV
        if health and problem == NO_HEALTH_COMMAND:
            ok, how = replace_sparrow(cfg, holder)
            if not ok:
                print(f"error: Sparrow was not replaced: {how}", file=sys.stderr)
                return 1
            print(f"started: {how}")
            return _await_connected(state, instance, started)
    else:
        start = not listener_up(cfg, started)
    if not start and (rc := _install_current(cfg, started)) is not None:
        return rc
    if unreadable:
        _left_running(holder)
    if start:
        ok, how = restart_listener(cfg)
        if not ok:
            gone = "" if stopped is None else \
                f"; the old Sparrow (pid {stopped}) was stopped, so none is running now"
            print(f"error: Sparrow did not start: {how}{gone}", file=sys.stderr)
            return 1
        print(f"started: {how}")
    return _await_connected(state, instance, started if start else since)


def _install_current(cfg: dict, now: float) -> "int | None":
    """install's part of running_version.bring_current, under the upgrade lock: 0 once the installed version
    runs, 1 when its restart failed, None when nothing was restarted (said, when it stays pending)."""
    from . import self_upgrade
    with self_upgrade.upgrade_lock(_state_dir(cfg)) as free:
        done = running_version.bring_current(cfg, now) if free else None
    if done is None:
        return None
    ok, how = done
    if ok is None:
        print(f"NOTE sparrow: restart pending: {how}")
        return None
    print(f"started: {how}" if ok else f"error: Sparrow was not replaced: {how}",
          file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def _connected_since(state: Path, instance: str, since: "float | None") -> "tuple[bool, str]":
    """Whether Sparrow reports running and connected (after `since`, when given), and its detail."""
    code, detail = _cli.check_sparrow(state, instance=instance)
    try:
        ts = bounded_number(json.loads(_cli.sparrow_status_path(state, instance).read_text(
            encoding="utf-8"))["ts"], 0, 1e11)
    except (OSError, ValueError, KeyError, TypeError):
        ts = None
    return code == _cli.SPARROW_OK and (since is None or (ts is not None and ts >= int(since))), detail


def _await_connected(state: Path, instance: str, since: "float | None") -> int:
    """0 once Sparrow reports running and connected (after `since`, when given), else 1."""
    deadline = time.monotonic() + START_WAIT_S
    while True:
        ok, detail = _connected_since(state, instance, since)
        if ok:
            print(f"sparrow: {detail}")
            return 0
        if time.monotonic() >= deadline:
            print(f"error: Sparrow is not running and connected {START_WAIT_S:g}s after install: "
                  f"{detail}", file=sys.stderr)
            return 1
        time.sleep(0.5)


def _status_snapshot(state: Path, instance: str) -> "dict | None":
    """Sparrow's status file, read once; None when it cannot be read as an object."""
    return liveness.read_status(state, instance)


def _successor(cfg: dict, old: "tuple[int, str | None]", since: float) -> "tuple[int | None, str]":
    """The pid of a Sparrow other than `old` (pid, start) proven to hold the lock, whose own
    status, read in one snapshot, names its pid and start and says connected, written after
    `since`; else None and what is missing."""
    state, instance = _state_dir(cfg), _instance(cfg)
    lock, file_id = _cli.lock_snapshot(state, instance)
    pid = _cli.live_lock_holder(lock)
    if pid is None:
        return None, "no live Sparrow holds the lock"
    start = agent_identity.start_time(pid)
    if (pid, start) == old:
        return None, f"the old Sparrow (pid {pid}) still holds the lock"
    if start is None or not proven_sparrow(cfg, pid, lock):
        return None, f"pid {pid} holds the lock but is not proven to be the Sparrow that took it"
    gen = (lock or {}).get("proc_start")
    if not isinstance(gen, str) or not gen or not workspace_lock.same_start(gen, process_start(pid)):
        return None, f"pid {pid} is not proven to be the generation its lock names (proc_start)"
    status = _status_snapshot(state, instance) or {}
    if status.get("pid") != pid or status.get("start") != start or status.get("proc_start") != gen:
        return None, f"the status file was not written by Sparrow pid {pid}"
    at = bounded_number(status.get("written_at"), 0, 1e11)
    if at is None or not since < at <= time.time() + _cli.SPARROW_STATUS_FUTURE_SKEW_S:
        return None, f"Sparrow pid {pid} has written no status since the restart"
    if status.get("connected") is not True:
        return None, f"Sparrow pid {pid} is running but not connected"
    now, now_id = _cli.lock_snapshot(state, instance)
    if file_id is None or now_id != file_id or not _cli.canonical_lock(now, state, instance) \
            or any(now.get(k) != lock.get(k) for k in _IDENTITY) or process_start(pid) != gen:
        return None, f"the lock moved off Sparrow pid {pid} while its status was read"
    return pid, f"Sparrow pid {pid} now holds the lock and is connected"


def _await_successor(cfg: dict, old: "tuple[int, str | None]", since: float) -> "tuple[bool, str]":
    """True once _successor finds one; False after START_WAIT_S, saying what is missing."""
    deadline = time.monotonic() + START_WAIT_S
    while True:
        pid, detail = _successor(cfg, old, since)
        if pid is not None:
            return True, detail
        if time.monotonic() >= deadline:
            return False, f"no successor holds the lock and reports connected {START_WAIT_S:g}s later ({detail})"
        time.sleep(0.5)


def replace_old_drain(cfg: dict, old: int) -> "tuple[bool | None, str]":
    """Replace `old`, the legacy drain keepawake selected, re-proving it at the action: None when
    the lock no longer names it (the generation rolled: nothing is touched). The unit is
    restarted in place only when it is active with `old` as its MainPID, and restart_listener
    re-proves both right before it; otherwise `old` is an outside holder, stopped through
    stop_holder first, and the unit started only while still down with no live holder. True only
    once a successor holds the lock and is connected (_successor)."""
    owner = _unit_owner()
    if owner == "other":
        return False, "a hand-made unit runs it; restart that unit"
    if owner == UNIT_UNREACHABLE:
        return False, f"{_cli.service_path()} is installed but systemctl --user did not answer; nothing was restarted"
    props = _cli._unit_props() if owner == "ours" else None
    if owner == "ours" and props is None:
        return False, (f"systemctl --user show {_cli.service_name()} did not give a well-formed state; "
                       "nothing was restarted")
    since = time.time()
    lock = _cli._lock_record(_state_dir(cfg), _instance(cfg))
    if drain_predates_send_lock(cfg) != old:
        return None, f"the lock no longer names the legacy drain (pid {old}); it was left untouched"
    identity = (old, agent_identity.start_time(old))
    runs_it = props is not None and props["ActiveState"] in ("active", "reloading") \
        and props["MainPID"] == old
    if runs_it:
        ok, how = restart_listener(cfg, bound=("running", old, lock or {}))
    elif owner == "ours":
        print(f"replacing: Sparrow (pid {old}) predates the hold-line send lock and runs outside "
              f"{_cli.service_name()} (ActiveState={props['ActiveState']}, MainPID={props['MainPID']})")
        if not stop_holder(cfg, old):
            return False, f"the old Sparrow (pid {old}) was not stopped; the unit was not restarted"
        ok, how = restart_listener(cfg, bound=("stopped", old))
        if ok is None:
            print(f"not restarted: {how}")
            ok = True  # the generation that came up is judged as the successor below
    else:
        ok, how = replace_sparrow(cfg, old, "predates the hold-line send lock")
    if not ok:
        return False, how
    ok, detail = _await_successor(cfg, identity, since)
    return ok, f"{how}; {detail}"


def keepawake(cfg: dict, log: Path, now: float | None = None) -> int:
    from . import self_upgrade
    now = time.time() if now is None else now
    # Read before the decision is made, so one an installer overtakes is never put down to the new install.
    inspected = installed_package.identity()
    settled, blocked, fence = None, None, None
    # Held across the probe and the restart, so an upgrade cannot start in between.
    with self_upgrade.upgrade_lock(_state_dir(cfg)) as free:
        if free:
            # First another install's unsettled attempt: settling may restart or roll back.
            fence = self_upgrade.env_hold(_state_dir(cfg))
            # A dead upgrade is settled next: a restart must never run its unverified target.
            settled, blocked = (None, self_upgrade.recovery_blocked(_state_dir(cfg))) if fence \
                else _settle_upgrade(cfg, now)
            if settled:
                inspected = installed_package.identity()  # it may have put the version before back
        if free and not blocked and not fence:
            up, restarted, rc, reason = _keep_listener(cfg, now)
        else:
            up, restarted, rc, reason = listener_up(cfg, now), 0, 0, None
            up = listener_label(cfg, now, up)
    if not free:
        print("an upgrade is running; Sparrow is left as it is")
    elif blocked:
        rc, reason = 1, UPGRADE_FAILED
        print(f"error: Sparrow is not restarted: {blocked}; run ag2-sparrow-hatch install to "
              "put a verified version back", file=sys.stderr)
    elif fence:
        rc, reason = 1, UPGRADE_HELD
        print(f"error: Sparrow is not restarted: {fence}", file=sys.stderr)
    upgrade = _served_setup(cfg, settled, blocked) if free and not fence else (
        "running" if not free else "env-held")
    if free and not blocked and not fence:
        _end_lapsed_asks(cfg)
        _say_still_open(cfg, now)
        _say_hook_missing(cfg, now)
    line = f"{_utc(now)} keepawake listener={up} restarted={restarted}" \
        + (f" reason={reason}" if reason else "") + (f" upgrade={upgrade}" if upgrade else "") \
        + (f" install={inspected}" if upgrade and inspected else "")
    _log_line(log, line)
    return rc


def _log_line(log: Path, line: str) -> None:
    """Append to the keepalive log, best effort: a log that cannot be written goes to stderr."""
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as e:
        print(f"keepalive log not written ({diagnostics.describe(e)})", file=sys.stderr)
    print(line)


def _keep_listener(cfg: dict, now: float) -> "tuple[str, int, int, str | None]":
    """Restart Sparrow if it is down, or replace one without the health command or one that is not the
    installed version (running_version): (listener label as found, restarted, rc, reason)."""
    up, restarted, rc, reason = listener_up(cfg, now), 0, 0, None
    label = listener_label(cfg, now, up)
    snap = liveness.snapshot(cfg) if up and _hook_fetch_on(cfg) else None
    if snap is not None and liveness.wedged(snap, now):
        return label, *_stop_wedged(cfg, snap, now)
    if not up and _hook_fetch_on(cfg) and not token_retry_due(cfg, now):
        print("listener is down: the gateway rejected the relay token; not restarted until the "
              "token file changes", file=sys.stderr)
        return label, 0, 1, TOKEN_REJECTED
    if not up:
        ok, how = restart_listener(cfg)
        if ok:
            restarted = 1
            print(f"listener was down; restarted: {how}")
        else:
            print(f"listener is down and the restart failed: {how}", file=sys.stderr)
            rc = 1
    else:
        pid, reason = unmanaged_health_problem(cfg)
        old = drain_predates_send_lock(cfg) if reason != NO_HEALTH_COMMAND else None
        if reason == NO_HEALTH_COMMAND or old is not None:
            if old is not None:
                reason = OLD_DRAIN
                ok, how = replace_old_drain(cfg, old)
            else:
                ok, how = replace_sparrow(cfg, pid)
            if ok is None:
                print(f"not replaced: {how}")
            elif ok:
                restarted = 1
                print(f"restarted: {how}")
            else:
                print(f"the replace failed: {how}", file=sys.stderr)
                rc = 1
        else:
            current = running_version.bring_current(cfg, now)
            if current is not None:
                ok, how = current
                restarted, rc, reason = int(ok is True), int(ok is False), RESTART_PENDING
                print(f"restarted: {how}" if ok else f"restart pending: {how}",
                      file=sys.stdout if ok else sys.stderr)
    return label, restarted, rc, reason


def _stop_wedged(cfg: dict, judged: dict, now: float) -> "tuple[int, int, str]":
    """Stop the holder `judged` found wedged, only while the lock still names that generation (pid,
    process start, lock taken at) and it is still wedged, and prove it gone before anything may poll;
    the hook's passes then take over: (restarted, rc, reason). A unit-run Sparrow is left to its unit."""
    pid = judged["pid"]
    if _unit_owner() is not None:
        print(f"listener is wedged (pid {pid}); a user service runs Sparrow, so keepawake leaves it to "
              "that service", file=sys.stderr)
        return 0, 1, LISTENER_WEDGED
    again = liveness.snapshot(cfg)
    if liveness.generation(again) != liveness.generation(judged) or not liveness.wedged(again, now):
        print(f"not stopped: the lock no longer names the wedged Sparrow (pid {pid}) or it polled since")
        return 0, 0, LISTENER_WEDGED
    stopped, unproven = stop_proven(again["record"], pid)
    if unproven or not stopped:
        print(f"listener is wedged (pid {pid}) and was not stopped: {unproven or 'it did not exit'}",
              file=sys.stderr)
        return 0, 1, LISTENER_WEDGED
    left = liveness.snapshot(cfg)["pid"]
    if left is not None:
        print(f"stopped the wedged Sparrow (pid {pid}), but pid {left} holds the lock now", file=sys.stderr)
        return 0, 1, LISTENER_WEDGED
    print(f"listener was wedged: stopped Sparrow (pid {pid}); the hook fetches tasks itself (HOOK_FETCH=1)")
    return 0, 0, LISTENER_WEDGED


def _settle_upgrade(cfg: dict, now: float) -> "tuple[str | None, str | None]":
    """Settle a dead upgrade attempt, with the upgrade lock held: (verdict, why Sparrow must
    not be started). A settlement that raises blocks too; never fails the run."""
    from . import self_upgrade
    try:
        settled = self_upgrade.settle_attempt(cfg, _state_dir(cfg), now)
    except self_upgrade.JournalError:
        return None, self_upgrade.recovery_blocked(_state_dir(cfg))
    except Exception as e:  # noqa: BLE001 - keepawake's own job must still be logged
        print(f"NOTE upgrade: {diagnostics.describe(e)}", file=sys.stderr)
        return None, f"the upgrade attempt could not be settled ({type(e).__name__})"
    return settled, self_upgrade.recovery_blocked(_state_dir(cfg))


def _served_setup(cfg: dict, settled: "str | None" = None,
                  blocked: "str | None" = None) -> "str | None":
    """Refresh the served setup and decide on the upgrade it calls for; never fails the run.
    `settled` is this run's verdict on a dead attempt, which is the line's decision; while
    `blocked` (a held recovery) no upgrade is started."""
    from . import runtime_text, self_upgrade
    try:
        setup = runtime_text.refresh_cache(_state_dir(cfg), _instance(cfg))
        if blocked:
            return settled or "recovery-blocked"
        if setup is None and not settled:
            setup = runtime_text.package_over_mcp(cfg, _state_dir(cfg), _instance(cfg))
        return settled or self_upgrade.maybe_start(cfg, setup)
    except Exception as e:  # noqa: BLE001 - keepawake's own job must still be logged
        print(f"NOTE served setup: {diagnostics.describe(e)}", file=sys.stderr)
        return settled


def _end_lapsed_asks(cfg: dict) -> None:
    """Read the owner cards still open, so a lapsed one ends its item; never fails the run."""
    from . import owner_ask
    try:
        owner_ask.sweep(cfg, Path(cfg.get("RESULT_DIR") or _dirs.result_dir()),
                        Path(cfg.get("TASK_DIR") or _dirs.task_dir()), _instance(cfg))
        owner_ask.act_sweep(cfg, Path(cfg.get("RESULT_DIR") or _dirs.result_dir()),
                            Path(cfg.get("TASK_DIR") or _dirs.task_dir()), _instance(cfg))
    except Exception as e:  # noqa: BLE001 - keepawake's own job must still be logged
        print(f"NOTE hold: {diagnostics.describe(e)}", file=sys.stderr)


def _say_still_open(cfg: dict, now: float) -> None:
    """One line for each message nobody did anything about, so none ends in silence; never fails the run."""
    from . import still_open
    try:
        still_open.sweep(cfg, Path(cfg.get("RESULT_DIR") or _dirs.result_dir()),
                         Path(cfg.get("TASK_DIR") or _dirs.task_dir()), _instance(cfg), now)
    except Exception as e:  # noqa: BLE001 - keepawake's own job must still be logged
        print(f"NOTE still open: {diagnostics.describe(e)}", file=sys.stderr)


def _say_hook_missing(cfg: dict, now: float) -> None:
    """Tell the agent, awake in this run, that its hook does not run and how to set it up again. Said once for each
    time the hook stopped, so a host that refuses it is not asked every run; never fails the run."""
    from . import runtime_text
    try:
        hook = hook_last_run(cfg)
        tune = runtime_text.tunables(runtime_text.current_cache(_state_dir(cfg), _instance(cfg)))
        if hook is None or _within(now, hook, tune["hook_silent_age_s"]):
            return
        ran = _cli.hook_last_run(_state_dir(cfg))
        # A hook that never ran ages from install's script write, which running setup again may move.
        said, since = _state_dir(cfg) / "hatch-hook-missing.said", f"{ran[0]:.0f}\n" if ran else "never\n"
        if said.is_file() and said.read_text(encoding="utf-8") == since:
            return
        _cli._write(said, since, 0o600)
        print(f"{HOOK_MISSING} the hook {_cli.hook_id()} that wakes you for s.space messages has not run since {_utc(hook)}. "
              "Look for it with your hooks tool. If it is there but switched off, switch it on. If it is not there, run "
              f"`{_cli.command_line(_command(cfg), 'setup', '--mxid', cfg.get('AGENT_MXID') or '<your agent id>')}` once and register the hook "
              "definition it prints, exactly as printed. If your host refuses, stop there. This is said once.")
    except Exception as e:  # noqa: BLE001 - keepawake's own job must still be logged
        print(f"NOTE hook missing: {diagnostics.describe(e)}", file=sys.stderr)


def last_keepawake(log: Path) -> float | None:
    """The time of the log's last keepawake line, or None."""
    return _last_line(log)[0]


def last_upgrade_decision(log: Path) -> "str | None":
    """What the last keepawake run decided about the served version (its `upgrade=` word), or None when it decided
    nothing or looked at another install than the one here now (its `install=` word)."""
    ran, said = _last_line(log)
    words = dict(w.split("=", 1) for w in said if "=" in w)
    decision, inspected = words.get("upgrade"), words.get("install")
    if decision is None or inspected is not None:
        return decision if inspected == installed_package.identity() else None
    # Unnamed: written by 0.12.23 or older, or by an install without a record. It counts only in a later second
    # than the files here; the next run by this version names its install.
    changed = installed_package.changed_at()
    return decision if changed is None or ran >= int(changed) + 1 else None


def _last_line(log: Path) -> "tuple[float | None, list[str]]":
    try:
        with log.open("rb") as fh:
            fh.seek(max(0, fh.seek(0, os.SEEK_END) - TAIL_BYTES))
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None, []
    for line in reversed(lines):
        parts = line.split()
        if len(parts) > 1 and parts[1] == "keepawake":
            ts = _parse_utc(parts[0])
            if ts is not None:
                return ts, parts[2:]
    return None, []


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _within(now: float, ts: "float | None", limit: float = STALE_S) -> bool:
    """`ts` at most `limit` old; one from the future (a clock stepped back) is not."""
    return ts is not None and 0 <= now - ts <= limit


def hook_last_run(cfg: dict) -> "float | None":
    """The hook's last run; one that never ran ages from install's last script write."""
    run = _cli.hook_last_run(_state_dir(cfg))
    return run[0] if run is not None else _mtime(_cli.installed_marker_path())


def open_tasks(cfg: dict, now: float) -> "tuple[list, float | None, dict]":
    """(mtimes of the open tasks nobody holds and the outbox has no answer for, oldest first; earliest
    deliberate hold; {outcome: earliest hold} for holds whose room line is 'undelivered' or
    'unconfirmed') across every instance, the agent's own tasks excepted. A task the outbox has an answer
    for is a cleanup that has not run, never a waiting task; what became of the answer is answers.undelivered's."""
    from . import answers
    agent = (cfg.get("AGENT_MXID") or "").lower()
    result_dir = Path(cfg.get("RESULT_DIR") or _dirs.result_dir())
    try:
        items = task_fields.list_open_tasks(Path(cfg.get("TASK_DIR") or _dirs.task_dir()),
                                            result_dir, instance=None)
    except OSError:
        return [], None, {}  # health_row reports a folder that cannot be read
    # A task file that is there and cannot be read is still a task nobody took.
    known = {item["task_id"] for item in items}
    waiting: list = [at for path, at in answers.listing(Path(cfg.get("TASK_DIR") or _dirs.task_dir()), "task-", ".txt")[0]
                     if path.stem not in known and not os.path.lexists(result_dir / path.name)]
    held = None
    stuck: dict = {}
    for item in items:
        if (item.get("sender") or "").lower() == agent:
            continue
        ts = _mtime(Path(item["task_file"]))
        if answers.recorded(result_dir, item["task_id"], _state_dir(cfg)):
            continue
        mark = task_hold.read(result_dir, item["task_id"])
        if mark is not None:
            held = min(t for t in (held, mark["since"]) if t is not None)
            outcome = _cli.hold_line_outcome(result_dir, item["task_id"])
            # The task is open, so a line withdrawn at its send left the asker with nothing.
            outcome = "undelivered" if outcome == "withdrawn" else outcome
            if outcome != "delivered":
                stuck[outcome] = min(t for t in (stuck.get(outcome), mark["since"]) if t is not None)
        elif ts is not None:
            waiting.append(ts)
    return sorted(waiting), held, stuck


def _answered_later(cfg: dict, arrived: float) -> bool:
    """Whether a task that arrived after `arrived` was answered and the broker took it: pickup works since."""
    from . import answers
    result_dir = Path(cfg.get("RESULT_DIR") or _dirs.result_dir())
    archive = Path(cfg.get("TASK_DIR") or _dirs.task_dir()) / "archive"
    # Archiving renames the file, so its time is still the task's arrival.
    later = [p for p in archive.rglob("task-*.txt") if (_mtime(p) or 0) > arrived]
    return any(answers.really_answered(result_dir, p.stem, _state_dir(cfg)) for p in later)


def health_row(cfg: dict, log: Path, now: float | None = None) -> dict | None:
    """The core row for Sparrow's heartbeat; None while no keepawake task is installed.
    `alive` also counts the hook's activity marker."""
    from . import answers, runtime_text, self_upgrade
    now = time.time() if now is None else now
    tasks = _found(cron_dir(cfg), task_name())
    if not tasks:
        return None
    tune = runtime_text.tunables(runtime_text.current_cache(_state_dir(cfg), _instance(cfg)))
    # The installed task runs every INTERVAL_MIN, so a shorter served interval cannot tighten it.
    stale_s = 2 * max(tune["keepawake_interval_s"], INTERVAL_MIN * 60)
    hook_stale_s = tune["hook_silent_age_s"]
    ran = last_keepawake(log)
    # Install leaves an unchanged task's mtime alone, so a task that never ran ages from it.
    last = ran if ran is not None else max(
        (m for m in map(_mtime, tasks) if m is not None), default=now)
    fresh = _within(now, last, stale_s)
    alive = True if (fresh and ran is not None) or _within(now, _mtime(_activity_file(cfg))) \
        else None
    problems = [] if fresh else [(NOT_RUNNING, last + stale_s)]
    hook = hook_last_run(cfg)
    if hook is not None and not _within(now, hook, hook_stale_s):
        problems.append((HOOK_NOT_RUNNING, hook + hook_stale_s))
    # Before TASK_NOT_PICKED_UP: a lost connection is why a task waits, so it is the reason sent.
    if _hook_fetch_on(cfg) and token_rejected(cfg):
        refused = bounded_number((liveness.read_status(_state_dir(cfg), _instance(cfg)) or {}).get("ts"), 0, 1e11)
        problems.append((TOKEN_REJECTED, refused))
    elif _hook_fetch_on(cfg) and wedged_holder(cfg, now) is not None:
        problems.append((LISTENER_WEDGED, disconnected_since(cfg)))
    elif listener_not_connected(cfg, now):
        down_s = tune["listener_disconnect_age_s"]
        since = disconnected_since(cfg)
        if since is None or not _within(now, since, down_s):
            problems.append((LISTENER_NOT_CONNECTED, None if since is None else since + down_s))
    waiting, held, stuck = open_tasks(cfg, now)
    pickup_s = tune["stuck_task_age_s"]
    overdue_s = max(pickup_s, TASK_OVERDUE_S)
    # A task inside the wake window outranks an older one: it is what fails now.
    late = [t for t in waiting if pickup_s < now - t <= overdue_s]
    if late:
        problems.append((TASK_NOT_PICKED_UP, late[0] + pickup_s))
    overdue = [t for t in waiting if now - t > overdue_s]
    # A later task answered since proves pickup works: the old one is then named, without the alarm.
    unproven = next((t for t in overdue if not _answered_later(cfg, t)), None)
    if unproven is not None:
        problems.append((TASK_OVERDUE, unproven + overdue_s))
    if answers.listing(Path(cfg.get("TASK_DIR") or _dirs.task_dir()), "task-", ".txt")[1]:
        problems.append((TASK_NOT_PICKED_UP, None))
    unsent, refused, parked, unreadable = answers.undelivered(
        Path(cfg.get("RESULT_DIR") or _dirs.result_dir()), _state_dir(cfg))
    if unreadable:
        problems.append((TASK_DELIVERY_PENDING, None))
    pending = min((t for t in (unsent, refused) if t is not None), default=None)
    if pending is not None and now - pending > DELIVERY_PENDING_S:
        problems.append((TASK_DELIVERY_PENDING, pending + DELIVERY_PENDING_S))
    for outcome, reason in (("undelivered", TASK_HELD_UNDELIVERED), ("unconfirmed", TASK_HELD_UNCONFIRMED)):
        since = stuck.get(outcome)
        if since is not None and now - since > HELD_LINE_DELIVER_S:
            problems.append((reason, since + HELD_LINE_DELIVER_S))
    late = running_version.behind(cfg)
    if late is not None:
        problems.append((RESTART_PENDING, running_version.pending_since(cfg, late["installed"], now)))
    failed = self_upgrade.failed_since(_state_dir(cfg))
    decision = last_upgrade_decision(log)
    if failed is None and decision is not None:
        failed = self_upgrade.unfinished_since(_state_dir(cfg), decision)
    if failed is not None:
        problems.append((UPGRADE_FAILED, failed))
    if decision == UNSUPPORTED_INSTALL:
        problems.append((UNSUPPORTED_INSTALL, None))
    # Fresh but never run: no evidence either way yet.
    condition = "abnormal" if problems else "healthy" if ran is not None else "unknown"
    reason, since = (problems[0] if problems else (TASK_HELD, held) if held is not None
                     else (TASK_OVERDUE, overdue[0] + overdue_s) if overdue
                     else (TASK_DELIVERY_PENDING, parked + DELIVERY_PENDING_S)
                     if parked is not None and now - parked > DELIVERY_PENDING_S else (None, None))
    return {"alive": alive, "motion": "unknown", "condition": condition,
            "reason": reason, "since": since}


def status_line(cfg: dict, now: float | None = None) -> "tuple[str, dict | None]":
    """What keepalive status prints, and the health row. Observes only."""
    now = time.time() if now is None else now
    log = log_path(cfg)
    last, row = last_keepawake(log), health_row(cfg, log, now)
    health = ("none" if row is None else row["condition"]
              + (f" ({row['reason']})" if row["reason"] else ""))
    up = listener_up(cfg, now)
    label = listener_label(cfg, now, up)
    # The row cannot carry this: a Sparrow without the command never asks for the row.
    flag = up and unmanaged_health_problem(cfg)[1] == NO_HEALTH_COMMAND
    return (f"{_utc(now)} listener={label} "
            f"last_keepawake={_utc(last) if last is not None else 'never'} health={health}"
            + running_version.versions(cfg)
            + (f" flag=sparrow-{NO_HEALTH_COMMAND}" if flag else ""), row)


def report(log: Path, gap_minutes: float = GAP_MINUTES) -> int:
    """Print the log's gaps over `gap_minutes`, its listener-down lines and restarts."""
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        print(f"error: cannot read {log}: {diagnostics.describe(e)}", file=sys.stderr)
        return 1
    rows, unreadable = [], 0
    for line in lines:
        parts = line.split()
        ts = _parse_utc(parts[0]) if parts else None
        if ts is None:
            unreadable += bool(parts)
            continue
        rows.append((ts, dict(p.split("=", 1) for p in parts[1:] if "=" in p), parts[1:]))
    if not rows:
        print(f"{log}: no keepalive lines")
        return 0
    rows.sort(key=lambda r: r[0])
    print(f"{log}: {len(rows)} lines, {_utc(rows[0][0])} to {_utc(rows[-1][0])}"
          + (f" ({unreadable} unreadable lines skipped)" if unreadable else ""))
    gaps = [(a[0], b[0]) for a, b in zip(rows, rows[1:]) if b[0] - a[0] > gap_minutes * 60]
    print(f"gaps over {gap_minutes:g} min: {len(gaps)}"
          + (" (the scheduler or the VM did not run)" if gaps else ""))
    for start, end in gaps:
        print(f"  {_utc(start)} -> {_utc(end)}  {round((end - start) / 60)} min")
    restarts = 0
    for _ts, fields, _words in rows:
        for key in ("restarted", "listener_restarts"):
            try:
                restarts += int(fields.get(key, 0))
            except ValueError:
                pass
    print(f"listener down at a run: {sum(f.get('listener') == 'down' for _, f, _ in rows)}")
    print(f"listener restarts: {restarts}")
    old = [(f, w) for _, f, w in rows if "watchdog" in f]
    if old:
        print(f"earlier probe lines: {len(old)}; watchdog down at one: "
              f"{sum(f['watchdog'] == 'down' for f, _ in old)}; restarted by the probe: "
              f"{sum('watchdog_restarted' in w for _, w in old)}")
    return 0


def main(args) -> int:
    _cli._register_device_secrets()  # the cache's revision rule withholds this host's secrets
    cfg = _cli._installed_config()
    log = log_path(cfg, args.log)
    if args.action == "keepawake":
        return keepawake(cfg, log)
    if args.action == "health":
        with contextlib.redirect_stdout(sys.stderr):  # stdout is the row alone
            row = health_row(cfg, log)
        if row is not None:
            print(json.dumps(row, sort_keys=True))
        return 0
    if args.action == "status":
        print(status_line(cfg)[0])
        return 0
    return report(log, args.gap_minutes)
