#!/bin/bash
# Sutando context drop — triggered by macOS hotkey via Automator Quick Action.
#
# What it does:
#   1. Gets currently selected text OR image from clipboard
#   2. Writes text to context-drop.txt, images to context-drop-image.png
#   3. If a file is selected in Finder, captures its path
#   4. The cron loop picks it up next pass and processes it
#
# Setup:
#   1. Open Automator → New → Quick Action
#   2. Set "Workflow receives" = "no input" in "any application"
#   3. Add action: "Run Shell Script" → point to this file
#   4. Save as "Sutando: Drop Context"
#   5. System Settings → Keyboard → Keyboard Shortcuts → Services
#      → assign a shortcut

WORKSPACE="$(cd "$(dirname "$0")/.." && pwd)"
DROP_FILE="$WORKSPACE/context-drop.txt"
DROP_IMAGE="$WORKSPACE/tasks/image-$(date +%s%3N).png"
LOG_FILE="$WORKSPACE/logs/context-drop.log"

TIMESTAMP=$(date '+%Y-%m-%d %H:%M:%S')

# A vault command is removed before a word is written anywhere; what cannot be cleaned is not passed on.
. "$WORKSPACE/scripts/python-binary.sh" 2>/dev/null
PY="$(resolve_python "$WORKSPACE" 2>/dev/null)"
# Fails when the text could not be checked, after five seconds at most (macOS has no `timeout`).
# Only the cleaned text goes into the temp file.
clean_vault() {
  local out pid checked tries=0
  out=$(mktemp) || return 1
  printf '%s' "$1" | "${PY:-false}" "$WORKSPACE/src/task_body_guard.py" clean-vault > "$out" 2>/dev/null &
  pid=$!
  while kill -0 "$pid" 2>/dev/null && [ $tries -lt 100 ]; do sleep 0.05; tries=$((tries + 1)); done
  kill -9 "$pid" 2>/dev/null
  wait "$pid" 2>/dev/null
  checked=$?
  [ $checked -eq 0 ] && cat "$out"
  rm -f "$out"
  return $checked
}
not_passed_on() {
  echo "[$TIMESTAMP] not passed on: could not be checked for a vault command" >> "$LOG_FILE"
  bash "$(dirname "$0")/macos-notify.sh" "I couldn't check this for a vault command, so I didn't pass it on. Please drop it again."
  exit 0
}

