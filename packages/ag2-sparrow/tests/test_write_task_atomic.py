"""_write_task — atomic publish + idempotency (v1 freeze gate #142 item 5).

The transport writer must publish a task file so the core's watcher never sees a
partial file, and must be idempotent under gateway redelivery (the relay replays
its un-acked pool on reconnect — the 2026-06-30/07-01 500-task floods). These are
the two properties the at-least-once broker contract leans on at the worker edge.
"""
import os
import importlib
import shlex
import sys
import json
import pathlib
import tempfile


sys.path.append(str(pathlib.Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

def _load(base):
    """Reload the bridge with task/result/state dirs pointed under `base`."""
    os.environ["AGENT_CONNECT_TASK_DIR"] = str(base / "tasks")
    os.environ["AGENT_CONNECT_RESULT_DIR"] = str(base / "results")
    os.environ["AGENT_CONNECT_STATE_DIR"] = str(base / "state")
    os.environ.setdefault("REMOTE_TASK_URL", "https://gw.example/relay")
    os.environ.setdefault("REMOTE_TASK_TOKEN", "dummy-secret")
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    mod = importlib.import_module("ag2_sparrow.remote_gateway_bridge")
    return importlib.reload(mod)


def _task(tid="task-1784500000000"):
    return {
        "id": tid,
        "task": "[AG2Space qingyun] hello there",
        "source": "ag2space",
        "channel_id": "!room:ag2.space",
        "user_id": "@qingyun:ag2.space",
        "access_tier": "owner",
        "timestamp": "2026-07-20T00:00:00Z",
    }


def test_write_task_publishes_atomically_and_completely():
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        tid, durable = m._write_task(_task())
        dest = m.TASKS_DIR / f"{tid}.txt"
        assert tid == "task-1784500000000"
        assert durable, "a committed queue write must be ackable as durable"
        assert dest.exists(), "task file must be published"
        # No temp sidecar left behind — the tmp+rename must have completed.
        assert not list(m.TASKS_DIR.glob(f".{tid}.txt.*.tmp"))
        # The watcher globs task-*.txt; the staged name (.<name>.<pid>.<hex>.tmp) must not match.
        assert list(m.TASKS_DIR.glob("task-*.txt")) == [dest]
        body = dest.read_text()
        assert body.endswith("\n")
        # access_tier stays the ONLY header-shaped access_tier line even with the
        # owner-tier block appended — a last-occurrence parser still can't be tricked.
        lines = body.rstrip().splitlines()
        tier_at = [i for i, ln in enumerate(lines) if ln.startswith("access_tier:")]
        assert len(tier_at) == 1
        tail = lines[tier_at[0] + 1:]
        assert any(ln.startswith("===SKILL INSTRUCTIONS") for ln in tail)
        # Completeness: the block's final line (the result step) is the file tail —
        # a truncated write cannot produce it.
        assert f"results/{tid}.txt;" in lines[-1]
        assert lines[-1].endswith("Every task ends with a result.")
        assert "id: task-1784500000000" in body
        assert "source: ag2space" in body
        print("PASS test_write_task_publishes_atomically_and_completely")


def test_write_task_never_leaves_partial_file_on_publish_crash():
    """If the process dies at the rename, the watcher-visible .txt must not exist —
    the reader only ever sees the fully-formed file or nothing (atomic publish)."""
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        tid = "task-1784500000001"
        dest = m.TASKS_DIR / f"{tid}.txt"
        orig_replace = m.os.replace

        def boom(src, target):
            raise OSError("simulated crash at publish")

        m.os.replace = boom
        try:
            assert m._write_task(_task(tid)) is None, (
                "a failed publish must report failure, not a queued task")
        finally:
            m.os.replace = orig_replace
        # The watcher-visible .txt must NOT exist — only nothing or a .tmp sidecar.
        assert not dest.exists(), "partial task must never be visible to the watcher"
        print("PASS test_write_task_never_leaves_partial_file_on_publish_crash")


def test_write_task_is_idempotent_under_redelivery():
    """Re-writing an already-queued task returns its id without duplicating the
    file — the guard that survives the relay replaying its un-acked pool."""
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        t = _task("task-1784500000002")
        tid1, _ = m._write_task(t)
        first = (m.TASKS_DIR / f"{tid1}.txt").read_text()
        # Redeliver the SAME id with a DIFFERENT body: the guard must skip the
        # rewrite entirely (return the id, leave the queued file byte-for-byte).
        # A modified body proves the guard fired — an identical body could pass
        # even with no guard at all.
        redelivered = dict(t, task="[AG2Space qingyun] TAMPERED redelivery body")
        tid2, _ = m._write_task(redelivered)
        assert tid1 == tid2
        assert list(m.TASKS_DIR.glob("task-*.txt")) == [m.TASKS_DIR / f"{tid1}.txt"]
        # Untouched — the original queued content wins, not the redelivery.
        assert (m.TASKS_DIR / f"{tid1}.txt").read_text() == first
        assert "TAMPERED" not in (m.TASKS_DIR / f"{tid1}.txt").read_text()
        print("PASS test_write_task_is_idempotent_under_redelivery")


def test_write_task_does_not_reexecute_a_completed_task():
    """v1 freeze gate item 3: same task_id never starts two local executions.
    The broker re-serves a task on lease expiry; if the worker already handled it,
    `_write_task` must NOT re-queue it (no second run for the watcher to pick up) —
    it drops a `[no-send]` result so the drain re-acks it upstream instead."""
    # (a) the task was already processed + archived
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        tid = "task-1784500000010"
        arch = m.TASKS_DIR / "archive"
        arch.mkdir(parents=True, exist_ok=True)
        (arch / f"{tid}.txt").write_text(f"id: {tid}\ntask: handled earlier\n")
        assert m._write_task(_task(tid)) == (tid, True)
        # NOT re-queued — nothing live for the watcher to execute a second time.
        assert list(m.TASKS_DIR.glob("task-*.txt")) == []
        rfile = m.RESULTS_DIR / f"{tid}.txt"
        assert rfile.exists() and rfile.read_text().startswith("[no-send]")
        print("PASS test_write_task_does_not_reexecute_a_completed_task (archived task)")

    # (b) the reply was already delivered + archived (result archive, ts-suffixed)
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        tid = "task-1784500000011"
        m.ARCHIVE_RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        (m.ARCHIVE_RESULTS_DIR / f"{tid}-1784500000999.txt").write_text("earlier reply\n")
        assert m._write_task(_task(tid)) == (tid, True)
        assert list(m.TASKS_DIR.glob("task-*.txt")) == []
        rfile = m.RESULTS_DIR / f"{tid}.txt"
        assert rfile.exists() and rfile.read_text().startswith("[no-send]")
        print("PASS test_write_task_does_not_reexecute_a_completed_task (archived result)")


def test_write_task_drops_unsafe_and_idless():
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        assert m._write_task({"task": "no id"}) is None
        assert m._write_task({"id": "../etc/passwd", "task": "x"}) is None
        assert list(m.TASKS_DIR.glob("*")) == []
        print("PASS test_write_task_drops_unsafe_and_idless")


def _collaborator_task(tid):
    return {
        "id": tid,
        "task": "[AG2Space collaborator] hello",
        "source": "ag2space",
        "channel_id": "!room:dev.ag2.space",
        "user_id": "@collaborator:dev.ag2.space",
        "access_tier": "guest",
        "requested_access_tier": "team",
        "collaborator": True,
        "timestamp": "2026-11-13T08:42:00Z",
    }


def test_write_task_collaborator_routing_matches_the_shared_helper():
    """sonichi/sutando#5878: _write_task must decide team+collaborator through the SAME
    helper every other tier read uses (_sender_tier_and_collaborator) — no private copy
    of the policy that could drift and silently stop promoting an attested collaborator.
    Proven by forcing the helper to a value honest computation would NOT produce for this
    input, and asserting the written file reflects the forced value: an inline duplicate
    inside _write_task would compute its own answer and ignore the mock, failing this."""
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        t = _collaborator_task("task-1784500000020")
        want_tier, want_collab = m._sender_tier_and_collaborator(t)
        assert (want_tier, want_collab) == ("team", True), "fixture must honestly compute team+collaborator"
        calls = []
        real = m._sender_tier_and_collaborator

        def forced(task):
            calls.append(task.get("id"))
            real(task)  # still runs for its side-effecting log line, result discarded
            return ("team", False)  # forces collaborator OFF despite the honest answer being True

        m._sender_tier_and_collaborator = forced
        try:
            tid, _ = m._write_task(t)
        finally:
            m._sender_tier_and_collaborator = real
        assert calls == ["task-1784500000020"], "write_task must call the helper exactly once, with this task"
        body = (m.TASKS_DIR / f"{tid}.txt").read_text()
        assert "access_tier: team" in body
        assert "\ncollaborator: true\n" not in body, "forced collaborator=False must suppress the line"
        assert "designated COLLABORATOR" not in body, "forced collaborator=False must drop the engage rulebook"
        print("PASS test_write_task_collaborator_routing_matches_the_shared_helper")


def test_write_task_logs_a_pending_collaborator_attestation():
    """sonichi/sutando#5878 repro: a sender asking for team (`requested_access_tier: team`)
    whose broker attestation has not (yet) promoted them — `collaborator` missing/not True,
    exactly what a not-yet-landed cross-homeserver attestation looks like on the wire — is
    served as guest today (fail-closed, unchanged) but must say so in the log, so this
    failure mode is diagnosable at the time it happens instead of only by diffing a task's
    `timestamp:` header against its file mtime hours later. Exercised through _write_task
    itself (not the helper directly), so an inline duplicate that skips the helper's log
    line would fail this, not just the one above."""
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        logs = []
        m._log = lambda msg, *a, **k: logs.append(str(msg))
        t = dict(_collaborator_task("task-1784500000021"), collaborator=None)
        tid, _ = m._write_task(t)
        body = (m.TASKS_DIR / f"{tid}.txt").read_text()
        assert "access_tier: guest" in body and "\ncollaborator: true\n" not in body
        assert any("collaborator attestation was not True" in line for line in logs), logs
        assert any("task-1784500000021" in line for line in logs), logs
        assert any("dev.ag2.space" in line for line in logs), logs
        print("PASS test_write_task_logs_a_pending_collaborator_attestation")


def test_write_task_silent_for_plain_guest_and_for_a_landed_collaborator():
    """The diagnostic line is specific to a team REQUEST that did not land as collaborator;
    it must not fire for an ordinary guest message (no team request at all) nor for a
    collaborator correctly attested on the first delivery — both are unremarkable."""
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        logs = []
        m._log = lambda msg, *a, **k: logs.append(str(msg))

        plain_guest = {"id": "task-1784500000022", "task": "hi", "source": "ag2space",
                       "channel_id": "!room:ag2.space", "user_id": "@someone:ag2.space",
                       "access_tier": "guest"}
        m._sender_tier_and_collaborator(plain_guest)
        assert not any("collaborator attestation" in line for line in logs), logs

        landed = _collaborator_task("task-1784500000023")
        m._sender_tier_and_collaborator(landed)
        assert not any("collaborator attestation" in line for line in logs), logs
        print("PASS test_write_task_silent_for_plain_guest_and_for_a_landed_collaborator")


def test_write_task_shell_quotes_channel_id_in_skill_instructions():
    """A malicious channel_id must not break the shell commands embedded in
    the SKILL INSTRUCTIONS block; shlex must round-trip it as one argument."""
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        m = _load(base)
        malicious_chan = "!room'; touch /tmp/ag2sparrow_pwned; #"
        t = _task("task-1784500000020")
        t["channel_id"] = malicious_chan
        # A standalone install injects no script; this case is the host that does.
        m.ROOM_READ_SCRIPT, m.CHANNEL_ENV_SCRIPT = "/opt/host dir/read_room.py", "/opt/host dir/lane-env.sh"
        tid, _ = m._write_task(t)
        body = (m.TASKS_DIR / f"{tid}.txt").read_text()
        context_line = next(ln for ln in body.splitlines() if "read_room.py' read" in ln)
        context_cmd = context_line.split("`python3 ", 1)[1].split("`", 1)[0]
        context_args = shlex.split("python3 " + context_cmd)
        assert malicious_chan in context_args
        assert context_args[1] == "/opt/host dir/read_room.py", context_args
        assert "\"$(bash '/opt/host dir/lane-env.sh' " in context_line, context_line
        # AG2 Space has no NOTIFY step; CONTEXT-FIRST is the only step
        # embedding channel_id in a shell command.
        assert not any("--channel-id" in ln for ln in body.splitlines())
        print("PASS test_write_task_shell_quotes_channel_id_in_skill_instructions")


def test_write_task_names_no_host_script_on_a_standalone_install():
    """With no loader-injected script the owner prelude names no command that needs a checkout."""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        assert (m.ROOM_READ_SCRIPT, m.CHANNEL_ENV_SCRIPT) == ("", "")
        tid, _ = m._write_task(_task("task-1784500000024"))
        body = (m.TASKS_DIR / f"{tid}.txt").read_text()
        assert "CONTEXT-FIRST (unconditional)" in body
        assert "python3 " not in body and "bash " not in body and "channel-env" not in body, body
        assert "answering without room history" in body
        print("PASS test_write_task_names_no_host_script_on_a_standalone_install")


def test_a_present_but_unusable_picker_stamp_is_written_as_refused():
    """kewei on #4216: `picker_command: null` is PRESENT and unusable. Dropping
    it let the reader fall through to the legacy prose sentence and act on an
    intent nobody stamped; docs/remote-gateway-protocol.md says an unusable
    stamp is refused. Absent stays absent; present-null and present-empty both
    reach the reader as the refused stamp."""
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        sentence = "Add a new worker to the pool (worker picker '+' button): grow the pool."

        def body(tid, **extra):
            t = {**_task(tid), "task": sentence, "source": "worker-picker", **extra}
            assert m._write_task(t) is not None, "the writer refused the task itself"
            return (pathlib.Path(d) / "tasks" / f"{tid}.txt").read_text()

        absent = body("task-1784500000001")
        assert "picker_command:" not in absent, "an absent stamp must not be invented"

        for tid, value, label in (("task-1784500000002", None, "null"),
                                  ("task-1784500000003", "", "empty")):
            text = body(tid, picker_command=value)
            assert "picker_command: \n" in text or text.rstrip().endswith("picker_command:"), (
                f"a present-{label} stamp must be written as the refused stamp, got: "
                f"{[l for l in text.splitlines() if l.startswith('picker_command')]}")

        print("PASS test_a_present_but_unusable_picker_stamp_is_written_as_refused")


def test_picker_args_present_but_invalid_is_preserved_as_a_refusing_stamp():
    """A present-but-unusable `picker_args` must reach the reader as a stamp it
    can refuse by name. Dropping it turned `picker_command: add` plus
    `picker_args: null` into a valid argument-less add, which
    docs/remote-gateway-protocol.md refuses: args that are not an object are
    refused by name, never resolved from the sentence.

    The reader half is NOT asserted here: the host reader does not
    exist at this head or on main, so a reader assertion would be a block that
    silently skips and reads as proof. The writer is what this PR owns.
    """
    with tempfile.TemporaryDirectory() as d:
        m = _load(pathlib.Path(d))
        sentence = "Add a new worker to the pool (worker picker '+' button): grow the pool."

        def emitted(tid, **extra):
            t = {**_task(tid), "task": sentence, "source": "worker-picker", **extra}
            assert m._write_task(t) is not None, "the writer refused the task itself"
            text = (pathlib.Path(d) / "tasks" / f"{tid}.txt").read_text()
            return [l for l in text.splitlines() if l.startswith("picker_args")]

        # Absent stays absent: the writer must not invent a stamp nobody sent.
        assert emitted("task-1784600000001") == [], "an absent picker_args was invented"

        # Every PRESENT value is preserved, so the reader can refuse it by name.
        cases = (
            ("task-1784600000002", None, "picker_args:"),
            ("task-1784600000003", "", "picker_args:"),
            ("task-1784600000004", " ", "picker_args:"),
            ("task-1784600000005", "null", "picker_args: null"),
        )
        for tid, value, want in cases:
            got = emitted(tid, picker_args=value)
            assert len(got) == 1, f"present {value!r} emitted {got} — a present stamp must be kept"
            assert got[0].rstrip() == want.rstrip(), f"present {value!r} -> {got[0]!r}, want {want!r}"
            # The Python repr of None must never reach the wire as a value.
            assert got[0].strip() != "picker_args: None", f"{value!r} leaked a Python repr"

        # An object or array still round-trips as JSON the reader can parse; an
        # array is not an object, so the READER refuses it — the writer preserves.
        for tid, value in (("task-1784600000006", {"worker": "w1"}),
                           ("task-1784600000007", ["w1"])):
            got = emitted(tid, picker_args=value)
            assert len(got) == 1, f"{value!r} emitted {got}"
            payload = got[0].split(":", 1)[1].strip()
            assert json.loads(payload) == value, f"{value!r} did not round-trip: {payload!r}"

        print("PASS test_picker_args_present_but_invalid_is_preserved_as_a_refusing_stamp")


if __name__ == "__main__":
    test_write_task_publishes_atomically_and_completely()
    test_write_task_never_leaves_partial_file_on_publish_crash()
    test_write_task_is_idempotent_under_redelivery()
    test_write_task_does_not_reexecute_a_completed_task()
    test_write_task_drops_unsafe_and_idless()
    test_write_task_shell_quotes_channel_id_in_skill_instructions()
    test_write_task_names_no_host_script_on_a_standalone_install()
    test_a_present_but_unusable_picker_stamp_is_written_as_refused()
    test_picker_args_present_but_invalid_is_preserved_as_a_refusing_stamp()
    test_write_task_collaborator_routing_matches_the_shared_helper()
    test_write_task_logs_a_pending_collaborator_attestation()
    test_write_task_silent_for_plain_guest_and_for_a_landed_collaborator()
    print("ALL PASS test_write_task_atomic")
