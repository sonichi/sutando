#!/usr/bin/env python3
"""`on_session_config` hook: registers glance_hook.py in one Claude config dir while
AGENT_GLANCE_ENABLED is on, and takes out exactly those entries, and every record, while it is off."""
from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import glance_state as gs
import settings_update
from skill_hooks import python_runner_prefix

REPO = Path(__file__).resolve().parents[3]
HOOK = Path(__file__).resolve().parents[1] / "hooks" / "glance_hook.py"
MARK = "/agent-glance/hooks/glance_hook.py"
QUICK_S, ANSWER_S = 10, 24 * 3600
# event -> matcher. A tool call costs two runs, PreToolUse and PostToolBatch; the rest are rare.
EVENTS = {"SessionStart": None, "SessionEnd": None, "UserPromptSubmit": None, "MessageDisplay": None,
          "PreToolUse": None, "PermissionRequest": None, "PostToolUse": "AskUserQuestion", "PostToolBatch": None,
          "Notification": "|".join(sorted(gs.NOTIFIED)), "Elicitation": None, "ElicitationResult": None,
          "SubagentStop": None, "Stop": None, "StopFailure": None, "Interrupt": None}


def entry(name: str) -> dict:
    q = shlex.quote(str(HOOK))
    hook = {"type": "command", "command": f"[ -f {q} ] || exit 0; {python_runner_prefix(REPO)}exec \"$_py\" {q}",
            "timeout": ANSWER_S if name == "PermissionRequest" else QUICK_S}
    if name == "MessageDisplay":
        hook["async"] = True  # Claude Code holds each batch of text back until a synchronous one returns
    return {**({"matcher": EVENTS[name]} if EVENTS[name] else {}), "hooks": [hook]}


def without_ours(groups: list) -> list:
    out = []
    for g in groups:
        inner = g.get("hooks") if isinstance(g, dict) else None
        if isinstance(inner, list):
            left = [h for h in inner if not (isinstance(h, dict) and MARK in str(h.get("command") or ""))]
            if len(left) != len(inner):
                if not left:
                    continue
                g = {**g, "hooks": left}
        out.append(g)
    return out


def _wanted(settings: dict, on: bool) -> None:
    """Bring `settings` to hold exactly our entries (`on`) or none of them, leaving every other hook as it is."""
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict) or not all(isinstance(g, list) for g in hooks.values()):
        raise ValueError("settings.json is not usable")
    wanted = {}
    for name in [*hooks, *(n for n in EVENTS if on and n not in hooks)]:
        old = hooks.get(name, [])
        groups = without_ours(old) + ([entry(name)] if on and name in EVENTS else [])
        if groups or not old:
            wanted[name] = groups
    if wanted:
        settings["hooks"] = wanted
    elif hooks:
        del settings["hooks"]


def install(config_dir: str, on: bool) -> str:
    changed = settings_update.update(Path(config_dir) / "settings.json", lambda settings: _wanted(settings, on))
    return ("installed" if on else "removed") if changed else "unchanged"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="install_hooks")
    ap.add_argument("--config-dir", required=True)
    a = ap.parse_args(argv)
    try:
        on = gs.glance_enabled()
        done = install(a.config_dir, on)
        for record in [] if on else gs.directory().glob("*.json"):
            gs.forget(record)
    except Exception as e:  # noqa: BLE001 - a launch never fails on this
        print(f"agent-glance: hooks left as they were ({type(e).__name__})", file=sys.stderr)
        return 0
    if done != "unchanged":
        print(f"agent-glance: hooks {done}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
