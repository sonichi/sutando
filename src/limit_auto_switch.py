#!/usr/bin/env python3
"""On a usage limit, switch the session to the next model that has quota, once, unless the owner has
turned that off (the model-switch skill's MODEL_SWITCH_AUTO_ON_LIMIT, on by default, read by scripts/switch-model.sh).

The session's monitor (core-input-watch.py) calls `step` each tick its pane stands at a usage limit:

- The setting is asked once per limit episode (`switch-model.sh --auto-on-limit-setting`); off, nothing
  is done and the limit card follows as before.
- At most one automatic switch per session per limit window (WINDOW_S, the provider's usage window),
  kept in `<workspace>/state/limit-auto-switch.json` before the switch starts, so a crash, a restart of
  the monitor or a fallback model that is limited too never switches again: the normal card follows.
- Only a model's own limit switches (`model_only`): the limit screen names a model the runtime lists, it
  is the one in use or that is unknown, and another offered model can go on. A limit naming no model is
  the account's (the account switch, else the card), never a model switch.
- The model is the first the runtime offers (runtime_models.offer) that is neither the one in use (a
  worker's own, core_limit_hold.worker_model_in_use) nor the one that hit its limit; it is chosen on the
  limit screen and kept across that screen's Escape. None: the card.
- A limit menu on screen gets one Escape first (a /model cannot be typed under it); the switch runs on a
  later tick of the same session, once it is idle at its composer.
- The core is switched with `switch-model.sh <model> --confirm`, a pool worker with `--target worker
  --shared-folder` (a worker in the core's Claude folder too: the core starts on its own pick). The
  owner is told in one line what happened and how to switch back; the refused turn gets `continue`.

Which switch a limit gets is decided here (`model_only`): a limit that names a model while the runtime
offers another is that model's, so the shared sign-in's account is not switched for it, setting on or
off; the account switch is for a limit naming no model, or one no other model can go on from.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Callable, Dict, Optional

REPO = Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root
LEDGER = "limit-auto-switch.json"
WINDOW_S = 5 * 3600.0
SWITCH_TIMEOUT_S = 240
SETTING_TIMEOUT_S = 20
#: How many lines above a limit menu may hold the refusal it opened under.
PANE_TAIL = 30
_CAP = re.compile(r"\breached your ([A-Za-z][\w.-]{0,24}) limit\b", re.I)
#: A turn the owner or core typed; the limit menu's own command is not one.
_TURN = re.compile(r"^\s*[❯>]\s+(?!\d+\.|/rate-limit-options\b)\S")

#: What `step` did this tick.
OFF, SPENT, NONE, ESCAPED, SWITCHED, FAILED = "off", "spent", "none", "escaped", "switched", "failed"


def _ledger_path(workspace: Path) -> Path:
    from workspace_default import status_path
    return status_path(LEDGER, Path(workspace))


def _read(workspace: Path) -> dict:
    try:
        data = json.loads(_ledger_path(workspace).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def spent(workspace: Path, session: str, now: float) -> Optional[dict]:
    """The automatic switch this session already had in this window, or None."""
    row = _read(workspace).get(session)
    at = row.get("at") if isinstance(row, dict) else None
    return row if isinstance(at, (int, float)) and now - at < WINDOW_S else None


def _write(workspace: Path, session: str, row: dict, now: float) -> None:
    from file_lock import locked_file
    from local_record import write_whole
    path = _ledger_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(path.with_name(path.name + ".lock")):
        data = {k: v for k, v in _read(workspace).items()
                if isinstance(v, dict) and isinstance(v.get("at"), (int, float)) and now - v["at"] < WINDOW_S}
        data[session] = row
        write_whole(path, data)


def capped(prompt: Optional[str]) -> Optional[str]:
    """The model the limit names ("Fable"), when the screen names one."""
    m = _CAP.search(prompt or "")
    return m.group(1) if m else None


def pick(workspace: Path, runtime: Optional[str], current: Optional[str], limited: Optional[str]) -> Optional[dict]:
    """The first model the runtime offers that is not in use and not the limited one."""
    import runtime_models
    rows = runtime_models.offer(Path(workspace), runtime, current, limited)
    return rows[0] if rows else None


def _menu_refusal(prompt: Optional[str], pane: Optional[str]) -> Optional[str]:
    """The model a refusal names in the turn the live limit menu opened under, or None."""
    from hitl import tui_gate
    if tui_gate.parse_options(prompt)[1] is None:
        return None
    lines = [ln for ln in (pane or "").splitlines() if ln.strip()]
    head = next((ln.strip() for ln in (prompt or "").splitlines() if ln.strip()), None)
    at = max((i for i, ln in enumerate(lines) if ln.strip() == head), default=None)
    if at is None:
        return None
    turn = []
    for ln in reversed(lines[max(0, at - PANE_TAIL):at]):
        if _TURN.match(ln):
            break
        turn.append(ln)
    found = [m.group(1) for ln in turn for m in _CAP.finditer(ln)]
    return found[0] if found else None


def _own_limit(workspace: Path, runtime: Optional[str], prompt: Optional[str], current: Optional[str],
               pane: Optional[str] = None):
    """(the model a limit names, the model to go on with) for a model's own limit, else (None, None)."""
    import runtime_models
    try:
        limited = capped(prompt) or _menu_refusal(prompt, pane)
        if not limited or not runtime_models.lists(Path(workspace), runtime, limited):
            return None, None
        if current and current != "default" and limited.lower() not in current.lower():
            return None, None
        choice = pick(workspace, runtime, current, limited)
        return (limited, choice) if choice else (None, None)
    except Exception:  # noqa: BLE001 - an unread offer leaves the account switch as before
        return None, None


