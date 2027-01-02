#!/usr/bin/env python3
"""What the owner asked for and cannot see yet, kept in his own words and brought up at each turn end.

    open_asks.py record --task <task id> [--same <id>]   copies the owner's words from the task file
    open_asks.py step <id> --did "<what you did>"        it moved
    open_asks.py wait <id> --on <message or PR link>     counts only when the script finds the question sent
    open_asks.py done <id> --link <message, page or PR> [--switch <skill>:<KEY>|none]
    open_asks.py drop <id> --task <the owner's task that calls it off>
    open_asks.py list [--all]

`<workspace>/state/open-asks.json` is written only through commitments_store.mutate and never leaves this
computer. No entry has a date. Two callers besides the command line: `gate` (from commitments_gate) asks
once when an owner's task is answered with nothing said about its ask, and `hook` (the Stop hook) shows
one entry. Both are off unless COMMITMENTS_OPEN_ASKS is on and COMMITMENTS_OPEN_ASKS_ONLY names the agent.
Whether words are an ask, and the same one as before, is the agent's reading; nothing here judges text.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import List, Optional, Tuple

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
MANIFEST = HERE.parent / "manifest.json"
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import commitments_store as store  # noqa: E402
import commitments_triggers as triggers  # noqa: E402

NAME = "open-asks.json"
LOCK_S, NET_S = 2, 15
HOUR_S = 3600
LOOK_AGAIN_S = 600  # how often a wait is read again, one entry per turn end
KEEP_CLOSED, KEEP_ASKED, SHOWN_CHARS = 200, 200, 400
MARKER = re.compile(r"^[ \t]*ask:[ \t]*(finished|none)[ \t]*(?:\n|$)", re.M)
_MXID = re.compile(r"@[A-Za-z0-9_=./+-]+:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*")
_EVENT = re.compile(r"([!#][^/?\s]+)/(\$[^/?\s]+)")
_SIGN_IN = {"login", "log-in", "log_in", "logon", "signin", "sign-in", "sign_in", "wp-login"}
_PR = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)(?:[/?#].*)?$")
CLI = "python3 skills/commitments/scripts/open_asks.py"


class Refused(ValueError):
    """Why a wait or an ending does not count."""


def holder(env=None) -> str:
    """This session's instance id, `core` for the marked core, "" for any other session."""
    env = os.environ if env is None else env
    return (env.get("SUTANDO_INSTANCE_ID") or "").strip() or ("core" if env.get("SUTANDO_CORE_SESSION") == "1" else "")


def on(me: str) -> bool:
    import skill_config
    return bool(me) and skill_config.enabled("COMMITMENTS_OPEN_ASKS", MANIFEST) and \
        me in skill_config.config_value("COMMITMENTS_OPEN_ASKS_ONLY", MANIFEST).replace(",", " ").split()


def per_hour() -> int:
    """How many asks may be brought up in any 60 minutes; an unreadable setting is the shipped one."""
    import skill_config
    value = skill_config.config_value("COMMITMENTS_OPEN_ASKS_PER_HOUR", MANIFEST)
    return int(value if value.isdecimal() else skill_config.manifest_config(MANIFEST)["COMMITMENTS_OPEN_ASKS_PER_HOUR"])


def read(ws: Path) -> List[dict]:
    return store.read(ws, store.store_path(ws).with_name(NAME))


def _change(ws: Path, fn):
    return store.mutate(ws, fn, name=NAME, timeout=LOCK_S)


def _mine(rows, me: str) -> List[dict]:
    return [r for r in rows if r.get("holder") == me and r.get("state") in ("open", "waiting")]


def _agent(rows, me: str) -> dict:
    """The agent's own pacing record, kept in the same list so one lock covers both."""
    for r in rows:
        if r.get("id") == f"agent:{me}":
            return r
    rows.append({"id": f"agent:{me}", "turn_at": None, "shown": [], "chain": False, "asked": []})
    return rows[-1]


def _entry(rows, ident: str, me: str) -> dict:
    for r in rows:
        if r.get("id") == ident and r.get("holder") == me:
            return r
    raise Refused(f"no ask {ident} of yours; see `{CLI} list --all`")


# The owner's words.

