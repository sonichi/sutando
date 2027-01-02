#!/usr/bin/env python3
"""One publisher for every `results/` body: staged beside the target, fsynced, renamed whole.

A result file is claimed on sight. `Path.write_text` and a shell `>` create the
name empty and fill it afterwards, so a drain woken by the creation reads a
zero-byte file or a prefix, delivers that, and archives the task as answered —
the real body written moments later is a "late duplicate" nobody sends (#3956).

Every in-repo writer of a result body publishes through here; adapters keep
only what to say and where. The staged name starts with a dot and ends in
`.tmp`, so no drain's `*.txt` glob can match it, and it is unique per call so
two publishers of one name never rename each other's bytes. Shell writers use
the CLI: `python3 src/result_publish.py <path>` with the body on stdin.
`--title`/`--outcome`/`--parent` publish the result's Activity labels first, bound to this body
(`result_labels`); a `[no-send]` reason is the outcome when none is given.
Publishing a task's live `results/` body clears that task's delegation marker
(`task_delegation`), best effort: the hand-off it recorded has ended.

The CLI refuses a `source: cron` (or `switch-card` notice) task's result that names no destination and
carries no skip marker: no bridge routes it, a `[channel:]` redirect included, so it would be archived unsent.
Owner-facing cron output goes through a channel-bound result instead (a task
with a destination header, or a proactive result routed to the owner's channel);
`--allow-undeliverable` publishes anyway. A skip-marked body for such a task is
published straight into the month's `results/archive/`: the same missing bridge is
the one that would otherwise retire it, so a live copy stays in `results/` forever. For the same
reason its task file is moved into `tasks/archive/<YYYY-MM>/`, or the session watcher's startup
sweep would re-emit the answered task and a silence monitor would read it as overdue.

An installed skill may declare a `result_gate` (skills/MANIFEST.md): for a task's result
(`task-*.txt`) the CLI runs each gate's `check(path, text)` on the body before publishing, and
publishes the text it returns. A gate's refusal publishes nothing (exit 4). A gate that is declared
but cannot run (its script missing or outside its skill, a load failure, or it raises) holds the
body too (exit 5). A gate sees only the results its manifest's `result_gate_results` lists
(default: task results only). A proactive result (`proactive-*.txt`) loads only the gates that list
`proactive`, with the same refusal and hold outcomes; `--machine-notice` is a script's own opt-out
that skips them. With none declared, or in a copy without the engine's skill scan, nothing
changes. `--result-gate <path>` adds a gate to the task results' declared ones; it never replaces them.

A task's result is refused (exit 2, nothing written) when the task is another seat's: a pool worker
holds it, or a header its envelope verifies addresses it to a pool worker's agent, and this session
is not that worker (`seat_guard.foreign_seat`). A task already closed (its task file archived after
an earlier result answered it) refuses a new body with exit 6: nothing would deliver it, so the
caller hears so instead of a silent success (bug report fb_1ab44366dd). Both fail open in a copy
without `seat_guard`.

A result read by anyone but the owner that tells which account this install is signed in to is refused once
with the reason (exit 4); a second one for the same task is replaced by one fixed line
(`policy/egress/account_identity`).

A task's result that the bridge would keep from its reader is refused with the kind of thing in the way,
never its text (exit 4): held afterwards, it would look sent to the agent. `--owner-review` publishes it
anyway: in a gateway room the owner then decides (`policy/egress/result.py` is the one check).

The CLI refuses an empty or blank body, and gives up (exit 2, nothing written) when stdin is closed, or when nothing arrives on it for
`STDIN_WAIT_S`; once the first byte is there it waits for the end, however slowly the rest comes.

CLI exit codes: 0 published; 2 refused or misused (nothing written); 3 published, but the
directory could not be synced afterwards (`PublishedUnconfirmed`), so the body is visible and a
retry under a new name would duplicate it; 4 refused by a result gate and 5 held because a declared
gate cannot run (nothing written either way); 6 the task is already closed (nothing written); any
other nonzero (1) failed before the rename, so nothing was published.
"""
from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

