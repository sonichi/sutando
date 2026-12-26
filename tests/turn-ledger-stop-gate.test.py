#!/usr/bin/env python3
"""A turn must end in a message or an explicit no-send.

THE GAP. `src/check-pending-tasks.sh` walks `<workspace>/tasks/` and requires a
ready `results/<same name>`, so it only ever sees a turn that ANSWERS A QUEUED
TASK. A proactive turn, or one that replies through `room_ops.py say`, has no
task file — and `say` writes nothing to disk — so the hook saw an empty queue,
emitted `{}`, and the agent went idle having said nothing to anybody. The owner's
rule ("the end of a turn must be a msg or no-send") had no enforcement surface at
all, because no surface knew whether a message had happened.

WHAT IS PINNED, AND WHY EACH CASE EARNS ITS PLACE:

  • The two evidence surfaces separately (a recorded send; a READY result file),
    because either one alone would pass a hook that only implemented the other.
  • An UNREADY result file must NOT count. A hook that accepted any file in
    `results/` would pass the empty-result case the sibling suite exists to
    reject, and readiness has one owner (`delivery.readiness`).
  • Both directions of the arming rule. "Inert with no ledger" is what keeps the
    three quiet cases in `check-pending-tasks-workspace.test.sh` quiet, so it is
    a contract, not an accident — and a gate that were inert in BOTH states would
    satisfy it while enforcing nothing, which is why the armed block is pinned
    beside it.
  • The boundary ADVANCES. Without `mark_stop` the gate would pass forever on one
    ancient send; the two-stops-in-a-row case is the only one that can tell a
    live boundary from a frozen one.
  • Task-block precedence, so the new gate cannot mask the older reason.
  • Fail-open when the gate itself cannot run. A Stop gate that fails closed
    wedges the agent into a turn it has no action left to end.

Run: python3 tests/turn-ledger-stop-gate.test.py
"""
from __future__ import annotations

import importlib
import importlib.util
import datetime
import io
import contextlib
import json
import os
import pathlib
import re
import subprocess
import sys
import types
from unittest import mock
import tempfile
import time

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

REPO = pathlib.Path(__file__).resolve().parent.parent
LEDGER_CLI = REPO / "src" / "turn_ledger.py"
ROOM_OPS = REPO / "skills" / "agent-room-ops"

sys.path.insert(0, str(REPO / "src"))
import turn_ledger  # noqa: E402

# Isolate from whatever session this process runs under; the two-session test
# below sets its own per-call session ids explicitly instead.
os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
# The hook gates only the launcher-marked core (or an enrolled worker); this suite is the core.
os.environ["SUTANDO_CORE_SESSION"] = "1"
# A worker session exports SUTANDO_INSTANCE_ID; inherited here it would put the hook in worker mode.
os.environ.pop("SUTANDO_INSTANCE_ID", None)


def _load_sibling_stub():
    """Reuse `_stub` from the sibling suite rather than copying its pinning.

    `_stub` pins REPO_DIR as well as the workspace: run from a temp dir,
    `dirname $0/..` points outside the repo, `sutando-config.sh` is never found,
    and the interpreter cascade silently falls back to PATH — the test would then
    measure the fallback instead of the contract. Its assertions on the hook's
    layout also fail loudly here if the hook is restructured.
    """
    path = REPO / "tests" / "stop-hook-emits-valid-json.test.py"
    spec = importlib.util.spec_from_file_location("_stop_hook_sibling", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._stub


_stub = _load_sibling_stub()

# What Claude Code pipes to a Stop hook; only this may move the turn boundary.
STOP_PAYLOAD = json.dumps({"hook_event_name": "Stop", "session_id": "test",
                           "stop_hook_active": False})

FAILURES: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok   {label}")
    else:
        print(f"  FAIL {label}\n     {detail}")
        FAILURES.append(label)


def _workspace(tmp: str) -> pathlib.Path:
    ws = pathlib.Path(tmp)
    (ws / "tasks").mkdir(exist_ok=True)
    (ws / "results").mkdir(exist_ok=True)
    return ws


def _hook(ws: pathlib.Path, repo_dir: pathlib.Path | None = None) -> dict:
    """Run the real hook against `ws`; return its decision ({} = may stop)."""
    stub = _stub(ws)
    if repo_dir is not None:
        stub.write_text(stub.read_text().replace(f'REPO_DIR="{REPO}"',
                                                 f'REPO_DIR="{repo_dir}"'))
    out = subprocess.run(["/bin/bash", str(stub)], capture_output=True, text=True,
                         input=STOP_PAYLOAD)
    assert out.returncode == 0, f"hook exited {out.returncode}: {out.stderr}"
    return json.loads(out.stdout or "{}")


def _cli(ws: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(LEDGER_CLI), "--workspace", str(ws), *args],
                          capture_output=True, text=True)


def _arm(ws: pathlib.Path) -> None:
    """Give the install its first recorded action, which is what arms the gate."""
    turn_ledger.record_no_send("arming the gate for this test", ws)


def _blocked(decision: dict) -> bool:
    return decision.get("decision") == "block"


def test_module_records_both_kinds() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.record_send("room", "!abc:ag2.space", ws)
        turn_ledger.record_no_send("nothing worth saying", ws)
        lines = turn_ledger.ledger_path(ws).read_text().splitlines()
        entries = [json.loads(x) for x in lines]
        check("a send records kind + target",
              entries[0]["kind"] == "room" and entries[0]["target"] == "!abc:ag2.space",
              repr(entries[0]))
        check("a no-send records its reason",
              entries[1]["kind"] == "no-send" and entries[1]["reason"] == "nothing worth saying",
              repr(entries[1]))
        check("every entry carries a numeric ts",
              all(isinstance(e["ts"], float) for e in entries), repr(entries))

        now = time.time()
        check("last_action_after returns the newest entry",
              turn_ledger.last_action_after(0, ws)["kind"] == "no-send",
              repr(turn_ledger.last_action_after(0, ws)))
        check("last_action_after is None when nothing is newer",
              turn_ledger.last_action_after(now + 60, ws) is None,
              repr(turn_ledger.last_action_after(now + 60, ws)))


def test_the_file_is_bounded_and_keeps_the_newest() -> None:
    """Past the cap, the oldest go and every surviving line still parses.

    The trim seeks to a byte offset, which lands mid-line; a scanner that kept
    that fragment would leave an unparseable first line in a file whose whole
    purpose is to be read back.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        for i in range(4000):
            turn_ledger.record_send("room", f"!room-{i:06d}:ag2.space", ws)
        size = turn_ledger.ledger_path(ws).stat().st_size
        raw = turn_ledger.ledger_path(ws).read_text().splitlines()
        entries = turn_ledger.read_entries(ws)
        check("the ledger stays under the cap", size <= turn_ledger.MAX_BYTES,
              f"{size} bytes > {turn_ledger.MAX_BYTES}")
        # What survives must be a contiguous NEWEST suffix. "the last entry is
        # last" is true of any trim direction — the newest append lands at the end.
        kept = [int(e["target"][6:12]) for e in entries]
        check("what survives is a contiguous suffix of the newest",
              kept and kept[0] > 0 and kept == list(range(kept[0], 4000)),
              f"kept {len(kept)} entries, first={kept[0] if kept else None}, "
              f"contiguous={kept == list(range(kept[0], 4000)) if kept else False}")
        check("no half-line survived the trim", len(entries) == len(raw),
              f"{len(raw)} lines but only {len(entries)} parsed")


def test_concurrent_writers_do_not_lose_or_interleave_a_line() -> None:
    """Through the production writer, per the shared-record rule in CLAUDE.md.

    Several workers can record in the same window. O_APPEND plus one `write()`
    per line is what makes that safe; a read-modify-write would silently drop
    whichever writer read first, and the loss is invisible in the file — it just
    holds fewer lines than were recorded.
    """
    workers, per_worker = 8, 60
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
                "import turn_ledger\n"
                "for i in range(%d): turn_ledger.record_send('room', sys.argv[3] + '-%%03d' %% i, sys.argv[2])\n"
                % per_worker)
        procs = [subprocess.Popen([sys.executable, "-c", code, str(REPO / "src"), str(ws), f"w{p}"])
                 for p in range(workers)]
        for proc in procs:
            proc.wait()
        raw = [ln for ln in turn_ledger.ledger_path(ws).read_text().splitlines() if ln.strip()]
        targets = {e["target"] for e in turn_ledger.read_entries(ws)}
        expected = {f"w{p}-{i:03d}" for p in range(workers) for i in range(per_worker)}
        check("no concurrent write was lost", targets == expected,
              f"{len(targets)} of {len(expected)} recorded; missing {len(expected - targets)}")
        check("no line was interleaved", len(raw) == len(expected),
              f"{len(raw)} raw lines for {len(expected)} records")


def test_an_archived_result_is_dated_not_dismissed() -> None:
    """Archival does not establish a prior turn boundary.

    The bridge archives a delivered result within seconds, independently of the
    turn ending, so a reply made THIS turn is routinely archived before Stop
    runs. Treating "archived" as "old" therefore blocks turns that did answer.
    The boundary is the timestamp, not the directory.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        month = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m")
        archive = ws / "results" / "archive" / month
        archive.mkdir(parents=True)

        boundary = time.time() - 5
        fresh = archive / "task-this-turn.txt"
        fresh.write_text("a delivered answer\n")
        check("an archived result newer than the boundary IS this turn's message",
              turn_ledger.delivery_after(boundary, ws) is not None,
              repr(turn_ledger.delivery_after(boundary, ws)))

        stale = archive / "task-last-turn.txt"
        stale.write_text("an older answer\n")
        os.utime(stale, (boundary - 60, boundary - 60))
        fresh.unlink()
        check("an archived result older than the boundary is not",
              turn_ledger.delivery_after(boundary, ws) is None,
              repr(turn_ledger.delivery_after(boundary, ws)))


