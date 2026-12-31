#!/usr/bin/env bash
# No --plugin-dir handed to Claude Code holds whitespace, and a linked plugin still finds its checkout.
set -uo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
pass=0; fail=0
check() { if [ "$1" = "0" ]; then echo "  ok  $2"; pass=$((pass+1)); else echo "  FAIL $2 -- ${3:-}"; fail=$((fail+1)); fi; }
TMP="$(cd "$(mktemp -d)" && pwd -P)"; trap 'chmod -R u+w "$TMP"; rm -rf "$TMP"' EXIT
export HOME="$TMP/home"; mkdir -p "$HOME"
PY="$(command -v python3)"
# shellcheck source=/dev/null
source "$SRC/src/skill-manifest-config.sh"
# shellcheck source=/dev/null
source "$SRC/src/agent/claude/cli/session-launch.sh"
MOD=src/agent/claude/task-watch-mod
LINKS="$HOME/.cache/sutando/claude-plugins"
REPO="$TMP/Application Support/engine"
mkdir -p "$REPO/$MOD" "$REPO/skills/obs/plugin" "$TMP/own plugin" "$TMP/plain"
printf '{"enabled": true, "claude_plugin": "./plugin"}' > "$REPO/skills/obs/manifest.json"
add() { SURFACE_ARGS=(); add_plugin_dir "$1" 2>"$TMP/err"; rc=$?; got="${SURFACE_ARGS[1]-}"; }
real() { (cd "$1" 2>/dev/null && pwd -P); }

add "$TMP/plain"
[ "$rc" = 0 ] && [ "$got" = "$TMP/plain" ] && [ ! -e "$LINKS" ]; check $? "a path without spaces is passed as it is" "$got"

add "$REPO/$MOD"
[ "$rc" = 0 ] && [[ "$got" != *[[:space:]]* ]] && [ "$(real "$got")" = "$REPO/$MOD" ]
check $? "a checkout with a space goes in through a path without one" "$got"
[ "${got%/"$MOD"}" != "$got" ] && [ "$(real "${got%/"$MOD"}")" = "$REPO" ]
check $? "the Mod's path still ends where it looks for its checkout" "$got"
[ "$(ls -ld "$LINKS" | cut -c1-10)" = "drwx------" ]; check $? "the link folder is closed to others"

SURFACE_ARGS=(); add_skill_claude_plugins
got="${SURFACE_ARGS[1]-}"
[[ -n "$got" && "$got" != *[[:space:]]* ]] && [ "$(real "$got")" = "$REPO/skills/obs/plugin" ] && [ "${got%/skills/obs/plugin}" != "$got" ]
check $? "a skill's plugin too" "$got"

ln -s "$TMP/Application Support" "$TMP/Via Link"
KEEP="$REPO"; REPO="$TMP/Via Link/engine"; add "$KEEP/$MOD"; REPO="$KEEP"
[ "${got%/"$MOD"}" != "$got" ] && [ "$(real "$got")" = "$KEEP/$MOD" ]
check $? "a checkout reached by another name is still recognised" "$got"

add "$TMP/own plugin"
[ "$rc" = 0 ] && [[ "$got" != *[[:space:]]* ]] && [ "$(real "$got")" = "$TMP/own plugin" ]
check $? "a plugin outside the checkout is linked itself" "$got"

link="$got"; ln -sfn "$TMP/plain" "$link"; add "$TMP/own plugin"
[ "$got" = "$link" ] && [ "$(real "$got")" = "$TMP/own plugin" ]; check $? "a link pointing elsewhere is corrected at the next start"

rm "$link"; mkdir "$link"; add "$TMP/own plugin"
[ "$rc" = 1 ] && [ -z "$got" ] && grep -q "plugin not loaded" "$TMP/err"; check $? "a folder in the link's place is refused, never loaded" "$got"

rmdir "$link"; echo keep > "$link"; add "$TMP/own plugin"
[ "$rc" = 1 ] && [ "$(cat "$link")" = keep ]; check $? "a file in the link's place is refused and left alone" "$got"
rm "$link"

lost=0
for i in $(seq 1 25); do
  rm -f "$link"
  for j in 1 2 3 4; do ( add_plugin_dir "$TMP/own plugin" 2>/dev/null || echo lost >> "$TMP/lost" ) & done; wait
