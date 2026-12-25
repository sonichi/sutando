#!/usr/bin/env python3
"""On a usage limit, switch the session to the next model that has quota, once, when the owner has
turned that on (the model-switch skill's MODEL_SWITCH_AUTO_ON_LIMIT, read by scripts/switch-model.sh).

The session's monitor (core-input-watch.py) calls `step` each tick its pane stands at a usage limit:

- The setting is asked when a limit episode starts and before each switch (`switch-model.sh
  --auto-on-limit-setting`); off, nothing is done and the limit card follows as before.
- At most one automatic switch per session per limit window (WINDOW_S, the provider's usage window),
  kept in `<workspace>/state/limit-auto-switch.json` before the switch starts, so a crash, a restart of
  the monitor or a fallback model that is limited too never switches again: the normal card follows.
- Never a model that can cost extra. Claude Code's own `/model` menu says which are free, so it is read at the limit:
  `/model` is typed once into an empty input box, its rows are read (runtime_models.free_models) and it is closed with
  Escape. Only a row that names an exact version, all of it in words known to be free, can be chosen (`choose`), in
  the order of the model card's choices (`switch-model.sh --choices`), never the model in use or the limited one. A menu
  that cannot be read, or one with no such row, changes nothing: the owner is told that the session waits.
- A model Claude Code says this account cannot use is left out for the window and the next one is tried; a step refused
  before anything was typed is tried again up to TRIES times and never spends the window. The limit card says either
  (`memo["note"]`). Before the menu is opened and before the switch the setting is asked again and the session's model
  compared: turned off, or another model picked by the person, ends it.
- Claude Code's own Fable refusal ("switch models with /model", `own`) goes the same way unless the owner said off.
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
import unicodedata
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
READ_S = 15.0        # how long the menu may take to come up
PICKED = "You picked another model meanwhile, so I left it at that."
NOTHING_LEFT = "Claude Code's model menu lists no other model that costs nothing extra, so I changed nothing."
UNREAD = "I could not read Claude Code's model menu clearly, so I changed nothing."
#: How many lines above a limit menu may hold the refusal it opened under.
PANE_TAIL = 30
_CAP = re.compile(r"\b(?:reached your ([A-Za-z][\w.-]{0,24})|hit your (Fable|Opus|Sonnet|Haiku)(?: [\d.]+)?) limit\b", re.I)
#: A turn the owner or core typed; the limit menu's own command is not one.
_TURN = re.compile(r"^\s*[❯>]\s+(?!\d+\.|/rate-limit-options\b)\S")

#: What `step` did this tick.
OFF, SPENT, NONE, ESCAPED, SWITCHED, FAILED = "off", "spent", "none", "escaped", "switched", "failed"
UNAVAILABLE, HELD, ASKED, READ = "unavailable", "held", "asked", "read"
#: What the ledger may say while this session may still have its one switch.
OPEN = (UNAVAILABLE,)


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


def card_order(run=subprocess.run) -> list:
    """The ids of the model card's choices (MODEL_SWITCH_CHOICES, through the skill's script), in their order."""
    from claude_model_switch import MODEL_RE
    try:
        out = run(["bash", str(REPO / "scripts" / "switch-model.sh"), "--choices"], capture_output=True, text=True,
                  timeout=SETTING_TIMEOUT_S, env=_live_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []
    ids = [entry.partition("=")[0].strip() for entry in (out.stdout or "").strip().split(";")] if out.returncode == 0 else []
    return [i.replace("[1m]", "") for i in ids if i != "default" and MODEL_RE.match(i)]


def _family(text: Optional[str]) -> str:
    m = _FAMILY.search(text or "")
    return m.group(1).lower() if m else ""


def _is(model: str, other: Optional[str]) -> bool:
    """Whether two names may mean one model: the same id, or one family where either names no version."""
    model, other = model.lower().replace("[1m]", ""), (other or "").lower().replace("[1m]", "")
    if not _family(model) or _family(model) != _family(other):
        return False
    return model == other or not (re.search(r"\d", model) and re.search(r"\d", other))


def choose(rows, current: Optional[str], limited: Optional[str], avoid=(), order=()) -> Optional[dict]:
    """The one check for a model picked without the person: a row of Claude Code's own menu that names an exact version
    and is known to be free (never one marked unclear, never a 1M context), neither in use nor limited, by
    the model card's order: its exact id first, then another version of that family, families it lacks last."""
    import runtime_models

    def rank(row):
        at = [2 * n if i == row["arg"] else 2 * n + 1 for n, i in enumerate(order) if _family(i) == _family(row["arg"])]
        return min(at, default=2 * len(order))
    free = [r for r in rows if r.get("model") and re.fullmatch(r"claude-[a-z]+(-\d+)+", r.get("arg") or "") and not r.get("unclear")
            and r["arg"] not in avoid and not runtime_models._same(r, current) and not runtime_models._same(r, limited)]
    return min(free, key=rank, default=None)