def test_an_absent_ledger_is_nothing_sent_not_unjudgeable() -> None:
    """There is no arming rule, because arming defeated the gate.

    It previously allowed any turn while the ledger file was absent, and only a
    recorded send creates that file — so a turn that never sends never created
    the thing that would catch it. Measured on the live host: five consecutive
    silent turns all passed. Writing a result file does not create it either,
    which is how most replies are made here, so it would have stayed inert
    indefinitely while looking installed.

    Only the FIRST stop is unjudgeable: there is no boundary to measure from.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        # `check`'s detail argument is eager, so an inline `repr(_hook(ws))` runs
        # the hook again and spends this turn's one reminder before the assertion.
        first = _hook(ws)
        check("first ever stop is allowed (no boundary yet)", first == {}, repr(first))
        second = _hook(ws)
        check("a second silent turn is reminded", second != {}, repr(second))
        third = _hook(ws)
        check("the same turn is not reminded twice", third == {}, repr(third))


def test_hook_blocks_a_silent_turn() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        _arm(ws)
        _hook(ws)  # consumes the arming entry and sets the boundary
        decision = _hook(ws)
        check("armed + nothing said: the turn is blocked", _blocked(decision), repr(decision))
        check("the block says why",
              "no-send" in json.dumps(decision) and "message" in decision["reason"],
              repr(decision))


def test_a_recorded_send_lets_the_turn_end() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        _arm(ws)
        _hook(ws)
        turn_ledger.record_send("room", "!r:ag2.space", ws)
        check("a send since the last stop ends the turn", _hook(ws) == {}, repr(_hook(ws)))


def test_a_recorded_no_send_lets_the_turn_end() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        _arm(ws)
        _hook(ws)
        res = _cli(ws, "no-send", "read-only turn, nothing to report")
        check("the no-send CLI exits 0", res.returncode == 0, res.stderr)
        check("an explicit no-send ends the turn", _hook(ws) == {}, repr(_hook(ws)))


def test_the_result_file_surface() -> None:
    """The other way a reply leaves this agent — and readiness still decides."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        _arm(ws)
        _hook(ws)
        (ws / "results" / "proactive-1.txt").write_text("   \n\t\n")
        decision = _hook(ws)
        check("a whitespace-only result is not a message", _blocked(decision), repr(decision))
        (ws / "results" / "proactive-1.txt").write_text("here is the thing I found\n")
        check("a ready result ends the turn", _hook(ws) == {}, repr(_hook(ws)))


def test_the_boundary_advances() -> None:
    """One send must license exactly one turn ending, not every future one."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        _arm(ws)
        _hook(ws)
        turn_ledger.record_send("room", "!r:ag2.space", ws)
        first = _hook(ws)
        second = _hook(ws)
        check("the turn that spoke may end", first == {}, repr(first))
        check("the next turn cannot reuse that send", _blocked(second), repr(second))


def test_an_unanswered_task_still_blocks_with_the_task_reason() -> None:
    """Precedence: the new gate must not mask the older, more specific reason."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        _arm(ws)
        (ws / "tasks" / "task-1.txt").write_text("id: task-1\ntask: answer me\n")
        decision = _hook(ws)
        check("an unanswered task still blocks", _blocked(decision), repr(decision))
        check("and it is still the task reason",
              decision["reason"].startswith("Unprocessed tasks in tasks/: task-1.txt"), repr(decision))
        check("naming the task", "task-1.txt" in decision["additionalContext"],
              repr(decision)[:200])


def test_a_gate_that_cannot_run_fails_open() -> None:
    """A crashing gate exits nonzero with nothing on stdout — the same shape as a
    refusal minus the reason. It must let the turn end: a Stop gate that fails
    closed leaves the agent no action that clears it."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        _arm(ws)
        _hook(ws)
        check("control: this fixture blocks with the real gate", _blocked(_hook(ws)),
              "the fail-open case below would prove nothing")

        shadow = pathlib.Path(tmp) / "shadow-repo"
        (shadow / "src").mkdir(parents=True)
        (shadow / "scripts").symlink_to(REPO / "scripts")
        (shadow / "src" / "delivery").symlink_to(REPO / "src" / "delivery")
        (shadow / "src" / "turn_ledger.py").write_text(
            "import sys\nraise SystemExit(1)\n")
        decision = _hook(ws, repo_dir=shadow)
        check("a broken gate lets the turn end", decision == {}, repr(decision))


def test_room_ops_records_only_a_successful_say() -> None:
    """The wiring, through `room_ops._main` — the real dispatch, not a re-call.

    Run in a subprocess with the workspace pinned through the repo's documented
    test hatch, and the resolved path ASSERTED inside it: an unpinned run would
    write into the caller's live workspace, and this test is the one place that
    exercises resolution rather than passing a path.
    """
    driver = '''
import json, os, pathlib, sys
from unittest import mock
sys.path.insert(0, os.environ["ROOM_OPS"])
sys.path.insert(0, os.environ["SRC"])
import turn_ledger, room_ops
ws = pathlib.Path(os.environ["WS"]).resolve()
resolved = turn_ledger.ledger_path().resolve()
assert resolved == ws / "state" / turn_ledger.LEDGER_NAME, f"unpinned: {resolved}"
for ok, eid in ((True, "$evt"), (True, None), (False, None)):
    res = {"ok": ok, "room_id": "!r:ag2.space", "event_id": eid}
    with mock.patch.object(room_ops._say, "say", return_value=res):
        room_ops._main(["say", "!r:ag2.space", "hello"])
print(json.dumps(turn_ledger.read_entries()))
'''
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(ws),
                   ROOM_OPS=str(ROOM_OPS), SRC=str(REPO / "src"), WS=str(ws))
        out = subprocess.run([sys.executable, "-c", driver], capture_output=True,
                             text=True, env=env)
        if out.returncode != 0:
            check("room_ops driver ran", False, out.stderr[-600:])
            return
        entries = json.loads(out.stdout.strip().splitlines()[-1])
        check("a confirmed say is recorded",
              len(entries) >= 1 and entries[0] == {**entries[0], "kind": "room",
                                                   "target": "!r:ag2.space"},
              repr(entries))
        check("an unconfirmed (ok, no event id) say is recorded too",
              len(entries) == 2, f"expected 2 entries, got {len(entries)}: {entries}")
        check("a failed say records nothing",
              all(e.get("target") == "!r:ag2.space" for e in entries) and len(entries) == 2,
              repr(entries))


def _proxy_room_action(ws: pathlib.Path, ts: float | None = None, name: str = "room-actions.jsonl",
                       **fields) -> None:
    """Append one line the way the desktop MCP proxy does: O_APPEND, one write."""
    entry = {"ts": time.time() if ts is None else ts, "kind": "room-action",
             "room_id": "!r:ag2.space", "action": "room.message.send", "operation_id": None}
    entry.update(fields)
    path = ws / "state" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, (json.dumps(entry) + "\n").encode())
    finally:
        os.close(fd)


def test_an_mcp_room_action_lets_the_turn_end() -> None:
    """The only evidence is the proxy's line — the reported MCP-reply case."""
    for action in ("room.message.send", "dev.pr.review.publish"):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _workspace(tmp)
            _arm(ws)
            _hook(ws)
            _proxy_room_action(ws, action=action)
            decision = _hook(ws)
            check(f"a fresh {action} ends the turn through the real hook", decision == {},
                  repr(decision))


def test_a_reaction_is_not_a_reply() -> None:
    """The pickup 🫡 is a reaction; a turn that only reacted has said nothing."""
    for action in ("room.message.react", "room.message.unreact", None):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _workspace(tmp)
            _arm(ws)
            _hook(ws)
            _proxy_room_action(ws, action=action)
            decision = _hook(ws)
            check(f"a lone {action} still leaves the turn silent", _blocked(decision),
                  repr(decision))


def test_a_room_action_before_the_boundary_is_not_this_turns() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        _arm(ws)
        _proxy_room_action(ws, ts=time.time() - 5)
        _hook(ws)  # boundary lands after that action
        decision = _hook(ws)
        check("a room action older than the boundary does not count", _blocked(decision),
              repr(decision))
        check("... and the gate refuses only once", _hook(ws) == {}, "")


def test_a_room_action_past_the_window_is_reminded() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.stop_gate(ws)                     # boundary
        turn_ledger.begin_turn(ws)
        _proxy_room_action(ws)
        original = turn_ledger.ENDED_ON_A_MESSAGE_S
        try:
            turn_ledger.ENDED_ON_A_MESSAGE_S = 0.0
            assert turn_ledger.delivery_after(turn_ledger.last_stop_ts(ws), ws) is not None, (
                "setup wrong: the room action was not seen at all")
            check("a room action past the window IS reminded",
                  turn_ledger.stop_gate(ws) is not None, "")
            check("... once", turn_ledger.stop_gate(ws) is None, "")
        finally:
            turn_ledger.ENDED_ON_A_MESSAGE_S = original


