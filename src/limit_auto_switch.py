#!/usr/bin/env python3
"""On a usage limit, switch the session to the next model that has quota, once, when the owner has
turned that on (the model-switch skill's MODEL_SWITCH_AUTO_ON_LIMIT, read by scripts/switch-model.sh).

The session's monitor (core-input-watch.py) calls `step` each tick its pane stands at a usage limit:

- The setting is asked when a limit episode starts and before each switch (`switch-model.sh
  --auto-on-limit-setting`); off, nothing is done and the limit card follows as before.
- At most one automatic switch per session per limit window (WINDOW_S, the provider's usage window),
  kept in `<workspace>/state/limit-auto-switch.json` before the switch starts, so a crash, a restart of
  the monitor or a fallback model that is limited too never switches again: the normal card follows.
- The model is the first the runtime offers (runtime_models.offer) that is neither the one in use (a
  worker's own, core_limit_hold.worker_model_in_use) nor the one that hit its limit; it is chosen on the
  limit screen and kept across that screen's Escape. The owner's choice on the model card (`switch-model.sh
  --choices`) names the version of a family; a family the runtime's own menu, once read, does not list is left out.
- A model Claude Code says this account cannot use is left out for the window and the next one is tried; a
  switch refused before anything was typed is tried again up to TRIES times and never spends the window. The
  limit card says either (`memo["note"]`). Before every try the setting is asked again and the session's model
  compared: turned off, or another model picked by the person, ends it. None, or a limit naming no model on a session whose
  model is unknown: the card.
- A limit menu on screen gets one Escape first (a /model cannot be typed under it); the switch runs on a
  later tick of the same session, once it is idle at its composer.
- The core is switched with `switch-model.sh <model> --confirm`, a pool worker with `--target worker
  --shared-folder` (a worker in the core's Claude folder too: the core starts on its own pick). The
  owner is told in one line what happened and how to switch back; the refused turn gets `continue`.

Which switch a limit gets is decided here (`model_only`): a limit that names a model while the runtime
offers another is that model's, so the shared sign-in's account is not switched for it, setting on or
off; the account switch is for a limit naming no model, or one no other model can go on from.

    python3 src/limit_auto_switch.py status    # reads only: the setting, the list, and what each session would get now
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, Optional

REPO = Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root
LEDGER = "limit-auto-switch.json"
WINDOW_S = 5 * 3600.0
SWITCH_TIMEOUT_S = 240
SETTING_TIMEOUT_S = 20
#: switch-model.sh's exits: 16 the CLI says the model cannot be used; the others prove nothing was typed
#: (17 is --tell-unsent's), so only they may be tried again.
UNAVAILABLE_RC, OURS_RC = 16, {3: "its session was not found", 5: "its input box held unsent text",
                               14: "its session could not be told", 17: "its screen could not be read"}
TRIES, RETRY_S = 5, 30.0
PICKED = "You picked another model meanwhile, so I left it at that."
NOTHING_LEFT = "No other model is left that costs nothing extra, so I changed nothing."
#: How many lines above a limit menu may hold the refusal it opened under.
PANE_TAIL = 30
_CAP = re.compile(r"\b(?:reached your ([A-Za-z][\w.-]{0,24})|hit your (Fable|Opus|Sonnet|Haiku)(?: [\d.]+)?) limit\b", re.I)
#: A turn the owner or core typed; the limit menu's own command is not one.
_TURN = re.compile(r"^\s*[❯>]\s+(?!\d+\.|/rate-limit-options\b)\S")

#: What `step` did this tick.
OFF, SPENT, NONE, ESCAPED, SWITCHED, FAILED = "off", "spent", "none", "escaped", "switched", "failed"
UNAVAILABLE, HELD = "unavailable", "held"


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


def _write(workspace: Path, session: str, row: Optional[dict], now: float) -> None:
    """Keep `row` for the session, or with None take its row out."""
    from file_lock import locked_file
    from local_record import write_whole
    path = _ledger_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(path.with_name(path.name + ".lock")):
        data = {k: v for k, v in _read(workspace).items()
                if isinstance(v, dict) and isinstance(v.get("at"), (int, float)) and now - v["at"] < WINDOW_S}
        data.pop(session, None)
        if row is not None:
            data[session] = row
        write_whole(path, data)


def capped(prompt: Optional[str]) -> Optional[str]:
    """The model the limit names ("Fable"), when the screen names one."""
    m = _CAP.search(prompt or "")
    return m.group(1) or m.group(2) if m else None


_FAMILY = re.compile(r"\b(opus|sonnet|haiku|fable)\b", re.I)


def card_choices(run=subprocess.run) -> list:
    """The model card's own list (MODEL_SWITCH_CHOICES, through the skill's script) as rows of a runtime list, but
    the 1M-context ones, which can be billed apart."""
    from claude_model_switch import MODEL_RE
    try:
        out = run(["bash", str(REPO / "scripts" / "switch-model.sh"), "--choices"], capture_output=True, text=True,
                  timeout=SETTING_TIMEOUT_S, env=_live_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for entry in (out.stdout or "").strip().split(";") if out.returncode == 0 else []:
        arg, _, label = (part.strip() for part in entry.partition("="))
        if label and arg != "default" and not arg.endswith("[1m]") and MODEL_RE.match(arg):
            rows.append({"key": arg, "label": label, "model": None, "arg": arg, "current": False})
    return rows


def after_fable(run=subprocess.run) -> str:
    """What Claude Code's own Fable refusal is answered with: the model card's first choice that is not Fable."""
    return next((r["arg"] for r in card_choices(run) if not _is(r["arg"], "fable")), "opus")


def _is(arg: str, model: Optional[str]) -> bool:
    """Whether a card choice may be `model`: the same id, or one of the two names only their family."""
    arg, model = arg.lower().replace("[1m]", ""), (model or "").lower().replace("[1m]", "")
    ours, theirs = _FAMILY.search(arg), _FAMILY.search(model)
    if not ours or not theirs or ours.group(1) != theirs.group(1):
        return False
    return arg == model or not (re.search(r"\d", arg) and re.search(r"\d", model))


def pick(workspace: Path, runtime: Optional[str], current: Optional[str], limited: Optional[str],
         avoid=(), run=subprocess.run) -> Optional[dict]:
    """The first model that is not in use, not the limited one and not in `avoid`: the model card's choices, those
    whose family the runtime's own menu listed once that was read, then the menu's other rows."""
    import runtime_models
    rows = [r for r in card_choices(run) if not _is(r["arg"], current) and not _is(r["arg"], limited)]
    listed = runtime_models.entries(Path(workspace), runtime)
    if listed:
        families = {m.group(1).lower() for e in listed if (m := _FAMILY.search(e.get("arg") or ""))}
        rows = [r for r in rows if _FAMILY.search(r["arg"]).group(1).lower() in families]
    rows += runtime_models.offer(Path(workspace), runtime, current, limited)
    # Never one that can cost extra: no 1M context, and the rows a menu marks as billed apart are never in its list.
    return next((r for r in rows if r["arg"] not in avoid and not r["arg"].endswith("[1m]")), None)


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
    found = [m.group(1) or m.group(2) for ln in turn for m in _CAP.finditer(ln)]
    return found[0] if found else None


def model_only(workspace: Path, runtime: Optional[str], prompt: Optional[str], current: Optional[str],
               pane: Optional[str] = None) -> Optional[str]:
    """The model a limit names (its screen, else a refusal in the turn the live limit menu opened under) when
    the runtime lists it, it is the model in use or that is unknown, and another offered model can go on: no
    account switch for it. Else None."""
    import runtime_models
    try:
        limited = capped(prompt) or _menu_refusal(prompt, pane)
        if not limited or not runtime_models.lists(Path(workspace), runtime, limited):
            return None
        if current and current != "default" and limited.lower() not in current.lower():
            return None
        return limited if pick(workspace, runtime, current, limited) else None
    except Exception:  # noqa: BLE001 - an unread offer leaves the account switch as before
        return None


def model_only_note(limited: str) -> str:
    """What leads the limit card when the account was left alone for a model's own limit."""
    return f"Only {limited} is at its limit, so I did not switch accounts; another model can go on now."


