"""Hook-driven fetch (prototype, HOOK_FETCH=1): the Hatch hook runs one bounded Sparrow pass.

Covers the pass itself (fetch, write, ack, outbound), no double serving, the locks a live bridge
holds and the race with a bridge starting mid-pass, the time bounds against a slow or down relay,
and that with the flag off nothing changes. Run:
    python3 packages/ag2-sparrow/tests/test_hatch_hook_fetch.py
"""
import contextlib
import importlib
import io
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
from ag2_sparrow import send_allowlist, workspace_lock
from ag2_sparrow.adapters.hatch import cli as hatch_cli, hook_fetch, keepalive, liveness, task_fields

TID = "task-1784700000001"
# The hook script as shipped before hook fetch: the flag changes no byte of it. A deliberate
# later change to the script updates this.
SHIPPED_HOOK_SHA256 = "9bbab72abcb7ac0e7c261c03307279829e5ad80c243b5e99df8e1230eae82465"
HOOK_TIMEOUT_S = json.loads((ha.HATCH / "hook-definition.json").read_text())["script_timeout_secs"]
# The hook's `timeout -k 1 12` around task_fields, where the fetch runs.
TASK_FIELDS_STEP_S = 12


def served(tid=TID):
    return {"id": tid, "task": "hi", "access_tier": "owner", "source": "ag2space",
            "channel_id": "!r:x", "source_room_id": "!r:x", "source_message_id": f"$e-{tid}",
            "user_id": "@bob:x"}


def bridge_env(base: Path, once: str = "5", url: str = "https://gw.example/relay") -> dict:
    env = dict(AGENT_CONNECT_TASK_DIR=str(base / "tasks"), AGENT_CONNECT_RESULT_DIR=str(base / "results"),
               AGENT_CONNECT_STATE_DIR=str(base / "state"), REMOTE_TASK_URL=url,
               REMOTE_TASK_TOKEN="dummy-secret")
    if once:
        env["REMOTE_TASK_ONCE_S"] = once
    return env


def load_bridge(base: Path, once: str = "5", url: str = "https://gw.example/relay"):
    for k in ("REMOTE_TASK_ONCE_S",):
        os.environ.pop(k, None)
    os.environ.update(bridge_env(base, once, url))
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


AGENT, OWNER, DM = "@agent:x", "@bob:x", "!dm:x"
BLOCK_PAGE = b"<!DOCTYPE html><title>Attention Required! | Cloudflare</title>"


def answer(code, body):
    return urllib.error.HTTPError("https://gw.example/relay", code, "x", {"CF-RAY": "8f2c1a9b7d3e4f50-LAX"}, io.BytesIO(body))


class AnswersOverPasses(unittest.TestCase):
    """Each pass is a process of its own: only what is on disk is there in the next."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)
        env = mock.patch.dict(os.environ, {"AGENT_MXID": AGENT})
        env.start()
        self.addCleanup(env.stop)
        self.calls, self.now, self.trouble, self.members = [], time.time(), None, [AGENT, OWNER]
        self.sent = {"/v1/results": [], "/media": [], "message": []}
        (self.base / "results").mkdir()

    def relay(self, method, path, body=None, **_k):
        self.calls.append(path)
        kind = next((k for k in self.sent if path.endswith(k)), (body or {}).get("op"))
        if self.trouble and kind in self.sent and self.trouble(kind, body):
            raise self.trouble(kind, body)
        if kind in self.sent:
            self.sent[kind].append(body)
        if path.startswith("/v1/tasks?"):
            first = not any(self.base.glob("tasks/**/*.txt"))
            return {"tasks": [served()] if first else []}
        if path == "/v1/agents":
            return {"agents": [{"id": AGENT, "owner": OWNER, "owner_dm_room": DM}]}
        if kind == "members":
            return {"members": [{"user_id": m} for m in self.members]}
        return {"ok": True, "event_id": f"$e{len(self.calls)}"}

    def passes(self, n, apart=20.0):
        for _ in range(n):
            m = load_bridge(self.base)
            m._req, self.m = self.relay, m
            m._project_hitl = lambda **_k: None         # it reads the registry on each pass, for the cards
            for lane in ("result", "file", "proactive"):
                m._delivery_core(lane).backend.clock = lambda: self.now
            self.assertTrue(m._acquire_singleton())
            m._serve_once(5)
            m._release_singleton()
            self.now += apart
            time.sleep(1.05)                    # the poll's stamp is in whole seconds

    def write(self, body):
        (self.base / "results" / f"{TID}.txt").write_text(body)

    def test_an_answer_a_filter_blocks_is_replaced_by_the_line(self):
        self.trouble = lambda kind, body: (answer(403, BLOCK_PAGE) if kind == "/v1/results"
                                           and "curl" in body["body"] else None)
        self.passes(1)
        self.write("Run: curl example.org")
        self.passes(6)
        self.assertEqual([b["body"] for b in self.sent["/v1/results"]], [self.m.BLOCKED_LINE])
        self.assertLessEqual(self.calls.count("/v1/results"), 5)

    def test_a_file_waits_for_a_connection_and_goes_out_once_with_its_text(self):
        plan = self.base / "plan.txt"
        plan.write_text("the plan")
        self.trouble = lambda kind, _b: urllib.error.URLError(ConnectionRefusedError()) if kind == "/media" else None
        self.passes(1)
        self.write(f"Here it is\n[file: {plan}]")
        with mock.patch.object(send_allowlist, "_EXTRA_ROOTS", [str(self.base.resolve())]):
            self.passes(3)
            self.assertEqual(self.sent["/v1/results"], [])
            self.trouble = None
            self.passes(4, apart=60.0)
        self.assertEqual((len(self.sent["/media"]), [b["body"] for b in self.sent["/v1/results"]]), (1, ["Here it is"]))

    def test_a_lost_answer_is_told_although_no_record_named_the_owner_before(self):
        self.trouble = lambda kind, _b: answer(400, b'{"error": "refused"}') if kind == "/v1/results" else None
        self.passes(1)
        self.write("The plan is A.")
        self.passes(4)
        (notice,) = self.sent["message"]
        self.assertEqual(notice["room_id"], DM)
        self.assertIn("I couldn't get one of my answers", notice["body"])

    def test_with_no_private_owner_dm_nothing_is_told_and_the_owner_is_asked_for_seldom(self):
        self.members.append("@third:x")
        self.trouble = lambda kind, _b: answer(400, b'{"error": "refused"}') if kind == "/v1/results" else None
        self.passes(1)
        self.write("The plan is A.")
        self.passes(8)
        self.assertEqual(self.sent["message"], [])
        self.assertLessEqual(self.calls.count("/v1/agents"), 2)
        with mock.patch.object(self.m, "refresh_routing", side_effect=OSError("x")), \
                mock.patch.object(self.m, "_PASS_ROUTING_STAMP", self.base / "none"):
            self.write("Another answer.")
            self.m._pass_routing({TID}, time.monotonic() + 5)   # isolated, like every step of a pass

    def test_a_block_page_on_the_poll_is_no_refused_sign_in(self):
        for page, refused in ((BLOCK_PAGE, False), (b'{"error": "unauthorized"}', True)):
            m = load_bridge(self.base)
            m._req = mock.Mock(side_effect=answer(403, page))
            m._serve_once(5)
            self.assertIs(json.loads(m.GATEWAY_STATUS_FILE.read_text())["auth_rejected"], refused)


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
        status = self.pass_status()
        if status is not None:            # without an identity key on this host the pass stands down
            self.assertIsNone(status.get("last_ok_ts"), "a held poll is no successful poll")
            self.assertIs(status["connected"], False)

    def pass_status(self):
        path = self.sparrow_state / "gateway-status.json"
        return json.loads(path.read_text()) if path.exists() else None

    def test_a_relay_that_is_down_leaves_the_hook_quiet_and_quick(self):
        r, took = self.run_with_relay(accept=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(took, hook_fetch.FETCH_HARD_S)
        self.assertNotIn("WAKE", self.events_list())
        status = self.pass_status()
        self.assertTrue(status is None or status["connected"] is False)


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

    def hold_lock(self, pid, **extra):
        locks = self.state.parent / "state" / "locks"
        locks.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        (locks / "gateway-bridge.lock").write_text(json.dumps(
            {"role": "gateway-bridge", "pid": pid, "host": workspace_lock._host_label(),
             "workspace": str(self.base), "acquired_at": now, "heartbeat_at": now,
             "schema_version": workspace_lock.SCHEMA_VERSION, **extra}))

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

    def test_a_live_pid_now_running_another_process_is_no_holder_and_the_pass_runs(self):
        start = workspace_lock.proc_start(self.holder.pid)
        self.assertTrue(start, "this host reads process start times")
        boot, _, when = start.rpartition(":")
        self.hold_lock(self.holder.pid, proc_start=f"{boot}:{float(when) - 1000:.6f}")
        self.status(self.holder.pid, connected=False, last_ok_age=10_000)
        snap = liveness.snapshot(self.cfg)
        self.assertIsNone(snap["pid"])
        self.assertFalse(liveness.wedged(snap, time.time()))
        out, spawned = self.fetch()
        self.assertEqual((out, len(spawned)), (hook_fetch.RAN, 1))
        self.hold_lock(self.holder.pid, proc_start=start)       # the same process still holds it
        self.assertEqual(self.fetch(), (hook_fetch.WEDGED, []))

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
_holds = m._hook_pass_holds
def holds():
    held = _holds()
    if held and not getattr(holds, "said", False):
        holds.said = True
        print("blocked", flush=True)
    return held
m._hook_pass_holds = holds
print("waiting", flush=True)
t = time.monotonic()
assert m._take_locks(20), "the bridge could not take the locks after the pass"
took = time.monotonic() - t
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
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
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
            bridge["blocked"] = read_until(bridge["proc"].stdout, "blocked")   # it found the pass's lock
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
        out, err = bridge["proc"].communicate(timeout=30)
        self.assertEqual(bridge["proc"].returncode, 0, err)
        reports = [ln for ln in out.splitlines() if ln.startswith("{")]
        self.assertTrue(reports, f"the bridge printed no report\nstdout: {out}\nstderr: {err}")
        report = json.loads(reports[-1])
        self.assertTrue(bridge["blocked"], "the bridge saw the pass holding the lock")
        self.assertIsNone(bridge["early"], "the bridge must not run past the lock while the pass holds it")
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
        self.addCleanup(m._release_singleton)
        start = time.monotonic()
        self.assertTrue(m._take_locks())      # no pass holds anything: taken at once
        self.assertLess(time.monotonic() - start, 1)


WEDGED_HOLDER = """
import json, os, signal, sys, time
from ag2_sparrow import remote_gateway_bridge as m, workspace_lock
linger, error, tid = float(sys.argv[1]), sys.argv[2], sys.argv[3]
assert m._acquire_singleton()