def test_room_action_reader_edges() -> None:
    """Rotation, foreign kinds, damaged lines, and untagged-counts-for-every-session."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        since = time.time() - 1
        _proxy_room_action(ws, name="room-actions.jsonl.1")
        got = turn_ledger.delivery_after(since, ws)
        check("a line rotated into .1 still counts",
              got is not None and got["kind"] == "room-action", repr(got))
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        since = time.time() - 1
        path = ws / "state" / "room-actions.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text('not json\n{"ts": "soon", "kind": "room-action"}\n')
        _proxy_room_action(ws, kind="room-read")
        check("damaged lines and other kinds are not a message",
              turn_ledger.delivery_after(since, ws) is None, "")
        _proxy_room_action(ws)
        got = turn_ledger.delivery_after(since, ws, session="session-a")
        check("an untagged room action counts for a scoped session",
              got is not None and got["target"] == "!r:ag2.space", repr(got))


def test_a_missing_room_actions_file_is_no_evidence() -> None:
    """Before the proxy's first write, or on a core not yet restarted, neither file exists."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        _arm(ws)
        _hook(ws)
        turn_ledger.record_send("room", "!r:ag2.space", ws)
        check("no room-actions file (nor .1) does not block a turn that spoke",
              not (ws / "state" / "room-actions.jsonl").exists() and _hook(ws) == {}, "")
        decision = _hook(ws)
        check("... nor stop a silent turn from being reminded", _blocked(decision),
              repr(decision))
        check("the reader returns None, not an error",
              turn_ledger._room_action_after(0.0, ws) is None, "")


def test_a_hand_run_does_not_move_the_boundary() -> None:
    """A diagnostic run of the hook, 2.5s before the real Stop, stole the turn's evidence."""
    for label, stdin_text in (("no stdin", ""), ("not a Stop payload", '{"hook_event_name": "SubagentStop"}'),
                              ("garbage", "not json")):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _workspace(tmp)
            _arm(ws)
            _hook(ws)
            turn_ledger.record_send("room", "!r:ag2.space", ws)
            before = turn_ledger.last_stop_ts(ws)
            hand = _run_hook_script(REPO / "src" / "check-pending-tasks.sh", ws, None, stdin_text)
            check(f"{label}: a hand run reports the real decision",
                  json.loads(hand.stdout or "{}") == {}, hand.stdout + hand.stderr)
            check(f"{label}: ... and leaves the boundary where it was",
                  turn_ledger.last_stop_ts(ws) == before, "")
            decision = _hook(ws)
            check(f"{label}: the real Stop that follows still sees the turn's reply",
                  decision == {}, repr(decision))


def test_a_dry_run_spends_no_reminder() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.stop_gate(ws)
        turn_ledger.begin_turn(ws)
        check("a dry run of a silent turn gives the reason",
              turn_ledger.stop_gate(ws, commit=False) is not None, "")
        check("... without spending the one reminder", not turn_ledger.reminder_spent(ws), "")
        rc = turn_ledger.main(["--workspace", str(ws), "stop-gate"])
        check("the CLI without --commit refuses the same way", rc == 1, repr(rc))
        check("... and still spends nothing", not turn_ledger.reminder_spent(ws), "")
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.stop_gate(ws, commit=False)
        check("a dry run on a fresh install sets no boundary",
              turn_ledger.last_stop_ts(ws) is None, "")


def test_an_unrecognised_stop_never_blocks() -> None:
    """A real Stop whose payload is lost or unrecognised must fail open, not refuse forever."""
    for label, stdin_text in (("no payload", ""), ("unrecognised payload", '{"event": "stop"}')):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _workspace(tmp)
            _arm(ws)
            _hook(ws)
            runs = [_run_hook_script(REPO / "src" / "check-pending-tasks.sh", ws, None, stdin_text)
                    for _ in range(3)]
            check(f"{label}: three silent stops in a row never block",
                  all(json.loads(r.stdout or "{}") == {} for r in runs),
                  repr([r.stdout for r in runs]))
            check(f"{label}: ... but the decision is still reported on stderr",
                  "no-send" in runs[0].stderr, runs[0].stderr)


def _hook_with_open_stdin(ws: pathlib.Path, written: str) -> dict:
    """Run the real hook with a writer that sends `written` and never closes stdin."""
    env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(ws))
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    proc = subprocess.Popen(["/bin/bash", str(REPO / "src" / "check-pending-tasks.sh")],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, env=env)
    try:
        proc.stdin.write(written)
        proc.stdin.flush()
        proc.wait(timeout=30)
        return json.loads(proc.stdout.read() or "{}")
    finally:
        proc.stdin.close()
        proc.stdout.close()


def test_a_payload_read_that_times_out_still_gates() -> None:
    """A slow or open-ended writer is a real Stop, not a hand run: it must gate and record."""
    for label, written in (("nothing arrives", ""), ("payload sent, pipe held open", STOP_PAYLOAD)):
        with tempfile.TemporaryDirectory() as tmp:
            ws = _workspace(tmp)
            _arm(ws)
            _hook(ws)
            decision = _hook_with_open_stdin(ws, written)
            check(f"{label}: a silent turn is still refused", _blocked(decision), repr(decision))
            check(f"{label}: ... and the refusal spent the reminder",
                  turn_ledger.reminder_spent(ws), "")
            before = turn_ledger.last_stop_ts(ws)
            again = _hook_with_open_stdin(ws, written)
            check(f"{label}: the retry ends the turn and records the stop",
                  again == {} and turn_ledger.last_stop_ts(ws) != before, repr(again))


def test_a_no_send_counts_for_this_turn_only() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.record_no_send("before any stop", ws, "s1")
        check("no boundary yet: no turn to speak of", not turn_ledger.no_send_this_turn(ws, "s1"))
        turn_ledger.mark_stop(ws, "s1")
        check("an older no-send belongs to an earlier turn", not turn_ledger.no_send_this_turn(ws, "s1"))
        time.sleep(0.01)
        turn_ledger.record_no_send("nothing to say", ws, "s1")
        check("a no-send after the boundary is this turn's", turn_ledger.no_send_this_turn(ws, "s1"))
        check("...and the CLI says so by exit code",
              turn_ledger.main(["--workspace", str(ws), "--session", "s1", "no-send-this-turn"]) == 0)
        turn_ledger.mark_stop(ws, "s2")
        check("another session's no-send is not this one's", not turn_ledger.no_send_this_turn(ws, "s2"))
        check("...exit 1", turn_ledger.main(["--workspace", str(ws), "--session", "s2", "no-send-this-turn"]) == 1)


def main() -> int:
    for fn in (
        test_module_records_both_kinds,
        test_a_no_send_counts_for_this_turn_only,
        test_the_file_is_bounded_and_keeps_the_newest,
        test_concurrent_writers_do_not_lose_or_interleave_a_line,
        test_an_archived_result_is_dated_not_dismissed,
        test_an_absent_ledger_is_nothing_sent_not_unjudgeable,
        test_hook_blocks_a_silent_turn,
        test_a_recorded_send_lets_the_turn_end,
        test_a_recorded_no_send_lets_the_turn_end,
        test_the_result_file_surface,
        test_the_boundary_advances,
        test_an_unanswered_task_still_blocks_with_the_task_reason,
        test_a_gate_that_cannot_run_fails_open,
        test_room_ops_records_only_a_successful_say,
        test_an_absent_ledger_still_blocks_after_the_first_stop,
        test_the_command_line_surface,
        test_one_reminder_per_turn_not_a_standing_refusal,
        test_ended_on_a_message_versus_sent_then_went_quiet,
        test_a_delivered_result_archived_flat_is_still_a_message,
        test_an_aged_no_send_still_ends_the_turn,
        test_a_concurrent_trim_does_not_swallow_an_append,
        test_the_reader_uses_the_writers_archive_calendar,
        test_turn_start_is_reachable_from_the_command_line,
        test_record_say_contract_in_process,
        test_a_result_older_than_the_boundary_is_not_this_turns,
        test_bookkeeping_never_raises_into_the_send_path,
        test_two_sessions_do_not_reset_or_satisfy_each_others_gate,
        test_session_scoping_helpers_direct,
        test_session_tag_lands_in_a_recorded_entry,
        test_cli_session_flag_scopes_turn_start,
        test_module_reinserts_src_onto_a_bare_sys_path,
        test_writer_lock_survives_flock_failure,
        test_trim_survives_an_unwritable_state_dir,
        test_result_after_skips_an_entry_whose_stat_races_away,
        test_an_mcp_room_action_lets_the_turn_end,
        test_a_reaction_is_not_a_reply,
        test_a_room_action_before_the_boundary_is_not_this_turns,
        test_a_room_action_past_the_window_is_reminded,
        test_room_action_reader_edges,
        test_a_missing_room_actions_file_is_no_evidence,
        test_a_hand_run_does_not_move_the_boundary,
        test_a_dry_run_spends_no_reminder,
        test_an_unrecognised_stop_never_blocks,
        test_a_payload_read_that_times_out_still_gates,
        test_a_message_that_may_have_arrived_gets_a_reminder_of_its_own,
        test_what_settles_a_message_that_may_have_arrived,
        test_an_unclear_message_is_nobody_elses,
        test_a_change_is_no_message,
        test_arrived_names_something_open,
        test_the_words_for_each_command,
        test_a_waiting_task_names_the_message_that_may_have_answered_it,
        test_a_worker_whose_turns_are_never_marked_sees_this_turns_only,
        test_every_sending_command_writes_the_ledger_and_a_program_does_not,
        test_the_programs_that_post_say_so,
    ):
        print(f"{fn.__name__}:")
        fn()
    if FAILURES:
        print(f"turn-ledger-stop-gate: FAIL ({len(FAILURES)}): {', '.join(FAILURES)}")
        return 1
    print("turn-ledger-stop-gate: PASS")
    return 0


