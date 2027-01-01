#!/usr/bin/env python3
"""The owner's card for a wedged worker seat, and the one key it may type.

A wedged live session is never restarted: a fresh session meets the same network
error, rate limit or API error and loses the turn in flight. The pool tick raises
a card instead, through the engine's hitl store:

- abnormal text on the pane: the card quotes the banner line and names its cause.
  When the seat is routed through the credential proxy and the cause is a retry,
  an API error or a network error, the card offers the proxy restart, the remedy
  src/restart.sh already runs; the worker's session is never the target.
- a frozen turn: the card offers "Send Escape". Nothing is typed unless the owner
  presses it, and `drive_escapes` re-reads the pane first: a pane that no longer
  shows the same frozen frame is refused and nothing is typed.
- a session older than the worker's own folders: the card offers "Restart this worker",
  the one card whose press restarts a session (`drive_restarts`).
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _sibling(name):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sup = _sibling("pool_supervise")
ps, cw = sup.ps, sup.cw
import quota_availability as qa  # noqa: E402  (src/ is on the path via pool_delivery)
import tmux_pane_keys  # noqa: E402

SOURCE = "pool-wedge"
SEAT_SOURCE = "tui"                             # the cards the seat's own monitor raises (core-input-watch)
ESCAPE_ACTION = "send_escape"
PROXY_ACTION = "restart_credential_proxy"
RESTART_ACTION = "restart_worker"
PROXY_LABEL = "com.sutando.credential-proxy"
# What src/restart.sh runs for a launchd-supervised proxy; named, never run from here.
PROXY_REMEDY = f"launchctl kickstart -k gui/$(id -u)/{PROXY_LABEL}"
_PROXY_CAUSES = ("api-error", "network-error")
# A restart's word that it changed nothing and may be tried again, and how many failed tries the owner isn't told of.
NOT_NOW, RESTART_TRIES = "not-now", 3
WAIT_TOLD_AFTER_S = 1800                        # a pressed restart that waits so long says on its card for what
REFUSED_NOTE = "The turn is no longer frozen on the frame this card was raised for; nothing was typed."


def manager_for(workspace):
    from hitl.cards import manager_for as store_manager
    return store_manager(Path(workspace))


def seat_label(workspace, worker_id) -> str:
    row = sup.supervised_workers(workspace).get(worker_id) or {}
    label = sup.pr.display_label(row, worker_id)
    return f"worker {label}" if label == worker_id else f"worker {label} ({worker_id})"


def worker_runtime(workspace, worker_id) -> str | None:
    """Use the roster's runtime, the same source used by the wedge observer."""
    row = sup.supervised_workers(workspace).get(worker_id)
    if not isinstance(row, dict):
        return None
    runtime = row.get("runtime") or "claude"  # legacy roster rows predate this field
    return runtime if runtime in sup.pane_gate.ADAPTERS else None


def capture(socket, session, runner=subprocess.run, colours=False) -> str | None:
    try:
        done = runner(["tmux", "-S", str(socket), "capture-pane", *(["-e"] if colours else []), "-p", "-J", "-t", f"={session}:0"],
                      capture_output=True, text=True, timeout=8)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    text = done.stdout if done.returncode == 0 else None
    return text if text and text.strip() else None


def cause_lines(text: str) -> list[str]:
    """The cause's own words: cli_wedge's live banner lines, else the lines its
    abnormal patterns match. The last three, oldest first."""
    lines = [line for _family, _name, line in cw.live_banner_lines(text)]
    if not lines:
        lines = [ln.strip() for ln in text.splitlines()
                 if ln.strip() and any(rx.search(ln) for _, rx in cw.ABNORMAL_PATTERNS)]
    out: list[str] = []
    for ln in lines:
        if ln not in out:
            out.append(ln)
    return out[-3:]


def proxy_routed(socket, session) -> bool | None:
    """Is the seat's own process routed through the credential proxy? None: unobserved."""
    env = qa.seat_env_base_url(str(socket), session)
    return qa.points_at_credential_proxy(env.base_url) if env.observed else None


def at_limit(text, pane, runtime, *, workspace=None, socket=None, session=None) -> bool:
    """The pane waits on a usage limit (banner, limit menu), not on some other gate."""
    if pane == ps.PANE_LIMIT:
        return True
    adapter = sup.pane_gate.ADAPTERS.get(runtime, sup.pane_gate.CLAUDE)
    verdict = sup.pane_gate.classify_pane(text, adapter, workspace, socket, session)
    return verdict.state == "busy" and sup.pane_gate.is_usage_limit(verdict.reason, text)


