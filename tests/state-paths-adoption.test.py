#!/usr/bin/env python3
"""Adoption test for the SUTANDO_WORKSPACE contract.

## Why this test exists

Many of the recent commits in this repo are fixes of the same shape:
"module X writes/reads to `tasks/` / `results/` / `state/` / `notes/`
without going through the canonical workspace resolver, so on hosts
where `SUTANDO_WORKSPACE` is set the module writes one place while
another component reads another — split-brain that strands owner DMs
/ loses voice-agent state / pollutes `git status`."

The historic anti-pattern called out in CLAUDE.md is *"bridges fell
back to the script's repo root via `Path(__file__).resolve().parent.parent`"*.

A first version of this test (PR #991) checked only that a file
*imports* the resolver, then trusted it. @qingyun-wu's post-merge
review correctly pointed out that a file can import the resolver for
path X and still hand-roll the fallback for path Y — and that the
recommended fix-string pointed at a `state_paths` module that doesn't
exist in this repo. This rewrite addresses all five of her points.

## What this test does (per @qingyun-wu's recommendation)

For every `src/*.py` and `src/*.{ts,tsx}` source file, three checks:

  1. **Positive anti-pattern check (new, @qingyun-wu obs #2).** Fail
     when a non-allowlisted file USES a hand-rolled fallback to compose
     a runtime-state path — i.e. `<fallback-var> / "tasks"` or
     `REPO_DIR / "results"` etc., where the fallback-var is locally
     defined via `Path(__file__).parent.parent` (or similar). This is
     the documented incident shape — and it fires whether or not the
     resolver is also imported.

  2. **Runtime-state reference check (broadened regex, @qingyun-wu
     obs #3).** Fail when a file references runtime-state path tokens
     AND doesn't import the canonical resolver. Now matches single-
     quoted bare names (`'tasks'`), template literals
     (`` `${ws}/tasks/${id}` ``), and all `.ts/.tsx` files (the runner
     used to skip `.tsx`, @qingyun-wu obs #4).

  3. **Sanity assertions.** Resolver module exists; allowlist entries
     all exist on disk; the regexes match their documented forms (a
     guard against accidental loosening).

Per @qingyun-wu obs #1, the failure messages only point at
`workspace_default` / `resolve_workspace` — both real modules in this
repo. Per obs #5, the dead `_allowlisted_or_missing` placeholder was
removed.

Read-only static analysis; no fixtures, no networking. Runs in <200ms.
"""

import re
import sys
from pathlib import Path

from _helpers.repo_files import repo_files

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"

# Tokens that name runtime-state directories. A reference to any of
# these in a non-allowlisted file is a signal it touches workspace
# paths and should go through `resolve_workspace()`.
#
# Note: `data` is NOT in this list — too generic, matches `'data'`
# event-listener strings + many other unrelated uses. The original
# (v1) regex used it too but only in slash-wrapped form, so we follow
# the same scoping.
_RUNTIME_TOKENS_BARE = ("tasks", "results", "state", "notes", "logs")
_RUNTIME_TOKENS_SLASH = ("tasks", "results", "state", "notes", "data", "logs")

_BARE = "|".join(_RUNTIME_TOKENS_BARE)
_SLASH = "|".join(_RUNTIME_TOKENS_SLASH)
RUNTIME_STATE_REGEX = re.compile(
    r'(?:'
    # `"tasks"` / `'tasks'` — quoted bare name (excl. `data`)
    rf'["\']\s*(?:{_BARE})\s*["\']|'
    # `'/tasks/'` / `"/tasks/"` — slash-wrapped literal (incl. `data`)
    rf'["\']/(?:{_SLASH})/["\']|'
    # `(REPO|REPO_DIR|WORKSPACE_DIR|workspace|repo) / "tasks"` —
    # Python `/` operator OR JS path-join (per @qingyun-wu obs #2's
    # incident shape: the runtime-state path is composed off the
    # fallback var).
    rf'(?:REPO|REPO_DIR|WORKSPACE_DIR|workspace|repo)\s*/\s*["\'](?:{_SLASH})["\']|'
    # Template literal: anywhere a `${...}` is followed by `/tasks/`
    # inside a backtick string.
    rf'`[^`]*?\$\{{[^}}]+\}}\s*/(?:{_SLASH})\b[^`]*?`|'
    rf'`[^`]*?/(?:{_SLASH})\s*[/`]'
    r')'
)