def test_an_absent_ledger_still_blocks_after_the_first_stop():
    """A turn that never sends anything never creates the ledger — so treating an
    absent ledger as unjudgeable made the gate inert for exactly the case it
    exists to catch. Only a missing boundary (the first stop on a fresh install)
    is genuinely unjudgeable.

    Verified against the live deployment before the fix: with no ledger the gate
    passed on every consecutive turn.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = pathlib.Path(tmp)
        (ws / "state").mkdir()
        assert turn_ledger.stop_gate(ws) is None, "the first stop has no boundary to measure from"

        # Production resets each turn via the UserPromptSubmit hook, so a test
        # spanning turns must too, or it measures one turn refused twice.
        turn_ledger.begin_turn(ws)
        assert turn_ledger.stop_gate(ws) is not None, (
            "a silent turn is reminded even though no ledger exists"
        )

        turn_ledger.begin_turn(ws)
        turn_ledger.record_send("room", "!r:example.org", workspace=ws)
        assert turn_ledger.stop_gate(ws) is None, "a recorded send lets the turn end"

        turn_ledger.begin_turn(ws)
        assert turn_ledger.stop_gate(ws) is not None, "the next silent turn is reminded again"


def test_the_command_line_surface() -> None:
    """The hook shells out to this, so its argv handling is production code.

    Covers each verb, `--workspace` stripping, and the usage path — a wrong exit
    code here is indistinguishable from a verdict, and the hook only treats
    `rc == 1` with a reason as a refusal.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        buf = io.StringIO()

        with contextlib.redirect_stdout(buf):
            first = turn_ledger.main(["--workspace", str(ws), "stop-gate", "--commit"])
        check("first stop allows (rc 0)", first == 0, repr(first))

        with contextlib.redirect_stdout(buf):
            second = turn_ledger.main(["--workspace", str(ws), "stop-gate", "--commit"])
        check("a silent second stop refuses (rc 1)", second == 1, repr(second))
        check("the refusal prints a reason", "no-send" in buf.getvalue(), repr(buf.getvalue()[:80]))

        rc = turn_ledger.main(["--workspace", str(ws), "send", "room", "!r:example.org"])
        check("send records and exits 0", rc == 0, repr(rc))
        check("send reached the ledger",
              any(e["target"] == "!r:example.org" for e in turn_ledger.read_entries(ws)),
              repr(turn_ledger.read_entries(ws)[-1:]))

        with contextlib.redirect_stdout(buf):
            check("a recorded send lets the turn end",
                  turn_ledger.main(["--workspace", str(ws), "stop-gate", "--commit"]) == 0, "")

        rc = turn_ledger.main(["--workspace", str(ws), "no-send", "nothing", "to", "say"])
        check("no-send records and exits 0", rc == 0, repr(rc))
        check("no-send keeps its whole reason",
              any(e.get("reason") == "nothing to say" for e in turn_ledger.read_entries(ws)),
              repr(turn_ledger.read_entries(ws)[-1:]))

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            unknown = turn_ledger.main(["--workspace", str(ws), "wat"])
        check("an unknown verb is rc 2, never a verdict", unknown == 2, repr(unknown))
        check("usage goes to stderr", "usage:" in err.getvalue(), repr(err.getvalue()[:60]))


def test_a_result_older_than_the_boundary_is_not_this_turns() -> None:
    """The filters inside the result scan: too old, and present but not ready."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        (ws / "results").mkdir(parents=True, exist_ok=True)
        boundary = time.time() - 5

        stale = ws / "results" / "task-old.txt"
        stale.write_text("an older answer\n")
        os.utime(stale, (boundary - 60, boundary - 60))
        check("a result older than the boundary is skipped",
              turn_ledger.delivery_after(boundary, ws) is None,
              repr(turn_ledger.delivery_after(boundary, ws)))

        (ws / "results" / "task-empty.txt").write_text("   \n")
        check("a fresh but unready result is not a message",
              turn_ledger.delivery_after(boundary, ws) is None,
              repr(turn_ledger.delivery_after(boundary, ws)))


def test_bookkeeping_never_raises_into_the_send_path() -> None:
    """Recording happens after a message has already gone out, so a failure here
    must never propagate — the caller has nothing left to undo.

    Exercises the failure branches directly: an unwritable state directory, and
    a ledger holding a malformed line beside a good one.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.record_send("room", "!good:example.org", workspace=ws)

        # A corrupt line must be skipped, not crash the reader or hide the rest.
        with open(turn_ledger.ledger_path(ws), "a", encoding="utf-8") as fh:
            fh.write("\n")               # a blank line is skipped, not parsed
            fh.write("not json at all\n")
            fh.write(json.dumps({"no_ts": True}) + "\n")
        entries = turn_ledger.read_entries(ws)
        check("a malformed line is skipped, the good one survives",
              any(e.get("target") == "!good:example.org" for e in entries),
              repr(entries))

        # A state dir that was never writable: the lock file cannot even be
        # created, which is a different failure from an existing-but-locked one.
        with tempfile.TemporaryDirectory() as tmp2:
            fresh = _workspace(tmp2)
            (fresh / "state").mkdir(parents=True, exist_ok=True)
            os.chmod(fresh / "state", 0o500)
            try:
                turn_ledger.record_send("room", "!never:example.org", workspace=fresh)
                check("a state dir that was never writable does not raise", True, "")
            finally:
                os.chmod(fresh / "state", 0o700)

        state = ws / "state"
        mode = state.stat().st_mode
        os.chmod(state, 0o500)
        try:
            turn_ledger.record_send("room", "!blocked:example.org", workspace=ws)
            turn_ledger.record_no_send("also blocked", workspace=ws)
            check("an unwritable state dir does not raise", True, "")
            check("the gate still answers rather than exploding",
                  turn_ledger.stop_gate(ws) in (None,) or isinstance(turn_ledger.stop_gate(ws), str), "")
        finally:
            os.chmod(state, mode)


def test_record_say_contract_in_process() -> None:
    """`_record`'s own contract, called directly.

    The sibling test drives the real dispatch in a SUBPROCESS, which is the right
    shape for the wiring but invisible to coverage run in this process — the added
    lines read as untested. This exercises the same three cases in-process, so the
    contract is measured where it is asserted.
    """
    room_ops_dir = str(REPO / "skills" / "agent-room-ops")
    if room_ops_dir not in sys.path:
        sys.path.insert(0, room_ops_dir)
    import room_ops  # noqa: PLC0415 — imported here so the path insert above applies

    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        # Both are required: the resolver honours the pin only in test mode.
        os.environ["SUTANDO_TEST_MODE"] = "1"
        os.environ["SUTANDO_WORKSPACE"] = str(ws)
        assert turn_ledger.ledger_path().resolve() == (
            ws / "state" / turn_ledger.LEDGER_NAME).resolve(), "unpinned — would write live"
        try:
            room_ops._record("say", {"ok": True, "room_id": "!confirmed:ag2.space",
                                  "event_id": "$evt"})
            room_ops._record("say", {"ok": True, "room_id": "!unconfirmed:ag2.space",
                                  "event_id": None})
            room_ops._record("say", {"ok": False, "room_id": "!unknown:ag2.space", "state": "unknown"})
            for state in ("refused", "not_sent"):
                room_ops._record("say", {"ok": False, "room_id": "!refused:ag2.space", "state": state})
            room_ops._record("say", None)
            room_ops._record("say", "not a dict")
        finally:
            os.environ.pop("SUTANDO_WORKSPACE", None)
            os.environ.pop("SUTANDO_TEST_MODE", None)

        # The dispatch call site, in-process: `_main` is what actually wires the
        # recording to a send, and the sibling test reaches it only in a subprocess.
        os.environ["SUTANDO_TEST_MODE"] = "1"
        os.environ["SUTANDO_WORKSPACE"] = str(ws)
        try:
            with mock.patch.object(room_ops._say, "say",
                                   return_value={"ok": True, "room_id": "!dispatch:ag2.space",
                                                 "event_id": "$e"}):
                room_ops._main(["say", "!dispatch:ag2.space", "hello"])

            # The docstring promises this never raises into the send path. A message
            # has already gone out by then, so there is nothing left to undo.
            with mock.patch.object(turn_ledger, "record_send",
                                   side_effect=RuntimeError("ledger exploded")), \
                 mock.patch.dict(sys.modules, {"turn_ledger": turn_ledger}):
                room_ops._record("say", {"ok": True, "room_id": "!boom:ag2.space",
                                      "event_id": "$e"})
            check("a raising ledger does not break the send path", True, "")
        finally:
            os.environ.pop("SUTANDO_WORKSPACE", None)
            os.environ.pop("SUTANDO_TEST_MODE", None)

        targets = [e.get("target") for e in turn_ledger.read_entries(ws)]
        check("the dispatch path records", "!dispatch:ag2.space" in targets, repr(targets))
        check("a confirmed say is recorded", "!confirmed:ag2.space" in targets, repr(targets))
        check("one that may have arrived is recorded: told to reply, the turn would post it twice",
              "!unknown:ag2.space" in targets, repr(targets))
        check("a say without an event id is recorded too",
              "!unconfirmed:ag2.space" in targets, repr(targets))
        check("a refused say records nothing", "!refused:ag2.space" not in targets, repr(targets))
        check("a non-dict result is ignored rather than raising", True, "")


