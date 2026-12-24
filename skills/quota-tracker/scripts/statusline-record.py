#!/usr/bin/env python3
"""Claude Code status line command: records the input's `rate_limits` into
state/quota-state.json (src/quota_record.py) and, in the core's own session, its model
(src/core_session_model.py), starts a due usage report fetch for a subscriber's account
(usage_report.py, detached), then prints the passthrough status
line's output unchanged, or a short line of its own. Never fails, never waits long.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

PASSTHROUGH_TIMEOUT_S = 5


def _short_line(status) -> str:
    parts = []
    model = status.get("model") if isinstance(status, dict) else None
    name = model.get("display_name") if isinstance(model, dict) else None
    if isinstance(name, str) and name:
        parts.append(name)
    limits = status.get("rate_limits") if isinstance(status, dict) else None
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        win = limits.get(key) if isinstance(limits, dict) else None
        used = win.get("used_percentage") if isinstance(win, dict) else None
        if isinstance(used, (int, float)) and not isinstance(used, bool):
            parts.append(f"{label} {used:g}%")
    parts += [f"{lane['model']} {lane['used_pct']:g}%" for lane in _scoped_lanes()]
    who = _account_label()
    if who:
        parts.append(who)
    return " · ".join(parts)


def _scoped_lanes() -> list:
    """This session's account's fresh model-scoped weekly lanes from the quota record; [] if none."""
    try:
        import quota_record
        import quota_status
        import statusline_config as cfg
        from claude_account import account_key
        rec = quota_record.read(quota_record.quota_path(cfg.workspace()))
        held = rec.get("accounts") if isinstance(rec.get("accounts"), dict) else {}
        return quota_status.scoped_lanes(held.get(account_key(os.environ.get("CLAUDE_CONFIG_DIR"))))
    except Exception:  # noqa: BLE001
        return []


PREVIOUS = "previous account"
RESTART_TO_SWITCH = "restart to switch"
NEXT_REQUEST = "next request uses"


def _account_label() -> str:
    """Which login and organisation this session is on, as the quota record names it; "" if unknown.
    After its folder signed in to another account: a session that keeps its launch account names it
    and the restart that switches it; one that has moved in place names the folder's; one that moves
    with its next request says so."""
    try:
        from claude_account import account_digest, account_identity, oauth_account
        acct = oauth_account(os.environ.get("CLAUDE_CONFIG_DIR"))
        named = account_identity(acct)
        label = named["label"] if named else ""
    except Exception:  # noqa: BLE001
        return ""
    try:
        import core_limit_hold
        import quota_record
        import statusline_config as cfg
        ws = cfg.workspace()
        change = core_limit_hold.session_account_change(ws)
        if not change:
            return label
        on, to, use = change
        if use == core_limit_hold.LIKELY:
            return label
        old = quota_record.recorded_label(ws, on)
        new = label if label and label != old and account_digest(acct) == to else ""
        if use == core_limit_hold.PENDING:
            return " · ".join(p for p in (old or PREVIOUS, f"{NEXT_REQUEST} {new}" if new else "") if p)
        if not old:
            return f"{PREVIOUS} · {RESTART_TO_SWITCH}"
        return f"{old} · restart to use {new}" if new else f"{old} · {RESTART_TO_SWITCH}"
    except Exception:  # noqa: BLE001 — unread is today's label, never a guess
        return label


def main() -> None:
    raw = b""
    status = None
    try:
        raw = sys.stdin.buffer.read()
        status = json.loads(raw.decode("utf-8") or "null")
    except Exception:  # noqa: BLE001 — the status line renders whatever the input
        pass
    cfg = None
    try:
        import statusline_config as cfg
        import core_limit_hold
        core_limit_hold.observe_session_use(cfg.workspace(), status)
    except Exception:  # noqa: BLE001
        pass
    try:
        import quota_record
        quota_record.record_statusline(cfg.workspace(), status)
    except Exception:  # noqa: BLE001
        pass
    try:
        import core_session_model
        core_session_model.record_statusline(cfg.workspace(), status)
    except Exception:  # noqa: BLE001
        pass
    try:
        import quota_record
        import usage_report
        if quota_record.windows_from_statusline(status) is not None:  # a subscriber's session
            usage_report.maybe_spawn(cfg.workspace(), os.environ.get("CLAUDE_CONFIG_DIR"))
    except Exception:  # noqa: BLE001
        pass
    try:
        cmd = cfg.passthrough_command(os.environ.get("CLAUDE_CONFIG_DIR")) if cfg else None
        if cmd:
            out = subprocess.run(cmd, shell=True, input=raw, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=PASSTHROUGH_TIMEOUT_S)
            sys.stdout.buffer.write(out.stdout)
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        print(_short_line(status))
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    try:
        main()
    finally:
        sys.stdout.flush()
        os._exit(0)
