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

A limit that names no model is the account's, on every model: nothing is switched, typed or told here (`named_model`).
Which switch a limit gets is decided here (`model_only`): a limit that names a model while the runtime
offers another is that model's, so the shared sign-in's account is not switched for it, setting on or
off; the account switch is for a limit naming no model, or one no other model can go on from.

    python3 src/limit_auto_switch.py status    # reads only: the setting, the list, and what each session would get now
    python3 src/limit_auto_switch.py read-menu --session S --workspace W [--socket K]
        # opens /model in that idle session, prints what it reads and what counts as free, chooses nothing and closes it
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Callable, Dict, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import model_menu, self_opened_gate, tmux_pane_keys  # noqa: E401, E402

REPO = Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root
LEDGER = "limit-auto-switch.json"
WINDOW_S = 5 * 3600.0
SWITCH_TIMEOUT_S = 240
SETTING_TIMEOUT_S = 20
#: switch-model.sh's exits: 16 the CLI says the model cannot be used; the others prove nothing was typed
#: (17 is --tell-unsent's), so only they may be tried again.
ACCOUNT_RC = 18             # switch-model.sh: the account changed before the key that makes the switch, and none went
UNAVAILABLE_RC, OURS_RC = 16, {ACCOUNT_RC: "the account it is signed in to could not be confirmed", 3: "its session was not found", 5: "its input box held unsent text",
                               14: "its session could not be told", 17: "its screen could not be read", 19: "a question is open on its screen"}
TRIES, RETRY_S = 5, 30.0
READ_S = 15.0        # how long the menu may take to come up
FRESH_S, READS = 15.0, 8     # how long the look at the chosen row holds before the menu is read again, and how often that
PRESS_LOOKS = 5      # how often a half-drawn menu is looked at again before no key goes out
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
WAITS = "waits"      # the account has just changed: nothing is done or asked for a moment
MOVED = "moved"      # the account changed in the middle of it: left as it was, and the session is owed one continue
#: What the ledger may say while this session may still have its one switch.
OPEN = (UNAVAILABLE, HELD)
#: What the ledger says while a switch is under way, until the owner heard how it ended (`told`).
STARTED = "started"
UNDER_WAY = (ASKED, STARTED, UNAVAILABLE, HELD)
#: Something typed into the session, as its transcript shows it; a menu's focused row is not.
_TYPED = re.compile(r"^\s*[❯>]\s+(?!\d+\.\s)(\S.*?)\s*$")
_SET = re.compile(r"^\s*⎿\s+Set model to\b")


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
    the model card's order: its exact id first, then the newest version of that family, families it lacks last."""
    import runtime_models

    def rank(row):
        at = [2 * n if i == row["arg"] else 2 * n + 1 for n, i in enumerate(order) if _family(i) == _family(row["arg"])]
        return min(at, default=2 * len(order)), [-int(v) for v in re.findall(r"\d+", row["arg"])]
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


def named_model(workspace: Path, runtime: Optional[str], prompt: Optional[str], pane: Optional[str] = None) -> tuple:
    """(the model a limit names or None, whether it is one model's limit). Any other words, unknown ones too, are
    taken for a limit on every model."""
    import core_limit_hold
    import runtime_models
    said = capped(prompt) or _menu_refusal(prompt, pane)
    if said and (_FAMILY.search(said) or runtime_models.lists(Path(workspace), runtime, said)):
        return said, True
    limit = core_limit_hold.classify_text(prompt or "", time.time())
    return None, bool(limit and limit.all_models is False)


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


def owner_line(label: Optional[str], limited: Optional[str], name: str, moved: bool = False) -> str:
    """`moved`: the account was changed while the switch was made, so nothing is said about the one in use now."""
    if moved:
        its = "its" if label else "my"
        return (f"{label or 'I'} hit {f'{its} {limited} limit' if limited else 'a usage limit'}, and {its} model was switched to {name} for the previous account's limit; "
                f"the account was changed meanwhile. To switch back, {'use Change on its Model row, or ' if label else ''}send /model "
                f"{'in your DM' if label else 'here'} and pick the model again.")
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


