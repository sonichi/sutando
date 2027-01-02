#!/bin/bash
# Version-stamp policy shared by the runtime launchers: a helper process is stamped with a
# version of the files it runs, and a launcher that finds another stamp replaces it.

# sutando_files_version <file>...: one stamp for the contents of these files.
sutando_files_version() {
  cksum "$@" | cksum | awk '{print $1 "-" $2}'
}

# sutando_ensure_core_monitor <python> <repo> <socket> <session> <out> <log> [monitor argument...]:
# one core monitor per socket, on the code on disk (files and stop rule: src/core_monitor_reload.py).
sutando_ensure_core_monitor() {
  local py="$1" repo="$2" socket="$3" session="$4" out="$5" log="$6" files f code version=""
  local list=()
  shift 6
  case "${OSTYPE:-}" in msys*|cygwin*)
    declare -F sutando_host_windows > /dev/null || . "${BASH_SOURCE[0]%/*}/host-proc.sh" ;;
  esac
  # A native Python opens these paths and starts the monitor from them.
  if declare -F sutando_host_windows > /dev/null && sutando_host_windows; then
    py="$(sutando_native_path "$py")" repo="$(sutando_native_path "$repo")" socket="$(sutando_native_path "$socket")"
    out="$(sutando_native_path "$out")" log="$(sutando_native_path "$log")"
  fi
  files="$("$py" "$repo/src/core_monitor_reload.py" files 2>/dev/null)" || files=""
  while IFS= read -r f; do
    f="${f%$'\r'}"  # Windows Python ends its lines with CRLF
    [ -z "$f" ] || list+=("$f")
  done <<< "$files"
  # A launch without cksum or awk on PATH gets no stamp, and is not ended by their absence.
  if [ "${#list[@]}" -gt 0 ] && code="$(sutando_files_version "${list[@]}" 2>/dev/null)" && [ -n "$code" ]; then
    version="${code}-a$(printf '%s\n' "$py" "$out" "$@" | cksum | awk '{print $1}')"
  fi
  # Read, stop and start happen in that one process, under the socket's lock: never started from here.
  "$py" "$repo/src/core_monitor_reload.py" ensure --socket "$socket" --session "$session" \
    --out "$out" --log "$log" --version "$version" -- \
    "$py" "$repo/src/core-input-watch.py" --socket "$socket" --session "$session" --out "$out" "$@" \
    || true
}