ROOM_A, ROOM_B = "!a:ag2.space", "!b:ag2.space"


def _unsure(ws, session="S1", target=ROOM_A, command="say", again="--key say:1", age=0.0) -> None:
    with mock.patch.object(turn_ledger.time, "time", return_value=time.time() - age):
        turn_ledger.record_send("room", target, ws, session, command=command, unknown=True, again=again)


@contextlib.contextmanager
def _turn(*sessions, ago=600.0):
    """A workspace in which each of `sessions` began its turn `ago` seconds ago."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        with mock.patch.object(turn_ledger.time, "time", return_value=time.time() - ago):
            for s in sessions:
                turn_ledger.mark_stop(ws, s)
        yield ws


def test_a_message_that_may_have_arrived_gets_a_reminder_of_its_own() -> None:
    for age in (0.0, 300.0):
        with _turn("S1") as ws:
            _unsure(ws, age=age)
            why = turn_ledger.stop_gate(ws, "S1") or ""
            check(f"{age:.0f} s old: it is named, with its key", "may have arrived" in why and "`--key say:1`" in why, why)
            check(f"{age:.0f} s old: and nothing says reply", "Reply" not in why and "without a message" not in why, why)
            check(f"{age:.0f} s old: it says how to end the matter", "turn_ledger.py arrived '" + ROOM_A in why, why)
            check(f"{age:.0f} s old: one reminder, then the turn ends", turn_ledger.stop_gate(ws, "S1") is None)


def test_what_settles_a_message_that_may_have_arrived() -> None:
    def result(ws):
        (ws / "results" / "task-1.txt").write_text("done")
    settles = {
        "the same session's send into the same room": (True, lambda ws: turn_ledger.record_send("room", ROOM_A, ws, "S1")),
        "`arrived` with the room": (True, lambda ws: turn_ledger.main(["--workspace", str(ws), "--session", "S1", "arrived", ROOM_A])),
        "a change it made in the room": (False, lambda ws: turn_ledger.record_send(
            turn_ledger.CHANGE, ROOM_A, ws, "S1", command="room.commons.pages.update", again="--operation-id ro-5")),
        "its later no-send": (True, lambda ws: turn_ledger.record_no_send("it arrived", ws, "S1")),
        "its send into another room": (False, lambda ws: turn_ledger.record_send("room", ROOM_B, ws, "S1")),
        "another session's send into the room": (False, lambda ws: turn_ledger.record_send("room", ROOM_A, ws, "S2")),
        "a send without a session": (False, lambda ws: turn_ledger.record_send("room", ROOM_A, ws)),
        "a result file": (False, result),
        "the connector's Action": (False, _proxy_room_action),
    }
    for name, (settled, act) in settles.items():
        with _turn("S1") as ws:
            _unsure(ws, age=1.0)
            act(ws)
            why = turn_ledger.stop_gate(ws, "S1")
            check(f"{name}: {'settles it' if settled else 'does not'}", (why is None) == settled, repr(why))
    with _turn("S1") as ws:
        with mock.patch.object(turn_ledger.time, "time", return_value=time.time() - 5):
            turn_ledger.record_no_send("nothing to say", ws, "S1")
        _unsure(ws)
        check("a no-send from before it does not", "may have arrived" in (turn_ledger.stop_gate(ws, "S1") or ""))
    with _turn("S1") as ws:
        _unsure(ws, age=2.0)
        _unsure(ws, target=ROOM_B, again="--key say:2", age=1.0)
        _unsure(ws, again="--key say:3")
        why = turn_ledger.stop_gate(ws, "S1") or ""
        check("two rooms: the newest of each is named", "say:3" in why and "say:2" in why and "say:1" not in why, why)
    for settle, left in (("no-send", ["say:1", "say:2"]), ("arrived", ["say:2"])):
        with _turn("S1") as ws:
            _unsure(ws, age=2.0)
            _unsure(ws, target=ROOM_B, again="--key say:2", age=1.0)
            turn_ledger.main(["--workspace", str(ws), "--session", "S1", *([settle, ROOM_A] if settle == "arrived" else [settle, "it arrived"])])
            why = turn_ledger.stop_gate(ws, "S1") or ""
            check(f"two rooms, `{settle}`: what it didn't name is still named", [k for k in ("say:1", "say:2") if k in why] == left, why)


def test_a_change_is_no_message() -> None:
    def change(ws, unknown=True, op="ro-5", age=0.0):
        with mock.patch.object(turn_ledger.time, "time", return_value=time.time() - age):
            turn_ledger.record_send(turn_ledger.CHANGE, ROOM_A, ws, "S1", command="room.commons.pages.update", unknown=unknown,
                                    again=f"--operation-id {op}")
    with _turn("S1") as ws:
        change(ws, unknown=False)
        check("one that ran is not the turn's message", "Reply" in (turn_ledger.stop_gate(ws, "S1") or ""))
    with _turn("S1") as ws:
        change(ws, age=1.0)
        turn_ledger.record_send("room", ROOM_A, ws, "S1", command="say")
        why = turn_ledger.stop_gate(ws, "S1") or ""
        check("an unclear one is named in words of its own", "Your change of" in why and "`room.commons.pages.update`" in why, why)
        check("a message into the room does not settle it", "ro-5" in why and "Your message" not in why, why)
        check("and with a message sent, nothing says reply", "Reply" not in why, why)
    with _turn("S1") as ws:
        change(ws)
        why = turn_ledger.stop_gate(ws, "S1") or ""
        check("without a message, the one reminder says both", "Your change of" in why and "Reply" in why, why)
        check("and says once that it is the only one", why.count("only reminder") == 1, why)
        check("then the turn ends", turn_ledger.stop_gate(ws, "S1") is None)
    with _turn("S1") as ws:
        change(ws, age=1.0)
        _unsure(ws, age=0.5)
        turn_ledger.record_no_send("nothing to say", ws, "S1")
        why = turn_ledger.stop_gate(ws, "S1") or ""
        check("a no-send settles the message, not the change", "Your change of" in why and "Your message" not in why, why)
        check("and with a no-send nothing says reply", "Reply" not in why, why)
        ends = [turn_ledger.stop_gate(ws, "S1") for _ in range(3)]
        check("after that one reminder the turn ends, and stays ended", ends == [None] * 3, repr(ends))
    for name, act, settled in (("the same operation again", lambda ws: change(ws, unknown=False), True),
                               ("another operation", lambda ws: change(ws, unknown=False, op="ro-6"), False),
                               ("`arrived` with its id", lambda ws: turn_ledger.main(["--workspace", str(ws), "--session", "S1", "arrived", "ro-5"]), True),
                               ("`arrived` with the room", lambda ws: turn_ledger.record_arrived(ROOM_A, ws, "S1"), False)):
        with _turn("S1") as ws:
            change(ws, age=1.0)
            act(ws)
            check(f"{name}: {'settles it' if settled else 'does not'}", (turn_ledger.open_unknowns(ws, "S1") == []) == settled)


def test_arrived_names_something_open() -> None:
    with _turn("S1") as ws, contextlib.redirect_stderr(io.StringIO()) as err:
        rc = turn_ledger.main(["--workspace", str(ws), "--session", "S1", "arrived", ROOM_A])
        check("nothing open there: it says so and records nothing", rc == 1 and "nothing open" in err.getvalue()
              and turn_ledger.read_entries(ws) == [])


def test_an_unclear_message_is_nobody_elses() -> None:
    for writer in ("S1", None):
        with _turn("S1", "S2") as ws:
            _unsure(ws, session=writer)
            why = turn_ledger.stop_gate(ws, "S2") or ""
            check(f"written by {writer}: another session hears nothing of it", "may have arrived" not in why, why)
            check(f"written by {writer}: nor does it count as that session's message", "Reply" in why, why)
    with _turn(None) as ws:
        _unsure(ws, session=None)
        check("without any session it is the caller's own", "may have arrived" in (turn_ledger.stop_gate(ws) or ""))


def test_the_words_for_each_command() -> None:
    entry = {"ts": time.time(), "target": ROOM_A}
    for command, again, says, never in (
            ("say", "--key say:1", ["`--key say:1`", "read '" + ROOM_A], "--operation-id"),
            ("send", "--operation-id ro-1", ["`--operation-id ro-1`"], "--key"),
            ("send", "", ["only if it is not, send it again"], "same command again"),
            ("action execute", "--operation-id ro-2", ["`--operation-id ro-2`", "read '" + ROOM_A], "--key")):
        words = turn_ledger.unknown_words({**entry, "command": command, "again": again})
        check(f"{command} {again or 'without a key'}", all(s in words for s in says) and never not in words, words)


def test_a_waiting_task_names_the_message_that_may_have_answered_it() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.mark_stop(ws)
        (ws / "tasks" / "task-1.txt").write_text("id: task-1\ntask: hi\n")
        plain = _hook(ws)
        turn_ledger.record_send("room", ROOM_A, ws, command="say", unknown=True, again="--key say:1")
        why = _hook(ws).get("reason", "")
        check("without one the task text is as before", "may have arrived" not in plain.get("reason", ""), repr(plain))
        check("the task is still named", "task-1.txt" in why, why)
        check("and what to do about the message", "may have arrived" in why and "`[REPLIED]`" in why and "--key say:1" in why, why)
        (ws / "results" / "task-1.txt").write_text("[REPLIED]")
        _cli(ws, "arrived", ROOM_A)
        (ws / "tasks" / "task-2.txt").write_text("id: task-2\ntask: more\n")
        why = _hook(ws).get("reason", "")
        check("done as told, the next task doesn't bring it up again", "task-2.txt" in why and "may have arrived" not in why, why)
        (ws / "results" / "task-2.txt").write_text("done")
        check("nor does the end of the turn", _hook(ws) == {}, repr(_hook(ws)))


def test_a_worker_whose_turns_are_never_marked_sees_this_turns_only() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        _unsure(ws, age=600.0)
        turn_ledger.begin_turn(ws, "S1")
        check("one from an earlier turn is not named again", turn_ledger.open_unknowns(ws, "S1") == [])
        _unsure(ws, again="--key say:9")
        check("this turn's is", [e["again"] for e in turn_ledger.open_unknowns(ws, "S1")] == ["--key say:9"])
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        _unsure(ws, age=7200.0)
        check("with no record of the turn, one of hours ago is not named", turn_ledger.open_unknowns(ws, "S1") == [])
        _unsure(ws, target=ROOM_B, age=600.0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = turn_ledger.main(["--workspace", str(ws), "--session", "S1", "unknown-for-task"])
        check("one of the last hour is, for the waiting task", rc == 0 and ROOM_B in out.getvalue() and "[REPLIED]" in out.getvalue()
              and ROOM_A not in out.getvalue(), out.getvalue())


def test_every_sending_command_writes_the_ledger_and_a_program_does_not() -> None:
    room_ops_dir = str(REPO / "skills" / "agent-room-ops")
    if room_ops_dir not in sys.path:
        sys.path.insert(0, room_ops_dir)
    import room_ops  # noqa: PLC0415
    done, unknown = {"ok": True, "state": "done"}, {"ok": False, "state": "unknown"}
    ask, page = "room.question.ask", "room.commons.pages.update"
    act = {"verb": "execute", "operation_id": "ro-1"}

    def execute(action, args="{}"):
        return ["action", "execute", ROOM_A, action, "--no-task", "--args", args]
    cases = (
        (["say", ROOM_A, "hi"], room_ops._say, "say", {**done}, ("say", None, None)),
        (["mention", "@p:x", "hi", ROOM_A], room_ops._mention, "mention", {**done}, ("mention", None, None)),
        (["mention", "@p:x", "hi", ROOM_A], room_ops._mention, "mention", {**unknown, "again": "same key: mention:1"},
         ("mention", "unknown", "--key mention:1")),
        (["send", ROOM_A, "/x.png"], room_ops._media, "send_media", {**unknown, "again": "same key: --operation-id ro-2"},
         ("send", "unknown", "--operation-id ro-2")),
        (["send", ROOM_A, "/x.png"], room_ops._media, "send_media", {**unknown, "again": "look first: `read` the room"},
         ("send", "unknown", "")),
        (execute(ask), room_ops._action, "run", {**done, **act}, ("action execute", None, "--operation-id ro-1")),
        (execute(ask), room_ops._action, "run", {**unknown, **act}, ("action execute", "unknown", "--operation-id ro-1")),
        (execute("room.media.upload", '{"post": true}'), room_ops._action, "run", {**done, **act},
         ("action execute", None, "--operation-id ro-1")),
        (execute("room.media.upload"), room_ops._action, "run", {**done, **act},
         ("room.media.upload", None, "--operation-id ro-1", "change")),
        (execute(page), room_ops._action, "run", {**unknown, **act}, (page, "unknown", "--operation-id ro-1", "change")),
        (execute("room.message.redact"), room_ops._action, "run", {**done, **act},
         ("room.message.redact", None, "--operation-id ro-1", "change")),
        (execute("room.message.send"), room_ops._action, "run", {**done, **act}, None),
        (["action", "read", ROOM_A, "room.commons.pages.read"], room_ops._action, "run", {**done, "verb": "read"}, None),
        (execute(ask), room_ops._action, "run", {**act, "ok": False, "state": "held"}, None),
        (["mention", "@p:x", "hi", ROOM_A], room_ops._mention, "mention", {"ok": False, "state": "refused"}, None),
    )
    for argv, module, name, answer, want in cases:
        for program in (False, True):
            with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
                ws = _workspace(tmp)
                env = {"SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(ws), **({"ROOM_OPS_NO_LEDGER": "1"} if program else {})}
                def sent(*args, answer=answer, **_kw):
                    if name == "run":       # the command's own rule about which Actions it sends at all
                        try:
                            room_ops._action.permitted(args[0], args[2])
                        except room_ops._action.Refused as e:
                            return {"ok": False, "state": "not_sent", "verb": args[0], "room_id": ROOM_A, "reason": str(e)}
                    return {"room_id": ROOM_A, **answer}
                with mock.patch.dict(os.environ, env), mock.patch.object(module, name, sent):
                    room_ops._main(argv)
                got = [(e.get("command"), e.get("state"), e.get("again"), *(["change"] if e["kind"] == turn_ledger.CHANGE else []))
                       for e in turn_ledger.read_entries(ws)]
            check(f"{' '.join(argv[:2] + argv[3:4] * (argv[0] == 'action'))} {answer['state']}{' by a program' if program else ''}",
                  got == ([want] if want and not program else []), repr(got))


def test_the_programs_that_post_say_so() -> None:
    for name in ("skills/commitments/scripts/commitments_triggers.py", "skills/collaboration-intelligence/scripts/notify_reviewers.py",
                 "skills/collaboration-intelligence/scripts/pr_opener.py", "skills/owner-agent-consult/scripts/consult.py",
                 "skills/worker-pool/scripts/pool_handoff.py", "skills/image-generation/scripts/room_agent.py"):
        check(name, '"ROOM_OPS_NO_LEDGER": "1"' in (REPO / name).read_text())


def test_one_reminder_per_turn_not_a_standing_refusal() -> None:
    """The owner's design: nudge once, then let the turn end.

    A gate that refuses repeatedly turns any mistake into a loop of duplicate
    replies — the failure the reviewer reproduced. Nudging once bounds the cost of
    being wrong to a single wasted prompt.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.stop_gate(ws)                      # establish the boundary

        turn_ledger.begin_turn(ws)
        check("a silent turn is reminded once", turn_ledger.stop_gate(ws) is not None, "")
        check("the same turn is NOT refused twice", turn_ledger.stop_gate(ws) is None,
              "a second refusal is how a wrong gate becomes a loop")

        turn_ledger.begin_turn(ws)
        check("the next turn is reminded again", turn_ledger.stop_gate(ws) is not None,
              "the reset must re-arm it")


