"""claude-local's runtime profile (`runtime_profile.v1`): the model, plan and signed-in account its profile
card shows, for this agent's own Claude config dir (the job's CLAUDE_CONFIG_DIR, else the CLI's default).

The agent's gateway bridge sends it on every heartbeat when no Sutando core injected a reader of its own.
The reader is the bridge's (`claude_local_profile`, which names no adapter, as the package boundary
requires), so this module only reads it for one installed job, to see what the card will show:

    python3 -m ag2_sparrow.adapters.claude_code.runtime_profile [--agent @name:server]
"""
from __future__ import annotations

import argparse
import json
import sys

from ... import claude_local_profile
from . import cli


def read(cfg: dict, now=None, in_unit=False) -> "dict | None":
    """The job `cfg`'s block as its bridge would send it, else None. Never raises."""
    return claude_local_profile.read(cfg, now, in_unit)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m ag2_sparrow.adapters.claude_code.runtime_profile",
                                description=__doc__.split("\n", 1)[0])
    cli.agent_option(p)
    args = p.parse_args(argv)
    local = cli.selected(args)
    if local is None:
        return 2
    cfg, problem = cli.load_config(local)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 1
    print(json.dumps(read(cfg, in_unit=claude_local_profile.unit_proxied(cli.supervisor_path(local))), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
