#!/usr/bin/env python3
"""One reader picks the launchers a host starts with: `powershell` or `posix`.

`resolve_launch_route` (src/sutando_config.py; shell: `scripts/sutando-config.sh launch-route`)
answers `posix` on macOS and Linux always, and `powershell` on Windows unless the host sets
`launch.windows_route: "posix"`. `src/startup.sh` refuses to start on Windows without that opt-in.

Run: python3 tests/launch-route.test.py
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

import sutando_config  # noqa: E402

WINDOWS = sys.platform in sutando_config._WINDOWS_PLATFORMS
WINDOWS_NAMES = ("win32", "cygwin", "msys")


def _bash():
    """Git for Windows' bash on Windows: a bare `bash` there can be the WSL launcher."""
    git = shutil.which("git") if WINDOWS else None
    for up in (Path(git).resolve().parents[1:3] if git else ()):
        if (up / "bin" / "bash.exe").is_file():
            return str(up / "bin" / "bash.exe")
    return "bash"


def _repo(tmp, local=None, local_text=None):
    """A config root: tracked defaults with no launch key, plus an optional local file."""
    root = Path(tmp)
    (root / "sutando.config.json").write_text(json.dumps({"workspace": {"path": str(root / "ws")}}))
    if local is not None:
        (root / "sutando.config.local.json").write_text(json.dumps(local))
    if local_text is not None:
        (root / "sutando.config.local.json").write_text(local_text)
    return root


