#!/usr/bin/env bash
# Sourced. A core launch may carry a per-launch client secret as CLAUDE_CODE_OAUTH_TOKEN, which the
# credential proxy trades for the account's setup token (src/claude_setup_token.py has the prefix).
SUTANDO_SETUP_TOKEN_CLIENT_PREFIX="sutando-client-"

# Drops an inherited client secret, so a relaunch, a tmux server or the env-token persist never carries it.
claude_drop_setup_token_client() {
  case "${CLAUDE_CODE_OAUTH_TOKEN:-}" in
    "$SUTANDO_SETUP_TOKEN_CLIENT_PREFIX"*) unset CLAUDE_CODE_OAUTH_TOKEN ;;
  esac
  return 0
}
