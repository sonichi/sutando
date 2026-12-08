#!/usr/bin/env python3
"""A withheld review is bound to the agent's owner when the result is withheld: the owner is looked
up before the record exists and written with the body. Every send, the reroute included, goes only
to that owner and is held, sent nowhere, when the agent's owner has changed (the agent was relinked).
A pending record with no owner (an older build's) is held, never bound to the current owner (#7030).

Run: python3 tests/withheld-review-owner-bound.test.py
"""
import inspect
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
AGENT, OWNER, NEW_OWNER = "@agent:ag2.space", "@owner:ag2.space", "@new-owner:ag2.space"
OLD = "!old:ag2.space"
UPGRADED = json.dumps({"error": "room upgraded; Send there instead", "reason": "room_upgraded",
                       "replacement_room": "!next:ag2.space"}).encode()
BODY = "[channel: !elsewhere:ag2.space]\nrouted output\n"


def check(cond, label):
    global fail
    print(("PASS: " if cond else "FAIL: ") + label)
    if not cond:
        fail = 1


def upgraded():
    return urllib.error.HTTPError("https://gw/v1/room", 400, "Bad Request", {}, io.BytesIO(UPGRADED))


with tempfile.TemporaryDirectory() as td:
    root = pathlib.Path(td)
    names = ("TASKS_DIR", "_STATE", "_WITHHELD_DM_CACHE", "_WITHHELD_CONTROL_DIR", "_LOG_DIR",
             "_LOG_FILE", "_LOCK_WS", "_GATEWAY_OWNER_DM_HINT", "_reenroll_identity",
             "_gateway_owner", "_req")
    saved = {n: getattr(m, n) for n in names if hasattr(m, n)}
    tasks = root / "tasks"
    tasks.mkdir()
    m.TASKS_DIR, m._STATE = tasks, root / "state"
    m._WITHHELD_DM_CACHE = m._STATE / "withheld-review-dm.json"
    m._WITHHELD_CONTROL_DIR = m._STATE / "withheld-review-control-results"
    m._LOG_DIR, m._LOG_FILE, m._LOCK_WS = root / "logs", root / "logs" / "gateway-bridge.log", root
    m._GATEWAY_OWNER_DM_HINT = ""
    m._reenroll_identity = lambda: AGENT
    owner = [OWNER]
    m._gateway_owner = lambda timeout=None: owner[0]
    m._WITHHELD_TASK_OUTPUT.clear()
    m._STATE.mkdir(parents=True)

    sent, creates, refusing, hook, failing = [], [], set(), {}, set()

    def fake_req(method, path, payload=None, timeout=35, **_kw):
        payload = payload or {}
        if payload.get("op") == "create":
            room = f"!room-for-{owner[0][1:].split(':')[0]}-{len(creates)}:ag2.space"
            creates.append((room, payload.get("invite")))
            return {"ok": True, "room_id": room}
        if payload.get("op") == "members":
            return {"members": [{"user_id": AGENT}, {"user_id": owner[0]}]}
        room = payload.get("room_id")
        sent.append((room, payload.get("mentions")))
        if room in hook:
            hook.pop(room)()
        if room in failing:
            failing.discard(room)
            raise urllib.error.HTTPError("https://gw/v1/room", 500, "Server Error", {}, io.BytesIO(b"{}"))
        if room in refusing:
            raise upgraded()
        return {"ok": True, "event_id": f"$e{len(sent)}"}

    def write_task(tid):
        (tasks / f"{tid}.txt").write_text(
            f"id: {tid}\nsource: ag2space\nchannel_id: !shared:ag2.space\n"
            "task: hello\naccess_tier: team\n", encoding="utf-8")

    def scan_for_a_minute(tid):
        clock, got = [1000.0], []
        with mock.patch.object(m.time, "monotonic", lambda: clock[0]):
            for _ in range(60):
                got.append(m._guarded_result_body(tid, BODY))
                clock[0] += 1.0
        return got

    def record_paths(tid):
        directory = m._STATE / m.team_result_guard.WITHHELD_RESULT_DIR
        names = sorted(directory.glob("wr_*.json")) if directory.is_dir() else []
        return [p.name for p in names if json.loads(p.read_text()).get("task_id") == tid]

    def record_of(tid):
        return json.loads(m.team_result_guard.withheld_review_artifact(m._STATE, tid, BODY).read_text())

    def start(tid):
        sent.clear()
        creates.clear()
        refusing.clear()
        refusing.add(OLD)
        owner[0] = OWNER
        m._REVIEW_ROOM_CREATE_BACKOFF.clear()
        m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": True}))
        write_task(tid)

    m._req = fake_req
    logged = []
    try:
        with mock.patch.object(m, "_log", logged.append):
            # --- the same owner: the reroute delivers to a new room for that owner
            start("task-same")
            got = scan_for_a_minute("task-same")
            record = record_of("task-same")
            check(record.get("review_owner") == OWNER, f"c) the record is created with the owner ({record.get('review_owner')})")
            check([r for r, _ in sent][1:] and all(r == creates[0][0] for r, _ in sent[1:])
                  and creates[0][1] == [OWNER] and record.get("status") == "awaiting_owner",
                  f"c) with the same owner the reroute delivers to a new room for it ({sent}, {creates})")

            # --- the agent is relinked to another owner while the review room refuses: held, sent nowhere
            start("task-relinked")
            hook[OLD] = lambda: owner.__setitem__(0, NEW_OWNER)
            logged.clear()
            got = scan_for_a_minute("task-relinked")
            check([r for r, _ in sent] == [OLD] and not creates,
                  f"after a relink the reroute sends the review nowhere ({sent}, {creates})")
            check(got[-1][0] == "[no-send]" and "held" in (got[-1][1] or "")
                  and any("HELD" in ln for ln in logged),
                  f"the review is held, and the log says so ({got[-1][1]})")
            check(record_of("task-relinked").get("status") == "pending_dm", "the record stays on disk")

            # --- a first send that failed for another reason, then a relink: the retry sends nowhere
            start("task-retry")
            refusing.clear()
            failing.add(OLD)
            first = m._guarded_result_body("task-retry", BODY)
            owner[0] = NEW_OWNER
            sent.clear()
            got = scan_for_a_minute("task-retry")
            check(first[0] is None and record_of("task-retry").get("review_owner") == OWNER,
                  "a failed first send leaves the record bound to its owner")
            check(not sent and not creates, f"after a relink the retry sends the review nowhere ({sent})")
            check(got[-1][0] == "[no-send]" and "held" in (got[-1][1] or ""), "and the review is held")

            # --- (a) a failed or empty owner lookup at withhold time: held visibly, no owner bound, nothing
            # sent, and no later lookup releases it, whether it returns the same owner or another one
            def lookup_fails(timeout=None):
                raise OSError("registry down")

            for label, lookup in (("failed", lookup_fails), ("empty", lambda timeout=None: "")):
                for later in (OWNER, NEW_OWNER):
                    tid = f"task-unverified-{label}-{later[1:].split(':')[0]}"
                    start(tid)
                    refusing.clear()
                    logged.clear()
                    m._gateway_owner = lookup
                    first = m._guarded_result_body(tid, BODY)
                    held = record_paths(tid)
                    check(first[0] == "[no-send]" and "held" in (first[1] or "") and not sent and not creates
                          and any("HELD" in ln for ln in logged),
                          f"a) {label} lookup: held visibly, nothing sent ({first})")
                    check(len(held) == 1 and "review_owner" not in record_of(tid)
                          and record_of(tid).get("status") == "pending_dm",
                          f"a) {label} lookup: the hold is on disk with no owner bound ({held})")
                    owner[0] = later
                    m._gateway_owner = lambda timeout=None: owner[0]
                    m._WITHHELD_TASK_OUTPUT.clear()  # a fresh process: nothing remembered in memory
                    got = scan_for_a_minute(tid)
                    check(not sent and not creates and got[-1][0] == "[no-send]" and "held" in (got[-1][1] or ""),
                          f"a) {label} lookup, then {later}: a later lookup still sends nothing ({sent})")

            # --- a record already bound to its owner is not held when a later lookup fails: retried
            start("task-bound-then-outage")
            failing.add(OLD)
            refusing.clear()
            m._guarded_result_body("task-bound-then-outage", BODY)  # bound, first send fails (HTTP 500)
            m._gateway_owner = lookup_fails
            sent.clear()
            got = m._guarded_result_body("task-bound-then-outage", BODY)
            check(got[0] is None and not sent and record_of("task-bound-then-outage").get("review_owner") == OWNER,
                  f"a) an outage after the owner was bound leaves it for the next pass ({got})")
            m._gateway_owner = lambda timeout=None: owner[0]
            got = m._guarded_result_body("task-bound-then-outage", BODY)
            check(got[0] == "[no-send]" and record_of("task-bound-then-outage").get("status") == "awaiting_owner",
                  "a) and it is delivered once the bound owner reads again")

            # --- (d) the lookup AND the hold write both fail; then storage and lookup recover: the result
            # is never treated as a fresh first attempt, so nothing is sent and no owner is ever bound
            guard = m.team_result_guard
            unsaved = lambda v, *a, **k: guard.TeamResultVerdict(guard.VERDICT_LEAK, guard.TEAM_LEAK_RESULT_UNSAVED,
                                                                 v.reason)
            for label, marker_fails in (("marker kept", False), ("nothing writable", True)):
                tid = f"task-unbindable-{marker_fails}"
                start(tid)
                refusing.clear()
                logged.clear()
                m._gateway_owner = lookup_fails
                with mock.patch.object(guard, "materialize_withheld_verdict", unsaved), \
                        mock.patch.object(m, "_atomic_private_json",
                                          side_effect=OSError("disk") if marker_fails else m._atomic_private_json):
                    first = m._guarded_result_body(tid, BODY)
                check(first[0] is None and not record_paths(tid) and not sent,
                      f"d) {label}: nothing recorded, nothing sent, the result left unsettled ({first})")
                check(any("UNBINDABLE" in ln and tid in ln for ln in logged)
                      and not any("routed output" in ln for ln in logged),
                      f"d) {label}: logged loudly with the task id, never the body")
                m._gateway_owner = lambda timeout=None: owner[0]  # storage and lookup recover
                if not marker_fails:  # and the bridge restarted: only the mark on disk remains
                    m._UNBINDABLE.clear()
                    m._WITHHELD_TASK_OUTPUT.clear()
                got = scan_for_a_minute(tid)
                bound = [n for n in record_paths(tid)
                         if json.loads((m._STATE / guard.WITHHELD_RESULT_DIR / n).read_text()).get("review_owner")]
                check(not sent and not creates and not bound,
                      f"d) {label}: after recovery nothing is sent and no owner is bound ({sent}, {bound})")
                check(got[-1][0] == "[no-send]" and "held" in (got[-1][1] or "") and record_paths(tid),
                      f"d) {label}: once storage works it is held visibly, with no owner ({got[-1]})")

            # a mark that cannot be checked counts as present
            with mock.patch.object(m.os, "stat", side_effect=PermissionError(13, "denied")):
                check(m._unbindable("task-any", BODY), "d) a mark that cannot be checked counts as present")

            # --- (e) both hold writes fail, a restart (clock possibly moved back), the lookup works again:
            # a result this bridge did not accept is never bound or sent, it is held
            def guard_queued(tid, path):
                for kw in ({"queued": True}, {"queued_path": path}):
                    try:
                        return m._guarded_result_body(tid, BODY, **kw)
                    except TypeError:  # a build without that rule
                        continue
                return m._guarded_result_body(tid, BODY)

            def restart():
                getattr(m, "_UNBINDABLE", set()).clear()  # a fresh process on the same workspace remembers nothing
                getattr(m, "_ACCEPTED_TASKS", set()).clear()
                m._WITHHELD_TASK_OUTPUT.clear()
                m._REVIEW_ROOM_REFUSALS.clear()
                m._REVIEW_ROOM_CREATE_BACKOFF.clear()
                if hasattr(m, "_PROCESS_STARTED_AT"):
                    m._PROCESS_STARTED_AT = m.time.time()

            for label, skew in (("restart", -60), ("clock moved back", 3600)):
                tid = f"task-restart-{skew}"
                start(tid)
                refusing.clear()
                queued = root / "results" / f"{tid}.txt"
                queued.parent.mkdir(parents=True, exist_ok=True)
                queued.write_text(BODY, encoding="utf-8")
                m._gateway_owner = lookup_fails
                with mock.patch.object(guard, "materialize_withheld_verdict", unsaved), \
                        mock.patch.object(m, "_atomic_private_json", side_effect=OSError("disk")):
                    first = guard_queued(tid, queued)
                check(first[0] is None and not sent and not record_paths(tid),
                      f"e) {label}: total write failure records and sends nothing ({first})")
                restart()
                when = m.time.time() + skew  # skew > 0: the old file now looks newer than the new bridge
                m.os.utime(queued, (when, when))
                m._gateway_owner = lambda timeout=None: owner[0]
                logged.clear()
                got = [guard_queued(tid, queued) for _ in range(3)]
                bound = [n for n in record_paths(tid)
                         if json.loads((m._STATE / guard.WITHHELD_RESULT_DIR / n).read_text()).get("review_owner")]
                check(not sent and not creates and not bound,
                      f"e) {label}: after the restart nothing is sent and no owner is bound ({sent}, {bound})")
                check(got[-1][0] == "[no-send]" and "held" in (got[-1][1] or "") and any("HELD" in ln for ln in logged),
                      f"e) {label}: and the result is reported held ({got[-1]})")

            # a task this bridge accepts itself still flows normally
            start("task-accepted")
            refusing.clear()
            (tasks / "task-accepted.txt").unlink()  # the bridge itself accepts it below
            accepted = m._write_task({"id": "task-accepted", "task": "hello", "source": "ag2space",
                                      "channel_id": "!shared:ag2.space", "access_tier": "team"})
            fresh = root / "results" / "task-accepted.txt"
            fresh.write_text(BODY, encoding="utf-8")
            got = guard_queued("task-accepted", fresh)
            check(accepted and got[0] == "[no-send]" and record_of("task-accepted").get("status") == "awaiting_owner",
                  f"e) a task accepted by this bridge is delivered for review as before ({accepted}, {got})")
            # accepted while owner A owned the agent, then relinked to B before the review: held
            def accept(tid, lookup):
                start(tid)
                refusing.clear()
                (tasks / f"{tid}.txt").unlink()
                m._INTAKE_OWNER["mxid"] = ""  # each acceptance here verifies anew
                m._gateway_owner = lookup
                done = m._write_task({"id": tid, "task": "hello", "source": "ag2space",
                                      "channel_id": "!shared:ag2.space", "access_tier": "team"})
                m._gateway_owner = lambda timeout=None: owner[0]
                path = root / "results" / f"{tid}.txt"
                path.write_text(BODY, encoding="utf-8")
                return done, path

            done, path = accept("task-relinked-intake", lambda timeout=None: owner[0])
            owner[0] = NEW_OWNER
            logged.clear()
            got = guard_queued("task-relinked-intake", path)
            check(done and not sent and not creates and got[0] == "[no-send]" and "held" in (got[1] or "")
                  and any("HELD" in ln for ln in logged),
                  f"e) accepted under one owner, reviewed under another: held, nothing sent ({sent}, {got})")
            done, path = accept("task-intake-unknown", lookup_fails)
            got = guard_queued("task-intake-unknown", path)
            check(done and not sent and not creates and got[0] == "[no-send]" and "held" in (got[1] or ""),
                  f"e) no owner verified when the task was accepted: held, nothing sent ({sent}, {got})")

            check(m._intake_owner("owner") == "", "e) an owner-tier task needs no intake owner lookup")

            # --- (f) a generation saved for later publication: only the owner verified when it was
            # accepted counts, never one looked up when it is published
            def publish_saved(run, stored):
                task = {"id": "task-saved", "task": "hello", "source": "ag2space",
                        "channel_id": "!shared:ag2.space", "access_tier": "team"}
                kw = {"intake_owner": stored} if "intake_owner" in inspect.signature(m._write_task).parameters else {}
                done = m._write_task(task, run=run, **kw)
                path = root / "results" / f"{run}.txt"
                path.write_text(BODY, encoding="utf-8")
                return done, path

            for label, stored, at_publish, flows in (("accepted as A, relinked to B, then published", OWNER,
                                                      NEW_OWNER, False),
                                                     ("no owner saved with it (a legacy record)", None, OWNER, False),
                                                     ("the same owner throughout", OWNER, OWNER, True)):
                run = f"task-saved-run-{len(label)}"
                start(run)
                refusing.clear()
                (tasks / f"{run}.txt").unlink()
                owner[0] = at_publish
                done, path = publish_saved(run, stored)
                logged.clear()
                got = guard_queued(run, path)
                if flows:
                    check(done and got[0] == "[no-send]" and record_of(run).get("status") == "awaiting_owner",
                          f"f) {label}: delivered for review ({got})")
                else:
                    check(done and not sent and not creates and got[0] == "[no-send]" and "held" in (got[1] or ""),
                          f"f) {label}: held, nothing sent ({sent}, {got})")
            owner[0] = OWNER

            # --- (g) recovery of a saved generation never attaches a later owner: a lost copy rebuilt
            # after a relink, or a stored owner altered on disk, leaves the generation held
            def recorded_owner(wire, ref, run, lease):
                """The intake owner recovery would publish with; "" when the copy reads as lost."""
                try:
                    body = m._read_reserve(wire, ref, run, lease)
                except m._ReserveLost:
                    return ""
                key = getattr(m, "RESERVE_INTAKE_OWNER", None)
                return body.get(key, "") if key else m._reserve_intake_owner(ref)

            class Txn:
                def __init__(self, wire):
                    self.wire, self.puts = wire, []

                def put(self, **kw):
                    self.puts.append(kw)
                    return True

            def publish_recovered(run, stored):
                owner[0] = NEW_OWNER  # whoever owns the agent when recovery publishes it
                done, path = publish_saved(run, stored)
                got = guard_queued(run, path)
                owner[0] = OWNER
                return done, got

            saved_task = {"id": "task-rec", "task": "hello", "source": "ag2space",
                          "channel_id": "!shared:ag2.space", "access_tier": "team"}
            # R1: a legacy (v1) copy is lost; the same held serve is delivered again after a relink to B
            run, lease = "task-rec.run-1", "lease-r1"
            start(run)
            refusing.clear()
            (tasks / f"{run}.txt").unlink()
            t = Txn("task-rec")
            pending = {"run": run, "lease": lease, "reserve": {"id": "v1-" + "1" * 32, "run": run, "lease": lease}}
            rebuilt = m._same_held_copy(t, pending, lease, saved_task, NEW_OWNER)
            new_ref = (t.puts[-1].get("pending_serve") or {}).get("reserve") if t.puts else None
            stored = recorded_owner("task-rec", new_ref, run, lease) if new_ref else ""
            check(stored != NEW_OWNER, f"g) a rebuilt legacy copy never records the owner of the moment ({stored!r})")
            sent.clear()
            done, got = publish_recovered(run, stored)
            check(not sent and not creates and "held" in (got[1] or ""),
                  f"g) and its generation is held when published, nothing sent ({sent}, {got})")
            # R2: a v2 copy saved under A is lost, and the serve is delivered again after a relink to B
            run, lease = "task-rec.run-2", "lease-r2"
            ref = m._save_reserve("task-rec", run, lease, saved_task, intake_owner=OWNER)
            (m._reserve_dir() / f"{ref['id']}.json").unlink()
            t = Txn("task-rec")
            same = m._same_held_copy(t, {"run": run, "lease": lease, "reserve": ref}, lease, saved_task, NEW_OWNER)
            now_ref = (t.puts[-1].get("pending_serve") or {}).get("reserve") if t.puts else ref
            stored = recorded_owner("task-rec", now_ref, run, lease)
            check(stored != NEW_OWNER, f"g) a lost copy is never rebuilt with a later owner ({same}, {stored!r})")
            # R3: the stored owner is altered on disk: never read as the new owner
            run, lease = "task-rec.run-3", "lease-r3"
            ref = m._save_reserve("task-rec", run, lease, saved_task, intake_owner=OWNER)
            path = m._reserve_dir() / f"{ref['id']}.json"
            env = json.loads(path.read_text())
            if "intake_owner" in env:
                env["intake_owner"] = NEW_OWNER
            if isinstance(env.get("task"), dict) and getattr(m, "RESERVE_INTAKE_OWNER", None) in env["task"]:
                env["task"][m.RESERVE_INTAKE_OWNER] = NEW_OWNER
            path.write_text(json.dumps(env, sort_keys=True))
            stored = recorded_owner("task-rec", ref, run, lease)
            check(stored != NEW_OWNER, f"g) an owner altered on disk is never read ({stored!r})")
            start(run)
            refusing.clear()
            (tasks / f"{run}.txt").unlink()
            sent.clear()
            done, got = publish_recovered(run, stored)
            check(not sent and not creates and "held" in (got[1] or ""),
                  f"g) and that generation is held, nothing sent ({sent}, {got})")

            # --- (h) older records carry an owner-looking field but never recorded a verified owner: it
            # reads as unknown, and the generation is held even when that field names the current owner
            key = getattr(m, "RESERVE_INTAKE_OWNER", "reserve_intake_owner")
            run, lease = "task-legacy-wide.run-1", "lease-l1"
            m._reserve_dir().mkdir(parents=True, exist_ok=True)
            m._reserve_path("task-legacy-wide").write_text(json.dumps(
                {"id": "task-legacy-wide", "lease_id": lease, "task": "hello", "source": "ag2space",
                 "channel_id": "!shared:ag2.space", "access_tier": "team", key: OWNER}))
            stored = recorded_owner("task-legacy-wide", None, run, lease)
            check(stored == "", f"h) a task-wide legacy record's owner-looking field reads as unknown ({stored!r})")
            start(run)
            refusing.clear()
            (tasks / f"{run}.txt").unlink()
            sent.clear()
            creates.clear()
            done, path = publish_saved(run, stored)  # the current owner IS the field's value
            got = guard_queued(run, path)
            check(not sent and not creates and "held" in (got[1] or ""),
                  f"h) and that generation is held, nothing sent or bound ({sent}, {got})")
            run, lease = "task-legacy-v2.run-1", "lease-l2"
            ref = m._save_reserve("task-legacy-v2", run, lease, saved_task, intake_owner=OWNER)
            env_path = m._reserve_dir() / f"{ref['id']}.json"
            env = json.loads(env_path.read_text())
            env["format"] = 2  # as the writer before owner-aware envelopes wrote it, owner-looking field kept
            env.pop("owner_verified", None)
            env_path.write_text(json.dumps(env, sort_keys=True))
            stored = recorded_owner("task-legacy-v2", ref, run, lease)
            check(stored == "", f"h) an envelope from before owner-aware saving reads as unknown ({stored!r})")
            start(run)
            refusing.clear()
            (tasks / f"{run}.txt").unlink()
            sent.clear()
            creates.clear()
            done, path = publish_saved(run, stored)
            got = guard_queued(run, path)
            check(not sent and not creates and "held" in (got[1] or ""),
                  f"h) and that generation is held, nothing sent or bound ({sent}, {got})")

            # --- (i) a held serve whose saved copy is lost or damaged is acknowledged on redelivery, never
            # stranded: rebuilt only when it reproduces its reference exactly, else rebuilt with no owner
            def legacy_save(wire, run, lease):
                """A copy as the writer before owner-aware saving made it: format 2, no owner."""
                ref = m._save_reserve(wire, run, lease, saved_task)
                env_path = m._reserve_dir() / f"{ref['id']}.json"
                env = json.loads(env_path.read_text())
                env.pop("owner_verified", None)
                env["format"] = 2
                env_path.write_text(json.dumps(env, sort_keys=True))
                return ref, env_path

            # T1: a pre-upgrade copy is lost; the serve is delivered again while the owner verifies fine
            run, lease = "task-lost-legacy.run-1", "lease-t1"
            ref, env_path = legacy_save("task-lost-legacy", run, lease)
            env_path.unlink()
            t = Txn("task-lost-legacy")
            first = m._same_held_copy(t, {"run": run, "lease": lease, "reserve": ref}, lease, saved_task, OWNER)
            again = m._same_held_copy(t, {"run": run, "lease": lease, "reserve": ref}, lease, saved_task, OWNER)
            check(first and again, f"i) a lost pre-upgrade copy is rebuilt on redelivery, not left unacked ({first}, {again})")
            check(recorded_owner("task-lost-legacy", ref, run, lease) == "",
                  "i) and the rebuilt pre-upgrade copy keeps its owner unknown")
            # T2: a copy saved under A is lost; delivered again after a relink to B: acknowledged, owner unknown
            run, lease = "task-lost-owned.run-1", "lease-t2"
            ref = m._save_reserve("task-lost-owned", run, lease, saved_task, intake_owner=OWNER)
            (m._reserve_dir() / f"{ref['id']}.json").unlink()
            t = Txn("task-lost-owned")
            pend = {"run": run, "lease": lease, "reserve": ref}
            acked = m._same_held_copy(t, pend, lease, saved_task, NEW_OWNER)
            now_ref = (t.puts[-1].get("pending_serve") or {}).get("reserve") if t.puts else ref
            owner_now = recorded_owner("task-lost-owned", now_ref, run, lease) if acked else "unread"
            check(acked and owner_now == "",
                  f"i) a lost copy that cannot be reproduced is rebuilt with no owner, not stranded ({acked}, {owner_now!r})")
            # T2b: the same, damaged on disk instead of lost, delivered again under its own owner
            run, lease = "task-damaged.run-1", "lease-t2b"
            ref = m._save_reserve("task-damaged", run, lease, saved_task, intake_owner=OWNER)
            (m._reserve_dir() / f"{ref['id']}.json").write_text("{")
            t = Txn("task-damaged")
            acked = m._same_held_copy(t, {"run": run, "lease": lease, "reserve": ref}, lease, saved_task, OWNER)
            check(acked and not t.puts and recorded_owner("task-damaged", ref, run, lease) == OWNER,
                  f"i) a damaged copy reproduced exactly keeps its reference and owner ({acked}, {t.puts})")
            # T3: rollback: every saved copy stays readable by the previous reader (format 2)
            run, lease = "task-rollback.run-1", "lease-t3"
            ref = m._save_reserve("task-rollback", run, lease, saved_task, intake_owner=OWNER)
            fmt = json.loads((m._reserve_dir() / f"{ref['id']}.json").read_text()).get("format")
            check(fmt == 2, f"i) an owner-carrying copy is still written as format 2 ({fmt})")

            # --- (j) what makes a stored owner authoritative is inside the hashed body: an envelope flag
            # alone, which the hash does not cover, never promotes a copy to a verified owner
            bit = getattr(m, "RESERVE_OWNER_VERIFIED", "reserve_owner_verified")

            def write_copy(wire, run, lease, body, **envelope):
                """A format-2 copy with exactly this hashed body and these extra envelope fields."""
                digest = m._digest(body)
                rid = m._reserve_id(wire, run, lease)
                (m._reserve_dir() / f"{rid}.json").write_text(json.dumps(
                    {"format": 2, "owner": {"task": wire, "candidate_run": run, "lease": lease},
                     "sha256": digest, "cleaned": [], "task": body, **envelope}, sort_keys=True))
                return {"id": rid, "run": run, "lease": lease, "sha256": digest}

            # J1: a valid body that names an owner but carries no provenance, with the flag set outside it
            run, lease = "task-flag-only.run-1", "lease-j1"
            plain = {**m._reserve_body("task-flag-only", saved_task)[0], key: OWNER}
            ref = write_copy("task-flag-only", run, lease, plain, owner_verified=True)
            stored = recorded_owner("task-flag-only", ref, run, lease)
            check(stored == "", f"j) an envelope flag outside the hash never makes an owner verified ({stored!r})")
            start(run)
            refusing.clear()
            (tasks / f"{run}.txt").unlink()
            sent.clear()
            creates.clear()
            done, path = publish_saved(run, stored)  # the current owner IS the field's value
            got = guard_queued(run, path)
            check(not sent and not creates and "held" in (got[1] or ""),
                  f"j) and that generation is held, nothing sent or bound ({sent}, {got})")
            # J2: the persisted format: the provenance is in the hashed body, under the reference's hash
            run, lease = "task-bound.run-1", "lease-j2"
            ref = m._save_reserve("task-bound", run, lease, saved_task, intake_owner=OWNER)
            env_path = m._reserve_dir() / f"{ref['id']}.json"
            env = json.loads(env_path.read_text())
            check(env.get("format") == 2 and env["task"].get(key) == OWNER and env["task"].get(bit) is True
                  and env.get("owner_verified") is True
                  and m._digest(env["task"]) == env.get("sha256") == ref["sha256"],
                  f"j) a verified copy's hashed body carries its owner and its provenance ({sorted(env)})")
            read = m._read_reserve("task-bound", ref, run, lease)
            check(read.get(key) == OWNER and bit not in read,
                  f"j) it reads back as verified, the provenance never handed on ({sorted(read)})")
            # J3: the two pieces of evidence disagree: unknown; the provenance altered: not this copy
            env_path.write_text(json.dumps({k: v for k, v in env.items() if k != "owner_verified"}, sort_keys=True))
            stored = recorded_owner("task-bound", ref, run, lease)
            check(stored == "", f"j) hashed provenance without its envelope flag reads as unknown ({stored!r})")
            env_path.write_text(json.dumps(
                {**env, "task": {k: v for k, v in env["task"].items() if k != bit}}, sort_keys=True))
            try:
                m._read_reserve("task-bound", ref, run, lease)
                lost = False
            except m._ReserveLost:
                lost = True
            check(lost, "j) a copy whose provenance was removed from the body is not the one its reference names")
            # J4: a copy saved with no owner carries neither, even when the served task supplied both
            run, lease = "task-unbound.run-1", "lease-j4"
            ref = m._save_reserve("task-unbound", run, lease, {**saved_task, key: OWNER, bit: True})
            env = json.loads((m._reserve_dir() / f"{ref['id']}.json").read_text())
            check(key not in env["task"] and bit not in env["task"] and "owner_verified" not in env
                  and recorded_owner("task-unbound", ref, run, lease) == "",
                  f"j) a served task cannot supply the owner or its provenance ({sorted(env['task'])})")
            # J5: a task-wide legacy record carrying both fields still reads as unknown, neither handed on
            m._reserve_path("task-wide-both").write_text(json.dumps(
                {"id": "task-wide-both", "lease_id": "lease-j5", "task": "hello", key: OWNER, bit: True}))
            read = m._read_reserve("task-wide-both", None, "task-wide-both.run-1", "lease-j5")
            check(key not in read and bit not in read,
                  f"j) a task-wide legacy record never supplies either field ({sorted(read)})")

            if hasattr(m, "_reserve_intake_owner") or hasattr(m, "RESERVE_INTAKE_OWNER"):
                ref = m._save_reserve("task-saved-wire", "task-saved-wire.run-1", "lease-1",
                                      {"id": "task-saved-wire", "task": "hello", "access_tier": "team"},
                                      intake_owner=OWNER)
                check(recorded_owner("task-saved-wire", ref, "task-saved-wire.run-1", "lease-1") == OWNER
                      and recorded_owner("task-saved-wire", {"id": "v2-" + "0" * 32, "run": "task-saved-wire.run-1",
                                                             "lease": "lease-1"}, "task-saved-wire.run-1", "lease-1") == "",
                      "f) the saved generation carries its intake owner; a missing one reads empty")
            else:
                check(False, "f) the saved generation carries its intake owner")
            held_task = m._write_task({"id": "task-accepted-held", "task": "hello", "source": "ag2space",
                                       "channel_id": "!shared:ag2.space", "access_tier": "team"}, hold=True)
            check(held_task and "task-accepted-held" in m._ACCEPTED_TASKS,
                  f"e) a task this bridge stages on hold counts as accepted too ({held_task})")

            # --- (b) a pending record an older build left with no owner: held and reported, nothing sent,
            # whoever owns the agent now
            start("task-legacy")
            verdict = m.team_result_guard.TeamResultVerdict(
                m.team_result_guard.VERDICT_LEAK, m.team_result_guard.TEAM_LEAK_RESULT, "control marker")
            m.team_result_guard.materialize_withheld_verdict(verdict, BODY, m._STATE, "task-legacy", now=1.0)
            check("review_owner" not in record_of("task-legacy"), "b) (the legacy record carries no owner)")
            logged.clear()
            got = scan_for_a_minute("task-legacy")
            check(not sent and not creates, f"b) an ownerless record is sent nowhere ({sent})")
            check(got[-1][0] == "[no-send]" and "held" in (got[-1][1] or "")
                  and any("HELD" in ln for ln in logged) and record_of("task-legacy").get("status") == "pending_dm",
                  f"b) it is held and reported ({got[-1][1]})")
    finally:
        for n, v in saved.items():
            setattr(m, n, v)
        m._WITHHELD_TASK_OUTPUT.clear()
        m._REVIEW_ROOM_REFUSALS.clear()
        m._REVIEW_ROOM_CREATE_BACKOFF.clear()

print("PASS: 0 failure(s)" if not fail else "FAIL: withheld review owner binding")
sys.exit(fail)
