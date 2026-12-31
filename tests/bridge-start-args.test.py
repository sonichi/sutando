#!/usr/bin/env python3
"""A bridge file run with --help or an unknown argument prints its usage and ends, and a second bridge on the same
login does not start.

The real files run here, so a mistake must not reach a service: each child gets a made-up login, an empty home, and a
Python that ends with BREACH at the first connection, child process or lock.

Run: python3 tests/bridge-start-args.test.py
"""
from _helpers.hermetic_env import isolated_child_env, isolate_os_environ

isolate_os_environ()

import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")]
import bridge_args  # noqa: E402

BREACH, LOGIN = 97, "made-up-login-0001"
FENCE = f"""
import fcntl, os, socket, subprocess, sys
def stop(what):
    def ended(*a, **k):
        os.write(2, ("BREACH: " + what).encode())
        os._exit({BREACH})
    return ended
socket.socket.connect = socket.create_connection = socket.getaddrinfo = stop("connect")
subprocess.Popen = stop("child process")
fcntl.flock = stop("lock")
"""


class Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "fence").mkdir()
        (self.root / "fence" / "sitecustomize.py").write_text(FENCE)
        (self.root / "ws").mkdir()

    def run_file(self, *argv, module=False):
        env = isolated_child_env(DISCORD_BOT_TOKEN=LOGIN, SLACK_BOT_TOKEN="xoxb-" + LOGIN, SLACK_APP_TOKEN="xapp-" + LOGIN,
                                 TELEGRAM_BOT_TOKEN=LOGIN, REMOTE_TASK_TOKEN="https://gateway.invalid|" + LOGIN,
                                 SUTANDO_WORKSPACE=str(self.root / "ws"), SUTANDO_TEST_MODE="1", HOME=str(self.root / "home"),
                                 AGENT_CONNECT_STATE_DIR=str(self.root / "ws"),
                                 PYTHONPATH=os.pathsep.join([str(self.root / "fence"), str(REPO / "packages" / "ag2-sparrow")]))
        (self.root / "home").mkdir(exist_ok=True)
        return subprocess.run([sys.executable, *argv], cwd=self.root, env=env, capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)

    def bridges(self):
        for name in ("discord-bridge", "slack-bridge", "telegram-bridge", "remote-gateway-bridge", "remote-relay-bridge"):
            yield name, (str(REPO / "src" / f"{name}.py"),)
        yield "ag2-sparrow", ("-m", "ag2_sparrow")

    def test_help_and_an_unknown_argument_start_nothing(self):
        for name, file in self.bridges():
            for words, code in ((("--help",), 0), (("-h",), 0), (("--hlep",), 64), (("--version",), 64), *([(("start",), 64)] if name == "ag2-sparrow" else [])):
                with self.subTest(bridge=name, words=words):
                    done = self.run_file(*file, *words)
                    said = done.stdout if code == 0 else done.stderr
                    self.assertEqual((done.returncode, "Usage: " in said, "BREACH" in done.stderr), (code, True, False), done.stderr[-600:])
                    self.assertNotIn(LOGIN, done.stdout + done.stderr)
                    if name.endswith("bridge"):
                        self.assertEqual(list((self.root / "ws").rglob("*")), [], "nothing was written either")

    def test_a_workers_launcher_starts_the_bridge_with_its_own_words_still_there(self):
        """As sparrow_agent_bridge starts them: the lane loader by path, the packaged bridge as a module."""
        for start in (f"runpy.run_path({str(REPO / 'src' / 'remote-gateway-bridge.py')!r}, run_name='__main__')",
                      "runpy.run_module('ag2_sparrow.remote_gateway_bridge', run_name='__main__', alter_sys=True)"):
            for words, begins in ((["/w/agents/a.bridge/worker.json"], True), (["--help"], False)):
                with self.subTest(start=start, words=words):
                    done = self.run_file("-c", f"import runpy, sys; sys.argv[0] = 'sparrow_agent_bridge.py'; {start}", *words)
                    self.assertEqual((done.returncode, "BREACH" in done.stderr), (BREACH, True) if begins else (0, False), done.stderr[-400:])

    def test_no_word_that_was_passed_is_printed(self):
        """A login or a message typed by mistake reaches neither the terminal nor a start log."""
        script = (REPO / "packages" / "ag2-sparrow" / "tools" / "build_linux_binary.sh").read_text()
        binary = self.root / "ag2-sparrow.py"
        binary.write_text(re.search(r"<<'EOF'\n(.*?)\nEOF\n", script, re.S).group(1))
        sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow" / "tools"))
        import build_zipapp
        entries = [*self.bridges(), ("linux binary", (str(binary),)), ("zipapp", (str(build_zipapp.build(self.root / "out" / "s.pyz")),))]
        token, message = "dummy-token-7f3a", "dummy message text"
        for name, file in entries:
            for words in ((f"--{token}",), (f"--token={token}", message), ("--hlep", token, message)):
                with self.subTest(entry=name, words=words):
                    done = self.run_file(*file, *words)
                    self.assertEqual(done.returncode, 64, done.stderr[-300:])
                    for said in (token, message, "--hlep", "--token"):
                        self.assertNotIn(said, done.stdout + done.stderr)
        discord = str(REPO / "src" / "discord-bridge.py")
        for words in (("send", message), ("send", token), ("edit", token, message), ("sned", token, message),
                      ("send", "1", "--body-file", "/nowhere", message, token)):
            with self.subTest(entry="discord", words=words):
                done = self.run_file(discord, *words)
                self.assertEqual((done.returncode, token in done.stdout + done.stderr, message in done.stdout + done.stderr), (1 if "--body-file" in words else 64, False, False))

    def test_the_linux_binarys_start_file(self):
        """The file build_linux_binary.sh writes, run as it is; the binary itself is smoke-tested where it is built."""
        script = (REPO / "packages" / "ag2-sparrow" / "tools" / "build_linux_binary.sh").read_text()
        start = self.root / "ag2-sparrow.py"
        start.write_text(re.search(r"<<'EOF'\n(.*?)\nEOF\n", script, re.S).group(1))
        for words, code in ((["--help"], 0), (["--hlep"], 64), (["status"], 64), ([], BREACH)):
            with self.subTest(words=words):
                done = self.run_file(str(start), *words)
                self.assertEqual((done.returncode, "BREACH" in done.stderr), (code, code == BREACH), done.stderr[-400:])

    def test_a_word_is_no_bridge_start_either(self):
        for name in ("discord-bridge", "slack-bridge", "telegram-bridge"):
            with self.subTest(bridge=name):
                self.assertEqual(self.run_file(str(REPO / "src" / f"{name}.py"), "start").returncode, 64)

    def test_the_discord_commands_with_too_few_words_do_not_start_the_bridge(self):
        file = str(REPO / "src" / "discord-bridge.py")
        for words, code in ((("send",), 64), (("send", "1"), 64), (("send", "--help"), 0), (("edit", "1", "2"), 64), (("edit",), 64)):
            with self.subTest(words=words):
                self.assertEqual(self.run_file(file, *words).returncode, code)


