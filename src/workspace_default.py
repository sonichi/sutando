"""Canonical workspace-directory resolution for Sutando services.

All runtime artifacts (tasks/, results/, state/, data/, build_log.md, ...) live
under the workspace dir. Post-v0.8 (#1440), components MUST resolve via the M0
helper (`scripts/sutando-config.sh workspace` from shell, or
`from src.sutando_config import resolve_workspace` from Python) which reads
`sutando.config.local.json` (per-clone, gitignored) and defaults to
`<repo>/workspace/`.

`$SUTANDO_WORKSPACE` is no longer honored for workspace resolution as of v0.8;
if set, it is still detected to fire a one-time deprecation warning and trigger
one-time auto-migration via per-source sentinels (PR #1478), but the resolver
ignores its value. The ad-hoc no-config-no-repo-root last-ditch fallback is
`~/sutando-workspace/` (was `~/.sutando/workspace/` pre-v0.8 — namespace
retired per Mini opinion-requested 2026-06-06).

This module is the historic Python wrapper; new code should call
`src.sutando_config.resolve_workspace` directly. The `default_workspace_dir`
function is retained for tests only — it is no longer the production default.

Historic anti-pattern: bridges fell back to `Path(__file__).resolve().parent.parent`
which resolved to the repo root, polluting `git status` with runtime artifacts
on bare-shell launches that forgot to set the env. Worse, when invoked from an
app-bundled `src/` symlink, it walked into the bundle and stranded owner DMs
(tasks landed in bundle-tasks/ while the watcher polled workspace-tasks/).
"""
from __future__ import annotations
import json
import os
import shutil
import tempfile
import sys
from pathlib import Path


_DEFAULT_SUBPATH = ("sutando-workspace",)  # post-v0.8 fallback for tests + ad-hoc invocations
# Loose status/state .json files that historically sat at the workspace root.
# Per the workspace-design model they belong under `state/` alongside the other
# machine-local status files (state/cores/, state/subscriptions.json, …). The
# root is structural (directories only); `_migrate_root_status` sweeps these in.
_STATUS_FILES = (
    "core-status.json",
    "voice-state.json",
    "contextual-chips.json",
    "dynamic-content.json",
    "quota-state.json",
)
_LEGACY_DIRS = ("tasks", "results", "state", "notes")  # the runtime-state dirs that, if
                                                       # found in a legacy fallback location,
                                                       # signal an in-use older install we
                                                       # should migrate. `notes` joined the
                                                       # list 2026-05-16; in-repo→workspace
                                                       # migration for env-set installs is
                                                       # handled by `_migrate_inrepo_notes`
                                                       # below (different trigger condition
                                                       # — see its docstring).


def default_workspace_dir() -> Path:
    """Return `~/sutando-workspace/` — the post-v0.8 last-ditch fallback for
    ad-hoc invocations outside a checkout. NOT the production default; that
    is `<repo>/workspace/` per #1440, resolved by
    `src.sutando_config.resolve_workspace`. Used by tests for mocking and by
    callers that need a deterministic path when no config + no repo root.
    """
    return Path.home().joinpath(*_DEFAULT_SUBPATH)


def _legacy_repo_root() -> Path:
    """Where the historic `Path(__file__).resolve().parent.parent` fallback
    pointed for this checkout — i.e. the sutando repo root that contains this
    helper. Used only for one-time auto-migration; never as a resolver fallback."""
    return Path(__file__).resolve().parent.parent


