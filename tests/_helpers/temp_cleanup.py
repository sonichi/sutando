"""Gives a test process one temp folder for everything it and its children make, and removes it at exit.

`import _helpers` is enough. TMPDIR and tempfile point into that folder, so what a child leaves goes too, also one
that was killed. A folder this process asks for elsewhere with tempfile.mkdtemp(dir=...) is removed as well, only
while the very same folder still stands there. Nothing that existed before is ever removed.
SUTANDO_TEST_KEEP_TEMP=1 keeps them, to look at after a failure.
"""
from __future__ import annotations

import atexit
import functools
import os
import re
import shutil
import tempfile
import uuid

# A Unix socket's path may have 104 characters. macOS's own temp folder takes half of them, so a test
# process there gets its folder in /tmp: one more level would leave too few for the names tests add.
PREFIX = "st-"
LONG = 32
_NAME = re.compile(re.escape(PREFIX) + r"[A-Za-z0-9_]{8}")
CALLER_TEMP = tempfile.gettempdir()     # what it was before this process got its own
_made: "list[tuple[str, int, int]]" = []       # path, device, inode
_owner = os.getpid()


def _remove() -> None:
    # A forked child inherits the list and must not remove its parent's folders.
    if os.getpid() != _owner or os.environ.get("SUTANDO_TEST_KEEP_TEMP") == "1":
        return
    for path, dev, ino in reversed(_made):
        if _same(path, dev, ino):
            shutil.rmtree(path, ignore_errors=True)
        if _same(path, dev, ino):       # a test took away the right to enter a folder in it
            _reopen(path)
            for d, inner, _files in os.walk(path):
                for name in inner:      # before the walk enters it
                    _reopen(os.path.join(d, name))
            shutil.rmtree(path, ignore_errors=True)


def _same(path: str, dev: int, ino: int) -> bool:
    try:
        now = os.lstat(path)
    except OSError:
        return False
    return (now.st_dev, now.st_ino) == (dev, ino)


def _reopen(path: str) -> None:
    try:
        if not os.path.islink(path):
            os.chmod(path, 0o700)
    except OSError:
        pass


def _keep_track(path: str) -> str:
    made = os.lstat(path)
    _made.append((os.path.abspath(path), made.st_dev, made.st_ino))
    return path


def folder_without(mark: str, prefix: str) -> str:
    """A new folder, removed at exit, whose path does not hold `mark`: for a test that looks for it in what a
    program prints. tempfile draws its names, this process's own folder's too, from letters that can spell it."""
    if not mark.isalnum() or mark.isdigit() or mark in prefix:
        raise ValueError(f"{mark!r}: a mark needs a letter that {prefix!r} and digits do not make")
    tried = []
    for parent in dict.fromkeys((tempfile.gettempdir(), "/tmp", CALLER_TEMP, "/var/tmp")):
        path = os.path.join(parent, f"{prefix}{uuid.uuid4().int % 10 ** 12:012}")
        if mark in path:
            tried.append(f"{parent}: its path holds {mark!r}")
            continue
        try:
            os.mkdir(path, 0o700)
        except OSError as e:    # missing, or a sandbox that allows only its own temp folder
            tried.append(f"{parent}: {e.strerror}")
            continue
        return _keep_track(path)
    raise RuntimeError(f"no temp folder whose path is free of {mark!r}: set TMPDIR to one. Tried " + "; ".join(tried))


def _new_root(mkdtemp) -> str:
    if len(os.path.realpath(tempfile.gettempdir())) > LONG and os.path.isdir("/tmp"):
        try:
            return mkdtemp(prefix=PREFIX, dir="/tmp")
        except OSError:     # a sandbox that allows only its own temp folder
            pass
    return mkdtemp(prefix=PREFIX)


def install() -> None:
    real = tempfile.mkdtemp
    if getattr(real, "_removed_at_exit", False):
        return
    # A child of a test process is in that one's folder already, or in one that its parent chose there.
    if not any(map(_NAME.fullmatch, os.path.normpath(tempfile.gettempdir()).split(os.sep))):
        root = _keep_track(_new_root(real))
        tempfile.tempdir = root
        for name in ("TMPDIR", "TEMP", "TMP"):
            if name == "TMPDIR" or name in os.environ:
                os.environ[name] = root

    @functools.wraps(real)
    def mkdtemp(*args, **kwargs):
        return _keep_track(real(*args, **kwargs))

    mkdtemp._removed_at_exit = True
    tempfile.mkdtemp = mkdtemp
    atexit.register(_remove)
