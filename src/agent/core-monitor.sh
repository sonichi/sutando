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
  local py="$1" repo="$2" socket="$3" session="$4" out="$5" log="$6" files f pids code version=""
  local list=() stamp=()
  shift 6
  files="$("$py" "$repo/src/core_monitor_reload.py" files 2>/dev/null)" || files=""
  while IFS= read -r f; do
    [ -z "$f" ] || list+=("$f")
  done <<< "$files"
  # A launch without cksum or awk on PATH gets no stamp, and is not ended by their absence.
  if [ "${#list[@]}" -gt 0 ] && code="$(sutando_files_version "${list[@]}" 2>/dev/null)" && [ -n "$code" ]; then
    version="${code}-a$(printf '%s\n' "$py" "$out" "$@" | cksum | awk '{print $1}')"
    stamp=(--launch-stamp "$version")
  fi
  # Socket only: a host's own copy of the monitor may spell --out differently, and one per socket is the invariant.
  if pids="$(pgrep -f "core-input-watch\.py .*--socket ${socket}( |$)" 2>/dev/null)"; then
    # No version (no runnable interpreter): nothing can be compared, so the running one stays.
    [ -n "$version" ] || return 0
    "$py" "$repo/src/core_monitor_reload.py" retire --socket "$socket" --session "$session" \
      --out "$out" --version "$version" --pids "${pids//$'\n'/ }" || return 0
  fi
  "$py" "$repo/src/core-input-watch.py" \
    --socket "$socket" --session "$session" --out "$out" \
    "$@" ${stamp[@]+"${stamp[@]}"} \
    > "$log" 2>&1 &
}
