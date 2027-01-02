#!/usr/bin/env python3
"""Register the AG2 Space MCP server for this Sutando install, without the desktop app.

ag2-sparrow-mcp (packages/ag2-sparrow/ag2_sparrow/mcp_auth.py) owns discovery, the mint
rules and the token helper. This finds the core's agent credential and adds that entry.

  python3 skills/ag2-space-mcp/scripts/register.py           # show the entry and the command
  python3 skills/ag2-space-mcp/scripts/register.py --apply   # run claude mcp add-json
  ... --name ag2-space-dev --token-key DEV_SSPACE_TOKEN --scope local --cwd DIR   # a second server
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from shutil import which
from subprocess import DEVNULL, TimeoutExpired, run
from typing import Callable, Optional

SKILL_DIR = Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root
REPO = SKILL_DIR.parent.parent
SPARROW = REPO / "packages" / "ag2-sparrow"
sys.path.insert(0, str(REPO / "src"))

from channel_env_resolve import resolve_channel_env  # noqa: E402

from util_paths import claude_home_path  # noqa: E402

SOURCE = "ag2space"
# Credential selectors the bridge would read before AG2_DEVICE_ENV; cleared so the entry reflects the file.
_SHADOWING = ("REMOTE_TASK_TOKEN", "REMOTE_TASK_URL", "REMOTE_TASK_TOKEN_FILE", "AG2_REMOTE_TOKEN")
DEFAULT_NAME = "ag2-space"
DEFAULT_TOKEN_KEY = "REMOTE_TASK_TOKEN"
NAME_RE = re.compile(r"[A-Za-z0-9-]+")
TOKEN_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def load_mcp_auth(env_file: Path):
    """ag2_sparrow.mcp_auth from this checkout, resolving the credential from `env_file` alone."""
    os.environ["AG2_DEVICE_ENV"] = str(env_file)
    for var in _SHADOWING:
        os.environ.pop(var, None)
    if str(SPARROW) not in sys.path:
        sys.path.insert(0, str(SPARROW))
    from ag2_sparrow import mcp_auth
    return mcp_auth


def loose_permissions(path: Path) -> bool:
    return bool(os.stat(path).st_mode & 0o077)


def registered_scope(name: str, env: dict, cwd: str) -> Optional[str]:
    """The scope line `claude mcp get` prints for `name` as seen from `cwd` ("" when it prints none),
    or None when it reports no such server. It shows only the entry that wins, so any hit counts."""
    try:
        done = run(["claude", "mcp", "get", name], env=env, cwd=cwd, stdin=DEVNULL, capture_output=True,
                   text=True, timeout=60)
    except TimeoutExpired:
        return None  # add-json still refuses a name already in its scope
    if done.returncode != 0:
        return None
    return next((ln.strip() for ln in (done.stdout or "").splitlines() if ln.strip().lower().startswith("scope")), "")


def main(argv: Optional[list] = None, load: Callable[[Path], object] = load_mcp_auth) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="run `claude mcp add-json` (Claude Code only)")
    ap.add_argument("--env-file", help="the env file holding the agent credential (default: the ag2space channel)")
    ap.add_argument("--name", default=DEFAULT_NAME, help=f"the MCP server name (default: {DEFAULT_NAME})")
    ap.add_argument("--token-key", default=DEFAULT_TOKEN_KEY,
                    help=f"the env-file variable holding '<relay-url>|<secret>' (default: {DEFAULT_TOKEN_KEY})")
    ap.add_argument("--scope", choices=("user", "local", "project"), default="user",
                    help="claude mcp scope (default: user); local and project belong to the folder claude runs in")
    ap.add_argument("--cwd", help="the folder claude runs in for --scope local or project (default: this one)")
    ap.add_argument("--replace", action="store_true", help="remove an existing entry of this name first")
    args = ap.parse_args(argv)
    if not NAME_RE.fullmatch(args.name):
        ap.error(f"--name {args.name!r}: use letters, digits and hyphens only")
    if not TOKEN_KEY_RE.fullmatch(args.token_key):
        ap.error(f"--token-key {args.token_key!r} is not an environment variable name")
    if args.cwd and args.scope == "user":
        ap.error("--cwd applies to --scope local or project; a user-scope entry belongs to no folder")
    if args.cwd and not Path(args.cwd).is_dir():
        ap.error(f"--cwd {args.cwd}: no such folder")
    cwd = str(Path(args.cwd).resolve()) if args.cwd else os.getcwd()
    token_key = "" if args.token_key == DEFAULT_TOKEN_KEY else args.token_key
    caller_env = dict(os.environ)  # load() narrows os.environ for resolution; claude gets the caller's

    env_file = Path(args.env_file) if args.env_file else resolve_channel_env(claude_home_path("channels"), SOURCE)
    if env_file is None:
        print(f"no agent credential found under {claude_home_path('channels', SOURCE)}. Connect an agent in "
              f"AG2 Space, then save its token there as {args.token_key}='<relay-url>|<secret>'.", file=sys.stderr)
        return 1
    if loose_permissions(env_file):
        print(f"warning: {env_file} is accessible by other users; run chmod 600 on it", file=sys.stderr)
    mcp_auth = load(env_file)
    try:
        if token_key:
            entry = mcp_auth.setup_entry(mcp_auth.gateway_from_env_key(str(env_file), token_key), str(SPARROW),
                                         token_key)
        else:
            entry = mcp_auth.setup_entry(mcp_auth.resolve_gateway(), str(SPARROW))
    except mcp_auth.McpAuthError as e:
        print(f"register: {e}", file=sys.stderr)
        return 1
    cmd = ["claude", "mcp", "add-json", "--scope", args.scope, args.name, json.dumps(entry)]
    # CLAUDE_CONFIG_DIR passes through only when the caller already set it: no default is invented.
    held = f"{env_file} as {token_key}" if token_key else f"{env_file}"
    print(f"entry: {entry['type']} {entry['url']} (credential stays in {held}; a helper mints per connect)")
    if args.scope != "user":
        print(f"{args.scope} scope: the entry belongs to {cwd}; only claude started in that folder sees it")
    if not args.apply:
        print("not registered yet; with --apply this runs:\n  " + " ".join(cmd[:6]) + " '<entry>'\n"
              + json.dumps(entry, indent=2))
        return 0
    if not which("claude"):
        print("claude is not on PATH", file=sys.stderr)
        return 1
    remove = ["claude", "mcp", "remove", "--scope", args.scope, args.name]
    found = registered_scope(args.name, caller_env, cwd)
    if found is not None and not args.replace:
        print(f"{args.name} is already registered ({found or 'scope not shown'}); not overwriting it. "
              f"Pick another --name, or pass --replace to run `{' '.join(remove)}` first", file=sys.stderr)
        return 1
    if found is not None and run(remove, env=caller_env, cwd=cwd).returncode != 0:
        print(f"note: {args.name} was not in {args.scope} scope, so the entry found above stays", file=sys.stderr)
    done = run(cmd, env=caller_env, cwd=cwd)
    if done.returncode == 0:
        print("registered. Restart the core, then call the ag2.whoami tool to check.")
    else:
        print(f"claude mcp add-json failed; if {args.name} is already registered, run "
              f"`{' '.join(remove)}` first", file=sys.stderr)
    return done.returncode


if __name__ == "__main__":
    sys.exit(main())
