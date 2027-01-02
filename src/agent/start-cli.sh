#!/bin/bash
# Canonical persistent-core launcher. Runtime-specific behavior lives under
# src/agent/<runtime>/cli/; every caller uses this dispatcher.
set -euo pipefail

# Pure bash, no external dirname: this dispatcher is the boot chain's own
# first line (startup.sh execs straight into it), run before anything has
# confirmed PATH resolves basic commands at all.
case "$0" in
  */*) _self_dir="${0%/*}" ;;
  *)   _self_dir="." ;;
esac
REPO="$(cd "$_self_dir/../.." && pwd)"
unset _self_dir
# Windows-only helpers. A tree without the file (macOS, Linux) launches as it always did.
if [ -r "$REPO/src/agent/host-proc.sh" ]; then
  # shellcheck source=host-proc.sh
  . "$REPO/src/agent/host-proc.sh"
else
  sutando_host_windows() { return 1; }
fi
# The tmux guard below runs before either runtime launcher; it needs the same PATH they get.
. "$REPO/src/agent/launch-path.sh"
sutando_append_launch_path "$REPO"

# Direct restarts (menu bar, health-check recovery, and manual --restart) do
# not pass through startup.sh. Load the same repo configuration here so policy
# switches such as SUTANDO_SELF_DEVELOPMENT_ENABLED survive every launch path.
# Preserve an explicit ambient override (including an empty/invalid value): the
# skill-config contract puts process env above .env, and invalid values must
# reach the policy helper so it can fail closed instead of using the enabled
# manifest default.
if [ -f "$REPO/.env" ]; then
  _self_dev_was_set=0
  if [ "${SUTANDO_SELF_DEVELOPMENT_ENABLED+x}" = x ]; then
    _self_dev_was_set=1
    _self_dev_ambient="$SUTANDO_SELF_DEVELOPMENT_ENABLED"
  fi
  _codex_reset_was_set=0
  if [ "${SUTANDO_CODEX_AUTO_RESET_ENABLED+x}" = x ]; then
    _codex_reset_was_set=1
    _codex_reset_ambient="$SUTANDO_CODEX_AUTO_RESET_ENABLED"
  fi
  set -a
  # shellcheck disable=SC1091
  source "$REPO/.env"
  set +a
  if [ "$_self_dev_was_set" = 1 ]; then
    export SUTANDO_SELF_DEVELOPMENT_ENABLED="$_self_dev_ambient"
  fi
  if [ "$_codex_reset_was_set" = 1 ]; then
    export SUTANDO_CODEX_AUTO_RESET_ENABLED="$_codex_reset_ambient"
  fi
  unset _self_dev_was_set _self_dev_ambient
  unset _codex_reset_was_set _codex_reset_ambient
fi

# `--runtime <name>` (or `--runtime=<name>`) names the runtime for THIS launch,
# wherever it appears: graceful-restart.sh relays its args after `--restart`, so
# a leading-only parse silently dropped the switch. A caller that recorded one
# must not get the core's config substituted for it.
requested_runtime=""
_rest=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --runtime)
      if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        echo "start-cli: --runtime needs a value" >&2
        exit 2
      fi
      requested_runtime="$2"
      shift 2
      ;;
    --runtime=*)
      requested_runtime="${1#--runtime=}"
      if [ -z "$requested_runtime" ]; then
        echo "start-cli: --runtime needs a value" >&2
        exit 2
      fi
      shift
      ;;
    *)
      _rest+=("$1")
      shift
      ;;
  esac
done
# The `+` guard keeps an empty array valid under `set -u` on bash 3.2.
set -- ${_rest[@]+"${_rest[@]}"}
unset _rest

if [ -n "$requested_runtime" ]; then
  runtime="$requested_runtime"
else
  runtime="$(bash "$REPO/scripts/sutando-config.sh" core-runtime)" || {
    echo "start-cli: failed to resolve core runtime" >&2
    exit 1
  }
fi

case "$runtime" in
  claude|codex)
    launcher="$REPO/src/agent/$runtime/cli/start-cli.sh"
    ;;
  *)
    echo "start-cli: unsupported core runtime: $runtime" >&2
    exit 2
    ;;
esac

if [ ! -x "$launcher" ]; then
  echo "start-cli: $runtime launcher is missing or not executable: $launcher" >&2
  exit 1
fi

for _arg in "$@"; do
  case "${_arg%%=*}" in
    --external-helpers|--no-schedule-reconcile)
      if [ "$runtime" != "codex" ]; then
        echo "start-cli: ${_arg%%=*} is supported only for Codex" >&2
        exit 2
      fi
      ;;
  esac
done

if [ -z "$requested_runtime" ] && [ -n "${SUTANDO_CORE_RUNTIME:-}" ]; then
  echo "start-cli: SUTANDO_CORE_RUNTIME=$runtime overrides core.runtime for this invocation." >&2
  echo "start-cli: use --runtime codex or --runtime claude to select the intended runtime explicitly." >&2
fi

export SUTANDO_CORE_RUNTIME="$runtime"

# On a desktop install the core lives on the app's private socket, under its bundled tmux. A
# terminal launch that names neither took the /tmp default and started a second core beside
# the app's on a Homebrew tmux, both reading one inbox (2026-10-23, a core-suggested command).
desktop_app_support="$(sutando_desktop_app_support "$REPO")"
desktop_socket="${desktop_app_support:+$desktop_app_support/run/tmux.sock}"
if [ -n "$desktop_app_support" ]; then
  if [ -z "${SUTANDO_TMUX_SOCKET:-}" ]; then
    export SUTANDO_TMUX_SOCKET="$desktop_socket"
    echo "start-cli: desktop install: using its core socket $desktop_socket." >&2
  fi
  if [ -z "${SUTANDO_TMUX_BIN:-}" ] && [ -x "$desktop_app_support/engine/bin/tmux" ]; then
    export SUTANDO_TMUX_BIN="$desktop_app_support/engine/bin/tmux"
  fi
fi

# A config switch may find the other runtime still occupying the canonical
# tmux session. Detect it before delegation and turn a normal start into a
# restart; otherwise the selected launcher could attach to/reuse the wrong CLI.
tmux_socket="${SUTANDO_TMUX_SOCKET:-/tmp/sutando-tmux.sock}"
if sutando_host_windows; then
  # One spelling for the comparison below; the launcher exports its own for its helpers.
  tmux_socket="$(sutando_native_path "$tmux_socket")"
  desktop_socket="$(sutando_native_path "$desktop_socket")"
  export PSMUX_NO_WARM=1
  # Native helpers this launch starts spawn the shell it runs under (src/host_bash.py).
  export SUTANDO_BASH="${SUTANDO_BASH:-$(sutando_bash_exe)}"
fi
session="${SUTANDO_TMUX_SESSION:-sutando-core}"
. "$REPO/src/agent/tmux-socket-guard.sh"
sutando_tmux_socket_guard "$tmux_socket" "$REPO" || exit "$SUTANDO_EXIT_SOCKET_REFUSED"
# Before any session is created: the core, its notifier and its observer all inherit the server's.
sutando_clear_worker_routing_env "$tmux_socket" || exit "$SUTANDO_EXIT_SOCKET_REFUSED"
active_runtime=""
if command -v tmux >/dev/null 2>&1 && tmux -S "$tmux_socket" has-session -t "=$session" 2>/dev/null; then
  active_runtime="$(tmux -S "$tmux_socket" show-environment -t "=$session" SUTANDO_CORE_RUNTIME 2>/dev/null | sed 's/^SUTANDO_CORE_RUNTIME=//' || true)"
  if [ -z "$active_runtime" ]; then
    pane_command="$(tmux -S "$tmux_socket" display-message -p -t "=$session" '#{pane_current_command}' 2>/dev/null || true)"
    case "$pane_command" in claude|codex) active_runtime="$pane_command" ;; esac
  fi
fi
if [ -n "$active_runtime" ] && [ "$active_runtime" != "$runtime" ] \
   && [ "${1:-}" != "--restart" ] && [ "${1:-}" != "--force-restart" ]; then
  echo "Core runtime changed ($active_runtime → $runtime); restarting canonical session."
  set -- --restart "$@"
fi

# A restart the launcher will refuse must refuse here too, before any helper is reaped:
# otherwise the still-running core keeps its pane but loses task intake and observation.
. "$REPO/src/agent/restart-guard.sh"
case "${1:-}" in
  --restart|--force-restart)
    if sutando_restart_guard_refuses "${SUTANDO_CORE_SESSION:-}"; then
      sutando_restart_guard_explain
      sutando_restart_attempt_log "$REPO" "${1#--}" "$SUTANDO_RESTART_GUARD_REASON"
      exit 1
    fi
    ;;
esac

# An explicit --runtime on the desktop's socket is a switch the desktop must select too. Refuse
# here if that selection is unwritable; the launcher writes it once the new core is confirmed.
unset SUTANDO_DESKTOP_RUNTIME_SELECT
if [ -n "$requested_runtime" ] && [ -n "$desktop_app_support" ]; then
  if [ "$tmux_socket" != "$desktop_socket" ]; then
    echo "start-cli: $tmux_socket is not the desktop's core socket; its runtime selection is unchanged." >&2
  elif ! bash "$REPO/scripts/sutando-config.sh" desktop-runtime-select "$runtime" --check >/dev/null; then
    echo "start-cli: refusing to launch $runtime: the desktop would still select another runtime." >&2
    exit 1
  else
    export SUTANDO_DESKTOP_RUNTIME_SELECT="$runtime"
  fi
fi

# The Codex notifier is runtime-specific. Always reap it before launching a
# non-Codex core, including upgrades from sessions that predate runtime markers.
if [ "$runtime" != "codex" ] && command -v tmux >/dev/null 2>&1; then
  tmux -S "$tmux_socket" kill-session -t "=${session}-watcher" 2>/dev/null || true
  tmux -S "$tmux_socket" kill-session -t "=${session}-observer" 2>/dev/null || true
fi

# Every launch (startup.sh execs here; so does the desktop) starts the installed skills' launch
# hooks, detached; src/launch_hooks.py names no skill, and a launch never waits on or fails for one.
_hook_py="$(bash "$REPO/scripts/sutando-config.sh" python-bin 2>/dev/null)" && "$_hook_py" "$REPO/src/launch_hooks.py" || true

exec bash "$launcher" "$@"
