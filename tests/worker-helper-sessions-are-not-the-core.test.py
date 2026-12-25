#!/usr/bin/env python3
"""A worker's helper sessions share the core's tmux server, whose environment holds the core's
mark: on a first setup, none of them may be given the app's own login file."""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "worker-pool" / "scripts"
sys.path[:0] = [str(SCRIPTS), str(REPO / "src")]
spec = importlib.util.spec_from_file_location("pool_remedy", SCRIPTS / "pool_remedy.py")
rem = importlib.util.module_from_spec(spec)
sys.modules["pool_remedy"] = rem
spec.loader.exec_module(rem)

WID = "7c54b230a8d94ea9b86f52d70134ac68"
LAUNCHER = SCRIPTS / "launch-codex-worker-session.sh"


def observer_env_args() -> list:
    """The `-e` arguments the Codex worker launcher starts its observer session with."""
    line = re.search(r'new-session -d -s "\$\{SESSION\}-observer"(.*?)\\\n', LAUNCHER.read_text())
    return shlex.split(line.group(1))


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class TestHelperSessions(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="hs", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.sock = self.dir / "s"
        login = self.dir / "app" / "channels" / "ag2space" / ".env"
        login.parent.mkdir(parents=True)
        login.write_text('REMOTE_TASK_TOKEN="fake-app-token"\n')
        env = {"PATH": os.environ["PATH"], "HOME": str(self.dir), "SUTANDO_CORE_SESSION": "1",
               "SUTANDO_APP_SUPPORT": str(self.dir / "app")}
        self.addCleanup(self._tmux, "kill-server")
        subprocess.run(["tmux", "-S", str(self.sock), "-f", "/dev/null", "new-session", "-d", "-s", "core",
                        "sleep", "60"], env=env, check=True, timeout=15)

    def _tmux(self, *args):
        return subprocess.run(["tmux", "-S", str(self.sock), *args], capture_output=True, text=True, timeout=15)

    def _login_seen_by(self, name: str, env_args: list) -> str:
        """What the login lookup answers inside a session started with `env_args`."""
        out = self.dir / f"{name}.out"
        code = ("import channel_env_resolve as c; "
                f"print(c.resolve_channel_env({str(self.dir / 'none')!r}, 'ag2space'))")
        probe = (f"cd {shlex.quote(str(REPO / 'src'))} && {shlex.quote(sys.executable)} -c {shlex.quote(code)}"
                 f" > {out}.tmp 2>&1; mv {out}.tmp {out}")
        got = self._tmux("new-session", "-d", "-s", name, *env_args, "bash", "-c", probe)
        self.assertEqual(got.returncode, 0, got.stderr)
        deadline = time.monotonic() + 30
        while not out.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        return out.read_text().strip()

    def test_the_core_gets_the_login_and_a_workers_helpers_do_not(self):
        self.assertTrue(self._login_seen_by("control", []).endswith("/channels/ag2space/.env"))
        argv = rem.input_watch_command(self.dir, REPO, WID, self.sock, "")
        watch = argv[argv.index("-s") + 2:argv.index("bash")]
        self.assertEqual(self._login_seen_by("watch", watch), "None")
        self.assertEqual(self._login_seen_by("observer", observer_env_args()), "None")


if __name__ == "__main__":
    unittest.main()
