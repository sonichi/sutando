#!/usr/bin/env bash
# Archive the conversation transcript on PreCompact.
#
# Usage: archive-transcript.sh <dest-dir> [transcript-path]
#
# Claude Code hooks pass transcript_path via stdin JSON ONLY — there is no
# $TRANSCRIPT_PATH env var, so the bare `cp "$TRANSCRIPT_PATH" ...` this
# replaces expanded empty and wrote nothing on every compaction (#3999).
set -u

DEST="${1:-}"
if [ -z "$DEST" ]; then
  echo "✗ archive-transcript: no destination directory given" >&2
  exit 2
fi

# Resolution is shared with session-handoff.sh — one reader, so a change to
# hook-payload parsing cannot land on one and miss the other (#4001 review).
__HELPER="$(cd "$(dirname "$0")" && pwd)/hook_transcript_path.sh"
if [ -f "$__HELPER" ]; then
  # shellcheck source=hook_transcript_path.sh
  . "$__HELPER"
  TRANSCRIPT="$(resolve_hook_transcript_path "${2:-}")"
else
  echo "✗ archive-transcript: hook_transcript_path.sh not found alongside this script" >&2
  exit 7
fi
unset __HELPER

# Fail LOUD. A hook's non-zero exit is not surfaced, but silence here is what
# made the original defect invisible for as long as it was.
if [ -z "$TRANSCRIPT" ]; then
  echo "✗ archive-transcript: no transcript_path on stdin and none given as \$2 — nothing archived" >&2
  exit 3
fi
if [ ! -f "$TRANSCRIPT" ]; then
  echo "✗ archive-transcript: transcript_path does not exist: $TRANSCRIPT" >&2
  exit 4
fi

mkdir -p "$DEST" || exit 5
DIR="${DEST%/}"

# Session id: the transcript's own sessionId, else its filename stem.
session_of() { head -n 50 "$1" 2>/dev/null | grep -o -m 1 '"sessionId": *"[^"]*"' | sed 's/.*"\([^"]*\)"$/\1/'; }
SID="$(session_of "$TRANSCRIPT")"
[ -n "$SID" ] || SID="$(basename "$TRANSCRIPT" .jsonl)"
case "$SID" in *[!A-Za-z0-9._-]*) SID="" ;; esac

# True when file $2 begins with every byte of file $1.
contains_prefix() {
  local n m
  n="$(wc -c < "$1" | tr -d ' ')"; m="$(wc -c < "$2" | tr -d ' ')"
  [ -n "$n" ] && [ -n "$m" ] && [ "$m" -ge "$n" ] && head -c "$n" "$2" | cmp -s - "$1"
}

# One archiver per session at a time; without the lock, write but delete nothing.
# A held lock is never taken over: its holder may still be writing.
LOCK=""
if [ -n "$SID" ]; then
  L="$DIR/.archive-lock-$SID"
  for _ in $(seq 1 25); do
    if mkdir "$L" 2>/dev/null; then LOCK="$L"; break; fi
    sleep 0.2
  done
  [ -n "$LOCK" ] && trap 'rmdir "$LOCK" 2>/dev/null' EXIT
fi

STAMP="$(date +%Y-%m-%dT%H-%M-%S)"
TMP="$DIR/.$STAMP.$$.tmp"
cp "$TRANSCRIPT" "$TMP" || { rm -f "$TMP"; exit 6; }
OUT="$DIR/$STAMP${SID:+_$SID}.jsonl"
placed=""
for i in $(seq 1 1000); do
  if [ -n "$LOCK" ] && [ -e "$OUT" ] && contains_prefix "$OUT" "$TMP"; then
    mv -f "$TMP" "$OUT" && placed=1
    break
  fi
  # A hard link fails if the name exists, so a fresh name is claimed atomically.
  if ln "$TMP" "$OUT" 2>/dev/null; then placed=1; break; fi
  [ -e "$OUT" ] || break
  OUT="$DIR/$STAMP-$i${SID:+_$SID}.jsonl"
done
rm -f "$TMP"
[ -n "$placed" ] || exit 6
echo "archive-transcript: $TRANSCRIPT -> $OUT"

# Drop older copies of this session (exact id, or legacy timestamp-only name with
# the same sessionId) only when the new copy begins with all of their bytes.
if [ -z "$LOCK" ]; then
  [ -n "$SID" ] && echo "✗ archive-transcript: lock held, older copies kept: $DIR/.archive-lock-$SID" >&2
  exit 0
fi
TS_RE='^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}(-[0-9]+)?'
for f in "$DIR"/*.jsonl; do
  [ -f "$f" ] && [ "$f" != "$OUT" ] || continue
  base="$(basename "$f" .jsonl)"
  if [[ "$base" =~ ${TS_RE}_(.*)$ ]]; then
    [ "${BASH_REMATCH[2]}" = "$SID" ] || continue
  elif [[ "$base" =~ ${TS_RE}$ ]]; then
    [ "$(session_of "$f")" = "$SID" ] || continue
  else
    continue
  fi
  contains_prefix "$f" "$OUT" || continue
  if rm -f "$f"; then
    echo "archive-transcript: removed older copy $f"
  else
    echo "✗ archive-transcript: could not remove older copy $f" >&2
  fi
done
