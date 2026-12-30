#!/usr/bin/env python3
"""A backlog of held owner-directed proactive files is delivered as: everything fresh, answers, open
questions and private notices as without the rule, and ONE summary per writer for a flood of old plain notices.

  a) the policy: only plain notices and closed questions fold; per writer; more than five; older than a day
  b) a flood among other kinds: answers, a task message, owner notices (this owner's and another's), an open
     question, an attachment, a skip marker and a file in undelivered/ all end exactly as without the rule
  c) crash halfway through archiving: no original goes out singly, the summary goes out once
  d) five and six old files; three-hour-old files; the count in the text is the number claimed
  e) a file an earlier gate would drop or hold is never folded
  f) 150 old notices in two writers: one summary each, nothing lost, one pass; 40 old answers all arrive whole
  g) an ordinary install: fresh files go out unchanged, in order

Run: python3 tests/gateway-proactive-backlog.test.py
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402

gb, _IMPORT_READS = isolate_then_import(env={"REMOTE_PROACTIVE_ROOM": ""})
from _helpers import proactive_lane as pl  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import proactive_backlog as pb  # noqa: E402
import proactive_routing  # noqa: E402

ISO = pl.scratch("gw-backlog-")
check = pl.Checks()
NOW = time.time()
H = 3600


def nid(i: int, tags: str = "") -> str:
    return f"proactive-{1700000000000 + i}{tags}.txt"


def put(lane, name: str, text: str, age_h: float) -> Path:
    p = lane.write(name, text)
    os.utime(p, (NOW - age_h * H, NOW - age_h * H))
    return p


def drain(lane, plan_off: bool = False) -> None:
    saved = gb._backlog_plan
    if plan_off:
        gb._backlog_plan = lambda: (set(), set())
    try:
        lane.drain()
    finally:
        gb._backlog_plan = saved


def bodies(lane) -> list:
    return [p.get("body", "") for p in lane.posts]


def archived(lane, marker: str = "") -> list:
    return sorted(p.name for p in (lane.results / "archive").rglob("*.txt") if marker in p.name)


def summaries(lane) -> list:
    return sorted(p.name for p in lane.results.glob("proactive-backlog-*.txt"))


def policy() -> None:
    old = [(nid(i), NOW - 25 * H) for i in range(6)]
    check(pb.plan(old[:5], NOW) == set(), "a) five old files are all sent whole")
    check(pb.plan(old, NOW) == {n for n, _ in old}, "a) six files 25 hours old fold")
    check(pb.plan([(n, NOW - 47 * H) for n, _ in old], NOW) == {n for n, _ in old}, "a) six files 47 hours old fold")
    check(pb.plan([(n, NOW - 3 * H) for n, _ in old], NOW) == set(), "a) six files 3 hours old are sent whole")
    mixed = old + [(nid(9), NOW - 600), ("proactive-backlog-abc.txt", NOW - 5 * 24 * H)]
    check(pb.plan(mixed, NOW) == {n for n, _ in old}, "a) a fresh file and an earlier summary never fold")
    other = [("proactive-result-task-1-1.txt", 0), ("proactive-about-task-1--2.txt", 0),
             (proactive_routing.owner_notice_filename("tok", "@a:x", "@o:x", "!r:x"), 0), ("proactive-expires-at-0000000001-5.txt", 0),
             ("proactive-cron-x.txt", 0), ("proactive-5.txt.bak", 0)]
    check(pb.plan(other * 3 + [(f"proactive-result-task-{i}-1.txt", 0) for i in range(9)], NOW) == set(),
          "a) answers, task messages, owner notices, expiring and unknown names never fold")
    core = [(nid(i), NOW - 30 * H) for i in range(6)] + [(nid(10 + i, ".by-w1"), NOW - 30 * H) for i in range(5)]
    check(pb.plan(core, NOW) == {n for n, _ in core[:6]}, "a) the count of more than five is per writer")
    qs = [(f"proactive-ask-{i}-1-a{t}.txt", NOW - 30 * H) for i in range(9) for t in ("", "-pointer")] + [(nid(i), NOW - 30 * H) for i in range(3)]
    check(pb.plan(qs, NOW) == set(), "a) questions never fold, open, closed or a card's pointer, and never fill up a group")


def stems() -> None:
    for service in ("slack", "telegram", "discord", "gateway"):
        names = [f"proactive-{service}-bridge-restarted-{1700000000 + i}.txt" for i in range(6)]
        check(pb.plan([(n, NOW - 30 * H) for n in names], NOW) == set(names) and
              pb.plan([(n, NOW - 30 * H) for n in names[:5]], NOW) == set(),
              f"h) six old {service} restart notices fold, five do not")
        lane = pl.Lane(gb, ISO)
        for i, n in enumerate(names):
            put(lane, n, f"The {service} bridge exited and was automatically restarted. {i}\n", 30 + i)
        drain(lane), drain(lane)
        got = bodies(lane)
        check(len(got) == 1 and got[0].startswith("6 older messages from me") and len(archived(lane, "-summarised-")) == 6,
              f"h) the six {service} restart notices are one summary, got {len(got)} message(s)")
    for stem in ("refusal", "watcher"):
        lane = pl.Lane(gb, ISO)
        names = [f"proactive-{stem}-{1700000000 + i}.txt" for i in range(10)]
        check(pb.plan([(n, NOW - 30 * H) for n in names], NOW) == set(), f"h) {stem} notices never fold")
        for i, n in enumerate(names):
            put(lane, n, f"Notice {stem} {i}\n", 30 + i)
        drain(lane), drain(lane)
        check(len(bodies(lane)) == 10 and not summaries(lane) and not archived(lane, "-summarised-")
              and all(any(f"Notice {stem} {i}" in b for b in bodies(lane)) for i in range(10)),
              f"h) a flood of ten old {stem} notices arrives whole, one by one")
    other = [f"proactive-slack-bridge-{k}-{1700000000 + i}.txt" for i in range(3)
             for k in ("restarting-repeatedly", "restarting-disconnected", "auth-failed-r17000")]
    check(pb.plan([(n, NOW - 30 * H) for n in other], NOW) == set(), "h) the other bridge notices never fold")


def flood() -> None:
    def build(lane):
        with pl.known_owner(gb):
            agent = gb._reenroll_identity()
            mine = proactive_routing.owner_notice_filename("n-mine", agent, pl.owner_of(agent), lane.owner_dm)
            theirs = proactive_routing.owner_notice_filename("n-theirs", agent, "@someone-else:ag2.space", lane.owner_dm)
        for i in range(8):
            put(lane, nid(i), f"Reminder {i}\n", 30 + i)
        for i in range(7):
            put(lane, nid(20 + i, ".by-w1.to-ag2space"), f"Worker note {i}\n", 30 + i)
        for i in range(5):  # with the two owner notices below this writer holds seven old files
            put(lane, nid(40 + i, ".to-ag2space"), f"Destined {i}\n", 30 + i)
        put(lane, nid(50), "Fresh one\n", 0.1)
        for i in range(3):
            put(lane, f"proactive-result-task-aaa{i}-1.txt", f"Answer {i}\n", 30)
        put(lane, "proactive-about-task-abc--1700000000000.txt", "About a task\n", 30)
        put(lane, mine, "SECRETNOTICE for this owner\n", 30)
        put(lane, theirs, "SECRETNOTICE for another owner\n", 30)
        put(lane, "proactive-ask-1700000000001-11-aaaaaa.txt", "Question open?\n", 30)
        put(lane, "proactive-ask-1700000000002-11-cccccc.txt", "Question closed?\n", 30)
        put(lane, nid(60), "Has a file\n[attach: /nonexistent/report.pdf]\n", 30)
        put(lane, nid(61), "[no-send]\nnothing\n", 30)
        put(lane, "undelivered/proactive-set-aside.txt", "SETASIDE\n", 90) if (lane.results / "undelivered").mkdir(exist_ok=True) is None else None
        return [mine, theirs, "proactive-ask-1700000000001-11-aaaaaa.txt", "proactive-ask-1700000000002-11-cccccc.txt", nid(60), nid(61),
                "proactive-about-task-abc--1700000000000.txt"] + [f"proactive-result-task-aaa{i}-1.txt" for i in range(3)]

    lane, base = pl.Lane(gb, ISO), pl.Lane(gb, ISO)
    special, _ = build(lane), build(base)
    drain(lane)
    names = summaries(lane)
    check(len(names) == 2 and sum(n.endswith(".by-w1.to-ag2space.txt") for n in names) == 1,
          f"b) each summary keeps its writer's tags, got {names}")
    drain(lane)
    drain(base, plan_off=True), drain(base, plan_off=True)
    stems = [Path(n).stem for n in special]
    check([lane.where(s) for s in stems] == [base.where(s) for s in stems],
          f"b) answers, task message, notices, open question, attachment and skip marker end as without the rule: "
          f"{[lane.where(s) for s in stems]}")
    sent = [b for b in bodies(lane) if "older message" in b]
    check(len(sent) == 2, f"b) one summary per writer, got {len(sent)}")
    check(any(b.startswith("8 older messages from me didn't reach you") for b in sent)
          and any(b.startswith("7 older messages from me didn't reach you") for b in sent),
          f"b) the counts are 8 (plain notices) and 7 (the worker's), got {[b.split(chr(10))[0][:30] for b in sent]}")
    check(sorted(summaries(lane)) == [] and True, "b) the summaries were delivered")
    check(not any("SECRETNOTICE" in b for b in sent) and not any("Answer" in b or "About a task" in b for b in sent),
          "b) no owner notice, answer or task message is in a summary")
    check(sorted(b for b in bodies(lane) if "SECRETNOTICE" in b) == sorted(b for b in bodies(base) if "SECRETNOTICE" in b),
          "b) the owner notices are posted exactly as without the rule")
    text = "\n".join(bodies(lane))
    check(all(w in text for w in ("Fresh one", "Destined 0", "Destined 1", "Question open?", "Question closed?", "Answer 0", "Answer 2")),
          "b) fresh, five-or-fewer old, both questions and answers arrive whole")
    singles = [b for b in bodies(lane) if "older message" not in b]
    check(not any("Reminder 3" in b or "Worker note 3" in b for b in singles), "b) the folded notices are not sent singly")
    check(len(archived(lane, "-summarised-")) == 15, f"b) 15 originals archived as summarised, got {len(archived(lane, '-summarised-'))}")
    check((lane.results / "undelivered" / "proactive-set-aside.txt").exists() and "SETASIDE" not in "".join(bodies(lane)),
          "b) a file set aside in undelivered/ is never read, summarised or sent")
    check(not list(lane.results.glob("proactive-backlog-*.members")), "b) the summary records are archived once done")


def crash() -> None:
    lane = pl.Lane(gb, ISO)
    for i in range(6):
        put(lane, nid(i), f"Reminder {i}\n", 30 + i)
    real, seen = gb.undelivered_quarantine.rename_noreplace, []

    def dying(src, target, log=None):
        if "-summarised-" in str(target):
            seen.append(target)
            if len(seen) == 2:
                raise KeyboardInterrupt("crash")
        return real(src, target, log)

    gb.undelivered_quarantine.rename_noreplace = dying
    try:
        try:
            drain(lane)
        except KeyboardInterrupt:
            pass
    finally:
        gb.undelivered_quarantine.rename_noreplace = real
    check(len(archived(lane, "-summarised-")) == 1 and len(summaries(lane)) == 1, "c) one original archived, the summary written")
    for c in lane.results.glob("proactive-1*.sending.*"):
        c.rename(c.with_name(c.name.split(".sending.")[0] + ".sending.999999999.1"))
    lane.restart()
    drain(lane), drain(lane)
    sent = bodies(lane)
    check(len(sent) == 1 and sent[0].startswith("6 older messages"), f"c) after the crash only the one summary goes out, got {sent}")
    check(len(archived(lane, "-summarised-")) == 6 and not list(lane.results.glob("proactive-1*.txt")),
          "c) all six end archived as summarised, none left waiting")
    check(not list(lane.results.glob("*.members")), "c) and the record is archived")


def counts() -> None:
    for n, age, folds in ((5, 30, False), (6, 30, True), (6, 3, False), (6, 47, True)):
        lane = pl.Lane(gb, ISO)
        for i in range(n):
            put(lane, nid(i), f"Weekend {i}\n", age + i * 0.1)
        drain(lane), drain(lane)
        got = bodies(lane)
        ok = (len(got) == 1 and got[0].startswith(f"{n} older messages from me didn't reach you")) if folds else \
            (len(got) == n and all(any(f"Weekend {i}" in g for g in got) for i in range(n)) and not summaries(lane))
        check(ok, f"d) {n} files {age} hours old: {'one summary' if folds else 'all whole'}, got {len(got)} message(s)")
    lane = pl.Lane(gb, ISO)
    for i in range(5):
        put(lane, nid(i), f"Weekend {i}\n", 30)
    put(lane, nid(7), "Has a file\n[attach: /nonexistent/report.pdf]\n", 30)
    put(lane, nid(8), "[no-send]\nnothing\n", 30)
    drain(lane), drain(lane)
    check(not summaries(lane) and sum("Weekend" in b for b in bodies(lane)) == 5,
          "d) five old notices beside an old attachment file and a skip-marker file are not counted as six")
    lane = pl.Lane(gb, ISO)
    for i in range(6):
        put(lane, nid(i), f"Weekend {i}\n", 30)
    saved = gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR
    gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = (lambda line: None), lane.results, lane.results / "archive"
    try:
        gb._fold_backlog([lane.results / nid(0), lane.results / nid(1)], set())  # the other four were taken elsewhere
        text = (lane.results / summaries(lane)[0]).read_text()
    finally:
        gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = saved
    check(text.startswith("2 older messages from me didn't reach you ") and "The newest 2:" in text,
          f"d) the count in the text is the number claimed, got {text.splitlines()[0]}")


def gate_order() -> None:
    lane = pl.Lane(gb, ISO)
    for i in range(7):
        put(lane, nid(i), f"Reminder {i}\n", 30)
    saved = gb._home_of_unsent
    gb._home_of_unsent = lambda name: gb._archive_dir() if name == nid(3) else False
    try:
        drain(lane), drain(lane)
    finally:
        gb._home_of_unsent = saved
    check(len(archived(lane, Path(nid(3)).stem)) == 1 and not archived(lane, Path(nid(3)).stem + "-summarised"),
          "e) a file an earlier gate sends to the archive is archived by that gate, never folded")
    check(bodies(lane) and bodies(lane)[0].startswith("6 older messages") and "Reminder 3" not in bodies(lane)[0],
          f"e) and the summary counts the other six, got {bodies(lane)[:1]}")


def stress() -> None:
    lane = pl.Lane(gb, ISO)
    for i in range(100):
        put(lane, nid(i), f"Reminder {i}\n", 25 + i % 400)
    for i in range(50):
        put(lane, nid(200 + i, ".by-w1.to-ag2space"), f"Worker note {i}\n", 25 + i)
    start = time.time()
    drain(lane)
    one_pass = time.time() - start
    drain(lane)
    got = bodies(lane)
    check(len(got) == 2 and sorted(g.split(" ")[0] for g in got) == ["100", "50"] and len(archived(lane, "-summarised-")) == 150
          and not list(lane.results.glob("proactive-1*.txt")) and not list(lane.results.glob("*.sending*")),
          f"f) 150 old notices: one summary per writer (100 and 50), all 150 archived, none waiting ({[g[:12] for g in got]})")
    check(one_pass < 30, f"f) one pass over 150 files took {one_pass:.1f} s")
    lane = pl.Lane(gb, ISO)
    for i in range(40):
        put(lane, f"proactive-result-task-b{i:02d}-1.txt", f"Answer {i}\n", 26 + i)
    start = time.time()
    drain(lane)
    took = time.time() - start
    check(len(bodies(lane)) == 40 and not summaries(lane), f"f) 40 old answers all arrive whole, got {len(bodies(lane))}")
    print(f"      40 old answers: {len(bodies(lane))} messages in one pass, {took:.1f} s")


def six_old(lane, n: int = 6) -> list:
    return [put(lane, nid(i), f"Reminder {i}\n", 30 + i) for i in range(n)]


def with_dirs(lane):
    class _Ctx:
        def __enter__(self):
            self.saved = gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR
            gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = (lambda line: None), lane.results, lane.results / "archive"

        def __exit__(self, *exc):
            gb._log, gb.RESULTS_DIR, gb.ARCHIVE_RESULTS_DIR = self.saved

    return _Ctx()


def edges() -> None:
    lane = pl.Lane(gb, ISO)
    with with_dirs(lane):
        check(gb._claim_proactive(lane.results / "proactive-9.txt") is None, "i) a claim on a file another drain took is lost, not raised")
        check(gb._plain_text(lane.results / "proactive-9.txt") is False, "i) a file that cannot be read is not plain text")
        check("- (no text)" in gb.proactive_backlog.summary([(nid(1), NOW, "[dm-only]\n")])[1],
              "i) a file with only markers is listed as having no text")
    # the plan fails: everything is sent as it is
    lane = pl.Lane(gb, ISO)
    six_old(lane)
    real_plan = gb.proactive_backlog.plan
    gb.proactive_backlog.plan = lambda *a, **k: 1 / 0
    try:
        with with_dirs(lane):
            check(gb._backlog_plan() == (set(), set()), "i) a failing plan folds nothing")
        drain(lane)
    finally:
        gb.proactive_backlog.plan = real_plan
    check(len(bodies(lane)) == 6 and not summaries(lane), f"i) with the plan failing all six go out singly, got {len(bodies(lane))}")
    # a file gone between the plan and the fold, and a claim another drain wins
    lane = pl.Lane(gb, ISO)
    files = six_old(lane)
    real_claim = gb._claim_proactive
    gb._claim_proactive = lambda f: None if f.name == files[1].name else real_claim(f)
    files[0].rename(files[0].with_suffix(".gone"))
    try:
        with with_dirs(lane):
            gb._fold_backlog(files, set())
    finally:
        gb._claim_proactive = real_claim
    body = (lane.results / summaries(lane)[0]).read_text()
    check(body.startswith("4 older messages") and files[1].exists() and len(archived(lane, "-summarised-")) == 4,
          f"i) a file gone and a claim lost: the summary counts the 4 claimed and the lost one stays, got {body.splitlines()[0]}")
    # unreadable after the claim, or changed into something that is not plain: handed back, then sent normally
    lane = pl.Lane(gb, ISO)
    files = six_old(lane)
    put(lane, files[2].name, "Now with a file\n[attach: /nonexistent/x.pdf]\n", 31)
    real_read = gb.read_ready_result
    gb.read_ready_result = lambda p: None if ".sending." in p.name and files[3].stem in p.name else real_read(p)
    try:
        with with_dirs(lane):
            gb._fold_backlog(files, set())
    finally:
        gb.read_ready_result = real_read
    check(files[2].exists() and files[3].exists() and not [p for p in lane.results.glob("*.sending*")],
          "i) a file unreadable or changed after its claim is handed back under its own name")
    check(sum("older message" in b for b in bodies(lane)) == 0 and len(archived(lane, "-summarised-")) == 4, "i) and the other four are summarised")
    drain(lane)
    sent = bodies(lane)
    check(any("Now with a file" in b for b in sent) and any("Reminder 3" in b for b in sent),
          "i) the handed-back files are then sent normally")


def write_failures() -> None:
    real = gb._publish_text_whole
    # the summary cannot be written: the files are handed back and go out singly, nothing is lost
    lane = pl.Lane(gb, ISO)
    six_old(lane)

    def no_summary(path, text, mode=0o666):
        if "proactive-backlog-" in Path(path).name:
            raise OSError("disk full")
        return real(path, text, mode)

    gb._publish_text_whole = no_summary
    try:
        drain(lane)
        drain(lane)
    finally:
        gb._publish_text_whole = real
        gb._FOLD_FAILED.clear()
    check(len(bodies(lane)) == 6 and not summaries(lane) and not archived(lane, "-summarised-"),
          f"j) the summary cannot be written: all six go out singly on the next pass, got {len(bodies(lane))}")
    # the record cannot be written after the summary was: handed back, retried, the summary is one message
    lane = pl.Lane(gb, ISO)
    six_old(lane)

    def no_record(path, text, mode=0o666):
        if str(path).endswith(".members"):
            raise OSError("disk full")
        return real(path, text, mode)

    gb._publish_text_whole = no_record
    try:
        drain(lane)
        held = sorted(p.name for p in lane.results.glob("proactive-1*.txt"))
        check(len(held) == 6 and len(summaries(lane)) == 1 and not bodies(lane),
              f"j) the record cannot be written: the summary is out, the six originals are handed back unsent, got {len(held)}")
    finally:
        gb._publish_text_whole = real
    drain(lane), drain(lane)
    sent = [b for b in bodies(lane)]
    check(len(sent) == 1 and sent[0].startswith("6 older messages") and len(archived(lane, "-summarised-")) == 6
          and not list(lane.results.glob("*.members")),
          f"j) retried with the record writable: one summary message, six archived, nothing sent twice, got {len(sent)}")


def ordinary() -> None:
    lane = pl.Lane(gb, ISO)
    for i in range(3):
        put(lane, nid(i), f"Note {i}\n", 0.01 * (3 - i))
    drain(lane)
    check(bodies(lane) == ["Note 0", "Note 1", "Note 2"], f"g) fresh files go out unchanged, in order, got {bodies(lane)}")
    check(not summaries(lane), "g) and no summary is written")


def main() -> int:
    policy()
    stems()
    flood()
    crash()
    counts()
    gate_order()
    stress()
    edges()
    write_failures()
    ordinary()
    return check.exit_code()


if __name__ == "__main__":
    sys.exit(main())
