#!/usr/bin/env python3
"""Read a saved rule back and say whether it is loaded every session or only read on demand.

Writing a rule down and having it in the next session's context are two facts. This
reads the named file back and answers both, so a confirmation to the person can be
checked rather than assumed:

    python3 src/saved_rule_check.py --file <path the rule was written to> --text "<the rule>"

It prints one verdict line, then the sentence to say:

    loaded-every-session   the text is in what every session is given: the personal
                           instructions as the session-start hook injects them, or the
                           part of the memory index the CLI loads (stated there, or in a
                           memory file an index line inside that part points to)
    read-on-demand         the text is in the file, and nothing puts it in context unless
                           a session opens the file
    not-saved              the read-back failed, the file is a handoff note, or the memory
                           folder the CLI loads from is not the one the engine reads

Nothing is measured twice. What is injected is whatever `src/personal-claude-compact-hint.sh`
prints in this environment; what the CLI loads of the index is health-check.py's
`_index_effective_text` + `_index_loaded_prefix`. The CLI's memory folder is
`<claude home>/projects/<slug of the core's working folder>/memory`, that folder being what
`scripts/core-working-dir.sh` resolves (`--cwd` names another); the engine's is
`util_paths.memory_dir()`.

exit 0 loaded-every-session or read-on-demand, 1 not-saved, 2 cannot answer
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

from util_paths import claude_home_path, claude_project_slug, memory_dir, personal_path  # noqa: E402
from workspace_default import resolve_workspace  # noqa: E402

PERSONAL_FILE = "PERSONAL_CLAUDE.md"
INDEX_FILE = "MEMORY.md"
HINT_SCRIPT = REPO / "src" / "personal-claude-compact-hint.sh"


def _health_check():
    """health-check.py's index measurement, or None when it cannot be imported."""
    spec = importlib.util.spec_from_file_location("_hc_saved_rule", REPO / "src" / "health-check.py")
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass
    except Exception:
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


def core_working_dir() -> Optional[Path]:
    """The folder the core's CLI launches from, by the one resolver for it; None when refused."""
    script = '. "$1/scripts/core-working-dir.sh" && sutando_core_working_dir "$1"'
    try:
        run = subprocess.run(["bash", "-c", script, "bash", str(REPO)], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(run.stdout) if run.returncode == 0 and run.stdout.strip() else None


def cli_memory_dir(cwd: Path) -> Path:
    return claude_home_path("projects", claude_project_slug(cwd), "memory")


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

    if file.name == PERSONAL_FILE:
        resolved = personal_path(PERSONAL_FILE)
        if resolved.resolve() != file.resolve():
            return "read-on-demand", f"sessions are given {resolved}, not this copy"
        if text in injected_personal_text():
            return "loaded-every-session", "injected at session start, on resume and after a compaction"
        if os.environ.get("SUTANDO_CORE_SESSION") != "1":
            return "read-on-demand", "this is not a core session, so nothing injects the file here"
        return "read-on-demand", "it is below the always-loaded part of the file"

    cwd = cwd or core_working_dir()
    if cwd is None:
        return "cannot-answer", "the core's working folder could not be resolved"
    cli_dir, engine_dir = cli_memory_dir(cwd), memory_dir()
    if not (_inside(file, cli_dir) or _inside(file, engine_dir)):
        return "read-on-demand", "the file is not one a session is given"
    if cli_dir.resolve() != engine_dir.resolve():
        return "not-saved", (f"the CLI loads memory from {cli_dir} and the engine reads {engine_dir}; "
                             "they must be the same folder")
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
            return "loaded-every-session", "stated in the part of the memory index the CLI loads"
        return "read-on-demand", "it is past the part of the memory index the CLI loads"
    if any(_points_to(line, file) for line in loaded.splitlines()):
        return "loaded-every-session", ("an index line the CLI loads points to this file; "
                                        "the file itself is read on demand")
    return "read-on-demand", "no index line in the part the CLI loads points to this file"


def sentence(verdict: str, file: Path, reason: str) -> str:
    if verdict == "loaded-every-session":
        return f"saved to {file}, and it is loaded every session"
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
    return 0 if verdict in ("loaded-every-session", "read-on-demand") else 1


if __name__ == "__main__":
    sys.exit(main())
