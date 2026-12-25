"""A folder that cannot be looked into: by its rights, and by a stand-in error, since rights do nothing for root."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
from unittest import mock

WAYS = ("stand-in",) if hasattr(os, "geteuid") and os.geteuid() == 0 or os.name == "nt" else ("stand-in", "rights", "no names", "no files")
RIGHTS = {"rights": 0, "no names": 0o300, "no files": 0o400}


@contextlib.contextmanager
def dark(folder: Path, way: str):
    folder = Path(folder)
    if way in RIGHTS:
        before = folder.stat().st_mode
        folder.chmod(RIGHTS[way])
        try:
            yield
        finally:
            folder.chmod(before)
        return

    def refuse(real, answer=None):
        def asked(path=".", *a, **k):
            here = Path(os.fsdecode(path) if not isinstance(path, int) else ".")
            if here == folder or folder in here.parents:
                if answer is not None:
                    return answer
                raise PermissionError(13, "stand-in", str(path))
            return real(path, *a, **k)
        return asked
    with mock.patch.object(os, "scandir", refuse(os.scandir)), mock.patch.object(os, "lstat", refuse(os.lstat)), \
            mock.patch.object(os, "stat", refuse(os.stat)), mock.patch.object(os, "listdir", refuse(os.listdir)), \
            mock.patch.object(Path, "exists", refuse(Path.exists, False)), \
            mock.patch.object(Path, "read_text", refuse(Path.read_text)), mock.patch.object(os.path, "exists", refuse(os.path.exists, False)):
        yield
