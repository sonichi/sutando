"""Removes at exit every temp folder this process made with tempfile.mkdtemp().

`import _helpers` is enough. Only folders made after that import, by this process, are touched,
and only while the very same folder still stands there: nothing that existed before is ever removed.
SUTANDO_TEST_KEEP_TEMP=1 keeps them, to look at after a failure.
"""
from __future__ import annotations

import atexit
import functools
import os
import shutil
import tempfile

_made: "list[tuple[str, int, int]]" = []       # path, device, inode
_owner = os.getpid()


def _remove() -> None:
    # A forked child inherits the list and must not remove its parent's folders.
    if os.getpid() != _owner or os.environ.get("SUTANDO_TEST_KEEP_TEMP") == "1":
        return
    for path, dev, ino in _made:
        try:
            now = os.lstat(path)
        except OSError:
            continue
        if (now.st_dev, now.st_ino) == (dev, ino):
            shutil.rmtree(path, ignore_errors=True)


def install() -> None:
    real = tempfile.mkdtemp
    if getattr(real, "_removed_at_exit", False):
        return

    @functools.wraps(real)
    def mkdtemp(*args, **kwargs):
        path = real(*args, **kwargs)
        made = os.lstat(path)
        _made.append((os.path.abspath(path), made.st_dev, made.st_ino))
        return path

    mkdtemp._removed_at_exit = True
    tempfile.mkdtemp = mkdtemp
    atexit.register(_remove)
