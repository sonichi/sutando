#!/bin/bash
# While switched on this runs before every tool call, so anything but a room message leaves without starting Python.
IN="$(cat)"
case "$IN" in *room.message.send*) ;; *) exit 0 ;; esac
SKILL_DIR="$(cd "$(dirname "$0")/.." && pwd)"
REPO_DIR="$(cd "$SKILL_DIR/../.." && pwd)"
. "$REPO_DIR/scripts/python-binary.sh" 2>/dev/null || exit 0
PYBIN="$(resolve_python "$REPO_DIR" 2>/dev/null)"
[ -n "$PYBIN" ] && [ -x "$PYBIN" ] || exit 0
printf '%s' "$IN" | "$PYBIN" "$SKILL_DIR/scripts/late_date_gate.py" hook 2>/dev/null
exit 0
