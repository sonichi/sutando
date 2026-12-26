"""The repository's own files, for tests that scan the source tree.

A walk of the folders also finds what git ignores: a package's build folder, types a tool
installed. Those copies are not the repository's code and differ from machine to machine.
"""
from __future__ import annotations

import subprocess
from pathlib import Path


def repo_files(repo: Path, *roots: str) -> "list[Path]":
    """Every file under `roots` that is tracked or new and not ignored, sorted, as absolute paths."""
    out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *roots],
                         cwd=repo, capture_output=True, text=True, check=True).stdout
    files = (Path(repo) / name for name in set(out.split("\0")) if name)
    return sorted(p for p in files if p.is_file())
