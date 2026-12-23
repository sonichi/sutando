#!/usr/bin/env python3
"""Fill a folder with what a confined PR review may read: the PR's diff and its changed files, nothing else.

    review_pr_files.py --checkout ROOT --pr N [--repo owner/repo] DIR

The repo and its GitHub host are those of the checkout ROOT, whatever the caller's folder or environment say;
--repo names another repo on that host. Everything is read at one head commit: DIR, which must exist and be
empty, gets PR.diff and, under files/, each changed regular file as of it, and what was read is printed: the PR's URL, that
commit, its base commit, and how many changed files were left out.
When the PR's head has moved by the end, nothing is reviewed: exit 1 with one line on stderr, as for a PR
that cannot be read. A symlink, a submodule, a removed file, a path that would leave DIR and what does not
fit the limits are left out; the diff always has them.
"""
import argparse
import base64
import json
import os
import re
import subprocess
import sys
from urllib.parse import quote, urlparse

DIFF_NAME = "PR.diff"
# One folder down: codex takes an AGENTS.md, a skill or a .codex/ in the folder it starts in as its own.
FILES_DIR = "files"
MAX_FILES = 300
MAX_TOTAL_BYTES = 20 * 1024 * 1024


class Unreadable(RuntimeError):
    """The PR cannot be read as one revision, so there is nothing to review."""


def gh_env():
    """The environment without what points gh or git at another repo or host than the checkout's."""
    return {k: v for k, v in os.environ.items() if k not in ("GH_REPO", "GH_HOST") and not k.startswith("GIT_")}


def gh(args, cwd=None):
    """gh's output as bytes, or None."""
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
                              env=gh_env(), cwd=cwd)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def target(checkout, repo, gh=gh):
    """(host, owner/name) of the repo to read."""
    try:
        url = urlparse(json.loads(gh(["repo", "view", "--json", "url"], cwd=checkout) or b"")["url"])
        host, own = url.hostname, url.path.strip("/")
    except (ValueError, KeyError, TypeError):
        raise Unreadable("cannot tell this checkout's GitHub repo (no gh auth or remote)")
    slug = repo or own
    if not host or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug):
        raise Unreadable("'%s' is not owner/repo" % slug)
    return host, slug


def safe_parts(path):
    """The components of a repo path that stays inside the folder, or None."""
    if not isinstance(path, str) or "\x00" in path or "\\" in path:
        return None
    parts = path.split("/")
    return None if any(p in ("", ".", "..") for p in parts) else parts


def write_new(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def pull(host, slug, pr, gh=gh):
    """The PR's url, head and base commits, changed paths and their count, checked to be the PR asked for.
    gh may list fewer paths than there are, so the count is GitHub's own."""
    try:
        meta = json.loads(gh(["pr", "view", "-R", "%s/%s" % (host, slug), pr, "--json",
                              "url,headRefOid,baseRefOid,files,changedFiles"]) or b"")
        url, paths = meta["url"], [f["path"] for f in meta["files"]]
        count = int(meta["changedFiles"])
        shas = [meta[k] for k in ("headRefOid", "baseRefOid")]
    except (ValueError, KeyError, TypeError):
        raise Unreadable("cannot read PR #%s of %s" % (pr, slug))
    if url.lower() != ("https://%s/%s/pull/%s" % (host, slug, pr)).lower() or not all(
            re.fullmatch(r"[0-9a-f]{40,64}", sha) for sha in shas):
        raise Unreadable("GitHub answered for another PR than #%s of %s" % (pr, slug))
    return url, shas[0], shas[1], paths, count


def fill(root, host, slug, pr, gh=gh):
    """Write the diff and the changed files of one head commit into `root`; (what was read as text, paths written)."""
    url, head, base, paths, count = pull(host, slug, pr, gh)
    api = ["api", "--hostname", host]
    diff = gh(api + ["-H", "Accept: application/vnd.github.diff", "repos/%s/compare/%s...%s" % (slug, base, head)])
    if not diff or not diff.strip():
        raise Unreadable("empty or unreadable diff for #%s" % pr)
    write_new(os.path.join(root, DIFF_NAME), diff)
    written, total = [], 0
    for path in paths[:MAX_FILES]:
        parts = safe_parts(path)
        if not parts:
            continue
        try:
            item = json.loads(gh(api + ["repos/%s/contents/%s?ref=%s" % (slug, quote(path), head)]) or b"")
            if item["type"] != "file" or item["encoding"] != "base64":
                continue
            data = base64.b64decode(item["content"])
        except (ValueError, KeyError, TypeError):
            continue
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            break
        try:
            os.makedirs(os.path.join(root, FILES_DIR, *parts[:-1]), exist_ok=True)
            write_new(os.path.join(root, FILES_DIR, *parts), data)
        except OSError:
            continue        # two paths that are one on this disk (letter case)
        written.append(path)
    if pull(host, slug, pr, gh)[1] != head:
        raise Unreadable("#%s got new commits while it was read; ask again" % pr)
    return ("%s at %s\nBase: %s\nChanged files copied for the review: %d of %d (%d left out; the diff still shows them)"
            % (url, head, base, len(written), count, count - len(written))), written


def main(argv=None):
    ap = argparse.ArgumentParser(prog="review_pr_files.py")
    ap.add_argument("--checkout", required=True)
    ap.add_argument("--pr", required=True)
    ap.add_argument("--repo", default="")
    ap.add_argument("root")
    a = ap.parse_args(argv)
    if not re.fullmatch(r"[0-9]+", a.pr) or not os.path.isdir(a.root) or os.listdir(a.root):
        print("review-pr: needs a PR number and an empty folder", file=sys.stderr)
        return 2
    try:
        read, _ = fill(a.root, *target(a.checkout, a.repo), a.pr)
    except Unreadable as e:
        print("review-pr: %s" % e, file=sys.stderr)
        return 1
    print(read)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
