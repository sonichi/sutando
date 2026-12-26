#!/usr/bin/env python3
"""A private review DM whose room was upgraded (HTTP 400 "room upgraded ... Send there instead")
is not re-sent on every scan: the cached room is forgotten, the review is sent once to a new
private room and the result settles; if that room refuses too, the review is reported dropped.
The drain's retry line names the reason (#7030)."""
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
AGENT, OWNER = "@agent:ag2.space", "@owner:ag2.space"
OLD, NEW, FRESH = "!old:ag2.space", "!new:ag2.space", "!fresh:ag2.space"
UPGRADED = json.dumps({"error": "room upgraded; Send there instead", "reason": "room_upgraded",
                       "replacement_room": NEW}).encode()
BODY = "[channel: !elsewhere:ag2.space]\nrouted output\n"


def check(cond, label):
    global fail
    print(("PASS: " if cond else "FAIL: ") + label)
    if not cond:
        fail = 1


def upgraded():
    return urllib.error.HTTPError("https://gw/v1/room", 400, "Bad Request", {}, io.BytesIO(UPGRADED))


def not_in_room():
    body = (b'{"error": "send failed: sender is not in this room (HTTP 403)", "posted": false, '
            b'"reason": "not_in_room"}')
    err = urllib.error.HTTPError("https://gw/v1/room", 403, "Forbidden", {}, io.BytesIO(body))
    err.sparrow_body = io.BytesIO(body)
    return err


def write_task(tasks, tid):
    (tasks / f"{tid}.txt").write_text(
        f"id: {tid}\nsource: ag2space\nchannel_id: !shared:ag2.space\n"
        "task: hello\naccess_tier: team\n", encoding="utf-8")
    m._mark_accepted(tid, OWNER)  # as the bridge does when it accepts a task


