#!/usr/bin/env python3
"""recovery_actions.py — the host executor for recovery buttons on blocked cards (C2 -> C3).

The owner taps a recovery button on the card of a blocked core or worker seat; the bridge's
reply handler checks the owner, the room and the card's revision and guard, then drops the click
in `state/recovery/actions/<hitl_id>.json` (hitl.recovery). The monitor watching that card's
session (core-input-watch.py, a process outside the session it watches) calls `run_pending`
each tick. It runs each click at most once, within ACTION_TTL_S of the tap (recovery_gate, the
check every entry path shares), from a fixed allowlist; argv is fixed here and the only argument
a click supplies is an id the card itself offered:

    retry_now           what the owner's bare "retry now" does (core_limit_hold): lift the hold, and
                        restart a live core held at its limit screen; a held seat whose session is
                        alive gets Escape and `continue` once idle, and its pool's --retry-cmd only
                        if still blocked after VERIFY_S; else a refused turn gets `continue` once idle
    switch_model:<m>    scripts/switch-model.sh <m> --confirm on that session (alias from the list); a
                        worker's with --shared-folder, its open limit menu dismissed first by Escape
    switch_runtime:<r>  core only: src/agent/start-cli.sh --runtime <r> --restart, detached
    restart_core        core only: src/agent/start-cli.sh --restart, detached (detached_action): it
                        closes the tmux session this monitor runs in, so it never runs as its child
    escape_prompt       one Escape key into the pane, never while the session-account screen shows
    continue_account    continue the session on the account its "belongs to another account" screen
                        names (delivery.session_account_gate.answer: rows read, selection verified)
    buy_credits, add_account, switch_account:<id>
                        never offered or run here: each needs a confirmed, re-authenticated step (P1)

then writes a C3 receipt to `state/recovery/receipts/<hitl_id>.json`, appends an audit line to
`state/recovery/audit.jsonl`, and edits the same card with the outcome (the projector sends the
edit to the owner's DM). A card takes one tap: an action that did not take, or a block that
held, closes it so the next tick posts a fresh card with live controls. A usage-limit card is the
exception: it is one message per limit episode, so it is put back to pending as a new revision
and the next tick rewrites it from the screen (ask_again, reread_card). A stale tap is answered on
its card too (receipt `stale`). The card's last word says whether the work that was waiting
resumed (verify_step). A click is claimed by renaming its file before it runs, so a crash
mid-run is reported as interrupted, never re-run. Nothing a subprocess prints is copied out.

It also raises the paused card: while `core_limit_hold` holds the core down for a provider
limit, the owner's DM carries one card per hold with those buttons.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable, ContextManager, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hitl import recovery  # noqa: E402
from hitl.schema import STATUS_IN_PROGRESS, STATUS_PENDING  # noqa: E402
from workspace_default import status_read_path
import detached_action
from delivery import session_account_gate as sag
import recovery_gate
import runtime_models
from host_bash import bash_exe  # noqa: E402

REPO = Path(__file__).resolve().parent.parent  # lint-workspace-resolution: allow-repo-root
HOLD_SOURCE = "core-hold"
SWITCH_TIMEOUT_S = 90
RESTART_TIMEOUT_S = 180
#: A tap older than this when its monitor reaches it is stale, never run.
ACTION_TTL_S = 600.0
#: A recovery card accepted this long ago with no action file, claim or receipt lost its click.
ORPHAN_CLICK_S = 120.0
CLAIM_SUFFIX = ".claimed"
AUDIT_FILE = recovery.AUDIT_FILE
#: Change billing or the signed-in identity: refused until the confirmed, re-authenticated flow.
STEP_UP = frozenset({recovery.BUY_CREDITS, recovery.ADD_ACCOUNT, recovery.SWITCH_ACCOUNT})
#: The step-up ids whose confirmed flow exists, so a card may offer them; none yet.
STEP_UP_READY: frozenset = frozenset()
CONTINUE = ("continue", "Enter")
_NAMED_CAP = re.compile(r"\breached your ([A-Za-z][\w.-]{0,24}) limit\b", re.I)


_SGR = re.compile(r"\x1b\[[0-9;:]*m")
_READ = object()


def current_model(workspace: Path, launch_model=_READ) -> Optional[str]:
    """The model the core runs. Claude: its session's own report (core_session_model), else the
    launch's (`launch_model` when the caller already read it). Codex: the model its turns run on
    (codex_core_model.named), never a pending pick; None when that is unknown."""
    import core_session_model
    if core_session_model.recorded_runtime(Path(workspace)) == "codex":
        import codex_core_model
        state = status_read_path(codex_core_model.RECORD, Path(workspace)).parent
        return codex_core_model.named(codex_core_model.read_record(state)) or None
    seen = core_session_model.observed(Path(workspace))
    if seen:
        return seen
    if launch_model is not _READ:
        return launch_model
    try:
        import core_limit_hold
        return core_limit_hold.launch_identity(Path(workspace))[0]
    except Exception:  # noqa: BLE001 -- unknown is no model marked in use
        return None


def model_names(workspace: Path, runtime: Optional[str], seat: Optional[str] = None) -> Dict[str, str]:
    """key -> the runtime's own label for that model, the text a switch button carries."""
    return {e["key"]: runtime_models.shown_as(e) for e in runtime_models.entries(workspace, runtime, seat)}


#: A pool worker's tmux session is this prefix and its worker id.
WORKER_SESSION = "sutando-worker-"


def session_model(workspace: Path, seat: Optional[str] = None) -> Optional[str]:
    """The model the core (`seat` None) or the worker in tmux session `seat` runs, or None."""
    if not seat:
        return current_model(workspace)
    import core_limit_hold
    worker = seat[len(WORKER_SESSION):] if seat.startswith(WORKER_SESSION) else ""
    return core_limit_hold.worker_model_in_use(workspace, worker)[0] if worker else None


def switch_offer(workspace: Path, runtime: Optional[str], avoid: Optional[str] = None,
                 seat: Optional[str] = None, launch_model=_READ) -> List[str]:
    """The rows of the runtime's own model list a card may offer (runtime_models.offer): none for
    Codex (its model is a launch argument). `seat` is a worker's tmux session: only a pool worker's
    can be switched in place, whatever Claude folder it runs in (switch-model.sh --shared-folder)."""
    if runtime == "codex" or (seat and not seat.startswith(WORKER_SESSION)):
        return []
    current = session_model(workspace, seat) if seat else current_model(workspace, launch_model)
    return [e["key"] for e in runtime_models.offer(workspace, runtime, current, avoid, seat)]


def models_line(workspace: Path, runtime: Optional[str], prompt: Optional[str] = None,
                limited: Optional[str] = None) -> Optional[str]:
    """The card line naming every model the runtime offers, the one in use and the capped one marked."""
    cap = _NAMED_CAP.search(prompt or "")
    line = runtime_models.summary(workspace, runtime, current_model(workspace),
                                  limited or (cap.group(1) if cap else None))
    if line is None and runtime != "codex":
        return "Tap Refresh options to read the models this runtime offers and switch to one."
    return line


#: On a card for one model's limit of a worker: {"name", "model", "until"}, what its words are made of.
PLAIN = "plain"


def seat_name(workspace: Path, session: str, seat: str) -> str:
    """The name its owner knows a worker by: its own agent's, else the pool's; never an id."""
    worker = session[len(WORKER_SESSION):] if session.startswith(WORKER_SESSION) else ""
    try:
        import connections
        named = next((str(r.get("agent_display_name") or "") for r in connections.read_rows(Path(workspace))
                      if worker and r.get("worker") == worker), "")
    except Exception:  # noqa: BLE001 - an unreadable record leaves the pool's name
        named = ""
    label = re.sub(r"^worker\s+|\s*\([0-9a-f]{8,}\)\s*$", "", seat)
    named, label = (" ".join(re.sub(r"[*`~|<>\[\]\\]", "", n).split()) for n in (named, label))    # it stands in bold text
    return named or ("A worker" if re.fullmatch(r"[0-9a-f]{8,}|", label) else label)


def until_words(reset: float, now: float) -> str:
    """"Sunday, January 3, 1 AM PT" on this Mac's clock; the time alone when it is today."""
    at, today = time.localtime(reset), time.localtime(now)
    clock = f"{at.tm_hour % 12 or 12}{f':{at.tm_min:02d}' if at.tm_min else ''} {'PM' if at.tm_hour >= 12 else 'AM'}"
    zone = re.sub(r"^([ECMP])[SD]T$", r"\1T", time.strftime("%Z", at))
    day = "" if at[:3] == today[:3] else time.strftime("%A, %B ", at) + f"{at.tm_mday}, "
    return f"{day}{clock} {zone}".strip()