def _live_env() -> dict:
    """This process's environment without the skill's own settings: the launcher copied those in when the session
    started, so they would hide what the owner set in the host's .env, or a newer manifest, since."""
    return {k: v for k, v in os.environ.items() if not k.startswith("MODEL_SWITCH_")}


def setting_on(run=subprocess.run) -> bool:
    """The owner's setting now, as the skill reads it (host .env, then manifest); anything unread is off."""
    try:
        out = run(["bash", str(REPO / "scripts" / "switch-model.sh"), "--auto-on-limit-setting"],
                  capture_output=True, text=True, timeout=SETTING_TIMEOUT_S, env=_live_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and (out.stdout or "").strip() == "on"


def turned_off(run=subprocess.run) -> bool:
    """Whether the owner said off himself (host .env), not merely left it unset: then no model is switched for a
    limit at all, Claude Code's own Fable offers included."""
    try:
        out = run(["bash", str(REPO / "scripts" / "switch-model.sh"), "--auto-on-limit-owner"], capture_output=True, text=True,
                  timeout=SETTING_TIMEOUT_S, env=_live_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and (out.stdout or "").strip() == "off"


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
    had = spent(workspace, session, now)
    if had and had.get("result") != UNAVAILABLE:
        memo["settled"] = True
        return SPENT
    avoid = list((had or {}).get("unavailable") or [])
    if "choice" in memo:
        limited, choice = memo["limited"], memo["choice"]   # decided on the limit screen, before its Escape
    else:
        limited = capped(prompt)
        # A limited model nothing names is never guessed: no switch, the card.
        choice = pick(workspace, runtime, current, limited, avoid, run) if (limited or current) else None
        if choice is None:
            memo["settled"] = True
            if limited or current:
                memo["note"] = " ".join(filter(None, (memo.get("note"), NOTHING_LEFT)))
            return NONE
        memo["limited"], memo["choice"] = limited, choice
    if memo.setdefault("current", current) != current:
        if current is None:
            return None             # not readable just now, which is nobody's pick: look again on the next tick
        if memo["current"] is not None or (limited and not _is(current, limited)):
            memo.update(settled=True, note=PICKED)      # the person picked a model meanwhile: theirs stands
            return NONE
        memo["current"] = current
    if menu:
        if memo.get("escaped"):
            return None         # the menu outlived its Escape: the card, once the caller's episode settles
        memo["escaped"] = True
        send_key("Escape")
        return ESCAPED
    if now < memo.get("again", 0):
        return None
    memo["settled"] = True
    if not setting_on(run):         # asked again before every try: turned off since, nothing is switched
        memo.pop("note", None)
        return OFF
    arg, name = choice["arg"], choice.get("label") or choice["arg"]
    row = {"at": now, "from": limited or current, "to": arg, "seat": seat or "", "result": "started",
           "unavailable": avoid}
    try:
        _write(workspace, session, row, now)
    except OSError:
        return FAILED           # unrecorded, a switch could repeat: none is made
    argv = ["bash", str(REPO / "scripts" / "switch-model.sh"), arg, "--confirm", "--socket", socket,
            "--session", session, "--tell-unsent"] + (["--target", "worker", "--shared-folder"] if seat else [])
    try:
        rc = run(argv, capture_output=True, text=True, timeout=SWITCH_TIMEOUT_S, env=env,
                 stdin=subprocess.DEVNULL).returncode
    except (OSError, subprocess.SubprocessError):
        rc = None
    did = SWITCHED if rc == 0 else FAILED
    row["result"] = "switched" if rc == 0 else f"failed:{rc}"
    if rc == UNAVAILABLE_RC:            # the next one is chosen on the next tick, until none is left
        row.update(result=UNAVAILABLE, unavailable=avoid + [arg])
        memo.pop("choice")
        memo.update(settled=False, note=" ".join(filter(None, (memo.get("note"), f"I tried to switch to {name} by "
                                                                "myself, but this account cannot use it."))))
        did = UNAVAILABLE
    elif rc in OURS_RC:                 # nothing reached the model: the window is not spent for it
        row, tries = had, memo.get("tries", 0) + 1
        memo.update(settled=tries >= TRIES, tries=tries, again=now + RETRY_S,
                    note=f"I could not switch to {name} by myself yet: {OURS_RC[rc]}.")
        did = HELD
    try:
        _write(workspace, session, row, now)
    except OSError:
        pass
    if rc != 0:
        return did
    memo.pop("note", None)
    tell_owner(workspace, owner_line(seat, limited, name), now)
    return SWITCHED


def status(workspace: Path, run=subprocess.run, now: Optional[float] = None) -> str:
    """What a usage limit would do now, per session, read from the same places `step` reads. Changes nothing."""
    import core_monitor_reload
    import recovery_actions
    import runtime_models
    now = time.time() if now is None else now
    on = setting_on(run)
    listed = len(runtime_models.entries(workspace, "claude"))
    said = [f"automatic switch: {'on' if on else 'OFF'}",
            f"models to pick from: {len(card_choices(run))} on the model card, {listed} read from Claude Code's menu",
            f"after Fable's own refusal: {after_fable(run)}"]
    code = max((p.stat().st_mtime for p in core_monitor_reload.monitor_files()), default=0.0)
    for out in sorted(Path(workspace).glob("state/core-supervisor*.json")):
        session = out.name[len("core-supervisor."):-len(".json")] or "sutando-core"
        seat = None if session == "sutando-core" else session
        started = monitor_started(session, run)
        if started is None:
            continue
        current = recovery_actions.session_model(workspace, seat)
        had = spent(workspace, session, now)
        choice = pick(workspace, "claude", current, None, (had or {}).get("unavailable") or (), run) if current else None
        does = ("nothing, its model is not known" if not current else "nothing, no other model" if not choice
                else f"nothing until {time.strftime('%H:%M', time.localtime(had['at'] + WINDOW_S))}, it had its one switch"
                if had and had.get("result") != UNAVAILABLE else f"switch to {choice['arg']}")
        said.append(f"{session} (on {current or 'unknown'}): {does}"
                    + ("" if started >= code else "; ITS MONITOR IS OLDER THAN THE CODE, restart it"))
    if len(said) == 3:
        said.append("NO MONITOR RUNS")
    return "\n".join(said)


def monitor_started(session: str, run=subprocess.run) -> Optional[float]:
    """When the running monitor of `session` started, or None when none runs."""
    try:
        out = run(["ps", "-axww", "-o", "lstart=,command="], capture_output=True, text=True, timeout=SETTING_TIMEOUT_S,
                  env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return None
    at = []
    for ln in out.splitlines():
        words = ln.split()
        if any(w.endswith("/core-input-watch.py") for w in words[5:8]) \
                and re.search(rf"--session[= ]{re.escape(session)}(\s|$)", ln):
            at.append(time.mktime(time.strptime(" ".join(words[:5]), "%a %b %d %H:%M:%S %Y")))
    return max(at, default=None)


if __name__ == "__main__":
    if sys.argv[1:] != ["status"]:
        sys.exit("usage: limit_auto_switch.py status")
    from workspace_default import resolve_workspace
    print(status(resolve_workspace(migrate=False)))
