#!/usr/bin/env python3
"""A worker's Retry now survives the take-down of the session that asked for it.

The seat's input watcher runs `pool_manage.py retry`; the take-down closes the watcher's own
tmux session, which hangs up every process in it. Reproduced with real processes and a real
SIGHUP: a "monitor" process group stands for the input watcher's session, the retry is started
inside it, and closing the `-input` session signals that whole group. The restart must still
happen, and the seat must never be left paused.

Run: python3 tests/pool-retry-detached.test.py
"""
from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "worker-pool" / "scripts"
WID = "b35461a4a76a408a89dfdb263ff748fe"

# The pool's own code runs unchanged; only its tmux, records and seat start are stand-ins.
WRAPPER = textwrap.dedent('''
    import contextlib, os, signal, subprocess, sys, time
    from pathlib import Path
    sys.path[:0] = [{scripts!r}, {src!r}]
    import pool_manage as pm
    ws = Path(sys.argv[sys.argv.index("--workspace") + 1])
    flag, started, killed = ws / "paused", ws / "restarted", set()
    pm.RETRY_ENTRY = Path(__file__)
    pm._worker = lambda w, t: ({wid!r}, {{"state": "active", "name": "Mira"}})
    pm.sup.is_paused = lambda w, wid: flag.exists() and flag.read_text() == "1"
    pm.sup.set_paused = lambda w, wid, v: flag.write_text("1" if v else "0")
    pm.sup.run_socket = lambda w, wid: "sock"
    pm.sw.session_state = lambda name, *a, **k: "absent" if name in killed else "exists"
    pm.rem.pool_lock = lambda *a, **k: contextlib.nullcontext()
    pm.rem.close_dead_runs = lambda *a, **k: []
    pm.rem.restart = lambda *a, **k: (started.write_text("yes"), {{"result": "restarted", "detail": {{}}}})[1]

    def runner(argv, **kw):
        if "kill-session" in argv:
            name = argv[-1].lstrip("=")
            killed.add(name)
            if name.endswith("-input"):  # the input watcher's session: every process in it is hung up
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(int(os.environ["MONITOR_PGID"]), signal.SIGHUP)
                time.sleep(0.5)
        return subprocess.CompletedProcess(argv, 0, "", "")

    # The asking process and its session-mates (the input watcher) form one process group.
    os.environ.setdefault("MONITOR_PGID", str(os.getpgrp()))
    if "--in-place" not in sys.argv:  # the session that asked: the watcher shares its group
        watcher = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        (ws / "watcher.pid").write_text(str(watcher.pid))
    else:
        (ws / "retry.pid.new").write_text(str(os.getpid()))
        (ws / "retry.pid.new").rename(ws / "retry.pid")
    sys.exit(pm.main(sys.argv[1:], runner=runner))
''')


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()[:1] not in ("", "Z")


def _look(pid):
    """(start time, command line) of `pid` now; None when there is no such process (or it has ended, unreaped)."""
    r = subprocess.run(["ps", "-ww", "-o", "stat=,lstart=,command=", "-p", str(pid)], capture_output=True,
                       text=True, timeout=10, env=isolated_child_env(LC_ALL="C", TZ="UTC"))
    if r.returncode not in (0, 1) or r.stderr.strip():
        raise RuntimeError(f"ps could not say what process {pid} is: {r.stderr.strip()}")
    words = r.stdout.split(None, 6)
    return None if len(words) < 7 or words[0][0] == "Z" else (" ".join(words[1:6]), words[6].strip())


class _Detached:
    """The one process that recorded its pid in `record` and names this test's own `folder` in its command."""

    def __init__(self, record, folder, look=_look, kill=os.kill):
        self.record, self.folder, self.look, self.kill, self.first = record, str(folder), look, kill, None

    def started(self):
        return self.record.exists()

    def running(self):
        """Whether the recorded pid is that process still, and not a later one that was given its number."""
        now = self.look(int(self.record.read_text())) if self.started() else None
        if now is None or self.folder not in now[1]:
            return False
        self.first = self.first or now
        return now == self.first

    def end(self):
        """Killed only when it is that process at this moment; anything else is left alone."""
        if self.running():
            self.kill(int(self.record.read_text()), signal.SIGKILL)