def _migrate_from_legacy(target: Path) -> bool:
    """Move runtime-state dirs from the legacy repo-root fallback into `target`
    on first run after the workspace-default change.

    Triggers only when ALL of:
      • `$SUTANDO_WORKSPACE` is unset (user hasn't pinned a path).
      • `target` (the new default) does NOT yet exist.
      • The legacy repo root contains at least one of {tasks/, results/, state/}
        with task-* files inside (i.e. it WAS actively used as a workspace).

    Action: create `target`, move the dirs in, log a single stderr line per dir.
    Idempotent: second run sees `target` exists and bails. Non-destructive on
    the legacy side: only moves dirs we recognize as runtime-state, never
    deletes or touches anything else.

    Returns True iff at least one dir was migrated.
    """
    legacy = _legacy_repo_root()
    if not legacy.exists():
        return False
    # Don't migrate if target already has any content — assume user already
    # has a working setup at the new path.
    if target.exists() and any(target.iterdir()):
        return False
    # Look for runtime evidence in the legacy root before doing anything.
    # Originally checked only for "task-*" files, which missed observer-only
    # nodes (no tasks written, but results/ or state/ are populated — e.g. a
    # secondary node that only reads results). Widened per issue #770.
    runtime_evidence = False
    for d in _LEGACY_DIRS:
        legacy_d = legacy / d
        if not legacy_d.is_dir():
            continue
        # task-* → primary node evidence. Any file in results/ or state/ →
        # observer-node evidence. notes/ with files → user note-taking node.
        if any(legacy_d.iterdir()):
            runtime_evidence = True
            break
    if not runtime_evidence:
        return False
    target.mkdir(parents=True, exist_ok=True)
    moved = []
    for d in _LEGACY_DIRS:
        src = legacy / d
        if src.is_dir():
            dst = target / d
            if dst.exists():
                continue  # don't clobber
            try:
                shutil.move(str(src), str(dst))
                moved.append(d)
            except Exception as e:  # pragma: no cover — best-effort
                print(f"workspace migration: failed to move {src} -> {dst}: {e}", file=sys.stderr)
    if moved:
        print(
            f"workspace migration: moved {', '.join(moved)} from {legacy} to {target} (one-time)",
            file=sys.stderr,
        )
    return bool(moved)


def _migrate_inrepo_notes(workspace: Path) -> bool:
    """One-time migration of `<repo>/notes/*` -> `<workspace>/notes/` when env-set
    workspaces have stragglers in the in-repo location.

    Different trigger than `_migrate_from_legacy`: that one fires only when
    `$SUTANDO_WORKSPACE` is UNSET (legacy install upgrading to the new default).
    THIS one fires when the env IS set, BUT the in-repo `notes/` dir (which
    code used to write to before the workspace contract) still contains files
    that aren't under `<workspace>/notes/`. The trigger condition is
    "workspace and in-repo location are different, AND in-repo has notes."

    Scope: top-level `.md`/`.txt` files only. Subdirectories (e.g.
    `notes/projects/`, `notes/media/`) are intentionally NOT migrated —
    workspace notes are flat by current convention. If/when nested notes
    become supported, this migrator grows a `recursive=True` flag rather
    than silently changing posture. Owner's notes layout (2026-05-16) is
    flat; this matches.

    Symmetric to `_migrate_from_legacy`'s posture: non-destructive on collision
    (skip the file if it already exists at the workspace location), logs each
    moved file to stderr, idempotent (second run finds in-repo empty and
    bails). Also writes a sentinel (`<workspace>/.notes-migrated`) after a
    successful run so subsequent `resolve_workspace()` calls short-circuit
    on the cheap stat-check rather than re-running iterdir; per Lucy's #769
    review obs 2.

    Per owner directive 2026-05-16: every design change must ship with an
    automatic migration script so existing users don't have to migrate
    manually. This is the migration for the notes-location change.

    Returns True iff at least one file was migrated.
    """
    # Sentinel-file short-circuit: after a previous successful migration we
    # leave a marker so this function exits in O(1) instead of O(directory
    # listing) on every bridge restart. Per Lucy's #769 review obs 2.
    sentinel = workspace / ".notes-migrated"
    if sentinel.exists():
        return False
    repo_root = _legacy_repo_root()
    # If workspace IS the repo root, there's nothing to migrate (both names
    # resolve to the same dir). Owner's case: workspace = <repo>/workspace/,
    # different from repo root, migration applies.
    try:
        if repo_root.resolve() == workspace.resolve():
            return False
    except OSError:
        return False
    inrepo_notes = repo_root / "notes"
    if not inrepo_notes.is_dir():
        return False
    # Only operate on regular md/txt files at the top level of in-repo notes/.
    # Subdirectories (e.g. `notes/media/`, `notes/projects/`) and the historic
    # memory-sync symlink convention are left alone — they may have their own
    # semantics this migration shouldn't touch. See function docstring on
    # the flat-notes convention.
    candidates = [p for p in inrepo_notes.iterdir()
                  if p.is_file() and p.suffix in (".md", ".txt")]
    if not candidates:
        # No top-level notes to migrate — drop the sentinel anyway so we
        # don't iterdir again on next call (Lucy obs 2). Cheap touch.
        try:
            workspace.mkdir(parents=True, exist_ok=True)
            sentinel.touch()
        except Exception:
            pass  # sentinel is an optimization, never fatal
        return False
    target_notes = workspace / "notes"
    target_notes.mkdir(parents=True, exist_ok=True)
    moved = []
    for src in candidates:
        dst = target_notes / src.name
        if dst.exists():
            continue  # don't clobber an existing file at the workspace location
        try:
            shutil.move(str(src), str(dst))
            moved.append(src.name)
        except Exception as e:  # pragma: no cover — best-effort
            print(f"notes migration: failed to move {src} -> {dst}: {e}", file=sys.stderr)
    if moved:
        print(
            f"notes migration: moved {len(moved)} file(s) from {inrepo_notes} "
            f"to {target_notes} (one-time: {', '.join(moved[:5])}"
            f"{', …' if len(moved) > 5 else ''})",
            file=sys.stderr,
        )
    # Drop the sentinel so subsequent calls short-circuit on the cheap exists()
    # check (Lucy's #769 obs 2). Best-effort; if the touch fails we'll just
    # iterdir() again next call — correctness unaffected.
    try:
        sentinel.touch()
    except Exception:
        pass
    return bool(moved)


