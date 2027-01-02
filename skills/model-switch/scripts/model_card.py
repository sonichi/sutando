#!/usr/bin/env python3
"""A card in the owner's DM that switches the core's model by button, and says how the switch ended.

    python3 model_card.py [--workspace WS] post --room ROOM [--reply-to EVENT] [--print]
    python3 model_card.py [--workspace WS] reply --task-file PATH
    python3 model_card.py [--workspace WS] settle --room ROOM --model ALIAS --rc N [--attempt ID]
    python3 model_card.py [--workspace WS] status

`post` sends the menu to the owner's checked DM and records it (src/issued_cards.py), so only a tap on
it acts. Its buttons are the skill manifest's MODEL_SWITCH_CHOICES (`id=Title;…`, what the menu-bar
app offers), in that order and under those titles; a button carries a slug of its id ("sonnet-1m"),
unique on the card, and the exact ids the card was built with are kept beside it
(`<workspace>/state/model-card-choices.json`, by the card's event id). A tap is resolved through that
card's own ids and acts only when the id is still on the list, so an edit to the list between the card
and the tap never switches to another id. An entry whose id is not a model name (one starting with "-",
say) or whose title is too long for a button is left out. The model in use is marked by exact id. No
list is built in: with no readable choices the menu is not posted. `reply` handles that tap
(agent_card.click_verdict decides): it starts `switch-model.sh <id> --confirm` detached, because the
core's CLI takes /model only after the current turn ends. Each tap is one attempt with its own id: the
"switching" card is posted first, then the switch is started, so its outcome can only come after.
The detached line runs the switch through `turn`, one at a time and only for the newest attempt
(an older one started late is skipped, so the core is never left on a model the card does not
show), and always ends in `settle` with the exit code and the attempt's id. `settle`
saves the outcome in `<workspace>/state/model-card-outcome.json`, then posts it in the same DM:
"Switched to X ✓", a pending "Saved, not switched yet" for a Codex seat's pick (exit 12),
or "Couldn't switch to X: <reason>. I'm still using Y.". A post that
fails is tried again a few times; an outcome still untold is posted by the next `post` or `reply`
before its own work. An attempt's posts carry its id as their operation id, an outcome is told once,
and no retry runs the switch again. `reply` records an attempt before its "switching" card, and an
untold outcome with a newer attempt after it is marked `superseded` and never posted: only the newest
attempt's outcome may stand for the card.
The menu, the "switching" answer and the outcome share one card id, so the newest stands for the card.

One card, updated in place (owner 2026-11-23): a tap edits the tapped menu's own event to the
"switching" words (`room.message.edit`), and the outcome edits that same event again, so a tap adds
no message. No Action carries a card in an edit, so the event then shows the words in place of the
card. The edited event is kept with the attempt (`card`); where the edit cannot be made (no card
event known, or the edit is refused) the "switching" answer and the outcome are posted as notice
cards, as before.

The model in use is the one the core's session reports, else its configured one
(src/core_session_model.py); `<workspace>/state/model-switch.json`, the record switch-model.sh
writes, names it only while it agrees. With none of them it is "the default model". Every command
prints one JSON object.
A pool worker has its own card: `post` / `reply` in the owner's checked DM with a worker (or `--worker
ID`) post it in that DM, as the worker's own agent, its buttons carrying target `worker`. The model in
use is the worker's: its last accepted switch when newer than its run's launch, else the model it was
launched on. A tap switches that worker's running session in place through `switch-model.sh
--shared-folder` and keeps its launch pick, so no restart is needed; the core starts on its own pick
(src/core_model_pick.py), so the folder default that switch leaves is not the core's. Its records live under
`<workspace>/state/workers/<id>/`, apart from the core's.
Exit 0 done, 1 a negative answer, 2 refused.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Optional

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
for _p in (str(_REPO / "src"), str(_REPO / "skills" / "worker-pool" / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import agent_card as ac  # noqa: E402
import asked_menu  # noqa: E402
import codex_core_model  # noqa: E402
import core_session_model  # noqa: E402
import issued_cards  # noqa: E402

CARD_ID, KIND, TARGET = "core-model-switch", "model", "core"
WORKER_CARD_ID, WORKER_TARGET = "worker-model-switch", "worker"
# The worker whose own card this run posts or answers; "" for the core's.
WORKER = ""
_WORKER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
# The "switching" answer and the outcome are cards of their own: recorded under the menu's id they
# would retire the menu (one live card per id and room) while its buttons are still on screen.
NOTE_ID = "core-model-switch-status"
HANDLER = "skills/model-switch/scripts/model_card.py reply"
SWITCH = _HERE / "switch-model.sh"
MANIFEST = _HERE.parent / "manifest.json"
CHOICES_KEY = "MODEL_SWITCH_CHOICES"
BEFORE_KEY = "MODEL_SWITCH_CHOICES_BEFORE"
# A Codex core's list: this key when set, else the models Codex itself lists (its models_cache.json).
CODEX_CHOICES_KEY = "MODEL_SWITCH_CODEX_CHOICES"
NO_CHOICES = "I can't read the list of models (skills/model-switch/manifest.json), so I have no menu to show."
DEFAULT_NAME = "the default model"
GONE = "That choice is no longer on my list. Ask me for the model card again."
UNRECORDED = "I couldn't start the switch: I can't write my record of it. Nothing changed."
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,79}")
ISSUED = ("state", "model-card-choices.json")
ISSUED_KEPT = 20
MENU_BUTTONS = ac.LIMITS["buttons"]
ACCEPT_TIMEOUT_S = 180
OUTCOMES = ("state", "model-card-outcome.json")
OUTCOME_TTL_S, OUTCOMES_KEPT = 86400, 20
SETTLE_TRIES, SETTLE_PAUSE_S = 4, 15
UNFINISHED = "the switch did not finish"
# switch-model.sh's exit codes (its SKILL.md), as one short reason the owner reads.
REASONS = {1: "the switch could not be locked or recorded",
           2: "that is not a model I can switch to",
           3: "the core is not running",
           4: "this core's model is set when it starts, not while it runs",
           5: "there was unsent text in the core's input box",
           6: "the core asked to confirm and the switch was not confirmed",
           7: "the command could not be sent to the core",
           8: "the core did not accept the switch in time",
           9: "the core is running, so its settings were left alone",
           10: "the model is set for the next start, but the core did not start",
           11: "it is saved, and the core uses it from its next start",
           19: "a question or a menu is open on the core's screen"}
# A worker's switch (switch-model.sh on its session) in the words its own card uses.
WORKER_REASONS = {**REASONS,
                  3: "this worker is not running",
                  4: "this worker's model is set when it starts, not while it runs",
                  5: "there was unsent text in this worker's input box",
                  6: "this worker asked to confirm and the switch was not confirmed",
                  7: "the command could not be sent to this worker",
                  8: "this worker did not accept the switch in time",
                  14: "this worker's session could not be told apart from another",
                  15: "this worker's session could not be checked, so nothing was sent",
                  19: "a question or a menu is open on this worker's screen"}

# Exit 12: a Codex seat saved the pick; it is not switched until Codex runs a turn on it.
# Exit 13: no core is running; the pick applies at the next core start.
PENDING_RC, NEXT_START_RC = 12, 13
# The detached line: the switch in its turn (`turn` runs it only for the newest attempt), then always
# the outcome card with the exit code.
DETACHED = ('"$5" "$6" --workspace "$7" turn --attempt "$9" -- '
            'bash "$1" "$2" --confirm --accept-timeout "$3" --state-dir "$4"; '
            '"$5" "$6" --workspace "$7" settle --room "$8" --model "$2" --attempt "$9" --rc $?')
# A worker's: its own records (--worker), and its session switched in place, in the core's folder too.
DETACHED_WORKER = ('"$5" "$6" --workspace "$7" --worker "${10}" turn --attempt "$9" -- '
                   'bash "$1" "$2" --confirm --accept-timeout "$3" --state-dir "$4" --session "${11}" '
                   '--target worker --shared-folder; '
                   '"$5" "$6" --workspace "$7" --worker "${10}" settle --room "$8" --model "$2" --attempt "$9" --rc $?')
TURN_LOCK = ("state", "model-card-turn.lock")
SKIPPED_RC = 75      # `turn` did not run the switch: a newer attempt had been accepted
UNKNOWN_RC = 76      # `turn` did not run the switch: the record does not name the attempt
NOT_RECORDED = "the attempt is not in the record, so no card is posted for it"


def _emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, sort_keys=True, ensure_ascii=False))
    return code


def _at(ws: Path, name: tuple) -> Path:
    """A card record's path: the core's under state/, a worker's under state/workers/<id>/."""
    return ws.joinpath(name[0], *(("workers", WORKER) if WORKER else ()), *name[1:])