class RetryOutlivesItsSession(unittest.TestCase):
    def test_the_restart_happens_and_the_pause_is_lifted_although_the_asking_session_is_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "logs").mkdir()
            wrapper = ws / "pool_manage_wrapper.py"
            wrapper.write_text(WRAPPER.format(scripts=str(SCRIPTS), src=str(REPO / "src"), wid=WID))
            env = isolated_child_env(SUTANDO_WORKSPACE=str(ws), SUTANDO_TEST_MODE="1")
            env.pop("MONITOR_PGID", None)
            asked = subprocess.Popen([sys.executable, str(wrapper), "--workspace", str(ws), "--repo", str(REPO),
                                      "retry", WID], env=env, start_new_session=True,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            retry = _Detached(ws / "retry.pid", ws)
            try:
                asked.wait(timeout=30)
                deadline = time.time() + 20
                while time.time() < deadline and not (ws / "restarted").exists():
                    retry.running()
                    time.sleep(0.2)
                log = (ws / "logs" / f"pool-retry-{WID}.log")
                detail = log.read_text() if log.exists() else asked.stderr.read().decode()
                self.assertTrue(retry.started(), "the detached retry never started: " + detail)
                self.assertTrue((ws / "restarted").exists(), "the seat was never restarted: " + detail)
                # It lifts the pause again as its last step: only its end shows what it leaves, and frees the folder.
                deadline = time.time() + 30
                while time.time() < deadline and retry.running():
                    time.sleep(0.05)
                self.assertFalse(retry.running(), "the detached retry never ended")
            finally:
                retry.end()
            self.assertEqual((ws / "paused").read_text(), "0", "the seat was left paused")
            pid = int((ws / "watcher.pid").read_text())
            deadline = time.time() + 5
            while time.time() < deadline and _alive(pid):
                time.sleep(0.1)
            self.assertFalse(_alive(pid), "the asking session was closed, as live")

    def test_the_clean_up_ends_only_its_own_process_never_one_that_was_given_its_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            record, killed, at = Path(tmp) / "retry.pid", [], {}
            own = ("Sat Dec 26 10:00:00 2026", f"python3 {tmp}/pool_manage_wrapper.py --workspace {tmp} --in-place")

            def detached():
                return _Detached(record, tmp, look=lambda pid: at.get(pid), kill=lambda pid, sig: killed.append(pid))

            never = detached()
            never.end()
            self.assertEqual((never.started(), never.running(), killed), (False, False, []), "nothing was recorded")
            record.write_text("4242")
            others = {"another program": ("Sat Dec 26 10:00:07 2026", "/usr/bin/some-editor notes.txt"),
                      "another test's retry": (own[0], own[1].replace(tmp, "/elsewhere")),
                      "the same command, started later": ("Sat Dec 26 10:00:07 2026", own[1]),
                      "nobody": None}
            for who, now in others.items():
                with self.subTest(who):
                    seen = detached()
                    at[4242] = own
                    self.assertTrue(seen.running())
                    at[4242] = now
                    self.assertFalse(seen.running())
                    seen.end()
                    self.assertEqual(killed, [])
            at[4242] = others["another program"]  # taken over before the test looked for the first time
            detached().end()
            self.assertEqual(killed, [])

            def silent(pid):
                raise RuntimeError("ps could not say")
            unsure = _Detached(record, tmp, look=silent, kill=lambda pid, sig: killed.append(pid))
            self.assertRaisesRegex(RuntimeError, "ps could not say", unsure.end)
            self.assertEqual(killed, [], "in doubt nothing is killed, and the test says so")
            at[4242] = own
            detached().end()
            self.assertEqual(killed, [4242])


if __name__ == "__main__":
    unittest.main()
