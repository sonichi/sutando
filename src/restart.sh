#!/bin/bash
# Sutando restart — stops all background services, then restarts via startup.sh.
# Does NOT touch the Claude Code CLI (core agent) — that's managed separately.
# Usage: bash src/restart.sh
#   --stop-only    Stop without restarting
#   --rebuild-app  Rebuild the menu-bar app (scripts/install-menu-bar-app.sh) before relaunching it

# Reject anything unrecognized — the default action below is destructive, and
# a silent fallthrough (an unknown flag ends up running it anyway) is a trap.
# A second argument is unrecognized too: only $1 is ever consulted below, so
# `--rebuild-app --stop-only` would silently run a full restart, not a stop.
if [ "$#" -gt 1 ]; then
  echo "restart.sh: unrecognized argument: $2" >&2
  sed -n '2,6p' "$0" >&2
  exit 2
fi
case "${1:-}" in
  ""|--stop-only|--rebuild-app) ;;
  --help|-h)
    sed -n '2,6p' "$0"
    exit 0
    ;;
  *)
    echo "restart.sh: unrecognized argument: $1" >&2
    sed -n '2,6p' "$0" >&2
    exit 2
    ;;
esac

REPO="$(cd "$(dirname "$0")/.." && pwd)"
# A run from inside the core inherits its setup-token client secret; it must reach no file or launch.
. "$REPO/src/claude_setup_token.sh" && claude_drop_setup_token_client
REBUILD_APP=0
[ "${1:-}" = "--rebuild-app" ] && REBUILD_APP=1

# startup.sh refuses a Windows host without the opt-in, so a stop before this check would leave the services down.
if [ "${1:-}" != "--stop-only" ]; then
  case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*)
    if [ "$(bash "$REPO/scripts/sutando-config.sh" launch-route)" != posix ]; then
      echo "✗ nothing was stopped: this host uses the powershell launch route - run: pwsh -File src/restart.ps1 (or set launch.windows_route to posix)" >&2
      exit 1
    fi ;;
  esac
fi

# The sentinel IS the clean-exit signal, so a failed write must be visible: a
# stub interpreter here would let a stop look successful while nothing changed.
PY_BIN=""
if [ -r "$REPO/scripts/python-binary.sh" ]; then
  . "$REPO/scripts/python-binary.sh"
  PY_BIN="$(resolve_python "$REPO")"
fi
_shutdown_state() {
  if [ -z "$PY_BIN" ]; then
    echo "restart.sh: no runnable python3 — shutdown sentinel NOT $1" >&2
    return 1
  fi
  "$PY_BIN" "$REPO/src/shutdown.py" "$@" >/dev/null || {
    echo "restart.sh: shutdown.py $1 failed — sentinel state is NOT $1" >&2
    return 1
  }
}

echo "Stopping Sutando services..."
# Marked before killing so the intake gate holds new tasks while services stop.
# --stop-only leaves it set: that IS the core's clean-exit signal.
_shutdown_state mark "restart.sh${1:+ $1}" || true
# Voice-agent stop goes through the GUARDED lock takeover, never a broad
# `pkill -f voice-agent` (voice-reliability plan amendment U2): the old blind
# pkill could kill an unvalidated process and leave a live lock behind (or
# race a concurrent guarded acquisition). The whole validate → TERM → wait →
# KILL → revalidate → unlink transaction runs inside one voice-lock.py
# invocation under the fcntl guard; identity mismatch → takeover-blocked and
# nothing is signaled. Interpreter unavailable ⇒ fail closed (skip, warn) —
# never signal without validation.
if _VOICE_PY="$(bash "$REPO/scripts/sutando-config.sh" python-bin 2>/dev/null)"; then
    _VOICE_WS="$(bash "$REPO/scripts/sutando-config.sh" workspace 2>/dev/null || true)"
    _VOICE_PIDFILE="$(bash "$REPO/scripts/sutando-config.sh" voice-pidfile "$_VOICE_WS" 2>/dev/null || true)"
    if [ -n "$_VOICE_WS" ] && [ -n "$_VOICE_PIDFILE" ] && [ -f "$_VOICE_PIDFILE" ]; then
        "$_VOICE_PY" "$REPO/scripts/voice-lock.py" takeover \
            --pidfile "$_VOICE_PIDFILE" \
            --guard "$_VOICE_WS/.voice-agent.lock.guard" \
            --workspace "$_VOICE_WS" \
            --mode adopted --port 9900 \
            --entry "$REPO/src/voice-agent.ts" \
            --entry "$REPO/dist/voice-agent.js" \
            || echo "  WARN voice-agent takeover blocked/failed — not killing blindly (lock left untouched)"
    fi