def _workspace_env(ws, route=None):
    """Point a child's loader at a workspace layer through the loader's test-mode seam."""
    body = {} if route is None else {"launch": {"windows_route": route}}
    (Path(ws) / "sutando.config.local.json").write_text(json.dumps(body))
    env = dict(os.environ)
    env.update({"SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(ws), "PYTHONNOUSERSITE": "1"})
    return env


class Policy(unittest.TestCase):
    def setUp(self):
        sutando_config._reset_cache_for_tests()
        self.addCleanup(sutando_config._reset_cache_for_tests)
        self.tmp = tempfile.mkdtemp(prefix="launch-route-")

    def _resolve(self, root, platform):
        sutando_config._reset_cache_for_tests()
        with redirect_stderr(io.StringIO()) as err:
            got = sutando_config.resolve_launch_route(root, platform=platform)
        return got, err.getvalue()

    def test_the_shipped_defaults_name_no_route(self):
        shipped = json.loads((REPO / "sutando.config.json").read_text())
        self.assertNotIn("launch", shipped, "the tracked defaults must not move any host off its route")

    def test_windows_is_powershell_by_default(self):
        for local in (None, {}, {"launch": {}}, {"launch": None}, {"launch": {"windows_route": "powershell"}}):
            with self.subTest(local=local):
                self.assertEqual(self._resolve(_repo(self.tmp, local), "win32"), ("powershell", ""))

    def test_every_python_on_a_windows_host_gives_the_same_answer(self):
        self.assertEqual(sutando_config._WINDOWS_PLATFORMS, WINDOWS_NAMES)
        for local, want in ((None, "powershell"), ({"launch": {"windows_route": "posix"}}, "posix"),
                            ({"launch": {"windows_route": "bash"}}, "powershell")):
            got = {name: self._resolve(_repo(self.tmp, local), name)[0] for name in WINDOWS_NAMES}
            self.assertEqual(got, dict.fromkeys(WINDOWS_NAMES, want), local)
        got, err = self._resolve(_repo(self.tmp, local_text="[1]"), "cygwin")
        self.assertEqual(got, "powershell")
        self.assertIn("cannot read launch.windows_route", err)

    def test_windows_opts_in_to_posix(self):
        root = _repo(self.tmp, {"launch": {"windows_route": "posix"}})
        self.assertEqual(self._resolve(root, "win32"), ("posix", ""))

    def test_the_workspace_layer_can_opt_in(self):
        root = _repo(self.tmp)
        ws = root / "ws"
        ws.mkdir()
        (ws / "sutando.config.local.json").write_text(json.dumps({"launch": {"windows_route": "posix"}}))
        self.assertEqual(self._resolve(root, "win32")[0], "posix")

    def test_macos_and_linux_are_posix_whatever_the_config_says(self):
        for platform in ("darwin", "linux", "freebsd14"):
            for route in ("powershell", "posix", "nonsense", 7):
                with self.subTest(platform=platform, route=route):
                    root = _repo(self.tmp, {"launch": {"windows_route": route}})
                    self.assertEqual(self._resolve(root, platform), ("posix", ""))

    def test_an_unknown_value_keeps_powershell_and_says_so(self):
        for val in ("bash", "POSIX", "", True, 1, ["posix"]):
            with self.subTest(val=val):
                got, err = self._resolve(_repo(self.tmp, {"launch": {"windows_route": val}}), "win32")
                self.assertEqual(got, "powershell")
                self.assertIn("launch.windows_route must be one of powershell, posix", err)

    def test_an_unreadable_config_keeps_powershell_and_never_raises(self):
        for text in ('{"launch": {"windows_route": "posix"', '{"launch": "posix"}', "[1]"):
            with self.subTest(text=text):
                got, err = self._resolve(_repo(self.tmp, local_text=text), "win32")
                self.assertEqual(got, "powershell")
                self.assertIn("cannot read launch.windows_route", err)

    def test_the_default_platform_is_this_host(self):
        sutando_config._reset_cache_for_tests()
        got = sutando_config.resolve_launch_route(_repo(self.tmp))
        self.assertEqual(got, "powershell" if WINDOWS else "posix")

    def test_launch_is_a_known_object_key(self):
        self.assertIn("launch", sutando_config._KNOWN_TOP_LEVEL_KEYS)
        self.assertIn("launch", sutando_config._OBJECT_TOP_LEVEL_KEYS)
        schema = json.loads((REPO / "docs" / "sutando-config.schema.json").read_text())
        route = schema["properties"]["launch"]["properties"]["windows_route"]
        self.assertEqual(sorted(route["enum"]), sorted(sutando_config._LAUNCH_ROUTES))
        self.assertEqual(route["default"], "powershell")


class ShellReader(unittest.TestCase):
    def _run(self, env):
        return subprocess.run([_bash(), (REPO / "scripts" / "sutando-config.sh").as_posix(), "launch-route"],
                              env=env, capture_output=True, text=True, timeout=120)

    def test_the_shell_reader_gives_the_python_answer(self):
        with tempfile.TemporaryDirectory() as ws:
            r = self._run(_workspace_env(ws))
            self.assertEqual(r.stdout, "powershell" if WINDOWS else "posix", r.stderr)
            r = self._run(_workspace_env(ws, "posix"))
            self.assertEqual(r.stdout, "posix", r.stderr)

    def test_a_cygwin_or_msys_python_reads_the_same_config_the_same_way(self):
        code = ("import sys; sys.platform = sys.argv[1]; sys.path.insert(0, sys.argv[2]); "
                "from sutando_config import resolve_launch_route; print(resolve_launch_route(), end='')")
        with tempfile.TemporaryDirectory() as ws:
            for route, want in ((None, "powershell"), ("posix", "posix")):
                env = _workspace_env(ws, route)
                got = {name: subprocess.run([sys.executable, "-c", code, name, str(REPO / "src")], env=env,
                                            capture_output=True, text=True, timeout=120).stdout
                       for name in WINDOWS_NAMES}
                self.assertEqual(got, dict.fromkeys(WINDOWS_NAMES, want), route)

    def _run_copy(self, name, route):
        """The reader in a checkout copied under `name`, asked from a working folder outside it."""
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as ws:
            root = Path(tmp) / name
            for rel in ("scripts/sutando-config.sh", "scripts/python-binary.sh", "src/sutando_config.py",
                        "sutando.config.json"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(REPO / rel, root / rel)
            env = _workspace_env(ws, route)
            env["SUTANDO_PY"] = sys.executable
            return subprocess.run([_bash(), (root / "scripts" / "sutando-config.sh").as_posix(), "launch-route"],
                                  cwd=ws, env=env, capture_output=True, text=True, timeout=120)

    def test_the_reader_answers_from_a_working_folder_outside_the_checkout(self):
        for route, want in ((None, "powershell" if WINDOWS else "posix"), ("posix", "posix")):
            r = self._run_copy("checkout", route)
            self.assertEqual((r.returncode, r.stdout), (0, want), r.stderr)

    def test_a_checkout_path_with_an_apostrophe_or_a_space_is_read_as_data(self):
        for name in ("it's here", 'a "quoted" one' if not WINDOWS else "a $HOME one"):
            for route, want in ((None, "powershell" if WINDOWS else "posix"), ("posix", "posix")):
                r = self._run_copy(name, route)
                self.assertEqual((r.returncode, r.stdout), (0, want), f"{name}: {r.stderr}")

    def test_usage_lists_the_subcommand(self):
        text = (REPO / "scripts" / "sutando-config.sh").read_text(encoding="utf-8")
        self.assertIn("|launch-route|", text)


def _startup_sh_guard():
    text = (REPO / "src" / "startup.sh").read_text(encoding="utf-8")
    found = re.findall(r'^case "\$\(uname -s\)" in MINGW\*\|MSYS\*\|CYGWIN\*\)\n.*?^esac\n', text, re.S | re.M)
    return text, found


class StartupShGuard(unittest.TestCase):
    def test_one_guard_and_it_runs_before_any_workspace_write(self):
        text, found = _startup_sh_guard()
        self.assertEqual(len(found), 1)
        self.assertLess(text.index(found[0]), text.index("# Must run after the PY-validity abort"))
        self.assertGreater(text.index(found[0]), text.index('if [ -z "$PY" ]; then'))

    def _run_guard(self, env):
        script = 'REPO="$1"\n' + _startup_sh_guard()[1][0] + "echo started\n"
        return subprocess.run([_bash(), "-c", script, "guard", REPO.as_posix()], env=env,
                              capture_output=True, text=True, timeout=120)

    def test_the_guard_stops_windows_without_the_opt_in_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as ws:
            plain = self._run_guard(_workspace_env(ws))
            opted = self._run_guard(_workspace_env(ws, "posix"))
        self.assertEqual((opted.returncode, opted.stdout), (0, "started\n"), opted.stderr)
        if WINDOWS:
            self.assertEqual((plain.returncode, plain.stdout), (1, ""), plain.stderr)
            self.assertIn("pwsh -File src/startup.ps1", plain.stderr)
            self.assertIn("launch.windows_route", plain.stderr)
        else:
            self.assertEqual((plain.returncode, plain.stdout), (0, "started\n"), plain.stderr)


def _restart_sh_guard():
    text = (REPO / "src" / "restart.sh").read_text(encoding="utf-8")
    return text, re.findall(r'^if \[ "\$\{1:-\}" != "--stop-only" \]; then\n  case "\$\(uname -s\)" in MINGW.*?^fi\n',
                            text, re.S | re.M)


class RestartShGuard(unittest.TestCase):
    def test_one_guard_and_it_runs_before_anything_is_stopped(self):
        text, found = _restart_sh_guard()
        self.assertEqual(len(found), 1)
        for effect in ('_shutdown_state mark "', "voice-lock.py", "\npkill ", "deliberate-restart", "core_heartbeat.py"):
            self.assertLess(text.index(found[0]), text.index(effect), effect)

    def _run_guard(self, env, *args, uname="", repo=REPO):
        script = 'REPO="$1"; shift\n' + (f"uname() {{ echo {uname}; }}\n" if uname else "") + \
            _restart_sh_guard()[1][0] + "echo stopping\n"
        return subprocess.run([_bash(), "-c", script, "guard", Path(repo).as_posix(), *args], env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)

    def test_windows_without_the_opt_in_stops_nothing_and_every_other_host_goes_on(self):
        with tempfile.TemporaryDirectory() as ws:
            for args in ((), ("--rebuild-app",)):
                plain = self._run_guard(_workspace_env(ws), *args)
                if WINDOWS:
                    self.assertEqual((plain.returncode, plain.stdout), (1, ""), plain.stderr)
                    self.assertIn("nothing was stopped", plain.stderr)
                    self.assertIn("pwsh -File src/restart.ps1", plain.stderr)
                else:
                    self.assertEqual((plain.returncode, plain.stdout, plain.stderr), (0, "stopping\n", ""))
            opted = self._run_guard(_workspace_env(ws, "posix"))
            self.assertEqual((opted.returncode, opted.stdout), (0, "stopping\n"), opted.stderr)

    def test_a_stop_without_a_restart_is_never_refused(self):
        with tempfile.TemporaryDirectory() as ws:
            r = self._run_guard(_workspace_env(ws), "--stop-only")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "stopping\n", ""))

    def test_macos_and_linux_never_read_the_route(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as empty:
            for name in ("Darwin", "Linux"):
                r = self._run_guard(_workspace_env(ws), uname=name, repo=empty)     # no reader there to ask
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "stopping\n", ""), name)


class StartupPs1Guard(unittest.TestCase):
    def test_startup_ps1_asks_the_reader_before_it_resolves_the_workspace(self):
        text = (REPO / "src" / "startup.ps1").read_text(encoding="utf-8")
        guard = "if ((Resolve-SutandoLaunchRoute) -ne 'powershell') {"
        self.assertEqual(text.count(guard), 1)
        self.assertLess(text.index('. "$PSScriptRoot/workspace_default.ps1"'), text.index(guard))
        self.assertLess(text.index(guard), text.index("$WORKSPACE = Resolve-SutandoWorkspace"))
        self.assertIn("bash src/startup.sh", text[text.index(guard):text.index(guard) + 300])


if __name__ == "__main__":
    unittest.main()
