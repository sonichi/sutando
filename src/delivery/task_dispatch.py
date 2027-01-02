#!/usr/bin/env python3
"""Consumer-side dispatch policy shared by every external task-notifier.

`src/watch-tasks-stream.sh` is the detection layer for all core runtimes and
emits `TASK_FILE: <name>` wakes. The external notifiers (Codex, agy, Claude
standalone) consume those wakes, and each one answers the same two questions
of the same on-disk state: "does this task already have a delivered result?"
and "which pending task goes next?". Three hand-rolled bash copies answered
them, and the copies were wrong the same way: `[ -f results/<f> ]` read an
empty placeholder as delivered, and `find -name "<stem>-[0-9]*.txt"` took
another task's `task-x-1-other.txt` for `task-x`'s epoch archive.

This module is the one owner (CLAUDE.md "Shared adapter policy"). Completion
is `find_ready_result`: `local_task_protocol.iter_result_candidates` (every
archive layout, all-digits epoch suffix, live first) walked with
`delivery.readiness.read_ready_result` (whitespace-only is not ready) until a
candidate is READY — an existing empty live placeholder must not hide a ready
archived body. `watch-tasks-stream.sh`'s `handler_result_exists` and every
notifier call it through `has-result`; order is `task_priority`.
Runtime-specific holds stay in the calling bash: the optional-handler probe and
the fallback receipt it is gated on (both need `--runtime`), and the receipt
cleanup.

CLI, for bash callers with only an interpreter path:

    task_dispatch.py has-result <results_dir> <filename> [--task-file P]  # exit 0/1
    task_dispatch.py wake-turn <tasks_dir> <filename>                  # exit 0 = a woken task's new turn
    task_dispatch.py find-ready <results_dir> <filename>                 # prints path, exit 0/1
    task_dispatch.py head-abandoned <results_dir> <filename> <payload>  # exit 0 = drop the queue head
    task_dispatch.py pending-candidates <tasks_dir> <results_dir> [--claims-dir D]
    task_dispatch.py next-pending <tasks_dir> <results_dir> [--claims-dir D]
    task_dispatch.py inflight-mark <inflight_dir> <filename> <incarnation>
    task_dispatch.py inflight-live <inflight_dir> <filename> <incarnation>   # exit 0/1
    task_dispatch.py inflight-clear <inflight_dir> <filename>
    task_dispatch.py partial-mark <partial_dir> <filename> <incarnation>   # composer text on stdin, optional
    task_dispatch.py partial-leftover <partial_dir> <filename> <incarnation>   # prints text, exit 0/1
    task_dispatch.py announced-entry <tasks_dir> <announced> [--resolved <payload_dir>]  # prints key<TAB>payload, exit 0/1

`announced-entry` is the one reading of a watcher's `TASK_FILE:` line: a bare name is a file in
`tasks_dir`; an absolute path is what a resolver-backed watcher announces (the payload a delivery
sentinel stands for) and is accepted only from such a watcher, and only inside the payload store the
caller names (`--resolved <payload_dir>`). The key is what every result, marker and queue entry is
filed under; the payload is what the prompt tells the session to read.

`inflight-*` is the at-most-once record a notifier keeps between a confirmed submit and a
ready result, keyed to the core incarnation, because terminal history is a lossy record.

`partial-*` is the same at-most-once record, kept in its own directory, for a paste a
notifier cut short -- plus (optionally) the exact composer text that attempt left behind,
so a later attempt can prove a garbled, non-boundary leftover sitting in the composer is
its OWN failed typing (safe to clear) rather than guess from character counts alone.

`find-ready` exists because "does a ready result exist" and "read what it says" must resolve
to the SAME file: a caller that re-derives the live path after `has-result` says yes can be
answering about an archived body while reading an untouched live placeholder instead.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # lint-workspace-resolution: allow-repo-root
if sys.platform == "win32":  # a bare `bash` there can be the WSL launcher (src/host_bash.py)
    from host_bash import bash_exe  # noqa: E402
else:
    def bash_exe() -> str:
        return "bash"

from delivery.readiness import read_ready_result  # noqa: E402

from local_task_protocol import (index_result_candidates, iter_result_candidates,  # noqa: E402
                                 parse_task_headers)

from task_priority import parse_priority_from_file, sort_tasks_by_priority  # noqa: E402

__all__ = [
    "find_ready_result", "has_ready_result", "find_ready_result_for_filename", "ready_result_filenames",
    "pending_candidates", "next_pending_task",
    "mark_inflight", "inflight_is_live", "clear_inflight",
    "mark_partial_paste", "partial_paste_leftover",
    "announced_entry", "turn_answered",
]


def announced_entry(tasks_dir: "Path | str", announced: str, *,
                    payload_dir: "Path | str | None" = None) -> "tuple[str, Path] | None":
    """(queue key, payload path) for one `TASK_FILE:` announcement, or None to refuse it.

    A bare name is a file in `tasks_dir`. An absolute path is accepted only when the
    caller runs a resolver-backed watcher and says where that watcher's payloads live
    (`payload_dir`, the owning workspace's task store), only for an existing regular
    file directly inside it; its basename is the key. Anything else (empty, traversal,
    a relative path, any absolute path when no `payload_dir` is given, a file anywhere
    else) is refused: the caller then types nothing.
    """
    if not announced or ".." in announced:
        return None
    absolute = announced.startswith("/")
    if os.name == "nt":
        # An absolute path there starts with a drive, in either slash; a rooted `/x` names no file.
        announced = announced.replace("\\", "/")
        absolute = re.match(r"[A-Za-z]:/", announced) is not None
    if "/" not in announced:
        return announced, Path(tasks_dir) / announced
    if payload_dir is None or not absolute:
        return None
    payload = Path(announced)
    if not payload.name or payload.resolve().parent != Path(payload_dir).resolve() or not payload.is_file():
        return None
    return payload.name, payload


def _task_id_for_filename(filename: str) -> str:
    """The one place a task filename is stripped to its id — has-result and find-ready must agree."""
    return filename[:-4] if filename.endswith(".txt") else filename


def find_ready_result(results_dir: "Path | str", task_id: str, *,
                      reader=read_ready_result) -> "Path | None":
    """First result file for `task_id` whose body `reader` accepts, or None.

    Candidates come from `iter_result_candidates` (traversal ids yield none) in
    its precedence, and EVERY one is read until a body is ready: a live
    `results/<id>.txt` can exist empty while the delivered answer sits in an
    archive, and stopping at the first existing path reads that completed task
    as pending. `reader` is the readiness contract, injected so a test can pin
    the walk without re-stating what "ready" means.
    """
    for candidate in iter_result_candidates(Path(results_dir), task_id):
        if reader(candidate) is not None:
            return candidate
    return None


def find_ready_result_for_filename(results_dir: "Path | str", filename: str, *,
                                   reader=read_ready_result) -> "Path | None":
    """`find_ready_result` keyed by task FILENAME (`has_ready_result`'s own id derivation).

    Exists so a caller that already asked `has_ready_result` "does one exist" can ask this
    "which path is it" without re-deriving `task_id` a second, possibly divergent way — and so
    it can read THAT path's body instead of assuming the live one backs every ready result.
    """
    return find_ready_result(results_dir, _task_id_for_filename(filename), reader=reader)


def head_abandoned(results_dir: "Path | str", filename: str, payload: "Path | str") -> bool:
    """True iff a queued or submitted task can never resolve: no ready result and its payload is gone.

    A task archived without a result findable here (never answered, or answered and its
    result removed by another consumer) would otherwise hold a notifier's queue head, or
    its in-flight wait, forever, blocking every task behind it.
    """
    return not Path(payload).exists() and not has_ready_result(results_dir, filename)


def has_ready_result(results_dir: "Path | str", filename: str, *,
                     task_file: "Path | str | None" = None) -> bool:
    """True iff task file `filename` has a ready result, live or in any archive layout.

    An empty or whitespace-only file — live or archived — is not a delivery and
    does not stop the search; `find_ready_result` walks past it. With `task_file` a wake
    turn, a result older than that file answered an earlier turn of the same id, not this one.
    """
    return find_ready_result_for_filename(results_dir, filename, reader=_turn_reader(task_file)) is not None


def _turn_reader(task_file):
    """`read_ready_result`, or for a wake turn one that refuses a result older than its task file."""
    since = _mtime(task_file) if task_file is not None and is_wake_turn(task_file) else None
    if since is None:
        return read_ready_result

    def reader(path):
        written = _mtime(path)
        return None if written is not None and written < since else read_ready_result(path)
    return reader


def turn_answered(results_dir: "Path | str", task_id: str, task_file: "Path | str",
                  workspace: "Path | str | None" = None) -> bool:
    """Whether this turn of the task has its answer (`has_ready_result`, wake-turn aware). With `workspace`,
    a result archived in the task's other home before a switch counts too (`task_lookup`)."""
    if has_ready_result(results_dir, f"{task_id}.txt", task_file=task_file):
        return True
    if workspace is None:
        return False
    import task_lookup
    return task_lookup.find_other_archived_ready_result(
        workspace, task_id, reader=_turn_reader(task_file)) is not None


def unanswered_in_inbox(tasks_dir: "Path | str", results_dir: "Path | str", *,
                        workspace: "Path | str | None" = None) -> "list[tuple[str, Path]]":
    """(task id, task file) for each task file directly in a plain inbox `tasks_dir` (a worker's own
    folder) with no ready result in `results_dir` (`has_ready_result`, wake-turn aware); a claimed name
    counts under its task's id, once. The one rule for what such an inbox still owes. With `workspace`,
    a result archived in the task's other home before a switch also answers it (`task_lookup`)."""
    from task_archive import task_id_from_filename
    tasks_dir = Path(tasks_dir)
    try:
        files = sorted(p for p in tasks_dir.glob("task-*.txt") if p.is_file())
    except OSError:
        return []
    owed, seen = [], set()
    for f in files:
        task_id = task_id_from_filename(f.name)
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        if not turn_answered(results_dir, task_id, f, workspace):
            owed.append((task_id, f))
    return owed


def is_wake_turn(task_file: "Path | str") -> bool:
    """A queued file a woken task was written to: a new turn of an id an earlier result answered."""
    try:
        text = Path(task_file).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(parse_task_headers(text).headers.get("wake_episode"))


def _mtime(path) -> "float | None":
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def ready_result_filenames(results_dir: "Path | str", filenames, *,
                           reader=read_ready_result) -> "set[str]":
    """The subset of task FILENAMES that `has_ready_result` would answer True for, resolved
    together: one listing per result layout (`index_result_candidates`), then only the
    candidates that belong to these ids are read. A caller with many filenames (a
    worker's inbox, hundreds of never-retired sentinels) pays for the listings once,
    not for a glob over the flat archive per filename.
    """
    by_id: dict[str, list[str]] = {}
    for f in filenames:
        by_id.setdefault(_task_id_for_filename(f), []).append(f)
    index = index_result_candidates(Path(results_dir), by_id)
    ready: set[str] = set()
    for task_id, candidates in index.items():
        if any(reader(c) is not None for c in candidates):
            ready.update(by_id[task_id])
    return ready


_WORKER_HOLD_SUFFIXES = (".txt", ".accepted", ".claimed")
WORKER_HOLD_SUFFIXES = _WORKER_HOLD_SUFFIXES  # the public spelling, for callers outside this module


class WorkerHoldUnreadable(OSError):
    """The deliveries root exists but cannot be read: ownership is undecidable, not absent."""


def worker_holds(deliveries_dir: "Path | str", filename: str) -> bool:
    """True iff some worker's own `deliveries/<worker>/` folder holds a sentinel for this task.

    The pool router hands a task to a worker by writing `<id>.txt` there (the
    worker renames it `.accepted` / `.claimed`); the task file itself stays in
    `tasks/`, so a queue reader that never looks here re-delivers it to the core.
    An absent root is the no-pool case (False); a root that exists but cannot be
    listed raises WorkerHoldUnreadable — a caller must hold, never deliver, on it.
    """
    if not filename or "/" in filename or ".." in filename:
        return False
    task_id = _task_id_for_filename(filename)
    root = Path(deliveries_dir)
    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        return False
    except OSError as exc:
        # NotADirectoryError included: a root that exists but is not a directory is misconfigured, not absent.
        raise WorkerHoldUnreadable(f"cannot list {root}: {exc}") from exc
    for d in entries:
        for suffix in _WORKER_HOLD_SUFFIXES:
            try:
                os.lstat(d / f"{task_id}{suffix}")
            except FileNotFoundError:
                continue
            except NotADirectoryError:
                continue
            except OSError as exc:
                raise WorkerHoldUnreadable(f"cannot stat under {d}: {exc}") from exc
            return True
    return False


def worker_committed(workspace: "Path | str", filename: str) -> bool:
    """True iff a worker's folder holds this task AND `state/attribution/<id>` names that worker: the
    router's delivery finished. A sentinel alone may be a router that died before attributing it."""
    if not worker_holds(Path(workspace) / "deliveries", filename):
        return False
    task_id = _task_id_for_filename(filename)
    try:
        worker = (Path(workspace) / "state" / "attribution" / task_id).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkerHoldUnreadable(f"cannot read the attribution of {task_id}: {exc}") from exc
    if not worker or "/" in worker or worker in (".", ".."):
        return False
    deliveries = Path(workspace) / "deliveries" / worker
    for suffix in _WORKER_HOLD_SUFFIXES:
        try:
            os.lstat(deliveries / f"{task_id}{suffix}")
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise WorkerHoldUnreadable(f"cannot stat under {deliveries}: {exc}") from exc
        return True
    return False


def owned_task_ids(deliveries_dir: "Path | str", recipient: str) -> "list[str]":
    """Task ids whose sentinel sits in ONE recipient's folder — the worker's own question.

    `worker_holds` answers the core's ("has anyone taken this?"); this answers a
    worker's ("what was handed to me?"), so the suffixes are spelled once for both.
    An absent folder is "nothing delivered yet" ([]); a folder that exists but
    cannot be listed raises WorkerHoldUnreadable, because "I owe nothing" and
    "I cannot tell" must not share an answer.
    """
    if not recipient or "/" in recipient or ".." in recipient:
        return []
    folder = Path(deliveries_dir) / recipient
    try:
        names = sorted(q.name for q in folder.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise WorkerHoldUnreadable(f"cannot list {folder}: {exc}") from exc
    out: "list[str]" = []
    for name in names:
        for suffix in _WORKER_HOLD_SUFFIXES:
            if name.endswith(suffix):
                task_id = name[: -len(suffix)]
                if task_id and task_id not in out:
                    out.append(task_id)
                break
    return out


def pending_candidates(
    tasks_dir: "Path | str",
    results_dir: "Path | str",
    *,
    claims_dir: "Path | str | None" = None,
    deliveries_dir: "Path | str | None" = None,
) -> Iterator[str]:
    """Task filenames without a ready result, priority-sorted (mtime FIFO within a tier).

    A name under `claims_dir` is held by a watcher-owned handler and skipped; a
    task with a worker sentinel under `deliveries_dir` (`worker_holds`) was routed
    away from the core and is skipped. Only regular files are yielded, never a
    name that carries a path separator or traversal sentinel, whatever the sort
    step handed back.
    """
    claims = Path(claims_dir) if claims_dir else None
    tasks = [t for t in sort_tasks_by_priority(Path(tasks_dir).glob("*.txt"))
             if t.is_file() and t.name and "/" not in t.name and ".." not in t.name]
    # One listing per result layout for the whole queue; a per-task glob of the flat archive
    # costs (tasks x archive size) and dominated every polling caller's CPU.
    ready = ready_result_filenames(results_dir, [t.name for t in tasks])
    for task in tasks:
        name = task.name
        if name in ready:
            continue
        if claims is not None and (claims / name).is_file():
            continue
        if deliveries_dir:
            try:
                if worker_holds(deliveries_dir, name):
                    continue
            except WorkerHoldUnreadable as exc:
                # Undecidable ownership holds the task: delivering it is the duplicate this guards.
                print(f"task_dispatch: holding {name}: {exc}", file=sys.stderr)
                continue
        yield name


def next_pending_task(
    tasks_dir: "Path | str",
    results_dir: "Path | str",
    *,
    claims_dir: "Path | str | None" = None,
    deliveries_dir: "Path | str | None" = None,
) -> str | None:
    """First entry of `pending_candidates`, or None."""
    for name in pending_candidates(tasks_dir, results_dir, claims_dir=claims_dir,
                                   deliveries_dir=deliveries_dir):
        return name
    return None


def _inflight_path(inflight_dir: "Path | str", filename: str) -> Path:
    if not filename or "/" in filename or ".." in filename:
        raise ValueError(f"not a task filename: {filename!r}")
    return Path(inflight_dir) / filename


def mark_inflight(inflight_dir: "Path | str", filename: str, incarnation: str, prompt_digest: str = "",
                  below: str = "", text: str = "") -> None:
    """Record that `filename`'s prompt was submitted to the core incarnation `incarnation`.

    Terminal history is a lossy record of what was submitted: the prompt scrolls
    out of a small pane and a re-pick after the completion timeout types it again.
    This file is the durable at-most-once record, per core incarnation (a pane pid
    or session stamp); the notifier clears it when a result is ready.
    """
    incarnation = incarnation.strip()
    if not incarnation:
        raise ValueError("an in-flight marker needs the core incarnation; empty would read as live forever")
    if prompt_digest and not re.fullmatch(r"[0-9a-f]{64}", prompt_digest):
        raise ValueError("invalid prompt digest")
    path = _inflight_path(inflight_dir, filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    # A private temp file per writer: two notifiers marking at once must not
    # race on one shared temp path.
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(incarnation + "\n")
            if prompt_digest:
                fh.write(prompt_digest + "\n")
            if below or text:
                fh.write(below + "\n")
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def inflight_is_live(inflight_dir: "Path | str", filename: str, incarnation: str) -> bool:
    """True while a marker for `filename` names the CURRENT core incarnation.

    A marker from an earlier incarnation is stale (that core is gone and its
    turn with it) and is removed. An unreadable current incarnation ("") keeps
    any marker live: not knowing which core is running is not evidence the
    prompt was never submitted.

    Liveness uses only the first line; a second line can hold a partial paste
    or an accepted-prompt digest without changing incarnation matching.
    """
    path = _inflight_path(inflight_dir, filename)
    try:
        recorded = path.read_text(encoding="utf-8").split("\n", 1)[0].strip()
    except FileNotFoundError:
        return False
    if not recorded:
        # The writer refuses an empty identity; a blank file is a corrupt marker,
        # not a submit, and reading it as live would hold the task forever.
        path.unlink(missing_ok=True)
        return False
    current = incarnation.strip()
    if current and recorded != current:
        path.unlink(missing_ok=True)
        return False
    return True


def clear_inflight(inflight_dir: "Path | str", filename: str) -> None:
    _inflight_path(inflight_dir, filename).unlink(missing_ok=True)


def prompt_marker(action: str, directory: "Path | str", filename: str, incarnation: str, prompt: str,
                  below: str = "") -> "bool | str":
    """A withheld Enter moves the replay fence to a separate proof of unsent text."""
    marker = _inflight_path(directory, filename)
    staged = _inflight_path(str(directory) + "-staged", filename)
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    if action == "staged-match":
        proof = _staged_proof(staged)
        if not incarnation or proof[:2] != [incarnation, digest]:
            return False
        return proof[2] or True
    if action == "staged-mark":
        mark_inflight(staged.parent, filename, incarnation, digest, below, prompt)
        # This program's box was empty before the line was typed, so no older one stands in it.
        for other in _staged_files(staged.parent):
            if other.name != staged.name and _staged_proof(other)[0] == incarnation:
                other.unlink(missing_ok=True)
    elif action == "begin-enter":
        # A crash between these writes must leave the replay fence in force.
        mark_inflight(directory, filename, incarnation, digest, below, prompt)
        staged.unlink(missing_ok=True)
    elif action == "withheld":
        if marker.read_text(encoding="utf-8").splitlines()[:2] != [incarnation, digest]:
            return False
        staged.parent.mkdir(parents=True, exist_ok=True)
        os.replace(marker, staged)
    else:
        raise ValueError("unknown prompt marker action")
    return True


def _staged_files(folder: Path) -> list:
    """The records of unsent lines, whatever their tasks are called; OSError when the folder can't be read, as glob hides it."""
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    return [folder / name for name in names if name.endswith(".txt") or name.startswith("nudge-")]


def _staged_proof(staged: Path, strict: bool = False) -> list:
    """[incarnation, digest, mark of what stood below, the line itself] of an unsent line; empty strings for what it lacks."""
    try:
        proof = staged.read_text(encoding="utf-8").split("\n", 3)
    except (OSError, ValueError) as exc:
        if strict and isinstance(exc, OSError):        # can't be read now: no word on whose it is
            raise
        return [""] * 4
    return (proof + [""] * 4)[:4]


def unsent_line(directory: "Path | str", incarnation: str, partial_dir: "Path | str | None" = None) -> "tuple | None":
    """(task file, mark of what stood below, text) of the line last typed but not sent into this core. `partial_dir` has
    the lines of which only a part was typed; their text is empty when nobody could tell what landed in the box."""
    partial = Path(partial_dir) if partial_dir else None
    records = _staged_files(Path(str(directory) + "-staged")) + (_staged_files(partial) if partial else [])
    found, now = [], {}
    for path in records:
        with contextlib.suppress(FileNotFoundError):        # another notifier's, gone meanwhile
            found.append((path.stat().st_mtime_ns, path))
    for stamp, path in sorted(found, reverse=True):
        if path.parent == partial:
            try:
                core, _, text = path.read_text(encoding="utf-8").partition("\n")
            except (FileNotFoundError, ValueError):
                continue
            below, whole = "", True
            staged = _staged_proof(Path(str(directory) + "-staged") / path.name, strict=False) if not text else [""] * 4
            if staged[0] == core and hashlib.sha256(staged[3].encode()).hexdigest() == staged[1]:
                below, text = staged[2:]        # all of it was typed before something could not be told
        else:
            core, digest, below, text = _staged_proof(path, strict=True)
            whole = hashlib.sha256(text.encode()).hexdigest() == digest
        if incarnation and core == incarnation and whole:
            return path.name, below, text
        if core != incarnation and time.time() - stamp / 1e9 > 86400:
            from process_incarnation import incarnation as running
            # Its program may only be in another pane; and somebody can hold the file open.
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                pid = core.split(":")[0]
                now[pid] = now[pid] if pid in now else running(pid)
                if now[pid] != core and not (core == pid and now[pid]):        # Claude Code's is the pid alone
                    path.unlink()
    return None


def overdue_marker(directory: "Path | str", filename: str, timeout: str) -> "str | None":
    marker = _inflight_path(directory, filename)
    stamp = marker.stat().st_mtime_ns
    if time.time() - stamp / 1e9 < float(timeout):
        return None
    return f"{filename}-{stamp}"


def mark_partial_paste(partial_dir: "Path | str", filename: str, incarnation: str, composer_text: str = "") -> None:
    """Record a cut-short paste for `filename` under `incarnation`, same at-most-once
    contract as `mark_inflight` (first line), plus the exact composer text the failed
    attempt left behind, when the caller has it.

    Without the text, a later attempt can only ever learn "something was cut short" --
    never whether a non-boundary, garbled leftover sitting in the composer right now is
    that same cut-short paste (safe to clear) or an unrelated human draft (never ours to
    touch). Recording the text is what makes that distinction provable.
    """
    incarnation = incarnation.strip()
    if not incarnation:
        raise ValueError("a partial-paste marker needs the core incarnation; empty would read as live forever")
    path = _inflight_path(partial_dir, filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(incarnation + "\n")
            if composer_text:
                fh.write(composer_text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def partial_paste_leftover(partial_dir: "Path | str", filename: str, incarnation: str) -> "str | None":
    """The composer text `mark_partial_paste` recorded for `filename`, if the marker is
    still live for the CURRENT incarnation (same staleness rule as `inflight_is_live`)
    AND carries text; None otherwise -- absent, stale, or written before this field
    existed (a plain `mark_inflight`-style single-line record, which pre-dates this and
    must not be misread as "an empty leftover", so the caller gets the same answer as a
    missing marker: nothing provable to clear against).
    """
    if not inflight_is_live(partial_dir, filename, incarnation):
        return None
    path = _inflight_path(partial_dir, filename)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    _, _, rest = raw.partition("\n")
    return rest or None


_USAGE = (
    "usage: task_dispatch.py has-result <results_dir> <filename> [--task-file P]\n"
    "       task_dispatch.py wake-turn <tasks_dir> <filename>   # exit 0 a wake turn / 1 not\n"
    "       task_dispatch.py find-ready <results_dir> <filename>\n"
    "       task_dispatch.py head-abandoned <results_dir> <filename> <payload>   # exit 0 drop / 1 keep\n"
    "       task_dispatch.py sort-by-priority <tasks_dir> [--resolve-inbox WORKSPACE HELPER [--resolution-cache DIR]]\n"
    "       task_dispatch.py reuse-inbox-resolution <cache_dir> <entry>   # exit 5 if changed or uncached\n"
    "       task_dispatch.py priority-tier <task_file>   # prints urgent|normal|low, the file's own header\n"
    "       task_dispatch.py pending-candidates <tasks_dir> <results_dir> [--claims-dir DIR] [--deliveries-dir DIR]\n"
    "       task_dispatch.py next-pending <tasks_dir> <results_dir> [--claims-dir DIR] [--deliveries-dir DIR]\n"
    "       task_dispatch.py worker-holds <deliveries_dir> <filename>   # exit 0 held / 1 not / 2 cannot decide\n"
    "       task_dispatch.py worker-committed <workspace> <filename>   # held AND attributed: exit 0 / 1 not / 2 cannot decide\n"
    "       task_dispatch.py announced-entry <tasks_dir> <announced> [--resolved <payload_dir>]   # prints key<TAB>payload; exit 1 refused\n"
    "       task_dispatch.py owned-by <deliveries_dir> <recipient>   # one id per line; exit 2 cannot decide\n"
    "       task_dispatch.py unanswered-in <tasks_dir> <results_dir> [--workspace W]   # a plain inbox: id<TAB>task file per line\n"
    "       task_dispatch.py inflight-mark <inflight_dir> <filename> <incarnation>\n"
    "       task_dispatch.py inflight-live <inflight_dir> <filename> <incarnation>   # exit 0/1\n"
    "       task_dispatch.py inflight-clear <inflight_dir> <filename>\n"
    "       task_dispatch.py partial-mark <partial_dir> <filename> <incarnation>   # composer text on stdin, optional\n"
    "       task_dispatch.py partial-leftover <partial_dir> <filename> <incarnation>   # prints text, exit 0/1"
)


_DIR_OPTIONS = {"--claims-dir": "claims_dir", "--deliveries-dir": "deliveries_dir"}


def _parse_dir_options(rest: list[str]) -> dict:
    """`[--claims-dir DIR] [--deliveries-dir DIR]` after the two positional dirs, each at
    most once; anything else is a usage error."""
    opts: dict = {}
    i = 0
    while i < len(rest):
        key = _DIR_OPTIONS.get(rest[i])
        if key is None or key in opts or i + 1 >= len(rest) or not rest[i + 1]:
            raise ValueError(_USAGE)
        opts[key] = rest[i + 1]
        i += 2
    return opts


_INBOX_PRIORITY_LIMIT = 32
_INBOX_PRIORITY_SECONDS = 10


def _resolution_identity(path: Path):
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return None
        return [st.st_dev, st.st_ino, st.st_size, st.st_mode, st.st_mtime_ns, st.st_ctime_ns]
    except OSError:
        return None


def _reuse_inbox_resolution(cache_dir: str, entry: str) -> int:
    cache = Path(cache_dir) / Path(entry).name
    try:
        record = json.loads(cache.read_text())
        cache.unlink()
        if record["entry"] != _resolution_identity(Path(entry)) or record["entry"] is None:
            return 5
        if record["rc"] == 0:
            if record["payload"] is None or record["payload"] != _resolution_identity(
                    Path(record["stdout"].removesuffix("\n"))):
                return 5
        sys.stdout.write(record["stdout"])
        sys.stderr.write(record["stderr"])
        return record["rc"]
    except (OSError, ValueError, KeyError, TypeError):
        return 5


def _inbox_priority(entry: Path, workspace: str, helper: str, budget: int,
                    cache_dir: "Path | None" = None) -> str:
    """Use the dispatch resolver's bounds and validation without admitting the entry."""
    identity = _resolution_identity(entry)
    try:
        resolved = subprocess.run(
            [bash_exe(), helper, str(entry), workspace, str(budget)],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        return "normal"
    if cache_dir is not None:
        payload = Path(resolved.stdout.removesuffix("\n")) if resolved.returncode == 0 else None
        record = {"entry": identity, "rc": resolved.returncode,
                  "stdout": resolved.stdout, "stderr": resolved.stderr,
                  "payload": _resolution_identity(payload) if payload is not None else None}
        (cache_dir / entry.name).write_text(json.dumps(record))
    if resolved.returncode:
        return "normal"
    return parse_priority_from_file(Path(resolved.stdout.removesuffix("\n")))


def _inbox_priorities(entries: list[Path], workspace: str, helper: str,
                      cache_dir: "Path | None" = None) -> dict[Path, str]:
    """Resolve only the oldest prefix; unexamined entries retain normal/FIFO order."""
    ordered = sort_tasks_by_priority(entries, priority_reader=lambda _: "normal")
    deadline = time.monotonic() + _INBOX_PRIORITY_SECONDS
    priorities = {}
    for entry in ordered[:_INBOX_PRIORITY_LIMIT]:
        # Reserve whole seconds for run_bounded; its TERM/KILL grace is at most
        # one extra second plus polling overhead for the last lookup.
        remaining = int(deadline - time.monotonic())
        if remaining < 1:
            break
        priorities[entry] = _inbox_priority(entry, workspace, helper, remaining, cache_dir)
    return priorities


def _main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "reuse-inbox-resolution":
        return _reuse_inbox_resolution(argv[1], argv[2])
    # A pure sort, no eligibility filtering -- the caller still decides
    # whether a file is eligible; this only changes the offered order.
    if argv and argv[0] == "sort-by-priority":
        cache_dir = None
        if len(argv) == 7 and argv[5] == "--resolution-cache" and argv[6]:
            cache_dir = Path(argv[6])
            argv = argv[:5]
        if len(argv) != 2 and not (len(argv) == 5 and argv[2] == "--resolve-inbox"
                                  and argv[3] and argv[4]):
            print(_USAGE, file=sys.stderr)
            return 2
        reader = parse_priority_from_file
        entries = list(Path(argv[1]).glob("*.txt"))
        if len(argv) == 5 and os.environ.get("SUTANDO_INBOX_RESOLVER"):
            priorities = _inbox_priorities(entries, argv[3], argv[4], cache_dir)
            reader = lambda entry: priorities.get(entry, "normal")
        names = [p.name for p in sort_tasks_by_priority(
            entries, priority_reader=reader,
        )]
        for name in names:
            print(name)
        return 0 if names else 1
    if argv and argv[0] == "priority-tier":
        if len(argv) != 2:
            print(_USAGE, file=sys.stderr)
            return 2
        print(parse_priority_from_file(Path(argv[1])))
        return 0
    if len(argv) < 3:
        print(_USAGE, file=sys.stderr)
        return 2
    cmd, first, second, rest = argv[0], argv[1], argv[2], argv[3:]
    if cmd == "has-result":
        if rest and (len(rest) != 2 or rest[0] != "--task-file"):
            print(_USAGE, file=sys.stderr)
            return 2
        return 0 if has_ready_result(first, second, task_file=rest[1] if rest else None) else 1
    if cmd == "wake-turn":
        if rest:
            print(_USAGE, file=sys.stderr)
            return 2
        return 0 if is_wake_turn(Path(first) / second) else 1
    if cmd == "head-abandoned":
        if len(rest) != 1:
            print(_USAGE, file=sys.stderr)
            return 2
        return 0 if head_abandoned(first, second, rest[0]) else 1
    if cmd == "find-ready":
        if rest:
            print(_USAGE, file=sys.stderr)
            return 2
        found = find_ready_result_for_filename(first, second)
        if found is None:
            return 1
        print(found)
        return 0
    if cmd == "unsent-line":
        if len(rest) > 1:
            return 2
        try:
            found = unsent_line(first, second, *rest)
        except OSError:
            return 2
        if not found:
            return 3
        print("\t".join(found))
        return 0
    if cmd in ("staged-match", "staged-mark", "begin-enter", "withheld", "inflight-overdue"):
        if len(rest) not in (1, 2):
            return 2
        try:
            if cmd == "inflight-overdue":
                episode = overdue_marker(first, second, rest[0])
                if not episode:
                    return 1
                print(episode)
                return 0
            prompt = sys.stdin.read(1024 * 1024 + 1)
            if not prompt or len(prompt) > 1024 * 1024:
                return 2
            found = prompt_marker(cmd, first, second, rest[0], prompt, *rest[1:])
            if isinstance(found, str):
                print(found)
            return 0 if found else 1
        except (OSError, ValueError):
            return 2
    if cmd in ("inflight-mark", "inflight-live", "inflight-clear"):
        want = 0 if cmd == "inflight-clear" else 1
        if len(rest) != want:
            print(_USAGE, file=sys.stderr)
            return 2
        try:
            if cmd == "inflight-mark":
                mark_inflight(first, second, rest[0])
                return 0
            if cmd == "inflight-live":
                return 0 if inflight_is_live(first, second, rest[0]) else 1
            clear_inflight(first, second)
            return 0
        except ValueError as exc:
            print(f"task_dispatch.py: {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            # Cannot decide is its own answer: 1 would read as "not in flight".
            print(f"task_dispatch.py: {cmd}: cannot read the marker ({exc})", file=sys.stderr)
            return 2
    if cmd in ("partial-mark", "partial-leftover"):
        if len(rest) != 1:
            print(_USAGE, file=sys.stderr)
            return 2
        incarnation = rest[0]
        try:
            if cmd == "partial-mark":
                mark_partial_paste(first, second, incarnation, sys.stdin.read())
                return 0
            text = partial_paste_leftover(first, second, incarnation)
        except ValueError as exc:
            print(f"task_dispatch.py: {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"task_dispatch.py: {cmd}: cannot read the marker ({exc})", file=sys.stderr)
            return 2
        if text is None:
            return 1
        sys.stdout.write(text)
        return 0
    if cmd == "owned-by":
        if rest:
            print(_USAGE, file=sys.stderr)
            return 2
        try:
            ids = owned_task_ids(first, second)
        except WorkerHoldUnreadable as exc:
            # 2 = cannot decide; 1 here would read as "this worker owes nothing".
            print(f"task_dispatch.py: owned-by: {exc}", file=sys.stderr)
            return 2
        for task_id in ids:
            print(task_id)
        return 0
    if cmd == "unanswered-in":
        if rest and (len(rest) != 2 or rest[0] != "--workspace"):
            print(_USAGE, file=sys.stderr)
            return 2
        for task_id, task_file in unanswered_in_inbox(first, second, workspace=rest[1] if rest else None):
            print(f"{task_id}\t{task_file}")
        return 0
    if cmd == "announced-entry":
        if rest and (len(rest) != 2 or rest[0] != "--resolved" or not rest[1]):
            print(_USAGE, file=sys.stderr)
            return 2
        entry = announced_entry(first, second, payload_dir=rest[1] if rest else None)
        if entry is None:
            return 1
        print(f"{entry[0]}\t{entry[1]}")
        return 0
    if cmd == "worker-committed":
        if rest:
            print(_USAGE, file=sys.stderr)
            return 2
        try:
            return 0 if worker_committed(first, second) else 1
        except WorkerHoldUnreadable as exc:
            print(f"task_dispatch.py: worker-committed: {exc}", file=sys.stderr)
            return 2
    if cmd == "worker-holds":
        if rest:
            print(_USAGE, file=sys.stderr)
            return 2
        try:
            return 0 if worker_holds(first, second) else 1
        except WorkerHoldUnreadable as exc:
            # 2 = cannot decide; a caller that reads it as 1 delivers on an unreadable root.
            print(f"task_dispatch.py: worker-holds: {exc}", file=sys.stderr)
            return 2
    if cmd not in ("pending-candidates", "next-pending"):
        print(f"task_dispatch.py: unknown command {cmd!r}\n{_USAGE}", file=sys.stderr)
        return 2
    try:
        opts = _parse_dir_options(rest)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if cmd == "pending-candidates":
        names = list(pending_candidates(first, second, **opts))
        for name in names:
            print(name)
        return 0 if names else 1
    name = next_pending_task(first, second, **opts)
    if name is None:
        return 1
    print(name)
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":     # the shell hands composer text over in UTF-8, not in the code page
        if sys.stdin is not None:     # a caller may have closed it
            sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.exit(_main(sys.argv[1:]))
