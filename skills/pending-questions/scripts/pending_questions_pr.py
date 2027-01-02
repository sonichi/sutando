"""Which pull request a question is about, and what GitHub says became of it.

A question is about a pull request when it links exactly one on github.com and either says its number
or is declared a merge ask. A link that is only mentioned beside the question is not enough, and a
question that names another number (#N) is about no pull request here: it may ask about that one.

Only a question that merging answers ends with the pull request: declared `--kind merge`, or asking
nothing but whether to merge it, approve it or let it go in. Any other stays open, since a question
closed by mistake is worse than one left open.
"""
from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime
from typing import Optional

PR_LINK = re.compile(r"https?://(?:www\.)?github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)(?!\d)", re.I)
NAMED = re.compile(r"#(\d+)(?!\d)")
# Something is asked beside the merge, or for later: merging does not answer it.
MORE = re.compile(r"\b(?:and|then|also|after|once|when|before|until|or)\b|[&+;]", re.I)
MAY_I = r"^\W*(?:(?:ok(?:ay)? to|(?:shall|should|can|may) (?:i|we)|admin)\s+)?"
COMMIT_ID = re.compile(r"\b(?=[a-f]*\d)(?=\d*[a-f])[0-9a-f]{7,40}\b", re.I)
READ_TIMEOUT_SEC = 15.0


def _asks_only(question: str, on_yes: str, repo: str, number: str) -> str:
    """"merge" or "approve" when that is all the question asks of this pull request, and all a yes sets off; else ""."""
    if MORE.search(question) or MORE.search(on_yes):
        return ""
    own = "|".join(["the", "this", "pr", "pull", "request", "https?://\\S+/pull/"]
                   + [re.escape(w) for w in {repo, *repo.split("/")}])
    this = rf"(?<!\d)#?{number}(?!\d)"
    return next((what for what, p in (
        ("merge", rf"{MAY_I}merge\s+(?:\S+\s+){{0,5}}?\S*?{this}"),
        ("merge", rf"^\W*(?:may|can|should|shall)\s+(?:(?:{own})\s*)*{this}\s+go in\b"),
        ("approve", rf"{MAY_I}approve\s+(?:(?:{own})\s*)*{this}")) if re.search(p, question, re.I)), "")


def about(question: str, context: Optional[str], kind: Optional[str] = None, on_yes: Optional[str] = None) -> dict:
    """{"pr": "owner/name#N", "asks": what is asked of it, "ends": whether merging or closing it ends the
    question} or {}. Two questions with the same `pr` and `asks` ask the same thing: both only to merge it,
    both only to approve it, or the same words, whatever version of it they name. `on_yes` is what an approval
    sets off. `kind` is the asking agent's own word, and decides."""
    links = {(m.group(1).casefold(), m.group(2)) for m in PR_LINK.finditer(f"{question}\n{context or ''}")}
    if len(links) != 1:
        return {}
    [(repo, number)] = links
    if set(NAMED.findall(question)) - {number}:
        return {}
    if kind != "merge" and not re.search(rf"(?<!\d){number}(?!\d)", question):
        return {}
    only = kind if kind else _asks_only(question, on_yes or "", repo, number)
    ends = only in ("merge", "approve")
    return {"pr": f"{repo}#{number}", "ends": ends,
            "asks": only if ends else " ".join(re.findall(r"\w+", COMMIT_ID.sub("", question).casefold()))}


def ended_at(pr: str, runner=subprocess.run) -> Optional[float]:
    """When the pull request was merged or closed, as epoch seconds; None while it is open or when GitHub
    does not say. Raises OSError or TimeoutExpired when GitHub cannot be asked at all."""
    repo, _, number = pr.partition("#")
    done = runner(["gh", "pr", "view", number, "--repo", repo, "--json", "state,closedAt"],
                  capture_output=True, text=True, timeout=READ_TIMEOUT_SEC)
    try:
        got = json.loads(done.stdout) if done.returncode == 0 else {}
        if got.get("state") not in ("MERGED", "CLOSED"):
            return None
        return datetime.fromisoformat(got["closedAt"].replace("Z", "+00:00")).timestamp()
    except (ValueError, KeyError, AttributeError):
        return None
