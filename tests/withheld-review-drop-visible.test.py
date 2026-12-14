#!/usr/bin/env python3
"""A withheld review that every private review room refused is visible to the owner, and only the
room that refused is forgotten.

  a) both review rooms refuse AND the owner DM refuses the notice: the health-check probe still
     names the dropped review by task id; no notice or warning carries the withheld content
  b) both review rooms refuse, the owner DM works: exactly one notice, with no content
  c) two reviews fail on the same room, the second after a replacement was cached: the replacement
     stays cached and no extra room is created

Run: python3 tests/withheld-review-drop-visible.test.py
"""
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import urllib.error
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

REPO = pathlib.Path(__file__).resolve().parent.parent
_ISO = pathlib.Path(tempfile.mkdtemp(prefix="withheld-drop-visible-"))
for _k in ("task", "result", "state"):
    (_ISO / _k).mkdir()
os.environ.update({
    "HOME": str(_ISO / "home"),
    "CLAUDE_CONFIG_DIR": str(_ISO / "claude"),
    "REMOTE_TASK_TOKEN": "https://gw.example/relay|test-token",
    "REMOTE_PROACTIVE_ROOM": "",
    "AGENT_CONNECT_TASK_DIR": str(_ISO / "task"),
    "AGENT_CONNECT_RESULT_DIR": str(_ISO / "result"),
    "AGENT_CONNECT_STATE_DIR": str(_ISO / "state"),
})
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
sys.path.insert(0, str(REPO / "src"))

from ag2_sparrow import remote_gateway_bridge as m  # noqa: E402

fail = 0
AGENT, OWNER = "@agent:ag2.space", "@owner:ag2.space"
OLD, OWNER_DM = "!old:ag2.space", "!ownerdm:ag2.space"
SECRET = "routed output"
BODY = f"[channel: !elsewhere:ag2.space]\n{SECRET}\n"
UPGRADED = json.dumps({"error": "room upgraded; Send there instead", "reason": "room_upgraded",
                       "replacement_room": "!next:ag2.space"}).encode()


def check(cond, label):
    global fail
    print(("PASS: " if cond else "FAIL: ") + label)
    if not cond:
        fail = 1


def upgraded():
    return urllib.error.HTTPError("https://gw/v1/room", 400, "Bad Request", {}, io.BytesIO(UPGRADED))


def forbidden():
    body = b'{"errcode": "M_FORBIDDEN", "error": "sender is not in this room"}'
    err = urllib.error.HTTPError("https://gw/v1/room", 403, "Forbidden", {}, io.BytesIO(body))
    err.sparrow_body = io.BytesIO(body)
    return err


def load_health_check():
    spec = importlib.util.spec_from_file_location("hc_withheld_drop", REPO / "src" / "health-check.py")
    hc = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(hc)
    except SystemExit:
        pass
    return hc


def no_secret(text):
    return SECRET not in text and "!elsewhere" not in text