with tempfile.TemporaryDirectory() as td:
    root = pathlib.Path(td)
    names = ("TASKS_DIR", "_STATE", "_WITHHELD_DM_CACHE", "_WITHHELD_CONTROL_DIR", "_LOG_DIR",
             "_LOG_FILE", "_LOCK_WS", "LOST_REPLIES_FILE", "_GATEWAY_OWNER_DM_HINT", "_reenroll_identity",
             "_gateway_owner", "_req")
    saved = {n: getattr(m, n) for n in names if hasattr(m, n)}
    saved_output = dict(m._WITHHELD_TASK_OUTPUT)
    tasks = root / "tasks"
    tasks.mkdir()
    m.TASKS_DIR, m._STATE = tasks, root / "state"
    m._WITHHELD_DM_CACHE = m._STATE / "withheld-review-dm.json"
    m._WITHHELD_CONTROL_DIR = m._STATE / "withheld-review-control-results"
    m.LOST_REPLIES_FILE = m._STATE / "lost.json"
    m._LOG_DIR, m._LOG_FILE, m._LOCK_WS = root / "logs", root / "logs" / "gateway-bridge.log", root
    m._GATEWAY_OWNER_DM_HINT = ""
    m._reenroll_identity = lambda: AGENT
    m._gateway_owner = lambda timeout=None: OWNER
    m._WITHHELD_TASK_OUTPUT.clear()
    m._STATE.mkdir(parents=True)

    sent, refusing, created, refusal, creates = [], {OLD}, [FRESH], [upgraded], []

    def fake_req(method, path, payload=None, timeout=35, **_kw):
        if path == "/v1/room" and payload.get("op") == "create":
            creates.append(created[0])
            return {"ok": True, "room_id": created[0]}
        if path == "/v1/room" and payload.get("op") == "members":  # every room reads as owner-only
            return {"members": [{"user_id": AGENT}, {"user_id": OWNER}]}
        if path == "/v1/room" and payload.get("op") == "message":
            sent.append(payload["room_id"])
            if payload["room_id"] in refusing:
                raise refusal[0]()
            return {"ok": True, "event_id": f"$e{len(sent)}"}
        raise AssertionError((method, path, payload))

    def scan_for_a_minute(tid):
        clock, got = [1000.0], []
        with mock.patch.object(m.time, "monotonic", lambda: clock[0]):
            for _ in range(60):  # one scan a second, as the result drain does
                got.append(m._guarded_result_body(tid, BODY))
                clock[0] += 1.0
        return got

    def record_of(tid):
        return json.loads(m.team_result_guard.withheld_review_artifact(m._STATE, tid, BODY).read_text())

    m._req = fake_req
    try:
        # --- the cached review room was upgraded: forgotten, and the review goes to a new room once
        m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": True}))
        write_task(tasks, "task-upgraded")
        got = scan_for_a_minute("task-upgraded")
        check(sent.count(OLD) == 1, f"the upgraded room is sent to once, not every scan ({sent.count(OLD)})")
        check(sent.count(NEW) == 0, "the replacement room the 400 names is not followed unchecked")
        check(sent.count(FRESH) == 2, f"the review is sent once to a new private room ({sent.count(FRESH)})")
        settled = [g for g in got if g[0] is not None]
        check(len(settled) == 60 and all(g == settled[0] for g in settled),
              "the result settles on the first scan and stays settled")
        check((settled[0][0] if settled else None) == "[no-send]",
              "the withheld result is still suppressed from the shared room")
        record = record_of("task-upgraded")
        check((record.get("status"), record.get("dm_room_id")) == ("awaiting_owner", FRESH),
              f"the owner's review is open in the new room ({record.get('status')})")
        cache = json.loads(m._WITHHELD_DM_CACHE.read_text())
        check((cache.get("room_id"), cache.get("private")) == (FRESH, True),
              "the new room is the cached private review room")

        # --- the new room is upgraded too: settled, and the reason and the log say dropped
        sent.clear()
        refusing.update({FRESH, "!fresh2:ag2.space"})
        created[0] = "!fresh2:ag2.space"
        logged = []
        with mock.patch.object(m, "_log", logged.append):
            write_task(tasks, "task-dropped")
            got = scan_for_a_minute("task-dropped")
        check(sent == [FRESH, "!fresh2:ag2.space"], f"one send to each room, then settled ({sent})")
        settled = [g for g in got if g[0] is not None]
        check(len(settled) == 60 and "dropped" in (settled[0][1] or ""),
              "the reason says the owner review was dropped")
        check(any("DROPPED" in line and "upgraded" in line for line in logged),
              "and the log line says dropped and why")
        check((record_of("task-dropped").get("status"), record_of("task-dropped").get("dm_unconfirmed"))
              == ("awaiting_owner", True), "the record is kept on disk, and the owner can decide it")

        # --- a 400 that is not an upgrade stays for retry, with the reason in the drain's log
        sent.clear()
        refusing.clear()
        m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": True}))

        def bad_request(method, path, payload=None, timeout=35, **_kw):
            if payload.get("op") == "message":
                sent.append(payload["room_id"])
                raise urllib.error.HTTPError("https://gw/v1/room", 400, "Bad Request", {},
                                             io.BytesIO(b'{"error": "bad body"}'))
            return fake_req(method, path, payload, timeout)

        m._req = bad_request
        write_task(tasks, "task-bad")
        logged = []
        with mock.patch.object(m, "_log", logged.append), \
                mock.patch.object(m, "_owner_mention_disposition", lambda tid, raw: False):
            for _ in range(8):
                m._deliver_ready("task-bad", tasks / "unused.txt", BODY, 1, set())
        check(sent == [OLD] * 8, f"another 400 is left for retry on the cached room ({len(sent)})")
        lines = [ln for ln in logged if "result guard unavailable for task-bad" in ln]
        check(len(lines) == 4, f"the retry line is rate-limited: 4 lines for 8 passes ({len(lines)})")
        check(bool(lines) and all("private owner review failed" in ln for ln in lines),
              f"and names the reason ({lines[:1]})")

        # --- the refusing room is also the gateway's owner-DM hint, and still reads as private:
        # the re-route skips it and opens a new room, for an upgrade and for a 403 refusal alike
        m._req = fake_req
        cap = m.ROOM_REFUSAL_ATTEMPTS
        for n, (kind, expect_old) in enumerate(((upgraded, 1), (not_in_room, cap))):
            fresh = f"!hinted{n}:ag2.space"
            sent.clear()
            refusing.clear()
            refusing.add(OLD)
            refusal[0], created[0] = kind, fresh
            m._GATEWAY_OWNER_DM_HINT = OLD
            m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": True}))
            logged = []
            with mock.patch.object(m, "_log", logged.append):
                write_task(tasks, f"task-hint-{n}")
                got = scan_for_a_minute(f"task-hint-{n}")
            label = kind.__name__
            check(sent == [OLD] * expect_old + [fresh, fresh],
                  f"{label}: the hinted room is not retried by the re-route; a new room is ({sent})")
            check(got[-1][0] == "[no-send]" and "dropped" not in (got[-1][1] or "")
                  and not any("DROPPED" in line for line in logged),
                  f"{label}: the result settles, not reported dropped")
            check(record_of(f"task-hint-{n}").get("dm_room_id") == fresh,
                  f"{label}: the owner's review is open in the new room")

        # --- the hint keeps naming the upgraded room: three reviews in a row open ONE new room,
        # which the second and third reuse; a hint that moves to another room clears the memory
        for kind in (upgraded, not_in_room):
            label = kind.__name__
            sent.clear()
            creates.clear()
            refusing.clear()
            refusing.add(OLD)
            refusal[0], created[0] = kind, f"!once-{label}:ag2.space"
            m._GATEWAY_OWNER_DM_HINT = OLD
            m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": True}))
            for n in range(3):
                write_task(tasks, f"task-row-{label}-{n}")
                scan_for_a_minute(f"task-row-{label}-{n}")
            once = created[0]
            first = sent[:sent.index(once)] if once in sent else sent
            check(creates == [once], f"{label}: three reviews create exactly one new room ({creates})")
            check(sent[len(first):] == [once] * 6 and OLD not in sent[len(first):],
                  f"{label}: the second and third reviews reuse it, never the refused hint ({sent})")
            check(all(record_of(f"task-row-{label}-{n}").get("dm_room_id") == once for n in range(3)),
                  f"{label}: all three reviews are open in that one room")
        m._GATEWAY_OWNER_DM_HINT = "!moved:ag2.space"
        sent.clear()
        creates.clear()
        write_task(tasks, "task-moved")
        scan_for_a_minute("task-moved")
        check(sent == ["!moved:ag2.space"] * 2 and not creates,
              f"a hint that moves to another private room is used again ({sent})")
        m._GATEWAY_OWNER_DM_HINT = OLD
        sent.clear()
        write_task(tasks, "task-back")
        scan_for_a_minute("task-back")
        check(sent[:1] == [OLD], f"and the earlier refusal has expired with that change ({sent[:1]})")

        # --- the replacement fails once for another reason (HTTP 500) with the stale hint still set:
        # the next scan keeps the replacement, never the hint, and no further room is created
        flaky, failed = "!flaky:ag2.space", []
        sent.clear()
        creates.clear()
        refusing.clear()
        refusing.add(OLD)
        refusal[0], created[0] = upgraded, flaky
        m._GATEWAY_OWNER_DM_HINT = OLD
        m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": True}))

        def fails_once(method, path, payload=None, timeout=35, **_kw):
            if payload.get("op") == "message" and payload["room_id"] == flaky and not failed:
                failed.append(1)
                sent.append(flaky)
                raise urllib.error.HTTPError("https://gw/v1/room", 500, "Server Error", {},
                                             io.BytesIO(b"{}"))
            return fake_req(method, path, payload, timeout)

        m._req = fails_once
        write_task(tasks, "task-transient")
        got = scan_for_a_minute("task-transient")
        m._req = fake_req
        check(failed == [1] and any(b is None for b, _ in got), "the replacement failed once (HTTP 500)")
        check(sent == [OLD, flaky, flaky, flaky] and creates == [flaky],
              f"the next scan resends to the same replacement, not the hint or a new room ({sent}, {creates})")
        check(got[-1][0] == "[no-send]" and record_of("task-transient").get("dm_room_id") == flaky,
              "and the review settles there")

        # --- the gateway hands back the refused room as the "new" one: never sent to, never dropped,
        # the result stays for the next pass
        sent.clear()
        creates.clear()
        refusing.clear()
        refusing.add(OLD)
        refusal[0], created[0] = upgraded, OLD
        m._GATEWAY_OWNER_DM_HINT = ""
        m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": True}))
        logged, got = [], []
        clock = [1000.0]
        with mock.patch.object(m, "_log", logged.append), \
                mock.patch.object(m.time, "monotonic", lambda: clock[0]):
            write_task(tasks, "task-same-room")
            for _ in range(120):  # two minutes of one scan a second
                got.append(m._guarded_result_body("task-same-room", BODY))
                clock[0] += 1.0
        check(sent == [OLD] and creates and all(r == OLD for r in creates),
              f"a create returning the refused room is not sent to ({sent})")
        check(len(creates) <= 3, f"and new-room requests back off: at most 3 in 120 scans ({len(creates)})")
        check(all(b is None for b, _ in got) and any("failed in its new room" in (r or "") for _, r in got)
              and not any("DROPPED" in line for line in logged),
              "and the result stays for the next pass, never reported dropped")

        # --- create itself fails (503, then 429): the same backoff, the result stays pending
        m._REVIEW_ROOM_CREATE_BACKOFF.clear()
        calls = []

        def create_fails(method, path, payload=None, timeout=35, **_kw):
            if payload.get("op") == "create":
                code = 503 if not calls else 429
                calls.append(code)
                raise urllib.error.HTTPError("https://gw/v1/room", code, "busy", {}, io.BytesIO(b"{}"))
            return fake_req(method, path, payload, timeout)

        sent.clear()
        m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": True}))
        m._req = create_fails
        logged, got = [], []
        clock = [1000.0]
        with mock.patch.object(m, "_log", logged.append), \
                mock.patch.object(m.time, "monotonic", lambda: clock[0]):
            write_task(tasks, "task-create-raises")
            for _ in range(120):
                got.append(m._guarded_result_body("task-create-raises", BODY))
                clock[0] += 1.0
        m._req = fake_req
        check(calls[:2] == [503, 429] and len(calls) <= 3,
              f"a create that raises backs off too: at most 3 in 120 scans ({len(calls)})")
        check(all(b is None for b, _ in got) and not any("DROPPED" in line for line in logged),
              "and the result stays pending, never reported dropped")

        # --- no cache to forget (missing or unreadable): nothing is written
        m._WITHHELD_DM_CACHE.unlink()
        m._forget_review_room()
        check(not m._WITHHELD_DM_CACHE.exists(), "forgetting with no cache writes no cache")

        # --- the remembered refusals stay bounded
        many = [f"!r{n}:ag2.space" for n in range(12)]
        m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": "!last:ag2.space",
                                                    "private": True, "refused": many,
                                                    "refused_hint": OLD}))
        m._forget_review_room()
        kept = json.loads(m._WITHHELD_DM_CACHE.read_text()).get("refused")
        check(len(kept) == 8 and kept[-1] == "!last:ag2.space",
              f"at most 8 refused rooms are kept, newest last ({len(kept)})")
        m._GATEWAY_OWNER_DM_HINT = ""
    finally:
        for n, v in saved.items():
            setattr(m, n, v)
        m._WITHHELD_TASK_OUTPUT.clear()
        m._WITHHELD_TASK_OUTPUT.update(saved_output)
        getattr(m, "_REVIEW_ROOM_REFUSALS", {}).clear()
        getattr(m, "_REVIEW_ROOM_CREATE_BACKOFF", {}).clear()
        m._log_backoff_forget("task-bad")

print("PASS: 0 failure(s)" if not fail else "FAIL: withheld review room upgraded")
sys.exit(fail)
