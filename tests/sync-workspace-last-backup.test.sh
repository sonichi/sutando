#!/usr/bin/env bash
# sync-workspace: each backup run leaves its own record for the health check, and an owner alert that could not be queued is tried again.
# Run: bash tests/sync-workspace-last-backup.test.sh
# shellcheck source=lib/sync-workspace-harness.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-harness.sh"
# shellcheck source=lib/sync-workspace-hosts.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-hosts.sh"

_two_hosts lb "$PUB_REPO"
rec="$T_A/.git/sutando-last-backup"
field() { cut -d' ' -f"$1" "$rec" 2>/dev/null || true; }
run() { rc=0; env "${t_a[@]}" "$@" >/dev/null 2>&1 || rc=$?; }
push() { run "$@" bash "$SYNC" --vault-url "$T_VAULT" --push-only; }
present() { [ -e "$1" ] && echo present || echo absent; }

echo "==== the record ===="
run bash "$SYNC" --vault-url "$T_VAULT" --pull-only
assert_eq "a pull alone is no backup run" "absent" "$(present "$rec")"
run bash "$SYNC" --vault-url "$T_VAULT" --dry-run --push-only
assert_eq "nor is a dry run" "absent" "$(present "$rec")"
before="$(date +%s)"; run bash "$SYNC" --vault-url "$T_VAULT"
assert_eq "the default sync ends with 0" "0 0" "$rc $(field 2)"
assert_eq "it has one line of three fields" "1 3" "$(wc -l < "$rec" | tr -d ' ') $(wc -w < "$rec" | tr -d ' ')"
assert_eq "start and clean end are this run's" "yes" "$([ "$(field 1)" -ge "$before" ] && [ "$(field 3)" -ge "$(field 1)" ] && echo yes || echo no)"

echo "1000 0 1000" > "$rec"; rm "$T_A/notes/a.md"; echo keep > "$T_A/notes/two.md"; push
assert_eq "a clean --push-only moves both times" "yes" "$([ "$rc" = 0 ] && [ "$(field 1)" -ge "$before" ] && [ "$(field 3)" -ge "$before" ] && echo yes || echo no)"
rm "$T_A/notes/two.md"; echo x > "$T_A/notes/three.md"; push; rm "$T_A/notes/three.md"
echo "1000 0 1000" > "$rec"
push SUTANDO_SYNC_MAX_DELETE=0
assert_eq "a refused one keeps the last clean end and says how it ended" "1 1 1000 yes" "$rc $(field 2) $(field 3) $([ "$(field 1)" -ge "$before" ] && echo yes || echo no)"
mkdir -p "$T_ROOT/bin"
: > "$rec"; push SUTANDO_SYNC_MAX_DELETE=0
assert_eq "an empty record is started over" "3" "$(wc -w < "$rec" | tr -d ' ')"
printf '#!/bin/sh\ncase " $* " in *" diff "*) cat "%s" > "%s/seen" ;; esac\nexec "%s" "$@"\n' "$rec" "$T_ROOT" "$(command -v git)" > "$T_ROOT/bin/git"
chmod +x "$T_ROOT/bin/git"; push PATH="$T_ROOT/bin:$PATH" SUTANDO_SYNC_MAX_DELETE=0
assert_eq "during a run the record says running" "running" "$(cut -d' ' -f2 "$T_ROOT/seen")"

echo "==== the alert ===="
alerted="$T_A/.git/sutando-push-alerted"
push SUTANDO_FORCE_SYNC=1 SUTANDO_SYNC_MAX_DELETE=0; assert_eq "a push that works clears the streak" "0 absent" "$rc $(present "$T_A/.git/sutando-push-failures")"
echo 1 > "$T_A/notes/n.md"; push; rm "$T_A/notes/n.md"; n=$(_alerts_a)
for _i in 1 2; do push SUTANDO_SYNC_MAX_DELETE=0; done
push SUTANDO_SYNC_MAX_DELETE=0 T46_PUBLISH_FAIL=1; push SUTANDO_SYNC_MAX_DELETE=0 T46_PUBLISH_FAIL=1
assert_eq "an alert that could not be queued is not counted as sent" "$n absent" "$(_alerts_a) $(present "$alerted")"
push SUTANDO_SYNC_MAX_DELETE=0
assert_eq "the next failure queues it" "$((n + 1)) present" "$(_alerts_a) $(present "$alerted")"
push SUTANDO_SYNC_MAX_DELETE=0
assert_eq "and it is sent once per streak" "$((n + 1))" "$(_alerts_a)"
push SUTANDO_FORCE_SYNC=1 SUTANDO_SYNC_MAX_DELETE=0
assert_eq "a push that works ends the streak" "absent" "$(present "$alerted")"

echo "==== uninstall names the cron list entry ===="
F="$TEST_ROOT/inst"; mkdir -p "$F/repo/scripts" "$F/bin" "$F/home/Library/LaunchAgents" "$F/ws/hosts/me"
cp "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/scripts/install-workspace-sync.sh" "$F/repo/scripts/"; : > "$F/repo/scripts/sync-workspace.sh"
printf '#!/bin/sh\n[ "$1" = workspace ] && echo "%s/ws" || echo me\n' "$F" > "$F/repo/scripts/sutando-config.sh"
printf '#!/bin/sh\nexit 0\n' > "$F/bin/launchctl"; printf '#!/bin/sh\n[ "$1" = -l ] || cat >/dev/null\n' > "$F/bin/crontab"
printf '#!/bin/sh\necho "$FAKE_OS"\n' > "$F/bin/uname"; chmod +x "$F"/bin/*
uninstall() { env HOME="$F/home" PATH="$F/bin:$PATH" FAKE_OS="$1" bash "$F/repo/scripts/install-workspace-sync.sh" --uninstall 2>&1 | grep -c "$2" || true; }
list="$F/ws/hosts/me/crons.json"
for os in Darwin Linux; do
  rm -f "$list"; assert_eq "$os: no cron list, no note" "0" "$(uninstall "$os" 'backups')"
  echo '[{"name": "sync-workspace", "cron": "*/30 * * * *"}]' > "$list"
  assert_eq "$os: an entry left in place is named" "1" "$(uninstall "$os" 'backups can go on')"
  echo '[{"name": "sync-workspace", "disabled": true}, {"name": "other"}]' > "$list"
  assert_eq "$os: a paused or other entry is not" "0" "$(uninstall "$os" 'backups')"
  echo '{' > "$list"; assert_eq "$os: an unreadable list says so" "1" "$(uninstall "$os" 'could not read')"
done

echo "Total: $((pass+fail)) — pass: $pass, fail: $fail"
SWH_DONE=1
exit $fail