# Hand-rolled fallback: matches a runtime-state token IMMEDIATELY
# composed off a fallback root (the documented incident shape, per
# @qingyun-wu obs #2). We check this on per-line basis AND require the
# line to NOT be a pure comment — file-level header doc comments
# legitimately mention `~/.sutando/workspace` in prose without
# composing a path off it.
HAND_ROLLED_COMPOSITION = re.compile(
    r'(?:'
    # Python: `Path(__file__)[.resolve()].parent.parent / "<token>"` /
    # `Path(__file__).parent.parent / "results"` etc.
    rf'Path\(__file__\)(?:\.resolve\(\))?\.parent\.parent\s*/\s*["\'](?:{_SLASH})["\']|'
    # Python/JS: literal `.sutando/workspace/<token>` in a string —
    # bypasses resolve_workspace() entirely.
    rf'\.sutando/workspace/(?:{_SLASH})\b|'
    # JS: `path.join(REPO_ROOT, '<token>')` style where REPO_ROOT names
    # itself as a fallback. The variable names (`REPO_ROOT` / `repoRoot`
    # / `FALLBACK_ROOT`) are strong-enough signals on their own — a
    # legitimate workspace root in this codebase would be named
    # `WORKSPACE_DIR` / `workspace` / `repo` and is matched by the
    # earlier alternation; these three names are reserved by convention
    # for fallback roots.
    rf'(?:REPO_ROOT|repoRoot|FALLBACK_ROOT)\s*[,/]\s*["\'](?:{_SLASH})["\']'
    r')'
)

# Canonical accessors. A file that references runtime-state must use
# one. Per @qingyun-wu obs #1, the recommended fix-string only points
# at modules that actually exist in this repo: `workspace_default`.
PY_CANONICAL = re.compile(
    r'(?:'
    r'from\s+workspace_default\s+import|'
    r'import\s+workspace_default|'
    r'resolve_workspace\s*\('
    r')'
)
TS_CANONICAL = re.compile(
    r"(?:"
    r"from\s+['\"]\./workspace_default(?:\.js)?['\"]|"
    r"resolveWorkspace\s*\("
    r")"
)

