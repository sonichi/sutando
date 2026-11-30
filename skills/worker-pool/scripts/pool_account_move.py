#!/usr/bin/env python3
"""Move every Claude session on the core's sign-in folder onto the account that folder is signed in to now.

A running Claude Code session keeps the sign-in it started with, so a new sign-in in the shared folder
reaches a session only when it restarts. One pass compares, for the core and each Claude worker that
launched from the core's folder, the account it was launched with (core_limit_hold's launch record) with
the folder's account now. Codex workers and workers on a folder of their own are never touched.

A worker on the old account moves (the pool's own `retry --account-move safe`, the same conversation
resumed) only at a safe moment: parked at a usage limit, or idle at its prompt with no background work.
A busy one, or one with background work (shells, monitors, agents), waits and is looked at again on the
next pass; the card offers "Move now" for it, the owner's choice to end that work. The core is never
restarted here: its own switch path (the account card, the desktop) restarts it, and this pass only
shows where it is.

One HITL card per new account names every session ("on the new account ✓", "waiting (…)", "still on the
old account until it restarts"); each change is a new revision of that one card, which the projector
edits in place. Nothing says a session is on the new account before its launch record says so.

    python3 pool_account_move.py [--workspace WS] [--repo REPO] pass
    python3 pool_account_move.py [--workspace WS] [--repo REPO] follow [--for S] [--every S]

`pass` runs once (the pool's sweep runs it every tick); `follow` repeats it until no card is open or the
time is up (the account card starts it after a switch). One JSON line; digests only, never an address.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
for _p in (str(_HERE), str(_REPO / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pool_remedy as rem  # noqa: E402

sup, wi, wc, ps = rem.sup, rem.wi, rem.wc, rem.ps

SOURCE = "account-move"
CHECK, MOVE = "check", "move_now:"
# A move asked for is not asked again this soon (the restart and its launch record take that long).
MOVE_AGAIN_S = 600.0
MOVE_TRIES = 3
WAIT_REMIND_S = 30 * 60.0
CARD_GIVE_UP_S = 24 * 3600.0
FOLLOW_FOR_S, FOLLOW_EVERY_S = 45 * 60.0, 60.0
LABEL_MAX = 40

ON_NEW, MOVING, OLD, UNKNOWN, NOT_RUNNING, FAILED = "on-new", "moving", "old", "unknown", "not-running", "failed"
BUSY, BACKGROUND, DIALOG, UNREAD = "busy", "background", "dialog", "unread"
WAITING = (BUSY, BACKGROUND, DIALOG, UNREAD)
# Claude Code's footer counts of work it runs beside the turn ("· 3 shells, 2 monitors", "← 2 agents").
_BACKGROUND = re.compile(r"\b(\d+)\s+(background tasks?|local agents?|agents?|shells?|monitors?)\b")


def background_work(plain: str) -> str:
    """What the pane's footer says runs in the background ("2 shells, 1 agent"), "" for nothing.
    Only the lines below the last prompt row are read, so the conversation above never counts."""
    lines = plain.splitlines()
    last = max((i for i, ln in enumerate(lines) if ln.lstrip().startswith("❯")), default=-1)
    found = [f"{n} {what}" for n, what in _BACKGROUND.findall("\n".join(lines[last + 1:])) if int(n) > 0]
    if not found and wc.BACKGROUND_AGENT_ROW.search(plain):
        found = ["an agent"]
    return ", ".join(found)


def parked(text: str) -> bool:
    """The pane waits on a usage limit and nothing else: the wait banner, or the CLI's limit menu."""
    gate = sup.pane_gate
    plain = sup.plain_text(text) if text else ""
    return bool(text.strip()) and not sup.cw.frame_working(plain) and (
        gate.limit_holds(text, gate.CLAUDE) or gate.is_usage_limit("selection", plain))