def limit_holds(workspace, req, worker_id, runner=None, owes_work=None) -> bool:
    """The seat monitor's episode-end rule, read off this worker's pane now. `owes_work`:
    the observed queue; the pool keeps no banner baseline, so each read is a first sight."""
    from hitl import tui_gate
    if not tui_gate.limit_card(req):
        return False  # skip the pane read; the rule itself is limit_card_holds
    socket, session = sup._open_tmux(workspace, worker_id)
    text = capture(socket, session, runner or subprocess.run) if socket else None
    outrun = False
    if text is not None:
        outrun, _ = sup.pane_gate.limit_step(text, None, workspace, socket, session, owes_work=owes_work)
    return tui_gate.limit_card_holds(req, text, worker_runtime(workspace, worker_id), outrun)


BACKGROUND_AGENT_ROW = sup.BACKGROUND_AGENT_ROW


def footer(plain: str) -> str:
    """The rows below the last prompt row, where Claude Code lists work running beside the turn: from its
    mode row on when that row is on screen; else every row below the prompt, a draft's too, so an account
    move waits rather than restart a busy seat. Rows above the prompt are transcript, which can quote a
    finished one; with no prompt row, all of it. Raw pane text is read as plain."""
    lines = sup.plain_text(plain).splitlines()
    last = max((i for i, ln in enumerate(lines) if ln.lstrip().startswith("❯")), default=-1)
    foot = sup.footer_row(lines, last) if last >= 0 else None
    return "\n".join(lines[foot if foot is not None else last + 1:])


def live_owed_tasks(workspace, worker_id) -> list[str]:
    """Owed task ids (no ready result) whose task file is still live in tasks/: the ones a
    delivery could still type in. A sentinel left over for an archived or vanished task is not."""
    from delivery import task_dispatch as td
    from task_archive import find_task_file
    owned = td.owned_task_ids(sup.pd.deliveries_dir(workspace, worker_id).parent, worker_id)
    ready = td.ready_result_filenames(sup.pd.results_dir(workspace), [f"{t}.txt" for t in owned])
    tasks = Path(workspace) / "tasks"
    return [t for t in owned if f"{t}.txt" not in ready and find_task_file(tasks, t) is not None]


def session_inbox(socket, session, runner=None) -> "str | None":
    """The inbox this session was started with, from tmux; None when tmux doesn't say, asked twice."""
    from recovery_actions import session_env
    return next((v for v in (session_env(str(socket), session, "SUTANDO_TASKS_DIR", runner=runner) for _ in range(2)) if v), None)


def older_than_its_folders(workspace, worker_id, runner=None) -> "bool | None":
    """Whether a live session still has another inbox than its worker's own folder; None when it can't be told."""
    import connections
    own = connections.worker_dirs(worker_id, Path(workspace))
    if not own:
        try:                                    # on the shared folders (again), or a record that can't be read now?
            connections._read_record(connections.record_path(Path(workspace)))
        except (connections.ConnectionsError, OSError):
            return None
        return False
    socket, session = sup._open_tmux(workspace, worker_id)
    inbox = session_inbox(socket, session, runner) if socket else None
    return None if inbox is None else os.path.realpath(inbox) != os.path.realpath(own[0])


def seat_card(manager, session):
    """The open card the seat's own monitor raised for the prompt on its screen: it can answer the prompt, so
    a second one from here would ask the owner twice. A limit and a sign-out have their own shared cards."""
    from hitl import tui_gate
    from hitl.manager import AUTH_KIND
    return next((r for r in manager.active() if (r.subject or {}).get("source") == SEAT_SOURCE
                 and r.subject.get("session") == session and r.kind != AUTH_KIND and not tui_gate.limit_card(r)), None)


def close_doubles(workspace, *, manager=None) -> list:
    """Close this pool's unpressed prompt cards once the seat's own monitor has one."""
    from hitl import tui_gate
    manager = manager or manager_for(workspace)
    closed = []
    for r in manager.active():
        subj = r.subject or {}
        if (subj.get("source") == SOURCE and subj.get("wedge") == ps.CARD_HUMAN and r.status == "pending"
                and not tui_gate.limit_card(r) and seat_card(manager, subj.get("session"))):
            manager.cancel(r.id)
            closed.append(r.id)
    return closed


