#!/usr/bin/env bash
# On Windows the line lock and the restart guard are held by a helper process, and behave as a held file does.
set -uo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
case "${OSTYPE:-}" in msys*|cygwin*) ;; *) echo "skipped: Windows only"; exit 0 ;; esac
pass=0; fail=0
check() { if [ "$1" = "0" ]; then echo "  ok  $2"; pass=$((pass+1)); else echo "  FAIL $2 -- ${3:-}"; fail=$((fail+1)); fi; }
TMP="$(cd "$(mktemp -d)" && pwd -P)"
export REPO="$SRC"
# shellcheck source=/dev/null
source "$SRC/scripts/python-binary.sh"
PY="$(resolve_python "$SRC")"
[ -n "$PY" ]; check $? "a Python is found"
other() { bash -c ". '$SRC/src/line-lock.sh'; turn_unsettled() { return 1; }; hold_line '$PY' '$TMP/sock' core $1; rc=\$?; drop_line; exit \$rc"; }
python_sees() { "$PY" -c "
import sys; sys.path.insert(0, sys.argv[1]); import tmux_pane_keys as k
with k.line_lock_path(sys.argv[2], 'core').open('ab') as f: sys.exit(0 if k.wait_line(f.fileno(), 0.3) else 3)" "$SRC/src" "$TMP/sock"; }

# shellcheck source=/dev/null
source "$SRC/src/line-lock.sh"
turn_unsettled() { return 1; }   # no person's turn: the multiplexer is not asked

hold_line "$PY" "$TMP/sock" "=core" 5; check $? "the line is taken"
other 1; [ $? = 1 ]; check $? "a second shell is refused while it is held"
python_sees; [ $? = 3 ]; check $? "a Python-side taker finds it held"
drop_line; check $? "it is dropped"
other 1; check $? "a second shell takes it after the drop"
python_sees; check $? "a Python-side taker takes it after the drop"
drop_line; check $? "dropping with none held does nothing"

noisy="$TMP/noisy.sh"; printf '#!/bin/bash\necho welcome; echo held-up\nexec "%s" "$@"\n' "$PY" > "$noisy"; chmod +x "$noisy"
hold_line "$noisy" "$TMP/sock" core 5; check $? "a Python that prints something first still holds the line"
other 1; [ $? = 1 ]; check $? "and it is really held"
drop_line; other 1; check $? "and free after the drop"
take_lock_by_helper "$PY" "$TMP/no/such/folder/lock" 1; [ $? = 76 ]; check $? "a lock file that can't be opened is no busy lock"

mute="$TMP/mute.sh"; printf '#!/bin/bash\nexec >&- <&-; trap "" TERM; while :; do sleep 1; done\n' > "$mute"; chmod +x "$mute"
at=$SECONDS; take_lock_by_helper "$mute" "$TMP/l" 1; [ $? = 76 ] && [ $((SECONDS - at)) -lt 20 ]; check $? "a helper that closes its output and won't end is stopped"
chatty="$TMP/chatty.sh"; printf '#!/bin/bash\nwhile echo noise; do sleep 0.2; done\n' > "$chatty"; chmod +x "$chatty"
at=$SECONDS; take_lock_by_helper "$chatty" "$TMP/l" -25; [ $? = 76 ] && [ $((SECONDS - at)) -lt 25 ]; check $? "one that never stops talking is given up on"

bash -c ". '$SRC/src/line-lock.sh'; turn_unsettled() { return 1; }; hold_line '$PY' '$TMP/sock' core 5 && kill -9 \$\$" 2>/dev/null
other 5; check $? "a holder killed with the lock held leaves it free"

turn_unsettled() { return 0; }   # a person's turn left a mark
settle_py="$TMP/settle.sh"; printf '#!/bin/bash\n[ "$2" = settle-line ] && { printf left-text; exit 75; }\nexec "%s" "$@"\n' "$PY" > "$settle_py"; chmod +x "$settle_py"
hold_line "$settle_py" "$TMP/sock" core 5; rc=$?
[ "$rc" = 75 ] && [ "$LINE_NOTE" = left-text ]; check $? "unsent text a person left is reported as 75 with its note" "rc=$rc note=$LINE_NOTE"
turn_unsettled() { return 1; }
other 1; check $? "and the line is not kept after that refusal"

# shellcheck source=/dev/null
source "$SRC/src/agent/restart-lock.sh"
out="$(restart_lock_guarded "$TMP/gr.lock" echo ran)"; rc=$?
[ "$rc" = 0 ] && [ "$out" = ran ]; check $? "the restart guard runs its command" "rc=$rc out=$out"
restart_lock_guarded "$TMP/gr.lock" false; [ $? = 1 ]; check $? "and returns the command's status"
out="$(restart_lock_guarded "$TMP/gr.lock" bash -c "REPO='$SRC'; . '$SRC/src/agent/restart-lock.sh'; GR_GUARD_WAIT_S=1 restart_lock_guarded '$TMP/gr.lock' echo ran-twice; echo rc=\$?")"
[ "$out" = "rc=75" ]; check $? "a second guard is refused with 75 while the first runs" "$out"
mkdir -p "$TMP/gr.lock"; echo r1 > "$TMP/gr.lock/rid"
release_restart_lock "$TMP/gr.lock" r2; [ -d "$TMP/gr.lock" ]; check $? "a lock naming another restart is left"
release_restart_lock "$TMP/gr.lock" r1; [ ! -e "$TMP/gr.lock" ]; check $? "a lock naming this restart is removed"

echo "$pass passed, $fail failed"
[ "$fail" = 0 ]
