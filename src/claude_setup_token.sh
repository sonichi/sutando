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

# Reads the one-time file $1 (`<secret> <generation>`) into this process's CLAUDE_CODE_OAUTH_TOKEN, deletes it and
# publishes "<pid> <generation> <start time>" as pid-<session $2>.<generation> (the caller execs claude). Returns 1, exporting nothing, when unreadable.
claude_take_setup_token_client() {
  _sut_line="$(cat "$1" 2>/dev/null)" || _sut_line=""
  rm -f "$1"
  _sut_secret="${_sut_line%% *}"
  _sut_gen="${_sut_line#* }"
  case "$_sut_secret" in
    "$SUTANDO_SETUP_TOKEN_CLIENT_PREFIX"?*) ;;
    *) unset _sut_line _sut_secret _sut_gen; return 1 ;;
  esac
  case "$_sut_gen" in
    ""|*[!0-9a-f]*) unset _sut_line _sut_secret _sut_gen; return 1 ;;
  esac
  _sut_start="$(LC_ALL=C ps -o lstart= -p $$ 2>/dev/null)"
  # Written whole and renamed, so the proxy never reads a half-written record.
  [ -n "$_sut_start" ] && echo "$$ $_sut_gen $_sut_start" > "${1%/*}/.tmp-pid-$2.$$" \
    && mv -f "${1%/*}/.tmp-pid-$2.$$" "${1%/*}/pid-$2.$_sut_gen" \
    || { rm -f "${1%/*}/.tmp-pid-$2.$$"; unset _sut_line _sut_secret _sut_gen _sut_start; return 1; }
  CLAUDE_CODE_OAUTH_TOKEN="$_sut_secret"
  export CLAUDE_CODE_OAUTH_TOKEN
  unset _sut_line _sut_secret _sut_gen _sut_start
  return 0
}