def _give_up(memo: Dict, workspace: Path, session: str, seat: Optional[str], note: str, now: float, again: bool = False) -> str:
    """Nothing was changed: with `again` the menu is read once more later, up to TRIES for one limit, else it is settled.
    Once the menu was opened the refusal is off the screen and no card follows it, so the owner is told here, once per
    limit, unless the account changed meanwhile."""
    change = account_change(workspace, session, seat, now) if memo.get("mine") else {}
    if change.get("waits"):
        return _stand_back(memo, workspace, session, None, None, change, now) or NONE
    tries = memo.get("tries", 0) + 1 if again else TRIES
    settled = tries >= TRIES
    memo.update(settled=settled, tries=tries, note=" ".join(filter(None, (memo.get("note"), note))))
    row = spent(workspace, session, now)
    if row and row.get("result") == ASKED:      # only a switch that was tried spends the window
        _keep(workspace, session, {**row, "result": HELD, "tries": tries}, now)
    if not settled:
        memo.update(asked_at=0.0, unread=True, again=now + RETRY_S)
        return NONE
    if memo.get("mine") and not (row or {}).get("told"):
        who, what = (f"{seat} hit", "its") if seat else ("I hit", "my")
        limit = f"{what} {memo['limited']} limit" if memo.get("limited") else "a usage limit"
        if tell_owner(workspace, f"{who} {limit}. {memo['note']} The session waits for you.", now):
            _told(workspace, session, now)
    return NONE


def account_change(workspace: Path, session: str, seat: Optional[str], now: float) -> Dict:
    """core_limit_hold.account_change for the session's own sign-in: while it `waits`, no model is switched and nothing is said."""
    import core_limit_hold
    return core_limit_hold.account_change(workspace, session if seat else None, now)


def signed_in(workspace: Path, session: str, seat: Optional[str]) -> str:
    """The fingerprint of the account the session's folder is signed in to now, "none" when unread."""
    import core_limit_hold
    return core_limit_hold.signed_in(workspace, session if seat else None)


def _another(account: str, now_on: str) -> bool:
    """Whether the account really changed: a reading that names none, as while the file is written, proves nothing."""
    return "none" not in (account, now_on) and account != now_on


def _stand_back(memo: Dict, workspace: Path, session: str, pane: Optional[str], press, change: Dict, now: float) -> Optional[str]:
    """The account is changing or has just changed: the limit may be over. What this began is closed and forgotten, the
    owner hears nothing, and the episode starts anew once the limit is known to be the new account's. MOVED when its own
    menu took the refusal off the screen and no continue went out for the change, so that nobody else would send one."""
    import runtime_models
    mine = memo.get("mine")
    if mine:
        if runtime_models.menu_fence(pane) and press("Escape"):
            self_opened_gate.clear(_state_dir(workspace), session)     # one still open is closed when its time is over
        _keep(workspace, session, memo.get("had"), now)
    memo.clear()
    return MOVED if mine and not change.get("continued") else WAITS if change.get("quiet") else None


def _last_turn(pane: Optional[str]) -> tuple:
    """(the line that began the newest turn on the screen, "" when it is out of view, whether that turn was answered
    with no limit standing at its end). A command is no turn."""
    from delivery.pane_gate import limit_standing, signed_in_since
    lines = model_menu.transcript(pane or "")
    at = max((i for i, ln in enumerate(lines) if (m := _TYPED.match(ln)) and m.group(1)[0] != "/"), default=-1)
    turn = "\n".join(lines[at + 1:])
    return lines[at].strip() if at >= 0 else "", bool(turn.strip()) and not limit_standing(turn, "claude") and signed_in_since(turn, "claude")


def _told(workspace: Path, session: str, now: float) -> None:
    """The owner heard how this session's switch ended: a monitor that starts later has nothing to add."""
    row = spent(workspace, session, now)
    if row:
        _keep(workspace, session, {**row, "told": True}, now)