def owner_task(ws: Path, task_id: str) -> Tuple[dict, str, str]:
    """(headers, the owner's own words, the message they answered) of a task attested as the owner's."""
    import connections
    import local_task_protocol as protocol
    import task_archive
    from task_envelope import attested_task_headers
    tasks = connections.task_home(task_id, ws)["tasks"]
    found = task_archive.find_task_file(tasks, task_id) or protocol.find_archived_task(tasks, task_id)
    if found is None:
        raise Refused(f"no task file for {task_id}")
    parsed = attested_task_headers(found.read_text(encoding="utf-8"), ws)
    if (parsed.headers.get("access_tier") or "owner").strip().casefold() != "owner":
        raise Refused(f"{task_id} is not the owner's")
    words = protocol.sender_words(parsed)
    answered = str((protocol.split_reply_context(words)[0] or {}).get("body") or "")
    return parsed.headers, (protocol.reply_action_text(words) or words)[:store.TEXT_MAX], answered[:SHOWN_CHARS]


def record(ws: Path, me: str, task_id: str, same: Optional[str] = None, now: Optional[float] = None) -> dict:
    headers, words, answered = owner_task(ws, task_id)
    if not words:
        raise Refused(f"{task_id} holds no words of the owner's")
    now = time.time() if now is None else now
    raised = {"task": task_id, "words": words, "answers": answered, "at": now, "sent": _sent_at({"ts": headers.get("timestamp")}) or now,
              "room": headers.get("channel_id") or headers.get("source_room_id") or "",
              "message": headers.get("source_message_id") or ""}

    def _record(rows):
        known = next((r for r in rows if r.get("holder") == me and any(a["task"] == task_id for a in r.get("raised", []))), None)
        if known is not None and same in (None, known["id"]):
            return dict(known)
        if same:
            rec = _entry(rows, same, me)
            rec["raised"].append(raised)
            rec.update(state="open", wait=None, changed_at=now, ended=None)
            return dict(rec)
        rec = {"id": f"oa-{secrets.token_hex(4)}", "holder": me, "state": "open", "raised": [raised],
               "changed_at": now, "moved_at": None, "shown_at": None, "last_step": None, "wait": None, "ended": None}
        rows.append(rec)
        closed = [r for r in rows if r.get("state") in ("done", "dropped")]
        for old in closed[:-KEEP_CLOSED]:
            rows.remove(old)
        return dict(rec)
    return _change(ws, _record)


def _update(ws: Path, me: str, ident: str, **changes) -> dict:
    def _set(rows):
        rec = _entry(rows, ident, me)
        if rec["state"] not in ("open", "waiting"):
            raise Refused(f"{ident} has ended; if the owner raised it again, record that task with --same {ident}")
        rec.update(changes)
        return dict(rec)
    return _change(ws, _set)


# What is checked outside: a question that was sent, a result the owner can see.

def _local_agents(ws: Path) -> set:
    import connections
    found = {str(r.get("agent_mxid") or "").strip() for r in connections.read_rows(ws)} - {""}
    if not found:
        raise Refused("cannot tell which agents run on this computer")
    return found


def _owner_dm(room: str, ws: Path) -> bool:
    import connections
    return connections.is_owner_dm(room, ws)


def _owner_ids(room: str, ws: Path) -> set:
    """The owner's own ids in their DM `room`, from the rows of the agents that hold it; empty when none is recorded."""
    import connections
    return {str(r["owner_mxid"]) for r in connections.read_rows(ws)
            if r.get("owner_mxid") and connections.owner_dm(r, ws) == room}


def _message(link: str, ws: Path) -> Tuple[str, str, List[dict], Optional[dict]]:
    """(room, event, the room's newest messages, the linked one or None)."""
    m = _EVENT.search(urllib.parse.unquote(link))
    if not m:
        raise Refused("that link names no room message")
    room, event = m.groups()
    try:
        messages = triggers._read_room(room, NET_S)
    except (RuntimeError, ValueError) as exc:
        raise Refused(f"the room could not be read ({exc})") from exc
    return room, event, messages, next((x for x in messages if x.get("event_id") == event), None)


def _sent_at(message: dict) -> float:
    at = triggers._ts(message.get("ts"))
    return at.timestamp() if at else 0.0


def _gh(*argv) -> dict:
    try:
        return triggers._gh_json(triggers.Env(run=lambda a: triggers._run(a, NET_S)), list(argv)) or {}
    except (RuntimeError, ValueError) as exc:
        raise Refused(f"GitHub could not be read ({exc})") from exc


