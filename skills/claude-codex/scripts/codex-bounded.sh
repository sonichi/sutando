#!/usr/bin/env bash
# Transition shim: tasks queued before the move name this path; the runner is src/sandbox/codex-bounded.sh.
exec bash "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/src/sandbox/codex-bounded.sh" "$@"
