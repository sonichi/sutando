#!/usr/bin/env python3
"""Every ask a finished change needs is out at the same time; the agent that opened it hears what is missing.

  ready_asks.py status                                  each open change, its asks, who answered what
  ready_asks.py add PR | drop PR                        a change `gh pr create` did not record; one that is not yours
  ready_asks.py ready PR                                it is finished, though still a draft or on hold
  ready_asks.py need PR NAME [--who WHO]                one more ask for this change, for example `try`
  ready_asks.py ask PR NAME --who WHO [--link LINK]     you asked
  ready_asks.py answer PR NAME yes|no|pause --link LINK [--who WHO] [--date DATE]
  ready_asks.py skip PR NAME --reason WHY               not needed
  ready_asks.py refresh | hook                          used by the hooks

PR is a full link or owner/repo#N. Each agent has its own record, <workspace>/state/ready-asks/<agent>.json.
The turn-end hook reads that record and two local ledgers, never the network. Every fault lets the turn end.
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
MANIFEST = HERE.parent / "manifest.json"
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

import owner_asks  # noqa: E402

COMMAND = "python3 skills/ready-asks/scripts/ready_asks.py"
LOCK_S = 1
REREAD_S = 5 * 60        # facts older than this are read again, beside the turn
FACTS_LIMIT_S = 15 * 60  # facts older than this are not judged: the review may be in, the change merged
REFRESH_GAP_S = 60
MERGED_KEEP_S = 14 * 86400
OPEN_STATES = ("missing", "late", "paused")
# The owner has the card in front of him; a second one only adds to his pile.
ASKED_ONCE = ("owner",)
_VERBS = "create|new|ready|edit|merge|close|reopen"
GH_PR = re.compile(r"(?:^|[;&|({`\n]|\bthen|\bdo)[ \t]*(?:\w+=\S*[ \t]+|(?:env|command|timeout[ \t]+\S+)[ \t]+)*"
                   rf"(?:[\w./~-]*/)?gh[ \t]+(?:(?:-R|--repo)[ =]\S+[ \t]+)*pr[ \t]+({_VERBS})\b")
HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n.*?\n[ \t]*\2[ \t]*(?=\n|$)", re.S)
PR_QUERY = """query($o: String!, $r: String!, $n: Int!) { repository(owner: $o, name: $r) { pullRequest(number: $n) {
  state isDraft reviewDecision baseRefName headRefOid mergedAt author { login } mergeCommit { oid }
  labels(first: 50) { nodes { name } } reviewRequests(first: 50) { nodes { requestedReviewer { ...who } } }
  latestReviews(first: 50) { nodes { state submittedAt author { __typename login } } }
  timelineItems(last: 100, itemTypes: [REVIEW_REQUESTED_EVENT, CONVERT_TO_DRAFT_EVENT, LABELED_EVENT]) { nodes {
    __typename ... on ReviewRequestedEvent { createdAt requestedReviewer { ...who } }
    ... on ConvertToDraftEvent { createdAt } ... on LabeledEvent { createdAt label { name } } } } } } }
