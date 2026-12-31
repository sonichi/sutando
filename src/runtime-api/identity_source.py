#!/usr/bin/env python3
"""Where the identity surface reads from, and the one IdentityView built
from it. The daemon and the CLI's no-daemon read both construct through
build_identity_view, so they cannot drift onto different channel or host
sources.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from identity_view import IdentityView
from rundir import instance_id

_HERE = Path(__file__).resolve().parent


def _src_on_path() -> None:
    if (src := str(_HERE.parent)) not in sys.path:
        sys.path.insert(0, src)


def channels_dir() -> str | None:
    """Channel access configs via the canonical resolver (util_paths); None
    if unresolvable — the identity surface then simply omits channel data."""
    try:
        _src_on_path()
        from util_paths import claude_home_path  # noqa: PLC0415
        return str(claude_home_path("channels"))
    except Exception:  # noqa: BLE001
        return None


def host_label() -> str | None:
    """This host's per-host label (matches the cores heartbeat basename).
    SUTANDO_HOST_LABEL wins, else the canonical resolver (util_paths); best-effort."""
    env = os.environ.get("SUTANDO_HOST_LABEL")
    if env:
        return env
    try:
        _src_on_path()
        from util_paths import host_label as resolve  # noqa: PLC0415
        return resolve() or None
    except Exception:  # noqa: BLE001
        return None


def build_identity_view(state_dir, actor_id: str,
                        label: str | None) -> IdentityView:
    return IdentityView(state_dir, actor_id, channels_dir=channels_dir(),
                        host_label=label, instance=instance_id())