def worker_session() -> str:
    import worker_identity
    return worker_identity.tmux_session_name(WORKER)


def worker_of_room(ws: Path, room: str) -> str:
    """The pool worker whose checked owner DM `room` is; "" for none (the core's card)."""
    try:
        import connections
        found = {str(r["worker"]) for r in connections.read_rows(ws)
                 if r.get("worker") and room and connections.owner_dm(r, ws) == room}
    except Exception:  # noqa: BLE001 - unread: the core's card, whose own DM check refuses another room
        return ""
    return found.pop() if len(found) == 1 else ""


def as_worker(ws: Path, room: str) -> Optional[dict]:
    """Set WORKER from the room when none was named; a refusal for a worker this card cannot switch."""
    global WORKER
    WORKER = WORKER or worker_of_room(ws, room)
    if not WORKER:
        return None
    import quota_status
    if (quota_status.worker_run(ws, WORKER) or {}).get("runtime") == "codex":
        return {"status": "refused", "why": "a Codex worker's model is set when it starts, not from this card"}
    return None


def card_id() -> str:
    return WORKER_CARD_ID if WORKER else CARD_ID


def target() -> str:
    return WORKER_TARGET if WORKER else TARGET


def whose() -> str:
    """How the card names the session it switches."""
    return "this worker" if WORKER else "the core"


