#!/bin/bash
# Local HTTP service helpers shared by startup.sh and the Codex core launcher, so a
# core started without startup.sh still serves the local agent API.

# Git Bash has no lsof, so every port would read as free; sutando_port_listening answers there.
# A tree without that file (macOS, Linux) keeps the lsof calls.
if ! declare -F sutando_host_windows > /dev/null 2>&1; then
  if [ -r "${BASH_SOURCE[0]%/*}/agent/host-proc.sh" ]; then
    # shellcheck source=agent/host-proc.sh
    . "${BASH_SOURCE[0]%/*}/agent/host-proc.sh"
  else
    sutando_host_windows() { return 1; }
  fi
fi

# LISTEN alone can be a wedged server: probe a cheap unknown path (never "/", which runs
# health-check.py) and kill a listener that answers nothing within the deadline.
reap_wedged_listener() {
  local port="$1" name="$2" rc=0
  if sutando_host_windows; then
    sutando_port_listening "$port" || return 0
    curl -s -o /dev/null -m 10 "http://127.0.0.1:$port/__liveness_probe__" || rc=$?
    if [ "$rc" -eq 28 ]; then
      # No way here to name the process that holds a port (netstat leaves listeners out on
      # some Windows builds), and under the desktop app the supervisor owns the listener.
      echo "  ⚠ $name (port $port) listening but unresponsive — not killed: the listener's process cannot be identified on Windows; restart it from the desktop app or src/restart.sh"
    fi
    return 0
  fi
  lsof -i :"$port" -sTCP:LISTEN > /dev/null 2>&1 || return 0
  curl -s -o /dev/null -m 10 "http://127.0.0.1:$port/__liveness_probe__" || rc=$?
  if [ "$rc" -eq 28 ]; then
    echo "  ⚠ $name (port $port) listening but unresponsive — killing wedged listener"
    lsof -ti :"$port" -sTCP:LISTEN | xargs kill 2>/dev/null || true
    sleep 1
  fi
  return 0
}

# _local_port_in_use <port>: 0 while something holds the port, as `lsof -i :<port>` answers.
_local_port_in_use() {
  if sutando_host_windows; then
    sutando_port_listening "$1"
  else
    lsof -i :"$1" > /dev/null 2>&1
  fi
}

# ensure_agent_api <repo> <python> <logs-dir>: start src/agent-api.py (port 7843)
# unless something already serves it. An empty <python> skips the start.
ensure_agent_api() {
  local repo="$1" py="$2" logs="$3"
  reap_wedged_listener 7843 agent-api
  if _local_port_in_use 7843; then
    echo "  ✓ agent API (already running)"
    return 0
  fi
  if [ -z "$py" ]; then
    echo "  ~ agent API skipped (no runnable python3)"
    return 0
  fi
  echo "  Starting agent API (port 7843)..."
  mkdir -p "$logs" 2>/dev/null || true
  (cd "$repo" && exec nohup "$py" src/agent-api.py > "$logs/agent-api.log" 2>&1 < /dev/null) &
  echo "  ✓ agent API"
}
