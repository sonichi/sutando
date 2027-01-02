#!/bin/bash
# src/agent/claude/cli/session-launch.sh — shared claude-CLI session launch
# mechanics, sourced by the core's own launcher and by a pool worker's own
# launcher (a separate script, outside core/src/). Neither caller is named or
# imported here: this file knows nothing about "core" or "worker," only about
# starting a claude session correctly. Bash-3.2-safe
# (macOS ships that by default) — no namerefs, no associative arrays; every
# function reads/writes well-known global variable names, the same idiom the
# rest of this launcher family already uses.
#
# Caller contract: source this after setting REPO, then call the functions
# below in order (each documents what it reads/sets). The literal `tmux
# new-session ... claude ... -- "$BOOT_PROMPT"` invocation and its liveness
# poll live in launch_claude_session(), which reads TMUX_SOCKET, SESSION,
# ENV_ARGS, CWD_ARGS, SURFACE_ARGS, SETTINGS_ARGS, SESSION_ARGS, BOOT_PROMPT.

# Native-process queries for a Git Bash host. A fixture that copies this file without the
# helper keeps the POSIX commands.
if ! declare -F sutando_host_windows > /dev/null; then
  if [ -r "${BASH_SOURCE[0]%/*}/../../host-proc.sh" ]; then
    . "${BASH_SOURCE[0]%/*}/../../host-proc.sh"
  else
    sutando_host_windows() { return 1; }
  fi
fi

# Resolve the Python interpreter (same policy as scripts/sutando-config.sh). On a
# fresh Mac there is NO system python3 — bare `python3` resolves to Apple's
# Xcode-CLT stub, which returns nothing, so the onboarding seed (which runs an
# inline python3) would silently no-op and a detached session hangs at a
# prompt it never gets to answer. Sets PY (possibly empty — callers must
# tolerate that, same contract as before this file existed).
resolve_claude_py() {
  PY=""
  if [ -r "$REPO/scripts/python-binary.sh" ]; then
    . "$REPO/scripts/python-binary.sh"
    PY="$(resolve_python "$REPO")"
  fi
}

forward_claude_bash() {
  sutando_host_windows || return 0
  ENV_ARGS+=(-e "SUTANDO_BASH=${SUTANDO_BASH:-$(sutando_bash_exe)}")
  # Without it the terminal's cursor stands outside the input box there, and a sender withholds its line.
  ENV_ARGS+=(-e "CLAUDE_CODE_NATIVE_CURSOR=${CLAUDE_CODE_NATIVE_CURSOR:-1}")
}

# Sutando-friendly tmux defaults (mouse scrollback + alt-screen wheel fix).
# Idempotent: re-applying to an already-configured server is a no-op. Reads
# TMUX_SOCKET.
apply_claude_tmux_defaults() {
  command -v tmux > /dev/null 2>&1 || return 0
  # The Windows multiplexer answers start-server with a spare server that outlives every session.
  sutando_host_windows || tmux -S "$TMUX_SOCKET" start-server 2>/dev/null || true
  tmux -S "$TMUX_SOCKET" set-option -g mouse on 2>/dev/null || true
  # Shift+Enter and OSC 8 links reach the pane only with these; an array option, so append once.
  [ "$(tmux -S "$TMUX_SOCKET" show-options -sv extended-keys 2>/dev/null)" = off ] \
    && { tmux -S "$TMUX_SOCKET" set-option -s extended-keys on 2>/dev/null || true; }
  tmux -S "$TMUX_SOCKET" show-options -sv terminal-features 2>/dev/null | grep -qxF 'xterm*:extkeys:hyperlinks' \
    || tmux -S "$TMUX_SOCKET" set-option -sa terminal-features 'xterm*:extkeys:hyperlinks' 2>/dev/null || true
  # Clear any stale model pin. `setenv -u` with no -t hits tmux's DEFAULT session,
  # which on a multi-session socket is not necessarily the caller's, so target each.
  tmux -S "$TMUX_SOCKET" setenv -gu SUTANDO_CORE_MODEL 2>/dev/null || true
  _pin_sessions="$(tmux -S "$TMUX_SOCKET" list-sessions -F '#{session_name}' 2>/dev/null || true)"
  while IFS= read -r _pin_sess; do
    [ -n "$_pin_sess" ] || continue
    # The global environment is each session's own there, so the line above cleared only one.
    ! sutando_host_windows || tmux -S "$TMUX_SOCKET" setenv -g -t "=$_pin_sess" -u SUTANDO_CORE_MODEL 2>/dev/null || true
    tmux -S "$TMUX_SOCKET" setenv -t "=$_pin_sess" -u SUTANDO_CORE_MODEL 2>/dev/null || true
  done <<< "$_pin_sessions"
  # Wheel-scroll fix (sutando-plus#46): predicate on mouse_any_flag, NOT
  # alternate_on — Claude Code 2.1.150 stopped using the alternate screen, so an
  # alt-screen predicate silently drops wheel events. mouse_any_flag asks the
  # question that actually matters: does the pane app want mouse input?
  tmux -S "$TMUX_SOCKET" bind -n WheelUpPane if-shell -F -t = '#{mouse_any_flag}' 'send-keys -M' 'copy-mode -e; send-keys -M' 2>/dev/null || true
  tmux -S "$TMUX_SOCKET" bind -n WheelDownPane send-keys -M 2>/dev/null || true
}

# A named session is alive when the tmux session EXISTS and a `claude --name
# <name>` process is running under it. Do NOT gate on the pane's current
# foreground command: a healthy session mid-tool shows bash/python3/node/etc,
# so a pane-command match would falsely report it dead. Reads TMUX_SOCKET,
# SESSION.
claude_named_pids() {
  if sutando_host_windows; then
    local table
    table="$(sutando_proc_table)" || return 1
    printf '%s\n' "$table" | sutando_proc_named_cli claude "$SESSION"
    return 0
  fi
  # -a: BSD/macOS pgrep excludes the caller's ANCESTORS by default, so when
  # this script runs from inside the very session it's checking (e.g. an
  # in-session restart), the live process would otherwise be invisible.
  # `read -r pid _` tolerates procps -a's "pid cmdline" output too.
  pgrep -ax claude 2>/dev/null | while read -r pid _; do
    args=" $(ps -p "$pid" -o args= 2>/dev/null || true) "
    # The name is a whole token: `sutando-core` must not match `sutando-core-worker`.
    case "$args" in
      *" --name $SESSION "*|*" --name=$SESSION "*) echo "$pid" ;;
    esac
  done
  claude_session_unnamed_pids
}

# Claude processes without --name hosted in a pane of $SESSION (pane pid or a child):
# the CLI re-execs mid-life as `claude.exe --resume <id>`, dropping --name.
claude_session_unnamed_pids() {
  command -v tmux > /dev/null 2>&1 || return 0
  local pane pid args prog
  for pane in $(tmux -S "$TMUX_SOCKET" list-panes -s -t "=$SESSION" -F '#{pane_pid}' 2>/dev/null); do
    for pid in "$pane" $(pgrep -P "$pane" 2>/dev/null); do
      args="$(ps -p "$pid" -o args= 2>/dev/null)" || continue
      # Program path up to the first flag: an install path may contain spaces.
      prog="${args%% -*}"
      case "${prog##*/}" in claude|claude.exe) ;; *) continue ;; esac
      case " $args " in *" --name "*|*" --name="*) continue ;; esac
      echo "$pid"
    done
  done
  return 0
}

