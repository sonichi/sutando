#!/usr/bin/env python3
"""The owner lookup made when a non-owner task is accepted is short and shared: it carries a short
timeout, and the owner it verified serves the tasks accepted within a short TTL, so they do not
each wait on the registry. That reuse never sends a review to an owner this process did not verify
for it: a result is still bound only after a fresh lookup agrees with the owner recorded at
acceptance, and every send looks the owner up again. The record of accepted tasks is bounded, and
a task that is still live never loses its record.

Run: python3 tests/withheld-review-intake-owner-bounded.test.py
"""
import io
import json
import pathlib
import sys
import tempfile
import urllib.error
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))

from ag2_sparrow import remote_gateway_bridge as m  # noqa: E402

fail = 0
AGENT, OTHER_AGENT = "@agent:ag2.space", "@agent-two:ag2.space"
OWNER, NEW_OWNER = "@owner:ag2.space", "@new-owner:ag2.space"
ROOM = "!review:ag2.space"
BODY = "[channel: !elsewhere:ag2.space]\nrouted output\n"
TTL = getattr(m, "INTAKE_OWNER_TTL_S", 30.0)
CAP = 8


def check(cond, label):
    global fail
    print(("PASS: " if cond else "FAIL: ") + label)
    if not cond:
        fail = 1