def _pr_wait(link: str, pr) -> dict:
    owner, repo, number = pr.groups()
    seen = _gh("pr", "view", number, "-R", f"{owner}/{repo}", "--json", "state,reviewRequests")
    if seen.get("state") != "OPEN":
        raise Refused("that pull request is not open")
    own = _gh("api", "user").get("login")
    asked = [r.get("login") or r.get("slug") or r.get("name") for r in seen.get("reviewRequests") or []]
    asked = [a for a in asked if a and a != own]
    if not asked:
        raise Refused("no review is requested from anybody else there, or it was given")
    return {"link": link, "to": asked}


def check_wait(link: str, ws: Path, known: Optional[dict] = None) -> dict:
    """The wait, when `link` is a question really sent to somebody outside this computer and still
    unanswered; Refused with the reason otherwise. `known` is the same wait as it was found before.
    A wait for the owner ends with a later message from the owner's own id. Where that id is not recorded,
    any later message in the DM from outside this computer ends it."""
    pr = _PR.match(link)
    if pr:
        return _pr_wait(link, pr)
    room, event, messages, asked = _message(link, ws)
    local = _local_agents(ws)
    if asked is not None:
        if asked.get("sender") not in local:
            raise Refused("that message was not sent by an agent of this computer")
        to = set(_MXID.findall(str(asked.get("body") or "")))
        to |= {m.get("sender") for m in messages if m.get("event_id") == asked.get("in_reply_to")} - {None}
        to = sorted(to - local)
        if not to and not _owner_dm(room, ws):
            raise Refused("that message is addressed to nobody outside this computer")
        known = {"link": link, "to": to or ["the owner"], "by": asked["sender"], "at": _sent_at(asked),
                 "thread": asked.get("thread_root")}
    elif known is None:
        raise Refused("that message is not among the room's newest 100")
    owners = _owner_ids(room, ws) if known["to"] == ["the owner"] else set()
    ties = {event, known.get("thread")} - {None}
    for m in messages:
        if m.get("sender") in local or _sent_at(m) <= known["at"]:
            continue
        if owners and m.get("sender") not in owners:
            continue
        if known["to"] == ["the owner"] or (m.get("sender") in known["to"] and (
                ties & {m.get("in_reply_to"), m.get("thread_root")} or known["by"] in str(m.get("body") or ""))):
            raise Refused(f"{m['sender']} has answered")
    return known


def _installed(owner: str, repo: str, number: str, switch: Optional[str]) -> None:
    import skill_config
    if not switch:
        raise Refused("say with --switch <skill>:<KEY> which setting turns it on, or --switch none when it has none")
    seen = _gh("pr", "view", number, "-R", f"{owner}/{repo}", "--json", "mergedAt,mergeCommit")
    if not seen.get("mergedAt"):
        raise Refused("that pull request is not merged")

    def git(*argv):
        return subprocess.run(["git", "-C", str(REPO), *argv], capture_output=True, text=True, timeout=NET_S)
    remote = git("config", "--get", "remote.origin.url").stdout.strip().removesuffix(".git")
    if re.split(r"[:/]", remote)[-2:] == [owner, repo]:
        if git("merge-base", "--is-ancestor", str((seen.get("mergeCommit") or {}).get("oid")), "HEAD").returncode:
            raise Refused("merged, but not installed on this computer yet")
    elif triggers.fired(triggers.parse(f"pr:{owner}/{repo}#{number}:deployed"), "", triggers.Env()) is not True:
        raise Refused("merged, but no successful deployment of it is found")
    if switch != "none":
        skill, _, key = switch.partition(":")
        manifest = REPO / "skills" / skill / "manifest.json"
        if "/" in skill or key not in skill_config.manifest_config(manifest):
            raise Refused(f"{switch} is no setting of a skill here")
        if not skill_config.enabled(key, manifest):
            raise Refused(f"installed, but {switch} is off")


def _sign_in_parts(link: str) -> set:
    return {p.partition(".")[0] for p in urllib.parse.urlsplit(link).path.lower().split("/")} & _SIGN_IN