def plain_limit(plain: Dict, actions: List, names: Dict[str, str], note: str = "") -> tuple:
    """(message, actions) of a worker's card for one model's limit: a button per model, then the rest; the
    terminal only where there is no model. One that a list read since no longer names is left out."""
    switches = [replace(a, label=names[a.id.partition(":")[2]]) for a in actions if a.id.partition(":")[0] == recovery.SWITCH_MODEL
                and a.id.partition(":")[2] in names]
    rest = [replace(a, label="Open terminal") if a.kind == "open_terminal" else a for a in actions
            if not a.id.startswith(recovery.SWITCH_MODEL + ":") and not (switches and a.kind == "open_terminal")]
    until = f" until {plain['until']}" if plain.get("until") else ""
    what = "Tap a model and it goes on at once, or let it wait." if switches else f"It goes on after that. {recovery.SEAT_MODEL_SWITCH}"
    return f"**{plain['name']} has used up its {plain['model']} limit**{until}.\n{what}" + (f"\n\n{note}" if note else ""), switches + rest


def refresh_limit_card(manager, workspace: Path, session: str, runtime: Optional[str], seat: bool = False) -> List[str]:
    """Once the runtime's model list is read, a still-untapped limit card of the core (or with `seat` of the worker in
    `session`) gains its model buttons and the line naming them; the same card, never a new one."""
    from hitl import tui_gate
    keys = switch_offer(workspace, runtime, seat=session if seat else None)
    if not keys:
        return []
    done = []
    for r in manager.active():
        subject = r.subject or {}
        if (subject.get("session") != session or bool(subject.get("seat")) != seat or not tui_gate.limit_card(r)
                or not subject.get("recovery") or r.status != STATUS_PENDING):
            continue
        have = [a.id for a in r.actions if a.id.startswith(recovery.SWITCH_MODEL + ":")]
        plain = subject.get(PLAIN)
        if plain:
            keys = switch_offer(workspace, runtime, plain["model"], seat=session)
        want = [recovery.action_id(recovery.SWITCH_MODEL, k) for k in keys]
        if have == want:
            continue
        names = model_names(workspace, runtime, session if seat else None)
        with manager.store.locked():
            cur = manager.get(r.id)
            if cur is None or cur.status != STATUS_PENDING:
                continue
            rest = [a for a in cur.actions if not a.id.startswith(recovery.SWITCH_MODEL + ":")]
            cur.actions = [tui_gate.recovery_action(a, names) for a in want] + rest
            line = None if seat else models_line(workspace, runtime)
            if plain:
                cur.message, cur.actions = plain_limit(plain, cur.actions, names, (cur.subject or {}).get(REREAD) or "")
            if line and line not in cur.message:
                cur.message = f"{cur.message}\n\n{line} Tap one below to switch to it."
            cur.revision += 1
            cur.updated_at = time.time()
            manager.store.save(cur)
        done.append(r.id)
    return done


def runtime_offer(runtime: Optional[str]) -> List[str]:
    """The other core runtime, when this host can launch it: Claude Code is the default and
    always offered from Codex; Codex only where its CLI resolves."""
    if (runtime or "claude") == "codex":
        return ["claude"]
    return ["codex"] if shutil.which("codex") else []


def card_controls(workspace: Path, runtime: Optional[str], *, seat: Optional[str], kind: Optional[str],
                  prompt: Optional[str], limit: bool) -> List[str]:
    """The recovery ids a blocked card offers. `seat`, a worker's tmux session, never gets one that
    acts on the core. On the core a limit menu's own wait choices replace the switches (a /model cannot
    be typed under an open menu); a worker's menu is dismissed first (_switch_seat)."""
    from hitl import tui_gate
    if kind == sag.KIND:
        return runtime_carries([recovery.CONTINUE_ACCOUNT_ALWAYS, recovery.CONTINUE_ACCOUNT,
                                recovery.LEAVE_ACCOUNT], runtime)
    options, caret = tui_gate.parse_options(prompt)
    menu = limit and caret is not None and bool(tui_gate.safe_limit_options(options))
    ids: List[str] = []
    if limit and (seat or not menu):
        import limit_auto_switch
        ids += [recovery.action_id(recovery.SWITCH_MODEL, m)
                for m in switch_offer(workspace, runtime, limit_auto_switch.capped(prompt), seat=seat)]
        if not seat:
            ids += [recovery.action_id(recovery.SWITCH_RUNTIME, r) for r in runtime_offer(runtime)]
    if kind == "turn-rejected" or (limit and not seat):
        ids.append(recovery.RETRY_NOW)
    if limit:
        ids.append(recovery.ADD_ACCOUNT)  # no purchase is ever offered on a card
    ids.append(recovery.REFRESH_OPTIONS)
    if not seat:
        ids.append(recovery.RESTART_CORE)
    return runtime_carries(ids, runtime)


def runtime_carries(ids: List[str], runtime: Optional[str]) -> List[str]:
    """The ids `runtime`'s host side carries out (core_recovery_state.RUNTIME_ACTIONS), so a card
    never offers a button its executor refuses; a step-up id only once its flow is STEP_UP_READY."""
    import core_recovery_state

    def offered(aid: str) -> bool:
        verb = recovery.parse(aid)[0]
        if verb in STEP_UP:
            return verb in STEP_UP_READY
        return core_recovery_state.parse_action_id(aid, runtime or "claude") is not None
    return [i for i in ids if recovery.parse(i) and offered(i)]


def incident_for(req) -> str:
    subject = req.subject or {}
    if subject.get("incident"):
        return str(subject["incident"])
    return "inc_" + hashlib.sha256(str(req.guard).encode()).hexdigest()[:8]


def _awaiting(workspace: Path, req) -> bool:
    """A recovery click accepted on `req` that has no receipt yet: only the executor closes it."""
    keyed = (req.subject or {}).get("option_for_action") or {}
    return (req.status == STATUS_IN_PROGRESS and recovery.is_recovery(req.chosen_action)
            and req.chosen_action not in keyed and _receipt(workspace, req) is None)


def awaiting_executor(workspace: Path, req) -> bool:
    try:
        return _awaiting(workspace, req) or verify_pending(req, time.time())
    except Exception:  # noqa: BLE001 — unreadable means unknown: keep the card open
        return True


# ---- the executor -----------------------------------------------------------

Runner = Callable[..., subprocess.CompletedProcess]


class Target:
    """The session a monitor watches: the core (seat None) or one worker seat."""

    def __init__(self, workspace: Path, socket: str, session: str, seat: Optional[str] = None,
                 send_key: Optional[Callable[[object], bool]] = None, brain: Optional[str] = None,
                 retry_cmd: Optional[List[str]] = None, read_pane: Optional[Callable[[], Optional[str]]] = None,
                 answer_account: Optional[Callable[[object, bool], str]] = None,
                 approve_pair: Optional[Callable[[object], bool]] = None,
                 answer_trace: Optional[Callable[[], list]] = None):
        self.workspace, self.socket, self.session, self.seat = Path(workspace), socket, session, seat
        self.send_key = send_key or (lambda k: False)
        self.brain = brain
        self.retry_cmd = list(retry_cmd or [])
        self.read_pane = read_pane
        self.answer_account = answer_account
        self.approve_pair = approve_pair
        self.answer_trace = answer_trace or (lambda: [])

    def escape_refusal(self) -> Optional[str]:
        """Why no Escape may be sent now: the session-account screen shows (Escape exits the CLI
        there), or the pane could not be read. None when the pane was read and shows neither."""
        if self.read_pane is None:
            return None
        try:
            text = self.read_pane()
        except Exception:  # noqa: BLE001 - unread is never "not shown"
            text = None
        return self.refusal_on(text)

    @staticmethod
    def refusal_on(text: Optional[str]) -> Optional[str]:
        """escape_refusal's answer for one capture the caller already has."""
        if not text or not text.strip():
            return SCREEN_UNREAD
        return ACCOUNT_SCREEN if sag.shown(text) else None

    def hold_key(self) -> Optional[str]:
        """The seat key core_limit_hold files a seat's hold under (its tmux session)."""
        return self.session if self.seat else None

    def state_dir(self) -> Path:
        """A seat's model record lives apart from the core's, which the core's card reads."""
        base = self.workspace / "state"
        return base / "seats" / self.session if self.seat else base


#: Who lifted a hold for a card's retry, so only that retry's failure puts it back.
RETRY_BY = "recovery-card"