def unsafe(text: str, *, workspace=None, socket=None, session=None) -> tuple:
    """(why, detail): why this pane is not a safe moment to restart its session, ("", "") when it is.
    Safe is parked at a usage limit, or idle at the prompt with nothing running in the background."""
    if not text or not text.strip():
        return UNREAD, ""
    if parked(text):
        return "", ""
    plain = sup.plain_text(text)
    kind = sup.classify_pane_text(text, "claude", workspace=workspace, socket=socket, session=session)
    if kind == ps.PANE_WORKING or sup.cw.frame_working(plain):
        return BUSY, ""
    if kind != ps.PANE_IDLE:
        return DIALOG, ""
    bg = background_work(plain)
    return (BACKGROUND, bg) if bg else ("", "")


def _same(a, b) -> bool:
    return bool(a and b) and os.path.realpath(a) == os.path.realpath(b)


def shares_folder(workspace, wid: str, session: str) -> bool:
    """Whether the worker's run in `session` was launched from the core's Claude folder; a run with no
    launch record shares it unless the worker has a folder of its own."""
    import core_limit_hold as clh
    import worker_claude_folder
    core, launched = clh.launch_config_dir(), clh.launch_folder(workspace, session)
    if launched:
        return _same(launched, core)
    try:
        return bool(core) and not worker_claude_folder.folder(core, wid).is_dir()
    except ValueError:
        return False


def core_runs_claude() -> bool:
    try:
        from sutando_config import resolve_core_runtime
        return resolve_core_runtime() != "codex"
    except Exception:  # noqa: BLE001 - the launcher's default runtime
        return True


def capture(socket, session, runner) -> str:
    try:
        done = runner(["tmux", "-S", str(socket), "capture-pane", "-e", "-p", "-J", "-t", f"={session}:0"],
                      capture_output=True, text=True, timeout=10)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""
    return done.stdout if done.returncode == 0 else ""


def _workers(workspace) -> dict:
    roster = sup.pr.load_roster(workspace) or {}
    return {w: r for w, r in (roster.get("workers") or {}).items()
            if isinstance(r, dict) and w != sup.pr.CORE}


def look(workspace, to: str, runner=subprocess.run) -> dict:
    """{"core": status, "workers": {wid: {status, label, why, detail}}} for the sessions on the core's
    folder. Read only."""
    import core_limit_hold as clh
    core = clh.running_account(workspace) or UNKNOWN if core_runs_claude() else None
    out = {"core": core if core in (None, UNKNOWN) else ON_NEW if core == to else OLD, "workers": {}}
    for wid, row in sorted(_workers(workspace).items()):
        if (row.get("runtime") or "claude") != "claude" or row.get("state") == "retired":
            continue
        socket, session = sup._open_tmux(workspace, wid)
        if not shares_folder(workspace, wid, session):
            continue
        entry = {"label": sup.pr.display_label(row, wid)[:LABEL_MAX], "why": "", "detail": ""}
        launched = clh.running_account(workspace, session)
        state = rem.sw.session_state(session, socket, runner=runner) if socket else "absent"
        if sup.is_paused(workspace, wid) or state == "absent":
            entry["status"] = NOT_RUNNING
        elif not launched:
            entry["status"] = UNKNOWN
        elif launched == to:
            entry["status"] = ON_NEW
        elif state != "exists":  # tmux could not answer: it may be running, so it waits
            entry.update(status=OLD, why=UNREAD)
        else:
            why, detail = unsafe(capture(socket, session, runner), workspace=workspace, socket=socket,
                                 session=session)
            entry.update(status=OLD, why=why, detail=detail)
        out["workers"][wid] = entry
    return out


# ── the card ──────────────────────────────────────────────────────────────────────────────────────

def line(name: str, status: str, why: str = "", detail: str = "") -> str:
    if status == ON_NEW:
        return f"{name}: on the new account ✓"
    if status == MOVING:
        return f"{name}: restarting into the same conversation; still on the old account until it is back"
    if status == NOT_RUNNING:
        return f"{name}: not running; it signs in from the folder when it starts"
    if status == UNKNOWN:
        return f"{name}: its account was not recorded at launch; it moves at its next restart"
    if status == FAILED:
        return f"{name}: still on the old account; {MOVE_TRIES} restarts did not move it"
    if why == BUSY:
        return f"{name}: waiting (busy): still on the old account until its turn ends"
    if why == BACKGROUND:
        return (f"{name}: waiting (background work: {detail}): still on the old account. "
                "Move now ends that work.")
    if why in (DIALOG, UNREAD):
        return f"{name}: waiting (its screen shows something other than the prompt): still on the old account"
    return f"{name}: still on the old account until it restarts"


