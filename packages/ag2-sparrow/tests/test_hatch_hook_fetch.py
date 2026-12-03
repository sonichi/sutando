"""Hook-driven fetch (prototype, HOOK_FETCH=1): the Hatch hook runs one bounded Sparrow pass.

Covers the pass itself (fetch, write, ack, outbound), no double serving, the locks a live bridge
holds and the race with a bridge starting mid-pass, the time bounds against a slow or down relay,
and that with the flag off nothing changes. Run:
    python3 packages/ag2-sparrow/tests/test_hatch_hook_fetch.py
"""
import importlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

PKG_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hatch_adapter as ha  # noqa: E402
from ag2_sparrow import workspace_lock
from ag2_sparrow.adapters.hatch import cli as hatch_cli, hook_fetch, keepalive, task_fields

TID = "task-1784700000001"
# The hook script as shipped before hook fetch: the flag changes no byte of it. A deliberate
# later change to the script updates this.
SHIPPED_HOOK_SHA256 = "9bbab72abcb7ac0e7c261c03307279829e5ad80c243b5e99df8e1230eae82465"
HOOK_TIMEOUT_S = json.loads((ha.HATCH / "hook-definition.json").read_text())["script_timeout_secs"]
# The hook's `timeout -k 1 12` around task_fields, where the fetch runs.
TASK_FIELDS_STEP_S = 12


def served(tid=TID):
    return {"id": tid, "task": "hi", "access_tier": "owner", "source": "ag2space",
            "channel_id": "!r:x", "source_room_id": "!r:x", "source_message_id": "$e",
            "user_id": "@bob:x"}


def bridge_env(base: Path, once: str = "5") -> dict:
    env = dict(AGENT_CONNECT_TASK_DIR=str(base / "tasks"), AGENT_CONNECT_RESULT_DIR=str(base / "results"),
               AGENT_CONNECT_STATE_DIR=str(base / "state"), REMOTE_TASK_URL="https://gw.example/relay",
               REMOTE_TASK_TOKEN="dummy-secret")
    if once:
        env["REMOTE_TASK_ONCE_S"] = once
    return env


def load_bridge(base: Path, once: str = "5"):
    for k in ("REMOTE_TASK_ONCE_S",):
        os.environ.pop(k, None)
    os.environ.update(bridge_env(base, once))
    mod = importlib.import_module("ag2_sparrow.remote_gateway_bridge")
    return importlib.reload(mod)


class FakeRelay:
    """The broker as the pass sees it: serves queued tasks until acked, records every call."""

    def __init__(self, tasks=()):
        self.queue = list(tasks)
        self.calls = []
        self.during_poll = None

    def __call__(self, method, path, body=None, **k):
        self.calls.append((method, path, body))
        if method == "GET" and path.startswith("/v1/tasks?"):
            if self.during_poll:
                self.during_poll()
            return {"tasks": list(self.queue)}
        if method == "POST" and path.endswith("/ack"):
            self.queue = [t for t in self.queue if t["id"] != body["id"]]
        return {"ok": True}

    def posts(self, suffix):
        return [b for m, p, b in self.calls if m == "POST" and p.endswith(suffix)]


class Pass(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)
        self.m = load_bridge(self.base)
        self.addCleanup(self.m._release_singleton)
        self.assertTrue(self.m._acquire_singleton())

    def test_fetch_write_ack_then_the_reply_is_posted_once(self):
        relay = FakeRelay([served()])
        self.m._req = relay
        self.assertEqual(self.m._serve_once(5), 0)
        self.assertTrue((self.base / "tasks" / f"{TID}.txt").is_file())
        self.assertEqual([b["id"] for b in relay.posts("/ack")], [TID])
        self.assertIn(TID, self.m._load_inflight())
        (self.base / "results").mkdir(exist_ok=True)
        (self.base / "results" / f"{TID}.txt").write_text("hello back")
        self.m._serve_once(5)
        self.m._serve_once(5)
        self.assertEqual([b["body"] for b in relay.posts("/v1/results")], ["hello back"])
        self.assertEqual(len(relay.posts("/ack")), 1)

    def test_a_task_already_queued_is_not_written_again(self):
        relay = FakeRelay([served()])
        self.m._req = relay
        self.m._serve_once(5)
        task = self.base / "tasks" / f"{TID}.txt"
        before = (task.read_bytes(), task.stat().st_mtime_ns)
        relay.queue = [served()]              # re-served: the first ack was lost
        self.m._serve_once(5)
        self.assertEqual((task.read_bytes(), task.stat().st_mtime_ns), before)
        self.assertEqual(len(task_fields.list_open_tasks(self.base / "tasks", self.base / "results")), 1)

    def test_a_pass_declares_itself_in_both_locks(self):
        holder = workspace_lock.read_holder(self.m._LOCK_ROLE, self.m._LOCK_WS)
        self.assertIs(holder.get(self.m.HOOK_PASS_DECLARE), True)
        self.assertTrue(self.m._hook_pass_holds())


