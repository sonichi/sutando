"""Point the core's launch seat at a test's Claude config folder.

The launcher's resolver (src/claude_config_dir.sh), and so core_limit_hold.launch_config_dir(),
takes the workspace's configured seat over a caller's CLAUDE_CONFIG_DIR. A test that names the
core's folder therefore configures it as the seat of a test-mode workspace:

    env = seat_env(cfg, ws)                      # ws: the test's workspace, or None for one beside cfg
    mock.patch.dict(os.environ, env)
"""
from __future__ import annotations

import json
from pathlib import Path

_LOCAL = "sutando.config.local.json"


def point_seat(ws: "Path | str", cfg: "Path | str") -> None:
    """Make `cfg` the configured Claude seat of workspace `ws`, keeping the file's other keys."""
    path = Path(ws) / _LOCAL
    Path(ws).mkdir(parents=True, exist_ok=True)
    try:
        layer = json.loads(path.read_text())
    except (OSError, ValueError):
        layer = {}
    layer["core_config_dirs"] = [{"id": "claude", "type": "claude", "env_name": "CLAUDE_CONFIG_DIR",
                                  "synced": False, "value": str(cfg)}]
    path.write_text(json.dumps(layer))


def seat_env(cfg: "Path | str", ws: "Path | str | None" = None) -> "dict[str, str]":
    """The environment under which the launcher resolves `cfg` as the core's seat."""
    ws = Path(ws) if ws is not None else Path(str(cfg) + ".ws")
    point_seat(ws, cfg)
    return {"SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(ws), "CLAUDE_CONFIG_DIR": str(cfg)}