class _SamePage(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only on the same host, and not to an address that names a sign-in page."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = urllib.parse.urlsplit(newurl).hostname
        other = host != urllib.parse.urlsplit(req.full_url).hostname
        if other or _sign_in_parts(newurl) - _sign_in_parts(req.full_url):
            raise Refused(f"that link leads to {host if other else 'a sign-in page'}; link the page itself if it opens "
                          "without signing in, else the message that gave it to the owner")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _page_answers(link: str, rec: dict) -> None:
    from ag2space_links import app_origin_for
    from connections import _public_address
    import socket
    url = urllib.parse.urlsplit(link)
    if url.scheme != "https" or not url.hostname:
        raise Refused("that is no message, pull request or https page")
    if any(link.startswith(o) for o in {app_origin_for(a["room"]) for a in rec["raised"]} - {""}):
        raise Refused("a page inside the app cannot be checked from here; link the message that gave it to the owner")
    try:
        if not all(_public_address(a[4][0]) for a in socket.getaddrinfo(url.hostname, url.port or 443)):
            raise Refused("that page is not public")
        with urllib.request.build_opener(_SamePage).open(link, timeout=NET_S) as answer:
            answer.read(1)
    except OSError as exc:
        raise Refused(f"that page does not answer ({exc})") from exc


def check_done(link: str, switch: Optional[str], rec: dict, ws: Path) -> None:
    """Refused unless `link` is something the owner can see or use."""
    pr = _PR.match(link)
    if pr:
        return _installed(*pr.groups(), switch)
    if not _EVENT.search(urllib.parse.unquote(link)):
        return _page_answers(link, rec)
    room, _event, _messages, sent = _message(link, ws)
    if sent is None:
        raise Refused("that message is not among the room's newest 100")
    if sent.get("sender") not in _local_agents(ws):
        raise Refused("that message was not sent by an agent of this computer")
    if not _owner_dm(room, ws) and room not in {a["room"] for a in rec["raised"]}:
        raise Refused("that message is neither in the owner's DM nor where they asked")
    if _sent_at(sent) <= rec["raised"][-1]["sent"]:
        raise Refused("that message is older than the ask, as the owner last raised it")


# The turn's end.

def quiet(ws: Path, me: str) -> bool:
    """A provider limit, the owner's pause, a suspended pool or a shutdown: bring nothing up."""
    import core_limit_hold
    import pool_suspension
    import shutdown
    worker = me != "core"
    return bool(shutdown.is_shutting_down() or core_limit_hold.active_hold(ws, seat=core_limit_hold.session_seat()[1])
                or (worker and ((ws / "state" / "workers" / me / "paused").exists() or pool_suspension.read(ws))))


def _task_waits() -> bool:
    """Whether the pending-tasks Stop hook holds this turn for a task: that goes on without a reminder."""
    done = subprocess.run(["bash", str(REPO / "src" / "check-pending-tasks.sh"), "--waiting"], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=NET_S, check=True)
    return bool(done.stdout.strip())


def _worked(ws: Path, me: str, since: Optional[float], mine: List[dict]) -> bool:
    """Whether the turn since the last end did something: an ask moved, or a message or result went out."""
    import turn_ledger
    if since is None:
        return False
    if any(max(r["changed_at"], r["moved_at"] or 0) > since for r in mine) or turn_ledger.last_action_after(since, ws):
        return True
    results = os.environ.get("SUTANDO_RESULTS_DIR")
    home = Path(results).parent if results else ws if me == "core" else None
    return bool(home and turn_ledger.delivery_after(since, home))


def _next(mine: List[dict], agent: dict, worked: bool, now: float) -> Optional[dict]:
    """The entry to bring up, or None. One shown already needs a change, or an hour and a turn that did some work."""
    def due(r):
        shown, moved = r["shown_at"] or 0, r["moved_at"] or 0
        if moved > (agent["turn_at"] or 0) and moved >= r["changed_at"]:
            return False
        if r["state"] == "open" and r["changed_at"] > shown:
            return True
        return worked and now - max(shown, (r["wait"] or {}).get("since", 0)) >= HOUR_S

    def order(r):  # the repeats take turns, or the fifth one would never come
        if (r["shown_at"] or 0) >= r["changed_at"]:
            return 1, r["shown_at"], 0
        return 0, -len(r["raised"]), -r["raised"][-1]["at"]
    return min(filter(due, mine), key=order, default=None)


def turn_end(payload: dict, ws: Path, me: str, now: Optional[float] = None) -> str:
    """What the ending turn is told, or ""."""
    now = time.time() if now is None else now
    rows = read(ws)
    mine = _mine(rows, me)
    if not mine:
        return ""
    chained = payload.get("stop_hook_active") is True
    if _agent(rows, me)["chain"]:
        if chained:  # one in a chain of turn ends, and what the chain did is used up
            _change(ws, lambda live: _agent(live, me).update(turn_at=now))
            return ""
        _change(ws, lambda live: _agent(live, me).update(chain=False))
    if quiet(ws, me) or _task_waits():
        return ""
    looked, why = None, ""
    waits = [r for r in mine if r["state"] == "waiting" and now - r["wait"]["looked"] >= LOOK_AGAIN_S]
    if waits:
        looked = min(waits, key=lambda r: r["wait"]["looked"])
        try:
            check_wait(looked["wait"]["link"], ws, looked["wait"])
        except Refused as exc:
            why = str(exc)
    since = _agent(rows, me)["turn_at"]
    worked = _worked(ws, me, since, mine)

    def _pick(live):
        agent = _agent(live, me)
        for r in _mine(live, me):
            if looked and r["id"] == looked["id"] and r.get("wait") == looked["wait"]:
                if why:
                    r.update(state="open", wait=None, changed_at=now, last_step=f"no longer waiting: {why}")
                else:
                    r["wait"]["looked"] = now
        agent["shown"] = [t for t in agent["shown"] if 0 <= now - t < HOUR_S]
        # Another turn end that got here first has used up this turn's work.
        room = not agent["chain"] and len(agent["shown"]) < per_hour()
        found = _next(_mine(live, me), agent, worked and agent["turn_at"] == since, now) if room else None
        agent["turn_at"] = now
        if found is None:
            return None
        found["shown_at"] = now
        agent["shown"].append(now)
        agent["chain"] = True
        return dict(found)
    found = _change(ws, _pick)
    return _shown(found) if found else ""


def _quote(raised: dict, limit: int = SHOWN_CHARS) -> str:
    """The owner's words, and what they answered: "yes" alone says nothing later."""
    def cut(text):
        return f'"{text}"' if len(text) <= limit else f'"{text[:limit]}…"'
    return cut(raised["words"]) + (f" (in answer to: {cut(raised['answers'])})" if raised["answers"] else "")


def _shown(r: dict) -> str:
    times, ident = len(r["raised"]), r["id"]
    lines = [f"Your owner asked for this and cannot see it yet ({ident}, raised {times} time{'s' if times > 1 else ''}):",
             _quote(r["raised"][0])]
    if times > 1:
        lines.append(f"Last raised as: {_quote(r['raised'][-1])}")
    if r["last_step"]:
        lines.append(f"Last noted: {r['last_step']}")
    if r["state"] == "waiting":
        lines.append(f"It waits for {', '.join(r['wait']['to'])}, who has not answered: {r['wait']['link']}")
    lines += [
        "Do its next step now, or show whom you wait for. Before you wait: could you go on without them? "
        "Did you ask for it now?",
        f"- moved, or waiting for what you cannot show (your own helper, a running check): `{CLI} step {ident} "
        "--did \"<one short line>\"`; that is enough to end this turn",
        f"- waiting: `{CLI} wait {ident} --on <link of the message or pull request with your question>`",
        f"- the owner can see or use it: `{CLI} done {ident} --link <message, page or pull request>` "
        "(merged but not installed, or built but switched off, is not done)",
        f"- the owner called it off: `{CLI} drop {ident} --task <their task>`",
        "This permits nothing that needs the owner's yes, and it asks for no message to them."]
    return "\n".join(lines)


def hook() -> None:
    """Stop hook: a fault lets the turn end and leaves one line in the log."""
    me = holder()
    if not on(me):
        return
    ws = _workspace()
    try:
        text = turn_end(json.load(sys.stdin), ws, me)
    except Exception as exc:  # noqa: BLE001 - a broken list must never hold a turn
        log = ws / "logs" / "open-asks.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(f"{store.now_iso()} {me}: nothing brought up ({type(exc).__name__}: {' '.join(str(exc).split())[:200]})\n")
        return
    if text:
        print(json.dumps({"decision": "block", "reason": text}, ensure_ascii=False))


# The result that answers an owner's task.

def gate(task_id: str, text: str, ws: Path) -> Tuple[str, str]:
    """(a question put once, or "", the body without its `ask:` lines) for an owner's task."""
    me = holder()
    try:
        if not on(me):
            return "", text
        body = MARKER.sub("", text)
        if body != text:
            return "", body

        def _once(rows):
            agent = _agent(rows, me)
            if task_id in agent["asked"] or any(
                    a["task"] == task_id for r in rows for a in [*r.get("raised", []), r.get("ended") or {"task": None}]):
                return None
            agent["asked"] = [*agent["asked"], task_id][-KEEP_ASKED:]
            return [dict(r) for r in _mine(rows, me)]
        mine = _change(ws, _once)
    except Exception as exc:  # noqa: BLE001 - a broken list must never hold an answer
        print(f"open-asks: not checked ({type(exc).__name__})", file=sys.stderr)
        return "", MARKER.sub("", text)
    if mine is None:
        return "", text
    known = "; ".join(f"{r['id']} {_quote(r['raised'][0], 80)}" for r in
                      sorted(mine, key=lambda r: -r["raised"][-1]["at"])[:8])
    return (f"{task_id} answers the owner and does not say what became of their ask. If something is still to be "
            f"done: `{CLI} record --task {task_id}`, with `--same <id>` when they raise one of these again"
            f"{': ' + known if known else ''}. Else add a line `ask: finished` (they have it with this answer) or "
            "`ask: none` (they asked for nothing). Then publish again; this is asked once.", text)


def _workspace() -> Path:
    from workspace_default import resolve_workspace
    return resolve_workspace(migrate=False)


def main(argv: Optional[List[str]] = None, workspace: Optional[Path] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, options in (("record", ["--task"]), ("step", ["--did"]), ("wait", ["--on"]), ("done", ["--link"]),
                          ("drop", ["--task"])):
        p = sub.add_parser(name)
        if name != "record":
            p.add_argument("id")
        for option in options:
            p.add_argument(option, required=True)
        if name in ("record", "done"):
            p.add_argument("--same" if name == "record" else "--switch")
    sub.add_parser("list").add_argument("--all", action="store_true")
    a = parser.parse_args(argv)
    me, now = holder(), time.time()
    if not on(me):
        print("open-asks: switched off for this agent (COMMITMENTS_OPEN_ASKS, COMMITMENTS_OPEN_ASKS_ONLY)", file=sys.stderr)
        return 2
    ws = Path(workspace) if workspace else _workspace()
    try:
        if a.cmd == "list":
            for r in read(ws):
                if r.get("holder") == me and (a.all or r["state"] in ("open", "waiting")):
                    print(f"{r['id']}\t{r['state']}\t{len(r['raised'])}x\t{r['raised'][0]['words']}")
            return 0
        if a.cmd == "record":
            rec = record(ws, me, a.task, a.same, now)
        elif a.cmd == "step":
            rec = _update(ws, me, a.id, state="open", wait=None, moved_at=now, last_step=a.did[:500])
        elif a.cmd == "wait":
            _update(ws, me, a.id)
            wait = {**check_wait(a.on, ws), "since": now, "looked": now}
            rec = _update(ws, me, a.id, state="waiting", wait=wait, moved_at=now)
        elif a.cmd == "done":
            check_done(a.link, a.switch, _update(ws, me, a.id), ws)
            rec = _update(ws, me, a.id, state="done", wait=None, ended={"task": None, "link": a.link, "at": now})
        else:
            _headers, words, _answered = owner_task(ws, a.task)
            if any(x["task"] == a.task for x in _update(ws, me, a.id)["raised"]):
                raise Refused(f"{a.task} raised this ask; name the owner's later task that calls it off")
            rec = _update(ws, me, a.id, state="dropped", wait=None, ended={"task": a.task, "words": words, "at": now})
    except (ValueError, store.StoreError, OSError, subprocess.SubprocessError) as exc:
        print(f"open-asks: {a.cmd} not recorded: {exc}", file=sys.stderr)
        return 2
    print(f"{rec['id']} {rec['state']}, raised {len(rec['raised'])}x")
    return 0


if __name__ == "__main__":
    sys.exit(main())