class Bounds(unittest.TestCase):
    """Requirement: the pass ends inside its budget with a slow or a down relay, and quietly."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)
        self.m = load_bridge(self.base)

    def test_a_relay_that_holds_the_poll_ends_inside_the_budget(self):
        def slow(method, path, body=None, timeout=None, deadline=None, **k):
            if method == "GET" and path.startswith("/v1/tasks?"):
                time.sleep(max(0.0, deadline - time.monotonic()))
                raise TimeoutError("read timed out")
            return {"ok": True}
        self.m._req = slow
        start = time.monotonic()
        self.assertEqual(self.m._serve_once(4), 0)
        self.assertLess(time.monotonic() - start, 4.5)

    def test_a_relay_that_is_down_ends_at_once_with_an_error_code(self):
        def down(*a, **k):
            raise urllib.error.URLError(ConnectionRefusedError(61, "refused"))
        self.m._req = down
        start = time.monotonic()
        self.assertEqual(self.m._serve_once(5), 1)
        self.assertLess(time.monotonic() - start, 3)

    def test_the_budgets_fit_the_hook(self):
        self.assertLess(hook_fetch.FETCH_BUDGET_S, hook_fetch.FETCH_HARD_S)
        # The listing keeps at least 3 s of task_fields' step, which sits inside script_timeout_secs.
        self.assertLessEqual(hook_fetch.FETCH_HARD_S + 3, TASK_FIELDS_STEP_S)
        self.assertLess(TASK_FIELDS_STEP_S, HOOK_TIMEOUT_S)
        self.assertEqual(self.m._once_budget("100"), self.m.ONCE_BUDGET_MAX_S)
        self.assertEqual(self.m._once_budget("nan"), 0.0)
        self.assertEqual(self.m._once_budget("junk"), 0.0)

    def test_a_pass_that_overruns_is_killed_at_the_hard_bound(self):
        cfg = {"HOOK_FETCH": "1", "STATE_DIR": str(self.base / "state")}

        def hang(argv, timeout, **k):
            raise subprocess.TimeoutExpired(argv, timeout)
        with mock.patch.object(hatch_cli, "_find_console_script", return_value="/x/ag2-sparrow"):
            self.assertEqual(hook_fetch.fetch(cfg, run=hang), hook_fetch.TIMED_OUT)


class HookHarness(ha.Base):
    """The hook-script harness of test_hatch_adapter, without inheriting its tests."""

    def setUp(self):
        super().setUp()
        self.hook_setup()

    hook_setup = ha.HookScript.hook_setup
    sparrow_status = ha.HookScript.sparrow_status
    run_script = ha.HookScript.run_script
    events_list = ha.HookScript.events_list


class HookEndToEnd(HookHarness):
    """The unchanged hook script with HOOK_FETCH=1, the real pass behind a stand-in console
    script, against a relay that holds every connection or refuses it."""

    def setUp(self):
        super().setUp()
        executable = ha.executable
        executable(self.bin / "ag2-sparrow",
                   f"#!/bin/sh\nexec {sys.executable} -m ag2_sparrow \"$@\"\n")
        found = mock.patch.object(hatch_cli, "_script_dirs", return_value=[])
        found.start()
        self.addCleanup(found.stop)
        with open(self.config, "a") as fh:
            fh.write("HOOK_FETCH=1\n")
        (self.sparrow_state / "gateway-status.json").unlink()

    def relay(self, accept: bool) -> int:
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        if not accept:
            srv.close()
            return port
        srv.listen(8)
        held = []
        self.addCleanup(lambda: [s.close() for s in held + [srv]])
        def accept():
            try:
                while len(held) < 8:
                    held.append(srv.accept()[0])
            except OSError:               # closed at cleanup
                pass
        threading.Thread(target=accept, daemon=True).start()
        return port

    def run_with_relay(self, accept: bool):
        url = f"http://127.0.0.1:{self.relay(accept)}/relay"
        start = time.monotonic()
        r = self.run_script(REMOTE_TASK_URL=url, REMOTE_TASK_TOKEN="dummy-secret",
                            AGENT_CONNECT_STATE_DIR=str(self.sparrow_state))
        return r, time.monotonic() - start

    def test_a_relay_that_holds_every_connection_leaves_the_hook_inside_its_timeout(self):
        r, took = self.run_with_relay(accept=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(took, hook_fetch.FETCH_HARD_S + 3)
        self.assertLess(took, HOOK_TIMEOUT_S)
        self.assertNotIn("WAKE", self.events_list())
        self.assertIs(self.pass_status()["connected"], True, "the held poll was the pass's own")

    def pass_status(self):
        return json.loads((self.sparrow_state / "gateway-status.json").read_text())

    def test_a_relay_that_is_down_leaves_the_hook_quiet_and_quick(self):
        r, took = self.run_with_relay(accept=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(took, hook_fetch.FETCH_HARD_S)
        self.assertNotIn("WAKE", self.events_list())
        self.assertIs(self.pass_status()["connected"], False)


class Locks(unittest.TestCase):
    """A live bridge serving this agent makes the hook do nothing; a wedged one is reported."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)
        self.state = self.base / "state"
        self.state.mkdir()
        self.cfg = {"HOOK_FETCH": "1", "STATE_DIR": str(self.state), "GATEWAY_INSTANCE": "",
                    "AGENT_MXID": ha.AGENT}
        self.holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(self.holder.wait)
        self.addCleanup(self.holder.kill)

    def hold_lock(self, pid):
        locks = self.state.parent / "state" / "locks"
        locks.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        (locks / "gateway-bridge.lock").write_text(json.dumps(
            {"role": "gateway-bridge", "pid": pid, "host": workspace_lock._host_label(),
             "workspace": str(self.base), "acquired_at": now, "heartbeat_at": now,
             "schema_version": workspace_lock.SCHEMA_VERSION}))

    def status(self, pid, connected=True, last_ok_age=5):
        (self.state / "gateway-status.json").write_text(json.dumps(
            {"pid": pid, "connected": connected, "ts": int(time.time()),
             "last_ok_ts": int(time.time()) - last_ok_age}))

    def fetch(self):
        spawned = []
        with mock.patch.object(hatch_cli, "_find_console_script", return_value="/x/ag2-sparrow"):
            out = hook_fetch.fetch(self.cfg, run=lambda argv, **k: spawned.append(argv)
                                   or subprocess.CompletedProcess(argv, 0))
        return out, spawned

    def test_a_bridge_that_polled_recently_is_left_to_serve(self):
        self.hold_lock(self.holder.pid)
        self.status(self.holder.pid)
        self.assertEqual(self.fetch(), (hook_fetch.SERVING, []))

    def test_a_live_holder_with_no_recent_good_poll_is_wedged_and_never_preempted(self):
        self.hold_lock(self.holder.pid)
        for status in ({"connected": False}, {"last_ok_age": 600}):
            with self.subTest(**status):
                self.status(self.holder.pid, **status)
                self.assertEqual(self.fetch(), (hook_fetch.WEDGED, []))
        self.status(self.holder.pid + 1)      # a status another process wrote proves nothing
        self.assertEqual(self.fetch(), (hook_fetch.WEDGED, []))

    def test_a_dead_holder_does_not_stop_the_fetch(self):
        self.holder.kill()
        self.holder.wait()
        self.hold_lock(self.holder.pid)
        self.status(self.holder.pid)
        out, spawned = self.fetch()
        self.assertEqual((out, len(spawned)), (hook_fetch.RAN, 1))

    def test_a_pass_that_finds_the_identity_taken_stands_down(self):
        with mock.patch.object(hatch_cli, "_find_console_script", return_value="/x/ag2-sparrow"):
            out = hook_fetch.fetch(self.cfg, run=lambda argv, **k: subprocess.CompletedProcess(argv, 75))
        self.assertEqual(out, hook_fetch.STOOD_DOWN)

    def test_the_pass_itself_stands_down_when_a_live_bridge_holds_the_lock(self):
        base = self.base / "ws"
        env = dict(ha.py_env(self.base), **bridge_env(base))
        code = textwrap.dedent("""
            import sys
            from ag2_sparrow import remote_gateway_bridge as m
            assert m._acquire_singleton()
            sys.stdout.write("held\\n"); sys.stdout.flush()
            sys.stdin.read()
        """)
        bridge = subprocess.Popen([sys.executable, "-c", code], env=dict(env, REMOTE_TASK_ONCE_S="0"),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(bridge.wait)
        self.addCleanup(bridge.stdin.close)
        self.assertTrue(read_until(bridge.stdout, "held"))
        r = subprocess.run([sys.executable, "-m", "ag2_sparrow"], env=env, capture_output=True,
                           text=True, timeout=20)
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)