else
    echo "  WARN no usable python3 for the guarded voice lock helper — skipping voice-agent stop (fail closed)"
fi
# Deliberate restart: the launchd bridge wrappers treat an exit inside this
# window as ours, not a crash, so the owner is not alerted for every restart.
_WS="$(bash "$(dirname "$0")/../scripts/sutando-config.sh" workspace 2>/dev/null)"
if [ -n "$_WS" ]; then mkdir -p "$_WS/state/channel-bridge-supervisor"; date +%s > "$_WS/state/channel-bridge-supervisor/deliberate-restart"; fi
# The heartbeat sidecar outlives the core on purpose, so a restart must hand it over explicitly:
# startup.sh only starts one when none is running, and an old writer keeps its old schema.
# No interpreter → no handoff, said aloud; an argv sweep is never the fallback.
if [ -n "${PY_BIN:-}" ]; then
    "$PY_BIN" "$REPO/src/core_heartbeat.py" --stop 2>/dev/null || echo "  WARN heartbeat handoff (--stop) failed — the old writer may still be running"
else
    echo "  WARN no runnable python3 for the heartbeat handoff — old writer left running (startup will not replace it)"
fi
pkill -f "web-client.ts" 2>/dev/null
pkill -f "dashboard.py" 2>/dev/null
pkill -f "agent-api.py" 2>/dev/null
pkill -f "screen-capture-server" 2>/dev/null
pkill -f "telegram-bridge" 2>/dev/null
pkill -f "discord-bridge" 2>/dev/null
pkill -f "slack-bridge" 2>/dev/null
# Gateway bridge: same launchd handling as the credential proxy below. Its job's
# KeepAlive is crash-only, so a bare pkill (exit 0) leaves it down until startup.sh
# happens to run: bootout for --stop-only, kickstart -k for a restart, pkill only
# for a legacy bare launch (no job loaded).
_GW_SERVICE="gui/$(id -u)/com.sutando.gateway-bridge"
if launchctl print "$_GW_SERVICE" >/dev/null 2>&1; then
    if [ "${1:-}" = "--stop-only" ]; then
        echo "  Stopping launchd-supervised gateway bridge..."
        launchctl bootout "$_GW_SERVICE" 2>/dev/null || true
        # A deliberate stop is not a restart: clear the wrapper's started marker so
        # the next startup does not read as "previous process exited" and alert.
        if [ -n "${_WS:-}" ]; then
            rm -f "$_WS/state/channel-bridge-supervisor/gateway.started" 2>/dev/null || true
        else
            echo "  ⚠ workspace unresolved; gateway.started marker not cleared (next startup may alert)" >&2
        fi
    else
        echo "  Restarting launchd-supervised gateway bridge..."
        launchctl kickstart -k "$_GW_SERVICE" 2>/dev/null || true
    fi
else
    pkill -f "remote-gateway-bridge" 2>/dev/null
fi
# The deprecated `remote-relay-bridge.py` stub runpy-execs the gateway bridge
# IN-PROCESS, so its argv keeps the OLD filename while it runs the NEW code.
# `pkill -f remote-gateway-bridge` therefore cannot see it: measured on a peer
# host 2026-08-03, a stub-launched instance had been up 39 DAYS, survived every
# restart, and kept stamping tasks from 39-day-old code. Kill both names.
pkill -f "remote-relay-bridge" 2>/dev/null
pkill -f "observability/boot" 2>/dev/null
# No watcher kill here: a pattern kill hits every pool worker's watcher on the host.
# The core's watcher dies with its session; a new one refuses to double an inbox.
pkill -f "conversation-server" 2>/dev/null
pkill -f "ngrok" 2>/dev/null
# Credential proxy: handle the launchd-supervised job explicitly. pkill alone
# only bounces the worker — launchd's KeepAlive respawns it on its own throttle,
# so restart.sh wouldn't actually control the cycle. For a restart, kickstart -k;
# for --stop-only, bootout so KeepAlive doesn't resurrect it (startup.sh
# re-bootstraps it next start). Legacy bare-& launch (no job) falls back to pkill.
_PROXY_LABEL="com.sutando.credential-proxy"
_PROXY_SERVICE="gui/$(id -u)/$_PROXY_LABEL"
if launchctl print "$_PROXY_SERVICE" >/dev/null 2>&1; then
    if [ "$1" = "--stop-only" ]; then
        echo "  Stopping launchd-supervised credential proxy..."
        launchctl bootout "$_PROXY_SERVICE" 2>/dev/null || true
    else
        echo "  Restarting launchd-supervised credential proxy..."
        launchctl kickstart -k "$_PROXY_SERVICE" 2>/dev/null
        # Wait for an actual LISTENer, not just any socket on 7846 — a bare
        # `lsof -i :7846` also matches transient client connections and would
        # break out before the proxy has rebound.
        for _ in $(seq 1 20); do lsof -nP -iTCP:7846 -sTCP:LISTEN >/dev/null 2>&1 && break; sleep 0.25; done
    fi
