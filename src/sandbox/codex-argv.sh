#!/usr/bin/env bash
# The start of every non-owner codex command, for bash callers. Sourced, not run:
# sandboxed_codex_argv sets SANDBOXED_CODEX from src/policy/guardrail.py, or returns 1.
_CODEX_ARGV_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
. "$_CODEX_ARGV_REPO/scripts/python-binary.sh"

sandboxed_codex_argv() {
    local out arg
    SANDBOXED_CODEX=()
    out="$("$(resolve_python "$_CODEX_ARGV_REPO")" "$_CODEX_ARGV_REPO/src/policy/guardrail.py" codex-argv)" || return 1
    while IFS= read -r arg; do SANDBOXED_CODEX+=("$arg"); done <<< "$out"
    [[ "${SANDBOXED_CODEX[0]}" == codex ]]
}