def term(*_):
    time.sleep(linger)                    # still alive, still holding, for a while after SIGTERM
    open(os.environ["HOLDER_EXITING"], "w").close()
    go = os.environ.get("HOLDER_MAY_EXIT")
    while go and not os.path.exists(go):  # still holding, until the test says its last probe is over
        time.sleep(0.01)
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

    def holder(self, linger=0.0, error="network: connection reset", age=keepalive.WEDGED_AFTER_S + 60, may_exit=None):
        self.exiting = self.base / f"exiting-{time.monotonic_ns()}"
        env = dict(ha.py_env(self.base), **bridge_env(self.base, once=""), HOLDER_EXITING=str(self.exiting))
        if may_exit:
            env["HOLDER_MAY_EXIT"] = str(may_exit)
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
        may_exit = self.base / "may-exit"
        proc = self.holder(linger=1.5, may_exit=may_exit)
        self.assertEqual(keepalive.wedged_holder(self.cfg, time.time()), proc.pid)
        m = load_bridge(self.base)
        self.addCleanup(m._release_singleton)
        out = {}
        stopper = threading.Thread(target=lambda: out.update(r=keepalive._keep_listener(self.cfg, time.time())))
        stopper.start()
        overlaps, probes = [], 0
        # Probe only while the holder waits for `may_exit`: a probe that took the freed lock would
        # read to keepalive as a new holder.
        while stopper.is_alive() and not self.exiting.exists():
            state = hook_fetch.bridge_state(self.cfg)
            got = m._acquire_singleton()
            if got or state == hook_fetch.NONE:
                overlaps.append((state, got))
            if got:
                m._release_singleton()
            probes += 1
            time.sleep(0.05)
        self.assertTrue(self.exiting.exists(), "the holder ended without its own exit")
        may_exit.touch()
        stopper.join()
        self.assertEqual(overlaps, [], "a pass could poll beside the holder")
        self.assertGreater(probes, 0, "the holder was never probed while it was stopping")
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

    def test_flag_off_keepawake_is_unchanged(self):
        """Through keepawake's entry point: a wedged-looking holder is not stopped and reads as
        before, and a down listener whose token was refused is restarted as before."""
        self.cfg["HOOK_FETCH"] = "0"
        log = self.base / "keepalive.log"
        proc = self.holder()
        with mock.patch.object(keepalive, "restart_listener", return_value=(True, "started")) as restart, \
                mock.patch.object(keepalive, "stop_proven") as stop:
            rc = keepalive.keepawake(self.cfg, log)
        stop.assert_not_called()
        restart.assert_not_called()
        self.assertIsNone(proc.returncode)
        line = log.read_text().splitlines()[-1]
        self.assertIn("listener=up-not-connected", line)
        self.assertNotIn("wedged", line)
        proc.kill()
        proc.wait()
        status = self.state / "gateway-status.json"
        status.write_text(json.dumps({"pid": proc.pid, "connected": False, "ts": int(time.time()) - 600,
                                      "error": "auth rejected HTTP 401", "auth_rejected": True}))
        with mock.patch.object(keepalive, "restart_listener", return_value=(True, "started")) as restart:
            keepalive.keepawake(self.cfg, log)
        restart.assert_called_once()
        line = log.read_text().splitlines()[-1]
        self.assertIn("listener=down restarted=1", line)
        self.assertNotIn("token-rejected", line)
        self.assertIn(rc, (0, 1))

    def test_a_healthy_successor_between_the_decision_and_the_stop_is_left_alone(self):
        wedged_one = self.holder()
        now = time.time()
        judged = liveness.snapshot(self.cfg)
        self.assertTrue(liveness.wedged(judged, now))
        wedged_one.kill()
        time.sleep(0.3)
        successor = self.holder(age=0)            # a fresh generation took the lock and polls
        with mock.patch.object(keepalive, "stop_proven") as stop:
            self.assertEqual(keepalive._stop_wedged(self.cfg, judged, now), (0, 0, keepalive.LISTENER_WEDGED))
        stop.assert_not_called()
        self.assertIsNone(successor.returncode)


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
    test_flag_off_keepawake_is_unchanged = None
    test_a_healthy_successor_between_the_decision_and_the_stop_is_left_alone = None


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

    def test_the_outbound_drain_runs_inline_before_the_save(self):
        order = []
        with mock.patch.object(self.m, "_outbound_cycle", lambda *a: order.append("outbound")), \
                mock.patch.object(self.m, "_save_inflight", lambda inflight: order.append("save") or True):
            self.m._req = FakeRelay()
            self.m._serve_once(4)
        self.assertEqual(order[-2:], ["outbound", "save"])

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

    def owned_identity(self):
        """A per-install key and an identity in temp dirs, so the identity lock can really be held."""
        key = self.base / "cfg" / "binding.key"
        patch = mock.patch.object(self.m.gateway_instance, "binding_key_path", lambda: key)
        patch.start()
        self.addCleanup(patch.stop)
        self.m.gateway_instance._binding_key(create=True)
        env = mock.patch.dict(os.environ, {"AGENT_MXID": ha.AGENT})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(lambda: self.m.identity_lock.release(self.m._IDENTITY_LOCK["name"]))
        self.addCleanup(self.m._IDENTITY_LOCK.update, name="")

    def test_main_in_once_mode_runs_one_pass_once_it_holds_both_locks(self):
        self.owned_identity()
        self.m._req = FakeRelay([served()])
        self.addCleanup(self.m._release_singleton)
        self.assertIsNone(self.m.main())
        self.assertTrue(self.m._IDENTITY_LOCK["name"])
        self.assertTrue((self.base / "tasks" / f"{TID}.txt").is_file())

    def test_a_pass_without_both_locks_proven_stands_down_and_never_polls(self):
        relay = FakeRelay([served()])
        self.m._req = relay
        self.addCleanup(self.m._release_singleton)
        for why in ("no identity", "lock error", "kill switch"):
            with self.subTest(why), contextlib.ExitStack() as stack:
                if why == "lock error":
                    self.owned_identity()
                    stack.enter_context(mock.patch.object(self.m.identity_lock, "take",
                                                          side_effect=RuntimeError("x")))
                if why == "kill switch":
                    stack.enter_context(mock.patch.dict(os.environ, {"SUTANDO_BRIDGE_LOCK": "0"}))
                with self.assertRaises(SystemExit) as cm:
                    self.m.main()
                self.assertEqual(cm.exception.code, self.m.STAND_DOWN_EXIT_CODE)
                self.m._release_singleton()
        self.assertEqual([c for c in relay.calls if c[1].startswith("/v1/tasks")], [], "it never polled")
        self.assertFalse((self.base / "tasks" / f"{TID}.txt").exists())

    def test_the_identity_lock_is_released_before_the_poller_lock(self):
        order = []
        self.m._IDENTITY_LOCK["name"] = "bridge-identity.x"
        self.addCleanup(self.m._IDENTITY_LOCK.update, name="")
        with mock.patch.object(self.m.identity_lock, "release", lambda name: order.append("identity")), \
                mock.patch.object(self.m, "_ws_release", lambda *a: order.append("poller")):
            self.m._release_singleton()
        self.assertEqual(order, ["identity", "poller"])

    def test_a_starting_bridge_waits_for_a_live_pass_on_either_lock_then_takes_both(self):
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
        reaper = threading.Timer(0.6, lambda: (holder.kill(), holder.wait()))
        reaper.start()
        self.addCleanup(reaper.cancel)
        self.addCleanup(loop._release_singleton)
        start = time.monotonic()
        self.assertTrue(loop._take_locks(5))
        self.assertGreaterEqual(time.monotonic() - start, 0.5)
        self.assertTrue(any("waiting for it" in line for line in self.logs))
        with mock.patch.object(workspace_lock, "read_holder", side_effect=OSError("unreadable")):
            self.assertFalse(loop._hook_pass_holds())
        once = load_bridge(self.base)
        with mock.patch.object(once, "_acquire_singleton", return_value=False):
            start = time.monotonic()
            self.assertFalse(once._take_locks(5))       # a pass never waits on another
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
        with mock.patch.object(keepalive, "_unit_owner", return_value="ours"):
            self.assertEqual(keepalive._stop_wedged(cfg, {"pid": 4242, "record": {}}, time.time()),
                             (0, 1, keepalive.LISTENER_WEDGED))
        cron = Path(cfg["CRON_DIR"])
        cron.mkdir(parents=True)
        (cron / f"{keepalive.TASK}.md").write_text("x")
        with mock.patch.object(keepalive, "wedged_holder", return_value=4242):
            row = keepalive.health_row(cfg, self.base / "log", time.time())
        self.assertEqual(row["reason"], keepalive.LISTENER_WEDGED)


