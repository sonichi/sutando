#!/usr/bin/env bash
# Sourced: a taller tmux window while one line is typed and confirmed. Reads TMUX_SOCKET, TARGET and POLL_INTERVAL.

# The CLI lays the composer box out inside the window; a tall prompt on a short window
# runs off the screen, unseen. Grow the window for a paste and its confirmation, then put it back.
# resize-window also pins the window's window-size option to manual; the option is put back too.
WINDOW_GROWN=0; WINDOW_ROWS=""; WINDOW_SIZE_OPT=""
grow_window() {
  [ "$WINDOW_GROWN" = 1 ] && return 0
  WINDOW_ROWS="$(tmux -S "$TMUX_SOCKET" display-message -p -t "$TARGET" '#{window_height}' 2>/dev/null)"
  case "$WINDOW_ROWS" in ''|*[!0-9]*) return 1 ;; esac
  WINDOW_SIZE_OPT="$(tmux -S "$TMUX_SOCKET" show-window-options -t "$TARGET" -v window-size 2>/dev/null)"
  tmux -S "$TMUX_SOCKET" resize-window -t "$TARGET" -y $((WINDOW_ROWS + $1)) 2>/dev/null || return 1
  WINDOW_GROWN=1
  sleep "$POLL_INTERVAL"
}
restore_window() {
  [ "$WINDOW_GROWN" = 1 ] || return 0
  tmux -S "$TMUX_SOCKET" resize-window -t "$TARGET" -y "$WINDOW_ROWS" 2>/dev/null
  if [ -n "$WINDOW_SIZE_OPT" ]; then
    tmux -S "$TMUX_SOCKET" set-window-option -t "$TARGET" window-size "$WINDOW_SIZE_OPT" 2>/dev/null
  else
    tmux -S "$TMUX_SOCKET" set-window-option -t "$TARGET" -u window-size 2>/dev/null
  fi
  WINDOW_GROWN=0
}
# Rows a prompt needs beyond the window: its own wrapped rows at the narrowest sane pane, plus frame.
rows_for() { printf '%s' $(( ${#1} / 40 + 12 )); }

# rows_short <prompt>: the rows the window lacks to show the whole box with this prompt, 0 when it is tall enough or
# tmux did not say. Codex gives its box only a part of a small window, so twice the wrapped rows and a margin.
rows_short() {
  local size cols rows need
  size="$(tmux -S "$TMUX_SOCKET" display-message -p -t "$TARGET" '#{window_width} #{window_height}' 2>/dev/null)"
  cols="${size% *}"; rows="${size#* }"
  case "$cols$rows" in ''|*[!0-9]*) printf 0; return ;; esac
  [ "$cols" -gt 10 ] || cols=10
  need=$(( 2 * (${#1} / (cols - 8) + 1) + 12 - rows ))
  [ "$need" -gt 0 ] || need=0
  printf '%s' "$need"
}