done
[ -f "$TMP/lost" ] && lost="$(wc -l < "$TMP/lost" | tr -d ' ')"
[ "$lost" = 0 ]; check $? "sessions starting together all get the plugin" "$lost of 100 lost it"

rm -rf "$LINKS"; ln -s "$TMP/plain" "$LINKS"; add "$REPO/$MOD"
[ "$rc" = 1 ] && [ -z "$got" ]; check $? "a link folder that is itself a link is refused" "$got"
rm "$LINKS"

chmod 777 "$HOME/.cache"; add "$REPO/$MOD"
[ "$rc" = 1 ] && [ -z "$got" ]; check $? "a parent folder others can write to is refused" "$got"
chmod 770 "$HOME/.cache"; add "$REPO/$MOD"
[ "$rc" = 1 ] && [ -z "$got" ]; check $? "so is one the group can write to" "$got"
chmod 700 "$HOME/.cache"

mv "$HOME/.cache" "$TMP/cache-kept"; mkdir "$HOME/.cache"; chmod 777 "$HOME/.cache"; add "$REPO/$MOD"
[ "$rc" = 1 ] && [ -z "$(ls -A "$HOME/.cache")" ]; check $? "nothing is made under a folder others can write to" "$got"
rmdir "$HOME/.cache"; mv "$TMP/cache-kept" "$HOME/.cache"

if [ "$(uname)" = Darwin ]; then
  chmod +a "everyone allow add_file,delete_child" "$HOME/.cache"; add "$REPO/$MOD"
  [ "$rc" = 1 ] && [ -z "$got" ]; check $? "a macOS access rule that lets others write is refused" "$got"
  chmod -N "$HOME/.cache"; chmod +a "everyone deny delete" "$HOME/.cache"; chmod +a "$(id -un) allow add_file,delete_child" "$HOME/.cache"
  add "$REPO/$MOD"
  [ "$rc" = 0 ] && [ -n "$got" ]; check $? "a deny rule, or one for this user, is not" "$got"
  chmod -N "$HOME/.cache"
fi

mv "$HOME/.cache" "$TMP/cache-elsewhere"; ln -s "$TMP/cache-elsewhere" "$HOME/.cache"; add "$REPO/$MOD"
[ "$rc" = 0 ] && [ "${got#"$TMP/cache-elsewhere/"}" != "$got" ]; check $? "a redirected parent is used by its real path" "$got"
chmod 777 "$TMP/cache-elsewhere"; add "$REPO/$MOD"
[ "$rc" = 1 ] && [ -z "$got" ]; check $? "and refused when others can write to it" "$got"
chmod 700 "$TMP/cache-elsewhere"; rm "$HOME/.cache"; mv "$TMP/cache-elsewhere" "$HOME/.cache"

HOME="$TMP/a home"; add "$REPO/$MOD"; HOME="$TMP/home"
[ "$rc" = 1 ] && [ -z "$got" ] && grep -q "plugin not loaded" "$TMP/err"
check $? "a home folder with a space: no plugin, one line says so" "$got"

out="$(env -i HOME="$HOME" PATH="$PATH" SUTANDO_INSTANCE_ID=w SUTANDO_TMUX_SESSION=s SUTANDO_TASK_WATCH_MOD_WORKER=0 \
  SUTANDO_WORKER_PLUGIN_DIRS="$TMP/own plugin" bash "$SRC/skills/worker-pool/scripts/launch-worker-session.sh" --print-surface-args 2>/dev/null)"
[ -n "$out" ] && [ "$(printf '%s\n' "$out" | grep -c ' ')" = 0 ]; check $? "a worker's recorded plugin has no space either" "$out"

grep -nE 'SURFACE_ARGS\+=\(--plugin-dir' "$SRC/src/agent/claude/cli/"*.sh "$SRC/skills/worker-pool/scripts/"*.sh | grep -v '"\$dir")\|"\$link\$rest")' > "$TMP/raw"
[ ! -s "$TMP/raw" ]; check $? "every launcher adds plugins through add_plugin_dir" "$(cat "$TMP/raw")"

echo "claude-plugin-dir-without-spaces: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