class Check(unittest.TestCase):
    def test_what_passes(self):
        for argv, kw in ((["b.py"], {}), (["b.py", "send", "1", "words", "--help"], {"commands": {"send": 2}}),
                         (["b.py", "/w/agents/a.bridge/worker.json"], {"flags_only": True})):
            self.assertIsNone(bridge_args.check(argv, "Usage: b.py", **kw))
        for argv, code in ((["b.py", "x"], 64), (["b.py", "x", "--help"], 64), (["b.py", "--help"], 0), (["b.py", "send", "-h"], 0)):
            with self.assertRaises(SystemExit) as ended, mock.patch("sys.stderr"), mock.patch("sys.stdout"):
                bridge_args.check(argv, "Usage: b.py", commands={"send": 2})
            self.assertEqual(ended.exception.code, code, argv)

    def test_the_packaged_command(self):
        from ag2_sparrow import command, remote_gateway_bridge as gateway
        for words, code in ((["--help"], 0), (["--hlep"], 64), (["start"], 64), ([], None)):
            with mock.patch.object(gateway, "run", return_value=None) as run, mock.patch("sys.stdout"), mock.patch("sys.stderr"), \
                    mock.patch.object(sys, "argv", ["ag2-sparrow", *words]):
                try:
                    ended = command.main()
                except SystemExit as e:
                    ended = e.code
            self.assertEqual((ended, run.called), (code, code is None), words)

    def test_the_packaged_bridge(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, AGENT_CONNECT_STATE_DIR=d):
            from ag2_sparrow import remote_gateway_bridge as gateway
            for words, code in ((["--help"], 0), (["--hlep"], 64), (["/w/agents/a.bridge/worker.json"], None)):
                with mock.patch.object(gateway, "main", return_value=None) as main, mock.patch("sys.stdout"), \
                        mock.patch("sys.stderr"), mock.patch.object(sys, "argv", ["ag2-sparrow", *words]):
                    try:
                        ended = gateway.run()
                    except SystemExit as e:
                        ended = e.code
                self.assertEqual((ended, main.called), (code, code is None), words)