# --- Check for Finder file selection FIRST (before clipboard) ---
# Always check Finder selection regardless of frontmost app
# (Automator may steal focus before script runs).
# Returns newline-separated POSIX paths for ALL selected items (not just first).
FINDER_FILES=$(osascript -e '
tell application "Finder"
  try
    set sel to selection
    set out to ""
    repeat with anItem in sel
      set out to out & POSIX path of (anItem as alias) & linefeed
    end repeat
    return out
  on error
    return ""
  end try
end tell
' 2>/dev/null)

# Filter to existing files; count valid ones.
VALID_FILES=()
while IFS= read -r f; do
  if [ -n "$f" ] && [ -e "$f" ]; then
    VALID_FILES+=("$f")
  fi
done <<< "$FINDER_FILES"
# The paths as they may be written, cleaned as one text: the name of the next file may be the value.
SHOWN=()
if [ ${#VALID_FILES[@]} -gt 0 ]; then
  CLEANED=$(clean_vault "$(printf '%s\n' "${VALID_FILES[@]}")") || not_passed_on
  while IFS= read -r f; do SHOWN+=("$f"); done <<< "$CLEANED"
fi

if [ ${#VALID_FILES[@]} -eq 1 ]; then
  FINDER_FILE="${SHOWN[0]}"
  cat > "$DROP_FILE" << EOF
timestamp: $TIMESTAMP
type: file
path: $FINDER_FILE
---
[File selected in Finder: $FINDER_FILE]
EOF
  echo "[$TIMESTAMP] Dropped: file ($FINDER_FILE)" >> "$LOG_FILE"
  # The last part of a path that held a command may be the value.
  if [ "$FINDER_FILE" = "${VALID_FILES[0]}" ]; then NOTICE="File dropped: $(basename "$FINDER_FILE")"; else NOTICE="File dropped"; fi
  bash "$(dirname "$0")/macos-notify.sh" "$NOTICE"
  exit 0
elif [ ${#VALID_FILES[@]} -gt 1 ]; then
  # Emit JSON-array on the `paths:` line so a path with spaces or colons
  # parses unambiguously (no YAML lib needed downstream).
  PATHS_JSON=$(printf '%s\n' "${SHOWN[@]}" | python3 -c 'import sys,json; print(json.dumps([l.rstrip("\n") for l in sys.stdin]))')
  HUMAN_LIST=""
  for f in "${SHOWN[@]}"; do
    HUMAN_LIST+="  - $f"$'\n'
  done
  HUMAN_LIST="${HUMAN_LIST%$'\n'}"
  cat > "$DROP_FILE" << EOF
timestamp: $TIMESTAMP
type: files
paths: $PATHS_JSON
---
[Files selected in Finder: ${#VALID_FILES[@]} files]
$HUMAN_LIST
EOF
  echo "[$TIMESTAMP] Dropped: ${#VALID_FILES[@]} files" >> "$LOG_FILE"
  bash "$(dirname "$0")/macos-notify.sh" "${#VALID_FILES[@]} files dropped"
  exit 0
fi

# --- Check for image in clipboard ---
HAS_IMAGE=$(osascript -e '
try
  set theClip to the clipboard as «class PNGf»
  return "yes"
on error
  return "no"
end try
' 2>/dev/null)

if [ "$HAS_IMAGE" = "yes" ]; then
  osascript -e '
  set theFile to POSIX file "'"$DROP_IMAGE"'"
  set theData to the clipboard as «class PNGf»
  set fileRef to open for access theFile with write permission
  set eof fileRef to 0
  write theData to fileRef
  close access fileRef
  ' 2>/dev/null

  if [ -f "$DROP_IMAGE" ]; then
    cat > "$DROP_FILE" << EOF
timestamp: $TIMESTAMP
type: image
path: $DROP_IMAGE
---
[Image dropped from clipboard]
EOF
    echo "[$TIMESTAMP] Dropped: image ($(wc -c < "$DROP_IMAGE") bytes)" >> "$LOG_FILE"
    bash "$(dirname "$0")/macos-notify.sh" "Image dropped — processing next pass"
    exit 0
  fi
fi

# --- Fall back to text selection ---
OLD_CLIPBOARD=$(pbpaste 2>/dev/null)

# Method 1: Accessibility API (works in apps that block simulated keystrokes like Discord)
SELECTED=$(osascript -e '
tell application "System Events"
  try
    set frontApp to name of first application process whose frontmost is true
    tell process frontApp
      set selectedText to value of attribute "AXSelectedText" of (first text area whose focused is true)
      return selectedText
    end tell
  on error
    return ""
  end try
end tell
' 2>/dev/null)

# Method 2: Simulated Cmd+C (fallback for apps where AX doesn't work)
if [ -z "$SELECTED" ]; then
  osascript -e 'tell application "System Events" to keystroke "c" using command down'
  sleep 0.3
  SELECTED=$(pbpaste 2>/dev/null)
  # If clipboard didn't change, nothing was copied
  if [ "$SELECTED" = "$OLD_CLIPBOARD" ]; then
    SELECTED=""
  fi
fi

if [ -z "$SELECTED" ]; then
  echo "[$TIMESTAMP] Nothing selected" >> "$LOG_FILE"
  bash "$(dirname "$0")/macos-notify.sh" "Nothing selected — select text first"
  exit 0
fi

SELECTED=$(clean_vault "$SELECTED") || not_passed_on

# Write to drop file with timestamp
cat > "$DROP_FILE" << EOF
timestamp: $TIMESTAMP
type: text
---
$SELECTED
EOF

echo "[$TIMESTAMP] Dropped: ${#SELECTED} chars" >> "$LOG_FILE"

# Notify user
bash "$(dirname "$0")/macos-notify.sh" "${#SELECTED} chars dropped — processing next pass"