# Files that legitimately reference these strings without runtime-state
# semantics, or that legitimately define `__file__.parent.parent` for
# non-workspace purposes (e.g. walking the checkout for git operations).
# Each entry is justified, not silently allowed.
ALLOWLIST = {
    # asked_menu names state/asked-menus under the workspace its card handler passes in.
    "src/asked_menu.py",
    # task_lifecycle names tasks/, results/ and state/ under a caller-given work
    # dir and is vendored where src/ (the resolver) is not importable.
    "src/task_lifecycle.py",
    # holder_lock's only "state/" token is a legacy pidfile under a caller-given
    # work root; the module is vendored where src/ (the resolver) is not importable.
    "src/holder_lock.py",
    # room_action_cli's "state" is the room-ops reply's outcome field; it reads no file.
    "src/room_action_cli.py",
    # cloud_auth never resolves the workspace — read_cloud_auth(ws) takes the
    # dir from its caller (report-feedback / marketplace resolve it).
    "src/cloud_auth.py",
    # core_lineage never resolves the workspace — lineage_dir(workspace, host)
    # takes the root from the heartbeat, which owns the resolution.
    "src/core_lineage.py",
    # roster_membership's "state" is a roster row's field name, not a path; it reads no file.
    "src/roster_membership.py",
    # worker_terminals never resolves the workspace: read(workspace, …) takes it from its caller.
    "src/worker_terminals.py",
    # work-request-rules' "notes" is a word in a spoken-request word list, not a path.
    "src/work-request-rules.ts",
    # the seat's host declaration: "results" and "state" are its JSON keys, and every
    # directory is the absolute path the launcher wrote there; it resolves no workspace.
    "src/agent/codex/app-server/supervised_host.py",
    # proactive_routing never resolves the workspace: tasks/ is beside the state folder of the
    # activity file its caller names; vendored where src/ (the resolver) is not importable.
    "src/proactive_routing.py",
    # watched_tasks never resolves the workspace: its folders are the caller's, or those around the
    # task file its caller names; vendored where src/ (the resolver) is not importable.
    "src/watched_tasks.py",
    # task_lookup never resolves the workspace: it takes it from its caller and the
    # folders from connections.task_home ("tasks"/"results" are that dict's keys).
    "src/task_lookup.py",
    # station_stamp never resolves the workspace — read_station_stamp(ws) takes the
    # dir from its caller (marketplace / connect-apps resolve it).
    "src/station_stamp.py",
    # owner_channel never resolves the workspace — bound_worker(workspace, …) and
    # its `--workspace` CLI both take the root from the caller (the loop step).
    "src/owner_channel.py",
    # task-watch Mod never resolves the workspace itself: it takes the root from
    # `sutando-config.sh workspace` (the canonical resolver) and composes its notice path off it.
    "src/agent/claude/task-watch-mod/hooks/register.ts",
    # runtime-api views + registry never resolve the workspace — server.py
    # (the composition root) imports the canonical resolver and injects dirs.
    "src/runtime-api/instance_registry.py",
    "src/runtime-api/runtime_view.py",
    # tasks_view: flagged tokens are RPC status fields ("state": "pending"),
    # not filesystem paths; tasks/results dirs are injected by server.py.
    "src/runtime-api/tasks_view.py",
    # agent_card: flagged tokens are card/row "state" schema fields; the module
    # does no file I/O and names no workspace path.
    "src/agent_card.py",
    # The Mod's own tests resolve nothing: they spell out made-up workspaces for a stand-in host.
    "src/agent/claude/task-watch-mod/tests/task-watch.test.ts",
    # The workspace is its caller's, given as --workspace; it resolves none itself.
    "src/task_watch_owner.py",
    # issued_cards never resolves the workspace: its ledger path is composed FROM the
    # caller's workspace, task_archive.py's caller-supplies-the-path rationale.
    "src/issued_cards.py",
    # agents_room_notice, likewise: the monitor passes the workspace it writes its own signal under.
    "src/agents_room_notice.py",
    # card_tap_outcome, likewise: its records sit under the workspace its caller passes.
    "src/card_tap_outcome.py",
    # task_dispatch never resolves the workspace: worker_committed(workspace, …) reads the
    # attribution record under the root its caller (the watcher) resolved.
    "src/delivery/task_dispatch.py",
    # runtime-cli talks to the daemon over the socket only — it renders the
    # daemon's "state" fields and owns no workspace paths.
    "src/runtime-cli/sutando-runtime.py",
    "src/runtime-cli/tui.py",
    # workspace_layout cannot import the resolver it exists to repair; its
    # flagged tokens are JSON report field names, not runtime-state paths.
    "src/workspace_layout.py",
    # The canonical resolver itself — names the strings literally and
    # IS the place where the fallback shapes legitimately live.
    "src/workspace_default.py",
    "src/workspace_default.ts",
    # util_paths reads personal-asset paths only — never writes
    # runtime-state.
    "src/util_paths.py",
    # core_heartbeat is intentionally dep-free per its own comment —
    # must run before any other Sutando module is loaded, so it inlines
    # the workspace resolution rather than importing workspace_default.
    "src/core_heartbeat.py",
    # task_archive.py is a pure locator helper — it takes tasks_dir as a
    # parameter from the caller and never resolves workspace itself. The
    # flagged token appears only in the module docstring (example usage),
    # not in runnable code.
    "src/task_archive.py",
    # task-delegation.ts never resolves workspace paths itself — dirs are
    # injected by task-bridge (which resolves via workspace_default). The
    # flagged token is the `kind: 'tasks' | 'results'` TYPE UNION on the
    # injected archive callback, mirroring archiveFile's own signature.
    "src/task-delegation.ts",
    # core-input-watch.py (the core-supervisor monitor) never resolves the
    # workspace itself — the output path is passed explicitly via --out (the
    # launcher resolves it env-independently). The flagged tokens appear only
    # in the module docstring (the core-supervisor.json signal schema + usage
    # example), not in runnable code. Same rationale as task_archive.py.
    "src/core-input-watch.py",
    # core-supervisor-relay.py (the ESCALATE communicator) reads the signal file
    # path passed explicitly via --signal and never resolves the workspace itself.
    # The flagged tokens are the state/prompt field names of the core-supervisor.json
    # schema (the hash key + docstring), not a workspace-path composition.
    "src/core-supervisor-relay.py",
    # core_monitor_reload.py reads the signal file named by --out and never resolves
    # the workspace itself; the flagged token is that file's `state` field name.
    "src/core_monitor_reload.py",
    # agent_endpoint.py never resolves the workspace itself — the workspace
    # arrives in the AgentRuntime descriptor (emitted by the canonical loader
    # via `sutando-config.sh runtime`) and is injected by tests. The flagged
    # token composes the tasks dir FROM that injected value, mirroring
    # task_archive.py's caller-supplies-the-path rationale.
    "src/agent_endpoint.py",
    # mention_gate.py: every path is composed FROM a caller-injected workspace
    # (bridge/CLI resolve it) — task_archive.py's caller-supplies-the-path rationale.
    "src/mention_gate.py",
}