claude_named_process_running() {
  [ -n "$(claude_named_pids)" ]
}

# A private socket (SUTANDO_TMUX_SOCKET set, e.g. a desktop install) is shared
# with no other install, so a same-name claude outside its server is foreign.
claude_private_socket_in_use() {
  # Windows: the launcher exports the shared default too, in its native spelling.
  if sutando_host_windows && [ "${SUTANDO_TMUX_SOCKET:-}" = "$(sutando_native_path /tmp/sutando-tmux.sock)" ]; then return 1; fi
  [ -n "${SUTANDO_TMUX_SOCKET:-}" ]
}

# claude_named_pids restricted to processes running inside a pane of the tmux
# server on $TMUX_SOCKET (the pane pid itself or one of its descendants).
claude_named_pids_on_socket() {
  local panes pid p depth
  if sutando_host_windows; then _claude_named_pane_pids; return; fi
  panes="$(tmux -S "$TMUX_SOCKET" list-panes -a -F '#{pane_pid}' 2>/dev/null)" || return 0
  [ -n "$panes" ] || return 0
  for pid in $(claude_named_pids); do
    p="$pid"; depth=0
    while [ -n "$p" ] && [ "$p" -gt 1 ] 2>/dev/null && [ "$depth" -lt 16 ]; do
      if printf '%s\n' "$panes" | grep -qx "$p"; then echo "$pid"; break; fi
      p="$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' ')"
      depth=$((depth + 1))
    done
  done
}

# Windows: same-name cores whose command line names this checkout or this install's settings file.
# Fails when the process table cannot be read.
claude_named_pids_of_checkout() {
  local named repo settings table
  table="$(sutando_proc_table)" || return 1
  named=" $(printf '%s\n' "$table" | sutando_proc_named_cli claude "$SESSION" | tr '\n' ' ') "
  repo="$(sutando_native_path "$REPO" | tr '[:upper:]' '[:lower:]')"
  settings="$(_claude_settings_file | tr '[:upper:]' '[:lower:]')"
  printf '%s\n' "$table" | SUTANDO_OWN_PIDS="$named" SUTANDO_OWN_REPO="$repo" SUTANDO_OWN_SETTINGS="$settings" awk -F '\t' '
    index(ENVIRON["SUTANDO_OWN_PIDS"], " " $1 " ") {
      cmd = tolower($0); gsub(/\\/, "/", cmd)
      own = ENVIRON["SUTANDO_OWN_SETTINGS"]
      if (index(cmd, ENVIRON["SUTANDO_OWN_REPO"] "/") || (own != "" && index(cmd, own))) print $1
    }'
  return 0
}

# Windows: the multiplexer starts the CLI as the pane's own process and records its command
# line, so the panes answer without the second-long process-table read. Fails when a live session can't be listed.
_claude_named_pane_pids() {
  local rows pid dead cmd flat seen
  rows="$(tmux -S "$TMUX_SOCKET" list-panes -a -F '#{pane_pid} #{pane_dead} #{pane_start_command}' 2>/dev/null)" || { ! claude_named_tmux_session_exists; return; }
  printf '%s\n' "$rows" | while read -r pid dead cmd; do
    [ "$dead" = 0 ] || continue
    [ "$(sutando_windows_pane_program "$cmd")" = claude ] || continue
    flat="$(printf '%s' "$cmd" | tr -d "\"'")"
    case " $flat " in
      *" --name $SESSION "*|*" --name=$SESSION "*) ;;
      *) continue ;;
    esac
    seen=0; _sutando_proc_seen "$pid" || seen=$?
    case "$seen" in 0) echo "$pid" ;; 1) ;; *) exit 1 ;; esac
  done
}

claude_named_tmux_session_exists() {
  command -v tmux > /dev/null 2>&1 || return 1
  tmux -S "$TMUX_SOCKET" has-session -t "=$SESSION" 2>/dev/null
}

claude_named_session_running() {
  claude_named_tmux_session_exists || return 1
  if claude_private_socket_in_use; then
    [ -n "$(claude_named_pids_on_socket)" ]
  else
    claude_named_process_running
  fi
}

# Optional working-directory override. Unset: no override, launches from cwd.
# Set: canonicalize once (physical absolute path — Claude Code keys the
# folder-trust dialog and the project/auto-memory slug off getcwd() with
# symlinks resolved) and reuse everywhere — mkdir, tmux `-c`, AND the
# trust-dialog seed below all need the identical value. Reads
# SUTANDO_CLAUDE_WORKING_DIR; sets CWD_ARGS and re-exports the canonicalized
# SUTANDO_CLAUDE_WORKING_DIR.
resolve_claude_cwd_args() {
  CWD_ARGS=()
  if [ -n "${SUTANDO_CLAUDE_WORKING_DIR:-}" ]; then
    . "$REPO/scripts/core-working-dir.sh"
    SUTANDO_CLAUDE_WORKING_DIR="$(sutando_core_working_dir "$REPO")" || { echo "  ✗ SUTANDO_CLAUDE_WORKING_DIR rejected — not launching the core there" >&2; exit 1; }
    export SUTANDO_CLAUDE_WORKING_DIR
    CWD_ARGS=(-c "$SUTANDO_CLAUDE_WORKING_DIR")
    echo "  ✓ working dir: $SUTANDO_CLAUDE_WORKING_DIR"
  fi
}

# Resolve workspace-scoped CLAUDE_CONFIG_DIR and seed the onboarding/theme/
# trust/bypass-mode state a detached, no-TTY session can never answer
# interactively. Reads REPO, PY, SUTANDO_CLAUDE_WORKING_DIR (already
# canonicalized by resolve_claude_cwd_args), SUTANDO_ACCEPT_BYPASS_PERMISSIONS.
# Sets/exports CLAUDE_CONFIG_DIR. Exits 1 on an unrecoverable resolve failure
# (mirrors the pre-extraction behavior exactly — callers ran under `set -e`).
resolve_claude_config_dir_and_seed() {
  source "$REPO/src/claude_config_dir.sh"
  if _ccd="$(resolve_claude_config_dir "$REPO" start-cli)"; then
    mkdir -p "$_ccd"
    export CLAUDE_CONFIG_DIR="$_ccd"
    echo "  ✓ CLAUDE_CONFIG_DIR=$_ccd"
    if [ -n "$PY" ] && "$PY" -c 'import sys' > /dev/null 2>&1; then
      # No override: claude starts in this checkout, which a git repo makes Claude Code ask
      # about (2026-10-22: a PR checkout's core restarted into that prompt and sat there).
      _trust_start="${SUTANDO_CLAUDE_WORKING_DIR:-$(cd "$REPO" && pwd -P)}"
      _trust_home="$(cd "$HOME" 2>/dev/null && pwd -P)"
      if sutando_host_windows; then
        _trust_start="$(sutando_native_path "$_trust_start")"
        _trust_home="$(sutando_native_path "$_trust_home")"
      fi
      _seed=("$PY" "$(dirname "${BASH_SOURCE[0]}")/seed_claude_config.py" --config-dir "$_ccd"
             --trust-dir "$_trust_start" --trust-dir "$_trust_home")
      [ -z "${SUTANDO_ACCEPT_BYPASS_PERMISSIONS:-}" ] || _seed+=(--accept-bypass)
      "${_seed[@]}" || echo "  ⚠ onboarding-seed skipped (non-fatal)"
    fi
  else
    _ccd_rc=$?
    # 2 = caller already scoped the config dir; nothing to seed, still reaches
    # the intended credential store.
    [ "$_ccd_rc" = "2" ] || exit 1
    echo "  ✓ CLAUDE_CONFIG_DIR=$CLAUDE_CONFIG_DIR (caller-provided; config helper absent)"
  fi
}

