#!/bin/bash
# Inbox-entry resolver — sourceable so a test can invoke it in isolation.
# Sourcing this file defines resolve_inbox_entry, plus run_bounded from bounded-wait.sh.

# Only the adapter that wrote a sentinel knows where its payload lives, so
# the core just runs the executable it was handed.

# The resolver MUST print an ABSOLUTE path: checked with `-f` against the
# watcher's cwd, not the resolver's, so a relative one fails safe, silently.

# Bounded (SUTANDO_INBOX_RESOLVER_TIMEOUT, 5s): this runs inline in the
# single-threaded dispatch loop, so a hung resolver would hang every future dispatch.
# shellcheck source=bounded-wait.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/bounded-wait.sh"
resolve_inbox_entry() {
	local entry="$1" out rc resolved not_absolute out_file limit
	if [ -z "${SUTANDO_INBOX_RESOLVER:-}" ]; then
		printf '%s\n' "$entry"
		return 0
	fi
	if [ ! -x "$SUTANDO_INBOX_RESOLVER" ]; then
		echo "watch-tasks-stream: SUTANDO_INBOX_RESOLVER names no executable ($SUTANDO_INBOX_RESOLVER); refusing to dispatch $entry unresolved" >&2
		return 3
	fi
	out_file="$(mktemp -p "${TMPDIR:-/tmp}" "sutando-inbox-resolve.XXXXXX")" || return 3
	limit="${SUTANDO_INBOX_RESOLVER_TIMEOUT:-5}"
	# Priority lookup may shorten the dispatch timeout to its remaining sweep
	# budget; dispatch itself passes no cap and keeps run_bounded's defaults.
	if [ -n "${2:-}" ]; then
		limit="${limit%%.*}"
		case "$limit" in
			''|*[!0-9]*) limit=1 ;;
			*) limit="$(( 10#$limit ))" ;;
		esac
		[ "$limit" -le "$2" ] || limit="$2"
	fi
	# The assignment is APPENDED: $1 stays the entry, so a resolver written
	# before this flag existed is unaffected, and a new one can require it.
	run_bounded "$limit" -- \
		"$SUTANDO_INBOX_RESOLVER" "$entry" --workspace "${WORKSPACE_DIR:-}" > "$out_file" 2>/dev/null
	rc=$?
	out="$(cat "$out_file" 2>/dev/null)"
	rm -f "$out_file"
	# First line only, and it must BE a file: a resolver that printed a banner
	# ahead of its answer has not answered, and must not pass as one.
	resolved="$(printf '%s\n' "$out" | head -1)"
	# The contract says ABSOLUTE; a relative one that happens to name a file
	# in the watcher's own cwd would otherwise pass `-f` and misdispatch.
	case "$resolved" in
		/*) not_absolute=0 ;;
		*) not_absolute=1 ;;
	esac
	case "${OSTYPE:-}" in msys*|cygwin*)
		# Git Bash: a native resolver answers with a drive path, in either slash and maybe with a carriage return.
		# F:/x/y is the one spelling this shell, a native program and the announcement's reader all take.
		resolved="${resolved%$'\r'}"
		case "$resolved" in
			[A-Za-z]:[\\/]*) resolved="$(cygpath -m "$resolved")"; not_absolute=0 ;;
		esac
		;;
	esac
	if [ "$rc" -ne 0 ] || [ -z "$resolved" ] || [ "$not_absolute" -eq 1 ] || [ ! -f "$resolved" ]; then
		echo "watch-tasks-stream: resolver $SUTANDO_INBOX_RESOLVER did not name an existing ABSOLUTE file for $entry (rc=$rc, first line: ${resolved:-<empty>}); not dispatching it" >&2
		# rc 3 is the resolver's typed verdict (no payload behind the sentinel);
		# everything else is a failure of this run and says nothing about the entry.
		[ "$rc" -eq 3 ] && [ -z "$resolved" ] && return 4
		return 3
	fi
	printf '%s\n' "$resolved"
	return 0
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
	WORKSPACE_DIR="${2:-}"
	resolve_inbox_entry "$1" "${3:-}"
fi