@lru_cache(maxsize=1)
def core_runtime() -> str:
    """The configured core runtime (`sutando-config.sh core-runtime`), 'claude' when it cannot be read."""
    try:
        r = subprocess.run(["bash", str(_REPO / "scripts" / "sutando-config.sh"), "core-runtime"],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return "claude"
    return (r.stdout or "").strip() if r.returncode == 0 and (r.stdout or "").strip() else "claude"


def codex_home() -> Path:
    """The Codex core's home (src/codex_core_model.py resolves it)."""
    return codex_core_model.home(_REPO)


def _raw_choices(manifest: Optional[Path]):
    from skill_config import manifest_config
    cfg = manifest_config(manifest or MANIFEST)
    if WORKER or core_runtime() != "codex":
        return cfg.get(CHOICES_KEY)
    raw = cfg.get(CODEX_CHOICES_KEY)
    if isinstance(raw, str) and raw.strip():
        return raw
    return ";".join(f"{slug}={title}" for slug, title in codex_core_model.choices(codex_home()))


def choices(manifest: Optional[Path] = None) -> list:
    """[(id, title, slug)] from the skill manifest's MODEL_SWITCH_CHOICES (a Codex core: its
    MODEL_SWITCH_CODEX_CHOICES, else the models Codex lists), in its order; [] when it cannot be read.
    The slug is the id as a card reply may carry it, numbered when another id has it.
    Left out: an id that is not a model name or is listed twice, and a title no button can carry."""
    return _parsed(_raw_choices(manifest))


def before(manifest: Optional[Path] = None) -> list:
    """The choices an earlier list offered (MODEL_SWITCH_CHOICES_BEFORE): not shown, still honoured on a card
    posted with them. A Codex core has none."""
    from skill_config import manifest_config
    return _parsed(manifest_config(manifest or MANIFEST).get(BEFORE_KEY)) if WORKER or core_runtime() != "codex" else []


def _parsed(raw) -> list:
    out: list = []
    for entry in raw.split(";") if isinstance(raw, str) else []:
        model, _, title = entry.partition("=")
        model, title = model.strip(), " ".join(title.split())
        if not _MODEL_ID.fullmatch(model) or not 0 < len(title) <= ac.LIMITS["label"] or model in [m for m, _, _ in out]:
            continue
        base = re.sub(r"[^a-z0-9]+", "-", model.lower()).strip("-")
        taken = [s for _, _, s in out]
        slug = next(s for s in [base] + [f"{base}-{n}" for n in range(2, len(out) + 3)] if s not in taken)
        out.append((model, title, slug))
    return out


def issuance(picks: list) -> str:
    """A short name for exactly this menu: its slugs and the exact id behind each. Two menus that look
    the same but stand for different ids are different issuances, so a send repeated for one is never
    answered with the other's event."""
    exact = json.dumps([[slug, model] for model, _, slug in picks], ensure_ascii=True)
    return hashlib.sha256(exact.encode("utf-8")).hexdigest()[:16]


def remember_choices(ws: Path, event_id: str, picks: list, now: float) -> None:
    """Keep the exact id behind each slug of the menu posted as `event_id`. What an event's buttons
    stand for is fixed when it is first kept: a later call for the same event changes nothing."""
    from file_lock import locked_file
    from local_record import write_whole
    path = _at(ws, ISSUED)
    with locked_file(path.with_name(path.name + ".lock")):
        cards = issued_choices(ws)
        if event_id in cards:
            return
        cards[event_id] = {"ids": {slug: model for model, _, slug in picks}, "ts": now}
        newest = sorted(cards.items(), key=lambda kv: float(kv[1].get("ts") or 0))[-ISSUED_KEPT:]
        write_whole(path, {"cards": dict(newest)})


def issued_choices(ws: Path) -> dict:
    """{event id: {"ids": {slug: exact id}, "ts"}} for the menus this agent posted."""
    try:
        data = json.loads(_at(ws, ISSUED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    cards = data.get("cards") if isinstance(data, dict) else None
    return {k: v for k, v in cards.items() if isinstance(v, dict) and isinstance(v.get("ids"), dict)} \
        if isinstance(cards, dict) else {}


def tapped_model(ws: Path, event_id: str, slug: str) -> str:
    """The exact id `slug` stood for on the menu posted as `event_id`, when the list still has that id
    or names it as an earlier one (a card posted before a change does what it said); "" for a menu with no ids kept, a slug it did not carry, or an id since taken off the list."""
    model = issued_choices(ws).get(event_id, {}).get("ids", {}).get(slug)
    return model if isinstance(model, str) and model in [m for m, _, _ in choices() + before()] else ""


def name_of(model: Optional[str], picks: Optional[list] = None) -> str:
    """How a model is named to the owner: its title in the manifest by exact id, else the id as
    recorded, or "the default model" for none."""
    if not model:
        return DEFAULT_NAME
    title = next((t for m, t, _ in (choices() if picks is None else picks) + before() if m == model), "")
    return model if not title and _MODEL_ID.fullmatch(model) else ac.md_escape(title or model)


def record(ws: Path) -> dict:
    """The last switch's record for this core's runtime, {} when there is none or it cannot be read.
    A Codex core's record says `runtime: codex`; a Claude core's says none."""
    try:
        data = json.loads((ws / "state" / "model-switch.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data if (data.get("runtime") == "codex") == (core_runtime() == "codex") else {}


def current_model(ws: Path) -> dict:
    """{model, name, source, ts}: the model in use. A Claude core: the one its session reports, else
    its configured one (src/core_session_model.py), over a switch record that names another."""
    if WORKER:
        return worker_model(ws)
    rec = record(ws)
    model = rec.get("model") if isinstance(rec.get("model"), str) and rec.get("model") else None
    if rec.get("runtime") == "codex":
        # A pick Codex has not taken (yet) is not in use; the turn now running may already be on it.
        model = codex_core_model.named(rec) or None
    source = "model-switch.json" if model else None
    if core_runtime() != "codex":
        model, source = _claude_in_use(ws, model, source)
    return {"model": model, "name": name_of(model), "source": source,
            "ts": rec.get("ts") if source == "model-switch.json" else None}


def _claude_in_use(ws: Path, switched: Optional[str], source: Optional[str]) -> tuple:
    """(model, source): the switch record's pick while the core still runs it, else the listed
    choice (or the plain name) of the model the core runs."""
    seen = core_session_model.in_use(ws)
    running = seen["model"]
    # Against the session's own report, the pick stands only at the context size the session runs.
    sized = seen["source"] != core_session_model.SESSION \
        or core_session_model.tagged(switched) == core_session_model.tagged(running)
    if not running or running == switched \
            or (switched != "default" and sized and core_session_model.same(switched, running)):
        return switched, source
    if switched == "default" and seen["source"] == core_session_model.SESSION \
            and core_session_model.launch_model(ws) in (None, "default"):
        return switched, source  # the default resolves to some model; the pick still stands
    listed = [m for m, _, _ in choices()]
    fam, big = core_session_model.family(running), core_session_model.tagged(running)
    # A listed full id is that version only; a bare alias ("opus") stands for whichever version runs.
    aliases = [m for m in listed if fam and not m.startswith("claude-")
               and core_session_model.family(m) == fam and core_session_model.tagged(m) == big]
    pick = running if running in listed else next(iter(aliases), running)
    return pick, seen["source"]


def worker_model(ws: Path) -> dict:
    """{model, name, source, ts} for the worker (core_limit_hold.worker_model_in_use)."""
    import core_limit_hold
    model, source, ts = core_limit_hold.worker_model_in_use(ws, WORKER)
    return {"model": model, "name": name_of(model), "source": source, "ts": ts}


def still_using(ws: Path, alias: str) -> str:
    """The model in use after a switch to `alias` failed. A record that names `alias` without the
    CLI's acceptance (the core was down) says what the next start uses, so the one before it stands."""
    if WORKER:
        return current_model(ws)["name"]
    rec = record(ws)
    if rec.get("runtime") == "codex" and rec.get("model") == alias and rec.get("status") in ("pending", *codex_core_model.NOT_TAKEN):
        return name_of(codex_core_model.working(rec) or None)
    if rec.get("model") == alias and rec.get("accepted") is False:
        return name_of(rec.get("previous") if isinstance(rec.get("previous"), str) else None)
    return current_model(ws)["name"]


ROW_TAPS = 4         # a row's action limit
OFFERED_MAX = 60     # the most models one card offers (rows of up to ROW_TAPS)
_LEVEL = re.compile(r"^(?P<family>.+?)\s*\((?P<level>[^()]{1,24})\)$")


def split_title(title: str) -> tuple:
    """("GPT-6 Sol", "High") for "GPT-6 Sol (High)"; (title, "") for a title with no level."""
    m = _LEVEL.match(title)
    return (m.group("family"), m.group("level")) if m else (title, "")


def offered(picks: list) -> list:
    """The choices the card carries: every one up to OFFERED_MAX, so none is left to be typed."""
    return picks[:OFFERED_MAX]


def menu_card(model: Optional[str], picks: list, lead: str = "", until: Optional[int] = None) -> tuple:
    """(body, card): every choice one tap away, the one in use (by exact id) marked, laid out like the
    connectors' model card. Up to six are buttons; more are a row per family ("GPT-6 Sol") with its
    levels ("High", "Low") that row's taps."""
    picks = offered(picks)

    def tap(label, choice, title, slug):
        return ac.button(label, "reply", style="primary" if choice == model else "secondary",
                         reply=f"Switch {whose()} to {title}", command=ac.reply(KIND, target(), slug))

    menu = {}
    if len(picks) <= MENU_BUTTONS:
        menu["buttons"] = [tap(title, choice, title, slug) for choice, title, slug in picks]
    else:
        families, order = {}, []
        for choice, title, slug in picks:
            family, level = split_title(title)
            if family not in families:
                families[family] = []
                order.append(family)
            families[family].append((choice, title, slug, level))
        rows = []
        for family in order:
            items = families[family]
            for i in range(0, len(items), ROW_TAPS):
                part = items[i:i + ROW_TAPS]
                rows.append(ac.row(family, tag="In use" if any(c == model for c, _, _, _ in part) else "",
                                   actions=[tap(level or "Use", c, t, sl) for c, t, sl, level in part]))
        menu["groups"] = [ac.group("Models", rows)]
    # `lead`: why the card was sent unasked (the core seat: its model is not one the account may use).
    using = lead if lead else f"I'm using {name_of(model, picks)}."
    note = ("A switch takes effect after this worker finishes its current turn; the core's model stays "
            "as it is." if WORKER else "A switch takes effect after the core finishes its current turn.")
    return ac.build(card_id(), "pending" if until else "info", expires_at_ms=until, title="Model", avatar_=ac.avatar(initial="M"),
                    text=f"{using} Pick a model to switch to.",
                    note=note, note_tone="dim",
                    body=f"{using} Reply with a model to switch.", **menu)


def switching_words(alias: str) -> str:
    return (f"Switching {whose()} to {name_of(alias)}; it takes effect after this turn. "
            "I'll confirm here once it has switched.")


def notice_card(state: str, status: str, words: str) -> tuple:
    """(body, card) with no buttons, under its own id: the "switching" answer or the outcome."""
    return ac.build(NOTE_ID if not WORKER else WORKER_CARD_ID + "-status", state, title="Model", avatar_=ac.avatar(initial="M"), status=status,
                    text=words, body=words)


def outcome(ws: Path, alias: str, rc: int) -> tuple:
    """(state, words) for a switch to `alias` that exited `rc`."""
    if rc == 0:
        return "done", f"Switched to {name_of(alias)} ✓"
    if rc == NEXT_START_RC:
        return "pending", (f"Saved; {name_of(alias)} applies at the next core start. No core is running "
                           "now, so nothing has switched yet.")
    if rc == PENDING_RC:
        return "pending", (f"Saved, not switched yet: I'll try {name_of(alias)} on my next task. Until "
                           f"Codex has run it I'm still using {still_using(ws, alias)}. I'll tell you "
                           "here when it has switched, or why it could not.")
    reason = (WORKER_REASONS if WORKER else REASONS).get(rc, UNFINISHED)
    return "error", f"Couldn't switch to {name_of(alias)}: {refusal_reason(reason)}. I'm still using {still_using(ws, alias)}."


def refusal_reason(reason: str) -> str:
    """A reason as the one refusal pattern reads it: "Couldn't switch to X: <reason>."."""
    reason = (reason or "").strip().rstrip(".")
    return reason if reason[1:2].isupper() else reason[:1].lower() + reason[1:]  # "API key …" keeps its caps


def _core(ws: Path) -> dict:
    if WORKER:
        return _worker_row(ws, None)
    import pool_provision
    return pool_provision.core_lane(ws, None)


def _worker_row(ws: Path, lane: Optional[str]) -> dict:
    """The worker's own connection row: the one on `lane`, else the one with a checked owner DM."""
    import connections
    rows = connections.worker_identities(WORKER, ws)
    rows = [r for r in rows if r.get("instance") == lane] if lane is not None else \
        [r for r in rows if connections.owner_dm(r, ws)]
    if len(rows) != 1:
        raise LookupError(f"worker {WORKER} has no single connection with a DM to its owner")
    return rows[0]


def _execute(ws: Path, lane: Optional[str]):
    if WORKER:
        import pool_room_handoff
        return pool_room_handoff.worker_actions(_worker_row(ws, lane or "")).execute
    import pool_provision
    return pool_provision.core_actions(ws, lane)[0].execute


def _owner_dm(ws: Path, core: dict) -> str:
    import connections
    return connections.owner_dm(core, ws)


def _post(ws: Path, room: str, body: str, card: dict, operation_id: str, *, reply_to: str = "", core=None,
          execute=None, record: bool = True, ends_at: Optional[float] = None) -> dict:
    """Post `card` in `room`, which must be the owner's checked DM, and record it for its taps; a newer
    menu retires the older one there, and a card with no buttons retires none."""
    if asked_menu.over(ends_at):
        return {"status": "failed", "why": asked_menu.ENDED}
    try:
        core = core if core is not None else _core(ws)
        lane = str(core.get("instance") or "")
        dm = _owner_dm(ws, core)
        execute = execute if execute is not None else _execute(ws, lane or None)
        issued = issued_cards.intend(ws, operation_id)  # unwritable ledger: no card, its buttons could not act
        eid = ac.send_card(execute, room, body, card, operation_id=operation_id, reply_to=reply_to, owner_dm=dm)
    except ac.CardError as e:
        return {"status": "failed", "why": str(e), "body": body}
    except Exception as e:  # noqa: BLE001 — no core lane or no credential: named, nothing posted
        return {"status": "failed", "why": f"{type(e).__name__}: {e}", "body": body}
    if not record:
        return {"status": "posted", "event_id": eid}
    try:
        kept = issued_cards.record(ws, eid, card, room=dm, lane=lane, handler=HANDLER, issued_at=issued,
                                   ends_at=ends_at)
    except OSError as e:
        return {"status": "posted", "event_id": eid, "why": f"its buttons will not act ({type(e).__name__})"}
    if not kept and (issued_cards.offered(card) or issued_cards.has_picker(card)):
        return {"status": "posted", "event_id": eid, "why": asked_menu.ENDED if asked_menu.over(ends_at)
                else "a newer card is the one that acts"}
    return {"status": "posted", "event_id": eid}


def card_words(words: str) -> str:
    """What an edited card says: the card is gone from the event, so the words name it."""
    return f"Model: {words}"


def _edit(ws: Path, room: str, event: str, words: str, operation_id: str, *, core=None, execute=None) -> dict:
    """Show `words` in place of the card at `event` (the owner's checked DM only); {"status": "posted",
    "event_id": event, "edited": True}, or {"status": "failed", "why"} when it cannot be edited."""
    if not event:
        return {"status": "failed", "why": "no card to edit"}
    try:
        core = core if core is not None else _core(ws)
        lane = str(core.get("instance") or "")
        if room != _owner_dm(ws, core):
            return {"status": "failed", "why": "the card is not in the owner's DM"}
        execute = execute if execute is not None else _execute(ws, lane or None)
        answer = execute("room.message.edit", {"event_id": event, "body": card_words(words)},
                         operation_id=operation_id, room_id=room)
    except Exception as e:  # noqa: BLE001 — not edited: the caller posts the card instead
        return {"status": "failed", "why": f"{type(e).__name__}: {e}"}
    if not isinstance(answer, dict) or answer.get("is_error") or not ac._event_id(answer):
        code = str(answer.get("code") or answer.get("error") or "") if isinstance(answer, dict) else ""
        return {"status": "failed", "why": f"room.message.edit did not edit the card{f' ({code})' if code else ''}"}
    return {"status": "posted", "event_id": event, "edited": True}


def show_switching(ws: Path, attempt: str, room: str, tapped: str, say: str, *, core=None, execute=None,
                   now: float) -> dict:
    """Show the attempt's "switching" words, in place of the tapped card or as a card of its own, under
    the outcomes' lock and only while it is the newest attempt: an older tap's words arriving late
    would replace the newer attempt's card, and nothing would correct them (its outcome is never told).
    What was decided or shown stands when the record cannot be written afterwards."""
    done = None
    try:
        with _outcome_book(ws, now) as rows:
            at = next((i for i, r in enumerate(rows) if r["attempt"] == attempt), None)
            if at is None or at + 1 < len(rows):
                done = {"status": "superseded", "why": "a newer switch was accepted; its card stands"}
                if at is not None:
                    rows[at]["superseded"] = True
                return done
            done = _edit(ws, room, tapped, say, f"model-card:{attempt}:switching-edit", core=core, execute=execute)
            if done["status"] == "posted":
                rows[at]["card"] = tapped       # the card this attempt's outcome replaces
                return done
            body, card = notice_card("pending", "Switching", say)
            done = _post(ws, room, body, card, f"model-card:{attempt}:switching", reply_to=tapped,
                         core=core, execute=execute)
            return done
    except OSError as e:
        if done is not None:
            return done     # only the record's write failed: the decision, or the card shown, is not undone
        return {"status": "failed", "why": f"the outcome record could not be used ({type(e).__name__})"}


def new_attempt(now: float) -> str:
    """An id for one tap's switch: its "switching" card, its switch and its outcome carry it."""
    return f"{int(now)}-{secrets.token_hex(4)}"


def outcomes(ws: Path) -> list:
    """The attempts, oldest first: {attempt, room, model, state, words, told, superseded, ts}; `state`
    is "started" until the switch ended."""
    try:
        data = json.loads(_at(ws, OUTCOMES).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("outcomes") if isinstance(data, dict) else None
    return [r for r in rows if isinstance(r, dict) and r.get("attempt")] if isinstance(rows, list) else []


@contextmanager
def _outcome_book(ws: Path, now: float):
    """The outcomes of the last day under their lock; the list as the block leaves it is written back."""
    from file_lock import locked_file
    from local_record import write_whole
    path = _at(ws, OUTCOMES)
    with locked_file(path.with_name(path.name + ".lock")):
        rows = [r for r in outcomes(ws) if now - float(r.get("ts") or 0) < OUTCOME_TTL_S]
        yield rows
        write_whole(path, {"outcomes": rows[-OUTCOMES_KEPT:]})


def save_outcome(ws: Path, attempt: str, room: str, alias: str, rc: Optional[int], now: float,
                 add: bool = True) -> Optional[dict]:
    """The record of `attempt`; its outcome is written from `rc` once, and not at all for `rc` None (the
    attempt has only begun). A new attempt is added as started, which is what accepting a tap does;
    with `add` False (finishing one) an attempt the record does not name stays out of it: None."""
    with _outcome_book(ws, now) as rows:
        row = next((r for r in rows if r["attempt"] == attempt), None)
        if row is None and not add:
            return None
        if row is None:
            row = {"attempt": attempt, "room": room, "model": alias, "state": "started", "words": "",
                   "told": False, "ts": now}
            rows.append(row)
        if rc is not None and row.get("state") == "started":
            state, words = outcome(ws, alias, rc)
            row.update(state=state, words=words)
        return dict(row)


def _outcome_post(ws: Path, attempt: str, room: str, state: str, words: str, core, execute) -> dict:
    status = {"done": "Switched", "pending": "Pending"}.get(state, "Not switched")
    body, card = notice_card(state, status, words)
    return _post(ws, room, body, card, f"model-card:{attempt}:outcome", core=core, execute=execute)


def tell(ws: Path, attempt: str, *, core=None, execute=None, now: float) -> dict:
    """Post the saved outcome of `attempt` unless it was told, under the outcomes' lock, so the detached
    step and a later `post` or `reply` never tell one outcome twice. An attempt with a newer one after
    it is marked superseded instead: its outcome would replace the newer attempt's card."""
    try:
        with _outcome_book(ws, now) as rows:
            at = next((i for i, r in enumerate(rows) if r["attempt"] == attempt), None)
            if at is None:
                return {"status": "failed", "why": "no outcome is saved for that attempt"}
            row = rows[at]
            if row.get("told"):
                return {"status": "already_told", "event_id": row.get("event_id")}
            if row.get("superseded") or at + 1 < len(rows):
                row["superseded"] = True
                return {"status": "superseded"}
            if row.get("state") not in ("done", "error", "pending"):
                return {"status": "failed", "why": "that attempt has no outcome yet"}
            words = str(row.get("words") or UNFINISHED)
            out = _edit(ws, str(row.get("room") or ""), str(row.get("card") or ""), words,
                        f"model-card:{attempt}:outcome-edit", core=core, execute=execute)
            if out["status"] != "posted":
                out = _outcome_post(ws, attempt, str(row.get("room") or ""), row["state"], words, core, execute)
            if out["status"] == "posted":
                row.update(told=True, event_id=out["event_id"])
            return out
    except OSError as e:
        return {"status": "failed", "why": f"the outcome record could not be used ({type(e).__name__})"}


def deliver_owed(ws: Path, *, core=None, execute=None, now: float) -> list:
    """Post the outcome not yet told, one try; the attempts now told. Older untold ones are marked
    superseded on the way and never posted."""
    owed = [str(r["attempt"]) for r in outcomes(ws)
            if not r.get("told") and not r.get("superseded") and r.get("state") in ("done", "error", "pending")]
    return [a for a in owed if tell(ws, a, core=core, execute=execute, now=now)["status"] == "posted"]


def settle_attempt(ws: Path, attempt: str, room: str, alias: str, rc: int, *, core=None, execute=None,
                   now=time.time, sleep=time.sleep, tries: int = 1, pause: float = 0, add: bool = False) -> dict:
    """Save the outcome of `attempt`, then post it, trying again after `pause` up to `tries` times. One
    superseded meanwhile is not posted. Nor is one that cannot be saved, or that the record no longer
    names (only accepting a tap adds an attempt, `add` aside): without its place in the record nothing
    shows whether a newer attempt came after it, and its card would replace that attempt's."""
    try:
        row = save_outcome(ws, attempt, room, alias, rc, now(), add=add)
    except OSError as e:
        state, words = outcome(ws, alias, rc)
        return {"status": "failed", "attempt": attempt, "outcome": state, "say": words, "saved": False,
                "why": f"the outcome could not be saved, so its card was not posted ({type(e).__name__})"}
    if row is None:
        return {"status": "skipped", "attempt": attempt, "why": NOT_RECORDED}
    out = tell(ws, attempt, core=core, execute=execute, now=now())
    for _ in range(max(tries, 1) - 1):
        if out["status"] != "failed":
            break
        sleep(pause)
        out = tell(ws, attempt, core=core, execute=execute, now=now())
    return {**out, "attempt": attempt, "outcome": row["state"], "say": row["words"]}


def cmd_post(ws: Path, args, *, core=None, execute=None, now=time.time) -> int:
    refused = as_worker(ws, args.room or "")
    if refused:
        return _emit(refused, 2)
    picks = choices()
    if not picks:
        return _emit({"status": "failed", "why": NO_CHOICES}, 1)
    lead = (getattr(args, "lead", "") or "").strip()
    asks = bool(getattr(args, "asks", False))
    until = asked_menu.ends_ms(asks, now())
    try:
        body, card = menu_card(current_model(ws)["model"], picks, lead, until)
    except ac.CardError as e:
        return _emit({"status": "failed", "why": str(e)}, 1)
    if args.print:
        return _emit({"body": body, "card": card, "handler": HANDLER})
    room = args.room
    if not room and getattr(args, "owner_dm", False):
        try:
            core = core if core is not None else _core(ws)
            room = _owner_dm(ws, core)
        except Exception as e:  # noqa: BLE001 - no DM known: said, never guessed
            return _emit({"status": "failed", "why": f"the owner's DM is not known ({type(e).__name__})"}, 1)
        if not room:
            return _emit({"status": "failed", "why": "the owner's DM is not known"}, 1)
    delivered = deliver_owed(ws, core=core, execute=execute, now=now())
    if delivered:
        body, card = menu_card(current_model(ws)["model"], picks, lead, until)
    shown = offered(picks)
    reply_to = args.reply_to or ""
    op = f"model-card:menu:{ac.send_key(room, reply_to, now)}:{issuance(shown)}"
    card, ask = asked_menu.own(ws, card, op, asks, now())
    out = _post(ws, room, body, card, op, reply_to=reply_to, core=core, execute=execute,
                ends_at=ask.ends_at if ask else None)
    if out.get("event_id"):
        try:
            remember_choices(ws, out["event_id"], shown, now())
        except OSError as e:
            out["why"] = f"its buttons will not act ({type(e).__name__})"
    asked_menu.posted(ws, card, room, out, ask)
    return _emit({**out, **({"delivered": delivered} if delivered else {})}, 0 if out["status"] == "posted" else 1)


def start_switch(ws: Path, alias: str, room: str, attempt: str, popen=subprocess.Popen) -> int:
    """Start the switch and its `settle` in a session of their own, so they outlive this turn; the pid."""
    log = ws / "logs" / "model-card.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    argv = ["nohup", "bash", "-c", DETACHED_WORKER if WORKER else DETACHED, "model-card", str(SWITCH), alias,
            str(ACCEPT_TIMEOUT_S), str(ws / "state"), sys.executable, str(Path(__file__).resolve()), str(ws), room,
            attempt] + ([WORKER, worker_session()] if WORKER else [])
    with open(log, "ab") as fh:
        fh.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} switch to {alias} ({attempt})\n".encode())
        fh.flush()
        proc = popen(argv, cwd=str(_REPO), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                     start_new_session=True)
    return int(proc.pid)


def cmd_reply(ws: Path, args, *, core=None, execute=None, popen=subprocess.Popen, now=time.time) -> int:
    try:
        headers, words = ac.reply_words(Path(args.task_file).read_text(encoding="utf-8"))
    except OSError as e:
        return _emit({"status": "refused", "why": f"the task file is unreadable ({type(e).__name__})"}, 2)
    refused = as_worker(ws, str(headers.get("channel_id") or ""))
    if refused:
        return _emit(refused, 2)
    try:
        core = core if core is not None else _core(ws)
    except Exception:  # noqa: BLE001 — a card records its own lane; only one without it needs the core's owner
        core = {}
    verdict = ac.click_verdict(headers, words, ws, ac.lane_owner(ws, str(core.get("owner_mxid") or "")))
    other, code = ac.click_answer(verdict, words, (KIND,)), 1
    slug = verdict.command.verb if other is None else ""
    alias = tapped_model(ws, str(headers.get("reply_to_event") or ""), slug) if other is None else ""
    if other is None and (verdict.command.target != target() or not alias):
        other, code = {"status": "refused", "why": GONE}, 2
    elif other is None and current_model(ws)["model"] == alias:
        other, code = {"status": "say", "say": f"I'm already using {name_of(alias)}. Nothing changed."}, 0
    room, attempt = str(headers.get("channel_id") or ""), new_attempt(now())
    event = str(headers.get("reply_to_event") or "")
    menu = asked_menu.answering(ws, card_id(), event)

    def close():
        asked_menu.pressed(ws, card_id(), "Model", room, menu, lambda body, card, op: _post(
            ws, room, body, card, op, reply_to=event, core=core or None, execute=execute, record=False), now())
    if other is None:
        try:
            save_outcome(ws, attempt, room, alias, None, now())
        except OSError as e:
            # Unrecorded, this attempt could not be told apart from an older one: nothing is started.
            other, code = {"status": "failed", "say": UNRECORDED,
                           "why": f"the attempt could not be recorded ({type(e).__name__})"}, 1
    delivered = deliver_owed(ws, core=core or None, execute=execute, now=now())
    extra = {"delivered": delivered} if delivered else {}
    if other is not None:
        if other["status"] == "say" and slug:    # the model asked for is the one in use
            close()
        return _emit({**other, **extra}, code)
    say = switching_words(alias)
    tapped = str(headers.get("reply_to_event") or "")
    posted = show_switching(ws, attempt, room, tapped, say, core=core or None, execute=execute, now=now())
    if posted["status"] == "superseded":
        # A newer tap was accepted while this one waited: nothing is started and nothing is promised.
        return _emit({"status": "superseded", "model": alias, "attempt": attempt, "why": posted["why"], **extra})
    try:
        pid = start_switch(ws, alias, room, attempt, popen)
    except OSError as e:
        told = settle_attempt(ws, attempt, room, alias, -1, core=core or None, execute=execute, now=now)
        told.setdefault("say", outcome(ws, alias, -1)[1])
        return _emit({"status": "failed", "attempt": attempt, "say": told["say"], **extra,
                      "why": f"the switch could not be started ({type(e).__name__}: {e})"}, 1)
    close()
    out = {"status": "started", "model": alias, "attempt": attempt, "pid": pid, "say": say, **extra}
    if posted.get("event_id"):
        out["event_id"] = posted["event_id"]
    else:
        out["card_why"] = posted.get("why", "")
    return _emit(out)


def cmd_turn(ws: Path, args, *, call=subprocess.call) -> int:
    """Run an attempt's switch in its turn, one at a time, and only while it is the newest accepted
    attempt. Two taps start two detached lines in no fixed order: without this the older switch could
    run last, leaving the core on a model the card does not show (its outcome is superseded and
    never posted). The command's exit code; SKIPPED_RC when a newer attempt was accepted; UNKNOWN_RC
    when the record does not name this attempt (trimmed, or unreadable): nothing then shows it is
    the newest, so its switch is not run either."""
    from file_lock import locked_file
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    with locked_file(_at(ws, TURN_LOCK)):
        rows = outcomes(ws)
        at = next((i for i, r in enumerate(rows) if r["attempt"] == args.attempt), None)
        if at is None:
            print(f"model-card: attempt {args.attempt} is not in the record; its switch is not run", flush=True)
            return UNKNOWN_RC
        if at + 1 < len(rows):
            print(f"model-card: attempt {args.attempt} is not the newest; its switch is not run", flush=True)
            return SKIPPED_RC
        return int(call(command))


def cmd_settle(ws: Path, args, *, core=None, execute=None, now=time.time, sleep=time.sleep) -> int:
    if args.rc == UNKNOWN_RC:
        # Settling would add the attempt to the record as the newest one, and post over a newer card.
        return _emit({"status": "skipped", "attempt": args.attempt, "why": NOT_RECORDED}, 1)
    # With no --attempt this is a settle by hand: a new attempt of its own. One that names an attempt
    # only finishes it, and never adds it.
    out = settle_attempt(ws, args.attempt or new_attempt(now()), args.room, args.model, args.rc, core=core,
                         execute=execute, now=now, sleep=sleep, tries=SETTLE_TRIES, pause=SETTLE_PAUSE_S,
                         add=not args.attempt)
    return _emit(out, 1 if out["status"] in ("failed", "skipped") else 0)


def main(argv=None, *, core=None, execute=None, popen=subprocess.Popen, sleep=time.sleep) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--workspace", default=None)
    p.add_argument("--worker", default=None, help="a pool worker's own card (default: the worker whose DM the room is)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("post")
    where = s.add_mutually_exclusive_group(required=True)
    where.add_argument("--room")
    where.add_argument("--owner-dm", action="store_true", help="the owner's checked DM (the core seat uses it)")
    s.add_argument("--reply-to", default="")
    s.add_argument("--print", action="store_true")
    s.add_argument("--asks", action="store_true", help="the agent asks this of the owner on its own: the menu waits (pending) until they press")
    s.add_argument("--lead", default="", help="a line opening the card, saying why it was sent unasked")
    r = sub.add_parser("reply")
    r.add_argument("--task-file", required=True)
    t = sub.add_parser("settle")
    t.add_argument("--room", required=True)
    t.add_argument("--model", required=True)
    t.add_argument("--rc", required=True, type=int)
    t.add_argument("--attempt", default="")
    u = sub.add_parser("turn")
    u.add_argument("--attempt", required=True)
    u.add_argument("command", nargs=argparse.REMAINDER)
    sub.add_parser("status")
    args = p.parse_args(argv)
    global WORKER
    WORKER = (args.worker or "").strip()
    if WORKER and not _WORKER_ID.match(WORKER):
        return _emit({"status": "refused", "why": "that is not a worker id"}, 2)
    if args.workspace:
        ws = Path(args.workspace)
    else:
        from workspace_default import resolve_workspace
        ws = Path(resolve_workspace())
    if args.cmd == "post":
        return cmd_post(ws, args, core=core, execute=execute)
    if args.cmd == "reply":
        return cmd_reply(ws, args, core=core, execute=execute, popen=popen)
    if args.cmd == "settle":
        return cmd_settle(ws, args, core=core, execute=execute, sleep=sleep)
    if args.cmd == "turn":
        return cmd_turn(ws, args)
    return _emit(current_model(ws))


if __name__ == "__main__":
    sys.exit(main())
