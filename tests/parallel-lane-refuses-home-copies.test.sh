#!/usr/bin/env bash
# A suite that leaves a Claude folder or a .env in its checkout fails, the next suite on that worker finds
# neither, and nothing outside the checkout is touched, whatever link the suite left. Drives the SHIPPED
# scheduler on a throwaway repository, with a stand-in for the real folders at the other end of the links.
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LANE="$here/scripts/parallel-suite-lane.sh"
T="$(cd "$(mktemp -d "${TMPDIR:-/tmp}/lane-home-XXXXXX")" && pwd -P)"
trap 'chmod -R u+rwX "$T" 2>/dev/null; rm -rf "$T"' EXIT
fail=0
check() { if [ "$2" = "$3" ]; then echo "  ok   $1"; else echo "  FAIL $1: expected [$3], got [$2]"; fail=1; fi; }

export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
git init -q -b main "$T/repo"
printf 'workspace/\n.env\n' > "$T/repo/.gitignore"
git -C "$T/repo" add .gitignore && git -C "$T/repo" commit -qm init
mkdir -p "$T/home" "$T/tmp"
echo '[ -e workspace ] || [ -L workspace ] || [ -e .env ] || [ -L .env ] || echo clean' > "$T/after.sh"

real() {  # the stand-in, made anew: a workspace with a Claude folder and a .env
  rm -rf "$T/real"; mkdir -p "$T/real/ws/.claude-sutando/projects"
  echo sign-in > "$T/real/ws/.claude-sutando/.credentials.json"
  echo memory > "$T/real/ws/.claude-sutando/projects/kept.md"
  echo K=v > "$T/real/.env"
}
state() { (cd "$T/real" && find . -print -exec ls -ld {} \; | sort | cksum); }
# lane <name> <suite body>: that suite, then after.sh, on one worker
lane() {
  real; before="$(state)"
  R="$T/$1"; mkdir "$R"
  printf 'REAL=%q\n%s\n' "$T/real" "$2" > "$R/suite.sh"
  printf '%s\n' "$R/suite.sh" "$T/after.sh" > "$R/files"
  (cd "$T/repo" && TMPDIR="$T/tmp" HOME="$T/home" GITHUB_ACTIONS=true bash "$LANE" 1 "$R/files" "$R" bash) > "$R/log" 2>&1
  lane_rc=$?
  rc="$(cat "$R/1.rc")"; said="$(grep -c "FAIL: $R/suite.sh put $3 into its checkout" "$R/1.out")"
}
# copy <name> <what is named> <suite body>
copy() {
  lane "$1" "$3" "$2"
  check "$1: the suite fails and says what" "$rc $said" "1 1"
  check "$1: the next suite finds neither" "$(cat "$R/2.rc") $(cat "$R/2.out")" "0 clean"
  check "$1: what is outside the checkout is as it was" "$(state)" "$before"
}
gone() { check "$1: the lane ends well and leaves no worktree" "$lane_rc $(ls -A "$T/tmp")" "0 "; }

copy both "workspace/.claude-sutando and .env" \
  'mkdir -p workspace/.claude-sutando && echo x > workspace/.claude-sutando/settings.json && echo K=v > .env'; gone both
copy workspace-link "workspace, a link," 'ln -s "$REAL/ws" workspace'; gone workspace-link
copy claude-folder-link "workspace/.claude-sutando" 'mkdir workspace && ln -s "$REAL/ws/.claude-sutando" workspace/.claude-sutando'; gone claude-folder-link
copy env-link ".env" 'ln -s "$REAL/.env" .env'; gone env-link
copy link-inside "workspace/.claude-sutando" \
  'mkdir -p workspace/.claude-sutando/a && ln -s "$REAL/ws/.claude-sutando" workspace/.claude-sutando/a/up && ln -s "$REAL" workspace/top'; gone link-inside
copy env-folder-with-link ".env" 'mkdir .env && ln -s "$REAL/ws" .env/ws'; gone env-folder-with-link
copy broken-links "workspace, a link, and .env" 'ln -s "$REAL/none" workspace && ln -s "$REAL/none" .env'; gone broken-links
copy broken-claude-folder-link "workspace/.claude-sutando" 'mkdir workspace && ln -s "$REAL/none" workspace/.claude-sutando'; gone broken-claude-folder-link
copy root-links "workspace, a link, and .env" 'ln -s / workspace && ln -s / .env'; gone root-links
copy root-claude-folder-link "workspace/.claude-sutando" 'mkdir workspace && ln -s / workspace/.claude-sutando'; gone root-claude-folder-link
if [ "$(id -u)" != 0 ]; then
  copy no-access "workspace, without access," 'mkdir -p workspace/.claude-sutando && ln -s "$REAL/ws" workspace/ws && chmod 0 workspace'
  copy no-access-inside "workspace/.claude-sutando" \
    'mkdir -p workspace/.claude-sutando/a && ln -s "$REAL/ws" workspace/.claude-sutando/a/ws && chmod 0 workspace/.claude-sutando'
  lane cannot-move 'echo K=v > .env; chmod 555 .' ".env (it could not be moved away)"
  check "cannot-move: the suite fails, says so, and no other suite runs there" "$rc $said $([ -e "$R/2.rc" ] && echo ran)" "1 1 "
fi

# A link swapped in again and again while the lane looks and renames, by a process that left the suite's group.
lane swapped 'mkdir -p workspace/.claude-sutando a
python3 - "$REAL/ws" "$PWD" <<EOF
import os, sys, time
real, here = sys.argv[1:]
if os.fork() == 0:
    os.setsid()
    for fd in range(3): os.close(fd)
    end = time.time() + 4
    while time.time() < end:
        try:
            os.symlink(real, "a/l"); os.rename("a/l", "a/w"); os.rename("workspace", "a/kept"); os.rename("a/w", "workspace")
            os.rename("workspace", "a/w"); os.rename("a/kept", "workspace"); os.unlink("a/w")
        except OSError:
            if not os.path.isdir(here): break
    os._exit(0)
EOF' "workspace"
check "a link swapped in meanwhile: what is outside the checkout is as it was" "$(state)" "$before"
sleep 4

lane red 'echo K=v > .env; exit 7' ".env"
check "a suite that failed by itself keeps its status" "$rc $said" "7 1"
lane other-files 'mkdir -p workspace/state && echo x > workspace/state/other.json' "workspace"
check "other workspace files are not this check's business" "$rc" 0
check "a CI home without them gets markers an import would copy" \
  "$([ -f "$T/home/.claude/settings.json" ] && grep -c GEMINI_API_KEY= "$T/home/.sutando/.env")" 1
exit "$fail"
