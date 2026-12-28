#!/usr/bin/env bash
# sync-workspace: --recover-oversize on files a peer created while stuck, when the peer syncs first (refusal and --set-aside).
# Split from tests/sync-workspace.test.sh to keep each file under the CI per-file time cap.
# Run: bash tests/sync-workspace-recover-matrix-peer-first.test.sh
# shellcheck source=lib/sync-workspace-harness.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-harness.sh"
# shellcheck source=lib/sync-workspace-hosts.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-hosts.sh"
# shellcheck source=lib/sync-workspace-recover-matrix.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-recover-matrix.sh"

t61_matrix "B A"

# ============================================================================
echo
echo "===================="
echo "Total: $((pass+fail)) — pass: $pass, fail: $fail"
SWH_DONE=1
exit $fail