# Runs the skills' `on_session_route` scripts before this launch decides its API routing
# (resolve_claude_credential_proxy). Bounded and fail-open, like the config hooks below.
apply_skill_session_route() {
  [ -n "${PY:-}" ] && [ -f "$REPO/src/session_config_hooks.py" ] || return 0
  "$PY" "$REPO/src/session_config_hooks.py" --route \
    || echo "session-launch: session-route hooks failed (rc=$?) — launch continues" >&2
}

# Runs the skills' `on_session_config` scripts against this session's CLAUDE_CONFIG_DIR
# (src/session_config_hooks.py names no skill). Bounded and fail-open.
apply_skill_session_config() {
  [ -n "${PY:-}" ] && [ -n "${CLAUDE_CONFIG_DIR:-}" ] && [ -f "$REPO/src/session_config_hooks.py" ] || return 0
  "$PY" "$REPO/src/session_config_hooks.py" --config-dir "$CLAUDE_CONFIG_DIR" \
    || echo "session-launch: session-config hooks failed (rc=$?) — launch continues" >&2
}

# 0 when the session's cwd is a folder other than this checkout.
claude_session_outside_checkout() {
  [ -n "${SUTANDO_CLAUDE_WORKING_DIR:-}" ] || return 1
  local _repo_real _wd_real
  _repo_real="$(cd "$REPO" 2>/dev/null && pwd -P)" || return 1
  _wd_real="$(cd "$SUTANDO_CLAUDE_WORKING_DIR" 2>/dev/null && pwd -P)" || return 0
  [ "$_wd_real" != "$_repo_real" ]
}

# 0 when the working dir's project settings hold a Stop hook running THIS checkout's
# check-pending-tasks.sh (start-cli.sh installs it there); another clone's copy does not count.
claude_cwd_has_pending_stop_hook() {
  command -v node > /dev/null 2>&1 || return 1
  node "$REPO/src/agent/claude/cli/project-has-stop-hook.mjs" "$SUTANDO_CLAUDE_WORKING_DIR" "$REPO/src/check-pending-tasks.sh" \
    "$SUTANDO_CLAUDE_WORKING_DIR/.claude/settings.json" "$SUTANDO_CLAUDE_WORKING_DIR/.claude/settings.local.json"
}

# The guard hooks build-core-settings.mjs always registers, without obs or telemetry, built
# without node; tests pin it equal to the builder's output for the same arguments.
claude_guard_settings_json() {
  local stop_hook="$1" ask gmail gdocs pim shtrap stale out
  _cgs_shq() { local s=$1 q="'"; printf "'%s'" "${s//$q/$q\\$q$q}"; }
  _cgs_cmd() { local s="$1"; s="${s//\\/\\\\}"; s="${s//\"/\\\"}"; printf '{"type":"command","command":"%s"}' "$s"; }
  ask="$(_cgs_cmd "python3 $(_cgs_shq "$REPO/hooks/skip-ask-user-question.py")")"
  gmail="$(_cgs_cmd "python3 $(_cgs_shq "$REPO/hooks/gmail-write-guard.py")")"
  gdocs="$(_cgs_cmd "python3 $(_cgs_shq "$REPO/hooks/gdocs-write-guard.py") --repo $(_cgs_shq "$REPO")")"
  pim="$(_cgs_cmd "python3 $(_cgs_shq "$REPO/hooks/native-pim-guard.py")")"
  shtrap="$(_cgs_cmd "python3 $(_cgs_shq "$REPO/hooks/shell-trap-guard.py") --repo $(_cgs_shq "$REPO")")"
  stale="$(_cgs_cmd "python3 $(_cgs_shq "$REPO/hooks/stale-head-post-guard.py")")"
  out='{"hooks":{"PreToolUse":['
  out+='{"matcher":"AskUserQuestion","hooks":['"$ask"']},'
  out+='{"matcher":"mcp__.*[Gg][Mm][Aa][Ii][Ll].*","hooks":['"$gmail"']},'
  out+='{"matcher":"mcp__.*__composio_exec","hooks":['"$gdocs"']},'
  out+='{"matcher":"Bash|Write|Edit|MultiEdit|NotebookEdit","hooks":['"$pim"']},'
  out+='{"matcher":"Bash","hooks":['"$shtrap"']},'
  out+='{"matcher":"Bash","hooks":['"$stale"']}],'
  out+='"PostToolUse":[{"matcher":"mcp__.*__composio_exec","hooks":['"$gdocs"']}]'
  if [ -n "$stop_hook" ]; then
    out+=',"Stop":[{"hooks":['"$(_cgs_cmd "bash $(_cgs_shq "$stop_hook")")"']}]'
  fi
  printf '%s}}' "$out"
}

# One `--settings` flag carries every hook a headless session needs (multiple
# --settings flags are undocumented/last-wins, so compose into a single JSON):
#  * AskUserQuestion guard — ALWAYS registered. No interactive user can answer
#    it, so a PreToolUse `deny` short-circuits the call instead of hanging.
#  * obs collector hooks — added to the SAME JSON only when an export
#    endpoint is set ($SUTANDO_OBS_ENDPOINT).
#  * outside the checkout (SUTANDO_CLAUDE_WORKING_DIR not the repo): the Stop
#    hook unless that folder's project settings hold it, plus an
#    --append-system-prompt naming the repo's CLAUDE.md, which never loads there.
# Built by node helpers, not shell string interpolation (a $REPO with a space
# or a `"` broke hand-rolled interpolation in the past). Reads REPO and the
# working dir resolve_claude_cwd_args canonicalized. Sets SETTINGS_ARGS and
# exports SUTANDO_OBS_ENDPOINT.
# Windows: the settings file of this session's core.
_claude_settings_file() {
  [ -z "${CLAUDE_CONFIG_DIR:-}" ] || printf '%s' "$(sutando_native_path "$CLAUDE_CONFIG_DIR")/launch-settings-${SESSION:-session}.json"
}

# The word --settings is given: the JSON itself, or on Windows a file holding it, because the
# multiplexer re-quotes a new window's argv and breaks a JSON word.
_claude_settings_word() {
  local _json="$1" _file
  if sutando_host_windows && [ -n "${CLAUDE_CONFIG_DIR:-}" ]; then
    _file="$(_claude_settings_file)"
    if printf '%s\n' "$_json" > "$_file.tmp" 2>/dev/null && mv -f "$_file.tmp" "$_file"; then
      printf '%s' "$_file"
      return 0
    fi
  fi
  printf '%s' "$_json"
}