with tempfile.TemporaryDirectory() as td:
    root = pathlib.Path(td)
    tasks, results = root / "tasks", root / "results"
    tasks.mkdir()
    results.mkdir()
    m.TASKS_DIR, m.RESULTS_DIR, m._STATE = tasks, results, root / "state"
    m._STATE.mkdir()
    m.ARCHIVE_RESULTS_DIR = results / "archive"
    m.ACK_FIRST_MANIFEST_FILE = m._STATE / "ack-first-manifest.json"
    m._WITHHELD_DM_CACHE = m._STATE / "withheld-review-dm.json"
    m._WITHHELD_CONTROL_DIR = m._STATE / "withheld-review-control-results"
    m._LOG_DIR, m._LOG_FILE, m._LOCK_WS = root / "logs", root / "logs" / "gateway-bridge.log", root
    agent, owner, clock = [AGENT], [OWNER], [5000.0]
    m._reenroll_identity = lambda: agent[0]
    lookups, sent, creates, failing, down = [], [], [], set(), []

    def fake_req(method, path, payload=None, timeout=35, **_kw):
        if path == "/v1/agents":
            lookups.append(timeout)
            if down:
                raise OSError("registry down")
            return {"agents": [{"id": agent[0], "owner": owner[0]}]}
        payload = payload or {}
        if payload.get("op") == "create":
            room = f"!room-for-{owner[0][1:].split(':')[0]}:ag2.space"
            creates.append((room, payload.get("invite")))
            return {"ok": True, "room_id": room}
        if payload.get("op") == "members":
            return {"members": [{"user_id": agent[0]}, {"user_id": owner[0]}]}
        room = payload.get("room_id")
        sent.append((room, payload.get("mentions")))
        if room in failing:
            failing.discard(room)
            raise urllib.error.HTTPError("https://gw/v1/room", 500, "Server Error", {}, io.BytesIO(b"{}"))
        return {"ok": True, "event_id": f"$e{len(sent)}"}

    m._req = fake_req

    def reset(now_owner=OWNER):
        """A fresh process: nothing verified, nothing accepted, the review room known for OWNER."""
        owner[0], agent[0] = now_owner, AGENT
        for name in ("lookups", "sent", "creates", "down"):
            globals()[name].clear()
        failing.clear()
        getattr(m, "_INTAKE_OWNER", {}).update(mxid="", agent="", at=0.0)
        m._ACCEPTED_TASKS.clear()
        m._WITHHELD_TASK_OUTPUT.clear()
        m._REVIEW_ROOM_REFUSALS.clear()
        m._REVIEW_ROOM_CREATE_BACKOFF.clear()
        m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": ROOM, "private": True}))

    def accept(tid, **kw):
        return m._write_task({"id": tid, "task": "hello", "source": "ag2space",
                              "channel_id": "!shared:ag2.space", "access_tier": "team"}, **kw)

    def answer(tid):
        (results / f"{tid}.txt").write_text(BODY, encoding="utf-8")
        return m._guarded_result_body(tid, BODY, queued=True)

    def status(tid):
        return json.loads(m.team_result_guard.withheld_review_artifact(m._STATE, tid, BODY).read_text()).get("status")

    logged = []
    with mock.patch.object(m, "_log", logged.append), \
            mock.patch.object(m, "_intake_owner_clock", lambda: clock[0], create=True), \
            mock.patch.object(m, "ACCEPTED_TASKS_KEPT", CAP, create=True):
        # --- the lookup is short
        reset()
        got = m._intake_owner("team")
        check(got == OWNER and lookups == [10] and getattr(m, "INTAKE_OWNER_TIMEOUT_S", None) == 10
              and lookups[0] < m._REQ_TIMEOUT_S,
              f"the owner lookup at acceptance waits 10 s at most, not the default request timeout ({lookups})")
        reset()
        check(m._gateway_owner() == OWNER and lookups == [m._REQ_TIMEOUT_S],
              f"(unchanged) the lookup made when a result is withheld or sent keeps its timeout ({lookups})")

        # --- one lookup serves the tasks accepted within the TTL
        reset()
        first = accept("task-one")
        clock[0] += TTL - 1
        second = accept("task-two")
        check(first and second and len(lookups) == 1
              and [m._ACCEPTED_TASKS.get(t) for t in ("task-one", "task-two")] == [OWNER, OWNER],
              f"a second task accepted within the TTL makes no second lookup ({len(lookups)} lookups)")
        clock[0] += 2  # TTL + 1 after the reading was taken
        third = accept("task-three")
        check(third and len(lookups) == 2 and m._ACCEPTED_TASKS.get("task-three") == OWNER,
              f"a task accepted after the TTL is verified by a new lookup ({len(lookups)} lookups)")
        check(TTL <= 30.0, f"the TTL is short ({TTL} s)")
        got = answer("task-two")
        check(got[0] == "[no-send]" and status("task-two") == "awaiting_owner"
              and sent and all(r == ROOM for r, _ in sent) and sent[-1][1] == [OWNER] and len(lookups) == 4,
              f"a task accepted on the kept reading is reviewed by its owner, after two fresh lookups ({sent}, {len(lookups)})")

        # --- a failed or empty reading is never kept
        reset()
        down.append(1)
        check(m._intake_owner("team") == "" and len(lookups) == 1, "(unchanged) a failed lookup verifies no owner")
        down.clear()
        check(m._intake_owner("team") == OWNER and len(lookups) == 2,
              f"(unchanged) a failed reading is not kept: the next task looks the owner up ({len(lookups)})")
        reset()
        owner[0] = ""
        empty = m._intake_owner("team")
        owner[0] = OWNER
        check(empty == "" and m._intake_owner("team") == OWNER and len(lookups) == 2,
              f"(unchanged) an empty reading is not kept either ({len(lookups)})")
        check(m._intake_owner("owner") == "" and len(lookups) == 2, "(unchanged) an owner-tier task makes no lookup")

        # --- a kept reading belongs to one agent identity
        reset()
        m._intake_owner("team")
        agent[0] = OTHER_AGENT
        m._intake_owner("team")
        check(len(lookups) == 2, f"a changed agent identity is verified anew, within the TTL ({len(lookups)})")
        agent[0] = AGENT
        m._intake_owner("team")
        m._intake_owner("team")
        check(len(lookups) == 3, f"and its own reading is then kept ({len(lookups)})")

        # --- the owner changes within the TTL, before the task's result: held, nothing sent
        reset()
        accept("task-before")                       # verified: OWNER
        owner[0] = NEW_OWNER                        # relinked
        clock[0] += 1
        accept("task-stale")                        # within the TTL: the kept reading, OWNER
        check(len(lookups) == 1 and m._ACCEPTED_TASKS.get("task-stale") == OWNER,
              f"(setup) the task accepted just after the relink used the kept reading ({len(lookups)})")
        logged.clear()
        got = answer("task-stale")
        check(len(lookups) == 2 and not sent and not creates and got[0] == "[no-send]"
              and "held" in (got[1] or "") and any("HELD" in ln for ln in logged),
              f"its result is held and sent to no one: the fresh lookup at withhold time disagrees ({sent}, {got})")
        clock[0] += 1
        accept("task-after")
        check(len(lookups) == 3 and m._ACCEPTED_TASKS.get("task-after") == NEW_OWNER,
              f"that fresh lookup drops the kept reading: the next task is verified anew, still within the TTL "
              f"({len(lookups)}, {m._ACCEPTED_TASKS.get('task-after')})")
        got = answer("task-after")
        check(got[0] == "[no-send]" and status("task-after") == "awaiting_owner" and creates
              and creates[0][1] == [NEW_OWNER] and sent and all(m_ == [NEW_OWNER] for _, m_ in sent[-1:])
              and all(r == creates[0][0] for r, _ in sent),
              f"and its review goes to the new owner only ({sent}, {creates})")

        # --- the owner changes within the TTL, after the record is bound: the send still catches it
        reset()
        accept("task-warm")                         # the reading is kept from here
        clock[0] += 1
        accept("task-bound")
        failing.add(ROOM)
        got = answer("task-bound")                  # bound to OWNER; the first send fails
        check(len(lookups) == 3 and got[0] is None and status("task-bound") == "pending_dm" and len(sent) == 1,
              f"(setup) the review is bound to the owner and its send failed once ({got}, {len(lookups)})")
        owner[0] = NEW_OWNER
        sent.clear()
        logged.clear()
        kept = dict(getattr(m, "_INTAKE_OWNER", {}))
        got = answer("task-bound")
        check(kept.get("mxid") == OWNER and clock[0] - kept.get("at", 0) < TTL
              and not sent and not creates and got[0] == "[no-send]" and "held" in (got[1] or "")
              and any("HELD" in ln for ln in logged) and status("task-bound") == "pending_dm",
              f"with the old owner still kept for acceptance, the send is held and reaches no one ({sent}, {got})")
        check(getattr(m, "_INTAKE_OWNER", {}).get("mxid") == "",
              "and the kept reading is dropped by the lookup that saw the change")

        # --- the record of accepted tasks is bounded; a live task keeps its record
        reset()
        accept("task-pending")                      # queued: its task file is in tasks/
        m._mark_accepted("task-answered", OWNER)
        (results / "task-answered.txt").write_text("waiting", encoding="utf-8")
        m._mark_accepted("task-sending", OWNER)
        (results / "task-sending.sending-1").write_text("in flight", encoding="utf-8")
        m._mark_accepted("task-claimed", OWNER)
        (tasks / "task-claimed.claimed-core").write_text("id: task-claimed\n", encoding="utf-8")
        staged = accept("task-staged", hold=True)   # ack_first: staged, not yet published
        live = ["task-pending", "task-answered", "task-sending", "task-claimed", "task-staged"]
        check(staged and all(t in m._ACCEPTED_TASKS for t in live), f"(setup) five live tasks are recorded ({staged})")
        most = 0
        for i in range(500):
            m._mark_accepted(f"task-settled-{i}", OWNER)   # nothing of these is left on disk
            most = max(most, len(m._ACCEPTED_TASKS))
        check(most <= CAP + 1 and len(m._ACCEPTED_TASKS) <= CAP,
              f"500 settled tasks later the record holds at most the cap ({most} at its largest, cap {CAP})")
        check(all(t in m._ACCEPTED_TASKS for t in live),
              f"every live task kept its record under that pressure ({[t for t in live if t not in m._ACCEPTED_TASKS]})")
        check("task-settled-499" in m._ACCEPTED_TASKS and "task-settled-0" not in m._ACCEPTED_TASKS,
              "the oldest settled records are the ones dropped, the newest kept")
        got = answer("task-pending")
        check(got[0] == "[no-send]" and status("task-pending") == "awaiting_owner" and sent
              and all(r == ROOM for r, _ in sent),
              f"the long-pending task's result still reaches its owner for review, not held ({got})")

        # more live tasks than the cap: none is dropped, the record exceeds the cap by them only
        reset()
        for i in range(CAP * 2):
            (tasks / f"task-live-{i}.txt").write_text(f"id: task-live-{i}\n", encoding="utf-8")
            m._mark_accepted(f"task-live-{i}", OWNER)
        check(len(m._ACCEPTED_TASKS) == CAP * 2 and all(f"task-live-{i}" in m._ACCEPTED_TASKS for i in range(CAP * 2)),
              f"(worst case) with more live tasks than the cap, none loses its record ({len(m._ACCEPTED_TASKS)})")
        for i in range(CAP * 2):
            (tasks / f"task-live-{i}.txt").unlink()
        m._mark_accepted("task-later", OWNER)
        check(len(m._ACCEPTED_TASKS) <= CAP and "task-later" in m._ACCEPTED_TASKS,
              f"once they settle, the next acceptance brings the record back under the cap ({len(m._ACCEPTED_TASKS)})")

        # the staged-task manifest cannot be read: nothing is dropped on that pass
        reset()
        for i in range(CAP):
            m._mark_accepted(f"task-old-{i}", OWNER)
        m.ACK_FIRST_MANIFEST_FILE.write_text("{not json", encoding="utf-8")
        m._mark_accepted("task-unknown", OWNER)
        check(len(m._ACCEPTED_TASKS) == CAP + 1,
              f"(unchanged) while the staged tasks cannot be read, no record is dropped ({len(m._ACCEPTED_TASKS)})")
        m.ACK_FIRST_MANIFEST_FILE.unlink()
        m._mark_accepted("task-known", OWNER)
        check(len(m._ACCEPTED_TASKS) <= CAP, f"and the next readable pass bounds it again ({len(m._ACCEPTED_TASKS)})")

        # accepted again: the newest record, and its newest owner
        reset()
        m._mark_accepted("task-again", OWNER)
        for i in range(CAP - 1):
            m._mark_accepted(f"task-fill-{i}", OWNER)
        m._mark_accepted("task-again", NEW_OWNER)
        m._mark_accepted("task-over", OWNER)
        check(m._ACCEPTED_TASKS.get("task-again") == NEW_OWNER and "task-fill-0" not in m._ACCEPTED_TASKS,
              f"a task accepted again is the newest record, with the owner verified then ({m._ACCEPTED_TASKS.get('task-again')})")

print("PASS: 0 failure(s)" if not fail else "FAIL: intake owner lookup and accepted-task record")
sys.exit(fail)