def _migrate_inrepo_build_log(workspace: Path) -> bool:
    """One-time migration of `<repo>/build_log.md` -> `<workspace>/build_log.md`.

    Parallel to `_migrate_inrepo_notes`: fires regardless of env state when the
    in-repo `build_log.md` exists and workspace != repo root. Build_log is a
    single file (unlike notes which is a dir), so the logic is simpler.

    Per workspace contract (CLAUDE.md): build_log.md is a per-user mutable
    runtime artifact and belongs in the workspace, not the repo. Historic
    placement at the repo root polluted `git status` and split-brained
    dashboard.py / health-check.py (which already read from workspace) vs
    voice-context.ts / sync-memory.sh (legacy; now sync-workspace.sh). This
    migration fixes the split.

    Non-destructive on collision (skip if workspace already has build_log.md),
    sentinel-gated for O(1) re-entry (`<workspace>/.build_log-migrated`).
    """
    sentinel = workspace / ".build_log-migrated"
    if sentinel.exists():
        return False
    repo_root = _legacy_repo_root()
    try:
        if repo_root.resolve() == workspace.resolve():
            return False
    except OSError:
        return False
    inrepo_build_log = repo_root / "build_log.md"
    if not inrepo_build_log.is_file():
        try:
            workspace.mkdir(parents=True, exist_ok=True)
            sentinel.touch()
        except Exception:
            pass
        return False
    target = workspace / "build_log.md"
    if target.exists():
        try:
            sentinel.touch()
        except Exception:
            pass
        return False
    workspace.mkdir(parents=True, exist_ok=True)
    try:
        shutil.move(str(inrepo_build_log), str(target))
        print(
            f"build_log migration: moved {inrepo_build_log} -> {target} (one-time)",
            file=sys.stderr,
        )
    except Exception as e:  # pragma: no cover — best-effort
        print(f"build_log migration: failed: {e}", file=sys.stderr)
        return False
    try:
        sentinel.touch()
    except Exception:
        pass
    return True


def status_path(name: str, workspace: Path | None = None) -> Path:
    """Canonical WRITE location of a status file: `<workspace>/state/<name>`.

    Writers always target this. Pair with `status_read_path` for readers, which
    falls back to the legacy root location for one release. Keeps the directory
    choice in one place so call sites stay a single line.
    """
    ws = workspace if workspace is not None else resolve_workspace()
    return ws / "state" / name


def _shared_retry():
    """`atomic_replace`, even when this file was loaded by path. The two files must travel together:
    a copy of this one without `atomic_replace.py` beside it raises here (Windows only)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "sutando_atomic_replace", str(Path(__file__).resolve().with_name("atomic_replace.py")))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_status(name: str, payload: dict, workspace: Path | None = None) -> Path:
    """Atomically write a status record to `status_path(name)`; returns that path.

    Every historical writer of these files was a shell `>` redirect, which
    truncates before it writes — so a reader landing in that window observes a
    zero-length file and cannot tell it from a legitimately empty record.
    A successful read sees either the previous record or the new one.
    Windows can briefly deny access during the swap.
    """
    target = status_path(name, workspace)
    target.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp",
                                    dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "nt":
            _shared_retry().replace_snapshot(Path(tmp_name), target, keep_newer=True)
        else:
            os.replace(tmp_name, target)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        except OSError:
            if os.name != "nt":
                raise
            # A busy temporary file must not mask the original Windows failure.
    return target


def read_status_text(path: Path, attempts: int = 20) -> str:
    """A status file's text. On Windows a file being replaced denies access for a moment, so that is waited out."""
    if os.name != "nt":
        return path.read_text(encoding="utf-8")
    return _shared_retry().retry_denied(lambda: path.read_text(encoding="utf-8"), attempts=attempts)