def hung_relay(test) -> str:
    """A local relay that accepts every connection and never answers; its base URL."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    held = []

    def accept():
        try:
            while True:
                held.append(srv.accept()[0])
        except OSError:
            pass
    threading.Thread(target=accept, daemon=True).start()
    test.addCleanup(lambda: [c.close() for c in held + [srv]])
    return f"http://127.0.0.1:{srv.getsockname()[1]}/relay"


def load_bridge_at(base: Path, url: str, once: str = "5"):
    m = load_bridge(base, once, url)
    os.environ["REMOTE_TASK_URL"] = "https://gw.example/relay"
    return m


class Budget(unittest.TestCase):
    """Every step before the outbound drain ends by the pass's intake deadline."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)

    def test_a_held_ack_first_task_against_a_hung_relay_cannot_hold_the_pass(self):
        url = hung_relay(self)
        m = load_bridge_at(self.base, url)
        self.assertEqual(m.URL, url)
        real_req = m._req

        def ack_hangs(method, path, body=None, **k):
            if method == "GET" and path.startswith("/v1/tasks?"):
                return {"tasks": [dict(served(), ack_first=True)]}
            raise TimeoutError("ack read timed out")
        m._req = ack_hangs
        m._serve_once(4)
        self.assertIn(TID, m._load_held() or {}, "staged until its ack is accepted")
        m._req = real_req                          # the real client, against the hung relay
        saved = []
        real_save = m._save_inflight
        m._save_inflight = lambda inflight: saved.append(set(inflight)) or real_save(inflight)
        with mock.patch.object(m, "_outbound_cycle", lambda *a: None):
            start = time.monotonic()
            m._serve_once(4)
            took = time.monotonic() - start
        self.assertLess(took, 4 - m.ONCE_SAVE_RESERVE_S + 0.5,
                        "the held ack and the poll end with the intake, the heartbeat before the save reserve")
        self.assertTrue(saved, "the pass reached its save")

    def test_a_slow_media_download_ends_with_the_intake_and_the_task_is_written_and_acked_once(self):
        url = hung_relay(self)
        m = load_bridge_at(self.base, url)
        fetched = []
        real_download = m._download_bytes
        m._download_bytes = lambda *a, **k: fetched.append(a[0]) or real_download(*a, **k)
        media = f"[{m.MEDIA_MARKER_TAG}:{url}/v1/media/example.org/abc123 name=photo.png]"
        relay = FakeRelay([dict(served(), task=f"look {media}")])
        m._req = relay
        with mock.patch.object(m, "_outbound_cycle", lambda *a: None):
            start = time.monotonic()
            self.assertEqual(m._serve_once(4), 0)
            took = time.monotonic() - start
        self.assertLess(took, 4 - m.ONCE_DRAIN_RESERVE_S + 1.0)
        task = self.base / "tasks" / f"{TID}.txt"
        self.assertTrue(task.is_file(), "written with its marker left, never dropped")
        self.assertIn(media, task.read_text())
        self.assertEqual(len(fetched), 1, "the download was really tried, against the hung relay")
        line = next(ln for ln in task.read_text().splitlines() if ln.startswith("task:"))
        self.assertIn(media, line)
        self.assertIn("Note: an attachment named \"photo.png\" couldn't be downloaded in time; ask the sender to "
                      "resend it if you need it.", line, "in the task text the worker reads")
        self.assertEqual([b["id"] for b in relay.posts("/ack")], [TID])
        m._serve_once(4)
        self.assertEqual(len(relay.posts("/ack")), 1, "acked, so the broker does not serve it again")

    def test_the_cut_attachment_note(self):
        m = load_bridge(self.base)
        self.assertEqual(m._cut_media_note(""), "Note: an attachment couldn't be downloaded in time; "
                                                "ask the sender to resend it if you need it.")
        self.assertEqual(m._cut_media_note('a" b.png'), 'Note: an attachment named "a\\" b.png" couldn\'t be '
                                                       "downloaded in time; ask the sender to resend it if you need it.")
        marker = f"[{m.MEDIA_MARKER_TAG}:https://gw.example/relay/v1/media/example.org/abc123]"

        def slow(*a, **k):
            raise TimeoutError("read timed out")
        with mock.patch.object(m, "_download_bytes", slow):
            self.assertEqual(m._maybe_fetch_media(f"look {marker}"), f"look {marker}\n\n" + m._cut_media_note("", "couldn't be downloaded"),
                             "a long-running bridge has no deadline of its own to name")
            m._PASS.update(media_deadline=time.monotonic() + 5)
            self.addCleanup(m._PASS.update, media_deadline=None)
            out = m._maybe_fetch_media(f"look {marker}")
        self.assertTrue(out.startswith(f"look {marker}"))
        self.assertTrue(out.endswith(m._cut_media_note("")))
        with mock.patch.object(m, "_download_bytes",
                               side_effect=urllib.error.URLError(ConnectionRefusedError(61, "refused"))):
            self.assertEqual(m._maybe_fetch_media(f"look {marker}"), f"look {marker}\n\n" + m._cut_media_note("", "couldn't be downloaded"),
                             "only a cut-off download is said to have run out of time")

    def test_a_timed_out_poll_keeps_the_last_good_poll_and_an_answer_advances_it(self):
        m = load_bridge(self.base)

        def timed_out(method, path, body=None, **k):
            raise TimeoutError("held")                # nothing answers, the heartbeat neither
        status = lambda: json.loads(m.GATEWAY_STATUS_FILE.read_text())  # noqa: E731
        m._req = timed_out
        m._serve_once(4)
        self.assertEqual((status()["connected"], status()["last_ok_ts"]), (False, None))
        m._req = FakeRelay()                       # an actual empty answer
        m._serve_once(4)
        answered = status()["last_ok_ts"]
        self.assertIsNotNone(answered)
        self.assertIs(status()["connected"], True)
        m._req = timed_out
        m._touch(m._PASS_ANSWERED_STAMP)           # another request was answered just now
        m._serve_once(4)
        self.assertEqual((status()["connected"], status()["last_ok_ts"]), (True, answered))
        os.utime(m._PASS_ANSWERED_STAMP, (1, 1))
        m._serve_once(4)
        self.assertEqual((status()["connected"], status()["last_ok_ts"]), (False, answered))

    def test_a_refused_token_is_a_status_field(self):
        m = load_bridge(self.base)
        m._emit_gateway_status(False, error=f"{m.AUTH_REJECTED} HTTP 403")
        self.assertIs(json.loads(m.GATEWAY_STATUS_FILE.read_text())["auth_rejected"], True)
        m._emit_gateway_status(False, error="network: reset")
        self.assertIs(json.loads(m.GATEWAY_STATUS_FILE.read_text())["auth_rejected"], False)


