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
    old = [(f"proactive-{i}.txt", NOW - 3 * DAY) for i in range(6)]
    check(pb.plan(old[:5], NOW) == set(), "a) five old files (a normal weekend) are all sent whole")
    check(pb.plan(old, NOW) == {n for n, _ in old}, "a) six old files fold")
    mixed = old + [("proactive-9.txt", NOW - 600), ("proactive-backlog-abc.txt", NOW - 5 * DAY)]
    check(pb.plan(mixed, NOW) == {n for n, _ in old}, "a) a fresh file and an earlier summary never fold")
    q = [("proactive-ask-1-2-abc.to-ag2space.txt", NOW - 9 * DAY), ("proactive-ask-3-4-def-pointer.txt", NOW - 9 * DAY),
         ("proactive-ask-5-6-fed.txt", NOW - 9 * DAY)] + [(f"proactive-{i}.txt", NOW - 9 * DAY) for i in range(4)]
    got = pb.plan(q, NOW, lambda i: i == "ask-5-6-fed")
    check(len(got) == 6 and "proactive-ask-5-6-fed.txt" not in got,
          f"a) closed old questions fold with the rest, an open one never, got {sorted(got)}")
    q += [(f"proactive-x{i}.txt", NOW - 9 * DAY) for i in range(2)]
    for hook in (None, lambda i: None, lambda i: 1 / 0):
        got = pb.plan(q, NOW, hook)
        check(len(got) == 6 and not any("ask" in n for n in got),
              f"a) an unknown or failing store keeps every question ({hook})")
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
    check(s.startswith("32 older messages from me didn't reach you between ") and "The newest 5:" in s
          and s.count("\n- ") == 6 and "- and 27 earlier ones" in s and s.endswith("I kept them all. Ask me if you want to read one.")
          and "UTC" not in s and "results" not in s and "/" not in s,
          "b) the summary counts the 32 folded files, lists five plus a remainder, names no zone or folder")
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
    for i in range(6):
        put(ws, f"proactive-r{i}.txt", f"Reminder {i}\n", 5 + i)
    saved_log, saved_dir, saved_arch = gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR
    gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = (lambda line: None), ws / "results", ws / "results" / "archive"
    real_rename, calls = Path.rename, []
    real_noreplace = gb.undelivered_quarantine.rename_noreplace

    def dying(src, target, log=None):
        if "-summarised-" in str(target):
            raise KeyboardInterrupt("crash")
        return real_noreplace(src, target, log)

    gb.undelivered_quarantine.rename_noreplace = dying
    try:
        try:
            gb._fold_backlog(sorted((ws / "results").glob("proactive-r*.txt")))
        except KeyboardInterrupt:
            calls.append("crashed")
    finally:
        gb.undelivered_quarantine.rename_noreplace = real_noreplace
    summaries = list((ws / "results").glob("proactive-backlog-*.txt"))
    check(calls == ["crashed"] and len(summaries) == 1, "d) the crash left the summary written")
    for c in (ws / "results").glob("proactive-r*.sending.*"):
        real_rename(c, c.with_name(c.name.split(".sending.")[0] + ".sending.999999999.1"))
    gb._recover_orphan_proactive()
    gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = saved_log, saved_dir, saved_arch
    posts = drain(ws)
    check(len(posts) == 1 and posts[0].startswith("6 older messages"), f"d) after recovery only the summary goes out, got {posts}")
    check(len([p for p in (ws / "results" / "archive").iterdir() if "-summarised-" in p.name]) == 6,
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


def weekend_and_claimed_count() -> None:
    for n, want in ((5, [f"Weekend {i}" for i in range(5)]), (6, None)):
        ws = workspace()
        for i in range(n):
            put(ws, f"proactive-w{i}.txt", f"Weekend {i}\n", 2.5 - i * 0.1)
        got = drain(ws) + drain(ws)
        if want is not None:
            check(got == want, f"g) {n} old files are all sent whole, got {got}")
        else:
            check(len(got) == 1 and got[0].startswith("6 older messages from me didn't reach you"),
                  f"g) {n} old files are one summary, got {got}")
    ws = workspace()
    for i in range(6):
        put(ws, f"proactive-w{i}.txt", f"Weekend {i}\n", 2.5 - i * 0.1)
    saved = gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR
    gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = (lambda line: None), ws / "results", ws / "results" / "archive"
    try:
        gb._fold_backlog(sorted((ws / "results").glob("proactive-w[01].txt")))  # the other four were taken elsewhere
        body = next((ws / "results").glob("proactive-backlog-*.txt")).read_text()
    finally:
        gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = saved
    check(body.startswith("2 older messages from me didn't reach you ") and "The newest 2:" in body,
          f"h) the count is the number claimed, got {body.splitlines()[0]}")


def special_files() -> None:
    """An old skip-marker file, one with an attachment, an empty one and an unreadable one in a flood
    end exactly as they do with the backlog rule switched off."""
    def build():
        ws = workspace()
        for i in range(8):
            put(ws, f"proactive-r{i}.txt", f"Reminder {i}\n", 4 + i * 0.1)
        put(ws, "proactive-s1.txt", "[no-send]\nnothing to show\n", 4)
        put(ws, "proactive-s2.txt", "Has a file\n[attach: /nonexistent/report.pdf]\n", 4)
        put(ws, "proactive-s3.txt", "", 4)
        put(ws, "proactive-s4.txt", "unreadable\n", 4).chmod(0)
        return ws

    def outcome(ws, posts):
        arch = [p.name for p in (ws / "results" / "archive").iterdir()]
        out = []
        for s in ("s1", "s2", "s3", "s4"):
            out.append((s, (ws / "results" / f"proactive-{s}.txt").exists(),
                        sum(a.startswith(f"proactive-{s}-summarised") for a in arch),
                        sum(a.startswith(f"proactive-{s}-") for a in arch),
                        sum("Has a file" in p for p in posts) if s == "s2" else 0))
        return out

    ws = build()
    with_rule = outcome(ws, drain(ws) + drain(ws))
    real = gb._backlog_plan
    gb._backlog_plan = lambda: set()
    try:
        ws2 = build()
        without = outcome(ws2, drain(ws2) + drain(ws2))
    finally:
        gb._backlog_plan = real
        for w in (ws, ws2):
            (w / "results" / "proactive-s4.txt").chmod(0o600)
    check(with_rule == without, f"i) skip marker, attachment, empty and unreadable files end as without the rule: {with_rule} vs {without}")
    check(all(r[2] == 0 for r in with_rule), "i) none of them is archived as summarised")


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
    weekend_and_claimed_count()
    special_files()
    ordinary()
    print(f"\n{'FAIL' if FAILS else 'PASS'}: {len(FAILS)} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
