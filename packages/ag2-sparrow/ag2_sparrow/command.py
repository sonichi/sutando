"""The `ag2-sparrow` command: its words are checked before anything else of the package is imported, since importing the
bridge already reads the login. A launcher whose own words this process still carries starts remote_gateway_bridge
itself."""
from __future__ import annotations

import sys

USAGE = """Usage: ag2-sparrow

Starts the listener for one agent. It takes no arguments; its settings are environment variables, listed in the
package's README."""
EXIT_USAGE = 64


def main() -> None:
    words = sys.argv[1:]
    if words and words[0] in ("-h", "--help"):
        print(USAGE)
        raise SystemExit(0)
    if words:
        # Never a word that was passed: it may be a login.
        print(f"not started: it takes no arguments\n\n{USAGE}", file=sys.stderr)
        raise SystemExit(EXIT_USAGE)
    from .remote_gateway_bridge import run
    run()