BLOCKED_OUTBOUND_SUCCESSOR = """
import json, sys, time
from ag2_sparrow import remote_gateway_bridge as m
print("waiting", flush=True)
t = time.monotonic()
assert m._take_locks(20)
print(json.dumps({"waited": time.monotonic() - t, "inflight": sorted(m._load_inflight())}), flush=True)
m._release_singleton()
"""


def trickle_server(test, every_s: float = 0.1, piece: bytes = b"x" * 50) -> str:
    """A local server that answers any GET with a 10 MB Content-Length and then `piece` every
    `every_s`: each read finishes well inside any socket timeout, the whole download never does."""
    import http.server

    class Trickle(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", str(10 * 1024 * 1024))
            self.end_headers()
            try:
                while True:
                    self.wfile.write(piece)
                    self.wfile.flush()
                    time.sleep(every_s)
            except OSError:
                pass

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Trickle)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    test.addCleanup(srv.server_close)
    test.addCleanup(srv.shutdown)
    return f"http://127.0.0.1:{srv.server_address[1]}/relay"


class WholeDownload(unittest.TestCase):
    """The pass's deadline bounds the whole media download, not each read."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)

    def test_a_trickling_download_is_cut_at_the_deadline_and_the_task_still_goes_through(self):
        url = trickle_server(self)
        m = load_bridge_at(self.base, url)
        media = f"[{m.MEDIA_MARKER_TAG}:{url}/v1/media/example.org/abc123 name=clip.mp4]"
        relay = FakeRelay([dict(served(), task=f"see {media}")])
        m._req = relay
        with mock.patch.object(m, "_outbound_cycle", lambda *a: None):
            start = time.monotonic()
            self.assertEqual(m._serve_once(4), 0)
            took = time.monotonic() - start
        self.assertLess(took, 4 - m.ONCE_DRAIN_RESERVE_S + 0.75, "cut at the media deadline, not at the 30 s timeout")
        line = next(ln for ln in (self.base / "tasks" / f"{TID}.txt").read_text().splitlines()
                    if ln.startswith("task:"))
        self.assertIn(media, line)
        self.assertIn("Note: an attachment named \"clip.mp4\" couldn't be downloaded in time", line)
        self.assertEqual([b["id"] for b in relay.posts("/ack")], [TID])

    def test_the_shared_body_reader_takes_a_size_limit(self):
        m = load_bridge(self.base)

        class Slow:
            def read1(self, n):
                time.sleep(0.1)
                return b"y" * 10
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            m._read_by(Slow(), time.monotonic() + 0.35, limit=10_000_000)
        self.assertLess(time.monotonic() - start, 0.6)
        self.assertEqual(len(m._read_by(Slow(), time.monotonic() + 5, limit=25)), 30, "stops once past the cap")


class DownloadBy(unittest.TestCase):
    def test_a_redirect_or_a_refused_connection_is_a_failure_not_a_cut(self):
        import http.server
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        m = load_bridge(base)

        class Moved(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(302)
                self.send_header("Location", "http://elsewhere.invalid/")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Moved)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **kw):
                return None
        end = time.monotonic() + 5
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/m", method="GET")
        with self.assertRaises((ValueError, urllib.error.HTTPError)):
            m._download_by(req, NoRedirect, 5, end, 100)
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        with self.assertRaises(urllib.error.URLError) as cm:
            m._download_by(urllib.request.Request(f"http://127.0.0.1:{port}/m"), NoRedirect, 5, end, 100)
        self.assertNotIsInstance(cm.exception, TimeoutError)


class OutboundDeadline(unittest.TestCase):
    """Past the pass's budget the drain starts no new send; the rest waits for the next pass."""

    def test_a_reply_not_started_by_the_deadline_waits_for_the_next_pass(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        m = load_bridge(base)
        tids = [f"task-178470000000{n}" for n in range(1, 5)]
        relay = FakeRelay([served(t) for t in tids])
        m._req = relay
        m._serve_once(5)
        (base / "results").mkdir(exist_ok=True)
        for tid in tids:
            (base / "results" / f"{tid}.txt").write_text(f"reply {tid[-1]}")
        starts = []

        def slow(method, path, body=None, **k):
            if path == "/v1/results":
                starts.append(time.monotonic())
                time.sleep(1.0)
            return relay(method, path, body, **k)
        m._req = slow
        begin = time.monotonic()
        m._serve_once(2.6)
        took = time.monotonic() - begin
        self.assertTrue(starts and all(t - begin < 2.6 for t in starts), "every send started inside the budget")
        self.assertLess(len(starts), len(tids), "the rest stayed queued")
        self.assertLess(took, 2.6 + 1.0 + 0.5, "at most the send in progress runs past the budget")
        self.assertEqual([t.name for t in threading.enumerate() if t.name.startswith("result-")], [],
                         "no delivery of the pass outlives it")
        m._req = relay
        for _ in range(3):
            m._serve_once(5)
        self.assertEqual(sorted(b["body"] for b in relay.posts("/v1/results")),
                         [f"reply {n}" for n in range(1, 5)], "each reply once")

    def test_proactive_files_are_checked_one_by_one(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        m = load_bridge(base)
        (base / "results").mkdir(exist_ok=True)
        for n in (1, 2, 3):
            (base / "results" / f"proactive-{n}.txt").write_text(f"nudge {n}\n")
        peeked = []
        end = time.monotonic() + 0.3

        def route(text):
            peeked.append(text.strip())
            time.sleep(0.25)                  # a slow send per file, as on a slow relay
            return ("foreign", None, text)    # left in place, never claimed, so nothing parks
        m._PASS["outbound_deadline"] = end
        self.addCleanup(m._PASS.update, outbound_deadline=None)
        with mock.patch.object(m, "_proactive_route", route), mock.patch.object(m, "_lane_identity", lambda: ""):
            m._post_proactive()
        self.assertEqual(peeked, ["nudge 1", "nudge 2"], "no file is taken once the budget is spent")
        self.assertEqual(sorted(p.name for p in (base / "results").glob("proactive-*.txt")),
                         ["proactive-1.txt", "proactive-2.txt", "proactive-3.txt"], "the rest stays for the next pass")

    def test_a_proactive_file_whose_preparation_outlasts_the_budget_is_not_sent(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        m = load_bridge(base)
        (base / "results").mkdir(exist_ok=True)
        f = base / "results" / "proactive-1.txt"
        f.write_text("[channel: !room:example.org]\nnudge\n")
        clock = [1000.0]
        m._PASS["outbound_deadline"] = 1005.0
        self.addCleanup(m._PASS.update, outbound_deadline=None)
        sent = []

        def prepare(*a, **k):
            clock[0] = 1010.0                     # its preparation runs past the budget
            return "!room:example.org"
        with mock.patch.object(m.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(m, "_lane_identity", lambda: ""), \
                mock.patch.object(m, "_room_is_deliverable_here", lambda room: True), \
                mock.patch.object(m, "_own_homeserver", lambda: "example.org"), \
                mock.patch.object(m, "resolve_destination", prepare), \
                mock.patch.object(m, "_guard_proactive_for_room", lambda name, text, body, room: (body, False)), \
                mock.patch.object(m, "_send_proactive", lambda *a, **k: sent.append(a)):
            m._post_proactive()
        self.assertEqual(clock[0], 1010.0, "it reached the send, past every gate")
        self.assertEqual(sent, [])
        self.assertTrue(f.exists(), "handed back under its own name, queued for the next pass")
        clock[0] = 1000.0
        with mock.patch.object(m.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(m, "_lane_identity", lambda: ""), \
                mock.patch.object(m, "_room_is_deliverable_here", lambda room: True), \
                mock.patch.object(m, "_own_homeserver", lambda: "example.org"), \
                mock.patch.object(m, "resolve_destination", lambda *a, **k: "!room:example.org"), \
                mock.patch.object(m, "_guard_proactive_for_room", lambda name, text, body, room: (body, False)), \
                mock.patch.object(m, "_send_proactive", lambda *a, **k: sent.append(a)):
            m._post_proactive()
        self.assertEqual(len(sent), 1, "inside the budget it is sent")

    def test_nothing_new_starts_once_the_budget_is_spent(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        m = load_bridge(base)
        calls = []
        m._PASS["outbound_deadline"] = time.monotonic() - 1
        self.addCleanup(m._PASS.update, outbound_deadline=None)
        with mock.patch.multiple(m, _post_proactive=lambda: calls.append("p"),
                                 _project_hitl=lambda **k: calls.append("h"),
                                 _retry_pending_acks=lambda inflight: calls.append("a")):
            m._outbound_cycle({"task-1784700000001"}, {})
        self.assertEqual(calls, [])
        released = []
        sent = []
        with mock.patch.object(m, "_release_unsent", released.extend), \
                mock.patch.object(m, "_delivery_worker", lambda *a: sent.append(a[0])):
            th = m._start_delivery([("task-a", None, "", None), ("task-b", None, "", None)], set())
            th.join(5)
        self.assertEqual([i[0] for i in released], ["task-a", "task-b"], "nothing starts once spent")
        self.assertEqual(sent, [])


KILLED_IN_OUTBOUND = """
import json, sys, time
from pathlib import Path
from ag2_sparrow import remote_gateway_bridge as m
tid = sys.argv[1]
results = Path(sys.argv[2])
task = {"id": tid, "task": "hi", "access_tier": "owner", "source": "ag2space", "channel_id": "!r:x",
        "source_room_id": "!r:x", "source_message_id": "$e", "user_id": "@bob:x"}
served = [task]


def req(method, path, body=None, **k):
    if method == "GET" and path.startswith("/v1/tasks?"):
        out, served[:] = list(served), []
        return {"tasks": out}
    if path == "/v1/results":
        print("blocked", flush=True)
        time.sleep(120)                 # the send never ends; the hook's hard bound ends the process
    return {"ok": True}


m._req = req
assert m._acquire_singleton()
real_poll = m._receive_round


def receive(tasks):
    out = real_poll(tasks)
    if tasks:                           # the task arrives in the very pass whose drain then blocks
        results.mkdir(parents=True, exist_ok=True)
        (results / (tid + ".txt")).write_text("hello back")
    return out


m._receive_round = receive
m._serve_once(5)
"""


class HardStopInOutbound(unittest.TestCase):
    """A pass killed in its outbound drain before its final save: the next pass recovers from the
    checkpoint taken before the drain and delivers the reply once."""

    def test_a_pass_killed_mid_send_is_recovered_by_the_next(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        env = dict(ha.py_env(base), **bridge_env(base))
        proc = subprocess.Popen([sys.executable, "-c", KILLED_IN_OUTBOUND, TID, str(base / "results")], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertTrue(read_until(proc.stdout, "blocked"))
        proc.kill()                              # as subprocess.run's timeout does at FETCH_HARD_S
        proc.wait()
        m = load_bridge(base)
        self.assertIn(TID, m._load_inflight(), "the checkpoint before the drain kept the served task")
        self.addCleanup(m._release_singleton)
        self.assertTrue(m._acquire_singleton(), "a dead pass's lock is reaped")
        relay = FakeRelay()
        m._req = relay
        m._serve_once(5)
        self.assertEqual(relay.posts("/v1/results"), [], "the dead pass's claim waits out the reclaim window")
        later = time.time() + 301                # the outbox's dead-owner reclaim window, 300 s
        from ag2_sparrow import outbox
        with mock.patch.object(outbox.time, "time", lambda: later):
            for _ in range(2):
                m._serve_once(5)
        self.assertEqual([b["body"] for b in relay.posts("/v1/results")], ["hello back"])
        self.assertNotIn(TID, m._load_inflight())


KILLED_HOLDING_LOCKS = """
import sys, time
from pathlib import Path
from ag2_sparrow import remote_gateway_bridge as m, gateway_instance
key = Path(sys.argv[1])
gateway_instance.binding_key_path = lambda: key


def req(method, path, body=None, **k):
    if path.startswith("/v1/tasks?"):
        print("polling", flush=True)
        time.sleep(120)
    return {"ok": True}


m._req = req
m.main()
"""


class KilledHoldingLocks(unittest.TestCase):
    """A pass killed while it holds both locks: the next pass the hook launches, from a shell that
    carries another install's GATEWAY_INSTANCE, reaps this install's locks, proves it holds both and polls."""

    def test_the_next_pass_reaps_a_dead_passs_locks_and_polls(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        key = base / "cfg" / "binding.key"
        from ag2_sparrow import gateway_instance
        with mock.patch.object(gateway_instance, "binding_key_path", lambda: key):
            gateway_instance._binding_key(create=True)   # as a long-running bridge leaves it
        env = dict(ha.py_env(base), **bridge_env(base), AGENT_MXID=ha.AGENT)
        proc = subprocess.Popen([sys.executable, "-c", KILLED_HOLDING_LOCKS, str(key)], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertTrue(read_until(proc.stdout, "polling"))
        proc.kill()
        proc.wait()
        held = workspace_lock.read_holder("gateway-bridge", base)
        self.assertEqual(held["pid"], proc.pid, "the dead pass left its poller lock")
        cfg = {"HOOK_FETCH": "1", "STATE_DIR": str(base / "state"), "TASK_DIR": str(base / "tasks"),
               "RESULT_DIR": str(base / "results"), "AGENT_MXID": ha.AGENT, "GATEWAY_INSTANCE": ""}
        launched = {}
        with mock.patch.dict(os.environ, dict(bridge_env(base), GATEWAY_INSTANCE="dev")), \
                mock.patch.object(hatch_cli, "_find_console_script", return_value="/x/ag2-sparrow"):
            out = hook_fetch.fetch(cfg, run=lambda argv, env, **k: launched.update(env)
                                   or subprocess.CompletedProcess(argv, 0))
        self.assertEqual(out, hook_fetch.RAN, "a dead holder does not stop the hook")
        with mock.patch.dict(os.environ, launched, clear=True):
            m = importlib.reload(importlib.import_module("ag2_sparrow.remote_gateway_bridge"))
            logs = []
            m._log = logs.append
            relay = FakeRelay([served()])
            m._req = relay
            self.addCleanup(m._release_singleton)
            self.addCleanup(lambda: m.identity_lock.release(m._IDENTITY_LOCK["name"]))
            self.addCleanup(m._IDENTITY_LOCK.update, name="")
            with mock.patch.object(m.gateway_instance, "binding_key_path", lambda: key):
                self.assertIsNone(m.main(), logs)
        self.assertEqual(workspace_lock.read_holder("gateway-bridge", base)["pid"], os.getpid(),
                         "this install's poller lock was reaped and taken")
        self.assertTrue([c for c in relay.calls if c[1].startswith("/v1/tasks?")], "it polled")
        self.assertTrue((base / "tasks" / f"{TID}.txt").is_file())

    def test_a_pass_that_stands_down_says_why_in_its_status(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        m = load_bridge(base)
        m._log = lambda *a: None
        self.addCleanup(m._release_singleton)
        with self.assertRaises(SystemExit):
            m.main()                              # no identity here: no identity lock
        status = json.loads(m.HOOK_PASS_STATUS_FILE.read_text())
        self.assertEqual((status["stood_down"], status["pid"]), (True, os.getpid()))
        self.assertIn("hook pass stood down: no identity lock", status["error"])
        self.assertFalse(m.GATEWAY_STATUS_FILE.exists(), "a pass without the locks leaves the bridge's status alone")
        self.assertEqual(m._ownership_problem(), "no identity lock: this agent's identity is unknown")


class LaunchEnvironment(unittest.TestCase):
    def test_a_pass_runs_with_its_own_config_and_no_stray_instance(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        cfg = {"AGENT_MXID": ha.AGENT, "STATE_DIR": str(home / "state"), "GATEWAY_INSTANCE": ""}
        with mock.patch.dict(os.environ, {"GATEWAY_INSTANCE": "dev",
                                          "SPARROW_HATCH_CONFIG": str(home / "elsewhere")}):
            env = keepalive.sparrow_environ(cfg)
            self.assertEqual(env["SPARROW_HATCH_CONFIG"], str(hatch_cli.config_path()))
        self.assertNotIn("GATEWAY_INSTANCE", env, "a primary's pass does not take another install's instance")
        self.assertTrue(env["REMOTE_HEALTH_COMMAND"].endswith("keepalive health"))
        env = keepalive.sparrow_environ(dict(cfg, GATEWAY_INSTANCE="dev"))
        self.assertEqual(env["GATEWAY_INSTANCE"], "dev")


class QuotedAttachment(unittest.TestCase):
    def test_a_cut_quoted_attachment_gets_a_neutral_note_and_its_name_stays_quoted(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        m = load_bridge(base)
        marker = f"[{m.MEDIA_MARKER_TAG}:https://gw.example/relay/v1/media/example.org/abc123 name=secret.png]"
        body = ha.broker_reply_body("@carol:ag2.space", f"see {marker}", "what is in this?",
                                    label=ha.NEW_LABEL)

        def slow(*a, **k):
            raise TimeoutError("read timed out")
        m._PASS.update(media_deadline=time.monotonic() + 5)
        self.addCleanup(m._PASS.update, media_deadline=None)
        with mock.patch.object(m, "_download_bytes", slow):
            out = m._maybe_fetch_media(body)
        self.assertTrue(out.endswith("what is in this?\n\n" + m._cut_media_note(None)), out)
        tail = out[out.rindex("what is in this?"):]
        self.assertNotIn("secret.png", tail, "the quoted file's name stays inside the quoted record")
        self.assertNotIn("ask the sender", tail)
        self.assertIn(marker, out)


def closing_relay(test) -> str:
    """A local relay that reads each request and closes the connection without an answer."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)

    def serve():
        try:
            while True:
                conn, _ = srv.accept()
                conn.recv(65536)
                time.sleep(0.2)
                conn.close()
        except OSError:
            pass
    threading.Thread(target=serve, daemon=True).start()
    test.addCleanup(srv.close)
    return f"http://127.0.0.1:{srv.getsockname()[1]}/relay"


class DroppedPoll(unittest.TestCase):
    """An idle relay that closes the poll unanswered: an empty pass, the heartbeat still sent, and
    the health of a hook-only install stays healthy across an idle period."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)

    def status(self, m):
        return json.loads(m.GATEWAY_STATUS_FILE.read_text())

    def test_a_poll_closed_unanswered_by_a_real_relay_is_an_empty_pass(self):
        m = load_bridge_at(self.base, closing_relay(self))
        with mock.patch.object(m, "_outbound_cycle", lambda *a: None):
            self.assertEqual(m._serve_once(4), 0)
        self.assertIsNone(self.status(m)["last_ok_ts"], "no success is faked")

    def dropping(self, m, beats):
        def req(method, path, body=None, **k):
            if path.startswith("/v1/tasks?"):
                raise urllib.error.URLError(m.http.client.RemoteDisconnected("closed without response"))
            if path == "/v1/heartbeat":
                beats.append(time.time())
            return {"ok": True}
        return req

    def test_a_dropped_poll_still_sends_the_heartbeat_and_reads_connected(self):
        m = load_bridge(self.base)
        beats = []
        m._req = self.dropping(m, beats)
        self.assertEqual(m._serve_once(4), 0)
        self.assertEqual(len(beats), 1, "the heartbeat is not behind the poll")
        status = self.status(m)
        self.assertEqual((status["connected"], status["last_ok_ts"]), (True, None))
        self.assertEqual(m._serve_once(4), 0)
        self.assertEqual(len(beats), 1, "at the loop's 60 s cadence, not every pass")
        raw = m.http.client.RemoteDisconnected("closed without response")
        m._req = lambda method, path, body=None, **k: (_ for _ in ()).throw(raw) if path.startswith("/v1/tasks?") \
            else {"ok": True}
        self.assertEqual(m._serve_once(4), 0, "unwrapped too")

    def test_a_fresh_pass_heartbeat_carries_the_health_command_row(self):
        m = load_bridge(self.base)
        row = {"alive": True, "motion": "idle", "condition": "healthy", "reason": None, "since": None}
        script = self.base / "row.py"
        script.write_text(f"import json; print(json.dumps({row!r}))")
        m._HEALTH_COMMAND = m.health_command.HealthCommand(f"{sys.executable} {script}", 60.0, lambda _m: None)
        sent = []
        def req(method, path, body=None, **k):
            if path.startswith("/v1/tasks?"):
                return {"tasks": []}
            if path == "/v1/heartbeat":
                sent.append(body)
            return {"ok": True}
        m._req = req
        self.assertEqual(m._serve_once(8), 0)
        self.assertEqual(len(sent), 1)
        self.assertEqual((sent[0].get("health") or {}).get("condition"), "healthy", sent[0])

    def test_a_slow_health_command_cannot_hold_back_the_heartbeat_or_the_save(self):
        m = load_bridge(self.base)
        script = self.base / "slow.py"
        script.write_text("import time; time.sleep(30)")
        m._HEALTH_COMMAND = m.health_command.HealthCommand(f"{sys.executable} {script}", 60.0, lambda _m: None)
        order, sent = [], []

        def req(method, path, body=None, **k):
            if path.startswith("/v1/tasks?"):
                return {"tasks": []}
            if path == "/v1/heartbeat":
                m._pass_timeout(5.0)              # the real client's cut at the pass's deadline
                order.append("heartbeat")
                sent.append(body)
            return {"ok": True}
        m._req = req
        real_save = m._save_inflight
        m._save_inflight = lambda inflight: order.append("save") or real_save(inflight)
        with mock.patch.object(m, "_outbound_cycle", lambda *a: None):
            start = time.monotonic()
            self.assertEqual(m._serve_once(4), 0)
            took = time.monotonic() - start
        self.assertLess(took, 4, "the health read is cut inside the budget")
        self.assertEqual(len(sent), 1, "the heartbeat still goes out")
        self.assertIsNone(sent[0].get("health"), "with no row rather than a late one")
        self.assertLess(m._stamp_age(m._PASS_HEARTBEAT_STAMP), 60, "its cadence stamp advanced")
        self.assertEqual(order[:2], ["save", "heartbeat"], "the intake is checkpointed before it")

    def test_health_stays_healthy_across_an_idle_period_while_the_heartbeat_answers(self):
        m = load_bridge(self.base)
        beats = []
        m._req = self.dropping(m, beats)
        cfg = {"HOOK_FETCH": "1", "STATE_DIR": str(self.base / "state"), "GATEWAY_INSTANCE": "",
               "AGENT_MXID": ha.AGENT, "CRON_DIR": str(self.base / "cron")}
        (self.base / "cron").mkdir()
        (self.base / "cron" / f"{keepalive.TASK}.md").write_text("x")
        m._serve_once(4)
        for stamp in (m._PASS_HEARTBEAT_STAMP, m._PASS_ANSWERED_STAMP):
            old = time.time() - 400            # idle for longer than the 300 s disconnect age
            os.utime(stamp, (old, old))
        m._serve_once(4)
        self.assertEqual(len(beats), 2)
        row = keepalive.health_row(cfg, self.base / "log", time.time() + 1)
        self.assertNotEqual(row["reason"], keepalive.LISTENER_NOT_CONNECTED, row)
        self.assertFalse(keepalive.listener_not_connected(cfg, time.time()))
        m._req = lambda method, path, body=None, **k: (_ for _ in ()).throw(
            urllib.error.URLError(m.http.client.RemoteDisconnected("closed")))
        for stamp in (m._PASS_HEARTBEAT_STAMP, m._PASS_ANSWERED_STAMP):
            old = time.time() - 400
            os.utime(stamp, (old, old))
        m._serve_once(4)                          # the heartbeat fails too: honestly not connected
        self.assertTrue(keepalive.listener_not_connected(cfg, time.time()))


class OutboundOwnership(unittest.TestCase):
    """A send blocked in the pass's outbound drain keeps the pass's ownership: a successor that
    starts meanwhile gets the locks only after the drain ended and the pass saved."""

    def test_a_blocked_outbound_send_holds_off_a_successor_until_the_pass_saved(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        m = load_bridge(base)
        self.assertTrue(m._acquire_singleton())
        relay = FakeRelay([served()])
        m._req = relay
        m._serve_once(5)
        (base / "results").mkdir(exist_ok=True)
        (base / "results" / f"{TID}.txt").write_text("hello back")
        env = dict(ha.py_env(base), **bridge_env(base, once=""))
        succ = {}

        def blocked(method, path, body=None, **k):
            if path == "/v1/results":
                succ["proc"] = subprocess.Popen([sys.executable, "-c", BLOCKED_OUTBOUND_SUCCESSOR], env=env,
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(read_until(succ["proc"].stdout, "waiting"))
                time.sleep(1.5)                    # the send is stuck; the successor is trying the locks
                succ["early"] = succ["proc"].poll()
            return relay(method, path, body, **k)
        m._req = blocked
        m._serve_once(5)
        m._release_singleton()
        out, err = succ["proc"].communicate(timeout=30)
        reports = [ln for ln in out.splitlines() if ln.startswith("{")]
        self.assertTrue(reports, f"the successor printed no report (exit {succ['proc'].returncode})"
                                 f"\nstderr: {err[-2000:]}")
        report = json.loads(reports[-1])
        self.assertIsNone(succ["early"], "the successor did not get the locks during the send")
        self.assertGreaterEqual(report["waited"], 1.4)
        self.assertEqual(report["inflight"], [], "it starts from the set the pass saved after delivering")
        self.assertEqual([b["body"] for b in relay.posts("/v1/results")], ["hello back"])

    def test_a_pass_that_lets_go_between_a_refused_take_and_the_holder_read_is_followed(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        m = load_bridge(base, once="")
        takes = iter([False, True])
        with mock.patch.object(m, "_acquire_singleton", lambda: next(takes)), \
                mock.patch.object(m, "_hook_pass_holds", return_value=False):
            self.assertTrue(m._take_locks(5), "the lock the pass freed is taken, not stood down from")
        with mock.patch.object(m, "_acquire_singleton", return_value=False), \
                mock.patch.object(m, "_hook_pass_holds", return_value=False):
            self.assertFalse(m._take_locks(5), "a bridge that is not a pass still stands it down")

    def test_the_identity_lock_alone_freed_between_a_refused_take_and_the_holder_read_is_taken(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        m = load_bridge(base, once="")
        takes = iter([False, True])
        with mock.patch.object(m, "_acquire_singleton", return_value=True), \
                mock.patch.object(m, "_acquire_identity", lambda: next(takes)), \
                mock.patch.object(m, "_hook_pass_holds", return_value=False):
            self.assertTrue(m._take_locks(5), "the identity lock the pass freed is taken, not stood down from")
        with mock.patch.object(m, "_acquire_singleton", return_value=True), \
                mock.patch.object(m, "_acquire_identity", return_value=False), \
                mock.patch.object(m, "_hook_pass_holds", return_value=False):
            self.assertFalse(m._take_locks(5), "an identity another bridge holds still stands it down")


class Liveness(unittest.TestCase):
    def test_the_shared_rule(self):
        now = 10_000.0
        live = {"pid": 7, "record": {"acquired_at": now - 5000}, "status": {"pid": 7, "connected": True,
                                                                          "last_ok_ts": now - 30}}
        self.assertEqual(liveness.holder_state(live, now), liveness.SERVING)
        self.assertFalse(liveness.wedged(live, now))
        stale = dict(live, status={"pid": 7, "connected": False, "last_ok_ts": now - liveness.WEDGED_AFTER_S})
        self.assertEqual(liveness.holder_state(stale, now), liveness.WEDGED)
        self.assertTrue(liveness.wedged(stale, now))
        refused = dict(stale, status=dict(stale["status"], auth_rejected=True))
        self.assertFalse(liveness.wedged(refused, now))
        self.assertTrue(liveness.auth_refused({"connected": False, "error": "auth rejected HTTP 401"}))
        self.assertFalse(liveness.auth_refused({"connected": False, "auth_rejected": False,
                                                "error": "auth rejected HTTP 401"}))
        self.assertEqual(liveness.holder_state({"pid": None}, now), liveness.NONE)
        self.assertEqual(liveness.generation(live), (7, None, now - 5000))
        self.assertLess(liveness.SERVING_FRESH_S, liveness.WEDGED_AFTER_S)

    def test_the_hook_lists_tasks_when_the_pass_stands_down(self):
        harness = HookHarness("hook_setup")
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        with open(harness.config, "a") as fh:
            fh.write("HOOK_FETCH=1\n")
        (harness.sparrow_state / "gateway-status.json").unlink()
        harness.add_task(TID, "$e")
        with mock.patch.object(hatch_cli, "_find_console_script", return_value="/x/ag2-sparrow"), \
                mock.patch.object(hook_fetch.subprocess, "run",
                                  side_effect=lambda argv, **k: subprocess.CompletedProcess(argv, 75)) as run:
            r = run_main_task_fields(harness, ["--agent", ha.AGENT])
        run.assert_called_once()
        self.assertEqual([i["task_id"] for i in json.loads(r.stdout)], [TID])


class MoreEdges(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, True)
        self.m = load_bridge(self.base)
        self.logs = []
        self.m._log = self.logs.append

    def test_the_pass_bounds(self):
        m = self.m
        self.assertEqual(m._pass_timeout(30), 30)
        m._PASS.update(deadline=time.monotonic() - 1)
        self.addCleanup(m._PASS.update, deadline=None)
        with self.assertRaises(TimeoutError):
            m._pass_timeout(30)
        self.assertEqual(m._pass_bound(None), m._PASS["deadline"])
        self.assertEqual(m._pass_bound(m._PASS["deadline"] - 5), m._PASS["deadline"] - 5)

    def test_an_intake_wait_ends_with_the_pass(self):
        m = self.m
        m._req = FakeRelay()
        seen = []
        real_take = m._take_served_task

        def take(task, inflight, pending_ack, fates=None, deferred=None):
            if deferred is not None and not seen:
                deferred.append(task)
                seen.append("deferred")
                return False
            return real_take(task, inflight, pending_ack, fates, deferred)
        real_queue = m._queue_served

        def queue(task, *a, **k):
            seen.append(m._INTAKE_MODE["deadline"])
            return real_queue(task, *a, **k)
        end = time.monotonic() + 1.0
        m._PASS.update(deadline=end)
        self.addCleanup(m._PASS.update, deadline=None)
        with mock.patch.object(m, "_take_served_task", take), mock.patch.object(m, "_queue_served", queue):
            m._take_served_round([served()], set(), [], {TID: None}, [])
        self.assertEqual(seen[0], "deferred")
        self.assertLessEqual(seen[1], end)

    def test_lock_and_stamp_failures_are_quiet(self):
        m = self.m
        m._IDENTITY_LOCK["name"] = "bridge-identity.x"
        self.addCleanup(m._IDENTITY_LOCK.update, name="")
        with mock.patch.object(m.identity_lock, "release", side_effect=OSError("gone")), \
                mock.patch.object(m, "_ws_release", side_effect=OSError("gone")):
            m._release_singleton()
        with mock.patch.object(workspace_lock, "read_holder", side_effect=OSError("unreadable")):
            self.assertFalse(m._owns_both_locks())
        blocker = self.base / "file"
        blocker.write_text("")
        m._touch(blocker / "under-a-file")       # its parent is a file: nothing written, nothing raised
        self.assertEqual(m._stamp_age(self.base / "never"), float("inf"))

    def test_a_pass_on_the_identity_lock_is_waited_for(self):
        m = load_bridge(self.base, once="")
        place = self.base / "ids"
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        (place / "state" / "locks").mkdir(parents=True)
        now = int(time.time())
        (place / "state" / "locks" / "bridge-identity.t.lock").write_text(json.dumps(
            {"role": "bridge-identity.t", "pid": holder.pid, "host": workspace_lock._host_label(),
             "workspace": str(place), "acquired_at": now, "heartbeat_at": now,
             "schema_version": workspace_lock.SCHEMA_VERSION, m.HOOK_PASS_DECLARE: True}))
        with mock.patch.object(m.identity_lock, "role", return_value="bridge-identity.t"), \
                mock.patch.object(m.identity_lock, "place", return_value=place):
            self.assertTrue(m._hook_pass_holds())

    def test_an_answered_request_in_a_pass_whose_poll_timed_out_counts_as_connected(self):
        m = self.m

        def timed_out(method, path, body=None, **k):
            if path.startswith("/v1/tasks?"):
                raise TimeoutError("held")
            m._LAST_REQ_OK["at"] = time.time()
            return {"ok": True}
        m._req = timed_out
        with mock.patch.object(m, "_post_heartbeat", lambda inflight, force=False: bool(m._req("POST", "/v1/hb"))):
            m._serve_once(4)
        status = json.loads(m.GATEWAY_STATUS_FILE.read_text())
        self.assertEqual((status["connected"], status["last_ok_ts"]), (True, None))
        self.assertLess(m._stamp_age(m._PASS_HEARTBEAT_STAMP), 60)

    def test_keepawake_stop_paths(self):
        cfg = {"STATE_DIR": str(self.base / "state"), "GATEWAY_INSTANCE": "", "AGENT_MXID": ha.AGENT,
               "HOOK_FETCH": "1", "CRON_DIR": str(self.base / "cron")}
        judged = {"pid": 4242, "record": {"proc_start": "s", "acquired_at": 1}, "status": {}}
        with mock.patch.object(keepalive, "_unit_owner", return_value=None), \
                mock.patch.object(liveness, "wedged", return_value=True):
            with mock.patch.object(liveness, "snapshot", return_value=judged), \
                    mock.patch.object(keepalive, "stop_proven", return_value=(False, "not proven")):
                self.assertEqual(keepalive._stop_wedged(cfg, judged, 0), (0, 1, keepalive.LISTENER_WEDGED))
            with mock.patch.object(liveness, "snapshot", side_effect=[judged, dict(judged, pid=5151)]), \
                    mock.patch.object(keepalive, "stop_proven", return_value=(True, None)):
                self.assertEqual(keepalive._stop_wedged(cfg, judged, 0), (0, 1, keepalive.LISTENER_WEDGED))
        exe = self.base / "ag2-sparrow"
        exe.write_text("#!/bin/sh\nexit 75\n")
        exe.chmod(0o755)
        with mock.patch.object(hatch_cli, "_find_console_script", return_value=str(exe)):
            ok, how = keepalive._spawn_sparrow(cfg)
        self.assertFalse(ok)
        self.assertIn("another Sparrow holds the lock", how)
        (self.base / "cron").mkdir()
        (self.base / "cron" / f"{keepalive.TASK}.md").write_text("x")
        state = self.base / "state"
        state.mkdir(exist_ok=True)
        (state / "gateway-status.json").write_text(json.dumps(
            {"pid": 1, "connected": False, "ts": int(time.time()), "error": "network: reset"}))
        with mock.patch.object(keepalive, "disconnected_since", return_value=time.time() - 10_000):
            row = keepalive.health_row(cfg, self.base / "log", time.time())
        self.assertEqual(row["reason"], keepalive.LISTENER_NOT_CONNECTED)
        with mock.patch.object(hatch_cli, "device_env_path", return_value=self.base / "missing.env"):
            (state / "gateway-status.json").write_text(json.dumps(
                {"pid": 1, "connected": False, "ts": int(time.time()), "auth_rejected": True}))
            self.assertFalse(liveness.token_retry_due(cfg, time.time()))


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
