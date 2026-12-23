#!/usr/bin/env python3
"""Fill a folder with what a confined PR review may read: the PR's diff and its changed files, nothing else.

    review_pr_files.py --pr N [--repo owner/repo] DIR < diff

DIR must exist and be empty. It gets PR.diff and each changed regular file as of the head commit, fetched
with `gh`. A symlink, a submodule, a removed file and a path that would leave DIR are skipped, and so is
what does not fit the limits; the diff always has them. Exit 1 when the PR's file list cannot be read.
"""
import argparse
import base64
import binascii
import json
import os
import re
import subprocess
import sys
from urllib.parse import quote, urlparse

DIFF_NAME = "PR.diff"
MAX_FILES = 300
MAX_TOTAL_BYTES = 20 * 1024 * 1024


def gh(args):
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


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


def fill(root, pr, repo, diff, gh=gh):
    """Write the diff and the changed files into `root`; the paths written, or None when gh gave no list."""
    write_new(os.path.join(root, DIFF_NAME), diff)
    try:
        meta = json.loads(gh(["pr", "view", *(["-R", repo] if repo else []), pr, "--json", "url,headRefOid,files"]) or "")
        slug = "/".join(urlparse(meta["url"]).path.strip("/").split("/")[:2])
        sha, paths = meta["headRefOid"], [f["path"] for f in meta["files"]]
    except (ValueError, KeyError, TypeError):
        return None
    written, total = [], 0
    for path in paths[:MAX_FILES]:
        parts = safe_parts(path)
        if not parts:
            continue
        try:
            item = json.loads(gh(["api", "repos/%s/contents/%s?ref=%s" % (slug, quote(path), quote(sha))]) or "")
            if item["type"] != "file" or item["encoding"] != "base64":
                continue
            data = base64.b64decode(item["content"])
        except (ValueError, KeyError, TypeError, binascii.Error):
            continue
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            break
        try:
            os.makedirs(os.path.join(root, *parts[:-1]), exist_ok=True)
            write_new(os.path.join(root, *parts), data)
        except OSError:
            continue        # two paths that are one on this disk (letter case), or PR.diff itself
        written.append(path)
    return written


def main(argv=None):
    ap = argparse.ArgumentParser(prog="review_pr_files.py")
    ap.add_argument("--pr", required=True)
    ap.add_argument("--repo", default="")
    ap.add_argument("root")
    a = ap.parse_args(argv)
    if not re.fullmatch(r"[0-9]+", a.pr) or not os.path.isdir(a.root) or os.listdir(a.root):
        print("review_pr_files: needs a PR number and an empty folder", file=sys.stderr)
        return 2
    return 1 if fill(a.root, a.pr, a.repo, sys.stdin.buffer.read()) is None else 0


if __name__ == "__main__":
    raise SystemExit(main())
