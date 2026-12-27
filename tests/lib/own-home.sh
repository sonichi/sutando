# shellcheck shell=bash
# Sourced first by a suite that runs an import or a migration: a home and a workspace of its own,
# so what it reads and writes is the same on every computer.
OWN_HOME_DIR="$(mktemp -d "${TMPDIR:-/tmp}/own-home-XXXXXX")" && OWN_HOME_DIR="$(cd "$OWN_HOME_DIR" && pwd -P)" || exit 1
export HOME="$OWN_HOME_DIR/home" SUTANDO_WORKSPACE="$OWN_HOME_DIR/workspace"
export SUTANDO_TEST_MODE=1  # without it SUTANDO_WORKSPACE is ignored
unset CLAUDE_CONFIG_DIR CLAUDE_HOME
mkdir -p "$HOME/.claude" "$SUTANDO_WORKSPACE"
trap 'rm -rf "$OWN_HOME_DIR"' EXIT
