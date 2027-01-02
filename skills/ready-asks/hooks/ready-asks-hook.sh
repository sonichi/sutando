#!/bin/bash
# While switched on this runs after every tool call, so Python starts only for a turn end, a `gh pr` command,
# and otherwise once in five minutes, to read GitHub again during a long turn.
IN="$(cat)"
SKILL_DIR="$(cd "$(dirname "$0")/.." && pwd)"
case "$IN" in
  *'"Stop"'*|*"pr create"*|*"pr new"*|*"pr ready"*|*"pr edit"*|*"pr merge"*|*"pr close"*|*"pr reopen"*) ;;
  *)
    WHO="${SUTANDO_INSTANCE_ID:-core}$SKILL_DIR"
    MARK="${TMPDIR:-/tmp}/ready-asks-$UID-${WHO//[^A-Za-z0-9]/_}"
    [ -z "$(find "$MARK" -mmin -5 2>/dev/null)" ] || exit 0
    touch "$MARK" 2>/dev/null || exit 0
    ;;
esac
REPO_DIR="$(cd "$SKILL_DIR/../.." && pwd)"
. "$REPO_DIR/scripts/python-binary.sh" 2>/dev/null || exit 0
PYBIN="$(resolve_python "$REPO_DIR" 2>/dev/null)"
[ -n "$PYBIN" ] && [ -x "$PYBIN" ] || exit 0
printf '%s' "$IN" | "$PYBIN" "$SKILL_DIR/scripts/ready_asks.py" hook 2>/dev/null
exit 0
