#!/usr/bin/env python3
"""A backlog of held owner-directed proactive files is delivered as: fresh files as today, an open
question alone whatever its age, and ONE summary for the rest.

  a) the policy: questions come from names, never words; stale, question and lone-stale rules
  b) three weeks, 40 files: what the owner DM receives, what is archived and why
  c) results/undelivered/ and results/archive/ are never read, summarised or re-sent
  d) a crash between the summary and the archiving: no original sent, the summary sent once
  e) two drains folding the same files: one summary, each file archived once
  f) an ordinary install with no backlog: files go out as before

Run: python3 tests/gateway-proactive-backlog.test.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402
isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
sys.path.insert(0, str(REPO / "src"))
_ISO = Path(tempfile.mkdtemp(prefix="gw-backlog-"))
for _k in ("task", "result", "state"):
    (_ISO / _k).mkdir()
ROOM = "!SharedTeamRoomAbCd:ag2.space"
OWNER_DM = "!OwnerDmRoomXyZ:ag2.space"
os.environ.update({
    "HOME": str(_ISO / "home"), "CLAUDE_CONFIG_DIR": str(_ISO / "claude"),
    "REMOTE_TASK_TOKEN": "https://gw.example/relay|test-token", "REMOTE_PROACTIVE_ROOM": ROOM,
    "AGENT_CONNECT_TASK_DIR": str(_ISO / "task"), "AGENT_CONNECT_RESULT_DIR": str(_ISO / "result"),
    "AGENT_CONNECT_STATE_DIR": str(_ISO / "state"),
})
import proactive_backlog as pb  # noqa: E402
from ag2_sparrow import remote_gateway_bridge as gb  # noqa: E402

FAILS: list[str] = []
DAY = 86400
NOW = time.time()


def check(cond: bool, msg: str) -> None:
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def workspace() -> Path:
    ws = Path(tempfile.mkdtemp(dir=_ISO, prefix="ws-"))
    for d in ("results/archive", "results/undelivered", "state"):
        (ws / d).mkdir(parents=True)
    return ws


def put(ws: Path, name: str, text: str, age_days: float, sub: str = "") -> Path:
    p = ws / "results" / sub / name
    p.write_text(text, encoding="utf-8")
    t = NOW - age_days * DAY
    os.utime(p, (t, t))
    return p


def drain(ws: Path, question_open=None) -> list:
    posts: list = []

    def _fake_req(method, path, payload=None, timeout=None, **_kw):
        if method == "POST":
            posts.append(payload.get("body", ""))
        return {"ok": True, "event_id": f"$evt{len(posts)}"}

    saved = (gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR, gb.PROACTIVE_ROOM, gb._req, gb.PROACTIVE_CLAIM_GATE,
             gb._log, gb.BACKLOG_QUESTION_OPEN)
    gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = ws / "results", ws / "results" / "archive"
    gb.PROACTIVE_ROOM, gb._req, gb.PROACTIVE_CLAIM_GATE = ROOM, _fake_req, None
    gb._log, gb.BACKLOG_QUESTION_OPEN = (lambda line: None), question_open
    gb._ROUTING.update(owner_dm=OWNER_DM, loaded=True, next=time.time() + 3600)
    try:
        gb._post_proactive()
    finally:
        (gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR, gb.PROACTIVE_ROOM, gb._req, gb.PROACTIVE_CLAIM_GATE,
         gb._log, gb.BACKLOG_QUESTION_OPEN) = saved
        gb._ROUTING.update(owner_dm="", loaded=False, next=0.0)
    return posts


def policy() -> None:
    held = [("proactive-1.txt", NOW - 3 * DAY), ("proactive-2.txt", NOW - 2 * DAY), ("proactive-3.txt", NOW - 600),
            ("proactive-backlog-abc.txt", NOW - 5 * DAY)]
    p = pb.plan(held, NOW)
    check(p == {"proactive-1.txt", "proactive-2.txt"}, f"a) old files fold, fresh ones and a summary never, got {p}")
    check(pb.plan([("proactive-5.txt", NOW - 9 * DAY)], NOW) == set(), "a) one lone stale file is sent as today")
    check(pb.plan([("proactive-5.txt", NOW - 600), ("proactive-6.txt", NOW - 300)], NOW) == set(),
          "a) fresh files are never folded")
    q = [("proactive-ask-1-2-abc.to-ag2space.txt", NOW - 9 * DAY), ("proactive-ask-3-4-def-pointer.txt", NOW - 9 * DAY),
         ("proactive-ask-5-6-fed.txt", NOW - 9 * DAY), ("proactive-7.txt", NOW - 9 * DAY),
         ("proactive-8.txt", NOW - 9 * DAY)]
    got = pb.plan(q, NOW, lambda i: False if i != "ask-5-6-fed" else True)
    check(set(got) == {"proactive-ask-1-2-abc.to-ag2space.txt", "proactive-ask-3-4-def-pointer.txt",
                       "proactive-7.txt", "proactive-8.txt"}, f"a) a closed old question folds, an open one never, got {got}")
    for hook in (None, lambda i: None, lambda i: 1 / 0):
        got = pb.plan(q, NOW, hook)
        check(set(got) == {"proactive-7.txt", "proactive-8.txt"}, f"a) an unknown or failing store keeps every question ({hook})")
    check(pb.question_id("proactive-ask-1-2-abc.by-w1.to-ag2space.txt") == "ask-1-2-abc",
          "a) the ask id survives worker and destination tags")


def three_weeks() -> None:
    ws = workspace()
    for i in range(7):
        put(ws, f"proactive-update-{i}.txt", f"Update {i} is ready to install.\n", 21 - i * 3 if i < 6 else 0.01)
    for i in range(25):
        put(ws, f"proactive-r{i:02d}.txt", f"Reminder {i}: old thing\n", 20 - i * 0.5)
    put(ws, "proactive-ask-1700000000000-11-aaaaaa.txt", "Question for you: keep A?\n", 15)
    put(ws, "proactive-ask-1700000000001-11-bbbbbb.to-ag2space.txt", "Question for you: keep B?\n", 14)
    put(ws, "proactive-ask-1700000000002-11-cccccc.txt", "Question for you: closed one?\n", 13)
    for i in range(3):
        put(ws, f"proactive-f{i}.txt", f"Fresh {i}\n", 0.01 * (3 - i))
    put(ws, "proactive-old-set-aside.txt", "set aside on purpose\n", 40, "undelivered")
    put(ws, "proactive-already.txt", "already delivered\n", 40, "archive")
    n = len(list((ws / "results").glob("proactive-*.txt")))
    open_q = lambda i: False if i == "ask-1700000000002-11-cccccc" else True  # noqa: E731
    first = drain(ws, open_q)
    second = drain(ws, open_q)
    check(n == 38, f"b) {n} files wait in results (40 with the two set aside)")
    check(first == ["Question for you: keep A?", "Question for you: keep B?", "Fresh 0", "Fresh 1", "Fresh 2",
                    "Update 6 is ready to install."],
          f"b) pass 1 sends the two open questions and the fresh files, got {first}")
    check(len(first) == 6 and len(second) == 1, f"b) pass 1 sends 6, pass 2 sends the one summary, got {len(first)}, {len(second)}")
    s = second[0] if second else ""
    print("      summary:\n      " + s.replace("\n", "\n      "))
    check(s.startswith("32 older messages") and s.count("\n- ") == 6 and "earlier ones" in s,
          "b) the summary counts the 32 folded files and lists five plus a remainder")
    left = sorted(p.name for p in (ws / "results").glob("proactive-*.txt"))
    check(left == [], f"b) nothing is left waiting, got {left}")
    arch = sorted(p.name for p in (ws / "results" / "archive").iterdir())
    check(sum("-summarised-" in a for a in arch) == 32 and len(arch) == 40,
          f"b) 32 originals archived as summarised; 6 sent, 1 summary and 1 earlier file as before, got {len(arch)}")
    check([p.name for p in (ws / "results" / "undelivered").iterdir()] == ["proactive-old-set-aside.txt"],
          "c) the set-aside file is untouched")
    check("set aside on purpose" not in "".join(first + second) and "already delivered" not in "".join(first + second),
          "c) neither results/undelivered nor results/archive is read or sent")


def crash_and_race() -> None:
    ws = workspace()
    for i in range(3):
        put(ws, f"proactive-r{i}.txt", f"Reminder {i}\n", 5 + i)
    saved_log, saved_dir, saved_arch = gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR
    gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = (lambda line: None), ws / "results", ws / "results" / "archive"
    real_rename, calls = Path.rename, []

    def dying(self, target):
        if "-summarised-" in str(target):
            raise KeyboardInterrupt("crash")
        return real_rename(self, target)

    Path.rename = dying
    try:
        try:
            gb._fold_backlog(sorted((ws / "results").glob("proactive-r*.txt")))
        except KeyboardInterrupt:
            calls.append("crashed")
    finally:
        Path.rename = real_rename
    summaries = list((ws / "results").glob("proactive-backlog-*.txt"))
    check(calls == ["crashed"] and len(summaries) == 1, "d) the crash left the summary written")
    for c in (ws / "results").glob("proactive-r*.sending.*"):
        real_rename(c, c.with_name(c.name.split(".sending.")[0] + ".sending.999999999.1"))
    gb._recover_orphan_proactive()
    gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = saved_log, saved_dir, saved_arch
    posts = drain(ws)
    check(len(posts) == 1 and posts[0].startswith("3 older messages"), f"d) after recovery only the summary goes out, got {posts}")
    check(len([p for p in (ws / "results" / "archive").iterdir() if "-summarised-" in p.name]) == 3,
          "d) and the originals end archived as summarised")

    ws = workspace()
    for i in range(3):
        put(ws, f"proactive-r{i}.txt", f"Reminder {i}\n", 5 + i)
    gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = (lambda line: None), ws / "results", ws / "results" / "archive"
    try:
        files = sorted((ws / "results").glob("proactive-r*.txt"))
        gb._fold_backlog(files)
        gb._fold_backlog(files)
        names = [p.name for p in (ws / "results").glob("proactive-backlog-*.txt")]
        check(len(names) == 1, f"e) a second drain folding the same files writes no second summary, got {names}")
        check(len(list((ws / "results" / "archive").iterdir())) == 3, "e) each original is archived once")
    finally:
        gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = saved_log, saved_dir, saved_arch


def ordinary() -> None:
    ws = workspace()
    for i in range(3):
        put(ws, f"proactive-{i}.txt", f"Note {i}\n", 0.01 * (3 - i))
    got = drain(ws)
    check(got == ["Note 0", "Note 1", "Note 2"], f"f) fresh files go out unchanged, in order, got {got}")
    check(not list((ws / "results").glob("proactive-backlog-*")), "f) and no summary is written")


def main() -> int:
    policy()
    three_weeks()
    crash_and_race()
    ordinary()
    print(f"\n{'FAIL' if FAILS else 'PASS'}: {len(FAILS)} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