__all__ = ["STAGED_SUFFIX", "PublishedUnconfirmed", "EXIT_PUBLISHED_UNCONFIRMED", "RESULT_GATE",
           "EXIT_RESULT_GATE_REFUSED", "EXIT_RESULT_GATE_UNAVAILABLE", "EXIT_TASK_CLOSED",
           "ResultGateUnavailable", "result_gates", "proactive_result_gates", "apply_result_gates",
           "is_task_result", "is_proactive_result", "stage_text",
           "is_staged_for", "publish_staged", "publish_text", "undeliverable_reason", "retired_path",
           "retire_task_file", "held_back", "result_labels_for", "read_stdin", "NoStdin", "main"]

STAGED_SUFFIX = ".tmp"

# Task sources the engine writes with no destination, so no bridge ever reads or retires them.
NOTICE_SOURCE = "switch-card"
UNROUTED_SOURCES = ("cron", NOTICE_SOURCE)
EXIT_PUBLISHED_UNCONFIRMED = 3
EXIT_RESULT_GATE_REFUSED = 4
EXIT_RESULT_GATE_UNAVAILABLE = 5
EXIT_TASK_CLOSED = 6
STDIN_WAIT_S = 600.0
RESULT_GATE = "result_gate"
RESULT_GATE_RESULTS = "result_gate_results"


class PublishedUnconfirmed(OSError):
    """The rename happened, so the body is published; syncing its directory afterwards failed."""


class NoStdin(Exception):
    """No text can come: stdin is closed, or nothing arrived on it in `STDIN_WAIT_S`."""


def read_stdin() -> str:
    """All of stdin. Only the wait for its first byte, or its end, is limited."""
    if sys.stdin is None:
        raise NoStdin("stdin is closed")
    import select  # noqa: PLC0415 - only the command line reads stdin
    try:
        ready = select.select([sys.stdin.fileno()], [], [], STDIN_WAIT_S)[0]
    except (OSError, ValueError):
        ready = True  # not something select can watch (a Windows pipe, a stand-in): read it as before
    if not ready:
        raise NoStdin(f"nothing arrived on stdin within {STDIN_WAIT_S:.0f} seconds")
    return sys.stdin.read()


def stage_text(path: str | Path, text: str, mode: int = 0o666) -> Path:
    """Write `text` to a fresh sibling of `path` and fsync it; returns the staged file.

    `mode` is filtered by the umask, as `open()` would; pass 0o600 for a private record.

    Staging is separate from publishing because a sidecar the published file
    refers to may have to commit in between (the gateway's task media record).
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # O_EXCL on a per-call name: honours the umask like a plain write would (mkstemp forces 0600).
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(8)}{STAGED_SUFFIX}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            if target.name.startswith("task-") and target.suffix == ".txt" and target.parent.name == "results":
                try:
                    if __package__:
                        from . import result_commit
                    else:
                        import result_commit
                    result_commit.mark(fh.fileno(), text)
                except (OSError, ImportError, AttributeError, NotImplementedError):
                    pass  # optional hint, never a prerequisite for publication
            os.fsync(fh.fileno())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def is_staged_for(name: str, target_name: str) -> bool:
    """True when `name` has the shape `stage_text` gives a staging of `target_name`."""
    prefix = f".{target_name}."
    if not (name.startswith(prefix) and name.endswith(STAGED_SUFFIX)):
        return False
    pid, _, token = name[len(prefix):-len(STAGED_SUFFIX)].partition(".")
    return (pid.isascii() and pid.isdigit() and len(token) == 16
            and all(c in "0123456789abcdef" for c in token))


def publish_staged(tmp: str | Path, path: str | Path) -> Path:
    """Rename a staged file onto `path` and fsync the directory, so the name survives a crash."""
    target = Path(path)
    os.replace(tmp, target)
    if os.name != "nt":
        try:
            dfd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError as exc:
            raise PublishedUnconfirmed(exc.errno, f"published {target}, but syncing its directory failed: {exc}") from exc
    _clear_delegation(target)
    return target


def _clear_delegation(target: Path) -> None:
    """Drop the task's delegation marker once its live result exists; never fails the publish."""
    if target.parent.name != "results":
        return
    if not target.name.endswith(".txt"):
        return
    # The exact id: a claim/assignment suffix is also legal inside a real id, so none is stripped.
    task_id = target.name[:-len(".txt")]
    try:
        try:
            from . import local_task_protocol, task_delegation
        except ImportError:
            import local_task_protocol
            import task_delegation
        if local_task_protocol.valid_archive_lookup_id(task_id):
            task_delegation.clear(target.parent.parent, task_id)
    except Exception:  # noqa: BLE001 — a stale marker only expires later; the result already stands
        pass


