#!/usr/bin/env python3
"""Fill a folder with what a confined PR review may read: the PR's diff and its changed files, nothing else.

    review_pr_files.py --checkout ROOT --pr N [--repo [host/]owner/repo] DIR

Without --repo, the repo and its GitHub host are those of the checkout ROOT, whatever the caller's folder or
environment say. With it, ROOT is not asked, so an install without a .git can still review a named repo.
Everything is read at one head commit: DIR, which must exist and be empty, gets PR.diff and, under files/,
each changed text file as of it, and what was read is printed: the PR's URL, that commit, its base commit,
and how many changed files were left out. When the PR's head has moved by the end, nothing is reviewed:
exit 1 with one line on stderr, as for a PR that cannot be read.

A binary, a submodule, a removed file, a path that would leave DIR and what does not fit the limits are left
out; the diff always has them. A symlink comes as a plain file holding its target's name. The files come in
batches: a review costs at most MAX_CALLS requests and READ_SECONDS in all.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import quote, urlparse

DIFF_NAME = "PR.diff"
# One folder down: codex takes an AGENTS.md, a skill or a .codex/ in the folder it starts in as its own.
FILES_DIR = "files"
MAX_FILES = 300
MAX_TOTAL_BYTES = 20 * 1024 * 1024
BATCH = 50
MAX_BIG = 6         # files too long for a batch, each its own request
# The repo, the PR before and after, the diff, the batches and the big files.
MAX_CALLS = 4 + MAX_FILES // BATCH + MAX_BIG
READ_SECONDS = 90


class Unreadable(RuntimeError):
    """The PR cannot be read as one revision, so there is nothing to review."""


def gh_env():
    """The environment without what points gh or git at another repo or host than the checkout's."""
    return {k: v for k, v in os.environ.items() if k not in ("GH_REPO", "GH_HOST") and not k.startswith("GIT_")}


class Gh:
    """gh, bounded: MAX_CALLS calls and READ_SECONDS for all of them together. A call gives bytes, or None."""

    def __init__(self, seconds=READ_SECONDS):
        self.calls, self.end = 0, time.monotonic() + seconds

    def __call__(self, args, cwd=None, body=None):
        self.calls += 1
        left = self.end - time.monotonic()
        if self.calls > MAX_CALLS or left <= 0:
            raise Unreadable("reading it took more than %d requests or %d seconds" % (MAX_CALLS, READ_SECONDS))
        try:
            proc = subprocess.run(["gh", *args], capture_output=True, input=body or b"", timeout=left, env=gh_env(), cwd=cwd)
        except subprocess.TimeoutExpired:
            raise Unreadable("GitHub did not answer within %d seconds" % READ_SECONDS)
        except OSError:
            return None
        return proc.stdout if proc.returncode == 0 else None


def target(checkout, repo, gh):
    """(host, owner/name) of the repo to read."""
    if repo:
        host, slug = (repo.split("/", 1) if repo.count("/") == 2 else ("github.com", repo))
    else:
        try:
            url = urlparse(json.loads(gh(["repo", "view", "--json", "url"], cwd=checkout) or b"")["url"])
            host, slug = url.hostname or "", url.path.strip("/")
        except (ValueError, KeyError, TypeError):
            raise Unreadable("this install has no GitHub repo of its own to look a bare number up in "
                             "(no git remote, or gh is not signed in); the owner can name one: owner/repo#N")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host) or not re.fullmatch(
            r"[A-Za-z0-9_.][A-Za-z0-9_.-]*/[A-Za-z0-9_.][A-Za-z0-9_.-]*", slug):
        raise Unreadable("'%s' is not owner/repo" % (repo or slug))
    return host, slug


def safe_parts(path):
    """The components of a repo path that stays inside the folder, or None."""
    if not isinstance(path, str) or "\x00" in path or "\\" in path:
        return None
    parts = path.split("/")
    return None if any(p in ("", ".", "..") for p in parts) else parts


def write_new(path, data):
    """A new file only: O_EXCL refuses whatever is there already, a symlink included."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def blobs(host, slug, head, paths, gh):
    """{path: text} of the text files among `paths` at commit `head`, in one request; None for one that is
    too long to come this way."""
    owner, name = slug.split("/")
    ask = " ".join("f%d: object(expression: %s) {... on Blob {text isTruncated}}" % (i, json.dumps("%s:%s" % (head, p)))
                   for i, p in enumerate(paths))
    query = "query {repository(owner: %s, name: %s) {%s}}" % (json.dumps(owner), json.dumps(name), ask)
    try:
        found = json.loads(gh(["api", "graphql", "--hostname", host, "--input", "-"],
                              body=json.dumps({"query": query}).encode()) or b"")["data"]["repository"]
        got = {p: found.get("f%d" % i) or {} for i, p in enumerate(paths)}
        return {p: None if b.get("isTruncated") else b["text"] for p, b in got.items() if isinstance(b.get("text"), str)}
    except (ValueError, KeyError, TypeError, AttributeError):
        return {}


def pull(host, slug, pr, gh):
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


def fill(root, host, slug, pr, gh):
    """Write the diff and the changed files of one head commit into `root`; (what was read as text, paths written)."""
    url, head, base, paths, count = pull(host, slug, pr, gh)
    diff = gh(["api", "--hostname", host, "-H", "Accept: application/vnd.github.diff",
               "repos/%s/compare/%s...%s" % (slug, base, head)])
    if not diff or not diff.strip():
        raise Unreadable("empty or unreadable diff for #%s" % pr)
    write_new(os.path.join(root, DIFF_NAME), diff)
    written, total, big = [], 0, 0
    wanted = [p for p in paths if safe_parts(p)][:MAX_FILES]
    for at in range(0, len(wanted), BATCH):
        for path, text in blobs(host, slug, head, wanted[at:at + BATCH], gh).items():
            if text is None:
                big += 1
                data = gh(["api", "--hostname", host, "-H", "Accept: application/vnd.github.raw",
                           "repos/%s/contents/%s?ref=%s" % (slug, quote(path), head)]) if big <= MAX_BIG else None
            else:
                data = text.encode("utf-8", "surrogatepass")
            if data is None:
                continue
            parts = safe_parts(path)
            total += len(data)
            if total > MAX_TOTAL_BYTES:
                break
            try:
                os.makedirs(os.path.join(root, FILES_DIR, *parts[:-1]), exist_ok=True)
                write_new(os.path.join(root, FILES_DIR, *parts), data)
            except OSError:
                continue        # two paths that are one on this disk (letter case)
            written.append(path)
        if total > MAX_TOTAL_BYTES:
            break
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
        gh = Gh()
        read, _ = fill(a.root, *target(a.checkout, a.repo, gh), a.pr, gh)
    except Unreadable as e:
        print("review-pr: %s" % e, file=sys.stderr)
        return 1
    print(read)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