def pick(workspace: Path, runtime: Optional[str], current: Optional[str], limited: Optional[str],
         avoid=(), run=subprocess.run) -> Optional[dict]:
    """What `choose` takes from the menu as it was last read; None when it never was."""
    import runtime_models
    rows = runtime_models.entries(Path(workspace), runtime)
    return choose(rows, current, limited, avoid, card_order(run)) if rows else None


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


def _may(memo: Dict, run) -> bool:
    """Whether the owner allows it right now: his setting, or for Claude Code's own offer (`own`) no word of off."""
    return not turned_off(run) if memo.get("own") else setting_on(run)


def _keep(workspace: Path, session: str, row: Optional[dict], now: float) -> bool:
    try:
        _write(workspace, session, row, now)
        return True
    except OSError:
        return False


def _give_up(memo: Dict, workspace: Path, session: str, seat: Optional[str], note: str, now: float) -> str:
    """Settled with nothing changed. Once the menu was opened the refusal is off the screen and no card follows it, so
    the owner is told here."""
    memo.update(settled=True, note=" ".join(filter(None, (memo.get("note"), note))))
    if memo.get("asked_at"):
        who, what = (f"{seat} hit", "its") if seat else ("I hit", "my")
        limit = f"{what} {memo['limited']} limit" if memo.get("limited") else "a usage limit"
        tell_owner(workspace, f"{who} {limit}. {memo['note']} The session waits for you.", now)
    return NONE


def left_unfinished(workspace: Path, session: str, seat: Optional[str], now: Optional[float] = None) -> bool:
    """A monitor just started: when the one before it was stopped after opening the model menu and before switching,
    the refusal is off the screen and nobody would say so. The owner is told once; True when he was."""
    now = time.time() if now is None else now
    row = spent(workspace, session, now)
    if not row or row.get("result") != ASKED or not _keep(workspace, session, {**row, "result": "interrupted"}, now):
        return False
    who = f"{seat} hit a usage limit" if seat else "I hit a usage limit"
    return tell_owner(workspace, f"{who}. The automatic switch was interrupted before it changed anything. "
                                 "The session waits for you.", now)


def _held(memo: Dict, workspace: Path, session: str, had: Optional[dict], what: str, rc: int, now: float) -> str:
    """Nothing was typed: tried again later, and the window is not spent for it."""
    tries = memo.get("tries", 0) + 1
    memo.update(settled=tries >= TRIES, tries=tries, again=now + RETRY_S, note=f"I could not {what} by myself yet: {OURS_RC[rc]}.")
    _keep(workspace, session, had, now)
    return HELD


#: tmux-send-line.sh's exits for a line it did not type, as OURS_RC words them.
_UNSENT = {3: 3, 4: 3, 5: 5, 6: 5, 7: 17}


def quoted(text: str, most: int = 120) -> str:
    """Words off a screen, safe to put in a message to the owner: one line, shortened, no control characters, and nothing
    in it left to act as a result marker ([...]), a mention (@, #, !), a link or formatting."""
    text = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in text)
    text = text.translate(str.maketrans({"[": "(", "]": ")", "<": "(", ">": ")", "@": " at ", **dict.fromkeys("#!`*_~|\\", " ")}))
    text = re.sub(r"\$(?!\d)", " ", text)       # kept only as the sign of a price
    text = re.sub(r"(?i)(?<=[a-z0-9])\.(?=[a-z])|(?<=[a-z])\.(?=[a-z0-9])", " . ", text).replace("://", " : ")
    text = " ".join(text.split())
    return text if len(text) <= most else text[:most - 1].rstrip() + "…"


