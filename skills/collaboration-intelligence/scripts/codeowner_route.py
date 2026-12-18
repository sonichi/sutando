#!/usr/bin/env python3
"""Which code-owner approvals a pull request still lacks, and who can give each one.

    python3 codeowner_route.py OWNER/REPO NUMBER [--no-roster]

Prints one JSON object: notify_reviewers.missing_codeowner_approvals' answer plus `repo`,
`pr` and `required` (whether a ruleset on the base branch requires a code-owner review:
true, false, or null when the rulesets could not be read; classic branch protection is
not read). The PR's author never appears in `can_approve`, under any login the
collaboration map gives the same actor (`author_logins` lists them). When the map cannot
be read, or with --no-roster, only the PR's own login is excluded and `map` says why.
Read-only. Exit 0: answered (look at `missing`). Exit 2: GitHub could not
be read, so nothing is known.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify_reviewers as nr  # noqa: E402


def review_required(repo: str, base: str) -> "bool | None":
    from urllib.parse import quote
    p = nr._gh(["api", f"repos/{repo}/rules/branches/{quote(base, safe='')}", "--jq",
                '[.[] | select(.type == "pull_request") | .parameters.require_code_owner_review] | any'])
    if p.returncode != 0:
        return None
    return {"true": True, "false": False}.get(p.stdout.strip())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("repo")
    ap.add_argument("number")
    ap.add_argument("--no-roster", action="store_true")
    a = ap.parse_args(argv)
    roster, note = {}, "not read (--no-roster)"
    if not a.no_roster:
        try:
            roster, note = nr.load_roster(), "read"
        except SystemExit as exc:
            note = f"not read ({exc})"
    try:
        route = nr.missing_codeowner_approvals(a.repo, a.number, roster)
        required = review_required(a.repo, route["base"])
    except nr.CodeownerCheckError as exc:
        print(json.dumps({"repo": a.repo, "pr": a.number, "error": str(exc)}))
        return 2
    print(json.dumps({"repo": a.repo, "pr": a.number, "required": required, "map": note, **route}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
