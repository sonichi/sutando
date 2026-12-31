"""Contract for src/tmux_probe.has_session: True / False / None.

The stderr strings below are verbatim from tmux 3.6a (server, homebrew) and a
3.5a client (the desktop app's vendored engine/bin/tmux) against the same
socket. Absence is matched positively: the genuine misses are False; the
version-skew failure, a signalled client and an unrecognised message are None.
"""
import importlib.util
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import tmux_probe  # noqa: E402

_CLI_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "tmux-probe-cli.py")
_cli_spec = importlib.util.spec_from_file_location("tmux_probe_cli", _CLI_PATH)
tmux_probe_cli = importlib.util.module_from_spec(_cli_spec)
_cli_spec.loader.exec_module(tmux_probe_cli)


class _R:
    def __init__(self, rc, stderr=b""):
        self.returncode = rc
        self.stderr = stderr


class TestClassify(unittest.TestCase):
    def test_present(self):
        self.assertIs(tmux_probe.classify(0, b""), True)

    def test_unknown_session_is_absent(self):
        self.assertIs(tmux_probe.classify(1, b"can't find session: sutando-core\n"), False)

    def test_no_server_on_socket_is_absent(self):
        err = b"error connecting to /tmp/x.sock (No such file or directory)\n"
        self.assertIs(tmux_probe.classify(1, err), False)

    def test_no_server_running_form_is_absent(self):
        self.assertIs(tmux_probe.classify(1, b"no server running on /tmp/x.sock\n"), False)

    def test_connect_denied_is_unknown_not_absent(self):
        # The client could not observe the server; only "No such file" is a miss.
        for reason in (b"Permission denied", b"Operation not permitted", b"Connection refused"):
            err = b"error connecting to /tmp/x.sock (" + reason + b")\n"
            self.assertIsNone(tmux_probe.classify(1, err), reason)

    def test_bare_nonzero_without_stderr_is_unknown(self):
        # No recognised absence message = nothing observed, whatever the rc.
        self.assertIsNone(tmux_probe.classify(1, None))
        self.assertIsNone(tmux_probe.classify(1, ""))

    def test_signalled_client_is_unknown(self):
        self.assertIsNone(tmux_probe.classify(-9, b""))

    def test_unrecognised_message_is_unknown(self):
        self.assertIsNone(tmux_probe.classify(1, b"server version is too old for client\n"))

    def test_version_skew_client_is_unknown(self):
        self.assertIsNone(tmux_probe.classify(1, b"server exited unexpectedly\n"))
        self.assertIsNone(tmux_probe.classify(1, "protocol version mismatch (client 8, server 9)"))
        self.assertIsNone(tmux_probe.classify(1, b"lost server\n"))

    def test_rc_zero_wins_outright(self):
        self.assertIs(tmux_probe.classify(0, b"server exited unexpectedly\n"), True)

    def test_absence_needs_a_recognised_message_not_just_rc(self):
        self.assertIs(tmux_probe.classify(1, b"can't find session: x\n"), False)
        self.assertIsNone(tmux_probe.classify(1, b"something else entirely\n"))

    def test_unexecuted_is_unknown(self):
        self.assertIsNone(tmux_probe.classify(None, b""))


class TestConfirmAbsent(unittest.TestCase):
    """The multiplexer on Windows says nothing about a missing session; its session list has to."""

    def ask(self, listed, session="=core", returncode=1, stderr=b"", name="nt"):
        def list_sessions():
            if isinstance(listed, Exception):
                raise listed
            return listed
        with mock.patch.object(tmux_probe, "os", mock.Mock(name=name)) as fake:
            fake.name = name
            return tmux_probe.confirm_absent(returncode, stderr, session, list_sessions)

    def listing(self, text, returncode=0, stderr=b""):
        done = _R(returncode, stderr)
        done.stdout = text
        return done

    def test_a_silent_miss_is_absence_only_when_the_list_lacks_the_session(self):
        self.assertIs(self.ask(self.listing(b"other\r\nwork bench\r\n")), False)
        self.assertIs(self.ask(self.listing(b"other\nwork bench\n"), session="bench"), False)
        self.assertIsNone(self.ask(self.listing(b"other\ncore\n")))
        self.assertIsNone(self.ask(self.listing(b"other\nwork bench\n"), session="work bench"))

    def test_a_list_that_can_t_be_had_proves_nothing(self):
        for listed in (None, OSError("gone"), subprocess.TimeoutExpired("tmux", 1), self.listing(b"", 1)):
            self.assertIsNone(self.ask(listed), listed)
        self.assertIs(self.ask(self.listing(b"", 1, b"no server running on x")), False)

    def test_other_hosts_and_other_answers_never_ask_for_the_list(self):
        never = AssertionError("asked")
        self.assertIsNone(self.ask(never, name="posix"))
        self.assertIsNone(self.ask(never, stderr=b"server exited unexpectedly"))
        self.assertIsNone(self.ask(never, returncode=2))
        self.assertIs(self.ask(never, returncode=0), True)


