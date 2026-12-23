#!/usr/bin/env python3
"""agent-glance: the one owner of a glance record and of the event built from it (docs/agent-glance.md).

A record is one Claude Code session's facts, folded from its hook payloads: `apply` reads an event,
`ask` opens a question, `answer` and `take` carry one answer to the hook that waits for it. Every
write goes through `update`, under the record's lock. The screen is copied, never read for facts; the
one use of it is to withdraw a question whose dialog is already gone (`dialog_gone`).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Callable, List, Optional, Tuple

MANIFEST = Path(__file__).resolve().parents[1] / "manifest.json"
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

from atomic_replace import replace_snapshot
from file_lock import locked_file
from skill_config import enabled

VERSION = 1
# The first Claude Code whose hooks say that a turn was interrupted; before it "working" can be stale.
MIN_CLAUDE = (2, 1, 335)
HEADLINE_MAX, DETAIL_MAX, MESSAGE_MAX = 280, 2000, 4000
ASKS_MAX, OPTIONS_MAX = 4, 16
LINES_MAX, LINE_MAX, CALLS_MAX = 12, 400, 64
KEEP_S = 24 * 3600
NOTIFIED = {"permission_prompt", "elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"}
# Background work that wakes the agent by itself; a dev server or a monitor may never end.
WAKES = {"subagent", "workflow", "teammate"}
SHOWN = {"\n", "\t"}

SAID = {
    "sent": "Sent. The agent has not confirmed it.",
    "applied": "Confirmed: the agent's own report shows your answer took effect.",
    "not_applied": "Your answer was not used: the question was settled in the terminal first.",
    "gone": "That question is already closed, so nothing was sent.",
    "answered": "That question already has another answer, so nothing was sent.",
    "terminal": "This question can only be answered in the terminal, so nothing was sent.",
    "invalid": "That is not one of the choices, so nothing was sent.",
}


def glance_enabled() -> bool:
    return enabled("AGENT_GLANCE_ENABLED", MANIFEST)


def answers_enabled() -> bool:
    return glance_enabled() and enabled("AGENT_GLANCE_ANSWERS", MANIFEST)


# ---------- the store ----------

def directory(workspace: Optional[Path] = None) -> Path:
    if workspace is None:
        from workspace_default import resolve_workspace
        workspace = Path(resolve_workspace(migrate=False))
    return Path(workspace) / "state" / "agent-glance"


def record_path(root: Path, session: str) -> Path:
    return Path(root) / (hashlib.sha256(session.encode()).hexdigest()[:24] + ".json")


def load(path: Path) -> Optional[dict]:
    try:
        rec = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and rec.get("v") == VERSION else None


def new_record(session: str, now: float) -> dict:
    return {"v": VERSION, "agent": "a-" + secrets.token_hex(8), "session": session, "seq": 0,
            "claude": None, "pid": None, "pane": None, "base": "ready", "since": now, "updated": now,
            "why": None, "headline": None, "message": None, "calls": [], "questions": [],
            "terminal_wait": False, "answer": None}


def update(path: Path, change: Callable[[dict], object], *, session: str = "",
           now: Optional[float] = None) -> object:
    """Run `change` on the record under its lock and publish it; None when there is no record to change
    and no `session` to start one for."""
    path, now = Path(path), time.time() if now is None else now
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with locked_file(path.with_suffix(".lock"), create_mode=0o600):
        rec = load(path)
        if rec is None:
            if not session:
                return None
            rec = new_record(session, now)
        before = state_of(rec)
        out = change(rec)
        if state_of(rec) != before:
            rec["since"] = now
        rec["seq"] += 1
        rec["updated"] = now
        tmp = path.with_name(f".{path.stem}.{os.getpid()}.{secrets.token_hex(3)}.tmp")
        try:
            fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(rec, fh, ensure_ascii=False)
            replace_snapshot(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return out


def forget(path: Path) -> None:
    for p in (Path(path), Path(path).with_suffix(".lock")):
        p.unlink(missing_ok=True)


def tidy(root: Path, keep: Path, now: float) -> None:
    """Drop what `keep`'s session replaced (in its process, or ended in its pane) and records that ended long ago."""
    mine = load(keep) or {}
    for path in Path(root).glob("*.json"):
        rec = load(path)
        if path == Path(keep) or rec is None:
            continue
        ended = not alive(rec["pid"]) and (now - rec["updated"] > KEEP_S or (mine.get("pane") and rec["pane"] == mine["pane"]))
        if ended or (mine.get("pid") and rec["pid"] == mine["pid"]):
            forget(path)