with tempfile.TemporaryDirectory() as td:
    root = pathlib.Path(td)
    names = ("TASKS_DIR", "_STATE", "_WITHHELD_DM_CACHE", "_WITHHELD_CONTROL_DIR", "_LOG_DIR",
             "_LOG_FILE", "_LOCK_WS", "_GATEWAY_OWNER_DM_HINT", "_reenroll_identity",
             "_gateway_owner", "_req", "RESULTS_DIR", "ARCHIVE_RESULTS_DIR",
             "UNDELIVERABLE_RESULTS_DIR", "PROACTIVE_ROOM", "PROACTIVE_CLAIM_GATE", "GATEWAY_INSTANCE")
    saved = {n: getattr(m, n) for n in names if hasattr(m, n)}
    tasks = root / "tasks"
    tasks.mkdir()
    m.TASKS_DIR, m._STATE = tasks, root / "state"
    m._WITHHELD_DM_CACHE = m._STATE / "withheld-review-dm.json"
    m._WITHHELD_CONTROL_DIR = m._STATE / "withheld-review-control-results"
    m._LOG_DIR, m._LOG_FILE, m._LOCK_WS = root / "logs", root / "logs" / "gateway-bridge.log", root
    m.RESULTS_DIR = root / "results"
    m.ARCHIVE_RESULTS_DIR = m.RESULTS_DIR / "archive"
    m.UNDELIVERABLE_RESULTS_DIR = m.RESULTS_DIR / "undelivered"
    m.ARCHIVE_RESULTS_DIR.mkdir(parents=True)
    m.PROACTIVE_ROOM, m.PROACTIVE_CLAIM_GATE = OWNER_DM, None
    m._GATEWAY_OWNER_DM_HINT = ""
    m._reenroll_identity = lambda: AGENT
    m._gateway_owner = lambda: OWNER
    m._WITHHELD_TASK_OUTPUT.clear()
    m._STATE.mkdir(parents=True)
    m._ROUTING.update(owner_dm=OWNER_DM, loaded=True, next=m.time.time() + 3600)

    sent, refusing, created, creates, dm_refuses = [], set(), ["!fresh:ag2.space"], [], [False]
    hook = {}

    def fake_req(method, path, payload=None, timeout=35, **_kw):
        payload = payload or {}
        if payload.get("op") == "create":
            creates.append(created[0])
            return {"ok": True, "room_id": created[0]}
        if payload.get("op") == "members":
            return {"members": [{"user_id": AGENT}, {"user_id": OWNER}]}
        room = payload.get("room_id")
        sent.append((room, str(payload.get("body") or "")))
        if room in hook:
            hook.pop(room)()
        if room == OWNER_DM and dm_refuses[0]:
            raise forbidden()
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

    def drain(passes=3):
        for _ in range(passes):
            m._post_proactive()

    def dm_sends():
        return [body for room, body in sent if room == OWNER_DM]

    def drop(tid, fresh):
        """The cached room and the new one both refuse: the review is dropped."""
        m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": m._gateway_owner(), "room_id": OLD,
                                                    "private": True}))
        m._REVIEW_ROOM_CREATE_BACKOFF.clear()
        refusing.clear()
        refusing.update({OLD, fresh})
        created[0] = fresh
        write_task(tid)
        return scan_for_a_minute(tid)

    m._req = fake_req
    logged = []
    try:
        with mock.patch.object(m, "_log", logged.append):
            # --- (a) both review rooms refuse, and so does the owner DM
            dm_refuses[0] = True
            got = drop("task-drop-a", "!fresh-a:ag2.space")
            check("dropped" in (got[-1][1] or ""), "a) the review is dropped")
            drain()
            check(any("task-drop-a" in b for b in dm_sends()),
                  "a) the notice was offered to the owner DM, which refused it")
            check(all(no_secret(b) for b in dm_sends()), "a) no withheld content reached the owner DM")
            hc = load_health_check()
            probe = getattr(hc, "check_withheld_reviews_dropped", None)
            result = probe(root) if probe else {"status": "missing", "detail": ""}
            check(result["status"] == "warn" and "task-drop-a" in result["detail"],
                  f"a) the health-check probe names the dropped review by task id ({result})")
            check(no_secret(result["detail"]), "a) the warning carries no withheld content")
            notices = [p.read_text() for p in m.RESULTS_DIR.rglob("*withheld-dropped*")]
            check(all(no_secret(n) for n in notices), "a) no queued notice carries withheld content")

            # --- (b) both review rooms refuse, the owner DM works
            dm_refuses[0] = False
            sent.clear()
            for p in m.RESULTS_DIR.glob("proactive-*"):
                p.unlink()
            entries = m._STATE / "withheld-dropped-notices"
            os.chmod(entries, 0o755)
            got = drop("task-drop-b", "!fresh-b:ag2.space")
            check("dropped" in (got[-1][1] or ""), "b) the review is dropped")
            mode = entries.stat().st_mode & 0o777
            check(mode == 0o700, f"b) the notice entries are readable by this account only ({oct(mode)})")
            drain()
            notes = [b for b in dm_sends() if "task-drop-b" in b]
            check(len(notes) == 1, f"b) exactly one notice reaches the owner DM ({len(notes)})")
            check(all(no_secret(b) for b in dm_sends()), "b) the notice carries no withheld content")
            os.chmod(entries, 0o755)  # a directory an older bridge left open
            m._retry_held_drop_notices()
            mode = entries.stat().st_mode & 0o777
            check(mode == 0o700, f"b) a retry tightens an existing entries directory ({oct(mode)})")
            logged.clear()
            real_chmod = os.chmod
            def refuse(path, mode, *a, **kw):
                if str(path) == str(entries):
                    raise PermissionError(1, "Operation not permitted", str(path))
                return real_chmod(path, mode, *a, **kw)
            with mock.patch.object(os, "chmod", refuse):
                m._retry_held_drop_notices()
            warned = [ln for ln in logged if "could not be made private" in ln]
            check(len(warned) == 1, f"b) a directory that cannot be tightened is reported ({len(warned)})")
            check(all("task-drop" not in ln and "@" not in ln and str(entries) not in ln for ln in warned),
                  f"b) that report names no task, owner or path ({warned[:1]})")
            check(all(no_secret(line) for line in logged), "a/b) no log line carries withheld content")

            # --- (c) two reviews fail on the same room; the second fails after a replacement is cached
            sent.clear()
            creates.clear()
            refusing.clear()
            refusing.add(OLD)
            created[0] = "!replacement:ag2.space"
            m._REVIEW_ROOM_CREATE_BACKOFF.clear()
            m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": True}))
            write_task("task-race-1")
            write_task("task-race-2")
            # task-race-2 is sent to OLD first; task-race-1 fails and re-routes before that send's 400 lands
            hook[OLD] = lambda: (hook.__setitem__(OLD, lambda: None),
                                 m._guarded_result_body("task-race-1", BODY))
            got = m._guarded_result_body("task-race-2", BODY)
            cache = json.loads(m._WITHHELD_DM_CACHE.read_text())
            check((cache.get("room_id"), cache.get("private")) == ("!replacement:ag2.space", True),
                  f"c) the healthy replacement stays cached ({cache})")
            check(creates == ["!replacement:ag2.space"], f"c) no extra room is created ({creates})")
            check(got[0] == "[no-send]" and "dropped" not in (got[1] or ""),
                  f"c) the second review settles in the replacement ({got})")

            # --- the notice cannot be queued: logged, and the probe still lists the drop
            logged.clear()
            with mock.patch.object(m, "_durable_write", lambda *_a: False):
                got = drop("task-drop-write", "!fresh-write:ag2.space")
            check("dropped" in (got[-1][1] or "") and any("dropped notice" in ln for ln in logged),
                  "write: a notice that cannot be queued is logged, the review still settles")
            listed = load_health_check().check_withheld_reviews_dropped(root)["detail"]
            check("task-drop-write" in listed, "write: the health-check probe lists the unnoticed drop")

            # --- (d) the mark's write raises: one notice is still sent and the failure is logged loudly;
            # a second pass, after the first notice was delivered and its file removed, sends no second one
            logged.clear()
            sent.clear()
            real_update = m.team_result_guard.update_record

            def mark_write_fails(path, record, *args, **kw):
                if m.team_result_guard.DROPPED_FIELD in record:
                    raise OSError("disk full")
                return real_update(path, record, *args, **kw)

            with mock.patch.object(m.team_result_guard, "update_record", side_effect=mark_write_fails):
                got = drop("task-drop-unmarked", "!fresh-unmarked:ag2.space")
                drain()
                first_gone = not list(m.RESULTS_DIR.glob("proactive-*withheld-dropped*"))
                m._WITHHELD_TASK_OUTPUT.clear()
                m._REVIEW_ROOM_REFUSALS.clear()
                drop("task-drop-unmarked", "!fresh-unmarked2:ag2.space")  # a second pass over the same review
                drain()
            notes = [b for b in dm_sends() if "task-drop-unmarked" in b]
            check("dropped" in (got[-1][1] or "") and first_gone and len(notes) == 1
                  and all(no_secret(b) for b in notes),
                  f"d) a drop whose mark fails sends the owner exactly one notice over two passes ({len(notes)})")
            loud = [ln for ln in logged if "NOT RECORDED" in ln and "task-drop-unmarked" in ln]
            check(bool(loud) and "OSError" in loud[0] and "upgraded" in loud[0] and all(no_secret(ln) for ln in loud),
                  f"d) the failed mark is logged loudly with the task id and reason ({loud[:1]})")

            # --- (f) two lanes on one homeserver: lane b's notice is bound to lane b's agent, owner and DM
            def lane(instance, agent, owner, dm):
                m.GATEWAY_INSTANCE = instance
                m._reenroll_identity = lambda: agent
                m._gateway_owner = lambda: owner
                m._ROUTING.update(owner_dm=dm, persisted=dm, persisted_private=bool(dm), identity=agent,
                                  gateway=m.URL, loaded=True, next=m.time.time() + 3600)

            AGENT_B, OWNER_B, DM_B = "@agentb:ag2.space", "@ownerb:ag2.space", "!dmb:ag2.space"
            sent.clear()
            lane("b", AGENT_B, OWNER_B, DM_B)
            got = drop("task-lane-b", "!fresh-lane-b:ag2.space")
            check("dropped" in (got[-1][1] or ""), "f) lane b's review is dropped")
            lane("", AGENT, OWNER, OWNER_DM)  # the primary drains the shared results dir
            drain()
            leaked = [(r, b) for r, b in sent if "task-lane-b" in b]
            check(not leaked, f"f) the primary never delivers lane b's notice, nor to its own owner ({leaked})")
            lane("b", AGENT_B, OWNER_B, "")  # lane b cannot verify its own owner DM
            drain()
            check(not [b for r, b in sent if "task-lane-b" in b] and list(m.RESULTS_DIR.glob("*withheld-dropped*")),
                  "f) lane b holds its notice while its own DM cannot be verified")
            lane("b", AGENT_B, "@someone-else:ag2.space", DM_B)  # the lane's owner changed since the drop
            drain()
            check(not [b for r, b in sent if "task-lane-b" in b], "f) and holds it when the owner changed")
            lane("b", AGENT_B, OWNER_B, DM_B)
            drain()
            delivered = [(r, b) for r, b in sent if "task-lane-b" in b]
            check([r for r, _ in delivered] == [DM_B], f"f) lane b delivers it to its own owner DM ({delivered})")
            lane("", AGENT, OWNER, OWNER_DM)

            # --- (e) two threads race on the review-room cache: one forgets the refused room while the
            # other opens its replacement. Both read before either writes; the replacement must survive.
            created[0] = "!raced:ag2.space"
            creates.clear()
            m._REVIEW_ROOM_CREATE_BACKOFF.clear()
            m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": False,
                                                        "refused": [OLD], "refused_hint": ""}))
            barrier, opened = threading.Barrier(2, timeout=1.0), threading.Event()
            real_read, real_write = m._read_private_json, m._atomic_private_json

            def read_together(path):
                value = real_read(path)
                # the forget's read meets the read the opener makes after its create, right before it writes
                if path == m._WITHHELD_DM_CACHE and (threading.current_thread().name == "forget" or creates):
                    try:
                        barrier.wait()  # under a lock the other thread cannot read yet: this times out
                    except threading.BrokenBarrierError:
                        pass
                return value

            def write_in_order(path, payload):
                if path == m._WITHHELD_DM_CACHE and threading.current_thread().name == "forget":
                    opened.wait(1.0)  # the forget lands last, as a slow writer would
                real_write(path, payload)
                if threading.current_thread().name == "open":
                    opened.set()

            errors = []

            def run(fn):
                try:
                    fn()
                except Exception as exc:  # noqa: BLE001 - reported below
                    errors.append(exc)

            with mock.patch.object(m, "_read_private_json", read_together), \
                    mock.patch.object(m, "_atomic_private_json", write_in_order):
                threads = [threading.Thread(target=run, name="forget", args=(lambda: m._forget_review_room(OLD),)),
                           threading.Thread(target=run, name="open", args=(lambda: m._owner_review_dm(OWNER),))]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(10)
            cache = json.loads(m._WITHHELD_DM_CACHE.read_text())
            check(not errors and (cache.get("room_id"), cache.get("private")) == ("!raced:ag2.space", True),
                  f"e) the replacement survives a concurrent forget ({cache}, {errors})")
            again = m._owner_review_dm(OWNER)
            check(again == "!raced:ag2.space" and creates == ["!raced:ag2.space"],
                  f"e) the next review reuses it, no extra room ({again}, {creates})")

            # --- (g) a slow room create holds no lock: another review's cache access goes on meanwhile,
            # and the create re-reads the cache before it writes, so the concurrent change is not lost
            creates.clear()
            m._REVIEW_ROOM_CREATE_BACKOFF.clear()
            m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": False}))
            created[0] = "!slow:ag2.space"
            entered, release = threading.Event(), threading.Event()
            real_req = m._req

            def slow_create(method, path, payload=None, timeout=35, **kw):
                if (payload or {}).get("op") == "create":
                    entered.set()
                    release.wait(5.0)
                return real_req(method, path, payload, timeout, **kw)

            m._req = slow_create
            errors.clear()
            slow = threading.Thread(target=run, args=(lambda: m._owner_review_dm(OWNER),))
            slow.start()
            entered.wait(5.0)
            fast = threading.Thread(target=run, args=(lambda: m._forget_review_room(OLD),))
            began = m.time.monotonic()
            fast.start()
            fast.join(3.0)
            unblocked = not fast.is_alive() and m.time.monotonic() - began < 1.0
            release.set()
            slow.join(10)
            m._req = real_req
            cache = json.loads(m._WITHHELD_DM_CACHE.read_text())
            check(unblocked, "g) a slow create does not block another review's cache access")
            check(not errors and (cache.get("room_id"), cache.get("private")) == ("!slow:ag2.space", True)
                  and OLD in (cache.get("refused") or []),
                  f"g) the new room is cached and the concurrent refusal is kept ({cache}, {errors})")

            # --- (h) no verified owner DM when the review drops: the notice is held, then released once
            # this lane's DM is verified, exactly once; another lane's held entry is never released here
            sent.clear()
            lane("", AGENT, OWNER, "")
            drop("task-held", "!fresh-held:ag2.space")
            m._retry_withheld_reviews()
            check(not [p for p in m.RESULTS_DIR.glob("*withheld-dropped*.txt") if "task-held" in p.read_text()],
                  "h) a drop with no verified owner DM queues no notice yet")
            lane("", AGENT, "@someone-else:ag2.space", OWNER_DM)
            m._retry_withheld_reviews()
            drain()
            check(not [b for _, b in sent if "task-held" in b], "h) a held notice is not bound to a new owner")
            lane("", AGENT, OWNER, OWNER_DM)
            m._retry_withheld_reviews()
            m._retry_withheld_reviews()
            drain()
            held = [r for r, b in sent if "task-held" in b]
            check(held == [OWNER_DM], f"h) once verified, the held notice is sent once to that DM ({held})")
            ledgers = m._STATE / "withheld-dropped-notices"
            (ledgers / "wr_0000000000000077.json").write_text(json.dumps(
                {"lane": "b", "agent": AGENT_B, "owner": "", "room": "", "task": "x", "why": "y"}))
            (ledgers / "wr_0000000000000078.json").write_text("{")
            m._retry_withheld_reviews()
            check(not list(m.RESULTS_DIR.glob("*wr_0000000000000077*")), "h) another lane's held entry stays held")

            # --- (i) the drain holds a notice whose binding cannot be read or whose owner cannot be read
            sent.clear()
            stray = m.RESULTS_DIR / m.proactive_filename("withheld-dropped-wr_0000000000000078", "ag2space")
            stray.write_text(f"[channel: {OWNER_DM}]\nnotice for task-stray\n")
            drain()
            check(stray.exists() and not sent, "i) a notice with an unreadable binding is held")
            stray.unlink()
            lane("", AGENT, OWNER, OWNER_DM)
            drop("task-owner-raises", "!fresh-owner-raises:ag2.space")
            sent.clear()

            def owner_fails():
                raise OSError("registry down")

            m._gateway_owner = owner_fails
            drain()
            check(not [b for _, b in sent if "task-owner-raises" in b], "i) an owner that cannot be read holds it")
            m._gateway_owner = lambda: OWNER
            with mock.patch.object(m, "_drop_notice_binding", side_effect=[(True, ""), (False, "moved")] * 3):
                drain(1)
            check(not [b for _, b in sent if "task-owner-raises" in b]
                  and list(m.RESULTS_DIR.glob("*withheld-dropped*")),
                  "i) a binding that no longer holds on the claimed file hands it back")
            drain()
            check(len([b for _, b in sent if "task-owner-raises" in b]) == 1, "i) and it is sent once it holds")

            # --- (j) a drop already recorded is not told twice; a queue that raises is logged
            artifact = m.team_result_guard.withheld_review_artifact(m._STATE, "task-owner-raises", BODY)
            before = sorted(p.name for p in ledgers.iterdir())
            m._report_dropped_review(artifact, "again", "task-owner-raises")
            check(sorted(p.name for p in ledgers.iterdir()) == before, "j) an already recorded drop is not re-told")
            logged.clear()
            with mock.patch.object(m, "_queue_drop_notice", side_effect=OSError("boom")):
                drop("task-queue-raises", "!fresh-queue-raises:ag2.space")
            check(any("dropped notice for task task-queue-raises failed" in ln for ln in logged),
                  "j) a notice queue that raises is logged")

            # --- (k) another review caches a usable room while this one's create is in flight: it is kept
            creates.clear()
            m._REVIEW_ROOM_CREATE_BACKOFF.clear()
            m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": False}))
            created[0] = "!unused:ag2.space"

            def other_caches(method, path, payload=None, timeout=35, **kw):
                if (payload or {}).get("op") == "create":
                    m._WITHHELD_DM_CACHE.write_text(json.dumps(
                        {"owner": OWNER, "room_id": "!other:ag2.space", "private": True}))
                return real_req(method, path, payload, timeout, **kw)

            m._req = other_caches
            got_room = m._owner_review_dm(OWNER)
            m._req = real_req
            cache = json.loads(m._WITHHELD_DM_CACHE.read_text())
            check(got_room == "!other:ag2.space" and cache.get("room_id") == "!other:ag2.space",
                  f"k) the room another review cached meanwhile is kept ({got_room}, {cache})")

            # --- (l) an unreadable owner holds the notice until it reads; a ledger that cannot be written,
            # or a retry pass that raises, is logged
            sent.clear()
            logged.clear()
            lane("", AGENT, OWNER, OWNER_DM)
            real_owner, real_queue = m._gateway_owner, m._queue_drop_notice

            def owner_fails():
                raise OSError("registry down")

            def queue_without_owner(*args):
                m._gateway_owner = owner_fails  # only the notice's own owner lookup fails
                try:
                    real_queue(*args)
                finally:
                    m._gateway_owner = real_owner

            with mock.patch.object(m, "_queue_drop_notice", queue_without_owner):
                got = drop("task-owner-unknown", "!fresh-owner-unknown:ag2.space")
            check("dropped" in (got[-1][1] or ""), "l) the review is dropped")
            m._gateway_owner = owner_fails
            m._retry_withheld_reviews()  # still unreadable: stays held
            m._gateway_owner = real_owner
            drain()
            check(not [b for _, b in sent if "task-owner-unknown" in b], "l) an unreadable owner holds the notice")
            entry = json.loads(m._drop_notice_ledger(m.team_result_guard.withheld_review_artifact(
                m._STATE, "task-owner-unknown", BODY).stem).read_text())
            recorded = json.loads(m.team_result_guard.withheld_review_artifact(
                m._STATE, "task-owner-unknown", BODY).read_text()).get("review_owner")
            check(entry.get("owner") == recorded == OWNER and not entry.get("queued"),
                  f"l) the held entry is bound to the owner the review was sent to, never empty ({entry.get('owner')!r})")
            m._retry_withheld_reviews()
            drain()
            check(len([b for _, b in sent if "task-owner-unknown" in b]) == 1,
                  "l) and it is released once that same owner verifies")

            # --- (m) the lookup fails at the drop AND the lane's owner changes before the retry: the notice
            # stays bound to the owner the review was addressed to, so it stays held
            sent.clear()
            with mock.patch.object(m, "_queue_drop_notice", queue_without_owner):
                got = drop("task-owner-moved", "!fresh-owner-moved:ag2.space")
            check("dropped" in (got[-1][1] or ""), "m) the review is dropped")
            lane("", AGENT, "@new-owner:ag2.space", OWNER_DM)
            for _ in range(2):
                m._retry_withheld_reviews()
                drain()
            check(not [b for _, b in sent if "task-owner-moved" in b],
                  "m) a notice whose owner lookup failed is not adopted by the lane's new owner")
            lane("", AGENT, OWNER, OWNER_DM)
            m._retry_withheld_reviews()
            drain()
            check(len([b for _, b in sent if "task-owner-moved" in b]) == 1,
                  "m) it is delivered once the original owner verifies again")
            # no owner can be proven at all: held, whoever verifies
            m._gateway_owner = owner_fails
            m._queue_drop_notice("wr_00000000000000aa", "task-no-owner", "why")
            m._gateway_owner = real_owner
            m._retry_withheld_reviews()
            drain()
            check(not [b for _, b in sent if "task-no-owner" in b], "m) with no provable owner it stays held")
            with mock.patch.object(m, "_write_if_absent", lambda *_a, **_k: False):
                drop("task-ledger-fails", "!fresh-ledger-fails:ag2.space")
            check(any("task task-ledger-fails was not queued" in ln for ln in logged),
                  "l) a ledger that cannot be written is logged")
            with mock.patch.object(m, "_retry_held_drop_notices", side_effect=OSError("disk")):
                m._retry_withheld_reviews()
            check(any("drop notices: retry deferred" in ln for ln in logged), "l) a retry pass that raises is logged")

            # --- (n) the agent is relinked to another owner between the refused send and the reroute: the
            # review is held and sent nowhere; with the same owner the reroute still delivers
            for relinked in (True, False):
                tid, fresh = f"task-relink-{relinked}", f"!fresh-relink-{relinked}:ag2.space"
                sent.clear()
                creates.clear()
                logged.clear()
                lane("", AGENT, OWNER, OWNER_DM)
                m._REVIEW_ROOM_CREATE_BACKOFF.clear()
                m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": True}))
                refusing.clear()
                refusing.add(OLD)
                created[0] = fresh
                if relinked:
                    hook[OLD] = lambda: lane("", AGENT, "@new-owner:ag2.space", OWNER_DM)
                write_task(tid)
                got = scan_for_a_minute(tid)
                hook.pop(OLD, None)
                reviews = [r for r, b in sent if "Private result review" in b or "Yes" in b]
                if relinked:
                    check(reviews == [OLD] and not creates,
                          f"n) after a relink the reroute sends the review nowhere ({reviews}, {creates})")
                    check(got[-1][0] == "[no-send]" and "held" in (got[-1][1] or "")
                          and any("HELD" in ln for ln in logged),
                          f"n) the review is held, visibly ({got[-1][1]})")
                    listed = [d["task_id"] for d in m.team_result_guard.dropped_reviews(m._STATE)]
                    check(tid in listed, "n) the record the health-check probe lists marks the held review")
                    drain()
                    check(not [b for r, b in sent if tid in b], "n) no notice reaches the new owner's DM")
                else:
                    check(reviews == [OLD, fresh, fresh] and creates == [fresh],
                          f"n) with the same owner the reroute delivers to a new room ({reviews})")
            lane("", AGENT, OWNER, OWNER_DM)

            # --- (o) a dropped review whose record carries no owner: its notice stays held, never bound to
            # whoever owns the lane when it is queued
            sent.clear()
            lane("", AGENT, OWNER, OWNER_DM)
            write_task("task-unowned")
            m._guarded_result_body("task-unowned", "[channel: !elsewhere:ag2.space]\nunowned output\n")
            unowned = m.team_result_guard.withheld_review_artifact(
                m._STATE, "task-unowned", "[channel: !elsewhere:ag2.space]\nunowned output\n")
            bare = json.loads(unowned.read_text())
            bare.pop("review_owner", None)
            bare["status"] = "pending_dm"
            unowned.write_text(json.dumps(bare))
            m._report_dropped_review(unowned, "both rooms refused", "task-unowned")
            for _ in range(2):
                m._retry_withheld_reviews()
                drain()
            entry = json.loads(m._drop_notice_ledger(unowned.stem).read_text())
            check(not [b for _, b in sent if "task-unowned" in b] and entry.get("owner") == "",
                  f"o) with no owner on the record the notice stays held ({entry.get('owner')!r})")

            # --- (p) the owner lookup fails as the result is withheld: held visibly (marked, listed by the
            # probe), nothing sent, and its notice stays held even once a lookup works again
            sent.clear()
            lane("", AGENT, OWNER, OWNER_DM)
            write_task("task-unverified")
            m._gateway_owner = owner_fails
            got = m._guarded_result_body("task-unverified", "[channel: !elsewhere:ag2.space]\nunverified output\n")
            m._gateway_owner = lambda: OWNER
            for _ in range(2):
                m._retry_withheld_reviews()
                drain()
            listed = [d["task_id"] for d in m.team_result_guard.dropped_reviews(m._STATE)]
            check(got[0] == "[no-send]" and "held" in (got[1] or "") and "task-unverified" in listed
                  and not [b for _, b in sent if "task-unverified" in b or "unverified output" in b],
                  f"p) an unverified owner is held visibly and nothing is sent ({got[1]})")

            # --- (q) a drop recorded with no notice entry (the process stopped, or the entry could not be
            # written, between the two): the retry queues its notice once, to the recorded owner only
            def pending_record(tid, owner=OWNER, agent=AGENT):
                """A live pending review for `tid` as this bridge records one, then re-owned as asked."""
                text = f"[channel: !elsewhere:ag2.space]\n{tid} output\n"
                write_task(tid)
                m._guarded_result_body(tid, text)
                path = m.team_result_guard.withheld_review_artifact(m._STATE, tid, text)
                record = {**json.loads(path.read_text()), "status": "pending_dm", "agent_id": agent}
                record.pop("review_owner", None)
                path.write_text(json.dumps({**record, **({"review_owner": owner} if owner else {})}))
                return path

            def retried(passes=2):
                for _ in range(passes):
                    m._retry_withheld_reviews()
                    drain()

            def told(tid):
                return [r for r, b in sent if tid in b and "could not be delivered" in b]

            sent.clear()
            lane("", AGENT, OWNER, OWNER_DM)
            lost = pending_record("task-entry-lost")
            m.team_result_guard.mark_review_dropped(lost, "both rooms refused", now=1.0)  # then the process stopped
            check(not m._drop_notice_ledger(lost.stem).exists(), "q) (the drop is recorded with no notice entry)")
            m._report_dropped_review(lost, "both rooms refused", "task-entry-lost")  # the next attempt
            retried()
            check(told("task-entry-lost") == [OWNER_DM],
                  f"q) a recorded drop with no notice entry is told once on the retry ({told('task-entry-lost')})")
            retried()
            check(told("task-entry-lost") == [OWNER_DM], "q) and never again on later passes")
            unwritten = pending_record("task-entry-unwritten")
            with mock.patch.object(m, "_write_if_absent", return_value=False):
                m._report_dropped_review(unwritten, "both rooms refused", "task-entry-unwritten")
            check(not m._drop_notice_ledger(unwritten.stem).exists() and not told("task-entry-unwritten"),
                  "q) (the notice entry could not be written at the drop)")
            retried()
            check(told("task-entry-unwritten") == [OWNER_DM],
                  f"q) an entry that could not be written is queued once on the retry ({told('task-entry-unwritten')})")
            ownerless = pending_record("task-entry-ownerless", owner="")
            m.team_result_guard.mark_review_dropped(ownerless, "both rooms refused", now=2.0)
            theirs = pending_record("task-entry-theirs", agent=AGENT_B)
            m.team_result_guard.mark_review_dropped(theirs, "both rooms refused", now=3.0)
            relinked = pending_record("task-entry-relinked")
            m.team_result_guard.mark_review_dropped(relinked, "both rooms refused", now=4.0)
            lane("", AGENT, "@someone-else:ag2.space", OWNER_DM)
            retried()
            entry = json.loads(m._drop_notice_ledger(ownerless.stem).read_text())
            check(not told("task-entry-ownerless") and entry.get("owner") == "" and not entry.get("queued"),
                  f"q) an ownerless drop is entered held, never bound to the lane's owner ({entry.get('owner')!r})")
            check(not told("task-entry-theirs") and not m._drop_notice_ledger(theirs.stem).exists(),
                  "q) another agent's dropped record is left to its own bridge")
            entry = json.loads(m._drop_notice_ledger(relinked.stem).read_text())
            check(not told("task-entry-relinked") and entry.get("owner") == OWNER and not entry.get("queued"),
                  f"q) after a relink the notice is held for the recorded owner, not sent ({entry})")
            lane("", AGENT, OWNER, OWNER_DM)
            retried()
            check(told("task-entry-relinked") == [OWNER_DM] and not told("task-entry-ownerless"),
                  f"q) and it is sent once when that owner verifies again ({told('task-entry-relinked')})")
            gone = pending_record("task-entry-unreadable")
            m.team_result_guard.mark_review_dropped(gone, "both rooms refused", now=5.0)
            with mock.patch.object(m, "_read_review_json", return_value=None):
                retried(1)
            check(not m._drop_notice_ledger(gone.stem).exists(), "q) a record that cannot be read is left for a later pass")

            # --- (r) the notice file is written but its entry's `queued` write fails: the retry writes the
            # notice again under the same name and body, so the owner is still told exactly once
            for delivered_first in (True, False):
                tid = f"task-entry-requeued-{int(delivered_first)}"
                sent.clear()
                again = pending_record(tid)
                real = m._durable_write
                with mock.patch.object(m, "_durable_write",
                                       lambda p, t: p.parent.name != "withheld-dropped-notices" and real(p, t)):
                    m._report_dropped_review(again, "both rooms refused", tid)
                entry = json.loads(m._drop_notice_ledger(again.stem).read_text())
                check(not entry.get("queued"), f"r) (delivered first: {delivered_first}) the entry still reads unqueued")
                if delivered_first:
                    drain()
                retried()
                check(told(tid) == [OWNER_DM],
                      f"r) (delivered first: {delivered_first}) the owner is told exactly once ({told(tid)})")
            # --- (s) the bridge restarted: a queued result whose task this process never accepted is held,
            # marked dropped and listed by the probe; its notice names no owner, so it is never sent
            def restart():
                for memory in (m._ACCEPTED_TASKS, m._UNBINDABLE, m._WITHHELD_TASK_OUTPUT, m._REVIEW_ROOM_REFUSALS):
                    memory.clear()

            marks, real_mark = [], m.team_result_guard.mark_review_dropped

            def marking(*args, **kw):
                marks.append(real_mark(*args, **kw))
                return marks[-1]

            for recorded in (True, False):
                tid = f"task-restart-{'recorded' if recorded else 'unrecorded'}"
                text = f"[channel: !elsewhere:ag2.space]\n{tid} output\n"
                clean = lambda s: f"{tid} output" not in s and "!elsewhere" not in s  # noqa: E731
                lane("", AGENT, OWNER, OWNER_DM)
                if recorded:
                    pending_record(tid, owner="")
                else:
                    write_task(tid)
                review = m.team_result_guard.withheld_review_artifact(m._STATE, tid, text)
                check(review.is_file() == recorded, f"s) ({tid}: its review record is on disk first: {recorded})")
                restart()
                sent.clear()
                logged.clear()
                marks.clear()
                # marked at the epoch: the probe names only the four oldest drops
                with mock.patch.object(m.time, "time", lambda: 0.0), \
                        mock.patch.object(m.team_result_guard, "mark_review_dropped", marking):
                    got = m._guarded_result_body(tid, text, queued=True)
                review = m.team_result_guard.withheld_review_artifact(m._STATE, tid, text)
                record = json.loads(review.read_text())
                why = (record.get("dropped") or {}).get("why", "")
                check(got[0] == "[no-send]" and "held" in (got[1] or "") and not sent,
                      f"s) {tid}: the result is held and nothing is sent to any room ({got}, {sent})")
                check("held:" in why and "this bridge did not accept its task" in why
                      and not record.get("review_owner"),
                      f"s) {tid}: its record is marked dropped with the restart reason, no owner bound ({why!r})")
                check(tid in [d["task_id"] for d in m.team_result_guard.dropped_reviews(m._STATE)],
                      f"s) {tid}: the dropped reviews list it")
                result = load_health_check().check_withheld_reviews_dropped(root)
                check(result["status"] == "warn" and tid in result["detail"] and clean(result["detail"]),
                      f"s) {tid}: the health-check probe warns and names the task, not its content ({result})")
                entry_path = m._drop_notice_ledger(review.stem)
                entry = json.loads(entry_path.read_text())
                check((entry.get("owner"), entry.get("room"), entry.get("queued")) == ("", "", False)
                      and entry.get("task") == tid and clean(entry_path.read_text()),
                      f"s) {tid}: its notice is entered held, bound to no owner or room ({entry})")
                check(any("HELD" in ln and "did not accept its task" in ln for ln in logged)
                      and any(f"task {tid} is held: no verified owner DM" in ln for ln in logged)
                      and all(clean(ln) for ln in logged),
                      f"s) {tid}: the hold and the held notice are logged, without the content")
                before = (review.read_text(), entry_path.read_text(), sorted(p.name for p in ledgers.iterdir()))
                with mock.patch.object(m.team_result_guard, "mark_review_dropped", marking):
                    same = m._guarded_result_body(tid, text, queued=True)  # the next pass of this process
                    restart()
                    again = m._guarded_result_body(tid, text, queued=True)  # and after another restart
                check(marks == [True, False] and same == got and again[0] == "[no-send]" and "held" in again[1]
                      and before == (review.read_text(), entry_path.read_text(),
                                     sorted(p.name for p in ledgers.iterdir())),
                      f"s) {tid}: later passes mark nothing again and enter no second notice ({marks})")
                retried()
                check(not list(m.RESULTS_DIR.rglob(f"*withheld-dropped-{review.stem}*"))
                      and not [(r, b) for r, b in sent if tid in b]
                      and any(f"{review.stem}: the dropped notice stays held" in ln for ln in logged),
                      f"s) {tid}: no notice is queued or sent, even with the owner and DM verified ({sent})")
    finally:
        for n, v in saved.items():
            setattr(m, n, v)
        m._WITHHELD_TASK_OUTPUT.clear()
        m._REVIEW_ROOM_REFUSALS.clear()
        m._REVIEW_ROOM_CREATE_BACKOFF.clear()
        m._ROUTING.update(owner_dm="", loaded=False, next=0.0)

print("PASS: 0 failure(s)" if not fail else "FAIL: withheld review drop visibility")
sys.exit(fail)