def _last_typed(pane: Optional[str]) -> tuple:
    """(the last thing typed into the session, whether a model was set right below it), off its transcript: what stands
    in the input box is not sent yet, and what stands above that line belongs to something older."""
    lines = model_menu.transcript(pane or "")
    at = max((i for i, ln in enumerate(lines) if _TYPED.match(ln)), default=None)
    if at is None:
        return "", False
    return _TYPED.match(lines[at]).group(1), any(_SET.match(ln) for ln in lines[at + 1:])


def cut_short(workspace: Path, session: str, seat: Optional[str], pane: Optional[str], now: float) -> bool:
    """For a monitor that has just started and finds its session idle: the last one may have stopped in the middle of a
    switch, after the menu took the refusal off the screen, so that no card follows. The owner is told once that the
    session waits, while the last thing typed there is still that monitor's own /model. Nothing is typed or switched."""
    row = spent(workspace, session, now)
    if not row or row.get("told") or row.get("unsent") or row.get("result") not in UNDER_WAY + (SWITCHED,):
        return False
    (typed, was_set), to = _last_typed(pane), str(row.get("to") or "")
    ours = {ASKED: ("/model",), HELD: ("/model", f"/model {to}"), UNAVAILABLE: ("/model", f"/model {to}")}.get(row["result"], (f"/model {to}",))
    if typed not in ours + (("/model",) if row["result"] == STARTED else ()):
        return False            # someone went on there since
    if was_set and (typed == "/model" or row["result"] in (HELD, UNAVAILABLE)):
        return False            # the monitor only reads that menu, and its own switch was refused: the person set a model
    who, what = (f"{seat} hit", "its") if seat else ("I hit", "my")
    # The ledger names the limited model, or the id of the one in use when the limit named none.
    limit = f"{what} {row['from']} limit" if re.fullmatch(r"[A-Z][a-z]+", str(row.get("from") or "")) else "a usage limit"
    did = {ASKED: "so I changed nothing", HELD: "so I changed nothing", UNAVAILABLE: "so I changed nothing",
           STARTED: f"so I cannot tell whether the switch to {to} was made",
           SWITCHED: f"right after the switch to {to}"}[row["result"]]
    if not tell_owner(workspace, f"{who} {limit}. The part of me that watches it was restarted in the middle of that, {did}. "
                                 "The session waits for you.", now):
        return False
    _told(workspace, session, now)
    return True


def _told_before(memo: Dict, had: Optional[dict]) -> bool:
    """Whether the owner already heard that the switch for this same limit did not work."""
    return bool(had and had.get("told") and had.get("result") in OPEN and had.get("from") == (memo.get("limited") or memo.get("current")))


def _held(memo: Dict, workspace: Path, session: str, seat: Optional[str], had: Optional[dict], what: str, why: str, now: float) -> str:
    """Nothing was typed: tried again later, and the window is not spent for it. After the last try the owner is told, once
    per limit, when the menu had taken the refusal off the screen: no card follows then."""
    tries = memo.get("tries", 0) + 1
    memo.update(settled=tries >= TRIES, tries=tries, again=now + RETRY_S, note=f"I could not {what} by myself yet: {why}.")
    if not memo.get("mine"):
        _keep(workspace, session, {"at": now, "seat": seat or "", "unavailable": _avoid(memo, had), **(had or {}), "tries": tries,
                                   "from": memo.get("limited") or memo.get("current"), "result": HELD, "told": _told_before(memo, had),
                                   "unsent": not had or bool(had.get("unsent"))}, now)     # no /model of ours to tell about
        return HELD
    change = account_change(workspace, session, seat, now)
    if change.get("waits"):
        return _stand_back(memo, workspace, session, None, None, change, now) or HELD
    limited, avoid, told = memo.get("limited"), _avoid(memo, had), _told_before(memo, had)
    _keep(workspace, session, {"at": had["at"] if told else now, "from": limited or memo.get("current"), "seat": seat or "", "result": HELD,
                               "to": (spent(workspace, session, now) or {}).get("to") or "", "unavailable": avoid, "told": told, "tries": tries}, now)
    if tries >= TRIES and not told:
        who, its = (f"{seat} hit its", f"{seat}'s") if seat else ("I hit my", "my")
        if tell_owner(workspace, f"{who} {f'{limited} limit' if limited else 'usage limit'}, and the automatic switch to another model did not "
                                 f"work: I tried {tries} times to {what}, but {why}. The session waits for you. In {its} terminal, "
                                 f"{'answer or close that question' if why == QUESTION else 'send or clear any text left in the input box'}, "
                                 "type /model to pick another model, then type continue.", now):
            _told(workspace, session, now)
    return HELD