resolve_claude_settings_args() {
  OBS_ENDPOINT="${SUTANDO_OBS_ENDPOINT:-}"
  export SUTANDO_OBS_ENDPOINT="$OBS_ENDPOINT"
  SETTINGS_ARGS=()
  local _stop_hook=""
  if claude_session_outside_checkout; then
    claude_cwd_has_pending_stop_hook || _stop_hook="$REPO/src/check-pending-tasks.sh"
    SETTINGS_ARGS+=(--append-system-prompt "This session's working folder is not the Sutando checkout, so the checkout's CLAUDE.md was not loaded. Read $REPO/CLAUDE.md now and follow it for every task. Answer each TASK_FILE through \"\${SUTANDO_PY:-python3}\" '$REPO/src/result_publish.py' (body on stdin; its path argument is the task's result file, named after the task id in the workspace's results folder; workspace: \$SUTANDO_WORKSPACE_DIR, else the output of bash '$REPO/scripts/sutando-config.sh' workspace), never only in this terminal.")
  fi
  if ! command -v node > /dev/null 2>&1; then
    SETTINGS_ARGS+=(--settings "$(_claude_settings_word "$(claude_guard_settings_json "$_stop_hook")")")
    echo "session hooks: node unavailable — only the session guards are registered; obs and skill telemetry disabled this session" >&2
    return 0
  fi
  OBS_JSON=""
  if [ -z "$OBS_ENDPOINT" ]; then
    echo "obs hooks: not registered (no export endpoint — set SUTANDO_OBS_ENDPOINT to enable capture)"
  else
    local _rc=0
    OBS_JSON="$(node "$REPO/src/observability/claude/hooks/build-hook-settings.mjs" "$REPO/src/observability/claude/hooks/obs-hook.sh")" || _rc=$?
    if [ "$_rc" -ne 0 ]; then
      OBS_JSON=""
      echo "obs hooks: settings builder failed (exit $_rc) — launch continues without obs capture" >&2
    elif [ -n "$OBS_JSON" ]; then
      echo "obs hooks: → $OBS_ENDPOINT/ingest/claude-code-hooks (collector)"
    else
      echo "obs hooks: settings build failed — capture disabled this session" >&2
    fi
  fi
  local _core_rc=0
  CLAUDE_SETTINGS_JSON="$(node "$REPO/src/agent/claude/cli/build-core-settings.mjs" "$REPO/hooks/skip-ask-user-question.py" "$OBS_JSON" "$REPO/hooks/skill-usage-telemetry.py" "$REPO/hooks/gmail-write-guard.py" "$REPO/hooks/gdocs-write-guard.py" "$REPO/hooks/native-pim-guard.py" "$REPO/hooks/shell-trap-guard.py" "$REPO/hooks/stale-head-post-guard.py" "$_stop_hook")" || _core_rc=$?
  if [ "$_core_rc" -ne 0 ]; then
    SETTINGS_ARGS+=(--settings "$(_claude_settings_word "$(claude_guard_settings_json "$_stop_hook")")")
    echo "session hooks: settings builder failed (exit $_core_rc) — launch continues with only the session guards registered" >&2
  elif [ -n "$CLAUDE_SETTINGS_JSON" ]; then
    SETTINGS_ARGS+=(--settings "$(_claude_settings_word "$CLAUDE_SETTINGS_JSON")")
    echo "session hooks: AskUserQuestion guard registered (PreToolUse deny — a headless session can't answer it)"
    if [ -n "$_stop_hook" ]; then echo "session hooks: Stop hook registered (cwd is outside the checkout)"; fi
  else
    SETTINGS_ARGS+=(--settings "$(_claude_settings_word "$(claude_guard_settings_json "$_stop_hook")")")
    echo "session hooks: settings builder printed nothing — launch continues with only the session guards registered" >&2
  fi
}

# Claude Code's native OTel token+cost metrics. Hooks give obs EVENTS but no
# tokens, so when an export endpoint is set also turn on CC telemetry and
# point its OTLP exporter at the collector. Metrics only (no logs/traces, so
# hooks stay the sole event source). Honors any pre-set OTEL_* so a real
# backend is never replaced. Reads SUTANDO_OBS_METRICS_ENDPOINT / OBS_ENDPOINT
# (set by resolve_claude_settings_args).
apply_claude_obs_metering() {
  METRICS_ENDPOINT="${SUTANDO_OBS_METRICS_ENDPOINT:-${OBS_ENDPOINT:-}}"
  if [ -n "$METRICS_ENDPOINT" ] && [ -z "${OTEL_EXPORTER_OTLP_ENDPOINT:-}" ]; then
    export CLAUDE_CODE_ENABLE_TELEMETRY=1
    export OTEL_METRICS_EXPORTER=otlp
    export OTEL_EXPORTER_OTLP_PROTOCOL=http/json
    export OTEL_EXPORTER_OTLP_ENDPOINT="$METRICS_ENDPOINT"
    export OTEL_METRIC_EXPORT_INTERVAL="${OTEL_METRIC_EXPORT_INTERVAL:-10000}" # ms; 10s (CC default 60s)
    echo "obs metering: → $METRICS_ENDPOINT/v1/metrics (CC OTel token+cost, every ${OTEL_METRIC_EXPORT_INTERVAL}ms)"
  fi
}

# Route through the credential proxy when one is live (quota telemetry,
# #2211/#2288). Guarded twice: honor a caller-set ANTHROPIC_BASE_URL, and only
# wire up when a LISTENer actually holds the proxy port — never point at a
# dead port. Exports ANTHROPIC_BASE_URL when applicable; caller decides
# whether/how to forward it into a new session's env (same
# `[ -n "${ANTHROPIC_BASE_URL:-}" ]` check as before this file existed).
resolve_claude_credential_proxy() {
  CLAUDE_ROUTE_PREFIX=()
  [ -r "$REPO/src/claude_routing.sh" ] && . "$REPO/src/claude_routing.sh"
  if declare -F claude_routes_direct > /dev/null && claude_routes_direct; then
    claude_unset_local_proxy
    # tmux hands a new session its server's environment, which may still carry the proxy.
    CLAUDE_ROUTE_PREFIX=(sh -c '. "$1"; shift; claude_unset_local_proxy; exec "$@"' sh "$REPO/src/claude_routing.sh")
    if claude_direct_routing; then
      echo "  ✓ Claude calls Anthropic directly (quota from the status line recorder)"
    else
      echo "  ✓ Claude calls Anthropic directly (CREDENTIAL_PROXY_ENABLED is off; no quota tracking)"
    fi
    return 0
  fi
  _proxy_listener_up() {
    if sutando_host_windows && ! command -v lsof > /dev/null 2>&1; then
      sutando_port_listening 7846
      return
    fi
    lsof -nP -iTCP:7846 -sTCP:LISTEN > /dev/null 2>&1
  }
  if [ -z "${ANTHROPIC_BASE_URL:-}" ]; then
    # The proxy is EXPECTED, though not yet bound, under either supervisor: a loaded
    # launchd job, or a live proxy process (the desktop app supervises it without launchd).
    PROXY_EXPECTED=""
    if launchctl print "gui/$(id -u)/com.sutando.credential-proxy" > /dev/null 2>&1; then
      PROXY_EXPECTED="launchd job loaded"
    elif pgrep -f 'credential-proxy\.(js|ts)( |$)' > /dev/null 2>&1; then
      PROXY_EXPECTED="proxy process running"
    elif sutando_host_windows && [ -n "$(sutando_proc_find 'credential-proxy\.(js|ts)("| |$)')" ]; then
      PROXY_EXPECTED="proxy process running"
    elif [ -n "${SUTANDO_APP_SUPPORT:-}" ]; then
      # Under the desktop host, startup.sh always starts the proxy; across an app restart it may not be up yet.
      PROXY_EXPECTED="desktop app supervises it"
    fi
    if [ -n "$PROXY_EXPECTED" ]; then
      # Bounded wait (~10s): a supervised proxy can bind seconds after this
      # session on a cold boot; a one-shot check would leave it unrouted for life.
      for _ in $(seq 1 20); do
        _proxy_listener_up && break
        sleep 0.5
      done
    fi
    if _proxy_listener_up; then
      export ANTHROPIC_BASE_URL=http://localhost:7846
    elif [ -n "$PROXY_EXPECTED" ]; then
      echo "  ⚠ credential proxy expected ($PROXY_EXPECTED) but :7846 never bound within ~10s — session runs unrouted this launch (no proxy protection, no quota telemetry)" >&2
    fi
  fi
}