def model_only(workspace: Path, runtime: Optional[str], prompt: Optional[str], current: Optional[str],
               pane: Optional[str] = None) -> Optional[str]:
    """The model a limit names (its screen, else a refusal in the turn the live limit menu opened under) when
    the runtime lists it, it is the model in use or that is unknown, and another offered model can go on: no
    account switch for it. Else None."""
    return _own_limit(workspace, runtime, prompt, current, pane)[0]


def model_only_note(limited: str) -> str:
    """What leads the limit card when the account was left alone for a model's own limit."""
    return f"Only {limited} is at its limit, so I did not switch accounts; another model can go on now."


def setting_on(run=subprocess.run) -> bool:
    """The owner's setting, as the skill reads it; anything unread is off."""
    try:
        out = run(["bash", str(REPO / "scripts" / "switch-model.sh"), "--auto-on-limit-setting"],
                  capture_output=True, text=True, timeout=SETTING_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and (out.stdout or "").strip() == "on"


def owner_line(label: Optional[str], limited: Optional[str], name: str) -> str:
    if label:
        what = f"its {limited} limit" if limited else "a usage limit"
        return (f"{label} hit {what}, so I switched it to {name} automatically; the core's model is unchanged. "
                "To switch back, use Change on its Model row, or send /model in your DM with it.")
    what = f"my {limited} limit" if limited else "a usage limit"
    return (f"I hit {what}, so I switched to {name} automatically. "
            "To switch back, send /model here and pick the model again.")


def tell_owner(workspace: Path, line: str, now: float) -> bool:
    """One proactive line to the owner's DM."""
    try:
        import result_publish
        from proactive_routing import proactive_filename
        result_publish.publish_text(Path(workspace) / "results" / proactive_filename(int(now * 1000)), line + "\n")
        return True
    except Exception:  # noqa: BLE001 - the switch stands; only the line is lost
        return False


def step(memo: Dict, workspace: Path, socket: str, session: str, runtime: Optional[str], prompt: Optional[str],
         *, seat: Optional[str], current: Optional[str], menu: bool, send_key: Callable[[str], bool],
         env: Optional[dict] = None, now: Optional[float] = None, run=subprocess.run) -> Optional[str]:
    """One tick at a usage limit. `memo` lives for the episode (the caller drops it once the pane leaves
    the limit). Returns what was done this tick, or None once the episode is settled."""
    now = time.time() if now is None else now
    if memo.get("settled") or runtime not in (None, "claude"):
        return None
    if "on" not in memo:
        memo["on"] = setting_on(run)
    if not memo["on"]:
        memo["settled"] = True
        return OFF
    if spent(workspace, session, now):
        memo["settled"] = True
        return SPENT
    if "choice" in memo:
        limited, choice = memo["limited"], memo["choice"]   # decided on the limit screen, before its Escape
    else:
        # Only a model's own limit (model_only) switches the model; one naming no model is the account's.
        limited, choice = _own_limit(workspace, runtime, prompt, current)
        if choice is None:
            memo["settled"] = True
            return NONE
        memo["limited"], memo["choice"] = limited, choice
    if menu:
        if memo.get("escaped"):
            return None         # the menu outlived its Escape: the card, once the caller's episode settles
        memo["escaped"] = True
        send_key("Escape")
        return ESCAPED
    memo["settled"] = True
    arg, name = choice["arg"], choice.get("label") or choice["arg"]
    row = {"at": now, "from": limited or current, "to": arg, "seat": seat or "", "result": "started"}
    try:
        _write(workspace, session, row, now)
    except OSError:
        return FAILED           # unrecorded, a switch could repeat: none is made
    argv = ["bash", str(REPO / "scripts" / "switch-model.sh"), arg, "--confirm", "--socket", socket,
            "--session", session] + (["--target", "worker", "--shared-folder"] if seat else [])
    try:
        rc = run(argv, capture_output=True, text=True, timeout=SWITCH_TIMEOUT_S, env=env,
                 stdin=subprocess.DEVNULL).returncode
    except (OSError, subprocess.SubprocessError):
        rc = None
    row["result"] = "switched" if rc == 0 else f"failed:{rc}"
    try:
        _write(workspace, session, row, now)
    except OSError:
        pass
    if rc != 0:
        return FAILED
    tell_owner(workspace, owner_line(seat, limited, name), now)
    return SWITCHED