QUESTION, BUSY = OURS_RC[19], "something else was being typed there"
#: tmux-send-line.sh's exits after which nothing of the line stands there, and why nothing went.
_UNSENT = {3: OURS_RC[3], 4: OURS_RC[3], 5: OURS_RC[5], 6: OURS_RC[5], 7: OURS_RC[17], 10: "its input box did not take the line",
           11: QUESTION, 75: BUSY, 124: BUSY}
MAY_STAND = " /model may still stand in its input box: clear it before you type there."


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
               look, press, had: Optional[dict], now: float, env, run) -> Optional[str]:
    """One tick of reading `/model`: open it; on the next, read it whole and close it (model_menu.read)."""
    import runtime_models
    if not memo.get("asked_at"):
        if not _may(memo, run):
            memo["settled"] = True
            memo.pop("note", None)
            return OFF
        if not _keep(workspace, session, {"at": now, "from": memo.get("limited") or memo.get("current"), "seat": seat or "",
                                          "result": ASKED, "unavailable": _avoid(memo, had), "told": _told_before(memo, had), "tries": memo["tries"]}, now):
            memo["settled"] = True
            return FAILED       # unrecorded, it could repeat
        memo["before"] = look()
        memo.setdefault("turn", _last_turn(memo["before"]))
        try:
            _mark_opened(_state_dir(workspace), session)
        except OSError:
            pass        # unmarked, the monitor may ask about it: no reason to leave the session waiting
        try:
            rc = run(["bash", str(REPO / "scripts" / "tmux-send-line.sh"), session, "/model", "--socket", socket,
                      "--refuse-if-pending"], capture_output=True, text=True, timeout=60, env=env, stdin=subprocess.DEVNULL).returncode
        except OSError:
            rc = None
        except subprocess.SubprocessError:      # it did not finish, so nobody knows
            rc = 125
        if rc not in (0, 125):      # after 125 its menu may still come up, and it is ours
            self_opened_gate.clear(_state_dir(workspace), session)
        if rc in _UNSENT:
            return _held(memo, workspace, session, seat, had, "look which models are free", _UNSENT[rc], now)
        memo.update(asked_at=now, mine=True, reads=memo.get("reads", 0) + 1)
        if not memo.get("unavailable"):
            memo.pop("note", None)
        return ASKED if rc == 0 else _give_up(memo, workspace, session, seat, UNREAD + MAY_STAND * (rc in (9, 125)), now)
    if not runtime_models.menu_open(pane):
        if now - memo["asked_at"] < READ_S:
            return None
        if runtime_models.menu_fence(pane):
            press("Escape")     # the menu this opened, in a shape that is not understood
        self_opened_gate.clear(_state_dir(workspace), session)
        return MOVED if _give_up(memo, workspace, session, seat, UNREAD, now, again=True) == MOVED else READ
    began = time.monotonic()

    def pick_row(rows):
        memo["choice"] = choose(runtime_models.entries_of(rows), memo.get("current"), memo["limited"], _avoid(memo, had), card_order(run))
        return next((n for n, text in sorted(rows.items()) if memo["choice"] in runtime_models.entries_of({n: text})), None)
    try:
        got = model_menu.read(look, press, memo.get("before"), pick=pick_row)
    finally:
        self_opened_gate.clear(_state_dir(workspace), session)
    if got["said"].startswith("Set model to"):
        memo.update(settled=True, note=PICKED)      # by the person, while the menu was open: theirs stands
        _keep(workspace, session, had, now)
        return NONE
    if got["rows"] is None:
        unknown = quoted(got["why"])
        said = _give_up(memo, workspace, session, seat, UNREAD + (f' It has words I do not know: "{unknown}".' if unknown else ""), now,
                        again=got["closed"] is not False)       # a menu that stays open is never idle again: said now
        return MOVED if said == MOVED else READ
    memo.update(rows=runtime_models.entries_of(got["rows"]), read_at=now + time.monotonic() - began)
    runtime_models.record(workspace, "claude", memo["rows"], now, seat=session if seat else None)
    return READ