class TestHasSession(unittest.TestCase):
    """Real body with subprocess.run stubbed on the shared module."""

    def _with_run(self, fake, **kw):
        orig = subprocess.run
        subprocess.run = fake
        try:
            return tmux_probe.has_session("s.sock", "core", **kw)
        finally:
            subprocess.run = orig

    def test_argv_and_timeout_reach_subprocess(self):
        seen = {}

        def fake(argv, **k):
            seen["argv"], seen["timeout"] = argv, k.get("timeout")
            return _R(0)
        self.assertIs(self._with_run(fake, timeout=8, tmux="/x/tmux"), True)
        self.assertEqual(seen["argv"], ["/x/tmux", "-u", "-S", "s.sock", "has-session", "-t", "=core"],
                         "-u: a client without a UTF-8 locale escapes a TAB in its output to _")
        self.assertEqual(seen["timeout"], 8)

    def test_an_already_exact_target_is_not_prefixed_twice(self):
        seen = {}

        def fake(argv, **k):
            seen["argv"] = argv
            return _R(0)
        orig = subprocess.run
        subprocess.run = fake
        try:
            tmux_probe.has_session("s.sock", "=core")
        finally:
            subprocess.run = orig
        self.assertEqual(seen["argv"][-1], "=core")

    def test_skew_stderr_is_unknown(self):
        self.assertIsNone(self._with_run(lambda *a, **k: _R(1, b"server exited unexpectedly\n")))

    def test_miss_is_false(self):
        self.assertIs(self._with_run(lambda *a, **k: _R(1, b"can't find session: core\n")), False)

    def test_double_without_stderr_is_unknown(self):
        class Bare:
            returncode = 1
        self.assertIsNone(self._with_run(lambda *a, **k: Bare()))

    def test_missing_binary_is_unknown(self):
        def boom(*a, **k):
            raise OSError("no tmux")
        self.assertIsNone(self._with_run(boom))

    def test_timeout_is_unknown(self):
        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="tmux", timeout=10)
        self.assertIsNone(self._with_run(boom))

    def test_real_binary_missing_is_unknown(self):
        self.assertIsNone(tmux_probe.has_session("s.sock", "core", tmux="/nonexistent-tmux-xyz"))


