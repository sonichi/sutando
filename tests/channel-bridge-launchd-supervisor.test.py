#!/usr/bin/env python3
"""Regression coverage for crash recovery of Slack/Discord/Telegram bridges."""

from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


REPO = Path(__file__).resolve().parent.parent
WRAPPER = REPO / "src" / "launchd" / "channel-bridge-wrapper.sh"
PLIST = REPO / "src" / "launchd" / "com.sutando.channel-bridge.plist"
# Gateway supervision lives in start_gateway_lanes() (startup-runtime.sh) since
# #3147; channel-bridge supervision is still in startup.sh. Read both.
STARTUP = REPO / "src" / "startup.sh"
RUNTIME = REPO / "src" / "startup-runtime.sh"


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"ok  {message}")


def test_contract() -> None:
    with PLIST.open("rb") as fh:
        plist = plistlib.load(fh)
    check(plist["KeepAlive"] is True, "launchd unconditionally restarts dead bridges")
    check(plist["ThrottleInterval"] == 10, "crash loops are throttled")

    startup = STARTUP.read_text() + RUNTIME.read_text()
    installer = (REPO / "src" / "install-channel-bridge-launchd.sh").read_text()
    check('launchctl kickstart "$SERVICE"' in installer,
          "installer explicitly starts newly bootstrapped jobs")
    check("launchctl kickstart -k \"$service\"" in startup,
          "loaded-but-idle jobs are kickstarted after credentials return")
    check('launchctl kickstart -k "gui/$(id -u)/$_GW_LABEL"' in startup,
          "loaded-but-idle gateway job is also kickstarted")
    for channel in ("slack", "discord", "telegram"):
        check(f"channel_bridge_supervised {channel}" in startup,
              f"startup delegates {channel} to launchd")