def status_read_path(name: str, workspace: Path | None = None) -> Path:
    """READ location of a status file: prefer `state/<name>`, fall back to the
    legacy workspace-root `<name>` so an un-migrated install keeps working for
    one release. Returns the `state/` path when neither exists (caller handles
    missing). The fallback branch is removed the release after this one.
    """
    ws = workspace if workspace is not None else resolve_workspace()
    new = ws / "state" / name
    if new.exists():
        return new
    legacy = ws / name
    return legacy if legacy.exists() else new


def _migrate_root_status(workspace: Path) -> bool:
    """One-time migration of loose workspace-root status files into `state/`.

    Parallel to `_migrate_inrepo_build_log` in posture: non-destructive on
    collision (skip if `state/<name>` already exists), sentinel-gated for O(1)
    re-entry (`<workspace>/.status-migrated`, kept at the workspace root for
    consistency with the existing `.notes-migrated` / `.build_log-migrated`
    sentinels), never raises into resolution.

    Runs in BOTH `resolve_workspace` branches and AFTER `_migrate_from_legacy`,
    so any status files pulled in from a legacy repo-root install land in the
    workspace first, then get swept into `state/` here.

    Returns True iff at least one file was migrated.
    """
    sentinel = workspace / ".status-migrated"
    if sentinel.exists():
        return False
    state_dir = workspace / "state"
    moved = []
    for name in _STATUS_FILES:
        src = workspace / name
        if not src.is_file():
            continue
        dst = state_dir / name
        if dst.exists():
            continue  # don't clobber a fresh state/ write
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            moved.append(name)
        except Exception as e:  # pragma: no cover — best-effort
            print(f"status migration: failed to move {src} -> {dst}: {e}", file=sys.stderr)
    if moved:
        print(
            f"status migration: moved {', '.join(moved)} into {state_dir} (one-time)",
            file=sys.stderr,
        )
    # Drop the sentinel so subsequent calls short-circuit on the cheap exists()
    # check. Best-effort; failure just means we iterdir-equivalent again.
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        sentinel.touch()
    except Exception:
        pass
    return bool(moved)


def _migrate_conversation_log(workspace: Path) -> bool:
    """One-time migration of `<workspace>/conversation.log` -> `logs/`.

    `conversation.log` is an append-only transcript, not a status file, so it
    belongs in `logs/` rather than `state/`. Same sentinel-gated, non-destructive
    posture as `_migrate_root_status`; sentinel `<workspace>/.conversation-log-migrated`.

    Returns True iff the file was migrated.
    """
    sentinel = workspace / ".conversation-log-migrated"
    if sentinel.exists():
        return False
    src = workspace / "conversation.log"
    dst = workspace / "logs" / "conversation.log"
    moved = False
    if src.is_file() and not dst.exists():
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            print(f"conversation.log migration: moved {src} -> {dst} (one-time)", file=sys.stderr)
            moved = True
        except Exception as e:  # pragma: no cover — best-effort
            print(f"conversation.log migration: failed: {e}", file=sys.stderr)
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        sentinel.touch()
    except Exception:
        pass
    return moved


_AUTO_MIGRATE_NOTICE_PRINTED = False
_FALLBACK_WARN_PRINTED = False


def _grep_env_for_workspace() -> str | None:
    """Best-effort: read `SUTANDO_WORKSPACE=` from the repo's .env file.

    Walks up from this module's resolved path to find the nearest `.env`,
    then scans for a `SUTANDO_WORKSPACE=` line. Returns the (tilde-expanded)
    value or None on any failure — never raises. Used only to enrich the
    fallback-warn message below; resolution itself does NOT consume this
    value, so a user who genuinely wants the default still gets it.
    """
    try:
        cur = Path(__file__).resolve()
        for _ in range(5):
            cur = cur.parent
            if cur == cur.parent:  # filesystem root
                return None
            env_file = cur / ".env"
            if env_file.is_file():
                for line in env_file.read_text().splitlines():
                    s = line.strip()
                    if s.startswith("SUTANDO_WORKSPACE="):
                        val = s.split("=", 1)[1].strip()
                        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                            val = val[1:-1]
                        return str(Path(val).expanduser()) if val else None
                return None
    except Exception:
        pass
    return None