def publish_text(path: str | Path, text: str, mode: int = 0o666) -> Path:
    """Publish `text` at `path` whole: a reader sees the name absent or complete, never a prefix."""
    tmp = stage_text(path, text, mode)
    try:
        return publish_staged(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _helpers():
    try:
        from . import local_task_protocol, result_markers, task_archive, workspace_default
    except ImportError:
        import local_task_protocol
        import result_markers
        import task_archive
        import workspace_default
    return local_task_protocol, result_markers, task_archive, workspace_default


def worker_published_path(path: str | Path, environ=None, workspace=None) -> Path:
    """Where this session publishes `path`: a proactive file from a pool worker's session that acts as
    its own agent carries the worker's stamp (`connections.session_proactive_name`), so only that
    worker's lane delivers it. The core's session, a worker acting through the core, a copy of this
    module without the engine's `connections`, and every task result publish under the name given.

    A relative `path` is anchored to the workspace, never to the process's cwd: the session's cwd
    is the repo, so a bare "results/..." would otherwise resolve wherever the caller happened to be
    and land where no reader looks."""
    path = Path(path)
    if not path.is_absolute():
        if workspace is not None:
            ws = Path(workspace)
        else:
            try:
                from . import workspace_default
            except ImportError:
                import workspace_default
            ws = workspace_default.resolve_workspace(migrate=False)
        path = (ws / path).resolve()
    try:
        import connections
    except ImportError:
        return path
    named = path.with_name(connections.session_proactive_name(path.name, environ, workspace))
    return _own_results_path(connections, named, environ, workspace)


def _identity_refusals() -> tuple:
    """The engine's refusals of whose agent a pool worker's note is sent as; none in a copy without it."""
    try:
        import connections
    except ImportError:
        return ()
    return (connections.ConnectionsError,)


def _own_results_path(connections, path: Path, environ, workspace) -> Path:
    """Where `path`, aimed at the shared results/ or the session's worker's own, is published. A task's
    result goes to its task's current home (`connections.task_home`): a late answer to work handed back to
    the core lands where the core reads it. A proactive file goes to the session's worker's own results/
    when that worker's lane delivers it (`lane_claims_proactive`); any other target is unchanged."""
    from proactive_routing import lane_claims_proactive
    worker = connections.session_worker(environ)
    own = connections.worker_dirs(worker, workspace) if worker else None
    shared = connections.record_path(workspace).parent.parent / "results"
    if path.parent.resolve() not in {d.resolve() for d in [shared] + ([own[1]] if own else [])}:
        return path
    if path.name.startswith("proactive-"):
        dest = own[1] if own and lane_claims_proactive(path.name, worker) else shared
    elif path.name.startswith("task-") and path.suffix == ".txt":
        dest = connections.task_home(path.stem, workspace)["results"]
    else:
        dest = own[1] if own else path.parent
    return path if dest.resolve() == path.parent.resolve() else dest / path.name


def _task_home(task_id: str, workspace: Path) -> dict:
    """The task's folders (`connections.task_home`); the shared ones in a copy without the engine's `connections`."""
    try:
        import connections
    except ImportError:
        return {"tasks": workspace / "tasks", "results": workspace / "results"}
    return connections.task_home(task_id, workspace)


def _unrouted_cron_task(path: str | Path) -> str | None:
    """The task id when `path` is the live result of an UNROUTED_SOURCES task naming no destination.

    Fails open: an unknown name, a missing task file or a helper that will not load reads as routed."""
    try:
        protocol, _, archive, wsd = _helpers()
    except ImportError:
        return None
    target = Path(path).resolve()
    task_id = archive.task_id_from_filename(target.name)
    if task_id is None:
        return None
    try:
        workspace = wsd.resolve_workspace(migrate=False).resolve()
        home = _task_home(task_id, workspace)
        if target.parent not in (workspace / "results", home["results"].resolve()):
            return None
        tasks_dir = home["tasks"]
        task_file = (archive.find_task_file(tasks_dir, task_id)
                     or protocol.find_archived_task(tasks_dir, task_id))
        if task_file is None:
            return None
        headers = protocol.parse_task_headers(task_file.read_text(encoding="utf-8")).headers
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if (headers.get("source") or "").strip().casefold() not in UNROUTED_SOURCES:
        return None
    if any((headers.get(k) or "").strip() for k in ("channel_id", "chat_id")):
        return None
    return task_id


def _skips_delivery(text: str) -> bool:
    markers = _helpers()[1]
    return markers.has_skip_action(markers.parse_markers(text).actions)


def undeliverable_reason(path: str | Path, text: str) -> str | None:
    """Why no bridge would deliver `text` published at `path`, or None when one would.

    Fails open: an unknown name, a missing task file or a helper that will not load publishes."""
    task_id = _unrouted_cron_task(path)
    # A [channel:] redirect does not count: no consumer reads a channel-less cron result to see it.
    if task_id is None or _skips_delivery(text):
        return None
    return f"{task_id} is a cron or switch-card task with no channel_id or chat_id"


def retired_path(path: str | Path, text: str) -> Path | None:
    """Where a skip-marked body for an unrouted cron task is published instead of `path`, or None.

    No bridge visits such a result, so none would archive it after reading the skip; it goes
    straight into the month's `results/archive/`, which every result reader already walks."""
    task_id = _unrouted_cron_task(path)
    if task_id is None or not _skips_delivery(text):
        return None
    import time
    from datetime import datetime
    protocol = _helpers()[0]
    target = Path(path).resolve()
    dest = protocol.archive_month_dir(target.parent, datetime.now().isoformat()) / target.name
    # Never overwrite a record: an occupied slot takes the epoch-suffixed re-archive name readers
    # know, and the stamp is bumped past any neighbour taken within the same second.
    stem, stamp = dest.stem, int(time.time())
    while dest.exists():
        dest = dest.with_name(f"{stem}-{stamp}.txt")
        stamp += 1
    return dest


def retire_task_file(path: str | Path, log=print) -> bool:
    """Move the task file behind an unrouted cron result published for `path` into `tasks/archive/<YYYY-MM>/`.

    A skip-marked body is archived unsent, so no bridge reads it and none archives its task either;
    left in `tasks/` the task reads as unanswered. Only the bare `<id>.txt` moves: a claimed or
    quarantined variant is held by someone else. True when the file left the live queue. False when
    there was nothing to move (task already archived, held, or routed) or the move failed, which is
    logged: the result is published by then, so a lingering task file must not fail the command."""
    task_id = _unrouted_cron_task(path)
    if task_id is None:
        return False
    _, _, archive, wsd = _helpers()
    try:
        workspace = wsd.resolve_workspace(migrate=False).resolve()
        home = _task_home(task_id, workspace)
        src = Path(home["tasks"]) / f"{task_id}.txt"
        if not src.is_file():
            return False
        return archive.archive_file(src, "tasks", task_id, tasks_dir=Path(home["tasks"]) / "archive",
                                    results_dir=Path(home["results"]) / "archive", log=log)
    except Exception as exc:  # noqa: BLE001 — the result is already published
        log(f"result_publish: warning: {task_id}'s task file stays in tasks/: {exc}")
        return False


class ResultGateUnavailable(RuntimeError):
    """A declared result gate cannot run; the body waits until it can."""


def is_task_result(path) -> bool:
    """True for a task's result file, the only kind a result gate sees."""
    name = Path(path).name
    return name.startswith("task-") and name.endswith(".txt")


def is_proactive_result(path) -> bool:
    """True for a proactive result file, which loads only the gates that ask for it."""
    name = Path(path).name
    return name.startswith("proactive-") and name.endswith(".txt")


def proactive_result_gates() -> list:
    """The declared gate scripts whose manifest lists `proactive` in `result_gate_results`; [] when none."""
    return _declared_gates("proactive")


def result_gates(extra=None) -> list:
    """The declared result-gate scripts, then `extra` when given; [] when none is declared and this
    copy has no skill scan. A declaration whose script is missing or outside its skill, or an `extra`
    that is not a file, raises ResultGateUnavailable."""
    if extra and not Path(extra).is_file():
        raise ResultGateUnavailable(f"--result-gate {extra} is not a file")
    return _declared_gates() + ([Path(extra)] if extra else [])


def _declared_gates(kind: str = "task") -> list:
    try:
        try:
            from . import skill_roots
        except ImportError:
            import skill_roots
    except ImportError:
        return []
    roots = skill_roots.skill_roots(_helpers()[3].resolve_workspace(migrate=False))
    scopes = {n: v for n, v in skill_roots.declared_values(RESULT_GATE_RESULTS, roots)}

    def wants(name):
        listed = scopes.get(name)
        return kind in (listed if isinstance(listed, list) else ["task"])

    usable = [(n, s) for n, s in skill_roots.declared_scripts(RESULT_GATE, roots, (".py",)) if wants(n)]
    declared = {n for n, _ in skill_roots.declared_values(RESULT_GATE, roots) if wants(n)}
    broken = sorted(declared - {n for n, _ in usable})
    if broken:
        raise ResultGateUnavailable(f"{', '.join(broken)} declares {RESULT_GATE} but its script is "
                                    "missing or outside the skill (an incomplete install)")
    return [script for _, script in usable]


def apply_result_gates(path, text: str, scripts) -> "tuple[str, str]":
    """(refusal or "", the body to publish) after each gate's `check(path, text)` in turn; a gate
    that fails to load or raises is ResultGateUnavailable, never an allow."""
    import importlib.util
    for script in scripts:
        try:
            spec = importlib.util.spec_from_file_location("result_gate", script)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            refusal, text = mod.check(str(path), text)
        except Exception as exc:  # noqa: BLE001 — any failure of a declared gate holds the body
            raise ResultGateUnavailable(f"{script} failed ({type(exc).__name__}: {exc})") from exc
        if refusal:
            return str(refusal), text
    return "", text


def _account_module():
    try:
        from . import account_identity
    except ImportError:
        from policy.egress import account_identity
    return account_identity


def tells_account(path, text: str, extra: str = "") -> bool:
    """Whether `text` published at `path` would tell someone other than the owner this install's account.
    Who reads it comes from the task's headers and the room; a task that cannot be found is not the owner's."""
    protocol, _, archive, wsd = _helpers()
    account = _account_module()
    workspace = wsd.resolve_workspace(migrate=False).resolve()
    try:
        import connections
        to_owner = lambda room: connections.is_owner_dm(room, workspace)  # noqa: E731
    except ImportError:
        to_owner = lambda room: False  # noqa: E731
    headers, asked = {"channel_kind": "dm"}, ""       # a note that names no room goes to the owner's DM
    if is_task_result(path):
        headers = {"access_tier": "guest"}
        task_id = archive.task_id_from_filename(Path(path).name)
        tasks = _task_home(task_id, workspace)["tasks"] if task_id else None
        found = tasks and (archive.find_task_file(tasks, task_id) or protocol.find_archived_task(tasks, task_id))
        if found:
            headers, asked = account.sender_asked(found.read_text(encoding="utf-8", errors="replace"))
    if account.owner_only(text, headers, to_owner):
        return False
    return account.discloses(f"{text}\n{extra}" if extra else text, asked, workspace=workspace)


TOLD_KEPT_S = 7 * 86400


def _told_before(path) -> bool:
    """Whether this result was already refused for telling the account; records that it now was. A record
    that cannot be kept reads as told, so the agent is never sent round twice. Records past a week go."""
    import time
    try:
        mark = _helpers()[3].resolve_workspace(migrate=False) / "state" / "account-egress" / Path(path).name
        mark.parent.mkdir(parents=True, exist_ok=True)
        for old in mark.parent.iterdir():
            try:
                if old.lstat().st_mtime < time.time() - TOLD_KEPT_S:
                    old.unlink()
            except OSError:
                pass        # one that cannot go must not cost the agent the reason
        os.close(os.open(mark, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except OSError:
        return True
    return False


def _result_guard():
    """(the bridge's check, its secret scanner); None for the scanner lets the check load the engine's own."""
    try:
        from . import team_result_guard
        from .chat_secret_filter import filter_chat_secrets
        return team_result_guard, filter_chat_secrets
    except ImportError:
        from policy.egress import result
        return result, None


def held_back(path, text: str) -> str:
    """Why the bridge would hold this task's result back from its reader, in plain words; "" when it would not.

    The bridge's own check with the bridge's inputs, and after the same first question: what goes to the owner's
    DM instead of the room is not checked. What only the bridge knows is let through: whether this room or
    Discord channel admits a collaborator's files, and a scanner that does not load here."""
    guard, secret_filter = _result_guard()
    protocol, _, archive, wsd = _helpers()
    task_id = archive.task_id_from_filename(Path(path).name)
    if task_id is None:
        return ""
    tasks = _task_home(task_id, wsd.resolve_workspace(migrate=False).resolve())["tasks"]
    task = archive.find_task_file(tasks, task_id) or protocol.find_archived_task(tasks, task_id)
    if task is None:
        return ""
    tier = guard.resolve_access_tier(task)
    if tier == guard.TIER_UNREADABLE:
        return ""
    task_text = guard.task_text_of(tasks, task_id)
    if guard.result_refused_by_room(task_text, text):
        return ""
    scan = guard.sensitive_data_filter_enabled(task, tier)
    headers = protocol.parse_task_headers(task_text).headers
    discord_collaborator = headers.get("source") == "discord" and headers.get("collaborator") == "true"
    verdict = guard.classify_result_for_tier(
        text, tier, Path(__file__).resolve().parents[1], secret_filter=secret_filter, scan_sensitive_data=scan,
        allow_attach=not scan or discord_collaborator, attach_roots=(str(Path(path).parent / task_id),),
        asked=guard.request_words(tasks, task_id))
    if verdict.kind != guard.VERDICT_LEAK or str(verdict.reason).startswith(guard.SCANNER_UNAVAILABLE):
        return ""
    return {guard.INTERNAL_ERROR_DETAIL: "it shows a full path or an error message from this computer",
            "result delivery control marker": "it attaches a file, or sends itself to another room with [channel:]",
            }.get(verdict.reason, f"it has something that looks private ({verdict.reason})")


def _labels_module():
    try:
        from . import result_labels
    except ImportError:
        import result_labels
    return result_labels


def _no_send_reason(text: str) -> str:
    """What follows a leading `[no-send]`; empty for any other body."""
    try:
        _, markers, _, _ = _helpers()
    except ImportError:
        return ""
    if not any(a.kind == "skip" and a.value == "no-send" for a in markers.parse_markers(text).actions):
        return ""
    at = text.casefold().find("[no-send]")
    return text[at + len("[no-send]"):] if at >= 0 else ""


def result_labels_for(text: str, title=None, outcome=None, parent=None) -> "tuple[dict, list]":
    """(labels, notes) for a body: each flag fitted to its limit, with a note when cut or not a
    task id; a `[no-send]` body with no --outcome takes its reason as the outcome."""
    labels_mod = _labels_module()
    labels, notes = labels_mod.check(title, outcome, parent)
    if "outcome" not in labels and not labels_mod.clean(outcome):
        reason = labels_mod.fit(_no_send_reason(text), labels_mod.OUTCOME_MAX)
        if reason:
            labels["outcome"] = reason
    return labels, notes


_USAGE = ("usage: result_publish.py [--allow-undeliverable] [--title TEXT] [--outcome TEXT]"
          " [--parent TASK_ID] [--result-gate PATH] [--machine-notice] [--owner-review] <path>"
          "   (body on stdin)")


def _parse(args: list[str]):
    """(path, allow, title, outcome, parent, gate, machine, review), or None for a malformed command line."""
    allow, machine, review, flags, paths = False, False, False, {}, []
    it = iter(args)
    for a in it:
        if a == "--allow-undeliverable":
            allow = True
        elif a == "--machine-notice":
            machine = True
        elif a == "--owner-review":
            review = True
        elif a in ("--title", "--outcome", "--parent", "--result-gate"):
            value = next(it, None)
            if value is None or a in flags:
                return None
            flags[a] = value
        elif a.startswith("-"):
            return None
        else:
            paths.append(a)
    if len(paths) != 1:
        return None
    return (paths[0], allow, flags.get("--title"), flags.get("--outcome"), flags.get("--parent"),
            flags.get("--result-gate"), machine, review)


def _seat_refusal(path: Path) -> "tuple[str | None, int]":
    """(why this session may not answer the task `path` is the result of, exit code), or (None, 0).

    Another seat's task refuses with 2; an already-closed task with EXIT_TASK_CLOSED. A copy without
    `seat_guard` (the vendored bundle) or a workspace it cannot read publishes as before."""
    try:
        try:
            from . import seat_guard, workspace_default
        except ImportError:
            import seat_guard
            import workspace_default
    except ImportError:
        return None, 0
    try:
        ws = workspace_default.resolve_workspace(migrate=False)
    except Exception:  # noqa: BLE001 — fail open
        return None, 0
    task_id = path.stem
    tasks_dir = ws / "tasks"
    try:
        import connections
        tasks_dir = connections.task_home(task_id, ws)["tasks"]
    except Exception:  # noqa: BLE001 — the shared tasks/ when the home cannot be read
        pass
    foreign = seat_guard.foreign_seat(ws, task_id, tasks_dir=tasks_dir)
    if foreign:
        return foreign, 2
    closed = seat_guard.closed_reason(path.parent, tasks_dir, task_id)
    if closed:
        return (f"{closed}; post any follow-up in the room directly", EXIT_TASK_CLOSED)
    return None, 0


def _ack_pressed_card(path: Path) -> None:
    """The card whose press started this task closes with it, should the agent have left out its `ack`."""
    try:
        import local_task_protocol as protocol
        import pending_questions_reader as questions
        import task_archive as archive
        import workspace_default
        ws = workspace_default.resolve_workspace(migrate=False)
        found = (archive.find_task_file(path.parent.parent / "tasks", path.stem)
                 or protocol.find_archived_task(path.parent.parent / "tasks", path.stem))
        headers = protocol.parse_task_headers_by_layout(found.read_text(encoding="utf-8")).headers if found else {}
        if headers.get("hitl_click") != "true" or not headers.get("reply_to_event"):
            return
        done, message = questions.ack_press(ws, headers["reply_to_event"])
    except Exception:  # noqa: BLE001 - the result is out; an unclosed card is offered again as before
        return
    if done:
        print(f"result_publish: {message}", file=sys.stderr)


def main(argv: list[str]) -> int:
    try:
        return _main(argv)
    except PublishedUnconfirmed as exc:
        print(f"result_publish: {exc}", file=sys.stderr)
        return EXIT_PUBLISHED_UNCONFIRMED


def _main(argv: list[str]) -> int:
    parsed = _parse(argv[1:])
    if parsed is None:
        print(_USAGE, file=sys.stderr)
        return 2
    path, allow, title, outcome, parent, gate, machine, review = parsed
    rel = Path(path)
    if not rel.is_absolute() and (len(rel.parts) != 2 or rel.parts[0] != "results" or rel.parts[1] in (".", "..")):
        # A relative path is anchored to the workspace; anything but results/<name> lands where no lane reads.
        print(f"result_publish: refused, relative path {path} is not results/<name>, so it would "
              "land where no reader looks; pass results/<id>.txt or the absolute path", file=sys.stderr)
        return 2
    try:
        stamped = worker_published_path(path)
    except _identity_refusals() as exc:
        print(f"result_publish: refused, {exc}; nothing was published", file=sys.stderr)
        return 2
    if stamped.name != Path(path).name:
        print(f"result_publish: publishing {Path(path).name} as {stamped.name}: a pool worker's "
              "proactive file carries its worker's stamp, so its own lane delivers it", file=sys.stderr)
    if stamped.parent != Path(path).parent:
        print(f"result_publish: publishing into {stamped.parent}: the results folder of its task's home or of "
              "this pool worker, whose lane delivers it", file=sys.stderr)
    path = str(stamped)
    if is_task_result(path):
        refusal, code = _seat_refusal(Path(path))
        if refusal:
            print(f"result_publish: refused, {refusal}; nothing was published", file=sys.stderr)
            return code
    try:
        text = read_stdin()
    except NoStdin as exc:
        print(f"result_publish: {exc}; nothing was published\n{_USAGE}", file=sys.stderr)
        return 2
    if not text.strip():
        print("result_publish: refused, no text arrived on stdin; nothing was published. Pipe the text in; to end "
              f"a task without a reply, send a line that starts with [no-send]\n{_USAGE}", file=sys.stderr)
        return 2
    try:
        if is_task_result(path):
            gates = result_gates(gate)
        else:
            gates = proactive_result_gates() if is_proactive_result(path) and not machine else []
        refusal, text = apply_result_gates(path, text, gates)
    except ResultGateUnavailable as exc:
        print(f"result_publish: held, a result gate cannot run: {exc}; nothing was published; "
              "retry once the gate is fixed", file=sys.stderr)
        return EXIT_RESULT_GATE_UNAVAILABLE
    if refusal:
        print(f"result_publish: refused, {refusal}; nothing was published", file=sys.stderr)
        return EXIT_RESULT_GATE_REFUSED
    try:
        tells = (is_task_result(path) or is_proactive_result(path)) and tells_account(
            path, text, "\n".join(filter(None, (title, outcome))))
    except Exception as exc:  # noqa: BLE001 - the bridge checks again; a reply never waits on this
        print(f"result_publish: warning: account check not run ({type(exc).__name__})", file=sys.stderr)
        tells = False
    if tells:
        account = _account_module()
        if not _told_before(path):
            print(f"result_publish: refused, {account.REFUSAL}; nothing was published", file=sys.stderr)
            return EXIT_RESULT_GATE_REFUSED
        print(f"result_publish: it still tells the account, so this was published instead: {account.FIXED_LINE}",
              file=sys.stderr)
        # A proactive note keeps the lines that say where it goes: the fixed line is for that room.
        lead = [] if is_task_result(path) else [f"[{'channel' if a.kind == 'redirect' else 'thread'}: {a.value}]\n"
                                                for a in _helpers()[1].parse_markers(text).actions
                                                if a.kind in ("redirect", "thread")]
        text, title, outcome = "".join(lead) + account.FIXED_LINE, None, None
    if is_task_result(path) and not (machine or review):
        try:
            held = held_back(path, text)
        except Exception as exc:  # noqa: BLE001 - the bridge checks again; a reply never waits on this
            print(f"result_publish: warning: held-back check not run ({type(exc).__name__})", file=sys.stderr)
            held = ""
        if held:
            print(f"result_publish: refused, the bridge would not show this answer to its reader: {held}; "
                  "nothing was published. Say it without that and publish again, or pass --owner-review to publish it "
                  "as it is: in a gateway room your owner then decides, elsewhere the reader sees only a notice",
                  file=sys.stderr)
            return EXIT_RESULT_GATE_REFUSED
    reason = None if allow else undeliverable_reason(path, text)
    if reason:
        print(f"result_publish: refused, {reason}: nothing would deliver this body; send it "
              "as a channel-bound result (a task with a destination header, or a "
              "proactive result routed to the owner's channel), start it with [no-send], "
              "or pass --allow-undeliverable", file=sys.stderr)
        return 2
    dest = None if allow else retired_path(path, text)
    if dest is not None:
        # Nothing delivers a retired body, so it carries no Activity labels.
        publish_text(dest, text)
        retire_task_file(path, log=lambda m: print(m, file=sys.stderr))
        print(f"result_publish: published {Path(path).name} to {dest.parent} instead of results/: "
              "a cron or switch-card task with no channel_id or chat_id has no bridge, so nothing would retire "
              "this skipped body from the live directory")
        return 0
    try:
        labels_mod = _labels_module()
    except ImportError:
        # Labels are optional: a copy without its label writer still publishes the result.
        if title is not None or outcome is not None or parent is not None:
            print("result_publish: warning: no result_labels module; published without "
                  "--title/--outcome/--parent", file=sys.stderr)
        publish_text(path, text)
        _ack_pressed_card(Path(path))
        return 0
    labels, notes = result_labels_for(text, title, outcome, parent)
    for note in notes:
        print(f"result_publish: warning: {note}", file=sys.stderr)
    try:
        labels_mod.write(Path(path), labels, text)
    except Exception as exc:  # noqa: BLE001 — labels are optional; the result never waits on them
        print(f"result_publish: warning: published without --title/--outcome/--parent: {exc}",
              file=sys.stderr)
    publish_text(path, text)
    _ack_pressed_card(Path(path))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