fragment who on RequestedReviewer { ... on User { login } ... on Bot { login } ... on Mannequin { login }
  ... on Team { slug } }"""
SAID = {"APPROVED": "yes", "CHANGES_REQUESTED": "no", "COMMENTED": "a comment"}
PR_LINK = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")


# --- settings -------------------------------------------------------------------------------

def setting(key: str) -> str:
    import skill_config  # noqa: PLC0415
    return skill_config.config_value(key, MANIFEST)


def parse_rules(text: str) -> Dict[str, dict]:
    """`owner/repo[@branch]:ask[=who]+...[+live]`, entries separated by commas."""
    out = {}
    for part in filter(None, (p.strip() for p in text.split(","))):
        m = re.fullmatch(r"([\w.-]+/[\w.-]+)(?:@([\w./-]+))?\s*:\s*(.*)", part, re.S)
        if not m:
            raise ValueError(f"READY_ASKS_REPOS: can't read {part!r}")
        words = [w.strip() for w in m[3].split("+") if w.strip()]
        if any(re.search(r"\s", w) for w in words):
            raise ValueError(f"READY_ASKS_REPOS: put `+` between the asks: {part!r}")
        asks = dict((w.partition("=")[0], w.partition("=")[2]) for w in words if w != "live")
        if "live" in words and not m[2]:
            raise ValueError(f"READY_ASKS_REPOS: `live` needs a branch: {part!r}")
        out[m[1].lower() + (f"@{m[2]}" if m[2] else "")] = {"asks": asks, "live": "live" in words}
    return out


def rule_for(rules: Dict[str, dict], repo: str, base: str) -> Dict[str, str]:
    found = rules.get(f"{repo}@{base}") or rules.get(repo)
    return found["asks"] if found else {"review": ""}


def live_branches(rules: Dict[str, dict], repo: str) -> List[str]:
    return [k.partition("@")[2] for k, v in rules.items() if v["live"] and k.partition("@")[0] == repo]


def again_s() -> float:
    try:
        return max(1.0, float(setting("READY_ASKS_AGAIN_MINUTES"))) * 60
    except ValueError:
        return 1800.0


def agent() -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", os.environ.get("SUTANDO_INSTANCE_ID", "").strip()) or "core"


def watched() -> bool:
    """Switched on, for this agent. A session that is neither a worker nor the core owns nothing here."""
    if not (os.environ.get("SUTANDO_INSTANCE_ID", "").strip() or os.environ.get("SUTANDO_CORE_SESSION") == "1"):
        return False
    import skill_config  # noqa: PLC0415
    only = setting("READY_ASKS_ONLY").replace(",", " ").split()
    return skill_config.enabled("READY_ASKS", MANIFEST) and (not only or agent() in only)


# --- the record -----------------------------------------------------------------------------

def workspace() -> Path:
    from workspace_default import resolve_workspace  # noqa: PLC0415
    return resolve_workspace(migrate=False)


def record_path(ws: Path) -> Path:
    return ws / "state" / "ready-asks" / f"{agent()}.json"


def load(ws: Path) -> Dict[str, dict]:
    try:
        return json.loads(record_path(ws).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


@contextmanager
def changing(ws: Path):
    """The record, locked; written whole when the block ends without an error."""
    from file_lock import locked_file  # noqa: PLC0415
    path = record_path(ws)
    with locked_file(path.with_suffix(".lock"), create_mode=0o600, timeout=LOCK_S):
        record = load(ws)
        before = json.dumps(record, sort_keys=True)
        yield record
        if json.dumps(record, sort_keys=True) != before:
            tmp = path.with_name(f"{path.name}.{os.getpid()}")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(record, f, indent=1)
            os.replace(tmp, path)


def new_entry(now: float) -> dict:
    return {"added": now, "ready": 0, "need": {}, "asks": {}, "answers": {}, "skip": {}, "told": [], "facts": None}


# --- what GitHub and the ledgers say ----------------------------------------------------------

def gh_json(*args: str):
    out = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=15)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip()[:200] or "gh failed")
    return json.loads(out.stdout)


def epoch(text) -> float:
    try:
        return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def read_facts(key: str, old: Optional[dict], now: float) -> dict:
    repo, _, number = key.partition("#")
    owner, _, name = repo.partition("/")
    pr = gh_json("api", "graphql", "-f", f"query={PR_QUERY}", "-f", f"o={owner}", "-f", f"r={name}",
                 "-F", f"n={number}")["data"]["repository"]["pullRequest"]

    def nodes(field: str) -> list:
        return [n for n in (pr.get(field) or {}).get("nodes") or [] if n]

    def reviewer(node: dict) -> str:
        who = node.get("requestedReviewer") or {}
        return who.get("login") or who.get("slug") or "?"

    author = (pr.get("author") or {}).get("login")
    holds = {x.strip().lower() for x in setting("READY_ASKS_HOLD_LABELS").split(",") if x.strip()}
    draft, held = bool(pr["isDraft"]), any(n["name"].lower() in holds for n in nodes("labels"))
    asked, since = {}, 0.0
    for e in nodes("timelineItems"):
        at, kind = epoch(e.get("createdAt")), e["__typename"]
        if kind == "ReviewRequestedEvent":
            asked[reviewer(e)] = at
        elif draft and kind == "ConvertToDraftEvent" or \
                held and kind == "LabeledEvent" and str((e.get("label") or {}).get("name")).lower() in holds:
            since = max(since, at)
    reviews = []
    for r in nodes("latestReviews"):
        who = r.get("author") or {}
        bot_note = who.get("__typename") == "Bot" and r["state"] == "COMMENTED"
        if r["state"] in SAID and not bot_note and who.get("login") != author:
            reviews.append({"who": who.get("login") or "?", "at": epoch(r.get("submittedAt")), "said": SAID[r["state"]]})
    return {"at": now, "state": pr["state"], "draft": draft, "held": held, "since": since, "base": pr["baseRefName"],
            "approved": pr.get("reviewDecision") == "APPROVED", "reviews": reviews,
            "requested": {reviewer(n): asked.get(reviewer(n), now) for n in nodes("reviewRequests")},
            "merge": (pr.get("mergeCommit") or {}).get("oid") or "", "merged_at": epoch(pr.get("mergedAt")),
            "promoted": (old or {}).get("promoted"), "closed": (old or {}).get("closed") or []}


def find_promotion(repo: str, facts: dict, live: str) -> str:
    """Where the merged change goes live: the pull request that carries it, `live`, or "" for nowhere."""
    def holds(base: str, head: str, *states: str) -> bool:
        return gh_json("api", f"repos/{repo}/compare/{base}...{head}?per_page=1")["status"] in states

    def current(state: str, merged_at) -> bool:
        return state.upper() == "OPEN" or epoch(merged_at) >= facts["merged_at"]
    if holds(live, facts["merge"], "behind", "identical"):
        return "live"
    # The search finds a pull request of any age by its commit; the compare covers one not indexed yet.
    found = gh_json("api", "-X", "GET", "search/issues", "-f", f"q={facts['merge']} repo:{repo} is:pr base:{live}")
    for pr in found["items"]:
        if current(pr["state"], (pr.get("pull_request") or {}).get("merged_at")):
            return pr["html_url"]
    for pr in gh_json("pr", "list", "-R", repo, "--base", live, "--state", "all", "--limit", "20",
                      "--json", "url,headRefOid,state,mergedAt"):
        if current(pr["state"], pr.get("mergedAt")) and holds(facts["merge"], pr["headRefOid"], "ahead", "identical"):
            return pr["url"]
    return ""


def outcome_waits(ws: Path, key: str) -> bool:
    """Whether a deferred ask of the owner that names this pull request is still open."""
    script = REPO / "skills" / "commitments" / "scripts" / "commitments_store.py"
    if not script.is_file():
        return False
    spec = importlib.util.spec_from_file_location("_ready_asks_commitments", script)
    store = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(store)
    return any(r.get("status") in store.OPEN and str(r.get("trigger")).lower().startswith(f"pr:{key}:")
               for r in store.read(ws))


def closed_cards(ws: Path, ids: List[str]) -> List[str]:
    """Those of the asked questions that no longer wait for the owner; none when the store can't be read."""
    if not ids:
        return []
    import pending_questions_reader as reader  # noqa: PLC0415
    from skill_roots import declared  # noqa: PLC0415
    found = reader.gather_recent(ws, declared(reader.DECLARATION, ws))
    waiting = {item.get("ask_id") for item in found["waiting"]}
    return [] if found["unavailable"] else [i for i in ids if i not in waiting]


