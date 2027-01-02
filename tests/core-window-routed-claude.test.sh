#!/bin/bash
# The core-window helpers see a Claude core started under src/claude_routing.sh's `sh -c` wrapper.
#
# Live 2026-12-01 (runtime card, Claude Code -> Codex): the Claude core's pane start command was
#   sh -c ". \"$1\"; shift; claude_unset_local_proxy; exec \"$@\"" sh ".../src/claude_routing.sh" ".../claude" --name sutando-core
# Read as `sh`, the Codex launcher's --restart did not close it, then refused to start a second core
# beside that "unidentified" window (exit 3), and the card said the core "could not get ready".
set -u
HERE="$(cd "$(dirname "$0")/.." && pwd)"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
fails=0; ok() { echo "ok - $1"; }; fail() { echo "FAIL - $1: $2"; fails=$((fails + 1)); }

mkdir -p "$T/bin"
cat > "$T/bin/tmux" <<'TMUX'
#!/bin/bash
printf '%s\n' "$TMUX_ROWS"
TMUX
chmod +x "$T/bin/tmux"
export PATH="$T/bin:$PATH"
# shellcheck source=../src/agent/core-window.sh
. "$HERE/src/agent/core-window.sh"
ids() { sutando_core_window_ids /sock sess "$@" | tr '\n' ' '; }
others() { sutando_unidentified_live_windows /sock sess "$@" | tr '\n' ' '; }

A="$T/Library/Application Support/app"
mkdir -p "$A/cli/claude/bin" "$A/engine/sutando/src"
touch "$A/cli/claude/bin/claude" "$A/engine/sutando/src/claude_routing.sh"
WRAP='sh -c ". \"$1\"; shift; claude_unset_local_proxy; exec \"$@\"" sh'
ROUTED="$WRAP \"$A/engine/sutando/src/claude_routing.sh\" \"$A/cli/claude/bin/claude\" --name sutando-core --chrome"

R="$(TMUX_ROWS="@0 0 $ROUTED" ids all codex claude)"
[ "$R" = "@0 " ] && ok "1 a routed Claude core is the restart's to close" || fail "1" "[$R]"
R="$(TMUX_ROWS="@0 0 $ROUTED" ids live claude)"
[ "$R" = "@0 " ] && ok "2 and it is a live Claude core" || fail "2" "[$R]"
R="$(TMUX_ROWS="@0|0|claude|$ROUTED" others codex-seat claude)"
[ -z "$R" ] && ok "3 not unidentified when Claude is named" || fail "3" "[$R]"
R="$(TMUX_ROWS="@0|0|claude|$ROUTED" others codex-seat)"
[ "$R" = "@0 " ] && ok "4 still a live window that is not the seat" || fail "4" "[$R]"
R="$(TMUX_ROWS="@0 0 $WRAP /repo/src/claude_routing.sh /repo/src/agent/claude/cli/setup-token/claude /tok sutando-core /usr/bin/claude --name x" ids live claude)"
[ "$R" = "@0 " ] && ok "5 an unquoted routed command with the setup-token wrapper after it" || fail "5" "[$R]"
# Only the routing wrapper itself is unwrapped: another `sh -c` naming a CLI later stays `sh`.
R="$(TMUX_ROWS="@1 0 \"sh -c /usr/bin/claude\"
@2 0 sh -c \"tail -f claude_routing.sh\" sh /usr/bin/claude
@3 0 \"vim /repo/src/claude_routing.sh /usr/bin/claude\"" ids all claude)"
[ -z "$R" ] && ok "6 no other command line is read as a routed Claude core" || fail "6" "[$R]"
R="$(sutando_unwrap_routed_cmd '/usr/local/bin/codex --yolo')"
[ "$R" = "/usr/local/bin/codex --yolo" ] && ok "7 any other command is printed unchanged" || fail "7" "[$R]"
# psmux: one pair of quotes around the whole command, the inner ones as they are.
PSMUX='"sh -c . "$1"; shift; claude_unset_local_proxy; exec "$@" sh C:/a b/src/claude_routing.sh C:/a b/claude.exe --name sutando-core"'
R="$(OSTYPE=msys; TMUX_ROWS="@0 0 $PSMUX" ids live claude)$(OSTYPE=msys; TMUX_ROWS="@0|0|claude|$PSMUX" others claude)"
[ "$R" = "@0 " ] && ok "8 on Windows, a routed Claude core as psmux records it" || fail "8" "[$R]"
R="$(OSTYPE=linux-gnu; TMUX_ROWS="@0 0 $PSMUX" ids live claude)"
[ -z "$R" ] && ok "9 that form is read only there" || fail "9" "[$R]"

echo; [ $fails -eq 0 ] && echo "core-window-routed-claude: all 9 checks pass" || { echo "core-window-routed-claude: $fails FAILED"; exit 1; }
