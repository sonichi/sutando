#!/usr/bin/env bash
# Tests for src/archive-transcript.sh — the SCRIPT, not its registration.
#
# The registration tests assert the installer writes the right command string.
# Nothing exercised the script itself, and that is the half where a silent
# regression looks exactly like the defect this replaces: the original
# `cp "$TRANSCRIPT_PATH" …` also "passed" every registration check while
# archiving nothing on every compaction (#3999). So each exit path gets an arm,
# and two arms are POSITIVE — an all-red suite reads as vigilance when it is
# really a broken harness.
#
# Fixture paths contain spaces on purpose: this host's real install lives under
# "Library/Application Support/…", which is where unquoted expansions die.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/../src/archive-transcript.sh"

pass=0; fail=0
ok() {  # ok <name> <condition-rc>
    if [ "$2" = 0 ]; then echo "ok   $1"; pass=$((pass+1))
    else echo "FAIL $1"; fail=$((fail+1)); fi
}

ROOT="$(mktemp -d "${TMPDIR:-/tmp}/archive transcript test.XXXXXX")"
SRC="$ROOT/src"; mkdir -p "$SRC"
cp "$SCRIPT" "$SRC/archive-transcript.sh"
cp "$HERE/../src/hook_transcript_path.sh" "$SRC/hook_transcript_path.sh"
TRANSCRIPT="$ROOT/a transcript.jsonl"
printf '{"type":"user"}\n' > "$TRANSCRIPT"

run() {  # run <dest> [explicit] ; feeds $STDIN_JSON when set
    if [ -n "${STDIN_JSON:-}" ]; then
        printf '%s' "$STDIN_JSON" | bash "$SRC/archive-transcript.sh" "$@" 2>&1
    else
        bash "$SRC/archive-transcript.sh" "$@" </dev/null 2>&1
    fi
}

# --- POSITIVE: stdin JSON, the shape a real PreCompact hook sends ------------
D="$ROOT/dest stdin"
STDIN_JSON="$(printf '{"transcript_path":"%s"}' "$TRANSCRIPT")" run "$D" >/dev/null
ok "exit 0: stdin transcript_path archives" $?
ok "exit 0: exactly one file landed" \
   "$([ "$(ls "$D" 2>/dev/null | wc -l | tr -d ' ')" = 1 ] && echo 0 || echo 1)"
ok "exit 0: archived bytes match the source" \
   "$(cmp -s "$TRANSCRIPT" "$D/$(ls "$D")" && echo 0 || echo 1)"

# --- POSITIVE: explicit $2 (manual invocation), stdin never read ------------
D2="$ROOT/dest explicit"
STDIN_JSON="" run "$D2" "$TRANSCRIPT" >/dev/null
ok "exit 0: explicit \$2 archives with no stdin" $?

# --- explicit $2 WINS over stdin, and does not consume it -------------------
OTHER="$ROOT/other transcript.jsonl"; printf 'other\n' > "$OTHER"
D3="$ROOT/dest precedence"
STDIN_JSON="$(printf '{"transcript_path":"%s"}' "$TRANSCRIPT")" run "$D3" "$OTHER" >/dev/null
ok "precedence: explicit \$2 beats stdin JSON" \
   "$(cmp -s "$OTHER" "$D3/$(ls "$D3")" && echo 0 || echo 1)"

# --- exit 2: no destination -------------------------------------------------
STDIN_JSON="" run >/dev/null; ok "exit 2: no destination directory" \
   "$([ $? = 2 ] && echo 0 || echo 1)"

# --- exit 3: nothing on stdin and no $2 (the #3999 shape) -------------------
out="$(STDIN_JSON="" run "$ROOT/dest none")"; rc=$?
ok "exit 3: no transcript_path anywhere" "$([ $rc = 3 ] && echo 0 || echo 1)"
printf '%s' "$out" | grep -q "nothing archived"
ok "exit 3: says so on stderr rather than failing silently" $?

# --- exit 3: stdin JSON present but transcript_path absent/null -------------
STDIN_JSON='{"session_id":"x"}' run "$ROOT/dest nullpath" >/dev/null
ok "exit 3: JSON without transcript_path" "$([ $? = 3 ] && echo 0 || echo 1)"

# --- exit 4: path resolves but the file is gone -----------------------------
STDIN_JSON="$(printf '{"transcript_path":"%s"}' "$ROOT/absent.jsonl")" \
  run "$ROOT/dest missing" >/dev/null
