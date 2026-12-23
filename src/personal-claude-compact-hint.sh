#!/usr/bin/env bash
# SessionStart hook, every source — inject PERSONAL_CLAUDE.md whenever a
# session starts: startup, resume, clear, compact and fork.
#
# CLAUDE.md and the memory index are part of the system prompt, so they are
# present from the first turn and survive a /compact. PERSONAL_CLAUDE.md is
# NOT: without this hook it enters context only if the session follows the
# prose instruction to Read it (CLAUDE.md "Personal overrides"), and that
# Read lives in the conversation — which is exactly what compaction
# summarizes away, and what /clear and a fork start without.
#
# This hook closes those gaps: registered under the empty SessionStart
# matcher (see scripts/install-personal-claude-hook.sh), it emits the
# resolved PERSONAL_CLAUDE.md as additionalContext. The output is the same
# for every source; this script is the one place that decides what is
# injected and it does not read the hook's stdin.
#
# Resolution delegates to src/util_paths.py:personal_path() — the same
# per-host-first order every other reader uses (hosts/<host>/ → legacy
# memory-dir → workspace root). No inline `hostname | sed` here (#1745).
#
# Token control (opt-in): if the file contains the marker line
#   <!-- COMPACT-CORE-END -->
# only the content ABOVE the marker is injected, plus a one-line pointer to
# the full file. This lets a large PERSONAL_CLAUDE.md (the reporting install
# is ~12k tokens) keep a small always-on core without splitting into two
# files. No marker → the whole file is injected. This script applies no cap of
# its own, but Claude Code delivers at most 10,000 characters of a hook's
# additionalContext: over that the session gets a file path and a short
# preview, so the injected part must stay under it to be in context.
#
# Best-effort: any failure exits 0 so the hook never blocks a session start.

set -euo pipefail

# SCOPE GATE (mirrors schedule-crons-session-hint.sh): only the long-lived
# sutando-core session gets the injection. The core launcher
# (src/agent/claude/cli/start-cli.sh) sets SUTANDO_CORE_SESSION=1; ad-hoc
# sessions in the same checkout (PR-review agents, codex delegates, a plain
# `claude` in the repo) do not — injecting the owner's personal rules into a
# sandboxed reviewer's context would be both a token cost and behavioral
# contamination for a session that is deliberately NOT operating as the
# owner's agent. When the marker is absent we stay silent (exit 0).
if [ "${SUTANDO_CORE_SESSION:-}" != "1" ]; then
  exit 0
fi

REPO="$(cd "$(dirname "$0")/.." && pwd)"

python3 - "$REPO" <<'PYEOF' || exit 0
import json
import sys

repo = sys.argv[1]
# Insert BOTH repo and repo/src: util_paths internally does a flat
# `from workspace_default import resolve_workspace`, which needs repo/src on
# sys.path. Without it, _workspace_root() falls back to cwd-dependent
# `git rev-parse` — and Claude Code runs hooks from the session cwd, which is
# not guaranteed to be a git checkout (caught in the PR's live test: from a
# non-repo cwd the hook silently resolved to ~/sutando-workspace and no-op'd).
sys.path.insert(0, repo + "/src")
sys.path.insert(0, repo)

try:
    from src.util_paths import personal_path
except ImportError:
    sys.exit(0)

MARKER = "<!-- COMPACT-CORE-END -->"

p = personal_path("PERSONAL_CLAUDE.md")
if not p.exists():
    sys.exit(0)  # no personal overrides on this install — stay silent

try:
    content = p.read_text()
except OSError:
    sys.exit(0)

if MARKER in content:
    core = content.split(MARKER, 1)[0].rstrip()
    body = (
        f"{core}\n\n"
        f"(Injected: always-on core of {p}. The reference tail below the "
        f"{MARKER} marker was omitted to save tokens — Read the file when "
        f"you need it.)"
    )
else:
    body = content

context = (
    "PERSONAL_CLAUDE.md (injected whenever a session starts, including "
    "after a resume, a clear, a fork and a context compaction — these "
    "per-user rules override/extend CLAUDE.md; "
    f"source: {p}):\n\n{body}"
)

print(json.dumps({
    "hookSpecificOutput": {
        "hookEventName": "SessionStart",
        "additionalContext": context,
    }
}))
PYEOF
