"""Change one JSON settings file other programs also write, without losing their edits.

`update` applies a change to the file as it is, and publishes only if the file still holds what the change was
made from; when someone else wrote meanwhile, the change is made again on the newer content.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Callable, Optional

from atomic_replace import replace_snapshot

ATTEMPTS = 8


def _read(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def update(path: Path, change: Callable[[dict], None], *, attempts: int = ATTEMPTS) -> bool:
    """Run `change` on the settings at `path` (an empty object when there is no file) and publish them.

    False when `change` left them as they were. Raises ValueError for a file that is not a JSON object, and
    OSError when the file kept changing for every attempt.
    """
    path = Path(path)
    for _ in range(attempts):
        was = _read(path)
        settings = json.loads(was.decode("utf-8")) if was is not None else {}
        if not isinstance(settings, dict):
            raise ValueError(f"{path.name} is not an object")
        before = json.dumps(settings)
        change(settings)
        if json.dumps(settings) == before:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(settings, fh, indent=2)
                fh.write("\n")
            if was is not None:
                os.chmod(tmp, path.stat().st_mode & 0o7777)
            if _read(path) != was:
                continue
            replace_snapshot(Path(tmp), path)
            return True
        finally:
            Path(tmp).unlink(missing_ok=True)
    raise OSError(f"{path.name} kept changing")