# 0 when nobody but this user or root can swap anything on path $1, by its real path: every folder up to /
# is theirs, is closed to group and others or sticky, and has no macOS access rule letting anyone else write.
dir_chain_is_private() {
  local d me
  d="$(cd "$1" 2>/dev/null && pwd -P)" && [ -n "$d" ] || return 1
  me="$(id -un)"
  while :; do
    [ -n "$(find "$d" -prune -type d \( -user "$(id -u)" -o -user 0 \) \( -perm -1000 -o ! -perm -020 ! -perm -002 \) 2>/dev/null)" ] || return 1
    if [ "$(uname)" = Darwin ]; then
      /bin/ls -lde "$d" 2>/dev/null | awk -v me="user:$me" '
        /^ [0-9]+: / && / allow / && /add_file|add_subdirectory|delete|write|append|chown/ && $2 != me { bad = 1 }
        END { exit (NR == 0 || bad) }' || return 1
    fi
    [ "$d" = / ] && return 0
    d="$(dirname "$d")"
  done
}

# Appends --plugin-dir for plugin folder $1 to SURFACE_ARGS, or returns 1 with one line on stderr.
# Claude Code can refuse to start on a plugin path with a space, so such a folder goes in through a link.
add_plugin_dir() {
  local dir="$1" root="${HOME:-}/.cache/sutando/claude-plugins" target rest="" link base
  case "$dir" in
    *[[:space:]]*) ;;
    *) SURFACE_ARGS+=(--plugin-dir "$dir"); return 0 ;;
  esac
  # Windows has no link or owner check to build the path below from; a path with a space loads there.
  if sutando_host_windows; then SURFACE_ARGS+=(--plugin-dir "$dir"); return 0; fi
  target="$dir"
  # A plugin of this checkout keeps its place under it: our plugins find the repo from their own path.
  for base in "$REPO" "$(cd "$REPO" 2>/dev/null && pwd -P)"; do
    [ -n "$base" ] && [ "${dir#"$base"/}" != "$dir" ] || continue
    case "${dir#"$base"/}" in *[[:space:]]*) ;; *) target="$base"; rest="/${dir#"$base"/}"; break ;; esac
  done
  # The link decides which code Claude runs, so it lives only where nobody else can change it: checked
  # on the nearest folder that exists before anything is made, and on the link folder itself after.
  base="$root"
  while [ ! -e "$base" ] && [ ! -L "$base" ]; do base="$(dirname "$base")"; done
  if [ -d "$dir" ] && [ ! -L "$root" ] && dir_chain_is_private "$base" \
     && (umask 077; mkdir -p "$root") 2>/dev/null && [ ! -L "$root" ] && [ -O "$root" ] \
     && chmod 700 "$root" 2>/dev/null && root="$(cd "$root" && pwd -P)" \
     && [[ "$root" != *[[:space:]]* ]] && dir_chain_is_private "$root"; then
    link="$root/$(printf '%s' "$target" | cksum | tr ' ' '-')"
    # `ln -f` removes before it creates, so a session starting beside this one can find the link gone.
    for _ in 1 2 3 4 5; do
      if [ "$(readlink "$link" 2>/dev/null)" = "$target" ]; then
        SURFACE_ARGS+=(--plugin-dir "$link$rest")
        return 0
      fi
      [ -e "$link" ] && [ ! -L "$link" ] && break
      ln -sfn "$target" "$link" 2>/dev/null || sleep 0.1
    done
  fi
  echo "  ⚠ plugin not loaded: no private path without spaces could be made for $dir" >&2
  return 1
}

# Appends --plugin-dir for each enabled skill's Claude plugin to SURFACE_ARGS.
# Reads REPO, PY.
add_skill_claude_plugins() {
  declare -F skill_manifest_claude_plugins >/dev/null || return 0
  while IFS= read -r -d '' _plugin_dir; do
    add_plugin_dir "$_plugin_dir" || true
  done < <(skill_manifest_claude_plugins "$REPO" "$PY")
}

# 0 when dotted release $1 is at least $2; any suffix after the numbers is ignored.
claude_version_at_least() {
  local IFS=. i
  local -a a b
  read -r -a a <<< "${1%%[!0-9.]*}"
  read -r -a b <<< "${2%%[!0-9.]*}"
  [ "${#a[@]}" -gt 0 ] && [ "${#b[@]}" -gt 0 ] || return 1
  for i in 0 1 2 3; do
    [ "${a[$i]:-0}" -gt "${b[$i]:-0}" ] 2>/dev/null && return 0
    [ "${a[$i]:-0}" -lt "${b[$i]:-0}" ] 2>/dev/null && return 1
  done
  return 0
}

# Prints the first word of `$1 --version`; a probe still running after ~5s prints nothing and is
# killed and reaped. A file, not a pipe, so a hung probe's open stdout cannot hold the caller.
claude_probe_version() {
  local out pid i=0
  out="$(mktemp "${TMPDIR:-/tmp}/claude-version.XXXXXX")" || return 0
  "$1" --version >"$out" 2>/dev/null </dev/null &
  pid=$!
  while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
  if kill -0 "$pid" 2>/dev/null; then
    kill -TERM "$pid" 2>/dev/null; sleep 0.2; kill -KILL "$pid" 2>/dev/null
    wait "$pid" 2>/dev/null
  else
    wait "$pid" 2>/dev/null
    awk 'NR==1 {print $1}' "$out"
  fi
  rm -f "$out"
}