def _advice(which, cause, via_proxy) -> str:
    """Which of worker_prompt_advice's first sentences this card starts with; "" where it has its own."""
    import worker_prompt_advice as says
    if via_proxy:
        return says.PROXY
    if cause == "pane-key-fence":
        return says.FENCED
    return {ps.CARD_CAUSE: says.ERROR, ps.CARD_FROZEN: says.FROZEN, ps.CARD_RESTART: says.RESTART,
            ps.CARD_UNDELIVERED: says.UNDELIVERED, ps.CARD_BACKGROUND: says.BACKGROUND}.get(which, "")


def _jump(session):
    from hitl.schema import Action
    return Action(id="open_terminal", kind="open_terminal", label=f"Open terminal ({session})")


def raise_card(workspace, worker_id, which, *, runner=subprocess.run, routed=proxy_routed,
               manager=None) -> dict:
    """One card for this wedge episode, from the pane as it reads NOW. Types nothing."""
    from hitl.cards import choice_request
    from hitl.schema import Action
    socket, session = sup._open_tmux(workspace, worker_id)
    if not socket:
        return {"worker_id": worker_id, "outcome": "no-recorded-session"}
    runtime = worker_runtime(workspace, worker_id)
    if runtime is None:
        return {"worker_id": worker_id, "outcome": "indeterminate",
                "probe": "worker runtime unavailable"}
    text = capture(socket, session, runner)
    if text is None:
        return {"worker_id": worker_id, "outcome": "indeterminate", "probe": "pane unread"}
    manager = manager or manager_for(workspace)
    cause, via_proxy = "", False
    seat = seat_label(workspace, worker_id)
    frame = cw.raw_state_id(text)
    pane = sup.classify_pane_text(text, runtime, workspace=workspace,
                                  socket=socket, session=session)
    subject = {"source": SOURCE, "worker_id": worker_id, "session": session, "wedge": which,
               "frame": frame}
    device = {"id": session, "name": seat, "socket": str(socket)}
    if which == ps.CARD_HUMAN:
        if pane not in (ps.PANE_GATE, ps.PANE_LIMIT):
            return {"worker_id": worker_id, "outcome": "cleared", "pane": pane}
    if which == ps.CARD_HUMAN and at_limit(text, pane, runtime, workspace=workspace,
                                           socket=socket, session=session):
        from hitl import tui_gate
        # The seat monitor's card for this limit shares the guard, so one card serves both.
        subject.update(episode=tui_gate.LIMIT_EPISODE, remind=False)
        req = choice_request(
            (f"{seat} (tmux session {session}) owes work and has hit its usage limit. "
             + tui_gate.limit_unblock(session, runtime)),
            [_jump(session)], tui_gate.limit_guard(session), subject, runtime=runtime,
            title=f"{seat} · usage limit", device=device, kind="core-blocked", turn_on_action=False)
    elif which == ps.CARD_HUMAN:
        import worker_prompt_advice
        shown = seat_card(manager, session)
        if shown:
            return {"worker_id": worker_id, "outcome": "carded", "hitl_id": shown.id, "wedge": which, "shared": True}
        req = choice_request(
            (f"{worker_prompt_advice.lead(seat, text, here=False)}\n\n"
             f"{seat} (tmux session {session}) owes work and is waiting at a gate or usage limit."),
            [_jump(session)], f"{SOURCE}:{session}:human", subject, runtime=runtime,
            title=f"{seat} · needs your decision", device=device, kind="core-blocked",
            turn_on_action=False)
    elif which == ps.CARD_RESTART:
        req = choice_request(
            (f"{seat} (tmux session {session}) has hit its usage limit and owes work, and I can't wake it when the limit "
             "lifts: its session was started before it got its own folders, so it doesn't see its new inbox. "
             "A restart fixes that. The work it owes is kept and delivered again. After your press it restarts within five minutes, or, while it is working or has background work, once that has ended."),
            [Action(id=RESTART_ACTION, kind="confirmation", label="Restart this worker"), _jump(session)],
            f"{SOURCE}:{session}:restart", subject, runtime=runtime, title=f"{seat} · needs a restart",
            device=device, kind="confirmation", turn_on_action=False)
    elif which in (ps.CARD_UNDELIVERED, ps.CARD_BACKGROUND):
        background = which == ps.CARD_BACKGROUND
        if pane != ps.PANE_IDLE and not (background and pane == ps.PANE_BACKGROUND):
            return {"worker_id": worker_id, "outcome": "cleared", "pane": pane}
        if not live_owed_tasks(workspace, worker_id):
            # Owed only by sentinels whose task is archived or gone: nothing to deliver.
            return {"worker_id": worker_id, "outcome": "cleared", "pane": "no-live-task"}
        cause = sup.delivery_block(socket)
        body = [f"{seat} (tmux session {session}) owes work, its watcher is running, and its pane "
                f"has read idle at the prompt for over {int(ps.UNDELIVERED_AFTER_S // 60)} minutes: "
                "its task appears not to have been delivered."]
        if background:
            body = [f"{seat} (tmux session {session}) owes work, its watcher is running, and its pane "
                    "has listed background work (a shell or an agent) that has not moved, beside an empty prompt, for over "
                    f"{int(ps.BACKGROUND_UNDELIVERED_AFTER_S // 60)} minutes: its task may not have been "
                    "delivered, or that work may never end."]
        if cause == "pane-key-fence":
            body += ["", f"Cause: automated sends on {socket} are blocked by the pane-keys fence "
                     "(docs/codex-core.md). Once no send can still be in flight, clear it with:",
                     f"  python3 src/tmux_pane_keys.py recover {socket}",
                     "The retained tasks are typed in on the notifier's next wake."]
        else:
            body += ["", f"Cause: not identified. The {session}-watcher session logs each delivery "
                     "attempt and why it was refused."]
        subject.update(cause=[cause] if cause else [])
        req = choice_request(
            "\n".join(body), [_jump(session)],
            f"{SOURCE}:{session}:{'background' if background else 'undelivered'}:{cause or 'unknown'}",
            subject, runtime=runtime, title=f"{seat} · tasks not delivered", device=device,
            kind="core-blocked", turn_on_action=False)
    elif which == ps.CARD_FROZEN:
        if pane != ps.PANE_WORKING:
            return {"worker_id": worker_id, "outcome": "cleared", "pane": pane}
        req = choice_request(
            (f"{seat} (tmux session {session}) owes work and its screen has not changed "
             "across supervision ticks. Send Escape interrupts the turn; it is typed only "
             "if you press it, and only if the screen is still the same frozen frame."),
            [Action(id=ESCAPE_ACTION, kind="confirmation", label="Send Escape"), _jump(session)],
            f"{SOURCE}:{session}:frozen:{frame}", subject, runtime=runtime,
            title=f"{seat} · its turn looks frozen", device=device, kind="confirmation",
            turn_on_action=False)
    else:
        abn = cw.frame_abnormal(text)
        if abn is None or (which == ps.CARD_LOGIN and pane != ps.PANE_LOGGED_OUT):
            return {"worker_id": worker_id, "outcome": "cleared", "pane": pane}
        lines = cause_lines(text)
        via_proxy = runtime == "claude" and routed(socket, session) is True and (
            abn.retrying or any(n in _PROXY_CAUSES for n in abn.names))
        cause = ", ".join(abn.names)
        if which == ps.CARD_LOGIN:
            body = [f"{seat} (tmux session {session}) is logged out and its pane shows:"]
        else:
            body = [f"{seat} (tmux session {session}) owes work and its pane shows:"]
        body += [f"  {ln}" for ln in lines] + ["", f"Cause: {cause}."]
        if via_proxy:
            body += ["", "This seat is routed through the credential proxy. Restarting the proxy "
                     f"(`{PROXY_REMEDY}`, as src/restart.sh does) can clear it."]
        if which == ps.CARD_LOGIN:
            body += [f"Run /login in that session. Until then every task routed to {seat} waits: "
                     "the worker's session is not restarted, a fresh session meets the same "
                     "expired login."]
        else:
            body += ["The worker's session is not restarted: a fresh session meets the same cause."]
        subject.update(cause=list(abn.names), cause_lines=lines,
                       remedy=PROXY_REMEDY if via_proxy else None)
        actions = ([Action(id=PROXY_ACTION, kind="confirmation", label="Restart the credential proxy")]
                   if via_proxy else []) + [_jump(session)]
        req = choice_request(
            "\n".join(body), actions, f"{SOURCE}:{session}:cause:{cause}", subject,
            runtime=runtime, title=f"{seat} · {abn.kind}: {cause}", device=device,
            kind="choice" if via_proxy else "core-blocked", turn_on_action=via_proxy)
    advice = _advice(which, cause, via_proxy)
    if advice:
        import worker_prompt_advice
        req.message = f"{worker_prompt_advice.first(advice, seat)}\n\n{req.message}"
    if subject.get("episode"):
        import worker_limit_card
        made = worker_limit_card.raise_member(manager, Path(workspace), req, seat, text, text)
    elif which == ps.CARD_LOGIN and not subject.get("remedy"):      # a proxy restart is one seat's own button
        import worker_sign_in_card
        made = worker_sign_in_card.raise_member(manager, Path(workspace), req, seat)
    else:
        made = manager.create(req)
    return {"worker_id": worker_id, "outcome": "carded", "hitl_id": made.id, "wedge": which}