def resolve_workspace(migrate: bool = True) -> Path:
    """Resolve the workspace directory per the canonical contract.

    **Delegates to `src/sutando_config.py::resolve_workspace`** as of the
    M0 cutover. The new loader implements the resolution order:

      1. `sutando.config.local.json` → `workspace.path` (per-clone override)
      2. `sutando.config.json` → `workspace.path` (tracked defaults)
      3. `${REPO_DIR}/workspace` baked-in default

    `$SUTANDO_WORKSPACE` is NOT in that order — it was removed in v0.8 and the
    resolver ignores its value (`sutando_config.py:297`); a set env var only
    fires a one-time deprecation warning. This docstring listed it as step 1
    until 2026-08-01, which is worse than silence: a reader (me, that day) set it
    to isolate a test, saw no error, and the write landed in the REAL workspace.

    This wrapper is preserved so existing callers don't need code changes —
    the function name + signature + return type are unchanged. Behavior
    differs in two ways from the pre-cutover version:

      - Default location is `${REPO_DIR}/workspace` (in-repo), no longer the
        legacy per-user home directory. (That legacy path is deliberately not
        written out here: `scripts/review-checks.sh` flags the literal in added
        lines, and the point of this bullet is that the default MOVED, not what
        it used to be.)
      - **Neither `$SUTANDO_WORKSPACE` nor a `SUTANDO_WORKSPACE=` line in
        `.env` affects resolution.** The env var was removed from the order
        in v0.8 (#1440) and the resolver ignores its value
        (`sutando_config.py:297`); a set value only fires a one-time
        deprecation warning and may trigger one-time auto-migration. A
        separate one-time warning fires if `.env` declares a value that
        disagrees with the resolved workspace. Both are notices about a
        value that is *not* consulted — do not read either warning as
        evidence the path was honored.

    The legacy-state notice (pointing users at `scripts/sutando-migrate.sh`)
    remains here — same behavior as before, gated by `migrate=True`.
    """
    global _AUTO_MIGRATE_NOTICE_PRINTED

    # Delegate the actual resolution to the new loader. Defensive sys.path
    # extension keeps us working under tests that load this module via
    # `importlib.util.spec_from_file_location` (see
    # tests/workspace-default-relative-env.test.py) without first adding
    # `src/` to sys.path — that loader bypasses the normal import machinery,
    # so a plain `import sutando_config` would otherwise fail to find the
    # sibling module.
    src_dir = str(Path(__file__).resolve().parent)
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    import sutando_config  # type: ignore[import-untyped]
    target = sutando_config.resolve_workspace()

    # One-time notice if legacy-state evidence exists, pointing at the
    # explicit CLI (to land in a follow-up PR). Process-local guard so we
    # don't spam every poll loop. `migrate=False` keeps the function pure
    # — useful for callers that just want a path string and have no
    # interest in side-effects (e.g. test fixtures, status probes).
    if migrate and not _AUTO_MIGRATE_NOTICE_PRINTED:
        _AUTO_MIGRATE_NOTICE_PRINTED = True
        try:
            repo = _legacy_repo_root()
            indicators = []
            if (repo / "notes").is_dir() and not (repo / "notes").is_symlink():
                # Real (non-symlinked) in-repo notes/ — needs explicit migrate
                if any((repo / "notes").iterdir()):
                    indicators.append(f"{repo}/notes/")
            if (repo / "build_log.md").is_file():
                indicators.append(f"{repo}/build_log.md")
            if (repo / "conversation.log").is_file():
                indicators.append(f"{repo}/conversation.log")
            if indicators:
                print(
                    "workspace: legacy state detected at "
                    + ", ".join(indicators)
                    + ". Auto-migration is disabled as of #1169 (option B). "
                    "Run `bash scripts/sutando-migrate.sh --dry-run` to preview, "
                    "then `--commit` to relocate.",
                    file=sys.stderr,
                )
        except Exception:
            pass  # never break resolution

    return target
