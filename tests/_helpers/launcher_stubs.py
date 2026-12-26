"""Stand-ins for the programs src/agent/claude/cli/start-cli.sh asks about the machine it runs on."""
from __future__ import annotations

# The launched `claude` stub's own pid; the real ps shows its argv. No credential proxy runs: for one that
# never binds its port, each launch would wait 10 s.
PGREP_STUB = ('case "$*" in *credential-proxy*) exit 1 ;; esac\n'
              '[ "$*" = "-ax claude" ] || exit 0\n'
              '[ -s "$HOME/claude.pid" ] && echo "$(cat "$HOME/claude.pid") claude"\n')