def _look_again(memo: Dict) -> None:
    """The menu is opened and read once more before anything is switched. Not None: the episode goes on."""
    memo.pop("rows")
    memo["asked_at"] = 0.0


def _avoid(memo: Dict, had: Optional[dict]) -> list:
    return list(memo.get("unavailable") or (had or {}).get("unavailable") or [])


def _state_dir(workspace: Path) -> str:
    return str(_ledger_path(workspace).parent)


def _mark_opened(state_dir: str, session: str) -> None:
    """Said before `/model` is typed: the menu is ours and being read, so the monitor asks nobody about it; one left open
    all the same is closed once that time is over."""
    self_opened_gate.record(state_dir, session, "limit-auto-switch", 5.0, model_menu.OPEN_S, attended_s=model_menu.OPEN_S)


def _screen(socket: str, session: str, run=subprocess.run) -> str:
    out = run(["tmux", "-S", socket, "capture-pane", "-p", "-t", f"={session}:"], capture_output=True, text=True, timeout=10)
    return out.stdout if out.returncode == 0 else ""


def press_in_menu(socket: str, session: str, key: str, run=subprocess.run, sleep=time.sleep) -> bool:
    """Down or Escape to the model menu through the one key sender. The menu must stand open on the screen, and tmux checks
    in the step that sends that its title and its foot line are still on their rows (runtime_models.menu_fence). A look at
    a half-drawn menu is looked at again and a busy sender asked again, a few times; without that proof no key goes out.
    True once it went."""
    import runtime_models
    if key not in ("Down", "Escape"):
        raise ValueError(f"no key for reading a menu: {key}")
    try:
        for _ in range(PRESS_LOOKS):
            fence = runtime_models.menu_fence(_screen(socket, session, run))
            rc = run(tmux_pane_keys.fence_keys_argv(socket, f"={session}:", fence, key), capture_output=True, text=True,
                     timeout=tmux_pane_keys.TIMEOUT_S, stdin=subprocess.DEVNULL).returncode if fence else tmux_pane_keys.WITHHELD
            if rc not in (tmux_pane_keys.WITHHELD, tmux_pane_keys.BUSY):      # neither sent anything
                return rc == 0
            sleep(model_menu.LOOK_S)
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def step(memo: Dict, workspace: Path, socket: str, session: str, runtime: Optional[str], prompt: Optional[str],
         *, seat: Optional[str], current: Optional[str], menu: bool, send_key: Callable[[str], bool], pane: Optional[str] = None,
         look: Optional[Callable[[], Optional[str]]] = None, press: Optional[Callable[[str], object]] = None,
         ready: bool = True, own: bool = False, env: Optional[dict] = None, now: Optional[float] = None,
         run=subprocess.run, moving: bool = False) -> Optional[str]:
    """One tick of a limit episode. `memo` lives for the episode (the caller drops it once the pane leaves the limit);
    `ready` is whether the session stands at the limit or idle at its box, `moving` whether the caller is having the
    account switched for this limit. Returns what was done this tick, or None."""
    now = time.time() if now is None else now
    if runtime not in (None, "claude"):
        return None
    press = press or (lambda key: press_in_menu(socket, session, key))
    account = signed_in(workspace, session, seat)       # before the change is read: a later one shows as another account
    change = account_change(workspace, session, seat, now)
    if moving or change.get("waits"):
        return _stand_back(memo, workspace, session, pane, press, change, now)
    if memo.get("settled"):
        return None
    if "on" not in memo:
        memo["own"] = own
        memo["on"] = _may(memo, run)
    if not memo["on"]:
        memo["settled"] = True
        return OFF
    had = memo.get("had") if memo.get("mine") else spent(workspace, session, now)
    if had and had["at"] < change.get("since", 0):
        had = None              # what became of the old account's limit
    if had and had.get("result") not in OPEN:
        memo["settled"] = True
        return SPENT
    memo["had"] = had
    if "limited" not in memo:
        memo["limited"], named = named_model(workspace, runtime, prompt, pane)
        # Another model helps only where the limit is one model's; one nothing names is never guessed.
        if not named or not (memo["limited"] or current):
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
    if "tries" not in memo:
        memo["tries"] = had.get("tries", 0) if had and had.get("from") == (limited or memo["current"]) else 0
        if memo["tries"] >= TRIES:
            memo["settled"] = True
            return SPENT
    if now < memo.get("again", 0):
        return WAITS if memo.get("unread") else None
    if memo.get("mine") and ready and (not memo.get("asked_at") or "rows" in memo):
        turn = _last_turn(pane)
        if turn[1] and turn != memo.get("turn"):
            memo["settled"] = True      # it works again on the model it has: there is no limit to move it for
            memo.pop("note", None)
            _keep(workspace, session, had, now)
            return NONE
    if "rows" not in memo:
        if not memo.get("asked_at") and not ready:
            return None
        return _read_menu(memo, workspace, socket, session, seat, pane, look or (lambda: pane),
                          press, had, now, env, run)
    if not ready:
        return None
    if now - memo["read_at"] > FRESH_S:
        if memo["reads"] >= READS:
            return _give_up(memo, workspace, session, seat, UNREAD, now)
        _look_again(memo)           # what is free may have changed since
        return READ
    avoid, choice = _avoid(memo, had), memo["choice"]
    if choice is None:
        return _give_up(memo, workspace, session, seat, NOTHING_LEFT, now)
    if not _may(memo, run):         # asked again before every try: turned off since, nothing is switched
        memo["settled"] = True
        memo.pop("note", None)
        _keep(workspace, session, had, now)
        return OFF
    arg, name = choice["arg"], choice.get("label") or choice["arg"]
    row = {"at": now, "from": limited or current, "to": arg, "seat": seat or "", "result": STARTED, "unavailable": avoid, "tries": memo["tries"]}
    memo["settled"] = True
    if not _keep(workspace, session, row, now):
        return FAILED           # unrecorded, a switch could repeat: none is made
    argv = ["bash", str(REPO / "scripts" / "switch-model.sh"), arg, "--confirm", "--socket", socket,
            "--session", session, "--tell-unsent", "--expect-account", account] + (["--target", "worker", "--shared-folder"] if seat else [])
    try:
        rc = run(argv, capture_output=True, text=True, timeout=SWITCH_TIMEOUT_S, env=env,
                 stdin=subprocess.DEVNULL).returncode
    except (OSError, subprocess.SubprocessError):
        rc = None
    if rc == ACCOUNT_RC and _another(account, signed_in(workspace, session, seat)):
        _keep(workspace, session, had, now)
        return _stand_back(memo, workspace, session, None, None, account_change(workspace, session, seat, now), now) or NONE
    if rc in OURS_RC:
        return _held(memo, workspace, session, seat, had, f"switch to {name}", OURS_RC[rc], now)
    if rc == UNAVAILABLE_RC:            # the next one is chosen on the next tick, until none is left
        memo.update(settled=False, unavailable=avoid + [arg], note=" ".join(filter(None, (
            memo.get("note"), f"I tried to switch to {name} by myself, but this account cannot use it."))))
        _look_again(memo)           # the next choice gets a look of its own
        _keep(workspace, session, {**row, "result": UNAVAILABLE, "unavailable": avoid + [arg], "told": _told_before(memo, had)}, now)
        return UNAVAILABLE
    _keep(workspace, session, {**row, "result": "switched" if rc == 0 else f"failed:{rc}"}, now)
    if rc != 0:
        said = _give_up(memo, workspace, session, seat, f"I tried to switch to {name}, but Claude Code did not confirm it.", now)
        return MOVED if said == MOVED else FAILED
    memo.pop("note", None)
    tell_owner(workspace, owner_line(seat, limited, name, moved=_another(account, signed_in(workspace, session, seat))), now)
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
        if had and had["at"] < account_change(workspace, session, seat, now).get("since", 0):
            had = None
        choice = pick(workspace, "claude", current, None, (had or {}).get("unavailable") or (), run) if current and seen else None
        does = ("nothing, its model is not known" if not current else f"nothing until {time.strftime('%H:%M', time.localtime(had['at'] + WINDOW_S))}, it had its one switch"
                if had and had.get("result") not in OPEN else "nothing for this limit, the menu or its box could not be used" if had and had.get("tries", 0) >= TRIES else "reads the menu, then switches"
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


def open_and_read(socket: str, session: str, workspace: Path, run=subprocess.run, sleep=time.sleep) -> tuple:
    """(model_menu.read's answer, ""), or (None, why nothing was opened). Nothing is chosen."""
    import runtime_models

    def look() -> str:
        return _screen(socket, session, run)
    state_dir = _state_dir(workspace)
    if not os.path.isdir(state_dir):
        return None, f"no state folder in {workspace}: nothing opened"
    before = look()
    if re.search(r"esc to interrupt", before, re.I):
        return None, "the session is working: nothing opened"
    _mark_opened(state_dir, session)
    try:
        sent = run(["bash", str(REPO / "scripts" / "tmux-send-line.sh"), session, "/model", "--socket", socket,
                    "--refuse-if-pending"], capture_output=True, text=True, timeout=60)
        if sent.returncode:
            return None, f"nothing opened: {(sent.stderr or '').strip()}"
        for _ in range(40):
            if runtime_models.menu_open(look()):
                break
            sleep(0.25)
        return model_menu.read(look, lambda key: press_in_menu(socket, session, key), before, sleep), ""
    finally:
        self_opened_gate.clear(state_dir, session)


def read_menu_by_hand(socket: str, session: str, workspace: Path, run=subprocess.run, sleep=time.sleep) -> int:
    """Open, read, print, close; nothing is chosen. 0 when the menu was read whole and the model was kept."""
    import runtime_models
    got, why = open_and_read(socket, session, workspace, run, sleep)
    if got is None:
        print(why)
        return 2
    for number, text in sorted((got["rows"] or {}).items()):
        kind = "free" if runtime_models._free_row(text) else "paid" if runtime_models._PAID_ROW.fullmatch(text.strip()) \
            else "known, never picked by itself"
        print(f"{number}. {' '.join(text.split())}  [{kind}]")
    print(f"menu closed: {'yes' if got['closed'] else 'NO' if got['closed'] is False else 'not sure'}; Claude Code says: {got['said'] or 'nothing'}")
    if got["rows"] is None:
        print(f"menu not understood, nothing counts as free: {quoted(got['why'])}")
        return 1
    free = [e for e in runtime_models.entries_of(got["rows"]) if not e.get("unclear")]
    first = choose(free, None, None, (), card_order(run))
    print("free: " + (", ".join(e["label"] for e in free) or "none"))
    print("a Fable limit would take: " + ((choose(free, None, "Fable", (), card_order(run)) or {}).get("label") or "nothing")
          + "; an Opus limit: " + ((choose(free, None, "Opus", (), card_order(run)) or {}).get("label") or "nothing"))
    return 0 if first else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="limit_auto_switch.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    menu = sub.add_parser("read-menu")
    menu.add_argument("--session", required=True)
    menu.add_argument("--workspace", required=True, type=Path)
    menu.add_argument("--socket", default="/tmp/sutando-tmux.sock")
    args = ap.parse_args(argv)
    if args.cmd == "read-menu":
        return read_menu_by_hand(args.socket, args.session, args.workspace)
    from workspace_default import resolve_workspace
    print(status(resolve_workspace(migrate=False)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
