#!/bin/bash
# Preconditions on the core's tmux socket, checked by the dispatcher before any launcher runs.

# start-cli's exit code for a guard refusal; 3-10 and 12 already mean launcher prerequisite failures.
SUTANDO_EXIT_SOCKET_REFUSED=11

# Returns 0 when <tmux> sees no server on <socket> or the server is its own version, 2 when it
# reaches a server of another version, 1 when it cannot; sets _SUTANDO_TMUX_PROBLEM on non-zero.
_sutando_tmux_probe() {
  local bin="$1" socket="$2" out rc client server
  rc=0
  out="$("$bin" -S "$socket" list-sessions -F '#{version}' 2>&1)" || rc=$?
  if [ "$rc" != 0 ]; then
    case "$out" in
      ''|*"no server running"*|*"(No such file or directory)"*|*"(Connection refused)"*) return 0 ;;
    esac
    _SUTANDO_TMUX_PROBLEM="$bin cannot query the tmux server on $socket: ${out%%$'\n'*}"
    return 1
  fi
  client="$("$bin" -V 2>/dev/null || true)"
  # Windows, first line only: the tmux-compatible build there prints its own name and version after it.
  case "${OSTYPE:-}" in msys*|cygwin*) client="${client%%$'\n'*}"; client="${client%$'\r'}" ;; esac
  client="${client#tmux }"
  server="${out%%$'\n'*}"
  if [ -n "$client" ] && [ -n "$server" ] && [ "$client" != "$server" ]; then
    _SUTANDO_TMUX_PROBLEM="$bin is tmux $client, but tmux $server owns $socket"
    return 2
  fi
}

# Refuses (returns 1, one "start-cli: refusing to launch:" stderr line) when no tmux can reach the
# server that owns <socket>, or when <socket> is a desktop install's and <repo> is not its engine.
sutando_tmux_socket_guard() {
  local socket="$1" repo="$2" path_tmux exported bin rc chosen="" reachable="" mismatch=""
  local run_dir app_dir engine cands=()
  path_tmux="$(command -v tmux 2>/dev/null || true)"
  exported="${SUTANDO_TMUX_BIN:-}"
  _SUTANDO_TMUX_PROBLEM=""
  [ -n "$path_tmux" ] && cands+=("$path_tmux")
  if [ -n "$exported" ] && [ -x "$exported" ] && [ "$exported" != "$path_tmux" ]; then
    cands+=("$exported")
  fi
  for bin in ${cands[@]+"${cands[@]}"}; do
    rc=0
    _sutando_tmux_probe "$bin" "$socket" || rc=$?
    if [ "$rc" = 0 ]; then chosen="$bin"; break; fi
    if [ "$rc" = 2 ] && [ -z "$reachable" ]; then reachable="$bin"; mismatch="$_SUTANDO_TMUX_PROBLEM"; fi
  done
  if [ -z "$chosen" ] && [ -n "$reachable" ]; then
    echo "start-cli: warning: $mismatch; continuing with it, since it reaches that server." >&2
    chosen="$reachable"
  fi
  if [ -n "$chosen" ]; then
    # Launchers resolve tmux from PATH, so the client that reached the server goes first.
    if [ "$chosen" != "$path_tmux" ]; then
      PATH="$(dirname "$chosen"):$PATH"
      export PATH
    fi
  elif [ "${#cands[@]}" -gt 0 ]; then
    echo "start-cli: refusing to launch: $_SUTANDO_TMUX_PROBLEM; a client that cannot reach the server reads a live core as absent. Put the tmux that owns that server on PATH." >&2
    return 1
  elif [ -S "$socket" ]; then
    echo "start-cli: refusing to launch: a tmux server may own $socket, but no tmux is on PATH. Put the tmux that created it on PATH; installing another build would start a second, incompatible server." >&2
    return 1
  fi
  run_dir="$(dirname "$socket")"
  app_dir="$(dirname "$run_dir")"
  engine="$app_dir/engine/sutando"
  [ "${run_dir##*/}" = run ] && [ -d "$engine" ] || return 0
  [ "$(cd "$engine" && pwd -P)" = "$(cd "$repo" && pwd -P)" ] && return 0
  [ "${SUTANDO_ALLOW_FOREIGN_CORE_CHECKOUT:-}" = 1 ] && return 0
  echo "start-cli: refusing to launch: $socket belongs to the desktop engine at $engine, not this checkout ($repo). Set SUTANDO_ALLOW_FOREIGN_CORE_CHECKOUT=1 to replace the desktop's core with this checkout on purpose." >&2
  return 1
}

# What a pool worker's launch exports to route its session; the core has none of these.
SUTANDO_WORKER_ROUTING_VARS=(
  SUTANDO_INSTANCE_ID SUTANDO_WORKER_ID SUTANDO_WORKER_RUNTIME SUTANDO_WORKER_INCARNATION_ID
  SUTANDO_WORKER_ACT_AS_CORE SUTANDO_WORKER_BOOTSTRAP SUTANDO_WORKER_PLUGIN_DIRS
  SUTANDO_TASKS_DIR SUTANDO_RESULTS_DIR SUTANDO_WORKSPACE_DIR
  SUTANDO_INBOX_KIND SUTANDO_INBOX_RESOLVER SUTANDO_INBOX_RESOLVER_TIMEOUT
  SUTANDO_POOL_DELIVERY_SCRIPT SUTANDO_WATCHER_CMD SUTANDO_WATCHER_BEAT
  SUTANDO_TMUX_SESSION AG2_MCP_WORKER_CREDENTIAL
)

# Removes them from the global environment of the server on <socket> when it names a worker there
# (a server a worker's launch started hands them to every later session). Returns 1, with one
# "start-cli: refusing to launch:" stderr line, unless they are verified gone.
sutando_clear_worker_routing_env() {
  local socket="$1" name line named="" pass tried left
  local refusal="start-cli: refusing to launch: the tmux server on $socket was started for a pool worker, and"
  command -v tmux >/dev/null 2>&1 || return 0
  for name in SUTANDO_INSTANCE_ID SUTANDO_WORKER_ID; do
    line="$(tmux -S "$socket" show-environment -g "$name" 2>/dev/null || true)"
    case "$line" in "$name="?*) named=1 ;; esac
  done
  [ -n "$named" ] || return 0
  # The ids go last: while anything else is left, they are how the next launch still sees the worker.
  for pass in routing ids; do
    tried="" left=""
    for name in "${SUTANDO_WORKER_ROUTING_VARS[@]}"; do
      case "$pass:$name" in
        routing:SUTANDO_INSTANCE_ID|routing:SUTANDO_WORKER_ID) continue ;;
        routing:*|ids:SUTANDO_INSTANCE_ID|ids:SUTANDO_WORKER_ID) ;;
        *) continue ;;
      esac
      tmux -S "$socket" set-environment -g -u "$name" 2>/dev/null || true
      tried="$tried $name"
    done
    if ! line="$(tmux -S "$socket" show-environment -g 2>/dev/null)"; then
      echo "$refusal its environment could not be read back to check that worker's routing variables are gone. The core would answer that worker's tasks. Running workers are left alone." >&2
      return 1
    fi
    for name in $tried; do
      case $'\n'"$line" in *$'\n'"$name="*) left="$left $name" ;; esac
    done
    if [ -n "$left" ]; then
      echo "$refusal these routing variables of that worker could not be cleared:$left. The core would answer that worker's tasks. Running workers are left alone." >&2
      return 1
    fi
  done
  echo "start-cli: the tmux server on $socket was started for a pool worker; cleared that worker's routing variables from its environment so the core does not start as it." >&2
  return 0
}