def refresh(ws: Path, max_age: float = REFRESH_GAP_S, now: Optional[float] = None) -> List[str]:
    """Read GitHub for each recorded change whose facts are older than max_age; returns what failed."""
    now = time.time() if now is None else now
    rules, ledgers, failed = parse_rules(setting("READY_ASKS_REPOS")), Ledgers(ws), []
    for key, entry in load(ws).items():
        old = entry.get("facts")
        if old and now - old["at"] < max_age:
            continue
        repo, gone = key.partition("#")[0], False
        live = live_branches(rules, repo)
        try:
            facts = read_facts(key, old, now)
            if facts["state"] == "MERGED":
                waits = bool(live) and facts["base"] not in live and outcome_waits(ws, key)
                if waits and not facts["promoted"]:
                    facts["promoted"] = find_promotion(repo, facts, live[0])
                gone = not live or facts["base"] in live or not waits and now - facts["merged_at"] > MERGED_KEEP_S
            ids = [r["ask_id"] for r in ledgers.owner(key) if r.get("ask_id") and r["ask_id"] not in facts["closed"]]
            facts["closed"] = facts["closed"] + closed_cards(ws, ids)
        except Exception as exc:  # noqa: BLE001 - the last facts stand, the other changes are still read
            failed.append(f"{key}: not read ({type(exc).__name__}: {exc})"[:300])
            continue
        with changing(ws) as record:
            if key in record and (gone or facts["state"] == "CLOSED"):
                del record[key]
            elif key in record:
                record[key]["facts"] = facts
    return failed


