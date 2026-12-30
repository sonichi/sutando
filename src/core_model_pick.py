#!/usr/bin/env python3
"""The model the Claude core starts on: `<workspace>/state/core-model`, one line, passed as `--model`.

Claude Code's `/model` saves its pick as the default of the Claude folder the session runs in, and pool
workers run in the core's folder, so that default is the last pick of any session, not the core's. The
core therefore starts on its own recorded pick (src/agent/claude/cli/start-cli.sh), and a worker with no
pick of its own starts on the core's (launch-worker-session.sh); nothing depends on the folder's default.

Written by the core's own model switch (skills/model-switch/scripts/switch-model.sh), the exact name it
switched to, a `[1m]` variant or `default` included. Before a worker in the core's folder is switched,
`seed` records the folder's current default (or `default`) when the core has no pick yet, so that
switch cannot become the core's next model. Nothing recorded: no `--model`, as before.

  core_model_pick.py get <workspace>                       # prints the pick, or nothing
  core_model_pick.py set <workspace> <model>               # keeps it
  core_model_pick.py seed <workspace> --settings FILE      # keeps the folder's default, only when none is kept
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_model_switch  # noqa: E402
from workspace_default import status_path  # noqa: E402

NAME = "core-model"


def path(workspace) -> Path:
    return status_path(NAME, Path(workspace))


def get(workspace) -> str:
    """The core's pick, '' when none is kept or it is not a model name."""
    try:
        said = path(workspace).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return said if claude_model_switch.MODEL_RE.match(said) else ""


def set(workspace, model: str) -> str:  # noqa: A001 - the verb the command line names
    model = str(model or "").strip()
    if not claude_model_switch.MODEL_RE.match(model):
        raise ValueError("not a model name")
    file = path(workspace)
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_name(file.name + ".tmp")
    tmp.write_text(model + "\n", encoding="utf-8")
    os.replace(tmp, file)
    return model


def seed(workspace, settings) -> str:
    """Keep the folder's current default as the core's pick when none is kept yet; the pick now kept."""
    kept = get(workspace)
    if kept:
        return kept
    try:
        data = json.loads(Path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    model = data.get("model") if isinstance(data, dict) else None
    return set(workspace, model if isinstance(model, str) and claude_model_switch.MODEL_RE.match(model) else "default")


def main(argv) -> int:
    try:
        if len(argv) == 3 and argv[1] == "get":
            out = get(argv[2])
        elif len(argv) == 4 and argv[1] == "set":
            out = set(argv[2], argv[3])
        elif len(argv) == 5 and argv[1] == "seed" and argv[3] == "--settings":
            out = seed(argv[2], argv[4])
        else:
            print("usage: core_model_pick.py get <ws> | set <ws> <model> | seed <ws> --settings FILE", file=sys.stderr)
            return 2
    except (ValueError, OSError) as e:
        print(f"core_model_pick: {e}", file=sys.stderr)
        return 1
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
