#!/usr/bin/env python3
"""Read a saved rule back and say whether it is configured to load every session or only read on demand.

Writing a rule down and having it in the next session's context are two facts. This
reads the named file back and answers both, so a confirmation to the person can be
checked rather than assumed:

    python3 src/saved_rule_check.py --file <path the rule was written to> --text "<the rule>"

It prints one verdict line, then the sentence to say:

    loaded-every-session   configured to load, not seen loading: only a real session shows
                           that. The text itself is in what every session is given: the personal
                           instructions as the session-start hook injects them (and only
                           while that text is within what Claude Code delivers of a hook's
                           output), or the part of the memory index the CLI loads
    load-unverified        the text was read back from the right place, but the settings the
                           CLI reads do not establish that sessions load it: the hook is
                           not registered for every start, hooks or auto memory are off, or
                           the working folder is not recorded as trusted
    read-on-demand         the text is in the file, and nothing puts it in context unless
                           a session opens the file; a memory file is this even when a
                           loaded index line points to it
    not-saved              the read-back failed, the file is a handoff note, or the file is
                           in a memory folder the engine reads and the CLI does not load

Nothing is measured twice. What is injected is whatever `src/personal-claude-compact-hint.sh`
prints in this environment; what the CLI loads of the index is health-check.py's
`_index_effective_text` + `_index_loaded_prefix`. The CLI's memory folder is
`autoMemoryDirectory` when the settings name one, else
`<claude home>/projects/<slug of the project folder>/memory`. The project folder is the
repository that holds the core's working folder: the main checkout, for a linked worktree or a
subfolder; the working folder itself outside a repository. The working folder is what
`scripts/core-working-dir.sh` resolves (`--cwd` names another). The engine's folder is
`util_paths.memory_dir()`. The settings read are the working folder's
`.claude/settings.local.json` and `.claude/settings.json`, then `<claude home>/settings.json`;
managed settings and a launch-time `--settings` value cannot be seen from here.

exit 0 loaded-every-session, load-unverified or read-on-demand, 1 not-saved, 2 cannot answer
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root
sys.path.insert(0, str(REPO / "src"))

from claude_hooks_settings import active_hook, effective_setting  # noqa: E402
from util_paths import claude_home_path, claude_project_slug, memory_dir, personal_path  # noqa: E402

from workspace_default import resolve_workspace  # noqa: E402

PERSONAL_FILE = "PERSONAL_CLAUDE.md"
INDEX_FILE = "MEMORY.md"
HINT_SCRIPT = REPO / "src" / "personal-claude-compact-hint.sh"
# Claude Code's documented cap on one hook string; over it the session gets a path and a preview.
HOOK_CONTEXT_CAP = 10_000


def _health_check():
    """health-check.py's index measurement, or None when it cannot be imported."""
    spec = importlib.util.spec_from_file_location("_hc_saved_rule", REPO / "src" / "health-check.py")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except (Exception, SystemExit):
        return None
    need = ("_index_effective_text", "_index_loaded_prefix")
    return mod if all(hasattr(mod, n) for n in need) else None