def _note(manager, req_id, **fields):
    with manager.store.locked():
        cur = manager.get(req_id)
        if cur is not None:
            cur.subject = {**(cur.subject or {}), **fields}
            manager.store.save(cur)


def drive_escapes(workspace, *, runner=subprocess.run, manager=None) -> dict:
    """Type Escape for each pressed frozen card whose pane still shows the frame the
    card was raised for; refuse, typing nothing, for every other."""
    from hitl.schema import STATUS_IN_PROGRESS
    manager = manager or manager_for(workspace)
    out = {}
    for r in manager.active():
        subj = r.subject or {}
        if (subj.get("source") != SOURCE or subj.get("wedge") != ps.CARD_FROZEN
                or r.status != STATUS_IN_PROGRESS or r.chosen_action != ESCAPE_ACTION):
            continue
        socket, session = (r.device or {}).get("socket"), subj.get("session")
        text = capture(socket, session, runner) if socket and session else None
        runtime = worker_runtime(workspace, subj.get("worker_id"))
        still = (runtime is not None and runtime == r.runtime
                 and text is not None and cw.raw_state_id(text) == subj.get("frame")
                 and sup.classify_pane_text(text, runtime, workspace=workspace, socket=socket,
                                            session=session) == ps.PANE_WORKING)
        if not still:
            _note(manager, r.id, refused=REFUSED_NOTE)
            manager.expire(r.id)
            out[r.id] = "refused"
            continue
        try:
            sent = runner(tmux_pane_keys.argv(socket, f"={session}:0", "Escape"),
                          capture_output=True, text=True, timeout=tmux_pane_keys.TIMEOUT_S).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            sent = False
        _note(manager, r.id, escape_sent=sent)
        (manager.resolve if sent else manager.expire)(r.id)
        out[r.id] = "sent" if sent else "failed"
    return out