class Ledgers:
    """Asks that other tools wrote down when they sent them."""

    def __init__(self, ws: Path):
        self._review = owner_asks.read_rows(ws / "state" / "review-asks.jsonl")
        self._owner = owner_asks.merge_rows(owner_asks.path(ws))

    def review(self, key: str) -> List[dict]:
        return [r for r in self._review if f"{r['repo']}#{r['pr']}" == key]

    def owner(self, key: str) -> List[dict]:
        return [r for r in self._owner if f"{r['repo']}#{r['pr']}" == key]


# --- the state of each ask --------------------------------------------------------------------

def asks_out(name: str, entry: dict, key: str, ledgers: Ledgers) -> List[dict]:
    """Every time somebody was asked, oldest first, wherever it was written down."""
    out = list(entry["asks"].get(name, []))
    if name == "review":
        out += [{"who": r.get("reviewer") or "?", "at": epoch(r["ts"])} for r in ledgers.review(key)]
        out += [{"who": n, "at": at} for n, at in ((entry["facts"] or {}).get("requested") or {}).items()]
    if name == "owner":
        out += [{"who": "the owner", "at": epoch(r["ts"]), "id": r.get("ask_id")} for r in ledgers.owner(key)]
    return sorted(out, key=lambda a: a["at"])


def answer_to(name: str, entry: dict, key: str, asks: List[dict]) -> Optional[dict]:
    facts = entry["facts"] or {}
    found = [entry["answers"][name]] if name in entry["answers"] else []
    if name == "review":
        found += [{**r, "link": f"https://github.com/{key.replace('#', '/pull/')}"} for r in facts.get("reviews") or []]
    if name == "owner" and asks and asks[-1].get("id") in (facts.get("closed") or []):
        found.append({"said": "the card is closed; record what he said", "who": "the owner", "at": asks[-1]["at"]})
    if name == "promotion" and facts.get("promoted"):
        found.append({"said": "yes", "who": "", "at": facts["at"], "link": facts["promoted"]})
    if name == "review" and facts.get("approved"):
        # GitHub counts enough approvals, so a second reviewer who was asked later holds nothing up.
        approvals = [a for a in found if a["said"] == "yes"]
        found = [{**max(approvals, key=lambda a: a["at"]), "settled": True}] if approvals else found
    return max(found, key=lambda a: a["at"]) if found else None


