#!/usr/bin/env bash
# channel-bridge-wrapper.sh: a bridge that exits 76 (channel_unhealthy_exit.EXIT_UNHEALTHY,
# alive but disconnected too long) is relaunched, and the owner gets a "restarting to reconnect" notice,
# at most once per cooldown, never the generic "exited" one.
#
#   exit-76 child, long cooldown -> relaunched repeatedly, exactly one "restarting" notice
#   exit-76 child, no cooldown   -> burst limit still applies: 3 notices, then "restarting repeatedly"
#   exit-1 child                 -> the generic "restarted" notice, never the restarting one
#
# Run: bash tests/channel-bridge-wrapper-unhealthy-exit.test.sh
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
fail=0
# shellcheck source=../scripts/python-binary.sh
. "$REPO/scripts/python-binary.sh"
PY="$(require_python "$REPO" "run the wrapper unhealthy-exit test")" || exit 1

check() {  # $1=description $2=actual $3=expected
  if [ "$2" = "$3" ]; then echo "  ok   $1 ($2)"; else echo "  FAIL $1: got $2, want $3"; fail=1; fi
}

setup() {  # $1 = exit code the stub bridge returns; prints the fixture dir
  local d; d=$(mktemp -d)
  mkdir -p "$d/src/launchd" "$d/scripts" "$d/ws/state/channel-bridge-supervisor" "$d/ws/results" "$d/shims"
  cat > "$d/scripts/sutando-config.sh" <<EOS
#!/bin/bash
case "\${1:-}" in workspace) echo "$d/ws" ;; *) echo "$d/none.env" ;; esac
EOS
  chmod +x "$d/scripts/sutando-config.sh"
  printf 'import os, sys\nopen("%s/launches", "a").write("x\\n")\nopen("%s/flag", "w").write(os.environ.get("SUTANDO_BRIDGE_SUPERVISED", "unset"))\nsys.exit(%s)\n' "$d" "$d" "$1" > "$d/src/slack-bridge.py"
  cp "$REPO/src/launchd/channel-bridge-wrapper.sh" "$d/src/launchd/"
  cp "$REPO/src/result_publish.py" "$REPO/src/result_labels.py" "$d/src/"
  printf '#!/bin/bash\nexit 0\n' > "$d/shims/osascript"
  chmod +x "$d/shims/osascript"
  echo "$d"
}

# Restart delay > 1 s: notice files are named by the second, so two in one second collide.
start_wrapper() {  # $1 = fixture dir, $2 = alert cooldown seconds; prints the wrapper pid
  ( cd "$1" && PATH="$1/shims:$PATH" SLACK_BOT_TOKEN=t SUTANDO_CHANNEL_BRIDGE_PYTHON="$PY" \
      SUTANDO_CHANNEL_BRIDGE_RESTART_DELAY=1.1 SUTANDO_BRIDGE_ALERT_COOLDOWN_S="$2" \
      exec bash src/launchd/channel-bridge-wrapper.sh slack >> "$1/o.log" 2>&1 ) &
  echo $!
}

stop_wrapper() { kill -TERM "$1" 2>/dev/null; wait "$1" 2>/dev/null; }
launches() { [ -f "$1/launches" ] && wc -l < "$1/launches" | tr -d ' ' || echo 0; }
notices() { find "$1/ws/results" -name "proactive-slack-bridge-$2-*.txt" | wc -l | tr -d ' '; }
wait_launches() {  # $1=dir $2=min; 30 s ceiling, then FAIL
  local i=0
  until [ "$(launches "$1")" -ge "$2" ]; do
    i=$((i + 1)); [ "$i" -lt 300 ] || { echo "  FAIL timed out waiting for $2 launches"; fail=1; return 1; }
    /bin/sleep 0.1
  done
}

echo "unhealthy exit (76), cooldown active:"
d=$(setup 76)
p=$(start_wrapper "$d" 600)
wait_launches "$d" 4
stop_wrapper "$p"
check "the wrapper relaunches an unhealthy exit" "$([ "$(launches "$d")" -ge 4 ] && echo yes)" yes
check "exactly one restarting notice per cooldown" "$(notices "$d" restarting-disconnected)" 1
check "no generic 'exited' notice" "$(notices "$d" restarted)" 0
check "the notice says messages may be missing" \
  "$(grep -l 'may not have arrived' "$d"/ws/results/proactive-slack-bridge-restarting-disconnected-*.txt | wc -l | tr -d ' ')" 1
check "not held as an auth failure" "$(notices "$d" auth-failed)" 0
check "the child is marked supervised" "$(cat "$d/flag")" 1
# Published before the relaunch, so it must not claim the bridge already came back.
check "the notice says a restart is underway" \
  "$(grep -l 'is restarting to reconnect' "$d"/ws/results/proactive-slack-bridge-restarting-disconnected-*.txt | wc -l | tr -d ' ')" 1
check "the notice claims no completed reconnect" \
  "$(grep -l -i -E 'reconnected|was restarted' "$d"/ws/results/proactive-slack-bridge-restarting-disconnected-*.txt | wc -l | tr -d ' ')" 0
rm -rf "$d"

echo "unhealthy exit (76), no cooldown: the burst limit still holds"
d=$(setup 76)
p=$(start_wrapper "$d" 0)
wait_launches "$d" 6
stop_wrapper "$p"
check "three restarting notices" "$(notices "$d" restarting-disconnected)" 3
check "then one 'restarting repeatedly'" "$(notices "$d" restarting-repeatedly)" 1
rm -rf "$d"

echo "ordinary crash (exit 1) keeps the generic notice:"
d=$(setup 1)
p=$(start_wrapper "$d" 600)
wait_launches "$d" 2
stop_wrapper "$p"
check "generic notice" "$(notices "$d" restarted)" 1
check "no restarting notice" "$(notices "$d" restarting-disconnected)" 0
rm -rf "$d"

[ "$fail" -eq 0 ] && echo "PASS"
exit $fail