def not_at_rest(workspace, worker_id, runner=None) -> "str | None":
    """What a restart of this session has to wait for, in words, None when it stands at its usage limit, or idle, with no background work."""
    if older_than_its_folders(workspace, worker_id, runner) is not True:
        return "tmux, which does not say which folders the session has"
    socket, session = sup._open_tmux(workspace, worker_id)
    run = runner or subprocess.run
    text = capture(socket, session, run, colours=True) or ""
    pam = _sibling("pool_account_move")
    if worker_runtime(workspace, worker_id) == "claude":
        why, what = pam.unsafe(text, workspace=workspace, socket=socket, session=session,
                               watcher=lambda: pam.watcher_is_monitor(workspace, worker_id, socket, session, run))
        return {pam.BUSY: "the end of its turn", pam.DIALOG: "an answer to what its screen asks",
                pam.UNREAD: "its screen, which can't be read now", pam.BACKGROUND: f"its background work ({what})"}.get(why)
    kind = sup.classify_pane_text(text, worker_runtime(workspace, worker_id), workspace=workspace, socket=socket, session=session)
    return None if kind in (ps.PANE_IDLE, ps.PANE_LIMIT) and not pam.background_work(sup.plain_text(text)) else "the end of its work"


def _waits(manager, req, what) -> str:
    """A pressed restart waits for `what` (None: no longer). After WAIT_TOLD_AFTER_S its card says so, as a new revision."""
    with manager.store.locked():
        cur = manager.get(req.id)
        subj = cur.subject
        text = subj.setdefault("restart_text", cur.message)
        since = subj.setdefault("restart_waits_since", time.time())
        if what and time.time() - since >= WAIT_TOLD_AFTER_S:
            text += f"\n\nIt still waits for {what}. If that doesn't end by itself, please look at its terminal."
        if cur.message != text:
            cur.message = text
            cur.refresh_guard(cur.guard)
        manager.store.save(cur)
    return "waiting"