# ---------- text ----------

def visible(text: str) -> bool:
    """False when `text` holds a character a person cannot see, so what they read is not what would run."""
    return not any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Zl", "Zp") and c not in SHOWN for c in text)


def one_line(text: str, longest: int) -> Tuple[str, bool]:
    kept = "".join(" " if c.isspace() else c for c in str(text) if c.isspace() or visible(c))
    kept = " ".join(kept.split())
    if len(kept) <= longest:
        return kept, False
    cut = kept[:longest - 1]
    return (cut[:cut.rfind(" ")] if " " in cut[longest // 2:] else cut).rstrip() + "…", True


def headline(text: str, by: str) -> Optional[dict]:
    """The first paragraph of prose in `text`, in its own words, cut only at the end."""
    prose = re.sub(r"```.*?(?:```|\Z)", "", str(text), flags=re.S)
    for part in re.split(r"\n\s*\n", prose):
        line, clipped = one_line(part, HEADLINE_MAX)
        if line:
            return {"text": line, "by": by, "clipped": clipped}
    return None


# ---------- questions ----------

def _permission(tool: str, given: dict) -> dict:
    if tool == "Bash" and isinstance(given.get("command"), str) and set(given) <= {"command", "description", "timeout"}:
        detail = given["command"]
    else:
        detail = json.dumps(given, ensure_ascii=False, indent=1)
    about = given.get("description")
    return {"kind": "permission", "tool": one_line(tool, 80)[0], "detail": detail,
            "about": one_line(about, 200)[0] if isinstance(about, str) else None,
            "asks": [{"text": "Do you want to allow this?", "pick": "one", "options": [
                {"id": "allow", "label": "Yes"},
                {"id": "deny", "label": "No, and stop"}]}]}


def _choice(given: dict) -> Optional[dict]:
    asks = []
    try:
        for q in given["questions"]:
            asks.append({"text": q["question"], "pick": "many" if q.get("multiSelect") else "one", "options": [
                {"id": str(n), "label": o["label"], "about": o.get("description")}
                for n, o in enumerate(q["options"], 1)]})
        words = [a["text"] for a in asks]
        texts = words + [o["label"] for a in asks for o in a["options"]]
        if not asks or not all(isinstance(t, str) and t.strip() for t in texts):
            return None
        # Claude Code matches an answer by the question's words and the label's, so both must be unique.
        if len(set(words)) != len(words) or any(
                len({o["label"] for o in a["options"]}) != len(a["options"]) or len(a["options"]) < 2 for a in asks):
            return None
        if not all(isinstance(o["about"], (str, type(None))) for a in asks for o in a["options"]):
            return None
    except (KeyError, TypeError, AttributeError):
        return None
    return {"kind": "choice", "asks": asks}


def _seen_whole(shown: dict) -> Optional[str]:
    """Why a person could not see all of what they would approve, or None."""
    text = json.dumps(shown, ensure_ascii=False)
    parts = [shown.get("detail") or "", shown.get("tool") or ""]
    for a in shown["asks"]:
        parts += [a["text"], *(str(o.get(k) or "") for o in a["options"] for k in ("label", "about"))]
    if (len(text) > 4 * DETAIL_MAX or max(map(len, parts)) > DETAIL_MAX or len(shown["asks"]) > ASKS_MAX
            or any(len(a["options"]) > OPTIONS_MAX for a in shown["asks"])):
        return "too_long"
    return None if all(map(visible, parts)) else "hidden_characters"


def ask(rec: dict, payload: dict, now: float, *, waiter: Optional[int]) -> dict:
    """Open the question a PermissionRequest carries. `waiter` is the hook process that will take the
    answer; None when answering is switched off."""
    tool, given = str(payload.get("tool_name") or ""), payload.get("tool_input")
    given = given if isinstance(given, dict) else {}
    agent, sha = payload.get("agent_id"), _sha(given)
    shown = None
    if tool == "AskUserQuestion":
        shown = _choice(given)
    elif tool and tool != "ExitPlanMode":
        shown = _permission(tool, given)
    # Claude Code keeps a background subagent's dialog off the screen until the hook returns, so none waits for it.
    late = "subagent" if agent else None if waiter else "answers_off"
    why = "not_readable" if shown is None else _seen_whole(shown) or late
    if why in ("too_long", "hidden_characters", "not_readable"):
        shown = None  # part of a question is a guess at the rest
    # PermissionRequest can omit the call id. Concurrent identical commands then have no safe tie-breaker.
    claimed = {q["call"] for q in rec["questions"] if q["agent"] == agent}
    matches = [c["id"] for c in rec["calls"] if (c["agent"], c["tool"], c["sha"]) == (agent, tool, sha)
               and isinstance(c["id"], str) and c["id"] and c["id"] not in claimed
               and ("tool_use_id" not in payload or payload["tool_use_id"] == c["id"])]
    call = matches[0] if len(matches) == 1 else None
    q = {"id": "q-" + secrets.token_hex(12), "asked": now, "agent": agent, "call": call,
         "from": (one_line(payload["agent_type"], 60)[0] or None) if agent and payload.get("agent_type") else None,
         "shown": shown, "why_not": why, "waiter": None if why else waiter, "given": None}
    rec["questions"].append(q)
    return q


def _sha(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _labels(q: dict, picks: List[List[str]]) -> List[List[str]]:
    return [[o["label"] for o in a["options"] if o["id"] in chosen] for a, chosen in zip(q["shown"]["asks"], picks)]


def valid_picks(q: dict, picks) -> bool:
    asks = (q["shown"] or {}).get("asks") or []
    if not isinstance(picks, list) or len(picks) != len(asks):
        return False
    for a, chosen in zip(asks, picks):
        ids = {o["id"] for o in a["options"]}
        if not isinstance(chosen, list) or not chosen or not all(isinstance(c, str) and c in ids for c in chosen):
            return False
        if len(set(chosen)) != len(chosen) or (a["pick"] == "one" and len(chosen) != 1):
            return False
    return True


def answer(rec: dict, question: str, picks, now: float) -> str:
    """Leave one answer for the hook that asked. Returns a key of SAID."""
    q = next((x for x in rec["questions"] if x["id"] == question), None)
    if q is None:
        done = rec["answer"]
        return done["state"] if done and done["question"] == question and done["picks"] == picks else "gone"
    if q["given"]:
        return "sent" if q["given"]["picks"] == picks else "answered"
    if not alive(q["waiter"]):
        return "terminal"
    if not valid_picks(q, picks):
        return "invalid"
    q["given"] = {"picks": picks, "at": now, "handed": False}
    rec["answer"] = {"question": question, "picks": picks, "labels": _labels(q, picks), "at": now, "state": "sent"}
    return "sent"


def take(rec: dict, question: str) -> Optional[List[List[str]]]:
    """The picks, once, for the waiting hook; None when the question closed first."""
    q = next((x for x in rec["questions"] if x["id"] == question), None)
    if q is None or not q["given"] or q["given"]["handed"]:
        return None
    q["given"]["handed"] = True
    return q["given"]["picks"]


def decision(q: dict, picks: List[List[str]], tool_input: dict) -> dict:
    """The PermissionRequest decision Claude Code documents for these picks."""
    if q["shown"]["kind"] == "choice":
        answers = {a["text"]: ", ".join(labels) for a, labels in zip(q["shown"]["asks"], _labels(q, picks))}
        return {"behavior": "allow", "updatedInput": {**tool_input, "answers": answers}}
    if picks == [["allow"]]:
        return {"behavior": "allow"}
    return {"behavior": "deny", "message": "The owner said no.", "interrupt": True}


def ruling(q: dict, event: str, payload: dict, named: bool, alone: bool) -> Optional[str]:
    """What this event proves of the answer given to `q`: "applied", "not_applied", or None for nothing.

    `named`: the event names the question's own tool call. `alone`: no other question of the main agent was open.
    """
    picks, kind = q["given"]["picks"], q["shown"]["kind"]
    if not q["given"]["handed"]:
        return "not_applied"  # the question closed before the hook took the answer
    if named and event in ("PostToolUse", "PostToolBatch"):
        if kind == "permission":
            return "applied" if picks == [["allow"]] else "not_applied"
        response = payload.get("tool_response") if event == "PostToolUse" else None
        got = response.get("answers") if isinstance(response, dict) else None
        if not isinstance(got, dict):
            return None
        want = {a["text"]: ", ".join(x) for a, x in zip(q["shown"]["asks"], _labels(q, picks))}
        return "applied" if got == want else "not_applied"
    # An Interrupt names no call, so it speaks of a question only when that was the main agent's one.
    if event == "Interrupt" and payload.get("reason") == "permission_denied" and alone and not q["agent"]:
        return "applied" if picks == [["deny"]] else "not_applied"
    return None


def _close(rec: dict, which: Callable[[dict], bool], event: str, payload: dict, named=frozenset()) -> None:
    """Drop the matching questions. A given answer stays `sent` unless this event proves more (`ruling`)."""
    alone = sum(1 for q in rec["questions"] if not q["agent"]) == 1
    kept = []
    for q in rec["questions"]:
        if not which(q):
            kept.append(q)
            continue
        done = rec["answer"]
        if q["given"] and done and done["question"] == q["id"]:
            done["state"] = ruling(q, event, payload, q["call"] in named, alone) or done["state"]
    rec["questions"] = kept


def withdraw(rec: dict, question: str) -> bool:
    """Close a question the terminal has already settled, unless an answer is on its way."""
    q = next((x for x in rec["questions"] if x["id"] == question), None)
    if q is None or q["given"]:
        return False
    rec["questions"].remove(q)
    rec["base"] = "working"
    return True


# ---------- hook events ----------

def apply(rec: dict, payload: dict, now: float) -> None:
    """Fold one hook payload into the record. A subagent's events only open and close its own calls."""
    event, agent = payload.get("hook_event_name"), payload.get("agent_id")
    main = not agent
    if event == "Notification":
        if payload.get("notification_type") in NOTIFIED and not rec["questions"]:
            rec["terminal_wait"] = True
        return
    if event == "MessageDisplay":
        if main:
            _said(rec, payload)
        return
    if event == "Elicitation":
        rec["terminal_wait"] = True
        return
    if event == "SessionStart":
        if payload.get("source") != "compact":
            rec.update(base="ready", why=None, calls=[], questions=[], terminal_wait=False)
        return
    if event == "SessionEnd":
        rec.update(base="offline", why="ended", calls=[], questions=[], terminal_wait=False)
        return
    rec["terminal_wait"] = False
    if event == "PreToolUse":
        rec["calls"] = (rec["calls"] + [{"id": payload.get("tool_use_id"), "agent": agent,
                                         "tool": payload.get("tool_name"), "sha": _sha(payload.get("tool_input"))}]
                        )[-CALLS_MAX:]
        if main:
            _working(rec)
    elif event in ("PostToolUse", "PostToolBatch"):
        ended = {payload.get("tool_use_id")} if event == "PostToolUse" else {
            c.get("tool_use_id") for c in payload.get("tool_calls") or [] if isinstance(c, dict)}
        ended.discard(None)
        _close(rec, lambda q: q["agent"] == agent and (q["call"] in ended or event == "PostToolBatch"), event, payload,
               named=ended)
        rec["calls"] = [c for c in rec["calls"] if c["agent"] != agent or c["id"] not in ended]
        if main:
            _working(rec)
    elif event == "SubagentStop":
        _close(rec, lambda q: q["agent"] == agent, event, payload)
        rec["calls"] = [c for c in rec["calls"] if c["agent"] != agent]
    elif event == "UserPromptSubmit" and main:
        _turn_over(rec, event, payload)
        _working(rec)
        prompt = str(payload.get("prompt") or "").strip()
        # What a program typed or injected is not something the owner asked.
        rec["headline"] = None if prompt.startswith(("<", "TASK_FILE:")) else headline(prompt, "you")
    elif event == "Stop" and main:
        _turn_over(rec, event, payload)
        busy = any(isinstance(t, dict) and t.get("type") in WAKES for t in payload.get("background_tasks") or [])
        rec.update(base="working" if busy else "ready", why=None)
        rec["headline"] = headline(payload.get("last_assistant_message") or "", "agent") or rec["headline"]
    elif event == "StopFailure" and main:
        _turn_over(rec, event, payload)
        rec.update(base="stopped", why="error:" + one_line(payload.get("error") or "unknown", 40)[0])
    elif event == "Interrupt" and main:
        ours = any(q["given"] and q["given"]["picks"] == [["deny"]] for q in rec["questions"])
        _turn_over(rec, event, payload)
        rec.update(base="stopped", why="you" if ours or payload.get("source") == "user" else "other")


def _working(rec: dict) -> None:
    rec.update(base="working", why=None)


def _turn_over(rec: dict, event: str, payload: dict) -> None:
    _close(rec, lambda q: not q["agent"], event, payload)
    rec["calls"] = [c for c in rec["calls"] if c["agent"]]


def _said(rec: dict, payload: dict) -> None:
    """Collect one streamed message; its batches may arrive out of order."""
    ident, delta, index = payload.get("message_id"), payload.get("delta"), payload.get("index")
    if not isinstance(delta, str) or not isinstance(index, int):
        return
    message = rec["message"] if rec["message"] and rec["message"]["id"] == ident else {"id": ident, "parts": {}}
    if sum(map(len, message["parts"].values())) < MESSAGE_MAX:
        message["parts"][str(index)] = delta[:MESSAGE_MAX]
    rec["message"] = message
    text, n = "", 0
    while str(n) in message["parts"]:
        text, n = text + message["parts"][str(n)], n + 1
    rec["headline"] = headline(text, "agent") or rec["headline"]


# ---------- the terminal ----------

def alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


def capture(pane, *, styled: bool = False, run=subprocess.run) -> Optional[str]:
    """What the pane `[socket, id]` shows, or None when it could not be read."""
    if not pane:
        return None
    import tmux_probe
    try:
        r = run([tmux_probe.tmux_binary(), "-S", pane[0], "capture-pane", "-p", *(["-e"] if styled else []),
                 "-t", pane[1]], capture_output=True, text=True, timeout=2)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def last_lines(screen: Optional[str]) -> List[str]:
    """The end of the screen as it is. Only the agent's own empty input box, and what is under it, is left out."""
    from pane_composer import BORDER_LINE, CLAUDE_COMPOSER, composer_boxed, composer_text
    rows = [r.rstrip() for r in (screen or "").splitlines()]
    if composer_boxed(screen) and not composer_text(screen):
        prompt = max(n for n, r in enumerate(rows) if r.lstrip().startswith(CLAUDE_COMPOSER.glyph))
        while prompt > 0 and not BORDER_LINE.match(rows[prompt]):
            prompt -= 1
        rows = rows[:prompt]
    return ["".join(c for c in r if visible(c))[:LINE_MAX] for r in rows if r][-LINES_MAX:]


def dialog_gone(pane, *, read=capture, sleep=time.sleep) -> bool:
    """True only when the pane gate twice finds a turn running and no dialog. Claude Code sends no event
    for a "yes" typed in the terminal until that command ends, so a question would otherwise linger."""
    from delivery.pane_gate import CLAUDE, classify_pane
    for again in (False, True):
        if again:
            sleep(0.4)
        verdict = classify_pane(read(pane, styled=True), CLAUDE)
        if (verdict.state, verdict.reason) != ("busy", "working"):
            return False
    return True


# ---------- the event ----------

def state_of(rec: dict) -> str:
    if rec["base"] == "offline":
        return "offline"
    return "needs_you" if rec["questions"] or rec["terminal_wait"] else rec["base"]


def supported(rec: dict) -> bool:
    return tuple(rec.get("claude") or ()) >= MIN_CLAUDE


def raw_event(agent: str, screen: Optional[str], *, why: str, seq: int = 0) -> dict:
    """All that may be said of an agent whose hooks do not report: its lines, and no state."""
    return {"v": VERSION, "agent": agent, "kind": "claude-code", "seq": seq, "state": None, "since": None,
            "why": why, "headline": None, "lines": last_lines(screen), "question": None, "waiting": 0, "answer": None}


def event(rec: dict, *, read=capture, sleep=time.sleep) -> dict:
    """The event of docs/agent-glance.md for one record, as it is now."""
    running = alive(rec["pid"]) and rec["base"] != "offline"
    screen = read(rec["pane"]) if running else None
    if running and not supported(rec):
        return raw_event(rec["agent"], screen, why="old_version", seq=rec["seq"])
    state, why, since = state_of(rec), rec["why"], rec["since"]
    if not running and state != "offline":
        state, why, since = "offline", "ended", rec["updated"]
    elif state == "needs_you" and not any(alive(q["waiter"]) or q["given"] for q in rec["questions"]) and dialog_gone(rec["pane"], read=read, sleep=sleep):
        state = "working"
    question, open_now = None, rec["questions"] if state == "needs_you" else []
    if open_now:
        q = open_now[0]
        why_not = q["why_not"] or (None if alive(q["waiter"]) or q["given"] else "not_waiting")
        question = {"id": q["id"], "asked": q["asked"], "from": q["from"], **(q["shown"] or {"kind": None, "asks": []}),
                    "answerable": why_not is None and not q["given"], "why_not": "answered" if q["given"] else why_not}
    done = rec["answer"]
    return {"v": VERSION, "agent": rec["agent"], "kind": "claude-code", "seq": rec["seq"], "state": state,
            "since": since, "why": why if state in ("stopped", "offline") else None, "headline": rec["headline"],
            "lines": last_lines(screen), "question": question, "waiting": len(open_now),
            "answer": {k: done[k] for k in ("question", "labels", "at", "state")} if done else None}