else
    pkill -f "credential-proxy" 2>/dev/null
fi
pkill -f "src/Sutando/Sutando" 2>/dev/null
echo "  All services stopped"

if [ "$1" = "--stop-only" ]; then
    echo "Done. Run 'bash src/startup.sh' to start again."
    exit 0
fi

# Wait for shutdown to drain before exec-ing startup.sh. Fixed `sleep 1`
# raced the pkill'd processes: if Sutando.app (or any SIGTERM-respecting
# service) took >1s to exit cleanly, startup.sh's `if ! pgrep ...` guard
# skipped the relaunch and the user saw "restart did nothing."
# See feedback_pkill_then_open_race.md and PR #499 for the same class on
# startup.sh's recompile-replace path.
STOP_PATTERNS=(
    "voice-agent" "web-client.ts" "dashboard.py" "agent-api.py"
    "screen-capture-server" "telegram-bridge" "discord-bridge" "slack-bridge"
    "remote-gateway-bridge" "remote-relay-bridge" "observability/boot"
    "conversation-server" "ngrok" "src/Sutando/Sutando" "$REPO/src/core_heartbeat.py"
)
# Under launchd a restart kickstarts the gateway bridge at once, so waiting for
# it to vanish would always run this drain to its cap; skip it in that case.
_GW_LAUNCHD=0; launchctl print "$_GW_SERVICE" >/dev/null 2>&1 && _GW_LAUNCHD=1
for _ in $(seq 1 30); do
    still=0
    for pat in "${STOP_PATTERNS[@]}"; do
        [ "$pat" = "remote-gateway-bridge" ] && [ "$_GW_LAUNCHD" = 1 ] && continue
        if pgrep -f "$pat" >/dev/null 2>&1; then still=1; break; fi
    done
    [ $still -eq 0 ] && break
    sleep 0.1
done

# Restart, not a stop: the core is NOT in STOP_PATTERNS and survives this, so a
# A restart is not a shutdown: a sentinel left set would make the surviving
# core read it as one. --stop-only exits above and deliberately keeps it.
_shutdown_state clear || true

# The app is already stopped (pkill above, drained by the wait loop), so the
# build replaces a binary nothing is running. A failed build keeps the old one.
if [ "$REBUILD_APP" -eq 1 ]; then
    echo "Rebuilding the menu-bar app..."
    if bash "$REPO/scripts/install-menu-bar-app.sh" > /tmp/sutando-app-build.log 2>&1; then
        echo "  ✓ menu-bar app rebuilt"
    else
        echo "  ✗ menu-bar app rebuild failed — see /tmp/sutando-app-build.log; relaunching the existing binary"
    fi
fi

# Relaunch what line 73 killed. This belongs here, not in startup.sh: that file
# is guarded headless (tests/startup-headless.test.sh) and owns no desktop UI.
APP_BIN="$REPO/src/Sutando/Sutando"
if pgrep -x Sutando > /dev/null 2>&1; then
    echo "  ✓ Sutando.app (already running)"
elif [ -x "$APP_BIN" ]; then
    # The app is the OUT-of-session restart path: a core-session marker inherited
    # here makes restart-guard refuse every restart the app later requests.
    env -u SUTANDO_CORE_SESSION nohup "$APP_BIN" > /tmp/sutando-app.log 2>&1 &
    sleep 1
    # `pgrep -x`, never `-f`: -f matches this script's own argv and would report
    # a launch that did not happen. The ✓ stays inside the verified branch.
    if pgrep -x Sutando > /dev/null 2>&1; then
        echo "  ✓ Sutando.app relaunched"
    else
        echo "  ✗ Sutando.app — launched but not running; see /tmp/sutando-app.log"
    fi
else
    echo "  ⊘ Sutando.app skipped — no binary at $APP_BIN"
fi

echo "Starting..."
exec bash "$REPO/src/startup.sh"
