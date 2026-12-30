"""Restart recovery for proactively delivered result files.

Bridges claim ``proactive-*.txt`` as ``.sending``; this restores claims a crash
stranded so every adapter applies one collision and failure policy at startup.

A send that may have reached the server is never repeated after a restart. Before the first byte `begin` leaves a
mark beside the message; `clear_send` takes it away once the message was put away, was surely refused, or surely never
left. A message found with a mark was cut off in the middle: it goes to `undelivered/`, with one line to the owner.
In the same folder `unsent_message.Tries` keeps how long a message has been tried (`.tried`).
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import NamedTuple, Optional

try:
    from .file_lock import locked_file
    from .outbox import OwnerState, process_identity
except ImportError:
    from file_lock import locked_file
    from outbox import OwnerState, process_identity

# A claim this process took but had not finished when it died.
_PRIVATE_CLAIM_RE = re.compile(r"^((?:proactive|briefing|insight|friction)-.*\.sending)\.recover-(\d+)-\d+$")
# A bridge's own messages: Telegram claims all of these.
_OWN = ("proactive-", "briefing-", "insight-", "friction-")


_MARKS = ".may-have-arrived"
_HELD: "set[str]" = set()
# Longer than any send takes; a mark that names nobody who can be looked at counts for no longer.
SENDING_AT_MOST_S = 600.0


def note_beside(path: Path, suffix: str) -> Path:
    """Where a note about this message is, whichever of its names it has now."""
    path = Path(path)
    return path.parent / _MARKS / f"{path.name.split('.sending')[0].removesuffix('.txt')}{suffix}"


def _mark_of(path: Path) -> Path:
    return note_beside(path, ".json")


SENDING, BUSY, CUT_OFF, GONE, NO_MARK = "sending", "busy", "cut off", "gone", "no mark"


def begin(path: Path, bridge: str) -> str:
    """Before the first byte of a send, for a message (a claim, or an answer's file) this process is about to post.

    SENDING: its mark is on disk; post it. BUSY: another running bridge is posting it; leave it alone. CUT_OFF: a send
    of it began, and its end is not known. GONE: another took it meanwhile. NO_MARK: the mark could not be written,
    flushed or looked at; do not post, since a crash would post it twice. That a mark can be read is not enough: only a
    flushed one is there after a power cut."""
    mark = _mark_of(path)
    record = {**_new_record(bridge), "of": _identity(path)}
    placed = []

    def place(tmp, at):
        place_new(tmp, at)
        placed.append(at)
        _MINE[str(mark)] = record["id"]
    try:
        if str(mark) in _TO_GO:             # of this process's try before, of which nothing was sent
            _remove_mark(mark, _TO_GO[str(mark)])
            del _TO_GO[str(mark)]
        if str(mark) in _UNSETTLED:         # of an earlier message of this name
            _flush_put_away(Path(path).parent)
            _remove_mark(mark, _UNSETTLED[str(mark)][1])
            del _UNSETTLED[str(mark)]
        # Looked for first, and before the lock: a step that fails below must not hide it.
        standing = begun_by_another(path)
        if not standing:
            _marks_folder(mark)
            with _marks_lock(mark.parent):
                write_flushed(mark, json.dumps(record), place)
            flush_folder(Path(path).parent)     # the folder of the marks is new in it, or the claim's name is
    except FileExistsError:
        standing = begun_by_another(path) or NO_MARK
    except OSError as exc:
        print(f"  [unsent] {Path(path).name}: its send could not be noted, so it waits: {exc}", flush=True)
        if placed:
            clear_send(path)
        return NO_MARK
    if standing:
        return CUT_OFF if standing == BUSY and read_note(mark).get("pid") == os.getpid() else standing
    if not os.path.lexists(path):
        clear_send(path)
        return GONE
    return SENDING


def _identity(path: Path) -> Optional[list]:
    """Tells a message from a later one of its name; it stays through a claim and its release."""
    try:
        found = os.stat(path)
        return [found.st_ino, found.st_mtime_ns]
    except OSError:
        return None


# The marks this process placed, by the random value in each. Only these may it take away for another try.
_MINE: dict = {}
# Those of them that could not be taken away: they do not speak of a send.
_TO_GO: dict = {}

# A mark is created, changed and removed under one lock for all processes. It is held for these steps only, never during
# a send; the system frees it when its holder dies. Who does not get it in time waits with the message.
_LOCK_WAIT_S = 1.0
# What a system answers that has no such lock, ENOLCK for some network folders: then it goes on without.
_NO_LOCK = frozenset({errno.EINVAL, errno.ENOLCK, errno.ENOSYS, getattr(errno, "ENOTSUP", errno.ENOSYS), getattr(errno, "EOPNOTSUPP", errno.ENOSYS)})


@contextlib.contextmanager
def _marks_lock(folder: Path):
    """Yields whether the lock is held: False on a disk that has none. Raises OSError when it cannot be had."""
    held = locked_file(Path(folder) / ".lock", timeout=_LOCK_WAIT_S)
    try:
        held.__enter__()
    except OSError as exc:
        if exc.errno not in _NO_LOCK:
            raise
        yield False
        return
    try:
        yield True
    finally:
        held.__exit__(None, None, None)


def _new_record(bridge: str = "") -> dict:
    return {"bridge": bridge, "pid": os.getpid(), "start": process_identity(os.getpid()).start_usec, "id": uuid.uuid4().hex}


def _remove_mark(mark: Path, known: Optional[str]) -> None:
    """Take this very mark away, not one another process placed since. Raises OSError."""
    if not mark.parent.is_dir():
        return
    with _marks_lock(mark.parent):
        if read_note(mark).get("id") == known:
            mark.unlink(missing_ok=True)


def not_ours(path: Path) -> str:
    """BUSY, CUT_OFF or NO_MARK for a message with a mark this process did not place, or that cannot be looked at; ""
    without one. What this process knows about its own tries says nothing about that send."""
    mark = _mark_of(path)
    mine = _MINE.get(str(mark))
    return "" if mine is not None and read_note(mark).get("id") == mine else begun_by_another(path)


def begun_by_another(path: Path) -> str:
    """BUSY, CUT_OFF or NO_MARK as in `begin`, for a message whose mark another process places when it posts; "" when
    none has begun."""
    mark = _mark_of(path)
    try:
        os.lstat(mark)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError:
        return NO_MARK
    return BUSY if _sender_is_live(mark, read_note(mark)) else CUT_OFF


def place_new(tmp: Path, at: Path) -> bool:
    """Give a whole, flushed file its name, never over another: with a link. True when that was possible. On a disk that
    has no links the name is created instead, and only one can win that too; for an instant it is there and empty."""
    try:
        os.link(tmp, at)
        return True
    except OSError as exc:
        if exc.errno not in _NO_LINK:
            raise
    fd = os.open(at, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o644)
    try:
        with open(fd, "wb") as fh:
            fh.write(Path(tmp).read_bytes())
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(at)
        raise
    return False


def write_flushed(target: Path, text: str, place) -> None:
    """Whole and flushed under a private name first; `place` is place_new (never over another) or os.replace; then the
    folder is flushed, so that the name outlives a crash of the computer too. Raises OSError when a step fails."""
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        place(tmp, target)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
    flush_folder(target.parent)


# What a system answers that has no such thing for a folder, as some network folders; every other error is a failure.
_NO_FOLDER_FLUSH = frozenset(getattr(errno, name, errno.EINVAL) for name in ("EINVAL", "ENOTSUP", "EOPNOTSUPP", "ENOSYS"))
# The same for a link. EPERM is what some formats answer; where it is a real refusal, creating the file fails as well.
_NO_LINK = _NO_FOLDER_FLUSH | {errno.EPERM}


def flush_folder(folder: Path) -> bool:
    """False where folders cannot be flushed at all, as on Windows: there a new name may be lost in a power cut, so a
    message may come twice after one. That does less harm than holding all of them. Raises OSError when it failed."""
    if os.name == "nt":
        return False
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
        return True
    except OSError as exc:
        if exc.errno in _NO_FOLDER_FLUSH:
            return False
        raise
    finally:
        os.close(fd)


def flush_existing(path: Path) -> None:
    """The same for a file that is there already, maybe since before a crash. Raises OSError."""
    fd = os.open(path, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    flush_folder(path.parent)


def _marks_folder(mark: Path) -> None:
    if not mark.parent.is_dir():
        try:
            mark.parent.mkdir(exist_ok=True)
        except FileExistsError as exc:      # something else has its name; not to be taken for a mark that is there
            raise NotADirectoryError(str(exc)) from None


# Messages that left the queue, while that could not be flushed yet, and which mark each has: it stays.
_UNSETTLED: dict = {}


def _flush_put_away(results: Path) -> None:
    """The folders a message goes to, then the one it left, in which those folders may be new. Raises OSError."""
    archive = results / "archive"
    months = sorted(archive.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]")) if archive.is_dir() else []
    for folder in (results / "undelivered", *months[-1:], archive):
        if folder.is_dir():
            flush_folder(folder)
    flush_folder(results)


def settle(path: Path, record: Optional[dict] = None) -> bool:
    """This message left the queue for good. That is flushed before its mark goes, or a power cut could bring it back
    without one, to be sent again. False while it is still there, or could not be flushed: `settle_rest` tries again.
    `record`: what its mark said when that was decided; one that was placed since is not touched."""
    if os.path.lexists(path):
        return False
    mark = _mark_of(path)
    record = read_note(mark) if record is None else record
    if not_ours(path) == BUSY and record.get("pid") != os.getpid():
        return True         # another process is sending one of this name: its mark is its own to remove
    _, known = _UNSETTLED.get(str(mark), (path, record.get("id")))
    _MINE.pop(str(mark), None)
    _TO_GO.pop(str(mark), None)
    try:
        _flush_put_away(Path(path).parent)
        _remove_mark(mark, known)
    except FileNotFoundError:       # the whole folder is gone, and the mark with it
        pass
    except OSError as exc:
        if str(mark) not in _UNSETTLED:
            print(f"  [unsent] {Path(path).name}: its mark stays until its folder is flushed: {exc}", flush=True)
        _UNSETTLED[str(mark)] = (Path(path), known)
        return False
    _UNSETTLED.pop(str(mark), None)
    return True


def settle_rest() -> None:
    for path, _ in list(_UNSETTLED.values()):
        settle(path)


class Marks(NamedTuple):
    """What a folder can do for the marks: why none can be placed, "" when one can; whether one surely outlives a power
    cut; and whether the disk has links, and locks."""
    why: str
    sure: bool = False
    links: bool = False
    locks: bool = False


def try_a_mark(results_dir: Path) -> Marks:
    """For the health check, tried on files of its own."""
    folder = Path(results_dir) / _MARKS
    probe = (folder if folder.is_dir() else Path(results_dir)) / f".probe-{os.getpid()}"
    try:
        linked = []
        with _marks_lock(probe.parent) as locks:
            write_flushed(probe, "", lambda tmp, at: linked.append(place_new(tmp, at)))
        return Marks("", flush_folder(Path(results_dir)), linked[0], locks)
    except OSError as exc:
        return Marks(f"{type(exc).__name__}: {exc.strerror or exc}")
    finally:
        for mine in (probe, *([] if folder.is_dir() else [probe.parent / ".lock"])):
            with contextlib.suppress(OSError):
                mine.unlink(missing_ok=True)


def clear_send(path: Path) -> bool:
    """Take the mark away for another try, when surely nothing was sent: only the one this process placed for it, never
    an older one or another process's. Not flushed: a mark that is back after a power cut only keeps the message from
    being sent. One that is put away goes through `settle`."""
    mark = _mark_of(path)
    known = _MINE.get(str(mark))
    if known is None:
        return False
    try:
        _remove_mark(mark, known)
    except OSError as exc:
        print(f"  [unsent] {Path(path).name}: the mark of its send was not removed: {exc}", flush=True)
        _TO_GO[str(mark)] = known       # still known as ours, so that the next try does not take it for a send
        return False
    del _MINE[str(mark)]
    return True


def was_told(path: Path) -> bool:
    """Whether the owner has heard already that this message is not sent again."""
    return read_note(_mark_of(path)).get("told") is True


def note_told(path: Path) -> None:
    _add_to_mark(path, told=True)


def ended_as(path: Path) -> Optional[str]:
    """How this message was ended, for one that is ended and whose owner may not know yet: only the line is still owed."""
    return read_note(_mark_of(path)).get("ended")


def note_ended(path: Path, what: str) -> None:
    _add_to_mark(path, ended=what)


def said_already(path: Path) -> list:
    """Which of the lines about this message are written."""
    said = read_note(_mark_of(path)).get("said")
    return said if isinstance(said, list) else []


def note_said(path: Path, lines: list) -> None:
    _add_to_mark(path, said=lines)


def _add_to_mark(path: Path, **facts) -> None:
    """Without them on disk the message is still never sent again, as the mark itself is; only a line may come twice."""
    mark = _mark_of(path)
    with contextlib.suppress(OSError):
        _marks_folder(mark)
        with _marks_lock(mark.parent):
            known = read_note(mark)
            if known or os.path.lexists(mark):
                write_flushed(mark, json.dumps({**known, **facts}), os.replace)
                return
            record = {**_new_record(), **facts}
            write_flushed(mark, json.dumps(record), place_new)
            _MINE[str(mark)] = record["id"]


def hold(path: Path) -> None:
    """Leave this message alone until the next start: it is not to be sent, and could not be put away."""
    _HELD.add(str(path))


def let_go(path: Path) -> None:
    _HELD.discard(str(path))


def is_held(path: Path) -> bool:
    return str(path) in _HELD


def read_note(mark: Path) -> dict:
    """What a note says; {} when there is none or it cannot be read."""
    try:
        record = json.loads(mark.read_text(encoding="utf-8"))
        return record if isinstance(record, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_anothers(pid: int) -> bool:
    """Whether another user's process has this pid now: no bridge of ours."""
    if os.name == "nt":
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        pass
    return False


def _sender_is_live(mark: Path, record: dict) -> bool:
    """Whether the bridge that began the send still runs. A pid given to another process since is not it. Where that
    cannot be told, the mark counts for as long as a send can take, and no longer."""
    try:
        lately = abs(time.time() - mark.stat().st_mtime) < SENDING_AT_MOST_S
    except OSError:
        return False
    if not record:
        return lately       # being written just now (`place_new`), or damaged
    pid = record.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    now = process_identity(pid)
    if now.state == OwnerState.DEAD:
        return False
    if None not in (now.start_usec, record.get("start")):
        return now.start_usec == record["start"]
    return lately and not _is_anothers(pid)


def claim_for_delivery(path: Path, recipient: Optional[object]) -> Optional[Path]:
    """Claim only when a recipient exists: a claim moves the file out of the
    ``*.txt`` glob every other bridge polls, stranding mail meant for a peer."""
    if recipient is None:
        return None
    claim = path.with_suffix(".sending")
    # link, not rename: POSIX rename REPLACES an existing claim and destroys a
    # peer's in-flight body. link fails with EEXIST, which is the collision gate.
    try:
        os.link(path, claim)
    except (FileExistsError, FileNotFoundError):
        return None
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    return claim


def release_claim(claim: Path, target: "Optional[Path]" = None) -> bool:
    """Return a ``.sending`` claim to the polling stream; True if released.
    Deleting it instead discards a message that is still being written.
    ``target`` overrides the ``.txt`` sibling for pid-scoped claim names."""
    if target is None:
        target = claim.with_suffix(".txt")
    try:
        # Same clobber hazard as the claim: exists()-then-rename is check-then-act.
        os.link(claim, target)
        claim.unlink()
        return True
    except (FileExistsError, FileNotFoundError):
        return False
    except OSError as exc:
        print(f"  [proactive] could not release claim {claim.name}: {exc}", flush=True)
        return False


def _recovery_target(name: str) -> Optional[str]:
    """Map a claim name to its ``.txt`` destination, or None if not a claim.
    The private ``.recover-`` form counts: a crash must not strand it unscanned."""
    match = _PRIVATE_CLAIM_RE.match(name)
    base = match.group(1) if match else name
    if not (base.startswith(_OWN) and base.endswith(".sending")):
        return None
    return base[: -len(".sending")] + ".txt"


def claim_owner_may_be_alive(pid: int) -> bool:
    """Only confirmed process death authorizes reclaiming its in-flight body."""
    return process_identity(pid).state != OwnerState.DEAD


def _holder_is_live(name: str) -> bool:
    """True if a private claim's owner is alive or cannot be inspected."""
    match = _PRIVATE_CLAIM_RE.match(name)
    if not match:
        return False
    return claim_owner_may_be_alive(int(match.group(2)))


def _end_cut_off(claim: Path, results_dir: Path, bridge: str) -> None:
    """Put a claim away whose send was cut off. While that fails it stays a claim with its mark: never sent again."""
    try:
        from unsent_message import Fate, Send, Tries
    except ImportError:  # pragma: no cover - the package has no bridge that claims this way
        return
    if Send(claim, results_dir, bridge, Tries()).end(Fate.UNCONFIRMED):
        print(f"  [startup] {claim.name}: its send was cut off, so it may have arrived; not sent again", flush=True)


def _sweep_marks(results_dir: Path) -> None:
    """Remove marks whose message is gone, or was written anew: a crash came between putting it away and the mark."""
    try:
        marks = sorted((results_dir / _MARKS).glob("*.json"))
        tried = sorted((results_dir / _MARKS).glob("*.tried"))
        names = {p.name for p in results_dir.iterdir()}
    except OSError:
        return
    for note in tried:
        if f"{note.stem}.txt" not in names and not any(n.startswith(f"{note.stem}.sending") for n in names):
            note.unlink(missing_ok=True)
    for mark in marks:
        record = read_note(mark)
        claimed = any(n.startswith(f"{mark.stem}.sending") for n in names)
        # Under its own name: the message itself, unless a later one took the name after it was put away.
        answer = f"{mark.stem}.txt" in names and (
            not mark.stem.startswith("proactive-") or record.get("of") in (None, _identity(results_dir / f"{mark.stem}.txt")))
        if not claimed and not answer and not _sender_is_live(mark, record):
            settle(results_dir / f"{mark.stem}.sending", record)        # nothing is said: the message was put away


def recover_orphan_sending_files(results_dir: Path, bridge: str = "discord") -> int:
    """Restore orphan ``proactive-*.sending`` claims to the polling stream; one whose send had begun is put away
    instead. `bridge` tells the owner when the mark names none."""
    if not results_dir.exists():
        return 0
    _sweep_marks(results_dir)

    recovered = 0
    seq = 0
    for orphan in sorted(results_dir.iterdir()):
        target_name = _recovery_target(orphan.name)
        if target_name is None:
            continue
        # A private claim whose owner is still running is mid-recovery, not orphaned.
        # Say so: silence here cannot be told from a body stranded behind a reused pid.
        if _holder_is_live(orphan.name):
            print(f"  [startup] deferring {orphan.name}: holder still running", flush=True)
            continue

        try:
            os.lstat(_mark_of(orphan))
            record = read_note(_mark_of(orphan))
        except (FileNotFoundError, NotADirectoryError):
            record = None
        except OSError as exc:
            print(f"  [startup] leaving {orphan.name}: whether its send began cannot be looked up ({exc})", flush=True)
            continue
        if record is not None and _sender_is_live(_mark_of(orphan), record):
            print(f"  [startup] leaving {orphan.name}: a running bridge is sending it", flush=True)
            continue
        if record is not None:
            _end_cut_off(orphan, results_dir, str(record.get("bridge") or bridge))
            continue

        target = orphan.with_name(target_name)
        # Derive from the BASE claim name, never from orphan.name: re-suffixing an
        # already-private name yields one this scan no longer matches.
        base = target_name[: -len(".txt")] + ".sending"
        private = orphan.with_name(f"{base}.recover-{os.getpid()}-{seq}")
        seq += 1
        try:
            # link, not rename: rename REPLACES a colliding private claim and
            # destroys its body. EEXIST is the gate, exactly as claim_for_delivery.
            os.link(orphan, private)
        except FileExistsError:
            print(
                f"  [startup] skipping {orphan.name}: {private.name} already holds a body",
                flush=True,
            )
            continue
        except FileNotFoundError:
            continue  # another recovery took this claim first
        except OSError as exc:
            print(f"  [startup] failed to recover {orphan.name}: {exc}", flush=True)
            continue
        try:
            orphan.unlink()
        except FileNotFoundError:
            pass

        try:
            if target.exists():
                # Both names on ONE inode = a claim whose unlink never ran; the
                # .txt is already correct. Different inodes ARE a real collision.
                if private.stat().st_ino == target.stat().st_ino:
                    private.unlink()
                    print(
                        f"  [startup] dropped half-made claim {orphan.name} "
                        f"(same inode as {target.name}; claim never completed)",
                        flush=True,
                    )
                    continue
                # A real collision never justifies deleting a body: put the claim
                # back if the name is free, else keep it under the private name.
                restore = orphan.with_name(base)
                try:
                    os.link(private, restore)
                    private.unlink()
                    stranded = restore.name
                except (FileExistsError, OSError):
                    stranded = private.name
                print(
                    f"  [startup] skipping orphan recovery: {target.name} "
                    f"already exists (collision with {stranded})",
                    flush=True,
                )
                continue
            os.link(private, target)
            private.unlink()
            recovered += 1
            print(f"  [startup] recovered orphan {orphan.name} → {target.name}", flush=True)
        except FileNotFoundError:
            # Another process recovered the same claim first.
            pass
        except Exception as exc:
            print(f"  [startup] failed to recover {orphan.name}: {exc}", flush=True)

    if recovered:
        print(f"  [startup] recovered {recovered} orphan .sending file(s)", flush=True)
    return recovered
