#!/usr/bin/env bash
set -euo pipefail

case "$0" in
  */*) self_dir="${0%/*}" ;;
  *) self_dir="." ;;
esac
REPO="$(cd "$self_dir/../../.." && pwd)"
cd "$REPO"

# A worker on its own folders (SUTANDO_INBOX_KIND set empty) reads a plain inbox, with no resolver.
RESOLVER_REQUIRED=SUTANDO_INBOX_RESOLVER
[ "${SUTANDO_INBOX_KIND-unset}" = "" ] && RESOLVER_REQUIRED=
for required in SUTANDO_INSTANCE_ID SUTANDO_TMUX_SESSION SUTANDO_TASKS_DIR \
                SUTANDO_WORKSPACE_DIR SUTANDO_RESULTS_DIR $RESOLVER_REQUIRED \
                SUTANDO_POOL_DELIVERY_SCRIPT; do
  if [ -z "${!required:-}" ]; then
    echo "launch-codex-worker-session: $required is required" >&2
    exit 2
  fi
done
SOCKET="${SUTANDO_TMUX_SOCKET:-/tmp/sutando-tmux.sock}"
SESSION="$SUTANDO_TMUX_SESSION"

# shellcheck source=../../../src/agent/launch-path.sh
. "$REPO/src/agent/launch-path.sh"
sutando_append_launch_path "$REPO" "$REPO/../bin" "$(sutando_bundled_node_dir "$REPO")" "$HOME/.npm-global/bin"

# shellcheck source=../../../scripts/python-binary.sh
. "$REPO/scripts/python-binary.sh"
WORKER_PY="$(require_python "$REPO" "launch Codex worker")" || exit 1
export SUTANDO_PY="$WORKER_PY"
# src/codex_home.py alone resolves, checks and creates the Codex home.
# shellcheck source=../../../src/agent/codex/codex-home.sh
. "$REPO/src/agent/codex/codex-home.sh"
sutando_codex_home_prepare "$REPO" "$WORKER_PY" || true
CODEX_HOME_DIR="$SUTANDO_CODEX_HOME"

WORKING_DIR="${SUTANDO_CODEX_WORKING_DIR:-$REPO}"
WORKING_DIR="${WORKING_DIR/#\~/$HOME}"
mkdir -p "$WORKING_DIR"
WORKING_DIR="$(cd "$WORKING_DIR" && pwd -P)"

# Explicit empties override stale variables held by the tmux server.
ENV_ARGS=(-e SUTANDO_CORE_SESSION= -e SUTANDO_CORE_RUNTIME=codex
          -e SUTANDO_TASK_EVENT_HANDLER= -e SUTANDO_WORKER_RUNTIME=codex
          -e "SUTANDO_TMUX_SOCKET=$SOCKET" -e "SUTANDO_TMUX_SESSION=$SESSION"
          -e "PATH=$PATH" -e "SUTANDO_PY=$WORKER_PY"
          -e SUTANDO_CORE_ID= -e SUTANDO_CORE_POOL_SIZE= -e SUTANDO_WORKER_SEAT=)
for forwarded in SUTANDO_INSTANCE_ID SUTANDO_WORKER_ID SUTANDO_TASKS_DIR SUTANDO_WORKSPACE_DIR \
                 SUTANDO_RESULTS_DIR SUTANDO_INBOX_KIND SUTANDO_INBOX_RESOLVER \
                 SUTANDO_INBOX_RESOLVER_TIMEOUT SUTANDO_POOL_DELIVERY_SCRIPT \
                 SUTANDO_DEFAULT_WORKSPACE; do
  [ -n "${!forwarded:-}" ] && ENV_ARGS+=(-e "$forwarded=${!forwarded}")
done
[ -z "$RESOLVER_REQUIRED" ] && ENV_ARGS+=(-e SUTANDO_INBOX_KIND= -e SUTANDO_INBOX_RESOLVER=)
[ -n "${CODEX_HOME:-}" ] && ENV_ARGS+=(-e "CODEX_HOME=$CODEX_HOME")
if [ -n "$SUTANDO_CODEX_HOME_ENV" ]; then
  ENV_ARGS+=(-e "$SUTANDO_CODEX_HOME_ENV=$SUTANDO_CODEX_HOME_VALUE")
fi
if [ "${SUTANDO_SELF_DEVELOPMENT_ENABLED+x}" = x ]; then
  ENV_ARGS+=(-e "SUTANDO_SELF_DEVELOPMENT_ENABLED=$SUTANDO_SELF_DEVELOPMENT_ENABLED")
fi
if [ "${SUTANDO_CODEX_AUTO_RESET_ENABLED+x}" = x ]; then
  ENV_ARGS+=(-e "SUTANDO_CODEX_AUTO_RESET_ENABLED=$SUTANDO_CODEX_AUTO_RESET_ENABLED")
fi

# The seat's s-space MCP proxy asks this resolver whose agent to mint as; the token stays in the vault.
. "$REPO/skills/worker-pool/scripts/worker-mcp-credential.sh"
MCP_WORKER_CREDENTIAL="$(worker_mcp_credential "$REPO" "$WORKER_PY" "${SUTANDO_WORKER_ID:-$SUTANDO_INSTANCE_ID}" "$SUTANDO_WORKSPACE_DIR")"
ENV_ARGS+=(-e "AG2_MCP_WORKER_CREDENTIAL=$MCP_WORKER_CREDENTIAL")
ENV_ARGS+=(-e "SUTANDO_WORKER_ACT_AS_CORE=$(worker_act_as_core "$REPO" "$WORKER_PY")")

if [ "${1:-}" = "--print-env" ]; then
  printf '%s\n' "${ENV_ARGS[@]}"
  exit 0
fi
if [ "${1:-}" = "--restart" ] || [ "${1:-}" = "--force-restart" ]; then
  echo "launch-codex-worker-session: the pool owns worker recovery" >&2
  exit 2
fi
for dependency in codex tmux fswatch; do
  if ! command -v "$dependency" >/dev/null 2>&1; then
    echo "launch-codex-worker-session: $dependency is not installed" >&2
    exit 127
  fi
done
if ! codex login status >/dev/null 2>&1; then
  # The home codex itself read, which may differ from a signed-in ~/.codex.
  checked_home="${CODEX_HOME:-$HOME/.codex}"
  echo "launch-codex-worker-session: Codex is not authenticated in $checked_home (Sutando's Codex home). Sign in with: CODEX_HOME=\"$checked_home\" codex login" >&2
  exit 1
fi
if tmux -S "$SOCKET" has-session -t "=$SESSION" 2>/dev/null; then
  echo "launch-codex-worker-session: $SESSION already exists" >&2
  exit 75
fi

BOOT_PROMPT="You are Sutando worker $SUTANDO_INSTANCE_ID. The pool delivers tasks to your inbox. Do not run core startup, register schedules, start a watcher, or write core status. Handle only a delivered task prompt, read its named payload, and write the answer to its named result file. Reply Worker ready, then wait."
CODEX_ARGS=(-C "$WORKING_DIR" --add-dir "$HOME" --sandbox danger-full-access
            --ask-for-approval never --search --no-alt-screen
            # Headless like the core: an interactive startup update menu would block it.
            -c check_for_update_on_startup=false)
# Headless: Codex's trust prompt would hold the seat, and answering it trusts the whole enclosing repo.
# Record the worker's own folder only; a `-c projects...` override does not answer the prompt.
# With no Sutando Codex home the file would be the user's own ~/.codex config: leave that to them.
if [ -z "${CODEX_HOME:-}" ] || [ -z "$CODEX_HOME_DIR" ]; then
  echo "launch-codex-worker-session: no Sutando Codex home; not recording trust in the user's own Codex config, so $SESSION may wait on Codex's trust prompt" >&2
elif ! trust_out="$("$WORKER_PY" "$REPO/src/codex_project_trust.py" --folder-only "$CODEX_HOME_DIR" "$WORKING_DIR" 2>&1)"; then
  echo "launch-codex-worker-session: could not record trust for $WORKING_DIR ($trust_out); $SESSION may wait on Codex's trust prompt" >&2
fi
# Codex passes a stdio MCP server only the variables its entry names: the seat's s-space entry names both.
claude_dir="$(bash "$REPO/scripts/sutando-config.sh" claude-sutando-config-dir 2>/dev/null || true)"
if mcp_out="$("$WORKER_PY" "$REPO/skills/worker-pool/scripts/codex_worker_mcp.py" \
    --codex-home "${CODEX_HOME:-$HOME/.codex}" --claude-config-dir "$claude_dir")"; then
  [ -n "$mcp_out" ] || echo "launch-codex-worker-session: no s-space MCP server is registered; $SESSION has no s-space tools" >&2
  case "$mcp_out" in *".enabled=false"*) echo "launch-codex-worker-session: the s-space MCP server registered is not one the worker can be passed to; it is off for $SESSION" >&2 ;; esac
  while IFS= read -r arg; do if [ -n "$arg" ]; then CODEX_ARGS+=("$arg"); fi; done <<< "$mcp_out"
else
  # Fail closed: the home's own entry passes neither name through, so its proxy would act as the core.
  echo "launch-codex-worker-session: could not compose the seat's s-space MCP server; not starting $SESSION rather than let its tools act as the core's agent" >&2
  exit 1
fi
# >>> codex-app-server-seat
# Unset for this launch, the core's persisted choice decides, through the same resolver
# (scripts/sutando-config.sh codex-app-server): on by default, off when set off. When it cannot be
# read, or the seat's files are missing, the worker is a TUI, as before.
# CODEX_SEAT_ON is this launch's resolved mode, never exported; a spawning seat passes no mode, so
# a choice saved while it runs decides. SUTANDO_CODEX_APP_SERVER stays the caller's override only.
unset CODEX_SEAT_ON
CODEX_SEAT_ON=""
case "${SUTANDO_CODEX_APP_SERVER:-}" in
  1) CODEX_SEAT_ON=1 ;;
  "")
    if [ -f "$REPO/src/agent/codex/app-server/seat-launch.sh" ] \
       && [ "$(bash "$REPO/scripts/sutando-config.sh" codex-app-server 2>/dev/null)" = 1 ]; then
      CODEX_SEAT_ON=1
    fi ;;
esac
# CODEX_SEAT_ON=1: the worker is a seat on `codex app-server` in the same session name,
# with no observer and no notifier session; it takes its deliveries itself. Unset: as before.
if [ "$CODEX_SEAT_ON" = 1 ]; then
  . "$REPO/src/agent/codex/app-server/seat-launch.sh"
  seat_translate_args "${CODEX_ARGS[@]}"
  seat_state="$(seat_state_dir "$SUTANDO_WORKSPACE_DIR" "$SESSION")"
  seat_declare=(--out "$seat_state/host.json" --inbox "$SUTANDO_TASKS_DIR" --results "$SUTANDO_RESULTS_DIR"
                --state "$seat_state" --cwd "$WORKING_DIR")
  # A resolver means the inbox holds delivery sentinels that name payloads in the task store.
  [ -n "${SUTANDO_INBOX_RESOLVER:-}" ] && seat_declare+=(--payloads "$SUTANDO_WORKSPACE_DIR/tasks")
  if ! "$WORKER_PY" "$SEAT_PY" declare "${seat_declare[@]}" --stage-command "$WORKER_PY" \
      "$SUTANDO_POOL_DELIVERY_SCRIPT" --workspace "$SUTANDO_WORKSPACE_DIR" --recipient "$SUTANDO_INSTANCE_ID" mark-done; then
    echo "launch-codex-worker-session: could not write the seat's host declaration; not starting $SESSION" >&2
    exit 1
  fi
  if ! tmux -S "$SOCKET" new-session -d -s "$SESSION" "${ENV_ARGS[@]}" -e SUTANDO_CODEX_SEAT=1 \
    -e SUTANDO_STANDBY_MODE=type -e "SUTANDO_STOP_INTERRUPT=${SUTANDO_STOP_INTERRUPT:-}" \
    -e "SUTANDO_WATCHER_BEAT=$REPO/skills/worker-pool/scripts/pool_beat.py" \
    "$SEAT_CLI" --host "$seat_state/host.json" --workspace "$SUTANDO_WORKSPACE_DIR" --seat "$SESSION" \
    --worker "$SUTANDO_INSTANCE_ID" --codex "$(command -v codex)" --instructions "$BOOT_PROMPT" \
    --log "$SUTANDO_WORKSPACE_DIR/logs/codex-seat-$SESSION.log" "${SEAT_ARGS[@]}"; then
    echo "launch-codex-worker-session: another launch holds $SESSION" >&2
    exit 75
  fi
  # The run this declaration belongs to (pool_sessions.is_seat), stamped once this launch won the name.
  rm -f "$seat_state/incarnation"
  if [ -n "${SUTANDO_WORKER_INCARNATION_ID:-}" ]; then
    printf '%s\n' "$SUTANDO_WORKER_INCARNATION_ID" > "$seat_state/incarnation.tmp" &&
      mv -f "$seat_state/incarnation.tmp" "$seat_state/incarnation"
  fi
  for i in 1 2 3 4 5 6 7 8 9 10; do
    tmux -S "$SOCKET" has-session -t "=$SESSION" 2>/dev/null && break
    sleep 0.5
  done
  if ! tmux -S "$SOCKET" has-session -t "=$SESSION" 2>/dev/null; then
    echo "launch-codex-worker-session: $SESSION exited during startup" >&2
    exit 1
  fi
  if [ "$(uname -s)" = "Darwin" ]; then
    reset_timer="$REPO/skills/proactive-loop/scripts/codex-auto-reset-timer.py"
    if [ -f "$reset_timer" ] && [ -n "$CODEX_HOME_DIR" ] && ! "$WORKER_PY" "$reset_timer" ensure \
        --workspace "$SUTANDO_WORKSPACE_DIR" --codex-home "$CODEX_HOME_DIR" >/dev/null; then
      echo "launch-codex-worker-session: could not reconcile the Codex earned-reset timer" >&2
    fi
  fi
  echo "launch-codex-worker-session: $SESSION is a Codex app-server seat; no observer or notifier session was started" >&2
  exit 0
fi
# <<< codex-app-server-seat
if ! tmux -S "$SOCKET" new-session -d -s "$SESSION" "${ENV_ARGS[@]}" \
    codex "${CODEX_ARGS[@]}" "$BOOT_PROMPT"; then
  echo "launch-codex-worker-session: another launch holds $SESSION" >&2
  exit 75
fi
# >>> codex-app-server-seat
# This TUI launch won the session name: an earlier seat's declaration would keep its pane read-only.
rm -f "$SUTANDO_WORKSPACE_DIR/state/codex-seat/$SESSION/host.json" "$SUTANDO_WORKSPACE_DIR/state/codex-seat/$SESSION/incarnation"
# <<< codex-app-server-seat
for i in 1 2 3 4 5 6 7 8 9 10; do
  tmux -S "$SOCKET" has-session -t "=$SESSION" 2>/dev/null && break
  sleep 0.5
done
if ! tmux -S "$SOCKET" has-session -t "=$SESSION" 2>/dev/null; then
  echo "launch-codex-worker-session: $SESSION exited during startup" >&2
  exit 1
fi

# The worker's observer, as the core's (start-cli.sh ensure_codex_observer): its tool calls become
# phase records for the task it is on, and its runtime record is written for this worker's seat.
# A fresh worker session always gets a fresh observer; it exits by itself once the session is gone.
# Fail-open, every branch: the worker is up before this runs and nothing here can exit the launcher.
if [ "${#SUTANDO_INSTANCE_ID}" != 32 ] || [ -n "${SUTANDO_INSTANCE_ID//[0-9a-f]/}" ]; then
  echo "launch-codex-worker-session: SUTANDO_INSTANCE_ID is not a 32-hex seat; no observer for $SESSION, phases stay lifecycle-only" >&2
elif ! node_bin="$(command -v node 2>/dev/null)"; then
  echo "launch-codex-worker-session: no node; no observer for $SESSION, phases stay lifecycle-only" >&2
else
  tmux -S "$SOCKET" kill-session -t "=${SESSION}-observer" 2>/dev/null || true
  # The shared server hands every session the core's mark; this one is a worker's.
  tmux -S "$SOCKET" new-session -d -s "${SESSION}-observer" -e SUTANDO_CORE_SESSION= \
    "$node_bin" "$REPO/src/agent/codex/cli/codex-observer.mjs" --engine "$REPO" --tmux-socket "$SOCKET" \
    --session "$SESSION" --workspace "$SUTANDO_WORKSPACE_DIR" --seat "$SUTANDO_INSTANCE_ID" 2>/dev/null \
    || echo "launch-codex-worker-session: observer for $SESSION did not start; phases stay lifecycle-only" >&2
fi

if [ "$(uname -s)" = "Darwin" ]; then
  reset_timer="$REPO/skills/proactive-loop/scripts/codex-auto-reset-timer.py"
  if [ -f "$reset_timer" ] && [ -n "$CODEX_HOME_DIR" ] && ! "$WORKER_PY" "$reset_timer" ensure \
      --workspace "$SUTANDO_WORKSPACE_DIR" --codex-home "$CODEX_HOME_DIR" >/dev/null; then
    echo "launch-codex-worker-session: could not reconcile the Codex earned-reset timer" >&2
  fi
fi

# The supervisor owns this worker's standby watcher and task notifier.
unset SUTANDO_TASK_EVENT_HANDLER SUTANDO_CORE_SESSION
export SUTANDO_WORKER_RUNTIME=codex SUTANDO_NOTIFIER_GRACE_PERIOD=0
bash "$REPO/skills/worker-pool/scripts/worker-watcher-supervisor.sh"