ok "exit 4: transcript_path does not exist" "$([ $? = 4 ] && echo 0 || echo 1)"

# --- exit 7: the shared resolver is absent ----------------------------------
# Guards the extraction itself: without this, a missing helper would leave
# TRANSCRIPT empty and the script would report exit 3 — "no transcript_path",
# which is a TRUE statement about a WRONG cause and sends the reader hunting a
# hook payload that was fine.
mv "$SRC/hook_transcript_path.sh" "$SRC/hook_transcript_path.sh.hidden"
STDIN_JSON="$(printf '{"transcript_path":"%s"}' "$TRANSCRIPT")" \
  run "$ROOT/dest nohelper" >/dev/null
ok "exit 7: missing hook_transcript_path.sh is distinct from exit 3" \
   "$([ $? = 7 ] && echo 0 || echo 1)"
mv "$SRC/hook_transcript_path.sh.hidden" "$SRC/hook_transcript_path.sh"

# --- retention: one archived copy per session -------------------------------
R="$ROOT/dest retention"; mkdir -p "$R"
SA="$ROOT/sess-aaa.jsonl"; SB="$ROOT/sess-bbb.jsonl"
printf '{"type":"summary"}\n{"sessionId":"sess-aaa","n":1}\n' > "$SA"
printf '{"sessionId":"sess-bbb"}\n' > "$SB"
cp "$SA" "$R/2026-01-01T00-00-00.jsonl"  # an earlier snapshot of the same session
printf 'not a transcript\n' > "$R/notes.jsonl"
STDIN_JSON="" run "$R" "$SB" >/dev/null
printf '{"sessionId":"sess-bbb","legacy":1}\n' > "$R/2026-01-01T00-00-01.jsonl"
STDIN_JSON="" run "$R" "$SA" >/dev/null
sleep 1
printf '{"sessionId":"sess-aaa","n":2}\n' >> "$SA"
STDIN_JSON="" run "$R" "$SA" >/dev/null
ok "retention: second archive of a session exits 0" $?
a_copies="$(ls "$R" | grep -c '_sess-aaa\.jsonl$')"
ok "retention: one copy of the session remains" "$([ "$a_copies" = 1 ] && echo 0 || echo 1)"
ok "retention: the remaining copy is the newer, larger one" \
   "$(cmp -s "$SA" "$R/$(ls "$R" | grep '_sess-aaa\.jsonl$')" && echo 0 || echo 1)"
ok "retention: legacy timestamp-named copy of the session removed" \
   "$([ ! -e "$R/2026-01-01T00-00-00.jsonl" ] && echo 0 || echo 1)"
ok "retention: other session's copy untouched" \
   "$([ "$(ls "$R" | grep -c '_sess-bbb\.jsonl$')" = 1 ] && echo 0 || echo 1)"
ok "retention: other session's legacy copy untouched" \
   "$([ -e "$R/2026-01-01T00-00-01.jsonl" ] && echo 0 || echo 1)"
ok "retention: unrelated file untouched" "$([ -e "$R/notes.jsonl" ] && echo 0 || echo 1)"
ok "retention: no temp file left behind" \
   "$([ -z "$(ls -A "$R" | grep '\.tmp$')" ] && echo 0 || echo 1)"

# --- retention: an id that ends another id never matches it -----------------
O="$ROOT/dest overlap"; mkdir -p "$O"
SW="$ROOT/sw.jsonl"; W="$ROOT/w.jsonl"
printf '{"sessionId":"session_work"}\n' > "$SW"
printf '{"sessionId":"work"}\n' > "$W"
STDIN_JSON="" run "$O" "$SW" >/dev/null
STDIN_JSON="" run "$O" "$W" >/dev/null
printf '{"more":1}\n' >> "$W"
STDIN_JSON="" run "$O" "$W" >/dev/null
ok "overlap: archiving 'work' keeps the only copy of 'session_work'" \
   "$([ "$(ls "$O" | grep -c '_session_work\.jsonl$')" = 1 ] && echo 0 || echo 1)"
ok "overlap: 'work' itself still keeps one copy" \
   "$([ "$(ls "$O" | grep -E -c '[0-9]_work\.jsonl$')" = 1 ] && echo 0 || echo 1)"

