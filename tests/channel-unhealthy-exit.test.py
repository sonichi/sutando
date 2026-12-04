#!/usr/bin/env python3
"""A wedged-but-alive bridge exits EXIT_UNHEALTHY once its unhealthy run passes the window.

Policy (src/channel_unhealthy_exit.py): no exit while healthy, exactly one due
point per continuous unhealthy run, a recovery resets the run, a process never
healthy since start waits NEVER_HEALTHY_FACTOR windows (no restart loop through
an outage that predates it), 0 disables. Then the REAL slack-bridge
socket_health_watchdog thread, with result_watcher stuck in a stalled send:
healthy -> no exit; socket drops -> exactly one exit, on time.
Run: python3 tests/channel-unhealthy-exit.test.py
"""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import os
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

os.environ.setdefault("SLACK_BOT_TOKEN", "xoxb-test-token-unhealthy")
os.environ.setdefault("SLACK_APP_TOKEN", "xapp-test-token-unhealthy")
os.environ["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="unhealthy-exit-ccd-")
_ccd = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "channels" / "slack"
_ccd.mkdir(parents=True, exist_ok=True)
(_ccd / "access.json").write_text('{"allowFrom": []}')

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import channel_unhealthy_exit as cue  # noqa: E402

passed = []


def check(name, cond, detail=""):
    assert cond, f"FAIL {name}: {detail}"
    passed.append(name)


# --- policy ---
s = cue.UnhealthyStreak(300)
check("healthy-never-due", not any(s.observe(True, t) for t in range(0, 5000, 10)))

s = cue.UnhealthyStreak(300)
s.observe(True, 0)
check("first-unhealthy-starts-run", s.observe(False, 100) is False)
check("before-window-not-due", s.observe(False, 399) is False)
check("at-window-due", s.observe(False, 400) is True)
check("unhealthy-for-reported", s.unhealthy_for(400) == 300)

s = cue.UnhealthyStreak(300)
s.observe(True, 0)
s.observe(False, 10)
s.observe(False, 300)
s.observe(True, 305)
check("recovery-resets-run", s.observe(False, 310) is False and s.observe(False, 600) is False
      and s.observe(False, 610) is True)

s = cue.UnhealthyStreak(300)
s.observe(False, 0)
check("never-healthy-not-due-at-one-window", s.observe(False, 300) is False)
check("never-healthy-waits-30-min", s.observe(False, 1799) is False)
check("never-healthy-eventually-due", s.observe(False, 1800) is True)

s = cue.UnhealthyStreak(0)
s.observe(True, 0)
check("zero-disables", not any(s.observe(False, t) for t in range(1, 100000, 100)))

s = cue.UnhealthyStreak(300)
s.observe(True, 0)
s.observe(False, 1000)
check("clock-backwards-restarts-run", s.observe(False, 500) is False and s.observe(False, 799) is False)

s = cue.UnhealthyStreak(300)
check("unhealthy-for-zero-when-healthy", s.unhealthy_for() == 0.0)
check("observe-defaults-to-now", s.observe(True) is False and s.observe(False) is False and s.since is not None)

# --- config ---
os.environ.pop("SLACK_UNHEALTHY_EXIT_SEC", None)
check("config-real-getter-default", cue.exit_after_s("slack") == 300.0)
check("config-key", cue.config_key("slack") == "SLACK_UNHEALTHY_EXIT_SEC")
check("config-default", cue.exit_after_s("slack", lambda k, d: d) == 300.0)
check("config-override", cue.exit_after_s("slack", lambda k, d: "600") == 600.0)
check("config-zero", cue.exit_after_s("slack", lambda k, d: "0") == 0.0)
for bad in ("abc", "-5", "nan", None, "inf", "Infinity", "1e400", "-inf"):
    check(f"config-bad-{bad}", cue.exit_after_s("slack", lambda k, d, b=bad: b) == 300.0)

# --- exit ---
codes = []
cue.exit_unhealthy("slack", 301.5, "test", _exit=codes.append)
check("exit-code", codes == [cue.EXIT_UNHEALTHY] and cue.EXIT_UNHEALTHY == 76)
WRAPPER = (REPO / "src" / "launchd" / "channel-bridge-wrapper.sh").read_text()
# main() is not exercised (it blocks on Slack), so pin that it starts the health thread.
BRIDGE = (REPO / "src" / "slack-bridge.py").read_text()
main_src = BRIDGE[BRIDGE.index("\ndef main("):]
check("main-starts-health-thread",
      "threading.Thread(target=socket_health_watchdog," in main_src
      and main_src.index("target=socket_health_watchdog") < main_src.index("_start_socket_mode(handler)"))
check("wrapper-mirrors-code", "EXIT_UNHEALTHY=76" in WRAPPER and 'emit_restart_alert "$CHILD_RC"' in WRAPPER)


# --- the real slack-bridge health thread, beside a stalled result_watcher ---
class _StubApp:
    def __init__(self, *a, **k):
        pass

    def event(self, *a, **k):
        return lambda fn: fn

    def __getattr__(self, name):
        return lambda *a, **k: (lambda fn: fn)


def _load_bridge():
    try:
        import slack_bolt as _real_bolt
        _real_bolt.App = _StubApp
    except ImportError:
        stub = types.ModuleType("slack_bolt")
        stub.App = _StubApp
        sys.modules["slack_bolt"] = stub
        sys.modules["slack_bolt.adapter"] = types.ModuleType("slack_bolt.adapter")
        sm = types.ModuleType("slack_bolt.adapter.socket_mode")
        sm.SocketModeHandler = object
        sys.modules["slack_bolt.adapter.socket_mode"] = sm
    import importlib.util
    spec = importlib.util.spec_from_file_location("slack_bridge_unhealthy_test", REPO / "src" / "slack-bridge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


try:
    mod = _load_bridge()
except Exception as e:  # slack_sdk absent etc.: the policy section above stands
    print(f"note: real-module section skipped ({e})")
    mod = None

if mod is not None:
    for d in (mod.RESULTS_DIR, mod.ARCHIVE_RESULTS_DIR, mod.STATE_DIR, mod.REPO / "tasks"):
        Path(d).mkdir(parents=True, exist_ok=True)

    class _Client:
        connected = True

        def is_connected(self):
            return self.connected

        def session_id(self):
            return "s-1"

    client = _Client()
    mod._socket_handler = types.SimpleNamespace(client=client)
    mod._session_changes.clear()
    exits = []

    def _fake_exit(channel, unhealthy_for_s, reason):
        exits.append((channel, unhealthy_for_s))
        raise SystemExit(cue.EXIT_UNHEALTHY)  # ends this thread, as os._exit ends the process

    mod.exit_after_s = lambda channel: 1.0
    mod.exit_unhealthy = _fake_exit

    # A reply send that never returns: result_watcher stays blocked inside it throughout.
    send_entered, release_send = threading.Event(), threading.Event()

    def _stalled_send(*a, **k):
        send_entered.set()
        release_send.wait(60)
        return False

    mod._send_reply = _stalled_send
    task_id = f"task-stalled-send-{os.getpid()}-{int(time.time() * 1000)}"  # the workspace outlives a run
    with mod.pending_replies_lock:
        mod.pending_replies[task_id] = {"channel": "C000", "access_tier": "owner"}
    (Path(mod.RESULTS_DIR) / f"{task_id}.txt").write_text("a reply Slack never acknowledges\n")
    watcher = threading.Thread(target=mod.result_watcher, daemon=True)
    watcher.start()
    check("send-is-stalled", send_entered.wait(10), "result_watcher never reached the send")

    # One probe that raises must be logged and survived, not end the health thread.
    real_healthy, raised = mod._socket_healthy, []

    def _flaky_healthy():
        if not raised:
            raised.append(1)
            raise RuntimeError("probe failed")
        return real_healthy()

    mod._socket_healthy = _flaky_healthy
    t = threading.Thread(target=mod.socket_health_watchdog, kwargs={"tick": 0.1}, daemon=True)
    t.start()
    time.sleep(2.5)
    check("watchdog-healthy-no-exit", exits == [] and t.is_alive(), f"exits={exits}")
    check("watchdog-survives-a-raising-probe", raised == [1] and t.is_alive())

    client.connected = False
    dropped = time.time()
    deadline = dropped + 5
    while time.time() < deadline and not exits:
        time.sleep(0.05)
    took = time.time() - dropped
    check("watchdog-exits-while-send-stalled",
          len(exits) == 1 and exits[0][0] == "slack" and not release_send.is_set() and watcher.is_alive(),
          f"exits={exits}")
    check("watchdog-exits-on-time", 1.0 <= took < 2.0, f"took={took:.2f}s for a 1.0s window")
    time.sleep(1.0)
    check("watchdog-exactly-one-exit", len(exits) == 1 and not t.is_alive(), f"exits={exits}")
    release_send.set()

print(f"OK — {len(passed)} checks passed: {', '.join(passed)}")