def _read_menu(memo: Dict, workspace: Path, socket: str, session: str, seat: Optional[str], pane: Optional[str],
               send_key: Callable[[str], bool], had: Optional[dict], now: float, env, run) -> Optional[str]:
    """One tick of reading `/model`: open it, read its rows, close it."""
    import runtime_models
    if memo.get("asked_at") is None:
        if not _may(memo, run):
            memo["settled"] = True
            return OFF
        if not _keep(workspace, session, {"at": now, "from": memo.get("limited") or memo.get("current"), "seat": seat or "",
                                          "result": ASKED, "unavailable": list((had or {}).get("unavailable") or [])}, now):
            memo["settled"] = True
            return FAILED       # unrecorded, it could repeat
        try:
            rc = run(["bash", str(REPO / "scripts" / "tmux-send-line.sh"), session, "/model", "--socket", socket,
                      "--refuse-if-pending"], capture_output=True, text=True, timeout=60, env=env, stdin=subprocess.DEVNULL).returncode
        except (OSError, subprocess.SubprocessError):
            rc = None
        if rc in _UNSENT:
            return _held(memo, workspace, session, had, "look which models are free", _UNSENT[rc], now)
        memo.update(asked_at=now, mine=True)
        memo.pop("note", None)
        return ASKED if rc == 0 else _give_up(memo, workspace, session, seat, UNREAD, now)
    rows = runtime_models.free_models(pane)
    if rows is not None:
        memo.update(rows=rows, escaped=True)
        send_key("Escape")
        return READ
    if now - memo["asked_at"] < READ_S:
        return None
    if runtime_models._PICKER_HEAD["claude"].search(pane or ""):
        send_key("Escape")      # the menu this opened, in a shape that is not understood
    unknown = quoted(runtime_models.unknown_in_menu(pane))
    _give_up(memo, workspace, session, seat, UNREAD + (f' It has words I do not know: "{unknown}".' if unknown else ""), now)
    return READ