def injected_personal_text() -> str:
    """What the session-start hook injects in this environment ('' when it injects nothing)."""
    try:
        run = subprocess.run(["bash", str(HINT_SCRIPT)], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=60)
        return json.loads(run.stdout)["hookSpecificOutput"]["additionalContext"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return ""


def hook_characters(text: str) -> int:
    """Length as the CLI counts it; UTF-16 units, so a character outside the BMP counts twice."""
    return len(text.encode("utf-16-le")) // 2


def core_working_dir() -> Optional[Path]:
    """The folder the core's CLI launches from, by the one resolver for it; None when refused."""
    script = '. "$1/scripts/core-working-dir.sh" && sutando_core_working_dir "$1"'
    try:
        run = subprocess.run(["bash", "-c", script, "bash", str(REPO)], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    folder = run.stdout.rstrip("\n")
    return Path(folder) if run.returncode == 0 and folder else None


def cli_settings(cwd: Path) -> list[Path]:
    """The settings files the CLI reads for a session in ``cwd``, highest precedence first."""
    return [cwd / ".claude" / "settings.local.json", cwd / ".claude" / "settings.json",
            claude_home_path("settings.json")]


def folder_trusted(cwd: Path) -> bool:
    """True when the CLI's own record marks ``cwd`` as trusted; hooks are held back until then."""
    try:
        record = json.loads(claude_home_path(".claude.json").read_text(encoding="utf-8"))
        entry = record["projects"][str(cwd)]
        return entry.get("hasTrustDialogAccepted") is True
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def hook_load_gap(cwd: Path) -> str:
    """Why the session-start hook's injection is not established for ``cwd`` ('' when it is)."""
    active, why = active_hook(cli_settings(cwd), "SessionStart", HINT_SCRIPT)
    if not active:
        return why
    if not folder_trusted(cwd):
        return f"{cwd} is not recorded as a trusted folder, and hooks wait for that"
    return ""


def memory_load_gap(cwd: Path) -> str:
    """Why auto memory's load is not established for ``cwd`` ('' when it is)."""
    if os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY") == "1":
        return "auto memory is turned off (CLAUDE_CODE_DISABLE_AUTO_MEMORY=1)"
    try:
        enabled, where = effective_setting(cli_settings(cwd), "autoMemoryEnabled")
    except ValueError as exc:
        return str(exc)
    if enabled is False:
        return f"auto memory is turned off (autoMemoryEnabled) in {where}"
    return ""


def memory_project_root(cwd: Path) -> Optional[Path]:
    """The folder the CLI names a session's memory after: the repository's main checkout, else ``cwd``.

    Every worktree and subfolder of one repository shares one memory folder. None when git cannot say.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        run = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    if run.returncode != 0:
        return cwd if "not a git repository" in run.stderr else None
    common = Path(run.stdout.rstrip("\n"))
    return common.parent if common.name == ".git" else None


def cli_memory_dir(cwd: Path) -> Optional[Path]:
    """The memory folder the CLI loads for a session in ``cwd``; None when it cannot be told."""
    try:
        named, _ = effective_setting(cli_settings(cwd), "autoMemoryDirectory")
    except ValueError:
        named = None
    if isinstance(named, str) and named.strip():
        return Path(os.path.expanduser(named))
    root = memory_project_root(cwd)
    return None if root is None else claude_home_path("projects", claude_project_slug(root), "memory")


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def is_handoff_file(file: Path) -> bool:
    """True for a relay note, pending or drained, and for the snapshot the handoff rebuilds."""
    workspace = resolve_workspace(migrate=False)
    return _inside(file, workspace / "relay") or file.resolve() == (workspace / "session-state.md").resolve()


def _points_to(line: str, target: Path) -> bool:
    return target.name in line or f"({target.stem})" in line


def check(file: Path, text: str, cwd: Optional[Path]) -> tuple[str, str]:
    """(verdict, reason) for ``text`` read back from ``file``."""
    try:
        content = file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return "not-saved", f"cannot read {file}: {exc.__class__.__name__}"
    if not text.strip() or text not in content:
        return "not-saved", f"the text is not in {file}"
    if is_handoff_file(file):
        return "not-saved", "a handoff note lasts one handoff; save the rule to memory or the personal instructions"

    cwd = cwd or core_working_dir()
    if cwd is None:
        return "cannot-answer", "the core's working folder could not be resolved"

    if file.name == PERSONAL_FILE:
        resolved = personal_path(PERSONAL_FILE)
        if resolved.resolve() != file.resolve():
            return "read-on-demand", f"sessions are given {resolved}, not this copy"
        injected = injected_personal_text()
        size = hook_characters(injected)
        if text in injected and size > HOOK_CONTEXT_CAP:
            return "read-on-demand", (f"the injected part is {size} characters and Claude Code delivers at most "
                                      f"{HOOK_CONTEXT_CAP} of a hook's text (over that, a file path and a short "
                                      "preview): move the marker up or shorten the part above it")
        if text in injected:
            gap = hook_load_gap(cwd)
            if gap:
                return "load-unverified", gap
            return "loaded-every-session", ("injected whenever a session starts: startup, resume, clear, "
                                            "compact and fork")
        if os.environ.get("SUTANDO_CORE_SESSION") != "1":
            return "read-on-demand", "this is not a core session, so nothing injects the file here"
        return "read-on-demand", "it is below the always-loaded part of the file"

    cli_dir, engine_dir = cli_memory_dir(cwd), memory_dir()
    if cli_dir is None:
        if _inside(file, engine_dir) or _inside(file, claude_home_path("projects")):
            return "load-unverified", f"git could not say which repository {cwd} belongs to, so the memory folder the CLI loads is unknown"
        return "read-on-demand", "the file is not one a session is given"
    in_cli = _inside(file, cli_dir)
    if not (in_cli or _inside(file, engine_dir)):
        return "read-on-demand", "the file is not one a session is given"
    differ = cli_dir.resolve() != engine_dir.resolve()
    if differ and not in_cli:
        return "not-saved", (f"the file is in {engine_dir}, which only the engine reads; "
                             f"the CLI loads memory from {cli_dir}: save the rule there")
    note = f" (note: the engine reads a different folder, {engine_dir})" if differ else ""
    hc = _health_check()
    if hc is None:
        return "cannot-answer", "health-check.py's index measurement is not importable"
    try:
        index = (cli_dir / INDEX_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        index = ""
    loaded = hc._index_loaded_prefix(hc._index_effective_text(index))[0]
    if file.resolve() == (cli_dir / INDEX_FILE).resolve():
        if text in loaded:
            gap = memory_load_gap(cwd)
            if gap:
                return "load-unverified", gap + note
            return "loaded-every-session", "stated in the part of the memory index the CLI loads" + note
        return "read-on-demand", "it is past the part of the memory index the CLI loads" + note
    if any(_points_to(line, file) for line in loaded.splitlines()):
        return "read-on-demand", ("an index line the CLI loads points to this file, but the rule itself "
                                  "is not stated there" + note)
    return "read-on-demand", "no index line in the part the CLI loads points to this file" + note


def sentence(verdict: str, file: Path, reason: str) -> str:
    if verdict == "loaded-every-session":
        return f"saved to {file}; configured to load every session; actual load unverified"
    if verdict == "load-unverified":
        return f"saved to {file} and read back; that every session loads it is not verified ({reason})"
    if verdict == "read-on-demand":
        return f"saved to {file}; it is read on demand"
    return f"not saved ({reason})"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--file", required=True)
    parser.add_argument("--text", required=True)
    parser.add_argument("--cwd", default=None)
    args = parser.parse_args(argv)
    file = Path(os.path.expanduser(args.file))
    verdict, reason = check(file, args.text, Path(args.cwd) if args.cwd else None)
    print(f"{verdict}: {reason}")
    if verdict == "cannot-answer":
        return 2
    print(f"say: {sentence(verdict, file, reason)}")
    return 0 if verdict in ("loaded-every-session", "load-unverified", "read-on-demand") else 1


if __name__ == "__main__":
    sys.exit(main())