HOLD = """
import sys
sys.path.insert(0, sys.argv[1])
import single_instance
single_instance.acquire(sys.argv[2], sys.argv[3])
print("holding", flush=True)
sys.stdin.read()
"""


class OneLogin(unittest.TestCase):
    def test_a_process_that_starts_again_is_no_second_bridge(self):
        import single_instance as si
        login = f"{LOGIN}-{os.getpid()}"
        for workspace in ("one", "two"):
            with mock.patch.dict(os.environ, SUTANDO_WORKSPACE=str(self.root / workspace), SUTANDO_TEST_MODE="1"), \
                    mock.patch.object(si, "LOGIN_LOCKS", self.root / "logins"):
                si.acquire("discord-bridge", login)
        self.assertEqual(len(list((self.root / "logins").iterdir())), 1)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "home").mkdir()

    def bridge(self, workspace, login, name="discord-bridge"):
        """A bridge's start, as far as its locks: (the process, whether it holds them)."""
        env = isolated_child_env(HOME=str(self.root / "home"), SUTANDO_WORKSPACE=str(self.root / workspace), SUTANDO_TEST_MODE="1")
        child = subprocess.Popen([sys.executable, "-c", HOLD, str(REPO / "src"), name, login], env=env, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def end():
            if child.poll() is None:
                child.kill()
            child.communicate()
        self.addCleanup(end)
        return child, child.stdout.readline().strip() == "holding"

    def test_a_second_bridge_on_the_same_login_does_not_start(self):
        first, held = self.bridge("one", LOGIN)
        self.assertTrue(held)
        for workspace, why in (("two", "already uses this login"), ("one", "another instance already holds the lock")):
            second, held = self.bridge(workspace, LOGIN)
            _, said = second.communicate(timeout=20)
            self.assertEqual((held, second.returncode, why in said), (False, 75, True), said)
        words = self.refused("two")
        self.assertIn(f"already uses this login (pid {first.pid}, from {REPO})", words)
        self.assertIsNone(self.refused("one"), "the workspace whose bridge runs has nothing to say")
        self.assertTrue(self.bridge("three", "another-login")[1], "another login is another bridge")
        self.assertTrue(self.bridge("four", LOGIN, "telegram-bridge")[1])
        first.kill()
        first.wait()
        self.assertIsNone(self.refused("two"), "the bridge it was refused for is gone")
        self.assertTrue(self.bridge("two", LOGIN)[1], "and the next one starts once the first is gone")
        self.assertFalse((self.root / "two" / "state" / "locks" / "discord-bridge.refused").exists())
        locks = list((self.root / "home").rglob("*.lock"))
        self.assertEqual(len(locks), 3)
        self.assertNotIn(LOGIN, "".join(p.name + p.read_text() for p in locks), "the login is in no name and no file")

    def refused(self, workspace):
        import single_instance as si

        def alive(pid):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            return True
        return si.refused_words("discord-bridge", self.root / workspace, alive)

    def test_a_start_while_the_old_bridge_is_stopping_waits_for_it(self):
        first, held = self.bridge("one", LOGIN)
        self.assertTrue(held)
        stop = threading.Timer(1.5, first.kill)
        stop.start()
        self.addCleanup(stop.join)
        self.assertTrue(self.bridge("one", LOGIN)[1], "none running would be the worst end of an update")

    def test_startup_without_the_launcher_waits_for_an_old_bridge_that_is_slow_to_stop(self):
        """The three lines of startup.sh that start a bare bridge, with a stand-in that takes the real locks."""
        startup = (REPO / "src" / "startup.sh").read_text()
        for name, python in (("telegram", "TGPY"), ("discord", "PYTHON_WITH_DISCORD"), ("slack", "PYTHON_WITH_SLACK")):
            line, = re.findall(rf'^ *(SUTANDO_BRIDGE_HANDOVER_S=.*"\${python}" src/{name}-bridge\.py >.*&)$', startup, re.M)
            with self.subTest(bridge=name):
                self.setUp()
                (self.root / "src").mkdir()
                (self.root / "src" / f"{name}-bridge.py").write_text(
                    f"import sys, time\nsys.path.insert(0, {str(REPO / 'src')!r})\nimport single_instance\n"
                    f"single_instance.acquire({name + '-bridge'!r}, {LOGIN!r})\nprint('holding', flush=True)\ntime.sleep(60)\n")
                old, held = self.bridge("one", LOGIN, f"{name}-bridge")
                self.assertTrue(held)
                began = time.monotonic()
                env = isolated_child_env(HOME=str(self.root / "home"), SUTANDO_WORKSPACE=str(self.root / "one"), SUTANDO_TEST_MODE="1",
                                         LOGS_DIR=str(self.root), **{python: sys.executable})
                pid = int(subprocess.run(["bash", "-c", f"{line}\necho $!"], cwd=self.root, env=env, capture_output=True, text=True, timeout=10).stdout)
                self.addCleanup(lambda pid=pid: subprocess.run(["kill", str(pid)], capture_output=True))
                self.assertLess(time.monotonic() - began, 5, "the rest of the start is not held up")
                log = self.root / f"{name}-bridge.log"
                time.sleep(20 if name == "discord" else 7)      # longer than an ordinary start waits
                self.assertEqual(log.read_text(), "")
                old.kill()
                old.wait()
                for _ in range(50):
                    if "holding" in log.read_text():
                        break
                    time.sleep(0.1)
                self.assertIn("holding", log.read_text())

    def test_how_long_a_start_waits(self):
        import single_instance as si
        for said, want in ((None, 5.0), ("60", 60.0), ("0", 0.0), ("9999", 300.0), ("long", 5.0)):
            with mock.patch.dict(os.environ, {} if said is None else {si.HANDOVER_ENV: said}):
                self.assertEqual(si._handover_s(), want)

    def test_a_refusal_in_this_process(self):
        import single_instance as si

        class Ended(BaseException):
            pass
        lock, note = self.root / "a.lock", self.root / "a.refused"
        with mock.patch.object(si, "HANDOVER_S", 0.3), mock.patch.object(si.os, "_exit", side_effect=Ended), mock.patch("sys.stderr"):
            si._take(lock, "discord-bridge", "held")
            with self.assertRaises(Ended):
                si._take(lock, "discord-bridge", "held", refusal=note)
            self.assertEqual(note.read_text().strip(), str(lock))
            si._leave_refusal(self.root / "no-folder" / "x", lock)      # it cannot be recorded: said, not raised

    def test_a_home_that_cannot_be_written_does_not_keep_the_bridge_from_starting(self):
        (self.root / "home" / ".config").write_text("in the way")
        child, held = self.bridge("one", LOGIN)
        self.assertTrue(held)
        child.kill()
        self.assertIn("could not be taken", child.communicate()[1])


if __name__ == "__main__":
    unittest.main()