def _is_comment_line(line: str, suffix: str) -> bool:
    """Best-effort comment detection — used to skip lines that mention
    the fallback shape in prose (docstrings, header comments)."""
    s = line.strip()
    if suffix == ".py":
        return s.startswith("#") or s.startswith('"""') or s.startswith("'''")
    if suffix in (".ts", ".tsx"):
        return s.startswith("//") or s.startswith("*") or s.startswith("/*")
    return False


def _check_file(path: Path) -> list[str]:
    """Return list of failure messages for `path` (empty = passing)."""
    rel = path.relative_to(REPO).as_posix()
    if rel in ALLOWLIST:
        return []
    try:
        src = path.read_text()
    except Exception:
        return []

    failures = []
    suffix = path.suffix
    lines = src.split("\n")

    # Check 1: hand-rolled fallback COMPOSITION (positive anti-pattern,
    # @qingyun-wu obs #2). Fires per-line so we can skip pure comments.
    for lineno, line in enumerate(lines, 1):
        if _is_comment_line(line, suffix):
            continue
        if HAND_ROLLED_COMPOSITION.search(line):
            failures.append(
                f"{rel}:{lineno}: composes a runtime-state path off a "
                f"hand-rolled fallback ({line.strip()!r}). Use "
                f"`resolve_workspace()` (Python) or `resolveWorkspace()` "
                f"(TypeScript) — composing off `Path(__file__).parent.parent` "
                f"or a `.sutando/workspace` literal is the historic incident "
                f"shape documented in `src/workspace_default.py` and CLAUDE.md."
            )
            break  # one per file is enough — fix the pattern, not each line

    # Check 2: runtime-state reference without canonical resolver.
    if RUNTIME_STATE_REGEX.search(src):
        canonical_re = TS_CANONICAL if suffix in (".ts", ".tsx") else PY_CANONICAL
        if not canonical_re.search(src):
            for lineno, line in enumerate(lines, 1):
                if _is_comment_line(line, suffix):
                    continue
                if RUNTIME_STATE_REGEX.search(line):
                    failures.append(
                        f"{rel}:{lineno}: references runtime-state path "
                        f"({line.strip()!r}) without importing the canonical "
                        f"resolver. In Python use `from workspace_default "
                        f"import resolve_workspace`; in TypeScript use "
                        f"`import {{ resolveWorkspace }} from "
                        f"'./workspace_default.js'`. If this file legitimately "
                        f"references these tokens for non-runtime reasons, "
                        f"add {rel!r} to the ALLOWLIST in this test."
                    )
                    break

    return failures


def test_no_unauthorized_runtime_state_references():
    failures = []
    # Per @qingyun-wu obs #4: scan .py + .ts + .tsx.
    sources = [p for p in repo_files(REPO, "src") if p.suffix in (".py", ".ts", ".tsx")]
    assert sources, "no source files found to scan"
    for path in sources:
        failures.extend(_check_file(path))
    if failures:
        msg = "state-paths adoption violations:\n" + "\n".join(f"  - {f}" for f in failures)
        raise AssertionError(msg)


def test_canonical_modules_themselves_are_present():
    """Sanity: the canonical resolver we require everyone else to use
    must exist."""
    assert (SRC / "workspace_default.py").is_file(), "src/workspace_default.py missing"