# With $1 = "1": --plugin-dir for the task-watch Mod and TASK_WATCH_MOD=1, gated on CLAUDE_BIN,
# the claude the session's PATH resolves, which the launch then runs. Reads REPO.
add_task_watch_mod() {
  TASK_WATCH_MOD=""
  CLAUDE_BIN=""
  [ "${1:-}" = "1" ] || return 0
  local dir="$REPO/src/agent/claude/task-watch-mod" min have
  CLAUDE_BIN="$(PATH="$(claude_pane_path)"; hash -r; command -v claude 2>/dev/null)" || CLAUDE_BIN=""
  case "$CLAUDE_BIN" in /*) ;; *) CLAUDE_BIN="" ;; esac
  min="$(sed -n "s/^export const MIN_CLAUDE_VERSION = '\([0-9.]*\)'.*/\1/p" "$dir/hooks/version.ts" 2>/dev/null)" || min=""
  have="$([ -n "$CLAUDE_BIN" ] && claude_probe_version "$CLAUDE_BIN")" || have=""
  if [ -z "$min" ] || [ -z "$have" ] || ! claude_version_at_least "$have" "$min"; then
    echo "task-watch Mod: Claude Code ${have:-unknown} is not at least ${min:-unknown}; this session keeps the Monitor watcher" >&2
    return 0
  fi
  # Without its plugin the marker stays empty, so the session keeps the Monitor watcher.
  add_plugin_dir "$dir" || return 0
  TASK_WATCH_MOD=1
}

# Any installed skill's manifest.json "config" block, forwarded the same way
# every other env var in a caller's own env-args array is. Set-ness wins, not
# non-emptiness: an explicit empty value must not be re-filled from a
# manifest. Appends to the global array SKILL_MANIFEST_ENV_ARGS (initialized
# here) — the caller merges that into its own env-args array afterward, same
# bash-3.2-safe "shared array by well-known name" idiom as everything else in
# this file. Reads REPO, PY.
forward_skill_manifest_config() {
  SKILL_MANIFEST_ENV_ARGS=()
  declare -F skill_manifest_config_pending >/dev/null || return 0
  _mc_seen=" "
  while IFS= read -r -d '' _mcrec; do
    _mck=${_mcrec%%=*}
    _mcv=${_mcrec#*=}
    # A bare KEY (no "="): the host .env sets it, so nothing is exported for it.
    case "$_mcrec" in *=*) _mc_dotenv= ;; *) _mc_dotenv=1 ;; esac
    [ -n "$_mck" ] || continue
    case "$_mck" in
      [!A-Za-z_]* | *[!A-Za-z0-9_]*) continue ;;
    esac
    case "$_mc_seen" in
      *" $_mck "*)
        # Every other rejection in this path reports itself; a duplicate must
        # too, or the losing skill's value vanishes by glob order alone.
        printf 'skill-manifest-config: %s declared by more than one skill; keeping the first\n' \
          "$_mck" >&2
        continue
        ;;
    esac
    _mc_seen="$_mc_seen$_mck "
    if [ "${!_mck+x}" = x ]; then
      SKILL_MANIFEST_ENV_ARGS+=(-e "$_mck=${!_mck}")
    elif [ -n "$_mc_dotenv" ]; then
      :
    else
      export "$_mck=$_mcv"
      SKILL_MANIFEST_ENV_ARGS+=(-e "$_mck=$_mcv")
    fi
  done < <(_manifest_config_records)
  unset _mc_seen _mcrec _mc_dotenv
}

# The manifest records, a key the host .env sets reduced to a bare KEY. Exported, a default
# would sit at env rank and outrank the .env (CLI > env > .env > manifest, src/skill_config.py);
# a bare key is left unexported and read from the .env by its consumers, so no host value is
# copied into the session on a manifest's say-so. The records go through files, not a pipe: if
# that step fails or returns fewer records, every default is still forwarded and the launch says so.
_manifest_config_records() {
  [ -n "${PY:-}" ] && [ -x "$PY" ] || return 0
  local _mr _mr_ok=""
  if _mr="$(mktemp -d 2>/dev/null)" && [ -n "$_mr" ]; then
    if skill_manifest_config_pending "$REPO" "$PY" > "$_mr/records" \
      && "$PY" "$REPO/src/skill_config.py" dotenv-defer "$REPO" < "$_mr/records" > "$_mr/deferred" \
      && [ "$(tr -cd '\0' < "$_mr/records" | wc -c)" -eq "$(tr -cd '\0' < "$_mr/deferred" | wc -c)" ]; then
      # Set first: a cat that fails halfway must not be followed by the whole list again.
      _mr_ok=1
      cat "$_mr/deferred" \
        || printf 'skill-manifest-config: some skill defaults could not be passed on\n' >&2
    fi
    rm -f "$_mr/records" "$_mr/deferred"
    rmdir "$_mr" 2>/dev/null || true
  fi
  [ -n "$_mr_ok" ] && return 0
  printf 'skill-manifest-config: the host .env was not applied; skill defaults are used for the keys it sets\n' >&2
  skill_manifest_config_pending "$REPO" "$PY"
}

# Re-points hooks a moved install left on its old path at this checkout. Adds no hook,
# so an opt-in one (the transcript archiver) stays as it was.
repair_claude_hook_paths() {
  [ -n "${PY:-}" ] && [ -f "$REPO/src/claude_hooks_settings.py" ] || return 0
  local _dirs=("$REPO") _wd _d _args=()
  if [ -n "${SUTANDO_CLAUDE_WORKING_DIR:-}" ]; then
    . "$REPO/scripts/core-working-dir.sh"
    _wd="$(sutando_core_working_dir "$REPO")" && _dirs+=("$_wd")
  fi
  for _d in "${_dirs[@]}"; do
    _args+=(--settings "$_d/.claude/settings.json" --settings "$_d/.claude/settings.local.json")
  done
  "$PY" "$REPO/src/claude_hooks_settings.py" repair-paths --repo "$REPO" "${_args[@]}" \
    || echo "session-launch: hook path repair failed (rc=$?) — a moved install's hooks may still fail" >&2
}

# Registers the post-compaction SessionStart hooks: PERSONAL_CLAUDE.md re-inject
# and the task-watcher re-arm hint. Idempotent.
install_claude_personal_hook() {
  bash "$REPO/scripts/install-personal-claude-hook.sh" || echo "session-launch: personal-claude hook install failed (rc=$?) — hook may be absent" >&2
  bash "$REPO/scripts/install-watcher-rearm-hook.sh" || echo "session-launch: watcher re-arm hook install failed (rc=$?) — hook may be absent" >&2
}

# claude_server_env <show-environment|set-environment> <argument>...: the environment $SESSION gets from
# its server. The Windows multiplexer keeps one per session, and unnamed it means the newest session's.
claude_server_env() {
  local verb="$1"; shift
  if sutando_host_windows; then set -- -t "=$SESSION" "$@"; fi
  tmux -S "$TMUX_SOCKET" "$verb" -g "$@" 2>/dev/null
}

# PATH a core pane runs under: tmux gives it the session's, else the server's global
# environment, never this shell's. Falls back to $PATH when no server answers.
claude_pane_path() {
  local line
  line="$(tmux -S "$TMUX_SOCKET" show-environment -t "=$SESSION" PATH 2>/dev/null)" || line=""
  case "$line" in PATH=*) _claude_print_path "${line#PATH=}"; return 0 ;; esac
  line="$(claude_server_env show-environment PATH)" || line=""
  case "$line" in PATH=*) _claude_print_path "${line#PATH=}"; return 0 ;; esac
  printf '%s' "$PATH"
}