def ask_state(name: str, entry: dict, key: str, ledgers: Ledgers, now: float, again: float) -> dict:
    """{"state": missing|asked|late|paused|answered|not needed, "ask", "answer", "mark"}"""
    if name in entry["skip"]:
        return {"state": "not needed", "why": entry["skip"][name]}
    asks = asks_out(name, entry, key, ledgers)
    answer, last = answer_to(name, entry, key, asks), asks[-1] if asks else None
    if answer and (answer.get("settled") or not last or answer["at"] >= last["at"]):
        state = "paused" if answer["said"] == "pause" and name not in ASKED_ONCE else "answered"
    elif not last:
        state = "missing"
    else:
        state = "late" if now - last["at"] > again and name not in ASKED_ONCE else "asked"
    at = (answer if state == "paused" else last or {}).get("at", 0)
    return {"state": state, "ask": last, "answer": answer, "mark": f"{name}:{state}:{int(at)}"}


def is_ready(key: str, entry: dict, ledgers: Ledgers) -> bool:
    """Not a draft and not on hold; or the agent asked somebody about it, or ran `ready`, since it became one."""
    facts = entry["facts"]
    if not (facts["draft"] or facts["held"]):
        return True
    signs = [entry["ready"]] + [a["at"] for asks in entry["asks"].values() for a in asks]
    signs += [epoch(r["ts"]) for r in ledgers.review(key) + ledgers.owner(key)]
    signs += facts["requested"].values() if facts["draft"] else []
    return max(signs) > 0 and max(signs) >= facts["since"]


def needed(ws: Path, key: str, entry: dict, rules: Dict[str, dict], ledgers: Ledgers) -> Dict[str, str]:
    """{ask: who is known to answer it} for a change as it stands; {} while it is being built."""
    facts, repo = entry["facts"], key.partition("#")[0]
    if not facts:
        return {}
    if facts["state"] == "MERGED":
        live = live_branches(rules, repo)
        waits = live and facts["base"] not in live and facts["promoted"] is not None and outcome_waits(ws, key)
        return {"promotion": live[0]} if waits else {}
    if not is_ready(key, entry, ledgers):
        return {}
    return {**rule_for(rules, repo, facts["base"]), **entry["need"]}


# --- what the agent reads ---------------------------------------------------------------------

def step(key: str, name: str, who: str, st: dict, now: float) -> str:
    done = f"Then: {COMMAND} ask {key} {name} --who <who> --link <message>"
    if st["state"] == "late":
        asked = st["ask"]
        return (f"{name}: {asked['who']} was asked {int((now - asked['at']) // 60)} minutes ago and has not answered. "
                f"Ask again or ask somebody else. {done}")
    if st["state"] == "paused":
        return (f"{name}: {st['answer'].get('who') or 'they'} said it is paused. A pause is no reason to wait until "
                f"an exception was asked for and refused: ask for one now. {done}")
    if name == "promotion":
        return (f"{name}: it is merged, but not into {who}, the live branch, and no pull request takes it there. "
                f"The owner still waits for the outcome. Open one now. If one exists: {COMMAND} answer {key} {name} "
                "yes --link <pull request>")
    if name == "owner":
        return (f"{name}: not asked. Send the owner one card now: python3 scripts/ask-owner.py --kind merge --pr {key} ... "
                "It says that the change is merged only once approved. One card may cover several changes of one "
                "outcome: repeat --pr.")
    if name == "review":
        return f"{name}: nobody is asked. Ask a named reviewer{f' ({who})' if who else ''} now. {done}"
    if name == "release":
        return (f"{name}: not asked. Ask {who or 'whoever decides about merges'} now for a slot, or for an exception "
                f"if merges are paused. {done}")
    return f"{name}: not asked. Ask {who or 'somebody'} now. {done}"


def fresh(entry: dict, now: float) -> bool:
    return bool(entry["facts"]) and now - entry["facts"]["at"] <= FACTS_LIMIT_S