class TestTmuxBinary(unittest.TestCase):
    """A launchd/app PATH without Homebrew must still find tmux (false 'unknown' health)."""

    def test_path_hit_wins(self):
        with mock.patch.object(tmux_probe.shutil, "which", return_value="/x/bin/tmux"):
            self.assertEqual(tmux_probe.tmux_binary(), "/x/bin/tmux")

    def test_first_existing_candidate_when_not_on_path(self):
        with mock.patch.object(tmux_probe.shutil, "which", return_value=None), \
                mock.patch.object(tmux_probe.os.path, "exists",
                                  side_effect=lambda p: p == "/usr/local/bin/tmux"):
            self.assertEqual(tmux_probe.tmux_binary(), "/usr/local/bin/tmux")

    def test_bare_name_when_nothing_found(self):
        with mock.patch.object(tmux_probe.shutil, "which", return_value=None), \
                mock.patch.object(tmux_probe.os.path, "exists", return_value=False):
            self.assertEqual(tmux_probe.tmux_binary(), "tmux")

    def test_has_session_defaults_to_resolved_binary(self):
        seen = {}

        def fake(argv, **k):
            seen["argv0"] = argv[0]
            return _R(0)
        with mock.patch.object(tmux_probe, "tmux_binary", return_value="/resolved/tmux"), \
                mock.patch.object(tmux_probe.subprocess, "run", side_effect=fake):
            self.assertIs(tmux_probe.has_session("s.sock", "core"), True)
        self.assertEqual(seen["argv0"], "/resolved/tmux")

    @unittest.skipIf(os.name == "nt", "a shell script stands in for tmux")
    def test_has_session_finds_tmux_off_path_via_candidate(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            fake_tmux = os.path.join(d, "tmux")
            with open(fake_tmux, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(fake_tmux, 0o755)
            empty = os.path.join(d, "empty")
            os.mkdir(empty)
            with mock.patch.dict(os.environ, {"PATH": empty}), \
                    mock.patch.object(tmux_probe, "TMUX_CANDIDATES", (fake_tmux,)):
                self.assertIs(tmux_probe.has_session("s.sock", "core"), True)


class TestTmuxProbeCliMain(unittest.TestCase):
    """Direct calls to main() -- in-process, so coverage sees them (the
    subprocess-based TestTmuxProbeCli below proves the real end-to-end path,
    which coverage cannot instrument across a process boundary)."""

    def test_present_maps_to_0(self):
        with mock.patch.object(tmux_probe_cli, "has_session", return_value=True):
            self.assertEqual(tmux_probe_cli.main(["tmux-probe-cli.py", "s.sock", "=x"]), 0)

    def test_absent_maps_to_1(self):
        with mock.patch.object(tmux_probe_cli, "has_session", return_value=False):
            self.assertEqual(tmux_probe_cli.main(["tmux-probe-cli.py", "s.sock", "=x"]), 1)

    def test_unknown_maps_to_2(self):
        with mock.patch.object(tmux_probe_cli, "has_session", return_value=None):
            self.assertEqual(tmux_probe_cli.main(["tmux-probe-cli.py", "s.sock", "=x"]), 2)

    def test_bad_argv_maps_to_2_without_calling_has_session(self):
        with mock.patch.object(tmux_probe_cli, "has_session") as m:
            self.assertEqual(tmux_probe_cli.main(["tmux-probe-cli.py", "only-one"]), 2)
            m.assert_not_called()

    def test_args_reach_has_session_unchanged(self):
        with mock.patch.object(tmux_probe_cli, "has_session", return_value=True) as m:
            tmux_probe_cli.main(["tmux-probe-cli.py", "the.sock", "=the-session"])
            m.assert_called_once_with("the.sock", "=the-session")


class TestTmuxProbeCli(unittest.TestCase):
    """The CLI start-cli.sh's relay loop calls, exit code only: 0 PRESENT,
    1 confirmed ABSENT, 2 UNKNOWN. Proves the delegation, not a re-test of
    classify() -- that stays TestClassify's job."""

    CLI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "tmux-probe-cli.py")

    def _run(self, argv, path=None):
        env = dict(os.environ)
        if path is not None:
            env["PATH"] = path
        return subprocess.run([sys.executable, self.CLI, *argv], env=env,
                              capture_output=True, timeout=15).returncode

    @unittest.skipIf(os.name == "nt" and tmux_probe.tmux_binary() == "tmux", "no multiplexer to ask")
    def test_absent_when_socket_does_not_exist(self):
        self.assertEqual(self._run(["/tmp/sutando-test-no-such-sock", "=x"]), 1)

    def test_unknown_on_bad_argv(self):
        self.assertEqual(self._run(["only-one-arg"]), 2)

    def test_unknown_on_unrecognised_tmux_failure(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake = os.path.join(td, "tmux")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\necho 'refused: unrecognised' >&2\nexit 1\n")
            os.chmod(fake, 0o755)
            self.assertEqual(self._run(["s.sock", "=x"], path=td), 2)

    def test_present_and_absent_against_a_real_scratch_session(self):
        import shutil
        tmux = shutil.which("tmux")
        if tmux is None:
            self.skipTest("tmux not installed")
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            sock = os.path.join(td, "sock")
            subprocess.run([tmux, "-S", sock, "new-session", "-d", "-s", "clitest", "sleep 60"],
                           check=True)
            try:
                self.assertEqual(self._run([sock, "=clitest"]), 0)
                self.assertEqual(self._run([sock, "=nope"]), 1)
            finally:
                subprocess.run([tmux, "-S", sock, "kill-server"], check=False)

    def test_a_longer_session_sharing_the_name_is_not_the_session(self):
        import shutil
        tmux = shutil.which("tmux")
        if tmux is None:
            self.skipTest("tmux not installed")
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            sock = os.path.join(td, "sock")
            subprocess.run([tmux, "-S", sock, "new-session", "-d", "-s", "seat-input", "sleep 60"],
                           check=True)
            try:
                self.assertIs(tmux_probe.has_session(sock, "seat"), False)
                self.assertIs(tmux_probe.has_session(sock, "seat-input"), True)
            finally:
                subprocess.run([tmux, "-S", sock, "kill-server"], check=False)


class TestSocketSpelling(unittest.TestCase):
    def test_windows_spells_every_socket_with_forward_slashes(self):
        # psmux finds its server by this text.
        with mock.patch.object(tmux_probe.os, "name", "nt"), mock.patch.object(tmux_probe.os, "sep", "\\"), \
                mock.patch.object(tmux_probe.tempfile, "gettempdir", return_value="C:\\Users\\A B\\Temp"):
            with mock.patch.dict(os.environ, {"SUTANDO_TMUX_SOCKET": "D:\\x\\t.sock"}):
                self.assertEqual(tmux_probe.env_socket(), "D:/x/t.sock")
            with mock.patch.dict(os.environ, {"SUTANDO_TMUX_SOCKET": ""}):
                self.assertEqual(tmux_probe.env_socket(), "C:/Users/A B/Temp/sutando-tmux.sock")

    def test_has_session_reports_how_long_each_call_took(self):
        calls = []
        with mock.patch.object(tmux_probe.subprocess, "run", return_value=_R(0)):
            tmux_probe.has_session("/tmp/x", "core", tmux="tmux", calls=calls)
        self.assertEqual([(name, code) for name, _took, code in calls], [("has-session", 0)])
        self.assertGreaterEqual(calls[0][1], 0)


class TestDefaultSocket(unittest.TestCase):
    """The socket a reader assumes when SUTANDO_TMUX_SOCKET is unset must be the one the shell
    side resolves (`scripts/sutando-config.sh tmux-socket`), text for text."""

    REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")

    @unittest.skipIf(os.name == "nt", "the POSIX default")
    def test_posix_keeps_the_literal_default(self):
        self.assertEqual(tmux_probe.default_socket(), "/tmp/sutando-tmux.sock")
        self.assertEqual(tmux_probe.default_socket(), tmux_probe.POSIX_DEFAULT_SOCKET)

    @unittest.skipUnless(os.name == "nt", "Windows has no /tmp")
    def test_windows_names_the_temp_directory_with_forward_slashes(self):
        import tempfile
        sock = tmux_probe.default_socket()
        self.assertNotIn("\\", sock)
        self.assertTrue(sock.endswith("/sutando-tmux.sock"), sock)
        self.assertEqual(os.path.normcase(os.path.dirname(sock.replace("/", os.sep))),
                         os.path.normcase(tempfile.gettempdir().rstrip(os.sep)))
        self.assertNotEqual(sock, tmux_probe.POSIX_DEFAULT_SOCKET)

    @unittest.skipUnless(os.name == "nt", "the shell side spells it with cygpath there")
    def test_windows_agrees_with_the_shell_resolver(self):
        sys.path.insert(0, os.path.join(self.REPO, "src"))
        from host_bash import bash_exe
        env = {k: v for k, v in os.environ.items() if k != "SUTANDO_TMUX_SOCKET"}
        out = subprocess.run([bash_exe(), os.path.join(self.REPO, "scripts", "sutando-config.sh"), "tmux-socket"],
                             capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), tmux_probe.default_socket())


if __name__ == "__main__":
    unittest.main()