BRIDGE_AFTER_PASS = """
import json, sys, time
from pathlib import Path
from ag2_sparrow import remote_gateway_bridge as m
acked = Path(sys.argv[1])
calls = []
def req(method, path, body=None, **k):
    calls.append((method, path))
    if method == "GET" and path.startswith("/v1/tasks?"):
        served = json.loads(sys.argv[2])
        return {"tasks": [t for t in served if t["id"] not in acked.read_text().split()]}
    if path.endswith("/ack"):
        with acked.open("a") as fh:
            fh.write(body["id"] + "\\n")
    return {"ok": True}
m._req = req
print("waiting", flush=True)
t = time.monotonic()
m._await_hook_pass(20)
took = time.monotonic() - t
assert m._acquire_singleton(), "the bridge could not take the lock after the pass"
inflight = sorted(m._load_inflight())
resp = m._req("GET", "/v1/tasks?wait=1")
tasks, fates = m._receive_round(m._poll_task_list(resp))
m._take_served_round(tasks, set(inflight), [], fates, [])
print(json.dumps({"waited": took, "inflight": inflight, "served": [t["id"] for t in tasks]}), flush=True)
m._release_singleton()
"""


class Race(unittest.TestCase):
    """Requirement: a bridge that starts while a pass runs waits for it, then neither takes the
    lock early nor serves the pass's task a second time; the task is acked exactly once."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)
        self.acked = self.base / "acked"
        self.acked.write_text("")

    def start_bridge(self, served_by_broker):
        env = dict(ha.py_env(self.base), **bridge_env(self.base, once=""))
        proc = subprocess.Popen([sys.executable, "-c", BRIDGE_AFTER_PASS, str(self.acked),
                                 json.dumps(served_by_broker)], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertTrue(read_until(proc.stdout, "waiting"))
        return proc

    def run_race(self, lose_first_ack=False):
        m = load_bridge(self.base)
        self.assertTrue(m._acquire_singleton())
        relay = FakeRelay([served()])
        bridge = {}

        def mid_poll():
            bridge["proc"] = self.start_bridge([served()])
            time.sleep(1.0)                   # the bridge is now waiting on the pass's lock
            bridge["early"] = bridge["proc"].poll()

        relay.during_poll = mid_poll

        def req(method, path, body=None, **k):
            out = relay(method, path, body, **k)
            if path.endswith("/ack") and not lose_first_ack:
                with self.acked.open("a") as fh:
                    fh.write(body["id"] + "\n")
            return out
        m._req = req
        started = time.monotonic()
        self.assertEqual(m._serve_once(5), 0)
        m._release_singleton()
        out, _ = bridge["proc"].communicate(timeout=30)
        report = json.loads([ln for ln in out.splitlines() if ln.startswith("{")][-1])
        self.assertIsNone(bridge["early"], "the bridge must not run past the lock while the pass holds it")
        self.assertGreaterEqual(report["waited"], 0.9)
        self.assertLess(report["waited"], time.monotonic() - started + 1)
        self.assertEqual(report["inflight"], [TID], "the bridge starts from the pass's in-flight set")
        return relay, report

    def test_the_bridge_waits_and_never_takes_the_task_again(self):
        relay, report = self.run_race()
        self.assertEqual(report["served"], [], "the broker does not re-serve an acked task")
        self.assertEqual(self.acked.read_text().split(), [TID], "acked exactly once across both")
        self.assertEqual(len(list((self.base / "tasks").glob("task-*.txt"))), 1)

    def test_a_lost_ack_is_re_acked_once_and_the_task_is_not_written_again(self):
        task = None
        relay, report = self.run_race(lose_first_ack=True)
        task = self.base / "tasks" / f"{TID}.txt"
        self.assertEqual(report["served"], [TID])
        self.assertEqual(self.acked.read_text().split(), [TID], "the re-serve's ack is the only accepted one")
        self.assertEqual(len(list((self.base / "tasks").glob("task-*.txt"))), 1)
        self.assertTrue(task.is_file())


class FlagOff(HookHarness):
    """Requirement: with HOOK_FETCH unset the hook is today's, byte for byte and in behaviour."""

    def test_the_hook_script_is_byte_identical_to_the_one_shipped_before(self):
        text = ha.SCRIPT.read_bytes()
        self.assertEqual(hatch_cli._sha256(text.decode()), SHIPPED_HOOK_SHA256)
        self.assertNotIn(b"HOOK_FETCH", text)
        self.assertNotIn("hook_fetch", (ha.HATCH / "hook-definition.json").read_text())

    def test_the_hook_spawns_nothing_and_wakes_as_before(self):
        self.add_task("task-1784700000001", "$reply", mtime=1000)
        with mock.patch.object(hook_fetch.subprocess, "run") as run:
            r = run_main_task_fields(self, ["--agent", ha.AGENT])
        run.assert_not_called()
        self.assertEqual([i["task_id"] for i in json.loads(r.stdout)], ["task-1784700000001"])
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.events_list(), ["WAKE", "STATE_SET"])
        self.assertFalse((self.sparrow_state / "locks").exists(), "no pass ran")

    def test_fetch_is_off_unless_the_config_says_1(self):
        for value in (None, "", "0", "yes", "true"):
            cfg = {} if value is None else {"HOOK_FETCH": value}
            with self.subTest(value=value), mock.patch.object(hook_fetch.subprocess, "run") as run:
                self.assertEqual(hook_fetch.fetch(cfg), hook_fetch.OFF)
                run.assert_not_called()

    def test_install_writes_no_hook_fetch_row_unless_asked_and_keeps_an_owners_choice(self):
        base = hatch_cli.render_config("@a:ag2.space", Path("/t"), Path("/r"), Path("/a"), "py", Path("/s"))
        self.assertNotIn("HOOK_FETCH", base)
        self.assertIn("HOOK_FETCH=1\n", hatch_cli.render_config(
            "@a:ag2.space", Path("/t"), Path("/r"), Path("/a"), "py", Path("/s"), hook_fetch="1"))
        args = type("A", (), {"hook_fetch": None})()
        with mock.patch.object(hatch_cli, "_installed_config", return_value={"HOOK_FETCH": "1"}):
            self.assertEqual(hatch_cli._hook_fetch_value(args), "1")
        args.hook_fetch = False
        self.assertEqual(hatch_cli._hook_fetch_value(args), "0")

    def test_a_bridge_without_the_once_budget_runs_its_loop_and_declares_nothing_new(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        m = load_bridge(base, once="")
        self.assertEqual(m.ONCE_BUDGET_S, 0.0)
        self.assertEqual(m._hook_pass_declares(), {})
        self.assertNotIn(m.HOOK_PASS_DECLARE, m._lock_declares())
        start = time.monotonic()
        m._await_hook_pass()                  # no pass holds anything: returns at once
        self.assertLess(time.monotonic() - start, 1)


WEDGED_HOLDER = """
import json, os, signal, sys, time
from ag2_sparrow import remote_gateway_bridge as m, workspace_lock
linger, error, tid = float(sys.argv[1]), sys.argv[2], sys.argv[3]
assert m._acquire_singleton()


def term(*_):
    time.sleep(linger)                    # still alive, still holding, for a while after SIGTERM
    os._exit(0)


signal.signal(signal.SIGTERM, term)
task = {"id": tid, "task": "hi", "access_tier": "owner", "source": "ag2space", "channel_id": "!r:x",
        "source_room_id": "!r:x", "source_message_id": "$e", "user_id": "@bob:x"}
assert m._write_task(task)
assert m._save_inflight({tid})
old = int(time.time()) - int(sys.argv[4])
lock = m._LOCK_WS / "state" / "locks" / (m._LOCK_ROLE + ".lock")
rec = json.loads(lock.read_text())
rec["acquired_at"] = old
lock.write_text(json.dumps(rec))
m.GATEWAY_STATUS_FILE.write_text(json.dumps({"pid": os.getpid(), "connected": False, "ts": int(time.time()),
                                             "last_ok_ts": old, "error": error}))
print("ready", flush=True)
while True:
    time.sleep(1)
"""


class Wedged(ha.Base):
    """keepawake judges a holder by its last good poll: it stops one wedged past WEDGED_AFTER_S,
    proves it gone before any pass may poll, and the next pass answers the in-flight task once."""

    def setUp(self):
        super().setUp()
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)
        self.state = self.base / "state"
        self.cfg = {"HOOK_FETCH": "1", "STATE_DIR": str(self.state), "GATEWAY_INSTANCE": "",
                    "AGENT_MXID": ha.AGENT, "CRON_DIR": str(self.base / "cron")}
        # Off Linux there is no pidfd; the proof itself is keepalive's own, covered in test_hatch_adapter.
        stop = mock.patch.object(keepalive, "stop_proven", lambda record, pid: (keepalive._stop(pid), None))
        stop.start()
        self.addCleanup(stop.stop)

    def holder(self, linger=0.0, error="network: connection reset", age=keepalive.WEDGED_AFTER_S + 60):
        env = dict(ha.py_env(self.base), **bridge_env(self.base, once=""))
        proc = subprocess.Popen([sys.executable, "-c", WEDGED_HOLDER, str(linger), error, TID, str(age)],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(lambda: proc.returncode is None and proc.kill())
        self.assertTrue(read_until(proc.stdout, "ready"))
        threading.Thread(target=proc.wait, daemon=True).start()   # reaped at once, never a zombie
        return proc

    def test_a_slow_holder_inside_the_window_is_left_alone(self):
        proc = self.holder(age=keepalive.WEDGED_AFTER_S - 120)
        self.assertIsNone(keepalive.wedged_holder(self.cfg, time.time()))
        with mock.patch.object(keepalive, "restart_listener") as restart:
            label, restarted, rc, reason = keepalive._keep_listener(self.cfg, time.time())
        restart.assert_not_called()
        self.assertIsNone(proc.returncode)
        self.assertNotEqual(reason, keepalive.LISTENER_WEDGED)
        self.assertEqual(label, "up-not-connected")

    def test_the_holder_is_gone_before_any_pass_can_take_the_lock(self):
        proc = self.holder(linger=1.5)
        self.assertEqual(keepalive.wedged_holder(self.cfg, time.time()), proc.pid)
        m = load_bridge(self.base)
        self.addCleanup(m._release_singleton)
        out = {}
        stopper = threading.Thread(target=lambda: out.update(r=keepalive._keep_listener(self.cfg, time.time())))
        stopper.start()
        overlaps, got = [], False
        while stopper.is_alive():
            alive = proc.returncode is None
            state = hook_fetch.bridge_state(self.cfg)
            got = m._acquire_singleton()
            if alive and (got or state == hook_fetch.NONE):
                overlaps.append((state, got))
            if got:
                m._release_singleton()
            time.sleep(0.05)
        stopper.join()
        self.assertEqual(overlaps, [], "a pass could poll beside the holder")
        self.assertIsNotNone(proc.returncode)
        self.assertEqual(out["r"][1:], (0, 0, keepalive.LISTENER_WEDGED), "left stopped: the hook takes over")
        self.assertEqual(hook_fetch.bridge_state(self.cfg), hook_fetch.NONE)
        self.assertTrue(m._acquire_singleton())

    def test_after_the_stop_the_next_pass_answers_the_in_flight_task_exactly_once(self):
        proc = self.holder()
        (self.base / "results").mkdir(exist_ok=True)
        (self.base / "results" / f"{TID}.txt").write_text("answered while wedged")
        _, restarted, rc, reason = keepalive._keep_listener(self.cfg, time.time())
        self.assertEqual((restarted, rc, reason), (0, 0, keepalive.LISTENER_WEDGED))
        self.assertIsNotNone(proc.returncode)
        m = load_bridge(self.base)
        self.addCleanup(m._release_singleton)
        self.assertTrue(m._acquire_singleton())
        relay = FakeRelay([served()])          # the broker re-serves it: the holder never acked
        m._req = relay
        for _ in range(3):
            self.assertEqual(m._serve_once(5), 0)
        self.assertEqual([b["body"] for b in relay.posts("/v1/results")], ["answered while wedged"])
        self.assertEqual(list((self.base / "tasks").glob("task-*.txt")), [], "archived, never queued again")

    def test_without_hook_fetch_a_wedged_holder_is_replaced(self):
        self.cfg["HOOK_FETCH"] = "0"
        proc = self.holder()
        with mock.patch.object(keepalive, "restart_listener", return_value=(True, "started")) as restart:
            _, restarted, rc, reason = keepalive._keep_listener(self.cfg, time.time())
        self.assertIsNotNone(proc.returncode)
        restart.assert_called_once()
        self.assertEqual((restarted, rc, reason), (1, 0, keepalive.LISTENER_WEDGED))


class TokenRejected(Wedged):
    """A refused token is never wedged and never a restart loop; it is a named health failure,
    tried again once the token file changes."""

    def keepawake_task(self):
        cron = Path(self.cfg["CRON_DIR"])
        cron.mkdir(parents=True, exist_ok=True)
        (cron / f"{keepalive.TASK}.md").write_text("x")

    def test_a_live_holder_whose_token_was_refused_is_reported_not_stopped(self):
        proc = self.holder(error="auth rejected HTTP 401 — re-link claim pending")
        self.keepawake_task()
        now = time.time()
        self.assertIsNone(keepalive.wedged_holder(self.cfg, now))
        with mock.patch.object(keepalive, "restart_listener") as restart:
            label, _, _, reason = keepalive._keep_listener(self.cfg, now)
        restart.assert_not_called()
        self.assertIsNone(proc.returncode)
        self.assertEqual(label, keepalive.TOKEN_REJECTED)
        row = keepalive.health_row(self.cfg, self.base / "log", now)
        self.assertEqual((row["condition"], row["reason"]), ("abnormal", keepalive.TOKEN_REJECTED))
        line, _ = keepalive.status_line(dict(self.cfg, KEEPALIVE_LOG=str(self.base / "log")), now)
        self.assertIn(f"listener={keepalive.TOKEN_REJECTED}", line)
        self.assertIn(f"health=abnormal ({keepalive.TOKEN_REJECTED})", line)
        self.assertIn("REMOTE_TASK_TOKEN", keepalive.REASON_HINTS[keepalive.TOKEN_REJECTED])

    def test_a_refused_token_is_not_restarted_or_fetched_until_the_token_file_changes(self):
        self.state.mkdir(parents=True, exist_ok=True)
        refused = int(time.time()) - 600       # Sparrow exited on it; its status is older than 180 s
        (self.state / "gateway-status.json").write_text(json.dumps(
            {"pid": 1, "connected": False, "ts": refused, "error": "auth rejected HTTP 403"}))
        token = Path(self.base / "relay.env")
        token.write_text("REMOTE_TASK_TOKEN=x\n")
        os.utime(token, (refused - 60, refused - 60))
        spawned = []
        run = lambda argv, **k: spawned.append(argv) or subprocess.CompletedProcess(argv, 0)  # noqa: E731
        with mock.patch.dict(os.environ, {"AG2_DEVICE_ENV": str(token)}), \
                mock.patch.object(hatch_cli, "_find_console_script", return_value="/x/ag2-sparrow"), \
                mock.patch.object(keepalive, "restart_listener", return_value=(True, "started")) as restart:
            _, restarted, rc, reason = keepalive._keep_listener(self.cfg, time.time())
            self.assertEqual((restarted, rc, reason), (0, 1, keepalive.TOKEN_REJECTED))
            restart.assert_not_called()
            self.assertEqual(hook_fetch.fetch(self.cfg, run=run), hook_fetch.TOKEN_REJECTED)
            self.assertEqual(spawned, [])
            os.utime(token, (refused + 60, refused + 60))   # the owner put a new token in
            self.assertEqual(hook_fetch.fetch(self.cfg, run=run), hook_fetch.RAN)
            _, restarted, _, _ = keepalive._keep_listener(self.cfg, time.time())
            self.assertEqual(restarted, 1)

    def test_a_pass_refused_by_the_gateway_says_so_in_its_status(self):
        m = load_bridge(self.base)

        def refused(*a, **k):
            raise urllib.error.HTTPError("https://gw/relay", 401, "unauthorized", {}, None)
        m._req = refused
        self.assertEqual(m._serve_once(5), 1)
        status = json.loads(m.GATEWAY_STATUS_FILE.read_text())
        self.assertEqual((status["connected"], status["error"]), (False, "auth rejected HTTP 401"))
        self.assertTrue(keepalive.token_rejected(self.cfg))

    test_a_slow_holder_inside_the_window_is_left_alone = None
    test_the_holder_is_gone_before_any_pass_can_take_the_lock = None
    test_after_the_stop_the_next_pass_answers_the_in_flight_task_exactly_once = None
    test_without_hook_fetch_a_wedged_holder_is_replaced = None


class Edges(unittest.TestCase):
    """The non-happy paths of the pass, the outbound cycle and the hook's fetch."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)
        self.m = load_bridge(self.base)
        self.logs = []
        self.m._log = self.logs.append

    def test_each_outbound_step_is_isolated(self):
        def boom(*a, **k):
            raise RuntimeError("boom")
        with mock.patch.multiple(self.m, _post_ready_results=boom, _post_proactive=boom,
                                 _project_hitl=boom, _retry_pending_acks=boom):
            self.m._outbound_cycle(set(), {})
        self.assertEqual(sum("(isolated)" in line for line in self.logs), 4, self.logs)

    def test_the_worker_loop_runs_the_cycle(self):
        ran = []

        def cycle(inflight, first_seen):
            ran.append(1)
            self.m._OUTBOUND_STOP.set()
        self.addCleanup(self.m._OUTBOUND_STOP.clear)
        self.m._OUTBOUND_WAKE.set()
        with mock.patch.object(self.m, "_outbound_cycle", cycle):
            self.m._outbound_worker(set())
        self.assertEqual(ran, [1])

    def test_outbound_still_sending_at_the_deadline_is_left_to_the_next_pass(self):
        with mock.patch.object(self.m, "_outbound_cycle", lambda *a: time.sleep(0.5)):
            self.m._outbound_once(set(), time.monotonic() + 0.05)
        self.assertTrue(any("next pass resumes it" in line for line in self.logs), self.logs)

    def test_an_unexpected_error_ends_the_pass_with_1_and_an_ack_first_task_is_taken(self):
        self.m._req = FakeRelay([dict(served(), ack_first=True)])
        with mock.patch.object(self.m, "_take_ack_first", return_value=True) as first:
            self.assertEqual(self.m._serve_once(5), 0)
        first.assert_called_once()
        with mock.patch.object(self.m, "_receive_round", side_effect=RuntimeError("bad")):
            self.assertEqual(self.m._serve_once(5), 1)
        self.assertTrue(any("unexpected" in line for line in self.logs), self.logs)

    def test_a_ledger_it_cannot_own_is_said(self):
        self.m._req = FakeRelay()
        with mock.patch.object(self.m, "_ATTEMPTS", mock.Mock(take_ownership=lambda: False)):
            self.m._serve_once(4)
        self.assertTrue(any("ownership not taken" in line for line in self.logs), self.logs)

    def test_main_in_once_mode_runs_one_pass_after_taking_the_locks(self):
        self.m._req = FakeRelay([served()])
        self.addCleanup(self.m._release_singleton)
        self.assertIsNone(self.m.main())
        self.assertTrue((self.base / "tasks" / f"{TID}.txt").is_file())

    def test_a_starting_bridge_waits_for_a_live_pass_then_goes_on(self):
        loop = load_bridge(self.base, once="")
        loop._log = self.logs.append
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        locks = self.base / "state" / "locks"
        locks.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        (locks / f"{loop._LOCK_ROLE}.lock").write_text(json.dumps(
            {"role": loop._LOCK_ROLE, "pid": holder.pid, "host": workspace_lock._host_label(),
             "workspace": str(self.base), "acquired_at": now, "heartbeat_at": now,
             "schema_version": workspace_lock.SCHEMA_VERSION, loop.HOOK_PASS_DECLARE: True}))
        self.assertTrue(loop._hook_pass_holds())
        start = time.monotonic()
        loop._await_hook_pass(0.5)
        self.assertGreaterEqual(time.monotonic() - start, 0.5)
        self.assertTrue(any("waiting for it" in line for line in self.logs))
        with mock.patch.object(workspace_lock, "read_holder", side_effect=OSError("unreadable")):
            self.assertFalse(loop._hook_pass_holds())
        once = load_bridge(self.base)
        start = time.monotonic()
        once._await_hook_pass(5)                 # a pass never waits on another
        self.assertLess(time.monotonic() - start, 0.5)

    def test_the_hooks_fetch_reports_a_missing_or_unrunnable_sparrow_and_never_raises(self):
        cfg = {"HOOK_FETCH": "1", "STATE_DIR": str(self.base / "state"), "AGENT_MXID": ha.AGENT}
        with mock.patch.object(hatch_cli, "_find_console_script", return_value=""):
            self.assertEqual(hook_fetch.fetch(cfg), hook_fetch.MISSING)

        def cannot(*a, **k):
            raise OSError("exec format error")
        with mock.patch.object(hatch_cli, "_find_console_script", return_value="/x/ag2-sparrow"):
            self.assertEqual(hook_fetch.fetch(cfg, run=cannot), hook_fetch.FAILED)
            self.assertEqual(hook_fetch.fetch(cfg, run=lambda argv, **k: subprocess.CompletedProcess(argv, 2)),
                             hook_fetch.FAILED)
        with mock.patch.object(hook_fetch, "fetch", side_effect=RuntimeError("bug")):
            self.assertEqual(hook_fetch.maybe_fetch(), hook_fetch.FAILED)

    def test_install_parses_the_hook_fetch_option(self):
        seen = {}
        with mock.patch.object(hatch_cli, "install", lambda args: seen.update(v=args.hook_fetch) or 0):
            for argv, want in ((["--hook-fetch"], True), (["--no-hook-fetch"], False), ([], None)):
                hatch_cli.main(["install", "--mxid", ha.AGENT, *argv])
                self.assertIs(seen["v"], want)

    def test_keepawake_edges(self):
        cfg = {"STATE_DIR": str(self.base / "state"), "GATEWAY_INSTANCE": "", "AGENT_MXID": ha.AGENT,
               "HOOK_FETCH": "1", "CRON_DIR": str(self.base / "cron")}
        self.assertEqual(keepalive.listener_label(cfg, time.time(), False), "down")
        with mock.patch.object(hatch_cli, "_find_console_script", return_value=""):
            self.assertFalse(keepalive._spawn_sparrow(cfg)[0])
        with mock.patch.object(keepalive, "quiesce_sparrow", return_value=(False, "refused", None)):
            self.assertEqual(keepalive._stop_wedged(cfg, 4242), (0, 1, keepalive.LISTENER_WEDGED))
        with mock.patch.object(keepalive, "quiesce_sparrow", return_value=(True, "stopped", "detached")), \
                mock.patch.object(keepalive, "restart_listener", return_value=(False, "no exe")):
            self.assertEqual(keepalive._stop_wedged(dict(cfg, HOOK_FETCH="0"), 4242),
                             (0, 1, keepalive.LISTENER_WEDGED))
        cron = Path(cfg["CRON_DIR"])
        cron.mkdir(parents=True)
        (cron / f"{keepalive.TASK}.md").write_text("x")
        with mock.patch.object(keepalive, "wedged_holder", return_value=4242):
            row = keepalive.health_row(cfg, self.base / "log", time.time())
        self.assertEqual(row["reason"], keepalive.LISTENER_WEDGED)


def read_until(stream, marker, lines=50):
    """True once a line of `stream` is `marker`; the bridge logs its own lines to stdout first."""
    for _ in range(lines):
        line = stream.readline()
        if not line:
            return False
        if line.strip() == marker:
            return True
    return False


def run_main_task_fields(test, extra):
    env = ha.py_env(test.home)
    env["SPARROW_HATCH_CONFIG"] = str(test.config)
    return ha.run_main(task_fields.main, ["--task-dir", str(test.tasks), "--result-dir", str(test.results),
                                          *extra], env)


if __name__ == "__main__":
    unittest.main()
