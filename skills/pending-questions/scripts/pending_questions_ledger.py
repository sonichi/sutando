"""Locked, atomic file mutation for the pending-questions stores: one lock shared by every
writer of a path, a read-transform-replace under it, and a temp-file + rename that preserves
the file's mode. The lock is the system's own (flock on `<lock>.held`), so it ends with the
process that holds it, however that ended. A held lock makes the write give up after
LOCK_WAIT_SEC, untouched.

Older copies of this skill take a folder, `<lock>`, instead. While both can run, a writer
here also makes that folder, and waits for one an older copy made.

The skill's own: pending_questions_store.RoomDbStore (`under_lock` around status
transitions) and the transitional pending_questions_compat (`update`, the moved mark).
"""
from __future__ import annotations

import contextlib
import os
import tempfile
import time
from pathlib import Path
from typing import Callable, Iterator, Optional

LOCK_WAIT_SEC = 10
NEW_FILE_MODE = 0o644
# Our folder is made without the owner's write bit, in the one call that makes it: whoever has the flock knows such a
# folder is left over. An older copy's folder has the bit. (Windows keeps no such bit: there each folder counts as theirs.)
OUR_FOLDER_MODE = 0o555
# An older copy holds its folder for seconds. One this old, and still the same after a wait, was left by one that was killed.
LEFT_BEHIND_SEC = 600
LEFT_BEHIND_WAIT_SEC = 2


class LedgerError(Exception):
    """A transform declining to write (entry not found, token not unique)."""


class _Held(Exception):
    """Another writer kept the lock."""


def lock_path(pq: Path) -> Path:
    return Path(str(pq) + ".lock")


def _folder(lock: Path) -> Optional[os.stat_result]:
    try:
        return os.lstat(lock)
    except FileNotFoundError:
        return None


def _ours(found: Optional[os.stat_result]) -> bool:
    return found is not None and not found.st_mode & 0o200


def _drop_left_behind(lock: Path, seen: os.stat_result) -> None:
    """Remove the folder `seen` of an older copy. It is moved away first and looked at there: a name can belong to a
    new folder by now, which is put back."""
    aside = lock.with_name(f"{lock.name}.{os.getpid()}.old")
    with contextlib.suppress(OSError):
        os.rename(lock, aside)
        now = os.lstat(aside)
        if (now.st_ino, now.st_mtime_ns) == (seen.st_ino, seen.st_mtime_ns):
            os.rmdir(aside)
        else:
            os.rename(aside, lock)


def _take_folder(lock: Path, deadline: float) -> None:
    """Make the folder older copies look for; under the flock. _Held when one of them keeps it."""
    first, since = None, time.monotonic()
    while True:
        try:
            os.mkdir(lock, OUR_FOLDER_MODE)
            return
        except FileExistsError:
            found = _folder(lock)
        if _ours(found):                    # its maker had the flock that is ours now, so it is gone
            with contextlib.suppress(OSError):
                os.rmdir(lock)
                continue
        elif found is not None:
            if first is None or found.st_ino != first.st_ino:
                first, since = found, time.monotonic()
            if time.time() - found.st_mtime > LEFT_BEHIND_SEC and time.monotonic() - since >= LEFT_BEHIND_WAIT_SEC:
                _drop_left_behind(lock, found)
        if time.monotonic() >= deadline:
            raise _Held
        time.sleep(0.05)


@contextlib.contextmanager
def _held(lock: Path) -> Iterator[None]:
    from file_lock import LockTimeout, locked_file  # noqa: PLC0415 - core's src/ is on the path by now
    deadline = time.monotonic() + LOCK_WAIT_SEC
    try:
        flock = locked_file(Path(str(lock) + ".held"), timeout=LOCK_WAIT_SEC)
        flock.__enter__()
    except LockTimeout:
        raise _Held from None
    try:
        _take_folder(lock, deadline)
        try:
            yield
        finally:
            if _ours(_folder(lock)):
                with contextlib.suppress(OSError):
                    os.rmdir(lock)
    finally:
        flock.__exit__(None, None, None)


def under_lock(lock: Path, fn: Callable[[], object]):
    """(error, result): `fn()` run while holding `lock`; a held lock gives up after LOCK_WAIT_SEC
    with the error and does not run `fn`."""
    try:
        with _held(lock):
            return None, fn()
    except _Held:
        return (f"could not acquire {lock} within {LOCK_WAIT_SEC}s; the file is untouched. Another writer "
                "is running: try again"), None


def replace_file(pq: Path, text: str) -> None:
    """Appear whole at `pq` in one rename; a crash mid-write leaves the old file."""
    try:
        mode = pq.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = NEW_FILE_MODE
    fd, tmp = tempfile.mkstemp(dir=str(pq.parent), prefix=f".{pq.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, pq)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def update(pq: Path, transform: Callable[[str], str]) -> Optional[str]:
    """Read, `transform`, replace — under the lock. Returns an error string (lock
    timeout, or the message of a LedgerError the transform raised) or None."""
    def rewrite() -> Optional[str]:
        old = pq.read_text(encoding="utf-8") if pq.exists() else ""
        try:
            new = transform(old)
        except LedgerError as e:
            return str(e)
        if new != old:
            replace_file(pq, new)
        return None
    err, declined = under_lock(lock_path(pq), rewrite)
    return err or declined