def test_ended_on_a_message_versus_sent_then_went_quiet() -> None:
    """The distinction the owner corrected me on twice.

    Each case gets its own workspace. A successful `stop_gate` advances the
    boundary past the send, so reusing one would leave the second case with
    nothing after the boundary — it would then be reminded for "nothing sent"
    and pass without ever exercising the elapsed-time rule.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.stop_gate(ws)                     # boundary
        turn_ledger.begin_turn(ws)
        turn_ledger.record_send("room", "!r:example.org", workspace=ws)
        check("a message just sent ends the turn cleanly",
              turn_ledger.stop_gate(ws) is None, "")

    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.stop_gate(ws)                     # boundary
        turn_ledger.begin_turn(ws)
        turn_ledger.record_send("room", "!r:example.org", workspace=ws)
        original = turn_ledger.ENDED_ON_A_MESSAGE_S
        try:
            turn_ledger.ENDED_ON_A_MESSAGE_S = 0.0    # the send is now "long ago"
            # Still after the boundary, so this measures the elapsed rule.
            assert turn_ledger.delivery_after(turn_ledger.last_stop_ts(ws), ws) is not None, (
                "setup wrong: nothing after the boundary, so the rule is untested"
            )
            check("a turn that sent early then went quiet IS reminded",
                  turn_ledger.stop_gate(ws) is not None,
                  "this is the case the previous design could not see")
        finally:
            turn_ledger.ENDED_ON_A_MESSAGE_S = original


def test_a_delivered_result_archived_flat_is_still_a_message() -> None:
    """The bridge archives a delivered reply within seconds, renaming it.

    The archive holds month partitions and a flat top level, and a fresh
    delivery lands flat. Scanning only the partitions made a real reply
    invisible, so the guard nagged the turns that had answered.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.stop_gate(ws)
        turn_ledger.begin_turn(ws)
        since = turn_ledger.last_stop_ts(ws)
        archive = pathlib.Path(ws) / "results" / "archive"
        archive.mkdir(parents=True, exist_ok=True)
        # The delivered name carries the -<epoch> suffix the bridge appends.
        delivered = archive / "task-abc123-1788843624.txt"
        delivered.write_text("a real reply body\n", encoding="utf-8")
        check("setup: it is newer than the boundary",
              delivered.stat().st_mtime > since, "otherwise the scan is untested")
        found = turn_ledger._result_after(since, ws)
        check("a flat-archived delivery is found",
              found is not None and "task-abc123" in found["target"], repr(found))


