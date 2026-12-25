"""The ag2-sparrow files on disk now, as opposed to the ones this process loaded when it started."""
from __future__ import annotations

import hashlib
import importlib.metadata
import os
from pathlib import Path

PACKAGE = "ag2-sparrow"


def _record() -> "tuple[str, Path] | None":
    """(version, RECORD) of the install this module's own files belong to; None for a source tree."""
    try:
        dist = importlib.metadata.distribution(PACKAGE)
        if not os.path.samefile(dist.locate_file("ag2_sparrow/installed_package.py"), __file__):
            return None
        record = next(f for f in dist.files or [] if f.name == "RECORD" and f.parent.name.endswith(".dist-info"))
        return dist.version, Path(dist.locate_file(record))
    except (importlib.metadata.PackageNotFoundError, StopIteration, OSError, ValueError):
        return None


def version() -> "str | None":
    """The installed version, read from disk each call."""
    found = _record()
    return found[0] if found else None


def changed_at() -> "float | None":
    """When the installed files were last put in place: an installer writes the record folder last."""
    found = _record()
    try:
        return max(found[1].stat().st_mtime, found[1].parent.stat().st_mtime) if found else None
    except OSError:
        return None


def identity() -> "str | None":
    """One word naming this very install: any reinstall changes it, also one of the same version from the same
    files. Made of the record's contents and the times it and its folder were written; None without a record."""
    found = _record()
    try:
        return hashlib.sha256(b"%d %d " % (found[1].stat().st_mtime_ns, found[1].parent.stat().st_mtime_ns)
                              + found[1].read_bytes()).hexdigest()[:16] if found else None
    except OSError:
        return None