def render(state: dict) -> tuple:
    """(message, actions) of the card for `state` (the card's subject)."""
    rows = [] if state.get("core") is None else [
        "The core: " + {ON_NEW: "on the new account ✓", UNKNOWN: "its account was not recorded at launch"}
        .get(state["core"], "still on the old account until it restarts")]
    actions = []
    for wid, w in sorted(state["workers"].items(), key=lambda kv: kv[1]["label"]):
        rows.append(line(w["label"], w["status"], w.get("why", ""), w.get("detail", "")))
        if w["status"] in (OLD, FAILED) and (w["status"] == FAILED or w.get("why")):
            actions.append({"id": MOVE + wid, "label": f"Move {w['label']} now"[:LABEL_MAX + 9],
                            "kind": "confirmation"})
    head = ("The sign-in folder these sessions share is now on another account. A session moves to it "
            "only when it restarts; a worker restarts by itself once its turn and background work have ended.")
    actions.append({"id": CHECK, "label": "Check again", "kind": "confirmation"})
    return head + "\n\n" + "\n".join(rows), actions


def settled(state: dict) -> bool:
    return state.get("core") != OLD and all(w["status"] in (ON_NEW, NOT_RUNNING, UNKNOWN)
                                        for w in state["workers"].values())


def _card(manager, to: str):
    """(the open card for `to`, the open cards for any other account)."""
    mine, others = None, []
    for r in manager.active():
        if (r.subject or {}).get("source") == SOURCE:
            if (r.subject or {}).get("to") == to and mine is None:
                mine = r
            else:
                others.append(r)
    return mine, others


def _set(manager, req, message: str, actions: list, subject: dict, reopen: bool) -> None:
    """The card's new words and buttons as one revision (the projector edits its one message)."""
    from hitl.cards import as_action

    def patch(r):
        r.message, r.actions, r.subject = message, [as_action(a) for a in actions], subject
    if reopen:
        manager.reopen(req.id, patch)
    else:
        with manager.store.locked():
            cur = manager.get(req.id)
            if cur is not None and not cur.terminal:
                patch(cur)
                manager.store.save(cur)


# ── one pass ──────────────────────────────────────────────────────────────────────────────────────

def _dispatch(workspace, repo, wid: str, mode: str, popen) -> bool:
    import pool_manage
    try:
        return pool_manage.dispatch_retry(workspace, repo, wid, popen=popen,
                                          account_move=mode).get("result") == "dispatched"
    except Exception:  # noqa: BLE001 - not started: the next pass looks again
        return False


def _remind(workspace, waiting: list) -> bool:
    from local_record import write_text_whole
    from proactive_routing import proactive_filename
    names = ", ".join(waiting)
    line_ = (f"Still on the old account after {int(WAIT_REMIND_S // 60)} minutes: {names}. Each waits for its "
             "work to finish; the \"Moving sessions to the new account\" card has a Move now button for each.")
    try:
        write_text_whole(Path(workspace) / "results" / proactive_filename(f"account-move-{int(time.time() * 1000)}"),
                         f"[dm-only]\n{line_}\n")
        return True
    except OSError:
        return False