def test_an_aged_no_send_still_ends_the_turn() -> None:
    """A no-send is a decision about the turn, not a message that can go stale.

    Recording one and then working past the elapsed-message window used to be
    reminded anyway, which nags the turn that made the decision it asked for.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        # Both timestamps placed explicitly: the boundary must PREDATE the no-send,
        # or it falls outside the turn and is correctly ignored for another reason.
        now = time.time()
        turn_ledger.write_status(turn_ledger.STOP_NAME, {"ts": now - 600}, ws)
        turn_ledger.begin_turn(ws)
        turn_ledger.record_no_send("checked, nothing to report", workspace=ws)
        led = pathlib.Path(ws) / "state" / turn_ledger.LEDGER_NAME
        rows = [json.loads(l) for l in led.read_text().splitlines() if l.strip()]
        rows[-1]["ts"] = now - 300                    # inside the turn, past the window
        led.write_text("".join(json.dumps(r) + "\n" for r in rows))
        check("setup: the no-send is inside the turn but older than the window",
              turn_ledger.last_stop_ts(ws) < rows[-1]["ts"] < now - turn_ledger.ENDED_ON_A_MESSAGE_S,
              f"boundary={turn_ledger.last_stop_ts(ws)} no-send={rows[-1]['ts']}")
        check("an aged no-send still ends the turn",
              turn_ledger.stop_gate(ws) is None, "it was reminded despite an explicit no-send")


def test_a_concurrent_trim_does_not_swallow_an_append() -> None:
    """The lock's actual protection: `_trim` reads a tail then replaces the file,
    so an append landing in that window is discarded when the two are not serialised.

    The window has to be WIDE and the eviction MILD. A small cap trims fast and
    evicts almost everything, which both narrows the race and destroys the evidence
    — a lost append then looks identical to a legitimately evicted one.
    """
    cap, keep, workers, per_worker = 2_000_000, 1_999_000, 8, 60
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        path = turn_ledger.ledger_path(ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        filler = json.dumps({"kind": "room", "target": "old", "ts": 1.0}) + "\n"
        path.write_text(filler * (cap // len(filler)), encoding="utf-8")
        code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
                "import turn_ledger\n"
                f"turn_ledger.MAX_BYTES={cap}\nturn_ledger.TRIM_TO_BYTES={keep}\n"
                "for i in range(%d): turn_ledger.record_send('room', sys.argv[3] + '-%%03d' %% i, sys.argv[2])\n"
                % per_worker)
        procs = [subprocess.Popen([sys.executable, "-c", code, str(REPO / "src"), str(ws), f"c{p}"])
                 for p in range(workers)]
        for proc in procs:
            proc.wait()
        entries = turn_ledger.read_entries(ws)
        raw = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        check("every surviving line is whole", len(entries) == len(raw),
              f"{len(entries)} parsed of {len(raw)} raw")
        check("compaction actually fired", len(raw) < (cap // len(filler)) + workers * per_worker,
              "nothing was evicted, so no trim ran and the race was never exercised")
        new = [e for e in entries if str(e.get("target", "")).startswith("c")]
        holes = []
        for worker in range(workers):
            got = sorted(int(e["target"][3:]) for e in new if e["target"].startswith(f"c{worker}-"))
            if got:
                missing = [i for i in range(got[0], got[-1]) if i not in set(got)]
                if missing:
                    holes.append(f"c{worker}: {len(missing)} lost e.g. {missing[:3]}")
        check("no append was swallowed by a concurrent trim", not holes,
              f"{len(new)} of {workers * per_worker} survived; " + "; ".join(holes[:3]))


def test_the_reader_uses_the_writers_archive_calendar() -> None:
    """The writer partitions by LOCAL month; a UTC reader misses it at a boundary.

    Frozen at 2026-09-01 01:00 UTC, a Los Angeles host archives into 2026-08
    while UTC says 2026-09, so the delivered reply became invisible and the turn
    was reminded for silence after it had answered.
    """
    import calendar
    import task_archive
    boundary = calendar.timegm(datetime.datetime(2026, 9, 1, 1, 0, 0).timetuple())
    previous = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()
        writer_month = task_archive.archive_month(boundary)
        utc_month = datetime.datetime.fromtimestamp(
            boundary, datetime.timezone.utc).strftime("%Y-%m")
        check("setup: the two calendars genuinely disagree here",
              writer_month != utc_month, f"{writer_month} vs {utc_month}")
        with tempfile.TemporaryDirectory() as tmp:
            ws = _workspace(tmp)
            partition = pathlib.Path(ws) / "results" / "archive" / writer_month
            partition.mkdir(parents=True, exist_ok=True)
            reply = partition / "task-reply.txt"
            reply.write_text("a real reply\n", encoding="utf-8")
            os.utime(reply, (boundary + 30, boundary + 30))
            found = turn_ledger._result_after(boundary - 60, ws)
            check("a reply in the writer's partition is found",
                  found is not None and "task-reply" in found["target"], repr(found))
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


def test_turn_start_is_reachable_from_the_command_line() -> None:
    """The hook calls this; if the verb is missing the reset silently never happens."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.spend_reminder(ws)
        check("reminder starts spent", turn_ledger.reminder_spent(ws), "")
        rc = turn_ledger.main(["--workspace", str(ws), "turn-start"])
        check("turn-start exits 0", rc == 0, repr(rc))
        check("turn-start clears the mark", not turn_ledger.reminder_spent(ws), "")


def _run_hook_script(script: pathlib.Path, ws: pathlib.Path, session_id: str | None,
                      stdin_text: str | None = None) -> subprocess.CompletedProcess:
    """The REAL hook script (not a stub, not turn_ledger.main()), against `ws`
    pinned via the production `SUTANDO_TEST_MODE` escape hatch — the same
    mechanism the PR's own before/after demo used, and what `sutando_config.py`
    documents as test-only. `script` is invoked at its real repo path, so
    `dirname "$0"/..` resolves REPO_DIR correctly with no path rewriting.
    `session_id=None` omits the env var entirely, simulating a caller outside
    Claude Code (or a hook whose session could not be determined).
    """
    env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(ws))
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    if session_id:
        env["CLAUDE_CODE_SESSION_ID"] = session_id
    stdin_text = STOP_PAYLOAD if stdin_text is None else stdin_text
    return subprocess.run(["/bin/bash", str(script)], input=stdin_text, capture_output=True,
                           text=True, env=env)


