#!/usr/bin/env bash
# Pins start-cli's proxy-routing policy: caller-set ANTHROPIC_BASE_URL wins; a
# loaded proxy job, a live app-supervised proxy process OR a desktop host polls bounded for the
# listener; a dead port is never wired.
set -uo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
pass=0; fail=0
check() { if [ "$1" = "0" ]; then echo "  ok  $2"; pass=$((pass+1)); else echo "  FAIL $2"; fail=$((fail+1)); fi; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
STARTCLI="$REPO/src/agent/claude/cli/start-cli.sh"

# lsof stubs model port state; every dir also stubs launchctl (job loaded per
# case) so host launchd state cannot leak into the asserts.
mkdir -p "$TMP/live-bin" "$TMP/dead-bin" "$TMP/exp-late-bin" "$TMP/exp-never-bin" "$TMP/exp-dead-bin"
printf '#!/bin/sh\nexit 0\n' > "$TMP/live-bin/lsof"
printf '#!/bin/sh\nexit 1\n' > "$TMP/dead-bin/lsof"
printf '#!/bin/sh\nexit 1\n' > "$TMP/live-bin/launchctl"
# `claude auth status --json` stand-ins: live-bin's config dir is signed in; the others are not.
printf '#!/bin/sh\necho '"'"'{"loggedIn": true}'"'"'\n' > "$TMP/live-bin/claude"
mkdir -p "$TMP/out-bin" "$TMP/broken-bin"
printf '#!/bin/sh\nexit 0\n' > "$TMP/out-bin/lsof"
printf '#!/bin/sh\nexit 1\n' > "$TMP/out-bin/launchctl"
printf '#!/bin/sh\nexit 1\n' > "$TMP/out-bin/pgrep"
printf '#!/bin/sh\necho '"'"'{"loggedIn": false}'"'"'\n' > "$TMP/out-bin/claude"
cp "$TMP/out-bin/lsof" "$TMP/out-bin/launchctl" "$TMP/out-bin/pgrep" "$TMP/broken-bin/"
printf '#!/bin/sh\necho "not json"\nexit 1\n' > "$TMP/broken-bin/claude"
chmod +x "$TMP"/out-bin/* "$TMP"/broken-bin/*
printf '#!/bin/sh\nexit 1\n' > "$TMP/dead-bin/launchctl"
printf '#!/bin/sh\nexit 0\n' > "$TMP/exp-late-bin/launchctl"
printf '#!/bin/sh\nexit 0\n' > "$TMP/exp-never-bin/launchctl"
printf '#!/bin/sh\nexit 0\n' > "$TMP/exp-dead-bin/launchctl"
# exp-late: stateful lsof — the "listener" appears on the 4th probe (~1.5s into
# the poll), i.e. after launch, exactly the field-reported race shape.
printf '#!/bin/sh\nn=$(cat %s/probe-count 2>/dev/null || echo 0)\nn=$((n+1))\necho $n > %s/probe-count\n[ "$n" -ge 4 ] && exit 0\nexit 1\n' "$TMP" "$TMP" > "$TMP/exp-late-bin/lsof"
# exp-never: listener never appears; sleep is a no-op shim so the full 20-poll
# budget runs instantly (bounded-budget semantics, not wall-clock, is the pin).
printf '#!/bin/sh\nexit 1\n' > "$TMP/exp-never-bin/lsof"
printf '#!/bin/sh\nexit 0\n' > "$TMP/exp-never-bin/sleep"
# dead and exp-dead count their probes: the wait is a poll of lsof, so a launch that skips it
# is one that never re-probes, however slow the machine.
for d in dead-bin exp-dead-bin; do
  printf '#!/bin/sh\necho probe >> %s/%s.probes\nexit 1\n' "$TMP" "$d" > "$TMP/$d/lsof"
done
probes() { if [ -f "$TMP/$1.probes" ]; then wc -l < "$TMP/$1.probes" | tr -d ' '; else echo 0; fi; }
# app-*: no launchd job, but a proxy PROCESS is alive (pgrep 0) — the desktop
# app supervises the proxy itself. app-late binds on the 4th probe; app-never never.
mkdir -p "$TMP/app-late-bin" "$TMP/app-never-bin"
printf '#!/bin/sh\nexit 1\n' > "$TMP/app-late-bin/launchctl"
printf '#!/bin/sh\nexit 1\n' > "$TMP/app-never-bin/launchctl"
printf '#!/bin/sh\nexit 0\n' > "$TMP/app-late-bin/pgrep"
printf '#!/bin/sh\nexit 0\n' > "$TMP/app-never-bin/pgrep"
sed "s#$TMP/probe-count#$TMP/app-probe-count#g" "$TMP/exp-late-bin/lsof" > "$TMP/app-late-bin/lsof"
printf '#!/bin/sh\nexit 1\n' > "$TMP/app-never-bin/lsof"
printf '#!/bin/sh\nexit 0\n' > "$TMP/app-never-bin/sleep"
# Every other dir: no proxy process, so a proxy live on the HOST cannot leak in.
for d in live-bin dead-bin exp-late-bin exp-never-bin exp-dead-bin; do
  printf '#!/bin/sh\nexit 1\n' > "$TMP/$d/pgrep"
done
chmod +x "$TMP"/live-bin/* "$TMP"/dead-bin/* "$TMP"/exp-late-bin/* "$TMP"/exp-never-bin/* "$TMP"/exp-dead-bin/* \
  "$TMP"/app-late-bin/* "$TMP"/app-never-bin/*

# Cases 1-9 pin the proxy routing that QUOTA_STATUSLINE_ENABLED=false brings back.
run_probe() {  # $1 = stub bin dir; remaining args = extra env KEY=VAL pairs
  local stub="$1"; shift
  env -i HOME="$HOME" PATH="$stub:/usr/bin:/bin:/usr/sbin:/sbin" QUOTA_STATUSLINE_ENABLED=false "$@" \
      bash "$STARTCLI" --print-core-env 2>"$TMP/stderr"
}
# Direct routing as shipped: the switch comes from the skill manifest, not the environment.
run_direct() {
  local stub="$1"; shift
  env -i HOME="$HOME" PATH="$stub:/usr/bin:/bin:/usr/sbin:/sbin" "$@" \
      bash "$STARTCLI" --print-core-env 2>"$TMP/stderr"
}

# 1. Live listener → the proxy URL is forwarded into the core env.
out="$(run_probe "$TMP/live-bin")"
grep -qx <<<"$out" "ANTHROPIC_BASE_URL=http://localhost:7846"
check $? "live proxy listener forwards ANTHROPIC_BASE_URL=http://localhost:7846"

# 2. Dead port, not expected → unwired AND no wait: one look at the port, never a poll.
out="$(run_probe "$TMP/dead-bin")"
grep -q <<<"$out" "ANTHROPIC_BASE_URL"
[ $? -ne 0 ]
check $? "dead proxy port omits ANTHROPIC_BASE_URL (never point the core at a dead port)"
[ "$(probes dead-bin)" = 1 ]
check $? "proxy-less host does not wait (1 look at the port, saw $(probes dead-bin))"

# 3. Caller preset → forwarded verbatim, not clobbered by the live-listener path.
out="$(run_probe "$TMP/live-bin" ANTHROPIC_BASE_URL=http://example.test:1)"
grep -qx <<<"$out" "ANTHROPIC_BASE_URL=http://example.test:1"
check $? "caller-set ANTHROPIC_BASE_URL wins over the listener autowire"
grep -q <<<"$out" "ANTHROPIC_BASE_URL=http://localhost:7846"
[ $? -ne 0 ]
check $? "caller preset is not duplicated/overridden with the local proxy URL"

# 4. Baseline markers still forwarded in all modes (guard didn't eat the array).
grep -q <<<"$out" "SUTANDO_CORE_SESSION=1"
check $? "core-session marker still present in CORE_ENV_ARGS"

# 5. Expected + LATE listener (the launch-order race): the launchd job is
#    loaded but the listener only appears on the 4th poll — the bounded wait
#    must catch it and wire the proxy instead of launching unrouted for life.
rm -f "$TMP/probe-count"
_t0=$(date +%s)
out="$(run_probe "$TMP/exp-late-bin")"
_elapsed=$(( $(date +%s) - _t0 ))
grep -qx <<<"$out" "ANTHROPIC_BASE_URL=http://localhost:7846"
check $? "expected + late listener → bounded wait catches it and wires the proxy"
[ "$_elapsed" -ge 1 ] && [ "$(cat "$TMP/probe-count" 2>/dev/null || echo 0)" -ge 4 ]
check $? "the wait actually re-polled (${_elapsed}s, $(cat "$TMP/probe-count" 2>/dev/null || echo 0) lsof probes)"

# 6. Expected + NEVER a listener: budget exhausts → proceed UNWIRED with a
#    one-line warning naming the consequence. sleep is shimmed, so this also
#    proves the poll is iteration-bounded (exactly 20 probes), not open-ended.
rm -f "$TMP/stderr"
out="$(run_probe "$TMP/exp-never-bin")"
grep -q <<<"$out" "ANTHROPIC_BASE_URL"
[ $? -ne 0 ]
check $? "expected + never-listener → budget exhausts, core env stays unwired (no dead port)"
grep -q "no proxy protection, no quota telemetry" "$TMP/stderr"
check $? "budget exhaustion warns with the consequence (no proxy protection / telemetry)"
grep -q <<<"$out" "SUTANDO_CORE_SESSION=1"
check $? "unwired launch still proceeds (core env intact after budget exhaustion)"

# 7. Caller preset + expected + dead port: the preset wins verbatim AND skips
#    the wait entirely: the port is never looked at.
out="$(run_probe "$TMP/exp-dead-bin" ANTHROPIC_BASE_URL=http://example.test:1)"
grep -qx <<<"$out" "ANTHROPIC_BASE_URL=http://example.test:1"
check $? "caller preset still wins when the proxy is expected but down"
[ "$(probes exp-dead-bin)" = 0 ]
check $? "caller preset skips the wait (0 looks at the port, saw $(probes exp-dead-bin))"

# 8. App-supervised + LATE listener: no launchd job, but the desktop app's proxy
#    process is alive and binds on the 4th poll. The wait must apply here too.
rm -f "$TMP/app-probe-count"
out="$(run_probe "$TMP/app-late-bin")"
grep -qx <<<"$out" "ANTHROPIC_BASE_URL=http://localhost:7846"
check $? "app-supervised (no launchd job) + late listener → bounded wait wires the proxy"
[ "$(cat "$TMP/app-probe-count" 2>/dev/null || echo 0)" -ge 4 ]
check $? "app-supervised path re-polled ($(cat "$TMP/app-probe-count" 2>/dev/null || echo 0) lsof probes)"

# 9. App-supervised + never a listener: unwired, and the warning names the signal.
rm -f "$TMP/stderr"
out="$(run_probe "$TMP/app-never-bin")"
grep -q <<<"$out" "ANTHROPIC_BASE_URL"
[ $? -ne 0 ]
check $? "app-supervised + never-listener → core env stays unwired"
grep -q "expected (proxy process running).*no proxy protection" "$TMP/stderr"
check $? "app-supervised budget exhaustion warns instead of staying silent"

# 9b. Desktop host, mid-restart: no launchd job and NO proxy process yet (the app
#     stopped the old one and has not spawned the new one), listener binds on the
#     4th poll. SUTANDO_APP_SUPPORT marks the app, which always supervises the proxy.
mkdir -p "$TMP/gap-late-bin"
printf '#!/bin/sh\nexit 1\n' > "$TMP/gap-late-bin/launchctl"
printf '#!/bin/sh\nexit 1\n' > "$TMP/gap-late-bin/pgrep"
sed "s#$TMP/probe-count#$TMP/gap-probe-count#g" "$TMP/exp-late-bin/lsof" > "$TMP/gap-late-bin/lsof"
chmod +x "$TMP"/gap-late-bin/*
rm -f "$TMP/gap-probe-count"
out="$(run_probe "$TMP/gap-late-bin" SUTANDO_APP_SUPPORT="$TMP/app-support")"
grep -qx <<<"$out" "ANTHROPIC_BASE_URL=http://localhost:7846"
check $? "desktop host, proxy not yet spawned + late listener → bounded wait wires the proxy"
[ "$(cat "$TMP/gap-probe-count" 2>/dev/null || echo 0)" -ge 4 ]
check $? "desktop host path re-polled ($(cat "$TMP/gap-probe-count" 2>/dev/null || echo 0) lsof probes)"
# Same stubs without the desktop marker: still the no-wait fast path (one probe).
rm -f "$TMP/gap-probe-count"
out="$(run_probe "$TMP/gap-late-bin")"
grep -q <<<"$out" "ANTHROPIC_BASE_URL"
[ $? -ne 0 ]
check $? "non-desktop host with no proxy signal stays on the fast path (unwired)"
[ "$(cat "$TMP/gap-probe-count" 2>/dev/null || echo 0)" -le 2 ]
check $? "non-desktop host did not poll ($(cat "$TMP/gap-probe-count" 2>/dev/null || echo 0) lsof probes)"

# 10. Recorder on (the manifest default): a live proxy is not wired.
out="$(run_direct "$TMP/live-bin")"
grep -q <<<"$out" "ANTHROPIC_BASE_URL"
[ $? -ne 0 ]
check $? "recorder on: a live proxy listener is not forwarded (sessions go direct)"
grep -qx <<<"$out" "QUOTA_STATUSLINE_ENABLED=true"
check $? "recorder on: the switch reaches the session from the manifest"

# 11. Recorder on: an inherited local-proxy URL (any loopback spelling) is dropped.
for u in http://localhost:7846 http://127.0.0.1:7846/ "http://[::1]:7846"; do
  out="$(run_direct "$TMP/live-bin" ANTHROPIC_BASE_URL="$u")"
  grep -q <<<"$out" "ANTHROPIC_BASE_URL"
  [ $? -ne 0 ]
  check $? "recorder on: inherited $u is dropped"
done

# 12. Recorder on: an owner-set base URL that is not the local proxy is kept verbatim.
out="$(run_direct "$TMP/live-bin" ANTHROPIC_BASE_URL=http://example.test:1)"
grep -qx <<<"$out" "ANTHROPIC_BASE_URL=http://example.test:1"
check $? "recorder on: a custom ANTHROPIC_BASE_URL is left alone"
out="$(run_direct "$TMP/live-bin" ANTHROPIC_BASE_URL=http://localhost:7847)"
grep -qx <<<"$out" "ANTHROPIC_BASE_URL=http://localhost:7847"
check $? "recorder on: another local port is not the proxy and is kept"

# 14. Opt-out: the first launch after the switch goes off is routed through the proxy again,
#     decided at that launch (the proxy was never stopped, so its port is still served).
out="$(run_direct "$TMP/live-bin")"
grep -q <<<"$out" "ANTHROPIC_BASE_URL"
[ $? -ne 0 ]
check $? "before opt-out: the launch goes direct"
out="$(run_direct "$TMP/live-bin" QUOTA_STATUSLINE_ENABLED=false)"
grep -qx <<<"$out" "ANTHROPIC_BASE_URL=http://localhost:7846"
check $? "first launch after opt-out: the proxy URL is set again"
grep -qx <<<"$out" "QUOTA_STATUSLINE_ENABLED=false"
check $? "first launch after opt-out: the session carries the switch as off"

# 15. Always direct with tracking on, signed in or not: the launch never runs `claude auth status`
#     (health-check's claude-sign-in row detects a dir that is not signed in and asks the owner).
printf '#!/bin/sh\n[ "$1 $2" = "auth status" ] && echo called >> "%s/probe-calls"\necho '"'"'{"loggedIn": false}'"'"'\n' "$TMP" > "$TMP/out-bin/claude"
rm -f "$TMP/probe-calls"
out="$(run_direct "$TMP/out-bin")"
grep -q <<<"$out" "ANTHROPIC_BASE_URL"
[ $? -ne 0 ]
check $? "recorder on, config dir not signed in: the launch still goes direct (no proxy fallback)"
[ ! -e "$TMP/probe-calls" ]
check $? "the launch path never runs the sign-in probe"

# 16. Tracking off and the owner keeps the proxy off: a live proxy is not wired, an inherited
#     local URL is dropped, a custom one is kept, and the session's own environment is cleaned too.
out="$(run_direct "$TMP/live-bin" QUOTA_STATUSLINE_ENABLED=false CREDENTIAL_PROXY_ENABLED=false)"
grep -q <<<"$out" "ANTHROPIC_BASE_URL"
[ $? -ne 0 ]
check $? "owner off: a live proxy listener is not forwarded"
for u in http://localhost:7846 "http://[::1]:7846"; do
  out="$(run_direct "$TMP/live-bin" QUOTA_STATUSLINE_ENABLED=false CREDENTIAL_PROXY_ENABLED=false ANTHROPIC_BASE_URL="$u")"
  grep -q <<<"$out" "ANTHROPIC_BASE_URL"
  [ $? -ne 0 ]
  check $? "owner off: inherited $u is dropped"
done
out="$(run_direct "$TMP/live-bin" QUOTA_STATUSLINE_ENABLED=false CREDENTIAL_PROXY_ENABLED=false ANTHROPIC_BASE_URL=http://example.test:1)"
grep -qx <<<"$out" "ANTHROPIC_BASE_URL=http://example.test:1"
check $? "owner off: a custom ANTHROPIC_BASE_URL is kept"
resolve="$(awk '/^resolve_claude_credential_proxy\(\) \{/,/^\}/' "$REPO/src/agent/claude/cli/session-launch.sh")"
prefix="$(env -i PATH="$TMP/live-bin:/usr/bin:/bin" QUOTA_STATUSLINE_ENABLED=false CREDENTIAL_PROXY_ENABLED=false \
  ANTHROPIC_BASE_URL=http://localhost:7846 REPO="$REPO" bash -c "$resolve"'
resolve_claude_credential_proxy >/dev/null; echo "${#CLAUDE_ROUTE_PREFIX[@]} ${ANTHROPIC_BASE_URL-unset}"')"
[ "$prefix" = "5 unset" ]
check $? "owner off: the session is wrapped to drop a tmux-inherited proxy URL (got: $prefix)"
out="$(run_direct "$TMP/live-bin" QUOTA_STATUSLINE_ENABLED=false CREDENTIAL_PROXY_ENABLED=true)"
grep -qx <<<"$out" "ANTHROPIC_BASE_URL=http://localhost:7846"
check $? "owner on, tracking off: the proxy is wired as before"

# 13. The session itself drops a proxy URL its tmux server environment carries.
. "$REPO/src/claude_routing.sh"
got="$(ANTHROPIC_BASE_URL=http://localhost:7846 sh -c '. "$1"; shift; claude_unset_local_proxy; exec "$@"' sh "$REPO/src/claude_routing.sh" sh -c 'echo "${ANTHROPIC_BASE_URL-unset}"')"
[ "$got" = "unset" ]
check $? "session wrapper unsets an inherited local proxy URL"
got="$(ANTHROPIC_BASE_URL=http://example.test:1 sh -c '. "$1"; shift; claude_unset_local_proxy; exec "$@"' sh "$REPO/src/claude_routing.sh" sh -c 'echo "${ANTHROPIC_BASE_URL-unset}"')"
[ "$got" = "http://example.test:1" ]
check $? "session wrapper keeps a custom base URL"

echo
if [ "$fail" -eq 0 ]; then echo "PASS — $pass checks green"; else echo "FAIL — $fail failed, $pass passed"; exit 1; fi