def test_wrapper_restart_signal() -> None:
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        repo = root / "repo"
        workspace = root / "workspace"
        config = root / "config"
        (repo / "src" / "launchd").mkdir(parents=True)
        (repo / "src").mkdir(exist_ok=True)
        (repo / "scripts").mkdir()
        (config / "channels" / "slack").mkdir(parents=True)
        workspace.mkdir()
        shutil.copy2(WRAPPER, repo / "src" / "launchd" / WRAPPER.name)
        for name in ("result_publish.py", "result_labels.py"):
            shutil.copy2(WRAPPER.parents[1] / name, repo / "src")
        (repo / "src" / "slack-bridge.py").write_text("# dummy\n")
        (config / "channels" / "slack" / ".env").write_text("SLACK_BOT_TOKEN=x-test\n")

        helper = repo / "scripts" / "sutando-config.sh"
        helper.write_text(
            "#!/bin/bash\n"
            f"if [ \"$1\" = workspace ]; then echo '{workspace}'; "
            f"else echo \"{config}/$2\"; fi\n"
        )
        helper.chmod(0o755)
        fake_python = root / "python"
        # Exit 1: this file covers CRASH recovery, and the wrapper treats a
        # clean exit as a deliberate stand-down rather than something to respawn.
        fake_python.write_text(
            "#!/bin/bash\n" + _PUBLISH_FOR_REAL + "printf '%s\\n' \"$*\" >> \"$TEST_EXEC_LOG\"\nexit 1\n")
        fake_python.chmod(0o755)
        exec_log = root / "exec.log"
        # Crash path alerts too: shim the sink here as well, not only in
        # _stage_clean_exit — this staging builds its own env.
        shims = root / "shims"; shims.mkdir(exist_ok=True)
        (shims / "osascript").write_text("#!/bin/bash\nexit 0\n")
        (shims / "osascript").chmod(0o755)
        env = isolated_child_env()
        env.update({
            "PATH": f"{shims}:{env.get('PATH','')}",
            "SUTANDO_CHANNEL_BRIDGE_PYTHON": str(fake_python),
            "TEST_EXEC_LOG": str(exec_log),
            "HOME": str(root),
        })

        wrapper = repo / "src" / "launchd" / WRAPPER.name
        env["SUTANDO_CHANNEL_BRIDGE_RESTART_DELAY"] = "0.05"
        proc = subprocess.Popen(["bash", str(wrapper), "slack"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        _wait_for(lambda: _launches(exec_log) >= 2, LIMIT)
        _stop(proc)
        check((workspace / "state" / "channel-bridge-supervisor" / "slack.started").exists(),
              "first launch records its supervisor marker")
        alerts = list((workspace / "results").glob("proactive-slack-bridge-restarted-*.txt"))
        check(bool(alerts) and "automatically restarted" in alerts[-1].read_text(),
              f"restart writes a durable owner alert (found {[p.name for p in alerts]})")
        check(len(exec_log.read_text().splitlines()) >= 2, "wrapper restarts an exited bridge child")


# The wrapper publishes its alert with the bridge interpreter: let that call through, unlogged.
_PUBLISH_FOR_REAL = f"case \"$1\" in *result_publish.py) exec '{sys.executable}' \"$@\";; esac\n"


def _stage_clean_exit(root, rc=75):
    """Wrapper + config staged with a child exiting `rc` (75 = declared stand-down)."""
    repo, workspace, config = root / "repo", root / "workspace", root / "config"
    (repo / "src" / "launchd").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (config / "channels" / "slack").mkdir(parents=True)
    workspace.mkdir()
    shutil.copy2(WRAPPER, repo / "src" / "launchd" / WRAPPER.name)
    for name in ("result_publish.py", "result_labels.py"):
        shutil.copy2(WRAPPER.parents[1] / name, repo / "src")
    (repo / "src" / "slack-bridge.py").write_text("# dummy\n")
    (config / "channels" / "slack" / ".env").write_text("SLACK_BOT_TOKEN=x-test\n")
    helper = repo / "scripts" / "sutando-config.sh"
    helper.write_text(
        "#!/bin/bash\n"
        f"if [ \"$1\" = workspace ]; then echo '{workspace}'; "
        f"else echo \"{config}/$2\"; fi\n"
    )
    helper.chmod(0o755)
    fake_python = root / "python"
    fake_python.write_text(
        "#!/bin/bash\n" + _PUBLISH_FOR_REAL + "printf '%s\\n' \"$*\" >> \"$TEST_EXEC_LOG\"\n"
        f"exit {rc}\n")
    fake_python.chmod(0o755)
    exec_log = root / "exec.log"
    # Same reason as the shell harness: keep the real notification sink out.
    shims = root / "shims"; shims.mkdir(exist_ok=True)
    (shims / "osascript").write_text("#!/bin/bash\nexit 0\n")
    (shims / "osascript").chmod(0o755)
    env = isolated_child_env()
    env.update({
        "PATH": f"{shims}:{env.get('PATH','')}",
        "SUTANDO_CHANNEL_BRIDGE_PYTHON": str(fake_python),
        "TEST_EXEC_LOG": str(exec_log),
        "HOME": str(root),
        "SUTANDO_CHANNEL_BRIDGE_RESTART_DELAY": "0.05",
    })
    return repo / "src" / "launchd" / WRAPPER.name, workspace, exec_log, env


SETTLE = 3.0  # seconds a respawn or alert gets to appear before absence is claimed
LIMIT = 120.0  # for what must come: a slow machine only makes the wait longer


def _wait_for(pred, timeout, interval=0.05):
    """Poll to a deadline, returning as soon as pred() is true.

    Absence is only meaningful after a window: emit_restart_alert shells out, so
    a check taken immediately can precede the alert it claims is not there.
    """
    deadline = time.monotonic() + timeout
    val = pred()
    while not val and time.monotonic() < deadline:
        time.sleep(interval)
        val = pred()
    return val


def _stop(proc):
    proc.terminate()
    proc.wait(timeout=LIMIT)


def _launches(exec_log):
    return len(exec_log.read_text().splitlines()) if exec_log.exists() else 0


def _alerts(workspace):
    return sorted(p.name for p in
                  (workspace / "results").glob("proactive-slack-bridge-restarted-*.txt"))


def test_clean_exit_is_a_standdown():
    """exit 75 must NOT respawn and must NOT alert - the inverse of the crash case.

    The crash test above proves a non-zero child comes back. Only this one pins
    the change itself: before it, the wrapper could not tell a deliberate
    stand-down from a crash, so a child exiting 0 was respawned forever. Live on
    2026-08-24 that produced 95 laps against a held lock, one owner alert each.
    """
    import time
    with tempfile.TemporaryDirectory() as raw:
        wrapper, workspace, exec_log, env = _stage_clean_exit(Path(raw))
        proc = subprocess.Popen(["bash", str(wrapper), "slack"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            # A fixed window is wrong BOTH ways here: too early and the first
            # launch has not happened, too late and a respawn is missed.
            started = _wait_for(lambda: _launches(exec_log) >= 1, LIMIT)
            respawned = _wait_for(lambda: _launches(exec_log) >= 2, SETTLE)
            alerted = _wait_for(lambda: bool(_alerts(workspace)), SETTLE)
        finally:
            _stop(proc)
        check(started, "the child is launched at all (else the rest is vacuous)")
        check(not respawned,
              f"a clean exit is NOT respawned (launches={_launches(exec_log)})")
        check(not alerted,
              f"a clean exit writes NO owner alert (found {_alerts(workspace)})")


def test_a_refused_bridge_is_tried_again_at_growing_pauses_and_takes_over():
    """launchd's KeepAlive is unconditional: a wrapper that exits is started again every 10 s for good. So it stays,
    tries less and less often, and starts the bridge once the other one is gone, with no crash alert.

    A pause is what the wrapper asks to sleep between two starts, one second at a time: both are lines of one log, and
    no clock is read."""
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        wrapper, workspace, _exec_log, env = _stage_clean_exit(root)
        free, events = root / "free", root / "events"
        (root / "python").write_text("#!/bin/bash\n" + _PUBLISH_FOR_REAL + f"echo start >> '{events}'\n"
                                     f"[ -f '{free}' ] || exit 75\necho up >> '{events}'\nexec /bin/sleep 600\n")
        (root / "shims" / "sleep").write_text(f"#!/bin/bash\necho \"$1\" >> '{events}'\nexec /bin/sleep 0.01\n")
        (root / "shims" / "sleep").chmod(0o755)
        env.update(SUTANDO_BRIDGE_STANDDOWN_FIRST_S="1", SUTANDO_BRIDGE_STANDDOWN_MAX_S="4")
        proc = subprocess.Popen(["bash", str(wrapper), "slack"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        marker = workspace / "state" / "channel-bridge-supervisor" / "slack.started"

        def seen():
            return events.read_text().split() if events.exists() else []
        try:
            check(_wait_for(lambda: seen().count("start") >= 5, LIMIT), "a refused bridge is tried again")
            between = " ".join(seen()).split("start")[1:5]
            check([p.split() for p in between] == [["1"] * n for n in (1, 2, 4, 4)],
                  f"the pauses grow up to the longest one (asked to sleep between the starts: {between})")
            free.write_text("")
            check(_wait_for(lambda: "up" in seen(), LIMIT) and proc.poll() is None, "it starts once the other one is gone")
            check(not _wait_for(lambda: "up" in seen()[:-1], SETTLE), f"and stays up (then: {seen()[-3:]})")
            check(marker.exists(), "and from now on a relaunch counts as a crash again")
            check(not _alerts(workspace), f"no owner alert (found {_alerts(workspace)})")
        finally:
            _stop(proc)


def _refused_by(root, workspace, says):
    """The refusal a real start leaves: which lock it was, and in the lock what `says`."""
    locks = workspace / "state" / "locks"
    locks.mkdir(parents=True)
    (root / "login.lock").write_text(says)
    (locks / "slack-bridge.refused").write_text(f"{root / 'login.lock'}\n")


def test_a_clock_that_is_set_back_does_not_lengthen_the_pause():
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        wrapper, workspace, exec_log, env = _stage_clean_exit(root)
        back = root / "back"
        (root / "shims" / "date").write_text(
            f"#!/bin/bash\nif [ -f '{back}' ] && [ \"$1\" = +%s ]; then echo $(( $(/bin/date +%s) - 3600 )); else /bin/date \"$@\"; fi\n")
        (root / "shims" / "date").chmod(0o755)
        env.update(SUTANDO_BRIDGE_STANDDOWN_FIRST_S="4", SUTANDO_BRIDGE_STANDDOWN_MAX_S="4")
        proc = subprocess.Popen(["bash", str(wrapper), "slack"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            check(_wait_for(lambda: _launches(exec_log) >= 1, LIMIT), "the bridge is started and refused")
            back.write_text("")         # an hour back, in the middle of the pause
            check(_wait_for(lambda: _launches(exec_log) >= 3, LIMIT), "it is tried again after the pause all the same")
        finally:
            _stop(proc)


def test_the_pause_ends_with_the_other_bridge():
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        wrapper, workspace, exec_log, env = _stage_clean_exit(root)
        env["SUTANDO_BRIDGE_STANDDOWN_FIRST_S"] = "600"     # longer than any wait here
        other = subprocess.Popen(["sleep", "600"])
        _refused_by(root, workspace, f"{other.pid}\n/other/install\n")
        proc = subprocess.Popen(["bash", str(wrapper), "slack"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            check(_wait_for(lambda: _launches(exec_log) >= 1, LIMIT), "the bridge is started and refused")
            check(not _wait_for(lambda: _launches(exec_log) >= 2, SETTLE), "while the other one runs, the pause runs")
            other.kill()
            other.wait()
            check(_wait_for(lambda: _launches(exec_log) >= 2, LIMIT), "it starts as soon as the other one has ended")
            check(not _wait_for(lambda: _launches(exec_log) >= 3, SETTLE), "refused again by the same number, it waits in full")
        finally:
            other.kill()
            _stop(proc)


def test_a_lock_that_says_nothing_keeps_the_pause():
    for says in ("", "not a number\n", None):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            wrapper, workspace, exec_log, env = _stage_clean_exit(root)
            env["SUTANDO_BRIDGE_STANDDOWN_FIRST_S"] = "600"     # longer than any wait here
            _refused_by(root, workspace, says or "")
            if says is None:
                (root / "login.lock").unlink()
            proc = subprocess.Popen(["bash", str(wrapper), "slack"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                check(_wait_for(lambda: _launches(exec_log) >= 1, LIMIT)
                      and not _wait_for(lambda: _launches(exec_log) >= 2, SETTLE) and proc.poll() is None, f"lock file {says!r}: the pause runs")
            finally:
                _stop(proc)


def test_a_deliberate_restart_ends_the_wait():
    with tempfile.TemporaryDirectory() as raw:
        wrapper, workspace, exec_log, env = _stage_clean_exit(Path(raw))
        env["SUTANDO_BRIDGE_STANDDOWN_FIRST_S"] = "600"     # longer than any wait here
        proc = subprocess.Popen(["bash", str(wrapper), "slack"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            check(_wait_for(lambda: _launches(exec_log) >= 1, LIMIT), "the bridge is started and refused")
            (workspace / "state" / "channel-bridge-supervisor" / "deliberate-restart").write_text(str(int(time.time())))
            check(_wait_for(lambda: _launches(exec_log) >= 2, LIMIT), "a deliberate restart tries again at once")
        finally:
            _stop(proc)


def test_the_alert_detector_actually_fires():
    """Positive control for every `no alert` assertion in this suite.

    Three arms claim an alert is ABSENT. That claim is vacuous unless the same
    helper, on the same staging, can be shown to observe one - a detector that
    never fires reports silence identically to a system that is behaving.
    """
    with tempfile.TemporaryDirectory() as raw:
        # rc=1 is a crash, which is exactly what SHOULD alert.
        wrapper, workspace, _exec_log, env = _stage_clean_exit(Path(raw), rc=1)
        proc = subprocess.Popen(["bash", str(wrapper), "slack"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            seen = _wait_for(lambda: bool(_alerts(workspace)), LIMIT)
        finally:
            _stop(proc)
        check(seen,
              "a CRASH is alerted, and the helper the negatives use sees it")


def test_a_bare_exit_zero_is_NOT_a_standdown():
    """The guard must key on the DECLARED code, never on "clean".

    single_instance is the only deliberate stand-down in the tree, but it is not
    the only way to exit 0: a bridge whose main loop returns falls off __main__
    and exits 0 too. Standing down on that inverts the bug being fixed - instead
    of spamming the owner it leaves the bridge off and suppresses the very alert
    that would have told him. Silence is the worse direction.
    """
    import time
    with tempfile.TemporaryDirectory() as raw:
        wrapper, workspace, exec_log, env = _stage_clean_exit(Path(raw), rc=0)
        proc = subprocess.Popen(["bash", str(wrapper), "slack"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            _wait_for(lambda: bool(_alerts(workspace)) or proc.poll() is not None, LIMIT)
            alerted = bool(_alerts(workspace))
            still_running = proc.poll() is None
        finally:
            _stop(proc)
        check(still_running,
              "a bare exit 0 keeps the wrapper supervising (it did not stand down)")
        check(alerted,
              "a bare exit 0 still alerts the owner - it is not a declared stand-down")


def test_a_deliberate_restart_window_suppresses_the_alert():
    """restart.sh stamps state/channel-bridge-supervisor/deliberate-restart; a crash
    inside that window is ours and must not reach the owner (four alerts per two
    restarts, owner 2026-09-02)."""
    with tempfile.TemporaryDirectory() as raw:
        wrapper, workspace, exec_log, env = _stage_clean_exit(Path(raw), rc=1)
        sup = workspace / "state" / "channel-bridge-supervisor"
        sup.mkdir(parents=True)
        (sup / "deliberate-restart").write_text(str(int(time.time())))
        proc = subprocess.Popen(["bash", str(wrapper), "slack"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            _wait_for(lambda: _launches(exec_log) >= 3, LIMIT)
            seen = _wait_for(lambda: bool(_alerts(workspace)), 1.0)
        finally:
            _stop(proc)
        check(_launches(exec_log) >= 3, "the wrapper still respawns inside the window")
        check(not seen, f"no alert inside the deliberate window (found {_alerts(workspace)})")


def test_repeated_crashes_alert_once_per_cooldown():
    """A crash loop is one line, not a stream: the second alert within the cooldown is dropped."""
    with tempfile.TemporaryDirectory() as raw:
        wrapper, workspace, exec_log, env = _stage_clean_exit(Path(raw), rc=1)
        proc = subprocess.Popen(["bash", str(wrapper), "slack"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            _wait_for(lambda: _launches(exec_log) >= 4, LIMIT)
            _wait_for(lambda: bool(_alerts(workspace)), LIMIT)
            time.sleep(0.3)
        finally:
            _stop(proc)
        check(_launches(exec_log) >= 4, "at least four launches happened")
        check(len(_alerts(workspace)) == 1,
              f"exactly one alert across the crash loop (found {_alerts(workspace)})")


if __name__ == "__main__":
    test_contract()
    test_wrapper_restart_signal()
    test_clean_exit_is_a_standdown()
    test_a_refused_bridge_is_tried_again_at_growing_pauses_and_takes_over()
    test_a_clock_that_is_set_back_does_not_lengthen_the_pause()
    test_the_pause_ends_with_the_other_bridge()
    test_a_lock_that_says_nothing_keeps_the_pause()
    test_a_deliberate_restart_ends_the_wait()
    test_the_alert_detector_actually_fires()
    test_a_bare_exit_zero_is_NOT_a_standdown()
    test_a_deliberate_restart_window_suppresses_the_alert()
    test_repeated_crashes_alert_once_per_cooldown()
    print("all passed")