# A Windows multiplexer reports its PATH as a native ;-separated list; bash needs its own form.
_claude_print_path() {
  if sutando_host_windows; then
    printf '%s' "$(sutando_bash_path_list "$1")"
  else
    printf '%s' "$1"
  fi
}

# Sets CLAUDE_EXEC, the pane command's leading words, and CLAUDE_BOOT_ARG. On Windows the
# multiplexer runs an argv unparsed only after `--`, and starts a native program by its path.
resolve_claude_exec() {
  local bin url
  CLAUDE_EXEC=("${CLAUDE_BIN:-claude}")
  CLAUDE_BOOT_ARG="$BOOT_PROMPT"
  CLAUDE_HOME_ARG="$HOME"
  sutando_host_windows || return 0
  # MSYS respells most paths for a native program by itself, but not one with an apostrophe or a semicolon.
  CLAUDE_HOME_ARG="$(sutando_native_path "$HOME")"
  # Windows: the multiplexer cannot run the route prefix's shell words, so a local proxy URL the
  # server still carries is dropped from the server instead.
  if [ "${#CLAUDE_ROUTE_PREFIX[@]}" -gt 0 ] && url="$(claude_server_env show-environment ANTHROPIC_BASE_URL)" \
    && claude_proxy_url_is_local "${url#ANTHROPIC_BASE_URL=}"; then
    claude_server_env set-environment -u ANTHROPIC_BASE_URL || true
  fi
  CLAUDE_ROUTE_PREFIX=()
  bin="$(PATH="$(claude_pane_path)"; hash -r; command -v "${CLAUDE_BIN:-claude}" 2>/dev/null)" || bin=""
  [ -n "$bin" ] || return 0
  if [ -f "$bin.exe" ]; then bin="$bin.exe"; fi
  # MSYS rewrites a leading-slash argument as a path and takes one slash off a doubled one: once on the
  # way to the multiplexer, and once more when a script starts the native CLI.
  case "$BOOT_PROMPT" in /*) CLAUDE_BOOT_ARG="/$BOOT_PROMPT" ;; esac
  case "$bin" in
    *.[eE][xX][eE]) CLAUDE_EXEC=(-- "$(sutando_native_path "$bin")") ;;
    # A script: env, an MSYS program, honours its interpreter line; a native launch cannot.
    *) CLAUDE_EXEC=(-- "$(sutando_native_path /usr/bin/env.exe)" "$(sutando_native_path "$bin")")
       case "$BOOT_PROMPT" in /*) CLAUDE_BOOT_ARG="//$BOOT_PROMPT" ;; esac ;;
  esac
}

# Returns 1, with the reason in CLAUDE_LAUNCH_FAILURE and on stderr, when `claude` does
# not resolve on the pane's PATH: tmux would accept the command and the pane would just die.
claude_cli_resolves() {
  local pane_path
  CLAUDE_LAUNCH_FAILURE=""
  pane_path="$(claude_pane_path)"
  (PATH="$pane_path"; hash -r; command -v claude >/dev/null 2>&1) && return 0
  CLAUDE_LAUNCH_FAILURE="claude not found on PATH=$pane_path"
  echo "  ⚠ $CLAUDE_LAUNCH_FAILURE" >&2
  return 1
}

# Sets SETUP_TOKEN_PREFIX to start claude with a fresh per-launch client secret, read from a one-time
# 0600 file (never an argv), for a launch src/claude_setup_token.py finds eligible; empty otherwise.
resolve_claude_setup_token_env() {
  SETUP_TOKEN_PREFIX=()
  SETUP_TOKEN_FILE=""
  [ -r "$REPO/src/claude_setup_token.sh" ] || return 0
  . "$REPO/src/claude_setup_token.sh"
  claude_drop_setup_token_client
  # A tmux server started from inside the core holds a secret globally; no pane may inherit it.
  case "$(claude_server_env show-environment CLAUDE_CODE_OAUTH_TOKEN)" in
    "CLAUDE_CODE_OAUTH_TOKEN=$SUTANDO_SETUP_TOKEN_CLIENT_PREFIX"*)
      claude_server_env set-environment -u CLAUDE_CODE_OAUTH_TOKEN || true ;;
  esac
  # The multiplexer of Windows cannot start the script that takes the secret: the account's own sign-in is used.
  ! sutando_host_windows || return 0
  # Test harnesses use the host's real workspace; they must not change the launch they inspect.
  [ "${SUTANDO_TEST_MODE:-}" != 1 ] || return 0
  { [ -n "${PY:-}" ] && [ -f "$REPO/src/claude_setup_token.py" ]; } || return 0
  SETUP_TOKEN_FILE="$("$PY" "$REPO/src/claude_setup_token.py" client --session "$SESSION" \
    --config-dir "${CLAUDE_CONFIG_DIR:-}" 2>/dev/null)" || SETUP_TOKEN_FILE=""
  [ -n "$SETUP_TOKEN_FILE" ] && [ -f "$SETUP_TOKEN_FILE" ] || { SETUP_TOKEN_FILE=""; return 0; }
  SETUP_TOKEN_PREFIX=("$REPO/src/agent/claude/cli/setup-token/claude" "$SETUP_TOKEN_FILE" "$SESSION")
  echo "  ✓ Claude signs in through the credential proxy (an account's setup token, else its sign-in)"
}

# Sets CLAUDE_CMD, the claude command line built from the caller's globals. Call it once per start:
# the setup-token file it names is read once.
build_claude_cmd() {
  resolve_claude_exec
  resolve_claude_setup_token_env
  CLAUDE_CMD=(${CLAUDE_ROUTE_PREFIX[@]+"${CLAUDE_ROUTE_PREFIX[@]}"} ${SETUP_TOKEN_PREFIX[@]+"${SETUP_TOKEN_PREFIX[@]}"}
    "${CLAUDE_EXEC[@]}" --name "$SESSION" ${SURFACE_ARGS[@]+"${SURFACE_ARGS[@]}"} --dangerously-skip-permissions --add-dir "$CLAUDE_HOME_ARG"
    ${SETTINGS_ARGS[@]+"${SETTINGS_ARGS[@]}"} ${SESSION_ARGS[@]+"${SESSION_ARGS[@]}"} -- "$CLAUDE_BOOT_ARG")
}

# Creates the tmux session running claude, from the globals in the caller contract above.
# Extra arguments run as further tmux commands in the same request.
create_claude_session() {
  claude_cli_resolves || return 1
  build_claude_cmd
  tmux -S "$TMUX_SOCKET" new-session -d -s "$SESSION" ${ENV_ARGS[@]+"${ENV_ARGS[@]}"} ${CWD_ARGS[@]+"${CWD_ARGS[@]}"} \
    -e "CLAUDE_CONFIG_DIR=$CLAUDE_CONFIG_DIR" "${CLAUDE_CMD[@]}" "$@" || true
}

# create_claude_session, then polls up to ~5s for it to actually come up (a
# `new-session` accepting the command proves tmux liked it, not that the child
# process is alive). Returns 0 if the session came up live, 1 otherwise
# (caller decides what that means — abort, retry, or a heal path).
launch_claude_session() {
  create_claude_session || return 1
  for _ in $(seq 1 25); do
    claude_named_session_running && return 0
    sleep 0.2
  done
  return 1
}

# claude_pane_of <window target>: a target for that window's pane. The Windows multiplexer numbers panes
# per session, so there it names the session and window too. Fails when the window has no pane.
claude_pane_of() {
  local form='#{pane_id}' pane
  if sutando_host_windows; then form="=$SESSION:#{window_index}.#{pane_id}"; fi
  pane="$(tmux -S "$TMUX_SOCKET" display-message -p -t "$1" "$form" 2>/dev/null)" || return 1
  case "$pane" in *%[0-9]*) printf '%s' "$pane" ;; *) return 1 ;; esac
}

# The window of pane target $1, for set-option -w: the Windows multiplexer refuses a pane there.
claude_pane_window() { printf '%s' "${1%.%*}"; }

# Starts claude in the existing pane $1, replacing what runs there. The pane is kept if claude
# exits, so its last words can be read; claude_pane_settles ends that.
respawn_claude_pane() {
  build_claude_cmd
  tmux -S "$TMUX_SOCKET" set-option -w -t "$(claude_pane_window "$1")" remain-on-exit on 2>/dev/null || true
  tmux -S "$TMUX_SOCKET" clear-history -t "$1" 2>/dev/null || true
  tmux -S "$TMUX_SOCKET" respawn-pane -k -t "$1" ${ENV_ARGS[@]+"${ENV_ARGS[@]}"} ${CWD_ARGS[@]+"${CWD_ARGS[@]}"} \
    -e "CLAUDE_CONFIG_DIR=$CLAUDE_CONFIG_DIR" "${CLAUDE_CMD[@]}"
}

# Reads a quit claude's screen on stdin and prints a fixed reason with the exit status $1. Nothing
# from the screen is printed: it may hold a conversation or a local path.
claude_quit_reason() {
  local refusal
  refusal="$(grep '^Not starting:')"
  case "$refusal" in
    *--plugin-dir*) printf 'plugin_dir_refused: Claude Code refused a plugin folder (exit %s)' "$1" ;;
    ?*) printf 'start_refused: Claude Code refused to start (exit %s)' "$1" ;;
    *) printf 'quit_at_start: Claude Code quit without a known reason (exit %s)' "$1" ;;
  esac
}

# 0 when pane $1's command has exited, with the reason and its status in CLAUDE_QUIT.
claude_pane_quit() {
  local state i=0
  while :; do
    state="$(tmux -S "$TMUX_SOCKET" display-message -p -t "$1" '#{pane_dead} #{pane_dead_status}' 2>/dev/null)" || return 1
    case "$state" in "1 "*) ;; *) return 1 ;; esac
    # tmux can miss the SIGCHLD that carries the exit status; a child of its own ending makes it look again.
    [ "$state" = "1 " ] && [ "$i" -lt 20 ] || break
    tmux -S "$TMUX_SOCKET" run-shell -b true 2>/dev/null || true
    sleep 0.1; i=$((i + 1))
  done
  [ "$state" != "1 " ] || state="1 unknown"
  CLAUDE_QUIT="$(tmux -S "$TMUX_SOCKET" capture-pane -pJ -S -50 -t "$1" 2>/dev/null | claude_quit_reason "${state#1 }")"
}

# Returns 0 once claude has been up in pane $1 for ~5s, so one that starts, prints why it will not
# run and exits is not taken for a live session. Otherwise 1, with CLAUDE_QUIT set if it exited.
claude_pane_settles() {
  local seen="" i=0
  CLAUDE_QUIT=""
  while [ "$i" -lt 25 ]; do
    [ -n "$1" ] && claude_pane_quit "$1" && return 1
    if [ -z "$seen" ] && claude_named_session_running; then
      [ -n "$1" ] || return 0
      seen=1; i=0
    fi
    sleep 0.2; i=$((i + 1))
  done
  [ -n "$1" ] && tmux -S "$TMUX_SOCKET" set-option -wu -t "$(claude_pane_window "$1")" remain-on-exit 2>/dev/null
  # Read after the option is off: an exit just before that leaves a dead pane behind.
  [ -n "$1" ] && claude_pane_quit "$1" && return 1
  claude_named_session_running
}

# Drops every --plugin-dir from SURFACE_ARGS, and with it the task-watch Mod's marker, so the
# session starts the Monitor watcher. Returns 1 when there was none to drop.
drop_claude_plugins() {
  local kept=() skip="" found="" arg
  for arg in ${SURFACE_ARGS[@]+"${SURFACE_ARGS[@]}"}; do
    if [ -n "$skip" ]; then skip=""; continue; fi
    if [ "$arg" = --plugin-dir ]; then skip=1; found=1; continue; fi
    kept+=("$arg")
  done
  [ -n "$found" ] || return 1
  SURFACE_ARGS=(${kept[@]+"${kept[@]}"})
  TASK_WATCH_MOD=""
  export SUTANDO_TASK_WATCH_MOD=""
  # The last -e for a name wins, over the earlier one and over what the session holds.
  ENV_ARGS+=(-e "SUTANDO_TASK_WATCH_MOD=")
  tmux -S "$TMUX_SOCKET" set-environment -t "=$SESSION" SUTANDO_TASK_WATCH_MOD "" 2>/dev/null || true
}

# Claude Code refuses a --session-id that already has a transcript, so a retry after a start
# that got as far as writing one begins a new session. Only that pair goes: the model pin stays.
drop_used_session_id() {
  [ "${SESSION_ARGS[0]:-}" = --session-id ] || return 0
  compgen -G "$CLAUDE_CONFIG_DIR/projects/*/${SESSION_ARGS[1]}.jsonl" >/dev/null || return 0
  SESSION_ARGS=("${SESSION_ARGS[@]:2}")
}

# Waits for the claude just started in pane $1; one that quits at start is started exactly once more,
# in the same pane, without plugins. Sets CLAUDE_LAUNCH_NOTE (retried) or CLAUDE_LAUNCH_FAILURE (returns 1).
confirm_claude_or_retry_without_plugins() {
  local first
  CLAUDE_LAUNCH_NOTE=""
  claude_pane_settles "$1" && return 0
  [ -n "$CLAUDE_QUIT" ] || return 1
  first="$CLAUDE_QUIT"
  if drop_claude_plugins; then
    echo "  ⚠ core quit at start: $first; starting it once more without plugins" >&2
    drop_used_session_id
    if respawn_claude_pane "$1" && claude_pane_settles "$1"; then
      CLAUDE_LAUNCH_NOTE="core quit at start: $first; restarted without plugins"
      return 0
    fi
    CLAUDE_LAUNCH_FAILURE="core quit at start: $first; without plugins: ${CLAUDE_QUIT:-did not come up}"
  else
    CLAUDE_LAUNCH_FAILURE="core quit at start: $first"
  fi
  tmux -S "$TMUX_SOCKET" kill-pane -t "$1" 2>/dev/null || true
  return 1
}