def _execute(verb: str, arg: Optional[str], req, target: Target, runner: Runner, now: float,
             follow_ups: List[tuple], gate: Optional[str] = None):
    """(outcome, reason for the receipt, line for the card, recovery fields). `gate` is the tap's
    recovery-gate key: a detached restart acts only once that claim is finished."""
    import core_limit_hold
    ws = target.workspace
    refused_turn = ((req.subject or {}).get("gate") == "turn-rejected") if req is not None else False
    if verb in STEP_UP:
        why = ("This changes billing or the signed-in account, so it needs a confirmed sign-in step "
               "that is not available from here yet; nothing was changed.")
        return "refused", why, why, {}
    env = _env(target)
    if verb == recovery.RETRY_NOW:
        hold = core_limit_hold.active_hold(ws, now, target.hold_key())
        if hold is not None and target.seat:
            if not target.retry_cmd:
                why = "This worker's restart is not available here; it continues when the limit resets."
                return "refused", why, why, {}
            why = target.escape_refusal()
            if why:
                return "refused", why, why, {}
            core_limit_hold.clear(ws, now, by=RETRY_BY, mirror=False, seat=target.hold_key())
            key = _detached_key(req)
            if target.send_key("Escape"):
                # A live session keeps its turn and context; verify_step restarts it only if still blocked.
                follow_ups.append(CONTINUE)
                return ("done", None, ESC_LINE, {"state": "starting", PATH_FIELD: PATH_ESC,
                                                 VERIFY_FIELD: {"fallback": key, "gate": gate or ""}})
            if not _seat_restart(target, runner, env, key, gate, now):
                why = "The worker did not restart, so it is still paused. " + NEW_CARD
                return "failed", why, why, {"state": "paused_limit", PATH_FIELD: PATH_RESTART}
            return ("done", None, "Restarting this worker; checking that it is working again.",
                    {"state": "starting", PATH_FIELD: PATH_RESTART,
                     VERIFY_FIELD: {"detached": key, "reinstate": target.hold_key()}})
        if hold is not None:
            live = hold.get("source") == core_limit_hold.PANE_SOURCE
            core_limit_hold.clear(ws, now, by=RETRY_BY, mirror=not live)
            if live:
                # A live core at its limit screen retries by a restart; the hold returns if it fails.
                outcome = _execute(recovery.RESTART_CORE, None, req, target, runner, now, follow_ups, gate)
                if outcome[0] != "done":
                    core_limit_hold.reinstate(ws, now, by=RETRY_BY, mirror=False)
                    why = "The core did not restart, so it is still paused. " + NEW_CARD
                    return outcome[0], why, why, {"state": "paused_limit"}
                outcome[3][VERIFY_FIELD]["reinstate"] = ""  # the core's own hold returns if it fails
                return outcome
            else:
                return ("done", None, "Retrying now: the core is starting. If the limit is still in force it "
                        "pauses again and a new card says so.", {"state": "starting"})
        elif refused_turn:
            follow_ups.append(CONTINUE)
            return "done", None, "Retrying: the refused message is sent again once its terminal is idle.", {}
        else:
            why = "Nothing is paused or refused right now, so there is nothing to retry."
            return "refused", why, why, {}
    if verb == recovery.SWITCH_MODEL:
        if target.seat:
            return _switch_seat(arg, req, target, runner, env, follow_ups)
        entry = runtime_models.entry(ws, req.runtime if req is not None else None, arg)
        if entry is None or not entry.get("arg") or arg not in switch_offer(ws, req.runtime if req else None):
            why = "That model is not one the runtime offers now; nothing was changed."
            return "refused", why, why, {}
        arg_id, name = entry["arg"], entry["label"]
        hold = core_limit_hold.active_hold(ws, now)
        held = hold is not None and hold.get("source") != core_limit_hold.PANE_SOURCE
        argv = [bash_exe(), str(REPO / "scripts" / "switch-model.sh"), arg_id, "--confirm",
                "--socket", target.socket, "--session", target.session]
        try:
            run = runner(argv, capture_output=True, text=True, timeout=SWITCH_TIMEOUT_S, env=env,
                         stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            why = f"The switch to {name} did not finish; it stays on its current model."
            return "failed", why, why, {}
        if run.returncode != 0:
            why = f"It did not take {name}; it stays on its current model."
            return "failed", why, why, {}
        if refused_turn:
            follow_ups.append(CONTINUE)
        return ("done", None, f"Switched the core to {name}; checking that it is working again.",
                {"state": "starting" if held else "running", "model": arg_id})
    if verb in (recovery.RESTART_CORE, recovery.SWITCH_RUNTIME):
        if target.seat:
            why = "That acts on the core, not on this worker; nothing was done."
            return "refused", why, why, {}
        argv = [bash_exe(), str(REPO / "src" / "agent" / "start-cli.sh"), "--restart"]
        if verb == recovery.SWITCH_RUNTIME:
            argv[2:2] = ["--runtime", arg]
        # The launcher's --restart closes the tmux session this monitor runs in: it runs detached,
        # and the monitor that comes back with the core reads its outcome (verify_step).
        key = _detached_key(req)
        if not detached_action.spawn(ws, key, argv, env=env, now=now, popen=spawn_detached, after_gate=gate,
                                     log=ws / "logs" / "core-recovery-restart.log"):
            why = "The restart could not be started; nothing was changed. " + NEW_CARD
            return "failed", why, why, {}
        check = {"detached": key, "what": f"the core under {arg}" if arg else "the core"}
        if verb == recovery.SWITCH_RUNTIME:
            return ("done", None, f"Switching the core to {arg}; checking that it is working again.",
                    {"state": "starting", "runtime": arg, VERIFY_FIELD: check})
        return ("done", None, "Restarting the core; checking that it is working again.",
                {"state": "starting", VERIFY_FIELD: check})
    if verb == recovery.REFRESH_OPTIONS:
        # The owner asked: the pane's own menu is read again, and a core idle at its limit has its
        # model picker opened, read and closed once; the card is replaced with what the screen shows.
        from hitl import tui_gate
        if target.seat and req is not None and tui_gate.limit_card(req) and req.runtime != "codex":
            return _refresh_seat(req, target, runner, now)
        if not target.seat:
            runtime_models.request_probe(ws, target.session, now)
        return "done", None, REFRESHING, {}
    if verb in (recovery.CONTINUE_ACCOUNT, recovery.CONTINUE_ACCOUNT_ALWAYS):
        return _continue_account(req, target, now, always=verb == recovery.CONTINUE_ACCOUNT_ALWAYS)
    if verb == recovery.LEAVE_ACCOUNT:
        return "refused", LEFT, LEFT, {}
    if verb == recovery.ESCAPE_PROMPT:
        why = target.escape_refusal()
        if why:
            return "refused", why, why, {}
        if not target.send_key("Escape"):
            why = "The terminal did not take the key."
            return "failed", why, why, {}
        return "done", None, "Pressed Escape on the prompt.", {}
    why = "That button is not one this Mac runs."
    return "refused", why, why, {}


#: How long a worker's limit menu may take to leave its screen after Escape.
MENU_CLOSE_S = 3.0
MENU_POLL_S = 0.3
#: switch-model.sh's refusals made before /model is typed. Any other failure may follow a switch the
#: CLI took (1: not recorded, 7: the send may have applied, 8: not confirmed, 15: the pane changed).
SWITCH_NOT_SENT_RCS = frozenset({2, 3, 4, 5, 14, 19})


#: The banner of the CLI's own wait for the reset, the one Escape cancels.
_AUTO_WAIT = re.compile(r"Continuing (?:automatically at|shortly)\b.*\besc to cancel", re.I)


def _pane_text(target: Target) -> str:
    """The pane as a styled capture now, "" when it cannot be read."""
    try:
        return (target.read_pane() if target.read_pane else None) or ""
    except Exception:  # noqa: BLE001 - unread is empty; each caller says what that means
        return ""


def _limit_menu(text: str) -> bool:
    """Whether the CLI's own usage-limit menu is the live dialog on this capture."""
    import pane_composer
    return pane_composer.limit_menu(_SGR.sub("", text))


def _switch_seat(arg: str, req, target: Target, runner: Runner, env: Dict, follow_ups: List[tuple]):
    """Switch a worker in place, as its own model card does; its refused turn then gets `continue`."""
    runtime = req.runtime if req is not None else None
    entry = runtime_models.entry(target.workspace, runtime, arg, target.session)
    if entry is None or not entry.get("arg") or arg not in switch_offer(target.workspace, runtime,
                                                                        seat=target.session):
        why = "That model is not one this worker can switch to now; nothing was changed."
        return "refused", why, why, {}
    # One capture answers both: a second one could be unread, or show a turn Escape would stop.
    shown = _pane_text(target)
    why = target.refusal_on(shown) if target.read_pane else None
    if why:
        return "refused", why, why, {}
    from delivery import pane_gate
    menu, plain = _limit_menu(shown), _SGR.sub("", shown)
    stopped = menu or (not pane_gate.turn_running(shown) and bool(
        pane_gate.limit_standing(plain, runtime) or _NAMED_CAP.search(plain)))
    if menu:
        # The menu takes no /model; Escape only dismisses it. Unread after it is "not closed yet".
        closed = target.send_key("Escape")
        deadline = time.monotonic() + MENU_CLOSE_S
        while closed and (not (shown := _pane_text(target)).strip() or _limit_menu(shown)):
            if time.monotonic() >= deadline:
                closed = False
            else:
                time.sleep(MENU_POLL_S)
        if not closed:
            why = "Its usage-limit menu did not close, so no model was switched."
            return "failed", why, why, {}
    name = entry["label"]
    rc = _rc(runner, [bash_exe(), str(REPO / "scripts" / "switch-model.sh"), entry["arg"], "--confirm",
                      "--socket", target.socket, "--session", target.session,
                      "--target", "worker", "--shared-folder"], env, SWITCH_TIMEOUT_S)
    if rc in SWITCH_NOT_SENT_RCS:
        why = f"This worker did not switch to {name}; it stays on its current model."
        return "failed", why, why, {}
    if rc != 0:
        why = f"I could not confirm that this worker switched to {name}. Check its terminal before you try again."
        return "failed", why, why, {}
    after = _pane_text(target)
    if _AUTO_WAIT.search(_SGR.sub("", after)) and pane_gate.limit_holds(after, pane_gate.CLAUDE):
        target.send_key("Escape")  # its wait for the old model's reset; `continue` needs an idle composer
    if stopped:  # a worker already working again is owed no turn
        follow_ups.append(CONTINUE)
    return ("done", None, f"Switched this worker to {name}; checking that it is working again.",
            {"state": "running", "model": entry["arg"]})


REFRESHED = "These are the models its own menu offers now."
NOT_REFRESHED = "I couldn't refresh the choices, so they may be out of date."
NONE_READ = "I couldn't read which models it can use."


def _refresh_seat(req, target: Target, runner: Runner, now: float):
    """Read a worker's own model menu, only while it stands idle at its limit, for that worker's cards alone."""
    from delivery import pane_gate
    import limit_auto_switch
    shown, got = _pane_text(target), None
    plain = _SGR.sub("", shown)
    why = target.refusal_on(shown)
    if not why and (_limit_menu(shown) or pane_gate.turn_running(shown)
                    or not pane_gate.limit_standing(plain, req.runtime)):
        why = "it does not stand idle at its limit"
    if not why:
        try:
            got, why = limit_auto_switch.open_and_read(target.socket, target.session, target.workspace, runner)
        except (OSError, subprocess.SubprocessError) as exc:
            why = type(exc).__name__
    if got and got["rows"] is not None:
        runtime_models.record(target.workspace, "claude", runtime_models.entries_of(got["rows"]), now, seat=target.session)
        return "done", None, REFRESHED, {}
    offered = switch_offer(target.workspace, req.runtime, seat=target.session)
    return "failed", f"model menu not read: {(got or {}).get('why') or why}"[:200], NOT_REFRESHED if offered else NONE_READ, {}


ACCOUNT_SCREEN = ("Its terminal is asking which account the session belongs to, where Escape would close "
                  "Claude Code; nothing was sent. Use the buttons on its card.")
SCREEN_UNREAD = "Its screen could not be read, so no Escape was sent. Try again in a moment."
ACCOUNT_LINES = {
    sag.NOT_SHOWN: "The account question is no longer on its screen; nothing was sent.",
    sag.MISMATCH: "Its screen now names another account or organisation than this card; nothing was sent.",
    sag.UNVERIFIED: "The selection could not be confirmed on its screen, so Enter was not pressed.",
    sag.UNCONFIRMED: "The answer could not be confirmed: its screen did not move on as expected. Open its terminal to check.",
}


#: Added after a failure line: whether the owner's tap took effect, and what is left to do.
NOT_DONE = " Your answer was NOT carried out and the session is still stopped on that question: answer it in its terminal."
ACCOUNT_AFTER = {sag.UNVERIFIED: NOT_DONE, sag.MISMATCH: NOT_DONE,
                 sag.UNCONFIRMED: " The session may still be stopped."}
#: The same, when the first question was answered and the one after it was not.
_PARTLY = " Your answer was only partly carried out and the session may still be stopped: open its terminal to check."
SECOND_LINES = {
    sag.UNVERIFIED: "The first question was answered. The one after it could not be confirmed, so it was left as it was." + _PARTLY,
    sag.MISMATCH: ("The first question was answered. The one after it names another account or organisation than "
                   "this card, so it was left as it was." + _PARTLY),
}


LEFT = "Left as it is: nothing was pressed. The session waits on this question until it is answered in its terminal."
REMEMBERED = " From now on a session started on {start} continues on {dest} without asking."
NOT_REMEMBERED = " This pair could not be remembered, so the next session that asks will ask you again."


def _pane_identity(target: Target) -> str:
    try:
        import cli_wedge
        return cli_wedge.pane_identity(target.socket, cli_wedge.core_target(target.socket, target.session) or target.session) or ""
    except Exception:  # noqa: BLE001 - an unknown pane ties the flow to nothing
        return ""


def _continue_account(req, target: Target, now: float, always: bool = False):
    """The card's continue buttons: the same verified answer the monitor gives, for exactly the pair and
    organisation the card names. With `always` the screen's "don't ask again" row is chosen where the gate
    allows it, and the owner's consent for that pair is kept first; without it the session is copied this once."""
    subject = (req.subject or {}) if req is not None else {}
    email = str(subject.get("account_email") or "")
    if not email or not subject.get("account_paired") or target.answer_account is None:
        why = "This card does not name an account to continue on; nothing was sent."
        return "refused", why, why, {}
    account = sag.Account(str(subject.get("account_start") or ""), email, str(subject.get("account_org") or ""))
    dest = f"{email} ({account.org})" if account.org else email
    kept = ""
    if always:
        saved = target.approve_pair is not None and target.approve_pair(account)
        kept = REMEMBERED.format(start=account.start, dest=dest) if saved else NOT_REMEMBERED
    ref = str(subject.get("account_ref") or "")
    seat = target.seat or sag.CORE
    got = sag.answer_and_close(target.workspace, ref, seat, lambda: target.answer_account(account, always),
                               second=not account.start, owner=True, pane=_pane_identity(target), now=now)
    sag.note(target.workspace, ref, target.seat or sag.CORE, got, email, by="owner", now=now)
    if got == sag.ANSWERED:
        return "done", None, f"Continued the session on {dest}.{kept}", {}
    if got in SECOND_LINES and sag.FIRST_ANSWERED in target.answer_trace():
        why = SECOND_LINES[got] + kept
        return "failed", why, why, {}
    why = ACCOUNT_LINES.get(got, ACCOUNT_LINES[sag.UNCONFIRMED]) + ACCOUNT_AFTER.get(got, "") + kept
    return ("refused" if got in (sag.NOT_SHOWN, sag.MISMATCH) else "failed"), why, why, {}


#: What a card's done action hands to verify_step (not part of the receipt).
VERIFY_FIELD = "_verify"
#: Which way a worker's Retry now went, kept on its receipt and audit line.
PATH_FIELD = "path"
PATH_ESC, PATH_RESTART, PATH_FALLBACK = "esc", "restart", "restart-fallback"
ESC_LINE = ("Pressed Escape on this worker and sending continue once it is idle; checking that it is "
            "working again. If it is still blocked in a minute, it is restarted.")
FALLBACK_LINE = "Still blocked; restarting this worker. Checking that it is working again."
NEW_CARD = "If it is still blocked, a new card follows with what you can do now."
REFRESHING = "Reading the current options again; a new card shows what the screen offers now."
ORPHANED = "The tap did not reach this Mac; use the card that replaces this one."
#: How the detached restarts are started: replaced in tests, never run for real there.
spawn_detached = subprocess.Popen


def _detached_key(req) -> str:
    return f"restart:{req.id if req is not None else '-'}:{req.revision if req is not None else 0}"


def _env(target: Target) -> Dict:
    env = dict(os.environ, SUTANDO_TMUX_SOCKET=target.socket, SUTANDO_TMUX_SESSION=target.session)
    env.pop("SUTANDO_CORE_RUNTIME", None)  # the configured runtime, or --runtime, decides
    env.pop("SUTANDO_CORE_SESSION", None)  # the monitor runs outside the core session
    return env


def _seat_restart(target: Target, runner: Runner, env: Dict, key: str, gate: Optional[str],
                  now: float) -> bool:
    """Restart a seat by its pool's command, its hold lifted; False (hold back) when it did not start."""
    import core_limit_hold
    ws = target.workspace
    core_limit_hold.clear(ws, now, by=RETRY_BY, mirror=False, seat=target.hold_key())
    # The pool's command hands the restart to its own detached child, which reports by key.
    detached_action.begin(ws, key, now)
    child_env = dict(env, **{detached_action.KEY_ENV: key, detached_action.GATE_ENV: gate or ""})
    if _rc(runner, target.retry_cmd, child_env, RESTART_TIMEOUT_S) != 0:
        detached_action.report(ws, key, detached_action.FAILED, now=now)
        core_limit_hold.reinstate(ws, now, by=RETRY_BY, mirror=False, seat=target.hold_key())
        return False
    return True


def _rc(runner: Runner, argv: List[str], env: Dict, timeout: float) -> Optional[int]:
    try:
        return runner(argv, capture_output=True, text=True, timeout=timeout, env=env,
                      stdin=subprocess.DEVNULL).returncode
    except (OSError, subprocess.SubprocessError):
        return None


def _check(manager, data: Dict, target: Target, now: float):
    """(requirement, None) when the click may run, else (requirement or None, (outcome, why))."""
    aid = data.get("action_id")
    if not recovery.is_recovery(aid):
        return None, ("refused", "That button is not one this Mac runs.")
    req = manager.get(str(data.get("hitl_id") or ""))
    if req is None:
        return None, ("stale", "This card is no longer current.")
    subject = req.subject or {}
    if (not subject.get("recovery") or subject.get("session") != target.session
            or bool(subject.get("seat")) != bool(target.seat)):
        return req, ("refused", "That button is not one this card offers.")
    if (recovery.parse(aid)[0] in recovery.CORE_ONLY and target.seat) or \
            aid not in {a.id for a in req.actions if a.kind == recovery.kind_of(a.id) and recovery.is_recovery(a.id)}:
        return req, ("refused", "That button is not one this card offers.")
    import core_recovery_state
    if recovery.parse(aid)[0] not in STEP_UP and core_recovery_state.parse_action_id(aid, req.runtime) is None:
        return req, ("refused", "That button is not one this core's runtime carries out.")
    if (req.status != STATUS_IN_PROGRESS or req.chosen_action != aid
            or str(data.get("guard") or "") != req.guard or _not_its_tap(req, data)):
        return req, ("stale", "This card changed before the tap reached the Mac; nothing was done.")
    return req, None


def _tap_revision(data: Dict) -> Optional[int]:
    rev = data.get("expected_revision") if isinstance(data, dict) else None
    return rev if isinstance(rev, int) and not isinstance(rev, bool) else None


def _is_tap(req, data: Dict) -> bool:
    """Whether `data` is the tap `req` accepted: the same card revision, not only the same button.
    A card accepted before the revision was recorded is not told apart; a tap naming none is not it."""
    return req.accepted_revision is None or _tap_revision(data) == req.accepted_revision


def _asked_at(req) -> int:
    return int((req.subject or {}).get(ASKED_AT) or 0)


def _not_its_tap(req, data: Dict) -> bool:
    """`data` is a tap other than the one `req` is on: one made before the card last asked again
    (told even when the card records no accepted revision), or any other while it runs an accepted
    tap. The one rule for running a hand-off (_check) and for answering it (_settle)."""
    rev = _tap_revision(data)
    if rev is not None and rev < _asked_at(req):
        return True
    return req.status == STATUS_IN_PROGRESS and not _is_tap(req, data)


def _answer_card(manager, req, line: str, outcome: str, now: float, check: Optional[Dict] = None) -> None:
    """Show the outcome on the same card: its message gains the line. The card stays this
    incident's one card: it closes only once the session is seen unblocked (resolve_escalations),
    so a later tick that still sees the block finds it and posts no second card."""
    with manager.store.locked():
        cur = manager.get(req.id)
        if cur is None or cur.terminal or (cur.chosen_action, cur.accepted_revision) != (
                req.chosen_action, req.accepted_revision):
            return  # the card moved on to another tap: this outcome is not its answer
        cur.message = f"{cur.message}\n\n{line}"
        subject = {k: v for k, v in (cur.subject or {}).items() if k != "receipt"}
        subject["verify"] = {"at": now, "outcome": outcome, **(check or {})}
        if not (outcome == "done" and _pending(check)):
            # A pending action's card carries no receipt until its result is known (verify_step), by
            # the rule its disk receipt uses: a client never sees "done" for one that then failed.
            subject["receipt"] = {"outcome": outcome, "at": int(now)}
        cur.subject = subject
        cur.revision += 1
        cur.updated_at = time.time()
        manager.store.save(cur)


def _final_receipt(workspace: Path, req_id: str, check: Dict, outcome: str, reason: Optional[str],
                   now: float) -> Dict:
    """A detached restart's observed outcome: the receipt on disk is corrected when it failed, and
    the card's receipt (returned, for the caller's edit) is the observed one."""
    if check.get("detached") and outcome != "done":
        prior = recovery.read_receipt(workspace, req_id)
        if prior is not None and prior.get("outcome") == "done":
            recovery.write_receipt(workspace, recovery.receipt(
                str(prior.get("hitl_id") or req_id), str(prior.get("incident") or ""),
                str(prior.get("action_id") or ""), outcome, reason, now,
                {k: v for k, v in (prior.get("recovery") or {}).items() if k != "state"},
                prior.get(recovery.TAP_REVISION)))
    return {"outcome": outcome, "at": int(now)}


#: How long a session may stay blocked after a done action before its card says so.
VERIFY_S = 60.0
STILL_BLOCKED = "It is still blocked. A new card follows with what you can do now."
WORKING_AGAIN = "It is working again."
#: The core is up again and has taken up the work that was waiting when the owner tapped.
RESUMED = "It is working again and has picked up the work that was waiting."
#: Up again, but none of that work was seen starting within RESUME_S: said plainly, not as success.
NOT_RESUMED = ("It is up again, but I have not seen the waiting work start yet. If it does not, "
               "send the message again.")
#: How long after a done action an unblocked core may take to start the waiting work.
RESUME_S = 120.0
#: Unblocked after an action that did not report done: true, and it claims nothing for that action.
CLEARED = "The block has cleared."
#: Longest a card waits on its verification before resolve_escalations may close it anyway.
VERIFY_DEADLINE_S = detached_action.DEADLINE_S + RESUME_S + VERIFY_S
#: Waiting task ids kept on a card's check; the first that leaves the queue is the evidence.
WAITING_MAX = 20


def _resume_check(workspace: Path, req) -> Dict:
    """What a done core action must later see to say the pending work resumed: the tasks waiting
    in the queue now, and, on a refused turn, that turn running again."""
    import task_queue
    try:
        waiting = sorted(p.stem for p in task_queue.pending_files(Path(workspace)))[:WAITING_MAX]
    except OSError:
        waiting = []
    out: Dict = {"waiting": waiting}
    if (req.subject or {}).get("gate") == "turn-rejected":
        out["turn"] = True
    return out


def _resumed(workspace: Path, check: Dict, state: Optional[str]) -> Optional[bool]:
    """None when nothing was waiting; True once the core is seen running or one of the tasks that
    waited has left the queue; False otherwise (so far)."""
    waiting = [w for w in check.get("waiting") or [] if isinstance(w, str)]
    if not waiting and not check.get("turn"):
        return None
    if state == "running":
        return True
    if not waiting:
        return False
    import task_queue
    try:
        still = {p.stem for p in task_queue.pending_files(Path(workspace))}
    except OSError:
        return False
    return any(w not in still for w in waiting)


def verify_pending(req, now: float) -> bool:
    """A done action's card still verifying (a detached restart unanswered, or the waiting work not
    yet seen starting), within its deadline: resolve_escalations leaves it open until it says how."""
    check = (req.subject or {}).get("verify")
    if not isinstance(check, dict) or check.get("seen") or check.get("outcome") != "done":
        return False
    try:
        return now - float(check.get("at") or 0) < VERIFY_DEADLINE_S
    except (TypeError, ValueError):
        return False


def verify_step(manager, workspace: Path, session: str, blocked: bool, now: Optional[float] = None,
                state: Optional[str] = None, target: Optional[Target] = None,
                runner: Optional[Runner] = None) -> List[str]:
    """For each of this session's cards an action answered: once the session is seen unblocked,
    the card says so, and for the core whether the work that was waiting resumed (then
    resolve_escalations closes it); still blocked VERIFY_S after a done action, the same card says
    that, once, and is closed for a fresh one, unless a worker's Escape is owed its restart
    (`target` carries the pool's command). Never a new card. Returns the edited card ids."""
    at = time.time() if now is None else now
    edited = []
    for r in manager.active():
        subject = r.subject or {}
        check = subject.get("verify")
        if subject.get("session") != session or not subject.get("recovery") or not isinstance(check, dict) \
                or check.get("seen"):
            continue
        if check.get("detached"):
            done = detached_action.status(workspace, check["detached"], at)
            if done.state == detached_action.RUNNING:
                continue  # the card says "checking" until the restart answers or its deadline passes
            if done.state != detached_action.DONE:
                _restart_failed(manager, workspace, r.id, check, done, at)
                edited.append(r.id)
                continue
            _settled(workspace, r.id)
            if "receipt" not in subject:
                # The restart answered done: the card's receipt says so now, whatever is seen next.
                with manager.store.locked():
                    cur = manager.get(r.id)
                    if cur is not None and not cur.terminal:
                        cur.subject = {**(cur.subject or {}), "receipt": {"outcome": "done", "at": int(at)}}
                        cur.revision += 1
                        cur.updated_at = time.time()
                        manager.store.save(cur)
        if blocked and not (check.get("outcome") == "done" and at - float(check.get("at") or at) >= VERIFY_S):
            continue
        if blocked and check.get("fallback") and target is not None and target.seat \
                and target.retry_cmd and target.session == session:
            _fallback_restart(manager, workspace, r, check, target, runner or subprocess.run, at)
            edited.append(r.id)
            continue
        seen = "blocked" if blocked else "working"
        if blocked:
            line = _words(r, STILL_BLOCKED)
        elif check.get("outcome") != "done":
            line = CLEARED
        else:
            resumed = _resumed(workspace, check, state)
            if resumed is None:
                line = WORKING_AGAIN
            elif resumed:
                line = RESUMED
            elif at - float(check.get("at") or at) < RESUME_S:
                continue  # up, and the card says "checking" until the waiting work starts or RESUME_S
            else:
                line, seen = NOT_RESUMED, "up"
        with manager.store.locked():
            cur = manager.get(r.id)
            if cur is None or cur.terminal:
                continue
            cur.message = f"{cur.message}\n\n{line}"
            cur.subject = {**(cur.subject or {}), "verify": {**check, "seen": seen}}
            # What was pending is now seen: the card gets its receipt as the disk receipt turns final.
            cur.subject.setdefault("receipt", {"outcome": str(check.get("outcome") or "done"), "at": int(at)})
            cur.revision += 1
            cur.updated_at = time.time()
            manager.store.save(cur)
        _settled(workspace, r.id)
        if blocked:
            _supersede(manager, r.id, line)
        edited.append(r.id)
    return edited


def _fallback_restart(manager, workspace: Path, req, check: Dict, target: Target, runner: Runner,
                      now: float) -> None:
    """A worker still blocked after its Escape: the pool restarts it, once, and the same card,
    receipt and audit say the retry fell back to that restart."""
    key = str(check["fallback"])
    rest = {k: v for k, v in check.items() if k not in ("fallback", "gate")}
    # The card gives up its claim before the restart starts: a failed save starts nothing, and a
    # crash after it leaves a detached check that _restart_failed answers, never a second restart.
    try:
        with manager.store.locked():
            cur = manager.get(req.id)
            if cur is None or cur.terminal or (cur.subject or {}).get("verify", {}).get("fallback") != key:
                return
            cur.message = f"{cur.message}\n\n{FALLBACK_LINE}"
            cur.subject = {**(cur.subject or {}), "verify": {**rest, "at": now, "detached": key,
                                                             "reinstate": target.hold_key()}}
            cur.revision += 1
            cur.updated_at = time.time()
            manager.store.save(cur)
    except Exception:  # noqa: BLE001 -- an unrecorded claim must not restart anything
        return
    if detached_action.status(workspace, key, now).state is not None:
        return  # already dispatched under this key: its own record says how it went
    ok = _seat_restart(target, runner, _env(target), key, check.get("gate") or None, now)
    prior = recovery.read_receipt(workspace, req.id) or {}
    aid = str(prior.get("action_id") or req.chosen_action or recovery.RETRY_NOW)
    outcome = "done" if ok else "failed"
    line = None if ok else _words(req, "The worker did not restart, so it is still paused. " + NEW_CARD)
    fields = {**(prior.get("recovery") or {}), "state": "starting" if ok else "paused_limit",
              PATH_FIELD: PATH_FALLBACK}
    recovery.write_receipt(workspace, recovery.receipt(req.id, str(prior.get("incident") or incident_for(req)),
                                                       aid, outcome, line, now, fields,
                                                       prior.get(recovery.TAP_REVISION),
                                                       {"detached": key, "reinstate": target.hold_key()}))
    audit(workspace, {"at": int(now), "hitl_id": req.id, "action_id": aid, "outcome": outcome,
                      "session": target.session, "seat": target.seat or "", PATH_FIELD: PATH_FALLBACK})
    if ok:
        return
    with manager.store.locked():
        cur = manager.get(req.id)
        if cur is None or cur.terminal:
            return
        cur.message = f"{cur.message}\n\n{line}"
        cur.subject = {**(cur.subject or {}), "verify": {**(cur.subject or {}).get("verify", {}), "seen": "failed"},
                       "receipt": {"outcome": "failed", "at": int(now)}}
        cur.revision += 1
        cur.updated_at = time.time()
        manager.store.save(cur)
    _supersede(manager, req.id, line)


def _restart_failed(manager, workspace: Path, req_id: str, check: Dict, done, now: float) -> None:
    """A detached restart that failed or never answered by its deadline: the hold it lifted
    returns, and the card ends on why, so it never stays on "checking"."""
    import core_limit_hold
    if check.get("reinstate") is not None:
        core_limit_hold.reinstate(workspace, now, by=RETRY_BY, mirror=False, seat=check["reinstate"] or None)
    what = check.get("what") or "it"
    if done.state == detached_action.EXPIRED:
        line = f"I couldn't confirm {what} came back within {int(detached_action.DEADLINE_S // 60)} minutes. " + NEW_CARD
    elif done.reason == detached_action.HANDOFF:
        line = "The tap was not recorded in time, so nothing was restarted. " + NEW_CARD
    elif done.reason and done.reason not in ("exit", "could not start"):
        line = done.reason  # the action's own sentence (the pool's, for a worker)
    elif done.rc == core_limit_hold.HOLD_EXIT:
        line = "The core is paused for a provider limit, so it was not restarted. " + NEW_CARD
    else:
        line = (f"The restart did not complete (exit {done.rc}). " if done.rc is not None
                else "The restart did not complete. ") + NEW_CARD
    line = _words(manager.get(req_id), line)
    with manager.store.locked():
        cur = manager.get(req_id)
        if cur is None or cur.terminal:
            return
        cur.message = f"{cur.message}\n\n{line}"
        cur.subject = {**(cur.subject or {}), "verify": {**check, "seen": "failed"},
                       "receipt": _final_receipt(workspace, req_id, check, "failed", line, now)}
        cur.revision += 1
        cur.updated_at = time.time()
        manager.store.save(cur)
    _supersede(manager, req_id, line)


audit = recovery.audit


def _settle(manager, target: Target, data: Dict, req, outcome: str, reason, line: str,
            fields: Dict, now: float, close: bool = False, card: bool = True) -> Dict:
    hitl_id, aid = str(data.get("hitl_id") or ""), str(data.get("action_id") or "")
    incident = incident_for(req) if req is not None else ""
    reason, line = _words(req, reason), _words(req, line)
    fields = dict(fields)
    check = fields.pop(VERIFY_FIELD, None)
    if outcome == "done" and req is not None and not target.seat:
        check = dict(check or {}, **_resume_check(target.workspace, req))
    # One atomic file: the outcome, its tap, and what is still to be checked before it is final.
    body = recovery.receipt(hitl_id, incident, aid, outcome, reason, now, fields, _tap_revision(data),
                            _pending(check))
    other = req is not None and _not_its_tap(req, data)
    if not other:
        recovery.write_receipt(target.workspace, body)
    entry = {"at": int(now), "hitl_id": hitl_id, "action_id": aid, "outcome": outcome,
             "sender": str(data.get("sender") or ""), "session": target.session, "seat": target.seat or ""}
    if fields.get(PATH_FIELD):
        entry[PATH_FIELD] = fields[PATH_FIELD]
    audit(target.workspace, entry)
    if req is not None and card and not other:
        _show(manager, req, aid, outcome, line, now, check, close)
        if aid == recovery.REFRESH_OPTIONS and outcome == "done" and target.seat:
            refresh_limit_card(manager, target.workspace, target.session, req.runtime, seat=True)
    return body


def _pending(check: Optional[Dict]) -> Optional[Dict]:
    """Whether a done action's result is still to be seen, and the check that will see it: an action
    finishing elsewhere (a detached restart, or a worker's Escape owed its restart). The one rule
    for the disk receipt (`pending`) and for the card (no receipt shown until verify_step sees it)."""
    return dict(check) if check and (check.get("detached") or check.get("fallback")) else None


def _settled(workspace: Path, req_id: str) -> None:
    """The pending action's result is known: its receipt stops saying so (same body otherwise)."""
    got = recovery.read_receipt(workspace, req_id)
    if got is not None and recovery.PENDING in got:
        recovery.write_receipt(workspace, {k: v for k, v in got.items() if k != recovery.PENDING})


def _show(manager, req, aid: str, outcome: str, line: str, now: float, check: Optional[Dict],
          close: bool = False) -> None:
    """Write a settled tap's outcome on its card, and close the card or have it ask again."""
    if outcome == "stale":
        # A stale tap is answered on its card (receipt `stale`, a fresh revision), never silently:
        # closed when the card was waiting on exactly this tap; a card running another tap keeps its own.
        took = req.status == STATUS_IN_PROGRESS and req.chosen_action == aid
        if req.status == STATUS_PENDING and ask_again(manager, req.id, line):
            return  # an open kept card says it once, as one new revision
        if took or req.status == STATUS_PENDING:
            _answer_card(manager, req, line, outcome, now, check)
        if took or close:
            _supersede(manager, req.id, line)
    else:
        _answer_card(manager, req, line, outcome, now, check)
        if outcome == "done" and aid == recovery.REFRESH_OPTIONS:
            # The owner asked for a fresh read: the next tick posts the new card, or rewrites a kept one.
            if not ask_again(manager, req.id, line):
                manager.resolve(req.id)
        elif outcome != "done":
            _supersede(manager, req.id, line)



#: On a limit card kept open after a tap: the tap's line, until the next tick rewrites the card.
REREAD = "reread"
#: What a kept card says where a replaced one says a new card follows.
STILL_BLOCKED_HERE = "It is still blocked. This card shows what you can do now."
_KEPT_WORDS = ((NEW_CARD, "If it is still blocked, this card shows what you can do now."),
               (STILL_BLOCKED, STILL_BLOCKED_HERE),
               (REFRESHING, "Reading the current options again; this card shows what the screen offers now."),
               (ORPHANED, "The tap did not reach this Mac; tap again on this card."))
#: On a kept card: its revision when it last asked again; a tap made before it is an earlier tap.
ASKED_AT = "asked_at"
#: When that was (epoch): a receipt naming no tap is told from an earlier tap's by its time.
ASKED_TIME = "asked_time"


def _receipt_of(workspace: Path, req, aid, revision: Optional[int]) -> Optional[Dict]:
    """The receipt of one tap of `req` (button, revision the tap answered), else None. A receipt
    names its tap itself; one that names none is the card's unless the card asked again after it."""
    got = recovery.read_receipt(workspace, req.id)
    if got is None:
        return None
    if recovery.TAP_REVISION not in got:
        asked = (req.subject or {}).get(ASKED_TIME)
        return got if not asked or float(got.get("at") or 0) > float(asked) else None
    named = got[recovery.TAP_REVISION]
    if got.get("action_id") != aid or not isinstance(named, int):
        return None
    # A card that records no revision still tells a receipt made since it last asked again.
    return got if (named == revision if revision is not None else named >= _asked_at(req)) else None


def _receipt(workspace: Path, req) -> Optional[Dict]:
    """The receipt for the tap `req` carries now, else None."""
    return _receipt_of(workspace, req, req.chosen_action, req.accepted_revision)


#: A finished tap's bookkeeping, dropped when its card asks again.
_TAP_FIELDS = ("receipt", "verify", "superseded", "driven_at", "driven_keys", "driven_partial", "driver_note")


def kept_words(line: Optional[str]) -> str:
    out = line or ""
    for replaced, kept in _KEPT_WORDS:
        out = out.replace(replaced, kept)
    return out


def _words(req, line):
    """`line` as `req`'s card says it: a kept (usage-limit) card never promises another card."""
    from hitl import tui_gate
    return kept_words(line) if line and req is not None and tui_gate.limit_card(req) else line


def ask_again(manager, req_id: str, said: Optional[str] = None) -> bool:
    """A usage-limit card is one message per limit episode: after a tap that did not end the
    episode it goes back to pending as a new revision, saying `said`, and the next tick rewrites
    it from the screen (reread_card). False for any other card, or one closed or gone."""
    from hitl import tui_gate
    cur = manager.get(req_id)
    if cur is None or cur.terminal or not tui_gate.limit_card(cur):
        return False
    note = kept_words(said)

    def patch(req) -> None:
        if said and req.message.endswith(said):
            req.message = req.message[:-len(said)] + note
        elif note:
            req.message = f"{req.message}\n\n{note}"
        req.subject = {**{k: v for k, v in (req.subject or {}).items() if k not in _TAP_FIELDS},
                       REREAD: note, ASKED_AT: req.revision, ASKED_TIME: time.time()}

    return manager.reopen(req_id, patch) is not None


def reread_card(manager, got, fresh):
    """A kept limit card (ask_again) takes what the screen shows now: `fresh`, this tick's
    requirement for the same episode, gives its options and text, and the tap's line stays last."""
    if got is None or got.id == fresh.id or REREAD not in (got.subject or {}):
        return got
    with manager.store.locked():
        cur = manager.get(got.id)
        if cur is None or cur.status != STATUS_PENDING or REREAD not in (cur.subject or {}):
            return cur or got
        subject = dict(cur.subject)
        note = subject.pop(REREAD)
        cur.title, cur.actions = fresh.title, list(fresh.actions)
        cur.message = f"{fresh.message}\n\n{note}" if note else fresh.message
        cur.subject = {**subject, **(fresh.subject or {})}
        cur.revision += 1
        cur.updated_at = time.time()
        manager.store.save(cur)
        return cur


def _supersede(manager, req_id: str, said: Optional[str] = None) -> None:
    """Close a card whose action did not take, so the next tick posts a fresh one with live
    controls: a card takes one tap, so text on it may not ask for a second. It owes no "Cleared"
    notice (renotify.said_on_card): the block is not cleared, and the fresh card carries that notice.
    A usage-limit card is kept instead (ask_again)."""
    if ask_again(manager, req_id, said):
        return
    with manager.store.locked():
        cur = manager.get(req_id)
        if cur is None or cur.terminal:
            return
        cur.subject = {**(cur.subject or {}), "superseded": True}
        manager.store.save(cur)
    manager.resolve(req_id)


def has_pending(workspace: Path) -> bool:
    d = recovery.actions_dir(workspace)
    return d.is_dir() and any(d.iterdir())


def _mine(manager, data: Dict, target: Target) -> bool:
    """Whether this monitor owns the click: its card names this session. A click naming no card
    the store holds is the core monitor's to refuse."""
    req = manager.get(str(data.get("hitl_id") or "")) if isinstance(data, dict) else None
    if req is None:
        return not target.seat
    return (req.subject or {}).get("session") == target.session


def run_pending(manager, target: Target, *, runner: Optional[Runner] = None,
                now: Optional[float] = None, follow_ups: Optional[List[tuple]] = None,
                admit: Optional[Callable[[], ContextManager[bool]]] = None) -> List[Dict]:
    """Run every accepted recovery click for `target` once; returns the receipts written.
    Keys owed once the pane is idle (a refused turn's `continue`) are appended to `follow_ups`.
    `admit` guards the claim alone: entered around it, and a False leaves the click pending."""
    if manager is None:
        return []
    run = runner or subprocess.run
    owed = follow_ups if follow_ups is not None else []
    clock = (lambda: now) if now is not None else time.time
    done: List[Dict] = []
    d = recovery.actions_dir(target.workspace)
    for claimed in sorted(d.glob(f"*{CLAIM_SUFFIX}")) if d.is_dir() else []:
        done += _interrupted(manager, target, claimed, clock())
    for path in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = None
        if not _mine(manager, data, target):
            continue
        claimed = path.with_name(path.stem + CLAIM_SUFFIX)
        # Left before the handler runs: a handler may wait on a child that wants what admit holds.
        with (admit() if admit else contextlib.nullcontext(True)) as may:
            if not may:
                continue
            try:
                os.replace(path, claimed)
            except OSError:
                continue  # another monitor claimed it first
        if not isinstance(data, dict):
            _unlink(claimed)
            continue
        if _answered(manager, target.workspace, data):
            _unlink(claimed)
            continue
        req, refusal = _check(manager, data, target, clock())
        key = _gate_key(data)
        gated = None
        if refusal is None:
            # The one gate every entry path shares: fresh, and claimed durably before it runs.
            admitted = recovery_gate.admit(target.workspace, key, issued_at(data), clock(), ACTION_TTL_S)
            if not admitted.ok:
                refusal, gated = ("stale", _GATE_REFUSALS[admitted.why]), admitted.why
        if refusal is not None:
            outcome, why = refusal
            # An expired tap the card took: the card says so and a fresh one follows. A replayed or
            # interrupted one leaves the card to the tap that already ran.
            done.append(_settle(manager, target, data, req, outcome, why, why, {}, clock(),
                                close=gated == "stale", card=gated in (None, "stale")))
        else:
            verb, arg = recovery.parse(data["action_id"])
            outcome, reason, line, fields = _execute(verb, arg, req, target, run, clock(), owed, key)
            done.append(_settle(manager, target, data, req, outcome, reason, line, fields, clock()))
            recovery_gate.finish(target.workspace, key, outcome, clock())
        _unlink(claimed)
    done += _orphans(manager, target, clock())
    return done


_GATE_REFUSALS = {"stale": "The tap reached the Mac too late to act on; nothing was done.",
                  "replay": "That tap was already acted on; nothing was done again.",
                  "interrupted": "I was interrupted while doing this; check its state before tapping again."}


def _gate_key(data: Dict) -> str:
    return f"card:{data.get('hitl_id')}:{data.get('action_id')}:{data.get('expected_revision')}"


def issued_at(data: Dict):
    """When the tap was made: the event's own time when the bridge recorded one, else when the
    bridge received it, whichever is earlier (a tap held in a backlog is never fresher than it was)."""
    ok = [t for t in (data.get("at"), data.get("tapped_at"))
          if isinstance(t, (int, float)) and not isinstance(t, bool)]
    return min(ok) if ok else None


def _answered(manager, workspace: Path, data: Dict) -> bool:
    """Whether the tap in `data` has its receipt; one another tap of the same card left is not it."""
    hitl_id = str(data.get("hitl_id") or "")
    req = manager.get(hitl_id)
    if req is None:
        return recovery.read_receipt(workspace, hitl_id) is not None
    return _receipt_of(workspace, req, data.get("action_id"), _tap_revision(data)) is not None


def _interrupted(manager, target: Target, claimed: Path, now: float) -> List[Dict]:
    """A claim left by a crash: the action may have run, so it is reported, never re-run."""
    try:
        data = json.loads(claimed.read_text())
    except (OSError, ValueError):
        data = None
    if not _mine(manager, data, target):
        return []
    out = []
    if isinstance(data, dict):
        hitl_id = str(data.get("hitl_id") or "")
        if hitl_id and not _answered(manager, target.workspace, data):
            why = "I was interrupted while doing this; check its state before tapping again."
            out.append(_settle(manager, target, data, manager.get(hitl_id), "failed", why, why, {}, now))
        elif hitl_id:
            _show_receipt(manager, target, data, now)
    _unlink(claimed)
    return out


#: A done tap whose card was not written before the monitor stopped: said from its receipt.
DONE_BEFORE_STOP = "This was done before I was interrupted."
#: The same for an action that finishes elsewhere: started, its result still to be checked.
STARTED_BEFORE_STOP = "This was started before I was interrupted; checking that it is working again."


def _show_receipt(manager, target: Target, data: Dict, now: float) -> None:
    """A tap whose receipt was saved but whose card never said so (the monitor stopped in between):
    the card takes the receipt's own outcome, once; nothing is run and no receipt is rewritten."""
    req = manager.get(str(data.get("hitl_id") or ""))
    if req is None or req.terminal or req.status != STATUS_IN_PROGRESS or _not_its_tap(req, data) \
            or req.chosen_action != data.get("action_id") or (req.subject or {}).get("verify"):
        return
    got = _receipt(target.workspace, req)
    if got is None:
        return
    outcome = str(got.get("outcome"))
    check = got.get(recovery.PENDING) if isinstance(got.get(recovery.PENDING), dict) else None
    # A pending receipt is only started: the card stays provisional and verify_step checks the rest.
    line = _words(req, got.get("reason")) or (STARTED_BEFORE_STOP if check else DONE_BEFORE_STOP)
    _show(manager, req, str(req.chosen_action), outcome, line, now, check)


def _orphans(manager, target: Target, now: float) -> List[Dict]:
    """Accepted recovery clicks whose hand-off file never landed: closed as failed, so the next
    tick raises a fresh card instead of leaving this one waiting forever."""
    from hitl import tui_gate
    out = []
    d = recovery.actions_dir(target.workspace)
    for req in manager.active():
        if (req.subject or {}).get("session") != target.session or not _awaiting(target.workspace, req):
            continue
        if now - float(req.updated_at or now) < ORPHAN_CLICK_S:
            continue
        if (d / f"{req.id}.json").exists() or (d / f"{req.id}{CLAIM_SUFFIX}").exists():
            continue
        data = {"hitl_id": req.id, "action_id": str(req.chosen_action), "expected_revision": req.accepted_revision}
        out.append(_settle(manager, target, data, req, "failed", ORPHANED, ORPHANED, {}, now))
        if not tui_gate.limit_card(req):
            manager.expire(req.id)  # nothing ran: the next tick raises the card that replaces it
    return out


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# ---- the paused card --------------------------------------------------------

def hold_card_step(manager, workspace: Path, session: str, runtime: Optional[str],
                   queued: int = 0, now: Optional[float] = None):
    """One card per provider-limit hold while it is in force; closed once the hold lifts.
    Returns the hold's requirement, or None when no hold is in force."""
    if manager is None:
        return None
    import core_limit_hold
    from hitl.schema import HumanRequirement
    from hitl.tui_gate import limit_unblock, recovery_action
    workspace = Path(workspace)
    hold = core_limit_hold.active_hold(workspace, now)
    if hold and hold.get("source") == core_limit_hold.PANE_SOURCE:
        hold = None  # a live core at its limit screen already has that screen's card
    guard = f"limit-hold:{session}:{_hold_ref(hold)}" if hold else ""
    for r in manager.active():
        subject = r.subject or {}
        if subject.get("source") == HOLD_SOURCE and subject.get("session") == session \
                and r.guard != guard and not awaiting_executor(workspace, r):
            manager.resolve(r.id)
    if hold is None:
        return None
    ids = [recovery.RETRY_NOW]
    ids += [recovery.action_id(recovery.SWITCH_MODEL, m)
            for m in switch_offer(workspace, runtime, avoid=hold.get("model"))]
    ids += [recovery.action_id(recovery.SWITCH_RUNTIME, r) for r in runtime_offer(runtime)]
    ids += [recovery.ADD_ACCOUNT, recovery.REFRESH_OPTIONS]
    ids = runtime_carries(ids, runtime)
    what = core_limit_hold.status_line(hold).split(": ", 1)[-1]
    models = models_line(workspace, runtime, limited=hold.get("model"))
    lines = [f"I am paused: {what}. I start again by myself after that, and messages you send "
             "meanwhile wait and are answered then.", "",
             limit_unblock(session, runtime, controls=ids) + " Retry now tries the current model again."]
    if models:
        lines += ["", models]
    if queued:
        import core_gate_notice
        lines += ["", core_gate_notice.card_line(queued)]
    req = HumanRequirement(
        kind="core-blocked", runtime=runtime or "claude", message="\n".join(lines),
        title="Paused: provider limit", guard=guard,
        device={"id": session, "name": session},
        actions=[recovery_action(aid, model_names(workspace, runtime)) for aid in ids],
        subject={"session": session, "source": HOLD_SOURCE, "recovery": True, "remind": False,
                 "incident": f"inc_{_hold_ref(hold)}"})
    got = manager.create(req)
    if got.id != req.id and got.message != req.message and not (got.subject or {}).get("verify"):
        # The same pause moved on (a later retry time): the one card is edited, never sent again.
        with manager.store.locked():
            cur = manager.get(got.id)
            if cur is not None and not cur.terminal:
                cur.message, cur.revision, cur.updated_at = req.message, cur.revision + 1, time.time()
                manager.store.save(cur)
                got = cur
    return got


def _hold_ref(hold: Dict) -> str:
    return hashlib.sha256(str(hold.get("started_at") or hold.get("set_at") or "").encode()).hexdigest()[:8]


def session_env(socket: str, session: str, name: str, runner: Optional[Runner] = None) -> Optional[str]:
    """One variable from a tmux session's environment, else None."""
    run = runner or subprocess.run
    try:
        r = run(["tmux", "-S", socket, "show-environment", "-t", f"={session}", name],
                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    out = (r.stdout or "").strip() if r.returncode == 0 else ""
    return out.split("=", 1)[1].strip() or None if out.startswith(f"{name}=") else None