def turn_end(ws: Path, now: Optional[float] = None) -> str:
    """What the agent still has to ask, or "". Each missing ask is named to it once per round."""
    now = time.time() if now is None else now
    if not load(ws):
        return ""
    rules, ledgers, again, parts = parse_rules(setting("READY_ASKS_REPOS")), Ledgers(ws), again_s(), []
    with changing(ws) as record:
        for key, entry in record.items():
            if not fresh(entry, now):
                continue
            open_asks = []
            for name, who in needed(ws, key, entry, rules, ledgers).items():
                st = ask_state(name, entry, key, ledgers, now, again)
                if st["state"] in OPEN_STATES:
                    open_asks.append((name, who, st))
            marks = [st["mark"] for _, _, st in open_asks]
            if set(marks) - set(entry["told"]):
                entry["told"] = (entry["told"] + [m for m in marks if m not in entry["told"]])[-50:]
                parts.append("\n".join([key] + [f"- {step(key, n, w, st, now)}" for n, w, st in open_asks]))
    if not parts:
        return ""
    return ("These changes are ready, but not everybody they need was asked. Ask now, all at the same time; "
            "no ask waits for another one's answer.\n\n" + "\n\n".join(parts) + "\n\n"
            f"Not needed: {COMMAND} skip <change> <ask> --reason <why>. Give nobody a date that no answer gave you "
            f"({COMMAND} status). You are told this once.")


def _when(at: float) -> str:
    return dt.datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M")


def shown(name: str, st: dict) -> str:
    if st["state"] == "not needed":
        return f"{name}: not needed ({st['why']})"
    if st["state"] == "missing":
        return f"{name}: NOT ASKED"
    text = f"{name}:" + (f" asked {st['ask']['who']} {_when(st['ask']['at'])}" if st["ask"] else "")
    if st["state"] in ("asked", "late"):
        return text + (", no answer, ASK AGAIN" if st["state"] == "late" else ", no answer yet")
    a = st["answer"]
    date = f", date {a['date']}" if a.get("date") else ""
    return (text + f" -> {a['said']}{date}" + (f" from {a['who']}" if a.get("who") else "")
            + (f" ({a['link']})" if a.get("link") else "") + (", ASK FOR AN EXCEPTION" if st["state"] == "paused" else ""))