def run_pass(workspace, repo, *, runner=subprocess.run, popen=subprocess.Popen, now=None, manager=None) -> dict:
    """Look at every session on the core's folder, move the workers that are at a safe moment, act on a
    pressed "Move now", and bring the one card up to date. Nothing is restarted when the folder's account
    cannot be read."""
    import core_limit_hold as clh
    from hitl.cards import choice_request, manager_for
    from hitl.schema import STATUS_IN_PROGRESS
    now = time.time() if now is None else now
    workspace = Path(workspace)
    if rem.suspension(workspace):
        return {"result": "suspended"}
    to = clh.account_fingerprint(clh.launch_config_dir())
    if not to:
        return {"result": "unread"}
    manager = manager or manager_for(workspace)
    card, others = _card(manager, to)
    for old in others:  # the folder moved on again: that card's account is not the one to move to
        manager.cancel(old.id)
    seen = look(workspace, to, runner)
    if card is None and settled(seen):
        return {"result": "settled", "to": to}
    subj = dict(card.subject) if card is not None else {"source": SOURCE, "to": to, "started": now}
    tries, asked, since = (dict(subj.get(k) or {}) for k in ("tries", "asked", "since"))
    pressed = card.chosen_action if card is not None and card.status == STATUS_IN_PROGRESS else None
    moved = []
    for wid, w in seen["workers"].items():
        if w["status"] != OLD:
            for d in (asked, since):
                d.pop(wid, None)
            continue
        since.setdefault(wid, now)
        if now - float(asked.get(wid) or 0) < MOVE_AGAIN_S:
            w["status"] = MOVING
            continue
        force = pressed == MOVE + wid
        if not force and int(tries.get(wid) or 0) >= MOVE_TRIES:
            w["status"] = FAILED
            continue
        if (force or not w["why"]) and _dispatch(workspace, repo, wid, "now" if force else "safe", popen):
            tries[wid] = int(tries.get(wid) or 0) + (0 if force else 1)
            asked[wid] = now
            w["status"] = MOVING
            moved.append(wid)
    state = {**subj, "core": seen["core"], "workers": seen["workers"], "tries": tries, "asked": asked,
             "since": since}
    message, actions = render(state)
    if card is None:
        req = choice_request(message, actions, f"{SOURCE}:{to}", state, runtime="claude",
                             title="Moving sessions to the new account", turn_on_action=False)
        card = manager.create(req)
        return {"result": "carded", "to": to, "moved": moved, "hitl_id": card.id}
    done = settled(state) or now - float(subj.get("started") or now) >= CARD_GIVE_UP_S
    waiting = [w["label"] for wid, w in state["workers"].items()
               if w["status"] in (OLD, FAILED) and now - float(since.get(wid) or now) >= WAIT_REMIND_S]
    if waiting and not subj.get("reminded") and not done:
        state["reminded"] = _remind(workspace, waiting)
    if done and not settled(state):
        message += "\n\nI stopped tracking this; a session still on the old account moves at its next restart."
    if pressed is not None or message != card.message or [a.id for a in card.actions] != [a["id"] for a in actions]:
        _set(manager, card, message, actions, state, reopen=pressed is not None or not done)
    elif state != card.subject:
        _set(manager, card, card.message, actions, state, reopen=False)
    if done:
        manager.resolve(card.id)
    return {"result": "closed" if done else "updated", "to": to, "moved": moved, "hitl_id": card.id}


def follow(workspace, repo, *, for_s=FOLLOW_FOR_S, every_s=FOLLOW_EVERY_S, sleep=time.sleep, clock=time.time,
           **kw) -> dict:
    """`run_pass` every `every_s` until no card is open or `for_s` has passed."""
    start, out = clock(), {}
    while True:
        out = run_pass(workspace, repo, now=clock(), **kw)
        if out.get("result") in ("settled", "closed", "unread", "suspended") or clock() - start >= for_s:
            return out
        sleep(every_s)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--workspace", default=None)
    p.add_argument("--repo", default=str(_REPO))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pass")
    f = sub.add_parser("follow")
    f.add_argument("--for", dest="for_s", type=float, default=FOLLOW_FOR_S)
    f.add_argument("--every", type=float, default=FOLLOW_EVERY_S)
    a = p.parse_args(argv)
    from workspace_default import resolve_workspace
    ws = Path(a.workspace) if a.workspace else Path(resolve_workspace())
    try:
        out = (run_pass(ws, a.repo) if a.cmd == "pass"
               else follow(ws, a.repo, for_s=a.for_s, every_s=max(a.every, 5.0)))
    except (OSError, ValueError) as e:
        out = {"result": "failed", "why": type(e).__name__}
    print(json.dumps(out, sort_keys=True))
    return 1 if out.get("result") == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