# --- retention: a shorter snapshot never replaces a longer archive ----------
S="$ROOT/dest shorter"; mkdir -p "$S"
LONG="$ROOT/long.jsonl"
printf '{"sessionId":"sess-s"}\n{"n":1}\n{"n":2}\n' > "$LONG"
STDIN_JSON="" run "$S" "$LONG" >/dev/null
long_copy="$S/$(ls "$S")"; cp "$long_copy" "$ROOT/long.expected"
printf '{"sessionId":"sess-s"}\n' > "$LONG"
STDIN_JSON="" run "$S" "$LONG" >/dev/null
ok "shorter: the longer archive survives byte-for-byte" \
   "$(cmp -s "$long_copy" "$ROOT/long.expected" && echo 0 || echo 1)"
ok "shorter: the shorter snapshot is kept beside it" \
   "$([ "$(ls "$S" | wc -l | tr -d ' ')" = 2 ] && echo 0 || echo 1)"

# --- same-second name collision with different content loses nothing --------
C="$ROOT/dest collision"; mkdir -p "$C"
CT="$ROOT/coll.jsonl"; printf '{"sessionId":"sess-c"}\n{"new":1}\n' > "$CT"
for s in $(python3 -c 'import datetime as d;n=d.datetime.now();print(" ".join((n+d.timedelta(seconds=i)).strftime("%Y-%m-%dT%H-%M-%S") for i in range(4)))'); do
    printf '{"sessionId":"sess-c"}\n{"other":1}\n' > "$C/${s}_sess-c.jsonl"
done
STDIN_JSON="" run "$C" "$CT" >/dev/null
ok "collision: every pre-existing same-name copy is intact" \
   "$([ "$(grep -l '"other"' "$C"/*.jsonl | wc -l | tr -d ' ')" = 4 ] && echo 0 || echo 1)"
ok "collision: the new snapshot landed under its own name" \
   "$([ "$(grep -l '"new"' "$C"/*.jsonl | wc -l | tr -d ' ')" = 1 ] && echo 0 || echo 1)"
ok "collision: no lock directory left behind" \
   "$([ -z "$(ls -A "$C" "$O" "$S" "$R" | grep archive-lock)" ] && echo 0 || echo 1)"

# --- concurrent unlocked writers on one name: every copy survives -----------
# No sessionId and a filename with a space leave no id, hence no lock.
P="$ROOT/dest concurrent"; mkdir -p "$P"
for n in 1 2 3 4 5 6 7 8; do printf '{"writer":%s}\n' "$n" > "$ROOT/conc $n.jsonl"; done
for n in 1 2 3 4 5 6 7 8; do STDIN_JSON="" run "$P" "$ROOT/conc $n.jsonl" >/dev/null & done
wait
ok "concurrent: all 8 unlocked writers' copies survive" \
   "$([ "$(cat "$P"/*.jsonl | sort -u | wc -l | tr -d ' ')" = 8 ] && echo 0 || echo 1)"
ok "concurrent: no temp file left behind" \
   "$([ -z "$(ls -A "$P" | grep '\.tmp$')" ] && echo 0 || echo 1)"

# --- a held lock, however old, is never taken over --------------------------
H="$ROOT/dest heldlock"; mkdir -p "$H"
HT="$ROOT/held.jsonl"; printf '{"sessionId":"sess-h"}\n' > "$HT"
STDIN_JSON="" run "$H" "$HT" >/dev/null
first="$H/$(ls "$H")"
mkdir "$H/.archive-lock-sess-h"; touch -t 202001010000 "$H/.archive-lock-sess-h"
printf '{"n":2}\n' >> "$HT"; sleep 1
held_out="$(STDIN_JSON="" run "$H" "$HT")"
ok "held lock: the writer without the lock still exits 0" $?
printf '%s' "$held_out" | grep -q "lock held, older copies kept: .*/.archive-lock-sess-h"
ok "held lock: skipped cleanup warns with the lock path" $?
ok "held lock: the earlier copy survives" "$([ -f "$first" ] && echo 0 || echo 1)"
ok "held lock: the new copy landed beside it" \
   "$([ "$(ls "$H" | wc -l | tr -d ' ')" = 2 ] && echo 0 || echo 1)"
ok "held lock: the old lock was not taken over" \
   "$([ -d "$H/.archive-lock-sess-h" ] && echo 0 || echo 1)"

rm -rf "$ROOT"
echo "---"
if [ "$fail" -gt 0 ]; then
    echo "FAILED — $fail of $((pass+fail)) checks"; exit 1
fi
echo "PASS — archive-transcript ($pass checks)"