def _not_restarted(workspace, manager, req, note, runner) -> str:
    """The pressed card ends as failed and says why; a new one follows where a restart is still what the worker needs."""
    with manager.store.locked():
        _note(manager, req.id, driver_note=note)
        manager.expire(req.id)
    w = req.subject.get("worker_id")
    if not sup.is_paused(workspace, w) and older_than_its_folders(workspace, w, runner):
        raise_card(workspace, w, ps.CARD_RESTART, runner=runner or subprocess.run, manager=manager)
    return "failed"


def _drive_restart(workspace, repo, manager, req, dispatch, runner) -> str:
    import detached_action as da
    w, ws = req.subject.get("worker_id"), Path(workspace)
    key = f"pool-restart:{req.id}"
    was = da.status(ws, key)
    if was.state == da.RUNNING:
        return "started"
    # NOT_NOW is the restart's own word that it touched nothing. Any other end is final: one press, one start.
    ended = was.state is not None and was.reason != NOT_NOW
    old = older_than_its_folders(workspace, w, runner)
    if old is False or was.state == da.DONE:
        with manager.store.locked():
            _note(manager, req.id, driven_settled=True)
            manager.resolve(req.id)
        return "restarted" if ended else "not-needed"
    if ended:
        return _not_restarted(workspace, manager, req, was.reason or "Not restarted, as far as I can tell: the restart was started, but nothing came back from it.", runner)
    if sup.pr.load_roster(workspace) is None:
        raise LookupError("the list of workers can't be read.")
    if w not in sup.supervised_workers(workspace) or sup.is_paused(workspace, w):
        return _not_restarted(workspace, manager, req, "Not restarted: the worker was stopped or retired before the restart began. "
                              "Once you enable it, it starts with its own folders.", runner)
    what = not_at_rest(workspace, w, runner)    # also while tmux does not answer: the next sweep decides
    if what:
        return _waits(manager, req, what)
    if req.subject.get("restart_text"):
        _waits(manager, req, None)
    da.begin(ws, key)                           # before the start: a sweep that stops here can't start a second one
    try:
        out = dispatch(workspace, repo, w, key=key, at_rest=True)
    except Exception:
        da.report(ws, key, da.FAILED, reason=NOT_NOW)
        raise
    if out.get("result") != "dispatched":
        why = f"Not restarted: {out.get('why') or 'it could not be started'}."
        da.report(ws, key, da.FAILED, reason=why)
        return _not_restarted(workspace, manager, req, why, runner)
    return "started"


def drive_restarts(workspace, repo, *, runner=None, dispatch=None, manager=None) -> dict:
    """Restart each worker whose card was pressed, once and only at rest, by the owner's own `retry` (owed work kept).
    The card stays in progress until the restart has reported, so its end is always told on it."""
    from hitl.schema import STATUS_IN_PROGRESS
    manager = manager or manager_for(workspace)
    out = {}
    for r in manager.active():
        subj = r.subject or {}
        if (subj.get("source") != SOURCE or subj.get("wedge") != ps.CARD_RESTART
                or r.status != STATUS_IN_PROGRESS or r.chosen_action != RESTART_ACTION):
            continue
        try:
            dispatch = dispatch or _sibling("pool_manage").dispatch_retry
            out[r.id] = _drive_restart(workspace, repo, manager, r, dispatch, runner)
            if subj.get("restart_errors") and out[r.id] in ("waiting", "started"):
                _note(manager, r.id, restart_errors=0)      # only tries that fail in a row count
        except Exception as e:  # noqa: BLE001 - one card of the sweep: the rest still runs, and it is tried again
            out[r.id] = f"error: {type(e).__name__}"
            try:
                tries = int(subj.get("restart_errors") or 0) + 1
                _note(manager, r.id, restart_errors=tries)
                if tries >= RESTART_TRIES:
                    out[r.id] = _not_restarted(workspace, manager, r, f"Not restarted: {e or type(e).__name__}", runner)
            except Exception:  # noqa: BLE001 - the store itself fails: the next sweep comes back to it
                pass
    return out