def status(ws: Path, now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    rules, ledgers, out = parse_rules(setting("READY_ASKS_REPOS")), Ledgers(ws), []
    for key, entry in sorted(load(ws).items()):
        facts = entry["facts"]
        names = needed(ws, key, entry, rules, ledgers)
        if facts and facts["state"] == "MERGED" and not names:
            continue
        asks = [shown(n, ask_state(n, entry, key, ledgers, now, again_s())) for n in names]
        what = " | ".join(asks) or ("not read from GitHub yet" if not facts else "still being built, nothing to ask yet"
                                    if not is_ready(key, entry, ledgers) else "no ask needed")
        out.append(f"{key} ({'?' if not facts else facts['state'].lower()}"
                   f"{' draft' if facts and facts['draft'] else ''}"
                   f"{'' if not facts or fresh(entry, now) else ', facts from ' + _when(facts['at'])}) {what}")
    if not out:
        return "no open change"
    return "\n".join(out) + ("\nTell somebody a date only if an answer above gave it. The date of a pause doesn't count: "
                             "ask for an exception first.")


# --- the hooks ----------------------------------------------------------------------------------

def opened(payload: dict) -> tuple:
    """(whether the call changed a pull request, the pull requests it opened)."""
    if payload.get("tool_name") != "Bash":
        return False, []
    call, said = payload.get("tool_input") or {}, payload.get("tool_response")
    verbs = GH_PR.findall(HEREDOC.sub(r" \3", str(call.get("command") or "")))
    if not {"create", "new"} & set(verbs):
        return bool(verbs), []
    text = str(said.get("stdout") or "") if isinstance(said, dict) else str(said or "")
    alone = [line.strip() for line in text.splitlines() if PR_LINK.fullmatch(line.strip())]
    links = alone or (PR_LINK.findall(text) if len(set(PR_LINK.findall(text))) == 1 else [])
    return True, ["{}#{}".format(*owner_asks.pr_ref(link)) for link in dict.fromkeys(links)]


def start_refresh(ws: Path, now: float, gap: float = REFRESH_GAP_S) -> None:
    stamp = record_path(ws).with_suffix(".refresh")
    try:
        if now - stamp.stat().st_mtime < gap:
            return
    except OSError:
        pass
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.touch()
    subprocess.Popen([sys.executable, str(HERE / "ready_asks.py"), "refresh"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def reread(ws: Path, now: float) -> None:
    if any(not e["facts"] or now - e["facts"]["at"] > REREAD_S for e in load(ws).values()):
        start_refresh(ws, now)


def hook(payload: dict, ws: Path) -> str:
    now, event = time.time(), payload.get("hook_event_name")
    if event == "PostToolUse":
        changed, links = opened(payload)
        if links:
            with changing(ws) as record:
                for key in links:
                    record.setdefault(key, new_entry(now))
        if changed and load(ws):
            start_refresh(ws, now, gap=0)
        else:
            reread(ws, now)
        return ""
    if event != "Stop":
        return ""
    reread(ws, now)
    return turn_end(ws, now)


# --- commands -------------------------------------------------------------------------------------

def _key(text: str) -> str:
    try:
        return "{}#{}".format(*owner_asks.pr_ref(text))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("status", "refresh", "hook"):
        sub.add_parser(name)
    for name in ("add", "drop", "ready", "need", "ask", "answer", "skip"):
        p = sub.add_parser(name)
        p.add_argument("pr", type=_key)
        if name in ("need", "ask", "answer", "skip"):
            p.add_argument("name")
        if name == "answer":
            p.add_argument("said", choices=("yes", "no", "pause"))
            p.add_argument("--date", default="", help="the date the answer gave, in its own words")
        if name in ("ask", "answer"):
            p.add_argument("--link", required=name == "answer", default="", help="link or id of the message")
        if name in ("need", "ask", "answer"):
            p.add_argument("--who", required=name == "ask", default="")
        if name == "skip":
            p.add_argument("--reason", required=True)
    return ap


def change(args, entry: dict, now: float) -> None:
    if args.cmd == "ready":
        entry["ready"] = now
    elif args.cmd == "need":
        entry["need"][args.name] = args.who
    elif args.cmd == "ask":
        if args.name != "owner":  # the owner's asks live in the ledger that every tool reads
            entry["asks"].setdefault(args.name, []).append({"who": args.who, "at": now, "link": args.link})
        entry["skip"].pop(args.name, None)
    elif args.cmd == "answer":
        entry["answers"][args.name] = {"said": args.said, "who": args.who, "at": now, "link": args.link,
                                       "date": args.date}
    elif args.cmd == "skip":
        entry["skip"][args.name] = args.reason


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    if args.cmd == "hook":
        try:
            payload = json.load(sys.stdin)
            text = hook(payload, workspace()) if watched() else ""
        except Exception as exc:  # noqa: BLE001 - a fault here must never hold a turn
            print(f"ready-asks: not checked ({type(exc).__name__}: {exc})", file=sys.stderr)
            return 0
        if text:
            print(json.dumps({"decision": "block", "reason": text}))
        return 0
    ws = workspace()
    try:
        if args.cmd == "ask" and args.name == "owner":
            repo, number = owner_asks.pr_ref(args.pr)
            owner_asks.record(owner_asks.path(ws), "", [(repo, number, owner_asks.head_sha(repo, number))],
                              kind="merge", link=args.link)
        if args.cmd not in ("status", "refresh"):
            with changing(ws) as record:
                if args.cmd == "drop":
                    record.pop(args.pr, None)
                else:
                    change(args, record.setdefault(args.pr, new_entry(time.time())), time.time())
        for line in refresh(ws):
            print(line, file=sys.stderr)
        if args.cmd != "refresh":
            print(status(ws))
    except (ValueError, OSError) as exc:
        print(f"ready-asks: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
