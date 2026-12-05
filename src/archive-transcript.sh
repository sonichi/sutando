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

STAMP="$(date +%Y-%m-%dT%H-%M-%S)"
OUT="$DIR/$STAMP${SID:+_$SID}.jsonl"
TMP="$DIR/.$STAMP.$$.tmp"
if ! { cp "$TRANSCRIPT" "$TMP" && mv -f "$TMP" "$OUT"; }; then
  rm -f "$TMP"
  exit 6
fi
echo "archive-transcript: $TRANSCRIPT -> $OUT"

# Transcripts are append-only, so the new copy holds every older copy of this
# session: drop those (id-named, or legacy timestamp-named with the same sessionId).
[ -n "$SID" ] || exit 0
for f in "$DIR"/*.jsonl; do
  [ -f "$f" ] && [ "$f" != "$OUT" ] || continue
  case "$(basename "$f")" in
    *_"$SID".jsonl) ;;
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]-[0-9][0-9]-[0-9][0-9].jsonl)
      [ "$(session_of "$f")" = "$SID" ] || continue ;;
    *) continue ;;
  esac
  if rm -f "$f"; then
    echo "archive-transcript: removed older copy $f"
  else
    echo "✗ archive-transcript: could not remove older copy $f" >&2
  fi
done