def card_worker(req) -> "str | None":
    """The worker a blocked card is about: a pool card names it; the session monitor's card names only its session."""
    subj = req.subject or {}
    if subj.get("source") == SOURCE:
        return subj.get("worker_id")
    prefix, session = sup.wi.tmux_session_name(""), str(subj.get("session") or "")
    return session[len(prefix):] or None if req.kind in ("core-blocked", "auth") and session.startswith(prefix) else None


def nothing_left(workspace, req, runner=None) -> bool:
    """The card's worker has no session any more and owes no work, so nothing is blocked and no pane can ever
    clear the card. False whenever tmux, the worker's folders or its id can't be read: that proves nothing."""
    w = card_worker(req)
    if not w:
        return False
    try:
        socket = sup.run_socket(workspace, w) or (req.device or {}).get("socket")
        name = (req.subject or {}).get("session") or sup.wi.tmux_session_name(w)
        kw = {"runner": runner} if runner else {}
        return (bool(socket) and _sibling("spawn_worker").session_state(name, socket, **kw) == "absent"
                and sup.work_outstanding(workspace, w) is False)
    except Exception:  # noqa: BLE001 - whatever could not be read proves nothing
        return False


def resolve_cleared(workspace, worker_ids, *, manager=None, wedges=None, observations=None, recovered=None,
                    runner=None) -> list:
    """Close the pending cards of seats that are no longer wedged, and of seats still
    wedged whose card is not the one their pane asks for now (`wedges`: worker ->
    that card). Pressed proxy cause cards require positive recovery evidence
    (`recovered`, defaulting to `worker_ids`); Escape stays with `drive_escapes`.
    A usage-limit card stays while `limit_holds`: an unwedged seat may still be limited.
    A pending card whose worker has no session and owes nothing closes whatever it says (`nothing_left`)."""
    from hitl.schema import STATUS_IN_PROGRESS
    manager = manager or manager_for(workspace)
    wedges = wedges or {}
    recovered = worker_ids if recovered is None else recovered
    closed = []
    for r in manager.active():
        subj = r.subject or {}
        w = subj.get("worker_id")
        if subj.get("source") == SOURCE and subj.get("wedge") in ps.ESCALATION_CARDS:
            continue                                # pool_stuck_cards closes its own
        # A worker in either list has a session: this sweep read its pane.
        if (r.status != STATUS_IN_PROGRESS and card_worker(r) not in {*worker_ids, *wedges}
                and nothing_left(workspace, r, runner)):
            manager.cancel(r.id)        # not resolved: that tells the owner the work went on
            closed.append(r.id)
            continue
        if subj.get("source") == SOURCE and subj.get("wedge") == ps.CARD_RESTART:
            # Its pane says nothing about it: it closes once the session has the worker's own inbox, however it got there.
            if r.status != STATUS_IN_PROGRESS and older_than_its_folders(workspace, w, runner) is False:
                manager.resolve(r.id)
                closed.append(r.id)
            continue
        if subj.get("wedge") == ps.CARD_HUMAN and observations is not None:
            o = observations.get(w, {})
            if (o.get("paused") or o.get("session_alive") is not True
                    or o.get("pane") in (None, ps.PANE_UNKNOWN)
                    or (o.get("pane") in (ps.PANE_GATE, ps.PANE_LIMIT)
                        and o.get("work_outstanding") is None)):
                continue
        # The HITL guard can deduplicate a login request onto its older cause card.
        legacy_login = (wedges.get(w) == ps.CARD_LOGIN and subj.get("wedge") == ps.CARD_CAUSE
                        and isinstance(subj.get("cause"), list) and "needs-login" in subj["cause"])
        stale = w in worker_ids or (w in wedges and not ps.same_episode(subj.get("wedge"), wedges[w])
                                   and not legacy_login)
        cleared_proxy = (w in worker_ids and w in recovered
                         and subj.get("wedge") == ps.CARD_CAUSE
                         and r.chosen_action == PROXY_ACTION)
        if (subj.get("source") == SOURCE and stale
                and (r.status != STATUS_IN_PROGRESS or cleared_proxy)
                and not limit_holds(workspace, r, w, runner,
                                    ((observations or {}).get(w) or {}).get("work_outstanding"))):
            manager.resolve(r.id)
            closed.append(r.id)
    import worker_limit_card
    import worker_sign_in_card
    worker_sign_in_card.sync(manager)
    worker_limit_card.sync(manager)         # also after a monitor that stopped between its record and the card
    return closed