def step(memo: Dict, workspace: Path, socket: str, session: str, runtime: Optional[str], prompt: Optional[str],
         *, seat: Optional[str], current: Optional[str], menu: bool, send_key: Callable[[str], bool], pane: Optional[str] = None,
         ready: bool = True, own: bool = False, env: Optional[dict] = None, now: Optional[float] = None,
         run=subprocess.run) -> Optional[str]:
    """One tick of a limit episode. `memo` lives for the episode (the caller drops it once the pane leaves the limit);
    `ready` is whether the session stands at the limit or idle at its box. Returns what was done this tick, or None."""
    now = time.time() if now is None else now
    if memo.get("settled") or runtime not in (None, "claude"):
        return None
    if "on" not in memo:
        memo["own"] = own
        memo["on"] = _may(memo, run)
    if not memo["on"]:
        memo["settled"] = True
        return OFF
    had = memo.get("had") if memo.get("mine") else spent(workspace, session, now)
    if had and had.get("result") not in OPEN:
        memo["settled"] = True
        return SPENT
    memo["had"] = had
    if "limited" not in memo:
        memo["limited"] = capped(prompt)
        if not (memo["limited"] or current):    # a limited model nothing names is never guessed
            memo["settled"] = True
            return NONE
    limited = memo["limited"]
    if memo.setdefault("current", current) != current:
        if current is None:
            return None             # not readable just now, which is nobody's pick: look again on the next tick
        if memo["current"] is not None or (limited and not _is(current, limited)):
            memo.update(settled=True, note=PICKED)      # the person picked a model meanwhile: theirs stands
            _keep(workspace, session, had, now)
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
    if "rows" not in memo:
        if memo.get("asked_at") is None and not ready:
            return None
        return _read_menu(memo, workspace, socket, session, seat, pane, send_key, had, now, env, run)
    if not ready:
        import runtime_models
        if runtime_models.parse_picker(pane, "claude") and memo.setdefault("closing", 0) < TRIES:
            memo["closing"] += 1        # its Escape did not land
            send_key("Escape")
            return READ
        return None
    avoid = list(memo.get("unavailable") or (had or {}).get("unavailable") or [])
    choice = choose(memo["rows"], current, limited, avoid, card_order(run))
    if choice is None:
        return _give_up(memo, workspace, session, seat, NOTHING_LEFT, now)
    if not _may(memo, run):         # asked again before every try: turned off since, nothing is switched
        memo["settled"] = True
        memo.pop("note", None)
        _keep(workspace, session, had, now)
        return OFF
    arg, name = choice["arg"], choice.get("label") or choice["arg"]
    row = {"at": now, "from": limited or current, "to": arg, "seat": seat or "", "result": "started", "unavailable": avoid}
    memo["settled"] = True
    if not _keep(workspace, session, row, now):
        return FAILED           # unrecorded, a switch could repeat: none is made
    argv = ["bash", str(REPO / "scripts" / "switch-model.sh"), arg, "--confirm", "--socket", socket,
            "--session", session, "--tell-unsent"] + (["--target", "worker", "--shared-folder"] if seat else [])
    try:
        rc = run(argv, capture_output=True, text=True, timeout=SWITCH_TIMEOUT_S, env=env,
                 stdin=subprocess.DEVNULL).returncode
    except (OSError, subprocess.SubprocessError):
        rc = None
    if rc in OURS_RC:
        return _held(memo, workspace, session, had, f"switch to {name}", rc, now)
    if rc == UNAVAILABLE_RC:            # the next one is chosen on the next tick, until none is left
        memo.update(settled=False, unavailable=avoid + [arg], note=" ".join(filter(None, (
            memo.get("note"), f"I tried to switch to {name} by myself, but this account cannot use it."))))
        _keep(workspace, session, {**row, "result": UNAVAILABLE, "unavailable": avoid + [arg]}, now)
        return UNAVAILABLE
    _keep(workspace, session, {**row, "result": "switched" if rc == 0 else f"failed:{rc}"}, now)
    if rc != 0:
        _give_up(memo, workspace, session, seat, f"I tried to switch to {name}, but Claude Code did not confirm it.", now)
        return FAILED
    memo.pop("note", None)
    tell_owner(workspace, owner_line(seat, limited, name), now)
    return SWITCHED


def status(workspace: Path, run=subprocess.run, now: Optional[float] = None) -> str:
    """What a usage limit would do now, per session, read from the same places `step` reads. Changes nothing."""
    import core_monitor_reload
    import recovery_actions
    import runtime_models
    now = time.time() if now is None else now
    on, order = setting_on(run), card_order(run)
    seen = runtime_models.read(workspace, "claude")
    said = [f"automatic switch: {'on' if on else 'OFF'}",
            f"at a limit: opens /model, reads which models are free, and takes the first of {', '.join(order) or 'its rows'}",
            "menu last read: " + (time.strftime("%Y-%m-%d %H:%M", time.localtime(seen["at"])) if seen else "never on this computer")]
    code = max((p.stat().st_mtime for p in core_monitor_reload.monitor_files()), default=0.0)
    for out in sorted(Path(workspace).glob("state/core-supervisor*.json")):
        session = out.name[len("core-supervisor."):-len(".json")] or "sutando-core"
        seat = None if session == "sutando-core" else session
        started = monitor_started(session, run)
        if started is None:
            continue
        current = recovery_actions.session_model(workspace, seat)
        had = spent(workspace, session, now)
        choice = pick(workspace, "claude", current, None, (had or {}).get("unavailable") or (), run) if current and seen else None
        does = ("nothing, its model is not known" if not current else f"nothing until {time.strftime('%H:%M', time.localtime(had['at'] + WINDOW_S))}, it had its one switch"
                if had and had.get("result") not in OPEN else "reads the menu, then switches"
                + (f" (by the menu last read: {choice['arg']})" if choice else ""))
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
