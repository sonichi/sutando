#!/usr/bin/env python3
"""A withheld review that every private review room refused is visible to the owner, and only the
room that refused is forgotten (follow-up to #7030).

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
             "UNDELIVERABLE_RESULTS_DIR", "PROACTIVE_ROOM", "PROACTIVE_CLAIM_GATE")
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
        m._WITHHELD_DM_CACHE.write_text(json.dumps({"owner": OWNER, "room_id": OLD, "private": True}))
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
            got = drop("task-drop-b", "!fresh-b:ag2.space")
            check("dropped" in (got[-1][1] or ""), "b) the review is dropped")
            drain()
            notes = [b for b in dm_sends() if "task-drop-b" in b]
            check(len(notes) == 1, f"b) exactly one notice reaches the owner DM ({len(notes)})")
            check(all(no_secret(b) for b in dm_sends()), "b) the notice carries no withheld content")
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

            # --- the notice cannot be queued, or marking raises: logged, and the probe still lists it
            for label, patch in (("write", mock.patch.object(m, "_durable_write", lambda *_a: False)),
                                 ("raise", mock.patch.object(m.team_result_guard, "mark_review_dropped",
                                                             side_effect=OSError("disk")))):
                logged.clear()
                with patch:
                    got = drop(f"task-drop-{label}", f"!fresh-{label}:ag2.space")
                check("dropped" in (got[-1][1] or "") and any("dropped notice" in ln for ln in logged),
                      f"{label}: a notice that cannot be queued is logged, the review still settles")
            listed = load_health_check().check_withheld_reviews_dropped(root)["detail"]
            check("task-drop-write" in listed, "write: the health-check probe lists the unnoticed drop")
    finally:
        for n, v in saved.items():
            setattr(m, n, v)
        m._WITHHELD_TASK_OUTPUT.clear()
        m._REVIEW_ROOM_REFUSALS.clear()
        m._REVIEW_ROOM_CREATE_BACKOFF.clear()
        m._ROUTING.update(owner_dm="", loaded=False, next=0.0)

print("PASS: 0 failure(s)" if not fail else "FAIL: withheld review drop visibility")
sys.exit(fail)
