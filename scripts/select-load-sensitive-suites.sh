#!/usr/bin/env bash
# usage: select-load-sensitive-suites.sh only|serial|without <list> <receipt-dir> [<legs> <leg> <costs>] < discovered | verify <mode> <list> <receipt-dir> <selected> <to-run>
# only = listed, serial = listed `serial`, without = the rest; `only` with <legs> <leg> <costs> emits one cost-balanced leg of the listed. Bad entry: exit 3; verify exits 4 unless <to-run> is what was selected.
set -euo pipefail
MODE="${1:-}"
usage() { echo "usage: $0 only|serial|without <list> <receipt-dir> < discovered | verify only|serial|without <list> <receipt-dir> <selected> <to-run>" >&2; exit 2; }
sha() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }

if [ "$MODE" = verify ]; then
  [ "$#" -eq 6 ] || usage
  KIND="$2"; LIST="$3"; RCPT="$4/selector.$2.receipt"; SELECTED="$5"; RUN="$6"
  case "$KIND" in only|serial|without) ;; *) usage ;; esac
  fail() { echo "selector receipt check ($KIND): $*" >&2; exit 4; }
  [ -f "$RCPT" ] || fail "no receipt at $RCPT — the shared selector did not produce this leg's list"
  [ "$(sed -n 's/^list_sha256=//p' "$RCPT")" = "$(sha "$LIST")" ] || fail "$LIST changed after selection"
  [ "$(sed -n 's/^output_sha256=//p' "$RCPT")" = "$(sha "$SELECTED")" ] || fail "$SELECTED is not what the selector emitted"
  if [ "$KIND" != without ]; then
    cmp -s <(sort "$SELECTED") <(sort "$RUN") || fail "$RUN is not exactly the selected suites"
  else
    extra="$(grep -vxF -f "$SELECTED" "$RUN" || true)"
    [ -z "$extra" ] || fail "$RUN runs suites the selector did not select: $(echo "$extra" | head -3 | tr '\n' ' ')"
  fi
  exit 0
fi

LIST="${2:-}"; RDIR="${3:-}"; LEGS="${4:-1}"; LEG="${5:-1}"; COSTS="${6:-}"
case "$MODE" in only|serial|without) [ -n "$LIST" ] && [ -d "$RDIR" ] ;; *) false ;; esac || usage
ALL="$(mktemp)"; WANT="$(mktemp)"; SER="$(mktemp)"; OUT="$(mktemp)"; trap 'rm -f "$ALL" "$WANT" "$SER" "$OUT"' EXIT
cat > "$ALL"
bad="$(grep -vE '^(#|$)' "$LIST" | awk 'NF > 2 || (NF == 2 && $2 != "serial")' || true)"
[ -z "$bad" ] || { printf 'unknown tag in %s (only `serial` is allowed):\n%s\n' "$LIST" "$bad" >&2; exit 3; }
grep -vE '^(#|$)' "$LIST" | awk '{print $1}' > "$WANT" || true
grep -vE '^(#|$)' "$LIST" | awk '$2 == "serial" {print $1}' > "$SER" || true
dup="$(sort "$WANT" | uniq -d)"
[ -z "$dup" ] || { printf 'listed twice in %s:\n%s\n' "$LIST" "$dup" >&2; exit 3; }
stale="$(grep -vxF -f "$ALL" "$WANT" || true)"
[ -z "$stale" ] || { printf 'listed in %s but not discovered:\n%s\n' "$LIST" "$stale" >&2; exit 3; }
if [ "$MODE" = only ]; then
  { grep -xF -f "$WANT" "$ALL" || true; } | { grep -vxF -f "$SER" || true; } > "$OUT"
  if [ "$LEGS" -gt 1 ]; then
    bash "$(dirname "${BASH_SOURCE[0]}")/shard-by-cost.sh" "$LEGS" "$LEG" "$COSTS" < "$OUT" > "$OUT.leg" && mv "$OUT.leg" "$OUT"
  fi
  # An empty leg must fail, not run nothing and pass.
  [ -s "$OUT" ] || { echo "load leg: the selector emitted no load-sensitive suites; the list must name at least one suite without \`serial\`, or the load leg must be removed" >&2; exit 3; }
elif [ "$MODE" = serial ]; then
  grep -xF -f "$SER" "$ALL" > "$OUT" || true
  [ -s "$OUT" ] || { echo "serial leg: the selector emitted no serial suites; the list must tag at least one suite serial, or the serial leg must be removed" >&2; exit 3; }
else
  grep -vxF -f "$WANT" "$ALL" > "$OUT" || true
fi
printf 'mode=%s\nlist_sha256=%s\noutput_sha256=%s\n' "$MODE" "$(sha "$LIST")" "$(sha "$OUT")" > "$RDIR/selector.$MODE.receipt"
cat "$OUT"
