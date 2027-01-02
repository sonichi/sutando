"""A live poller keeps its workspace lock through a loop pass that outlasts
the stale window; a hung poller still loses it.

The main loop refreshed the lock once per pass, and one pass (35 s poll +
up to 60 s backoff + retries) can exceed the 90 s window, so a second launch
reaped a live holder and both polled one relay bearer. The off-loop refresh
stops once a pass outlasts the pass bound, so a loop that hangs goes stale as
before. Measured across a real process boundary with the window shrunk to
STALE_S and the bound set per case.

Run: python3 packages/ag2-sparrow/tests/test_lock_heartbeat_thread.py
"""
import importlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

sys.path.append(str(pathlib.Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import hermetic_env, isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

PKG_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = PKG_ROOT.parents[1] / "src"
STALE_S = 3
EXIT_BOUND_S = 4     # the child's; the real one is checked in test_the_real_exit_bound_is_30_seconds

_CHILD = '''
import os, pathlib, sys, time
sys.path.insert(0, %r)
# As the src/ loader runs it: the host label must not change mid-run.
sys.path.insert(0, %r)
from ag2_sparrow import remote_gateway_bridge as m
started = pathlib.Path(os.environ["PROBE_STARTED"])
gate = pathlib.Path(os.environ["PROBE_GATE"])
m._LOCK_STALE_S = %d
m._EXIT_HOOKS_BOUND_S = %d
m._LOCK_PASS_MAX_S = float(os.environ["PROBE_PASS_MAX"])
if os.environ.get("PROBE_EXIT_BOUND"):
    m._EXIT_HOOKS_BOUND_S = float(os.environ["PROBE_EXIT_BOUND"])

warmup = float(os.environ.get("PROBE_WARMUP", "0"))
first_poll = None


def fake_req(method, path, *a, **k):
    global first_poll
    if path.startswith("/v1/tasks?") and not started.exists():
        # Quick passes first, so the long pass starts late in the run.
        first_poll = first_poll or time.monotonic()
        if time.monotonic() - first_poll < warmup:
            time.sleep(0.2)
            return {"tasks": []}   # the broker's empty poll; an empty body backs off
        started.write_text(str(os.getpid()))
        while not gate.exists():
            time.sleep(0.02)
    return {"tasks": []} if path.startswith("/v1/tasks?") else {}


if os.environ.get("PROBE_HANG_RELEASE"):
    def hung_release(*a, **k):
        if os.environ.get("PROBE_FILL_OUTPUT"):
            # Output nobody reads: the writer blocks on the full pipe holding stdout's lock.
            import threading
            threading.Thread(target=lambda: print("x" * 65536 * 4, flush=True), daemon=True).start()
            time.sleep(1)
        time.sleep(600)  # a release that never returns: the exit hook the lost-lock exit runs last
    m._ws_release = hung_release
m._req = fake_req
m.run()
'''


def _load(base):
    os.environ["AGENT_CONNECT_TASK_DIR"] = str(base / "tasks")
    os.environ["AGENT_CONNECT_RESULT_DIR"] = str(base / "results")
    os.environ["AGENT_CONNECT_STATE_DIR"] = str(base / "state")
    os.environ.setdefault("REMOTE_TASK_URL", "https://gw.example/relay")
    os.environ.setdefault("REMOTE_TASK_TOKEN", "dummy-secret")
    sys.path.insert(0, str(PKG_ROOT))
    mod = importlib.import_module("ag2_sparrow.remote_gateway_bridge")
    return importlib.reload(mod)


def _spawn(base, pass_max, warmup=0, hang_release=False, fill_output=False, exit_bound=None):
    for sub in ("tasks", "results", "state"):
        (base / sub).mkdir()
    started, gate = base / "started", base / "gate"
    env = hermetic_env(**{"AGENT_CONNECT_TASK_DIR": str(base / "tasks"),
           "AGENT_CONNECT_RESULT_DIR": str(base / "results"),
           "AGENT_CONNECT_STATE_DIR": str(base / "state"),
           "REMOTE_TASK_URL": "https://gw.example/relay",
           "REMOTE_TASK_TOKEN": "dummy-secret",
           "SUTANDO_SUPERVISED": "1",
           "PROBE_STARTED": str(started), "PROBE_GATE": str(gate),
           "PROBE_PASS_MAX": str(pass_max), "PROBE_WARMUP": str(warmup),
           "PROBE_HANG_RELEASE": "1" if hang_release else "",
           "PROBE_FILL_OUTPUT": "1" if fill_output else "",
           "PROBE_EXIT_BOUND": "" if exit_bound is None else str(exit_bound)})
    env.pop("SUTANDO_BRIDGE_LOCK", None)
    child = subprocess.Popen([sys.executable, "-c", _CHILD % (str(PKG_ROOT), str(SRC_DIR), STALE_S, EXIT_BOUND_S)],
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True)
    deadline = time.time() + 20 + warmup
    while not started.exists() and child.poll() is None and time.time() < deadline:
        time.sleep(0.05)
    assert started.exists(), f"child never reached the task poll (rc={child.poll()})"
    return child, gate


def _stop(child, gate):
    gate.write_text("open")
    if child.poll() is None:
        child.terminate()
    try:
        return child.communicate(timeout=10)[0]
    except subprocess.TimeoutExpired:
        child.kill()
        return child.communicate(timeout=5)[0]


def test_a_long_loop_pass_does_not_let_a_successor_reap_the_holder():
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        # The pass outlasts the stale window but stays under the pass bound.
        child, gate = _spawn(base, pass_max=STALE_S * 4)
        m2 = _load(base)
        try:
            time.sleep(STALE_S * 2)
            assert child.poll() is None, "child exited while its pass was blocked"
            r = m2._ws_acquire(m2._LOCK_ROLE, m2._LOCK_WS, stale_seconds=STALE_S)
            assert r.status == "deferred", (
                f"successor got {r.status!r}: the live holder pid={child.pid} was reaped "
                f"during a loop pass longer than the {STALE_S}s stale window")
            assert (r.holder or {}).get("pid") == child.pid, r.holder
        finally:
            _stop(child, gate)
            m2._ws_release(m2._LOCK_ROLE, m2._LOCK_WS)
        print("PASS test_a_long_loop_pass_does_not_let_a_successor_reap_the_holder")


def test_a_hung_loop_pass_lets_a_successor_reap_the_holder():
    """Past the pass bound the thread stops refreshing: the lock goes stale,
    a successor reaps it, and the holder exits on the loss once it wakes."""
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        child, gate = _spawn(base, pass_max=STALE_S)
        m2 = _load(base)
        try:
            # Bound, then stale window, then margin for the 1 s refresh cadence.
            time.sleep(STALE_S * 4)
            assert child.poll() is None, "child exited while its pass was blocked"
            r = m2._ws_acquire(m2._LOCK_ROLE, m2._LOCK_WS, stale_seconds=STALE_S)
            assert r.status == "reaped", (
                f"successor got {r.status!r}: the hung holder pid={child.pid} kept "
                f"refreshing past the {STALE_S}s pass bound")
            gate.write_text("open")
            child.wait(15)
            out = child.stdout.read()
            assert child.returncode == 70, (child.returncode, out)
            assert "singleton: main loop has made no progress" in out, out
            assert "singleton: lost workspace poller lock" in out, out
            lock = m2._LOCK_WS / "state" / "locks" / f"{m2._LOCK_ROLE}.lock"
            assert json.loads(lock.read_text())["pid"] == os.getpid(), \
                "the woken holder overwrote the successor's lock"
        finally:
            _stop(child, gate)
            m2._ws_release(m2._LOCK_ROLE, m2._LOCK_WS)
        print("PASS test_a_hung_loop_pass_lets_a_successor_reap_the_holder")


def test_a_late_long_pass_is_covered_by_the_loop_stamp():
    """The loop stamps progress on every pass. Without that stamp the only
    tick is the one written at thread start, so a long pass that begins after
    uptime has passed the pass bound reads as a stall and the lock goes stale."""
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        # Quick passes for 3x the bound, then one pass under the bound but
        # over the stale window.
        child, gate = _spawn(base, pass_max=STALE_S * 2, warmup=STALE_S * 3)
        m2 = _load(base)
        out = None
        try:
            time.sleep(STALE_S + 1.5)
            assert child.poll() is None, "child exited while its pass was blocked"
            r = m2._ws_acquire(m2._LOCK_ROLE, m2._LOCK_WS, stale_seconds=STALE_S)
            assert r.status == "deferred", (
                f"successor got {r.status!r}: the holder pid={child.pid} was reaped "
                f"during a bounded pass that began after uptime passed the "
                f"{STALE_S * 2}s pass bound")
            assert (r.holder or {}).get("pid") == child.pid, r.holder
            out = _stop(child, gate)
            assert "singleton: main loop has made no progress" not in out, out
        finally:
            if out is None:
                _stop(child, gate)
            m2._ws_release(m2._LOCK_ROLE, m2._LOCK_WS)
        print("PASS test_a_late_long_pass_is_covered_by_the_loop_stamp")


def _lose_lock(base, hang_release=False, fill_output=False):
    """Spawn a holder, hand its lock to this pid, and let its blocked pass end."""
    child, gate = _spawn(base, pass_max=STALE_S * 4, hang_release=hang_release,
                         fill_output=fill_output)
    m2 = _load(base)
    lock = m2._LOCK_WS / "state" / "locks" / f"{m2._LOCK_ROLE}.lock"
    holder = json.loads(lock.read_text())
    holder["pid"] = os.getpid()
    lock.write_text(json.dumps(holder))
    time.sleep(STALE_S)
    gate.write_text("open")
    return child, gate, m2, lock


def test_a_lost_lock_still_stops_the_poller():
    """The dual-poll guard is unchanged: once another process owns the lock,
    the holder logs the loss and exits on its next pass, with a code a
    supervisor restarts on (0 reads as a deliberate stop, 75 as a stand-down)."""
    with tempfile.TemporaryDirectory() as d:
        child, gate, m2, lock = _lose_lock(pathlib.Path(d))
        try:
            child.wait(15)
            out = child.stdout.read()
            assert child.returncode == m2.LOCK_LOST_EXIT_CODE == 70, (child.returncode, out)
            assert "singleton: lost workspace poller lock" in out, out
            assert json.loads(lock.read_text())["pid"] == os.getpid(), \
                "the old holder overwrote the new owner's lock"
        finally:
            _stop(child, gate)
            m2._ws_release(m2._LOCK_ROLE, m2._LOCK_WS)
        print("PASS test_a_lost_lock_still_stops_the_poller")


def test_the_real_exit_bound_is_30_seconds():
    with tempfile.TemporaryDirectory() as d:
        bound = _load(pathlib.Path(d))._EXIT_HOOKS_BOUND_S
    assert bound == 30, f"a hung exit hook would hold a lost holder for {bound:g}s"
    print("PASS test_the_real_exit_bound_is_30_seconds")


def test_a_hung_exit_hook_cannot_keep_a_lost_holder_alive():
    """The lost-lock exit runs exit hooks that wait without a bound; one that
    never returns still ends the process, with the same code, within the bound."""
    with tempfile.TemporaryDirectory() as d:
        t0 = time.monotonic()
        child, gate, m2, lock = _lose_lock(pathlib.Path(d), hang_release=True)
        try:
            try:
                child.wait(EXIT_BOUND_S + 15)
            except subprocess.TimeoutExpired:
                raise AssertionError(f"the holder was still alive {time.monotonic() - t0:.0f}s "
                                     "after losing its lock: a hung exit hook kept it open")
            out = child.stdout.read()
            assert child.returncode == 70, (child.returncode, out)
            assert "singleton: lost workspace poller lock" in out, out
            assert f"forced after {EXIT_BOUND_S}s if an exit hook or shutdown hangs" in out, out
            assert json.loads(lock.read_text())["pid"] == os.getpid(), \
                "the old holder overwrote the new owner's lock"
        finally:
            _stop(child, gate)
            m2._ws_release(m2._LOCK_ROLE, m2._LOCK_WS)
        print("PASS test_a_hung_exit_hook_cannot_keep_a_lost_holder_alive")


def test_a_full_output_pipe_cannot_block_the_forced_exit():
    """The same hung exit, with the supervisor no longer reading the bridge's
    output: the deadline still ends the process, because it writes nothing."""
    with tempfile.TemporaryDirectory() as d:
        child, gate, m2, lock = _lose_lock(pathlib.Path(d), hang_release=True, fill_output=True)
        t0 = time.monotonic()
        try:
            try:
                child.wait(EXIT_BOUND_S + 2)  # stdout stays unread until it exits
            except subprocess.TimeoutExpired:
                raise AssertionError(f"the holder was still alive {time.monotonic() - t0:.1f}s after "
                                     "losing its lock: the forced exit blocked on a full output pipe")
            assert child.returncode == 70, child.returncode
            assert json.loads(lock.read_text())["pid"] == os.getpid(), \
                "the old holder overwrote the new owner's lock"
        finally:
            _stop(child, gate)
            m2._ws_release(m2._LOCK_ROLE, m2._LOCK_WS)
        print("PASS test_a_full_output_pipe_cannot_block_the_forced_exit")


def test_a_reaped_holder_stuck_in_a_pass_ends_itself():
    """A pass that never returns never reaches the loop's lost-lock exit. Once a live
    successor holds the lock, the heartbeat thread ends the holder after the grace."""
    with tempfile.TemporaryDirectory() as d:
        base = pathlib.Path(d)
        child, gate = _spawn(base, pass_max=STALE_S, exit_bound=2)
        m2 = _load(base)
        try:
            time.sleep(STALE_S * 4)
            assert child.poll() is None, "child exited while its pass was blocked"
            r = m2._ws_acquire(m2._LOCK_ROLE, m2._LOCK_WS, stale_seconds=STALE_S)
            assert r.status == "reaped", r.status
            t0 = time.monotonic()
            try:
                child.wait(2 + STALE_S + 10)   # the gate stays shut: the pass never returns
            except subprocess.TimeoutExpired:
                raise AssertionError(f"the reaped holder pid={child.pid} was still polling "
                                     f"{time.monotonic() - t0:.0f}s after a successor took the lock")
            out = child.stdout.read()
            assert child.returncode == 70, (child.returncode, out)
            assert "another process holds the poller lock while the main loop is stuck" in out, out
            lock = m2._LOCK_WS / "state" / "locks" / f"{m2._LOCK_ROLE}.lock"
            assert json.loads(lock.read_text())["pid"] == os.getpid(), \
                "the reaped holder overwrote the successor's lock"
        finally:
            _stop(child, gate)
            m2._ws_release(m2._LOCK_ROLE, m2._LOCK_WS)
        print("PASS test_a_reaped_holder_stuck_in_a_pass_ends_itself")


if __name__ == "__main__":
    test_a_long_loop_pass_does_not_let_a_successor_reap_the_holder()
    test_a_hung_loop_pass_lets_a_successor_reap_the_holder()
    test_a_late_long_pass_is_covered_by_the_loop_stamp()
    test_a_lost_lock_still_stops_the_poller()
    test_the_real_exit_bound_is_30_seconds()
    test_a_hung_exit_hook_cannot_keep_a_lost_holder_alive()
    test_a_full_output_pipe_cannot_block_the_forced_exit()
    test_a_reaped_holder_stuck_in_a_pass_ends_itself()
    print("all ok")