def test_two_sessions_do_not_reset_or_satisfy_each_others_gate() -> None:
    """The production-path witness for PR #4028's session-isolation finding
    (qingyun-wu, 2026-09-09): two REAL sessions, one pinned workspace copy, the
    actual hook scripts run as subprocesses — not turn_ledger.main() in-process,
    which cannot exercise the hooks' own session resolution at all.

    Reproduces the exact interleaving from the review: (1) session A is
    reminded once, session B's turn-start must not un-spend A's reminder so
    A's retry is NOT reminded a second time; (2) A's send/no-send must not
    silently pass B's own silent turn. A session's very first stop_gate call
    is always unjudgeable (no boundary yet — the module's documented ARMING
    behavior), so each session gets one throwaway call first to establish its
    own boundary before the actual assertions.

    Part 2's ORDERING is load-bearing (qingyun-wu's follow-up review,
    2026-09-12, on the first version of this test): if B's own boundary is
    established AFTER A's entry, A's entry is excluded from B's evidence by
    plain timestamp ordering alone — the `ts > since` check in
    `last_action_after`/`stop_gate` — regardless of whether session filtering
    (`_entry_matches_session`) runs at all. A mutation that bypasses both of
    its call sites (replaces them with `True`) still passed the suite under
    that ordering. Establishing BOTH boundaries first, before A acts, makes
    A's entry chronologically newer than B's boundary too, so only the
    session filter — not mere timestamp exclusion — can be what keeps it from
    satisfying B's gate. Verified against that exact mutation before landing
    this version (see the PR discussion); not re-asserted here since a
    mutation test does not belong in the suite it is mutating.
    """
    turn_start = REPO / "src" / "turn-start.sh"
    stop_hook = REPO / "src" / "check-pending-tasks.sh"
    ledger_cli = REPO / "src" / "turn_ledger.py"

    def _consume_first_call(ws: pathlib.Path, session_id: str | None) -> None:
        decision = json.loads(_run_hook_script(stop_hook, ws, session_id).stdout)
        check(f"setup: {session_id or 'unscoped'}'s first-ever stop just arms (unjudgeable)",
              decision == {}, repr(decision))

    def _run_ledger_cli(ws: pathlib.Path, session_id: str, *args: str) -> None:
        env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(ws),
                   CLAUDE_CODE_SESSION_ID=session_id)
        out = subprocess.run([sys.executable, str(ledger_cli), *args],
                             capture_output=True, text=True, env=env)
        check(f"session {session_id}'s {args[0]} CLI call exits 0", out.returncode == 0, out.stderr)

    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)

        # --- Part 1: the reminder/boundary must not cross sessions. ---
        _consume_first_call(ws, "session-A")
        _run_hook_script(turn_start, ws, "session-A")
        first = _run_hook_script(stop_hook, ws, "session-A")
        decision_a1 = json.loads(first.stdout)
        check("session A's silent stop is reminded",
              decision_a1.get("decision") == "block", repr(decision_a1))

        # Session B starts a turn on the SAME workspace. Pre-fix, this reset
        # the one shared turn-reminder.json out from under session A.
        _run_hook_script(turn_start, ws, "session-B")

        # A retries, still silent: must be allowed (its own reminder was already spent).
        second = _run_hook_script(stop_hook, ws, "session-A")
        decision_a2 = json.loads(second.stdout)
        check("session B's turn-start does not un-spend session A's reminder",
              decision_a2 == {}, repr(decision_a2))

        # --- Part 2: neither send nor no-send crosses sessions — both boundaries
        # precede A's action, so only the filter (never mere timing) explains a block. ---
        for kind, cli_args in (("no-send", ("no-send", "checked, nothing to report")),
                                ("send", ("send", "room", "!r:ag2.space"))):
            with tempfile.TemporaryDirectory() as tmp2:
                ws2 = _workspace(tmp2)
                _consume_first_call(ws2, "session-A")
                _consume_first_call(ws2, "session-B")  # BEFORE A acts — see docstring

                a_entry_ts = time.time()
                _run_hook_script(turn_start, ws2, "session-A")
                _run_ledger_cli(ws2, "session-A", *cli_args)

                b_since = turn_ledger.last_stop_ts(ws2, "session-B")
                check(f"setup ({kind}): A's entry is newer than B's own boundary",
                      b_since is not None and a_entry_ts > b_since,
                      f"a_entry_ts={a_entry_ts} b_since={b_since}")

                _run_hook_script(turn_start, ws2, "session-B")
                b_stop = _run_hook_script(stop_hook, ws2, "session-B")
                decision_b = json.loads(b_stop.stdout)
                check(f"session A's {kind} does not silently pass session B's silent turn "
                      "(chronologically eligible — only session filtering can be why)",
                      decision_b.get("decision") == "block", repr(decision_b))

        # --- Control: with no session anywhere, the original shared-file bug reproduces. ---
        with tempfile.TemporaryDirectory() as tmp3:
            ws3 = _workspace(tmp3)
            _consume_first_call(ws3, None)
            _run_hook_script(turn_start, ws3, None)
            first_u = _run_hook_script(stop_hook, ws3, None)
            check("control: unscoped silent stop is reminded",
                  json.loads(first_u.stdout).get("decision") == "block", first_u.stdout)
            _run_hook_script(turn_start, ws3, None)
            second_u = _run_hook_script(stop_hook, ws3, None)
            check("control: without a session, a second silent stop is reminded again",
                  json.loads(second_u.stdout).get("decision") == "block", second_u.stdout)


def test_session_scoping_helpers_direct() -> None:
    """The session-scoping helpers' truthy branches, called directly — the
    two-session test above exercises them only through subprocesses, which
    `coverage run` in this process cannot see.
    """
    check("_scoped_name tags the base name with a session",
          turn_ledger._scoped_name("turn-stop.json", "sess-1") == "turn-stop.sess-1.json",
          turn_ledger._scoped_name("turn-stop.json", "sess-1"))
    unsafe = turn_ledger._scoped_name("turn-stop.json", "a/b c")
    check("_scoped_name sanitizes characters unsafe in a filename",
          "/" not in unsafe and " " not in unsafe, unsafe)
    check("_resolve_session returns an explicitly given session verbatim",
          turn_ledger._resolve_session("explicit-id") == "explicit-id", "")
    matching = turn_ledger._entry_matches_session({"session": "sess-1"}, "sess-1")
    other = turn_ledger._entry_matches_session({"session": "sess-2"}, "sess-1")
    check("_entry_matches_session accepts its own tag", matching, "")
    check("_entry_matches_session rejects a different tag", not other, "")


def test_session_tag_lands_in_a_recorded_entry() -> None:
    """`record_send`/`record_no_send` write a `session` key when one is given —
    called directly (not through the env-driven default) for a deterministic entry.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        turn_ledger.record_send("room", "!r:ag2.space", workspace=ws, session="sess-x")
        turn_ledger.record_no_send("checked", workspace=ws, session="sess-x")
        entries = turn_ledger.read_entries(ws)
        check("the send entry carries the session tag",
              any(e.get("kind") == "room" and e.get("session") == "sess-x" for e in entries),
              repr(entries))
        check("the no-send entry carries the session tag",
              any(e.get("kind") == "no-send" and e.get("session") == "sess-x" for e in entries),
              repr(entries))


def test_cli_session_flag_scopes_turn_start() -> None:
    """`--session` on the CLI writes the PER-SESSION reminder file, not the shared one."""
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        rc = turn_ledger.main(["--workspace", str(ws), "--session", "sess-cli", "turn-start"])
        check("turn-start --session exits 0", rc == 0, repr(rc))
        scoped = ws / "state" / turn_ledger._scoped_name(turn_ledger.TURN_NAME, "sess-cli")
        shared = ws / "state" / turn_ledger.TURN_NAME
        check("the per-session reminder file was written", scoped.is_file(), str(scoped))
        check("the shared reminder file was NOT touched", not shared.exists(), str(shared))


def test_module_reinserts_src_onto_a_bare_sys_path() -> None:
    """The module-load guard (`if _SRC not in sys.path: sys.path.insert(...)`)
    only fires when `_SRC` is absent — force that by removing EVERY occurrence
    (other tests/imports leave several copies; `.remove()` only strips one, which
    left `_SRC in sys.path` True and the guard never re-fired) and executing the
    module fresh from its own file (`importlib.reload` needs `_SRC` on `sys.path`
    to re-find the spec, which is exactly what this test removes).
    """
    src_dir = turn_ledger._SRC
    saved_path = list(sys.path)
    while src_dir in sys.path:
        sys.path.remove(src_dir)
    try:
        spec = importlib.util.spec_from_file_location("turn_ledger_reload_probe",
                                                       turn_ledger.__file__)
        fresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fresh)
        check("executing the module fresh re-inserts _SRC when every copy was missing",
              src_dir in sys.path, sys.path[:3])
    finally:
        sys.path[:] = saved_path


def test_writer_lock_survives_flock_failure() -> None:
    """`_writer_lock`'s except branch: `os.open` succeeds but `fcntl.flock` fails —
    a different failure shape than the dir-never-writable case pinned elsewhere.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        path = turn_ledger.ledger_path(ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        with mock.patch("fcntl.flock", side_effect=OSError("flock unsupported here")):
            with turn_ledger._writer_lock(path):
                pass
        check("a lock whose flock fails still yields without raising", True, "")


def test_trim_survives_an_unwritable_state_dir() -> None:
    """`_trim`'s except branch: the file is big enough to trim, but the state dir
    cannot be written to, so the temp-file swap itself fails.
    """
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        path = turn_ledger.ledger_path(ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"ts": time.time(), "kind": "room", "target": "!r:ag2.space"}) + "\n"
        with open(path, "w", encoding="utf-8") as fh:
            for _ in range(int(turn_ledger.MAX_BYTES / len(line)) + 10):
                fh.write(line)
        size_before = path.stat().st_size
        check("setup: the fixture file exceeds MAX_BYTES",
              size_before > turn_ledger.MAX_BYTES, size_before)
        mode = path.parent.stat().st_mode
        os.chmod(path.parent, 0o500)
        try:
            turn_ledger._trim(path)
            check("a trim that cannot write its temp file does not raise", True, "")
        finally:
            os.chmod(path.parent, mode)


def test_result_after_skips_an_entry_whose_stat_races_away() -> None:
    """`_result_after`'s stat-loop except branch: one scanned entry's `stat()`
    fails (a file removed between the scan and the stat), a second is fine.
    """
    class _RacedEntry:
        name = "task-raced.txt"
        path = "/nonexistent/task-raced.txt"

        def is_file(self, follow_symlinks=True):
            return True

        def stat(self):
            raise OSError("file vanished between scandir and stat")

    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(tmp)
        results = ws / "results"
        good = results / "task-good.txt"
        good.write_text("a real reply body\n", encoding="utf-8")
        real_entries = list(os.scandir(results))
        raced = _RacedEntry()

        def _fake_scandir(directory):
            return iter([raced, *real_entries]) if str(directory) == str(results) else iter([])

        with mock.patch("os.scandir", side_effect=_fake_scandir):
            found = turn_ledger._result_after(0.0, ws)
        check("the raced entry's OSError is swallowed and the good one is still found",
              found is not None and found["target"] == "task-good.txt", repr(found))


if __name__ == "__main__":
    sys.exit(main())