def test_allowlist_entries_actually_exist():
    """Guard: an ALLOWLIST entry that no longer exists is dead config."""
    for entry in ALLOWLIST:
        path = REPO / entry
        if not path.is_file():
            raise AssertionError(
                f"ALLOWLIST entry {entry!r} does not exist — remove it from the "
                f"test if the file was deleted/renamed, or add the file back."
            )


def test_hand_rolled_composition_detection_self_check():
    """Self-test: the anti-pattern regex must match the documented
    incident shapes. Catches a regex regression where someone weakens
    the pattern without realizing it."""
    cases = [
        'Path(__file__).parent.parent / "tasks"',
        "Path(__file__).resolve().parent.parent / 'results'",
        '"/.sutando/workspace/tasks"',
        "path.join(REPO_ROOT, 'tasks')",
        "path.join(repoRoot, 'state')",
    ]
    for c in cases:
        assert HAND_ROLLED_COMPOSITION.search(c), (
            f"HAND_ROLLED_COMPOSITION regex no longer matches the documented "
            f"incident shape: {c!r}"
        )


def test_hand_rolled_composition_negative_cases():
    """Self-test: must NOT match comment-prose mentions of the fallback
    path. These are legitimate documentation; the per-line check
    skips comments, but the regex itself shouldn't be hair-trigger."""
    negative_cases = [
        # Prose docstring mention — not a composition.
        '# (default ~/.sutando/workspace/), not the repo checkout.',
        '* SUTANDO_WORKSPACE — Per-user workspace dir',
        # Event listener strings — `data` is the event name, not a dir.
        "req.on('data', (c) => ...)",
        # File-level docstring just mentioning the path.
        "// helpers resolve to `$SUTANDO_WORKSPACE` (default `~/.sutando/workspace/`)",
    ]
    for c in negative_cases:
        # The regex itself may or may not match these (e.g. `~/.sutando/workspace/`
        # in a comment is intentionally NOT in the composition regex because
        # there's no trailing token); the per-line comment-skip handles the rest.
        # This test pins that NO false positive matches the composition shape.
        assert not HAND_ROLLED_COMPOSITION.search(c), (
            f"HAND_ROLLED_COMPOSITION unexpectedly matched a non-composition "
            f"form: {c!r}"
        )


def test_runtime_state_regex_self_check():
    """Self-test: the runtime-state regex must match common forms,
    including the single-quote + template-literal forms @qingyun-wu
    pointed out the original regex was missing."""
    cases = [
        # Original cases the v1 regex already caught:
        '"tasks"',
        "'/tasks/'",
        'REPO / "tasks"',
        # New cases per @qingyun-wu obs #3:
        "join(ws, 'tasks')",        # single-quoted bare
        "`${ws}/tasks/${id}`",       # template literal with /tasks/
        "`${repoRoot}/results`",     # template literal terminating at backtick
    ]
    for c in cases:
        assert RUNTIME_STATE_REGEX.search(c), (
            f"RUNTIME_STATE_REGEX no longer matches form: {c!r} — "
            f"per @qingyun-wu obs #3 these are common path-building shapes "
            f"that must trip the gate."
        )


def test_runtime_state_regex_no_data_false_positive():
    """Regression guard: `'data'` as an event-listener string or
    similar unrelated single-quoted bare name must NOT trip the gate
    (the per-line check excludes `data` from the bare-quoted
    alternation to avoid this false positive)."""
    assert not RUNTIME_STATE_REGEX.search(
        "req.on('data', (c: Buffer) => chunks.push(c));"
    ), "false positive on `'data'` as event-listener string"


def main():
    failures = []
    for fn in (
        test_no_unauthorized_runtime_state_references,
        test_canonical_modules_themselves_are_present,
        test_allowlist_entries_actually_exist,
        test_hand_rolled_composition_detection_self_check,
        test_hand_rolled_composition_negative_cases,
        test_runtime_state_regex_self_check,
        test_runtime_state_regex_no_data_false_positive,
    ):
        try:
            fn()
            print(f"  ✓ {fn.__name__}")
        except AssertionError as e:
            failures.append(f"{fn.__name__}: {e}")
            print(f"  ✗ {fn.__name__}")
    if failures:
        print("\nFailures:")
        for f in failures:
            print(f"  {f}")
        sys.exit(1)
    print("All state-paths adoption tests passed.")


if __name__ == "__main__":
    main()
