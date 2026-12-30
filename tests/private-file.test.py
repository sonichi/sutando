#!/usr/bin/env python3
"""src/private_file.py: the one temp-and-replace writer for a private file, and its repair.

Pins:
  - on macOS and Linux a write is what it was: the mode is on the temp file before a byte is
    written, the replace is atomic, a failed write leaves no temp file;
  - on Windows (a fake Win32 layer here) a private file's temp is born with the protected list
    and an open mode (0644) is not; when that temp cannot be created nothing is written, the
    file already there keeps its bytes and its access, the caller gets NotPrivate, and the
    failure is recorded where health-check reads it, without contents;
  - `repair` changes only a regular file this user owns that another account can open, and only
    when every name it has is found and lies under a folder the caller trusts, by the identity
    of the folders above it; it says who lost access or which rule left the file alone, and
    never raises;
  - the three engine writers go through the helper, and a seat's repair names its two files only.
The Windows-only cases at the end need a real Windows host and are skipped elsewhere.
Hermetic: temp files, no network, no real credential.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import hermetic_env, isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
sys.path.insert(0, str(REPO / "shared"))
sys.path.insert(0, str(REPO / "src"))
import private_file as SRC  # noqa: E402
from ag2_sparrow import private_file as PACKAGED  # noqa: E402


class _Under:
    """The copy under test: every case runs against src/ and against the package's copy."""
    target = SRC

    def __getattr__(self, name):
        return getattr(type(self).target, name)

    def __setattr__(self, name, value):
        setattr(type(self).target, name, value)

    def __delattr__(self, name):
        delattr(type(self).target, name)


private_file = _Under()


class Case(unittest.TestCase):
    copy = SRC

    def setUp(self):
        _Under.target = self.copy

ME, OTHER, GROUP = "S-1-5-21-1-2-3-1001", "S-1-5-21-1-2-3-1002", "S-1-5-21-1-2-3-1050"
FULL, READ = 0x1F01FF, 0x120089
MINE = [(ME, FULL, 0, 0x10), (private_file.SYSTEM, FULL, 0, 0x10), (private_file.ADMINISTRATORS, FULL, 0, 0x10)]
SECRET = "TOKEN=do-not-print"
NOT_LISTED = "not all of its names could be listed"
NO_ROOT = "the app's data folder is not known"
OUTSIDE = "it has a name outside the app's data folder"
VOLUME = "\\\\?\\Volume{0a0a0a0a-0000-0000-0000-000000000001}"
APP = VOLUME + "\\Users\\u\\AppData\\Roaming\\app"
FIRST, SECOND = APP + "\\channels\\ag2space\\.env", APP + "\\workspace\\.cfg\\channels\\ag2space\\.env"


def above(path):
    """A fake folder identity is its exact path: every folder above `path`, nearest first."""
    parts = path.split("\\")
    return tuple("\\".join(parts[:n]) for n in range(len(parts) - 1, 0, -1))


class FakeWindows:
    """The Win32 layer's six methods, over ordinary files, recording what was asked. `names`
    are the final paths the listing gives (one, under APP, when not said); `folders` maps a
    root to its identity (its own path when absent, an error when None); `later` is what the facts read after the listing."""

    def __init__(self, facts=None, fail=None, names=None, folders=None, later=None):
        self.created, self.opened, self.set, self.closed, self.listed = [], [], [], 0, 0
        self._facts, self._fail, self._names, self._folders = facts, fail or {}, names, folders or {}
        self._later = later

    def _maybe_fail(self, step):
        if step in self._fail:
            raise self._fail[step]

    def create_private(self, name):
        self._maybe_fail("create")
        self.created.append(name)
        return os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)

    def open_existing(self, path):
        self._maybe_fail("open")
        self.opened.append(path)
        if self._facts is None:
            return None
        return private_file._Handle(lambda h: setattr(self, "closed", self.closed + 1), 7)

    def handle_of(self, fd):
        return 7

    def facts(self, handle):
        self._maybe_fail("facts")
        return self._later if self.listed and self._later is not None else self._facts

    def names(self, handle, links):
        self.listed += 1
        self._maybe_fail("names")
        return [(name, above(name)) for name in ([FIRST] if self._names is None else self._names)]

    def folder(self, path):
        final = self._folders.get(path, path)
        if final is None:
            raise OSError("no such folder")
        return final

    def set_private(self, handle, me):
        self._maybe_fail("set")
        self.set.append((handle, me))


@contextlib.contextmanager
def as_windows(record):
    with mock.patch.object(private_file, "_is_windows", lambda: True), \
            mock.patch.dict(os.environ, {private_file.PROBLEMS_ENV: str(record)}):
        yield


def enter(case, manager):
    """`TestCase.enterContext`, for the interpreters that lack it."""
    value = manager.__enter__()
    case.addCleanup(manager.__exit__, None, None, None)
    return value


def facts(aces=MINE, regular=True, links=1, owner=ME):
    return private_file.Facts(regular, links, owner, ME, aces)


class PosixWrite(Case):
    def setUp(self):
        super().setUp()
        self.tmp = Path(enter(self, tempfile.TemporaryDirectory()))

    @unittest.skipIf(os.name == "nt", "mode bits are POSIX")
    def test_a_write_carries_its_mode_and_leaves_no_temp_file(self):
        for mode in (0o600, 0o644):
            path = self.tmp / f"f{mode:o}"
            private_file.replace_text(path, "one\n", mode)
            self.assertEqual((path.read_text(), stat.S_IMODE(path.stat().st_mode)), ("one\n", mode))
        private_file.replace_text(self.tmp / "f600", "two\n", 0o600, fsync=True, suffix=".tmp")
        self.assertEqual((self.tmp / "f600").read_text(), "two\n")
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["f600", "f644"])

    @unittest.skipIf(os.name == "nt", "mode bits are POSIX")
    def test_the_mode_is_on_the_temp_file_before_a_byte_is_written(self):
        seen = []
        real = os.fdopen

        def spy(fd, *a, **k):
            seen.append(stat.S_IMODE(os.fstat(fd).st_mode))
            return real(fd, *a, **k)

        with mock.patch.object(os, "fdopen", spy):
            private_file.replace_text(self.tmp / "s", SECRET, 0o600)
        self.assertEqual(seen, [0o600])

    def test_a_failed_write_leaves_the_old_file_and_no_temp(self):
        path = self.tmp / "kept"
        path.write_text("old")
        with mock.patch.object(os, "replace", side_effect=OSError("no")), self.assertRaises(OSError):
            private_file.replace_text(path, "new", 0o600)
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["kept"])
        self.assertEqual(path.read_text(), "old")

    def test_off_windows_the_layer_is_never_asked_and_repair_does_nothing(self):
        if os.name == "nt":
            self.skipTest("this is the other platforms' rule")
        win = FakeWindows(facts([*MINE, (GROUP, READ, 0, 0x10)]))
        private_file.replace_text(self.tmp / "p", "x", 0o600, win=win)
        self.assertEqual(private_file.repair(self.tmp / "p", win=win), private_file.Repair())
        self.assertEqual((win.created, win.opened, win.set), ([], [], []))


class WindowsWrite(Case):
    def setUp(self):
        super().setUp()
        self.tmp = Path(enter(self, tempfile.TemporaryDirectory()))
        self.record = self.tmp / "state" / "problems.jsonl"
        enter(self, as_windows(self.record))

    def test_a_private_file_is_born_with_the_protected_list_and_replaced(self):
        win, path = FakeWindows(), self.tmp / "token"
        path.write_text("old")
        private_file.replace_text(path, SECRET, 0o600, suffix=".tmp", win=win)
        self.assertEqual(path.read_text(), SECRET)
        self.assertEqual(len(win.created), 1, "the temp file was not created through the layer")
        made = Path(win.created[0])
        self.assertEqual(made.parent, self.tmp, "the temp file is beside its target, so the replace keeps its list")
        self.assertTrue(made.name.startswith(".token.") and made.name.endswith(".tmp"), made.name)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["token"])
        self.assertFalse(self.record.exists(), "nothing failed, so nothing is reported")

    def test_a_file_others_may_read_by_design_takes_the_folders_list(self):
        win = FakeWindows()
        private_file.replace_text(self.tmp / "declaration.json", "{}", 0o644, win=win)
        self.assertEqual(win.created, [], "0644 is not a private file")

    def test_a_private_file_that_cannot_be_created_writes_nothing_and_keeps_the_file_there(self):
        win, path, err = FakeWindows(fail={"create": OSError("denied")}), self.tmp / "token", io.StringIO()
        path.write_text("old")
        os.chmod(path, 0o600)
        before = (os.stat(path).st_ino, os.stat(path).st_mode, os.stat(path).st_mtime_ns)
        with contextlib.redirect_stderr(err), self.assertRaises(private_file.NotPrivate) as raised:
            private_file.replace_text(path, SECRET, 0o600, win=win)
        self.assertIsInstance(raised.exception, OSError, "a caller that handles a failed write handles this")
        self.assertEqual(path.read_text(), "old", "the new secret is not written under a wider list")
        self.assertEqual((os.stat(path).st_ino, os.stat(path).st_mode, os.stat(path).st_mtime_ns), before,
                         "the file there is the same file, with the same access")
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["state", "token"], "no temp file is left")
        said, problem = err.getvalue(), "not written: a private file could not be created (OSError)"
        self.assertEqual(said, f"private_file: {path}: {problem}\n")
        rows = private_file.recent_problems(self.record, since=0)
        self.assertEqual([(r["path"], r["problem"]) for r in rows], [(str(path), problem)])
        self.assertNotIn("do-not-print", said + self.record.read_text() + str(raised.exception))
        self.assertEqual(private_file.recent_problems(self.record, since=rows[0]["at"] + 1), [])

    def test_with_no_file_there_the_write_fails_and_no_file_appears(self):
        path = self.tmp / "token"
        for fd_of in (lambda: private_file.replace_text(path, SECRET, 0o600, win=FakeWindows(fail={"create": OSError("no")})),
                      lambda: private_file.open_temp(path, win=FakeWindows(fail={"create": OSError("no")}))):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(private_file.NotPrivate):
                fd_of()
            self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["state"])

    def test_a_report_that_cannot_be_made_does_not_let_the_write_through(self):
        path = self.tmp / "token"
        path.write_text("old")
        with mock.patch.object(private_file, "report", side_effect=RuntimeError("no report")), \
                self.assertRaises(RuntimeError):
            private_file.replace_text(path, SECRET, 0o600, win=FakeWindows(fail={"create": OSError("denied")}))
        with mock.patch.dict(os.environ, {private_file.PROBLEMS_ENV: str(self.tmp)}), \
                mock.patch.object(sys, "stderr", mock.Mock(write=mock.Mock(side_effect=OSError("closed")))), \
                self.assertRaises(private_file.NotPrivate):
            private_file.replace_text(path, SECRET, 0o600, win=FakeWindows(fail={"create": OSError("denied")}))
        self.assertEqual((path.read_text(), sorted(p.name for p in self.tmp.iterdir())), ("old", ["token"]))

    def test_a_file_others_may_read_by_design_is_written_whatever_the_layer_does(self):
        win = FakeWindows(fail={"create": OSError("denied")})
        private_file.replace_text(self.tmp / "declaration.json", "{}", 0o644, win=win)
        self.assertEqual(((self.tmp / "declaration.json").read_text(), win.created), ("{}", []))
        self.assertFalse(self.record.exists(), "an open file is not a private-file problem")

    def test_a_new_temp_file_that_gets_no_descriptor_is_closed_and_removed(self):
        made, other, closed = self.tmp / ".token.new", self.tmp / "token", []
        made.write_text("")
        other.write_text("old")
        layer = mock.Mock(k32=mock.Mock(CloseHandle=closed.append))
        refused = mock.Mock(open_osfhandle=mock.Mock(side_effect=OSError("no descriptor")))
        with mock.patch.dict(sys.modules, {"msvcrt": refused}), self.assertRaises(OSError):
            private_file._Windows._as_descriptor(layer, 41, str(made))
        self.assertEqual((closed, sorted(p.name for p in self.tmp.iterdir()), other.read_text()), ([41], ["token"], "old"),
                         "that handle is closed and that file alone is removed")
        given = mock.Mock(open_osfhandle=mock.Mock(return_value=9))
        with mock.patch.dict(sys.modules, {"msvcrt": given}):
            self.assertEqual(private_file._Windows._as_descriptor(layer, 42, str(other)), 9)
        self.assertEqual((closed, other.read_text()), ([41], "old"), "a descriptor that was made keeps its file")

    def test_a_taken_temp_name_is_tried_again(self):
        win, taken = FakeWindows(), []
        real = win.create_private

        def once(name):
            if not taken:
                taken.append(name)
                raise FileExistsError(name)
            return real(name)

        win.create_private = once
        private_file.replace_text(self.tmp / "t", "x", 0o600, win=win)
        self.assertEqual(((self.tmp / "t").read_text(), len(win.created)), ("x", 1))
        self.assertFalse(self.record.exists())

    def test_when_no_temp_name_is_free_nothing_is_written_and_it_is_reported(self):
        win = FakeWindows(fail={"create": FileExistsError("taken")})
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(private_file.NotPrivate):
            private_file.replace_text(self.tmp / "t", "x", 0o600, win=win)
        self.assertFalse((self.tmp / "t").exists())
        self.assertIn("not written: a private file could not be created (FileExistsError)", err.getvalue())

    def test_an_interpreter_without_fchmod_still_writes_and_a_failed_open_closes_the_file(self):
        saved = os.__dict__.pop("fchmod", None)
        try:
            private_file.replace_text(self.tmp / "n", "x", 0o600, win=FakeWindows())
        finally:
            if saved is not None:
                os.fchmod = saved
        self.assertEqual((self.tmp / "n").read_text(), "x")
        closed = []
        real = os.close
        with mock.patch.object(os, "fdopen", side_effect=OSError("no")), \
                mock.patch.object(os, "close", lambda fd: (closed.append(fd), real(fd))), \
                self.assertRaises(OSError):
            private_file.replace_text(self.tmp / "o", "x", 0o600, win=FakeWindows())
        self.assertEqual((len(closed), sorted(p.name for p in self.tmp.iterdir())), (1, ["n"]))

    def test_the_record_is_in_the_workspace_unless_the_environment_names_one(self):
        fake = mock.Mock(resolve_workspace=lambda: self.tmp / "ws")
        with mock.patch.dict(os.environ), mock.patch.dict(sys.modules, {"workspace_default": fake}):
            del os.environ[private_file.PROBLEMS_ENV]
            self.assertEqual(private_file._problems_path(),
                             os.path.join(str(self.tmp / "ws"), "state", private_file.PROBLEMS_NAME))
            fake.resolve_workspace = mock.Mock(side_effect=RuntimeError("no workspace"))
            self.assertEqual(private_file._problems_path(), "")
            with mock.patch.dict(sys.modules, {"workspace_default": None}), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(private_file._problems_path(), "")
                private_file.report("C:\\f", "x")
            self.assertEqual(err.getvalue(), "private_file: C:\\f: x\n", "stderr alone, and no error")

    def test_the_record_is_bounded_and_a_failure_to_record_never_stops_a_write(self):
        for i in range(private_file.PROBLEMS_KEPT + 5):
            with contextlib.redirect_stderr(io.StringIO()):
                private_file.report(f"C:\\f{i}", "x")
        self.assertEqual(len(self.record.read_text().splitlines()), private_file.PROBLEMS_KEPT)
        with mock.patch.dict(os.environ, {private_file.PROBLEMS_ENV: str(self.tmp)}), \
                contextlib.redirect_stderr(io.StringIO()):
            private_file.report("C:\\f", "x", OSError("y"))


class Repairing(Case):
    def setUp(self):
        super().setUp()
        self.tmp = Path(enter(self, tempfile.TemporaryDirectory()))
        self.record = self.tmp / "problems.jsonl"
        enter(self, as_windows(self.record))
        self.path = str(self.tmp / "token")

    def run_repair(self, win):
        said = []
        return private_file.repair(self.path, win=win, log=said.append, roots=(APP,)), said

    def test_a_file_another_account_can_open_is_made_private_and_the_log_says_who(self):
        for aces, who in (([*MINE, (GROUP, READ, 0, 0x10)], (GROUP,)),
                          ([*MINE, (GROUP, READ, 0, 0x10), (OTHER, FULL, 0, 0), (GROUP, FULL, 0, 0)], (GROUP, OTHER)),
                          (None, ("Everyone (the file has no access list)",)),
                          ([*MINE, ("", 0, 9, 0)], ("an entry of type 9",))):
            win = FakeWindows(facts(aces))
            done, said = self.run_repair(win)
            self.assertEqual(done, private_file.Repair(removed=who))
            self.assertEqual(win.set, [(7, ME)], "the list is set on the handle that was examined")
            self.assertEqual(said, [f"private_file: {self.path}: access removed for {', '.join(who)}"])
            self.assertEqual(win.closed, 1)

    def test_a_file_that_is_already_private_is_left_alone_and_nothing_is_said(self):
        for aces in (MINE, [*MINE, (private_file.OWNER_RIGHTS, FULL, 0, 0)], [*MINE, (GROUP, FULL, 1, 0)],
                     [*MINE, (GROUP, FULL, 0, private_file.INHERIT_ONLY)], [*MINE, (GROUP, 0, 0, 0)]):
            win = FakeWindows(facts(aces))
            self.assertEqual(self.run_repair(win), (private_file.Repair(), []))
            self.assertEqual(win.set, [])

    def test_a_file_that_is_not_ours_to_change_is_never_changed(self):
        open_to = [*MINE, (GROUP, FULL, 0, 0)]
        for given, why in ((facts(open_to, owner=OTHER), "not owned by this user"),
                           (facts(open_to, owner=""), "not owned by this user"),
                           (facts(open_to, regular=False), "not a regular file"),
                           (facts(open_to, links=0), "it has no name"),
                           (facts(open_to, links=2), NOT_LISTED)):
            win = FakeWindows(given)
            self.assertEqual(self.run_repair(win), (private_file.Repair(skipped=why), []))
            self.assertEqual(win.set, [], why)
        self.assertEqual(self.run_repair(FakeWindows(None))[0], private_file.Repair(skipped="absent"))

    def recorded(self):
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text().splitlines()]

    def test_an_exposed_file_left_alone_is_reported_and_a_private_or_irregular_one_is_not(self):
        admins, open_to = "S-1-5-32-544", [*MINE, (GROUP, READ, 0, 0x10)]
        for given, why in ((facts(open_to, owner=admins), "not owned by this user"),
                           (facts(open_to, links=2), NOT_LISTED)):
            if self.record.exists():
                self.record.unlink()
            win = FakeWindows(given)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(self.run_repair(win), (private_file.Repair(skipped=why), []))
            problem = f"open to another account and left alone: {why}"
            self.assertEqual(win.set, [], "reported, never changed")
            self.assertEqual(err.getvalue(), f"private_file: {self.path}: {problem}\n")
            self.assertEqual([(r["path"], r["problem"]) for r in self.recorded()], [(self.path, problem)])
        self.record.unlink()
        for given in (facts(MINE, owner=admins), facts(MINE, links=2), facts(open_to, regular=False)):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.run_repair(FakeWindows(given))
            self.assertEqual((err.getvalue(), self.recorded()), ("", []))

    def test_a_repeated_problem_keeps_one_line_with_the_latest_time(self):
        exposed = facts([*MINE, (GROUP, READ, 0, 0x10)], owner="S-1-5-32-544")
        with contextlib.redirect_stderr(io.StringIO()), mock.patch.object(private_file.time, "time") as clock:
            for at in (100, 200, 300):
                clock.return_value = at
                self.run_repair(FakeWindows(exposed))
            self.assertEqual([r["at"] for r in self.recorded()], [300])
            # Another file's line, and a different problem for this file, are each their own line.
            private_file.report("other", "x")
            private_file.report(self.path, "written without the private access list")
            clock.return_value = 400
            private_file.report("other", "x")
            self.run_repair(FakeWindows(exposed))
            self.assertEqual([(r["at"], r["path"]) for r in self.recorded()],
                             [(300, self.path), (300, self.path), (400, "other"), (400, self.path)])

    def test_a_repair_that_fails_is_reported_and_never_raises(self):
        for step in ("open", "facts", "set"):
            win, err = FakeWindows(facts([*MINE, (GROUP, READ, 0, 0)]), fail={step: OSError("no")}), io.StringIO()
            with contextlib.redirect_stderr(err):
                done, said = self.run_repair(win)
            self.assertEqual((done, said), (private_file.Repair(skipped="failed (OSError)"), []))
            self.assertIn("its access list could not be made private (OSError)", err.getvalue())
        self.assertEqual(len(private_file.recent_problems(self.record, since=0)), 1, "one line for one problem")

    def test_the_protected_list_names_this_user_system_and_administrators_only(self):
        self.assertEqual(private_file.private_sddl(ME), f"O:{ME}D:P(A;;FA;;;{ME})(A;;FA;;;SY)(A;;FA;;;BA)")


class EngineWriters(Case):
    def setUp(self):
        super().setUp()
        self.tmp = Path(enter(self, tempfile.TemporaryDirectory()))
        import gateway_credential_sources
        self.sources = gateway_credential_sources

    def test_the_credential_writers_go_through_the_one_helper(self):
        try:
            import connections
        except ImportError:
            if os.name != "nt":
                raise
            self.skipTest("connections does not import on this host")
        seen = []
        with mock.patch.object(SRC, "replace_text", lambda *a, **k: seen.append((a, k))):
            self.sources._replace_file("/x/token", "t", 0o600)
            connections._atomic_text(self.tmp / "record.json", "{}")
            self.assertEqual(self.sources.write_bridge_declaration(
                str(self.tmp / "d" / "declaration.json"), written_by="w", host="h", name="n", module="m",
                env={}, token_vault_key="k"), "")
        self.assertEqual(seen[0], (("/x/token", "t", 0o600), {}))
        self.assertEqual(seen[1], ((self.tmp / "record.json", "{}", 0o600), {"fsync": True, "suffix": ".tmp"}))
        self.assertEqual((seen[2][0][0], seen[2][0][2]), (str(self.tmp / "d" / "declaration.json"), 0o644))
        for name in ("src/gateway_credential_sources.py", "src/connections.py"):
            text = (REPO / name).read_text(encoding="utf-8")
            self.assertNotIn("mkstemp", text, f"{name} keeps its own temp-and-replace writer")

    @unittest.skipIf(os.name == "nt", "mode bits are POSIX")
    def test_a_seat_is_written_as_before(self):
        seat = self.tmp / "seat"
        self.assertEqual(self.sources.write_seat_credentials(
            seat, agent_id="@a:example.org", instance="0" * 32, tier="team",
            relay_url="https://relay.example.org/relay", bearer="b" * 8), "")
        chan = Path(self.sources.seat_channel_dir(seat))
        self.assertEqual(sorted(p.name for p in chan.iterdir()), [".env", "token"])
        for name in (".env", "token"):
            self.assertEqual(stat.S_IMODE((chan / name).stat().st_mode), 0o600)
        self.assertEqual((chan / "token").read_text(), "https://relay.example.org/relay|bbbbbbbb\n")

    def denied(self, copy=SRC):
        """Windows, where no private file can be created: the layer refuses every one."""
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(copy, "_is_windows", lambda: True))
        stack.enter_context(mock.patch.object(copy, "_windows", lambda: FakeWindows(fail={"create": OSError("denied")})))
        stack.enter_context(mock.patch.dict(os.environ, {SRC.PROBLEMS_ENV: str(self.tmp / "problems.jsonl")}))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        return stack

    def test_a_credential_writer_that_cannot_write_privately_fails_and_leaves_the_file_there(self):
        try:
            import connections
        except ImportError:
            if os.name != "nt":
                raise
            self.skipTest("connections does not import on this host")
        relay, record, seat = self.tmp / "relay.env", self.tmp / "record.json", self.tmp / "seat"
        relay.write_text("KEEP=1\n")
        record.write_text("old")
        with self.denied():
            for write in (lambda: self.sources.write_relay_token(str(relay), "KEEP=1\n", relay_url="https://relay.example.org/relay",
                                                                 bearer="b" * 8),
                          lambda: connections._atomic_text(record, "new"),
                          lambda: self.sources.write_seat_credentials(seat, agent_id="@a:example.org", instance="0" * 32,
                                                                      tier="team", relay_url="https://relay.example.org/relay",
                                                                      bearer="b" * 8)):
                with self.assertRaises(SRC.NotPrivate):
                    write()
            self.assertEqual(self.sources.write_bridge_declaration(
                str(self.tmp / "d" / "declaration.json"), written_by="w", host="h", name="n", module="m",
                env={}, token_vault_key="k"), "", "a declaration holds no token and is written as before")
        self.assertEqual((relay.read_text(), record.read_text()), ("KEEP=1\n", "old"))
        self.assertEqual(os.listdir(self.sources.seat_channel_dir(seat)), [], "no seat file appears")
        self.assertTrue((self.tmp / "d" / "declaration.json").exists())

    @unittest.skipIf(os.name == "nt", "the retiring reader needs O_NOFOLLOW")
    def test_a_retirement_that_cannot_write_privately_fails_before_anything_moves(self):
        from ag2_sparrow import deleted_binding
        path, bearer = self.tmp / "relay.env", "b" * 8
        text = f"AGENT_MXID=@a:example.org\nREMOTE_TASK_TOKEN=https://relay.example.org/relay|{bearer}\nKEEP=1\n"
        path.write_text(text)
        with self.denied(PACKAGED), self.assertRaises(OSError):
            deleted_binding.retire(str(path), secret=bearer, agent_id="@a:example.org")
        self.assertEqual((path.read_text(), sorted(p.name for p in self.tmp.iterdir())), (text, ["problems.jsonl", "relay.env"]))
        self.assertTrue(deleted_binding.retire(str(path), secret=bearer, agent_id="@a:example.org"), "the dummy does retire")

    def test_a_seats_repair_names_its_two_files_and_nothing_else(self):
        asked = []
        self.sources.repair_seat_credentials("/seat/channels/ag2space/.env", repair=asked.append)
        self.assertEqual(asked, [os.path.abspath("/seat/channels/ag2space/.env"),
                                 os.path.abspath("/seat/channels/ag2space/token")])

    def test_the_trusted_folder_has_the_name_the_credential_owner_gives_the_apps_data_dir(self):
        self.assertEqual(private_file.APP_DATA_ENV, self.sources.APP_SUPPORT_KEY)


@unittest.skipUnless(os.name == "nt", "needs Windows: not run on other hosts")
class RealWindows(Case):
    """A folder made by plain mkdir under a parent this test gives an inheritable entry for
    Users, so a new file there is open to them unless the writer says otherwise. The linked-file
    cases keep their names in sign-in folders, so they hold where Windows will not list names too."""

    def setUp(self):
        super().setUp()
        tmp = Path(enter(self, tempfile.TemporaryDirectory()))
        enter(self, mock.patch.dict(os.environ, {private_file.PROBLEMS_ENV: str(tmp / "problems.jsonl")}))
        self.folder = tmp / "parent" / "seat"
        os.mkdir(tmp / "parent")
        self.icacls(tmp / "parent", "/grant", "*S-1-5-32-545:(OI)(CI)R")
        os.mkdir(self.folder)

    def icacls(self, path, *change):
        done = subprocess.run(["icacls", str(path), *change], capture_output=True, text=True, env=hermetic_env())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def others(self, path):
        layer = private_file._windows()
        with layer.open_existing(str(path)) as handle:
            return private_file.others_with_access(layer.facts(handle))

    def test_a_plain_write_inherits_the_entry_and_a_private_write_does_not(self):
        plain = self.folder / "plain"
        plain.write_text("x")
        self.assertEqual(self.others(plain), ("S-1-5-32-545",), "the folder hands nothing down: the test proves nothing")
        path = self.folder / "token"
        for text in ("one\n", "two\n"):
            private_file.replace_text(path, text, 0o600)
            self.assertEqual(path.read_bytes().decode().replace("\r\n", "\n"), text)
            self.assertEqual(self.others(path), ())
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["plain", "token"])

    def test_a_repair_closes_an_inherited_entry_and_says_who(self):
        path, said = self.folder / "token", []
        path.write_text("x")
        layer = private_file._windows()
        with layer.open_existing(str(path)) as handle:
            found = layer.facts(handle)
        if found.owner != found.me:
            # An administrator's new file belongs to the Administrators group: not ours to change.
            self.assertEqual(private_file.repair(path, log=said.append),
                             private_file.Repair(skipped="not owned by this user"))
            self.assertEqual((self.others(path), said), (("S-1-5-32-545",), []))
            self.icacls(path, "/setowner", f"*{found.me}")
        trusted = [str(self.folder.parent)]
        self.assertEqual(private_file.repair(path, log=said.append), private_file.Repair(skipped=NO_ROOT),
                         "with no folder trusted, one name is left alone too")
        self.assertEqual(private_file.repair(path, log=said.append, roots=[str(self.folder / "token")]).skipped, NO_ROOT,
                         "a file is not a folder to trust")
        self.assertEqual((self.others(path), said), (("S-1-5-32-545",), []))
        self.assertEqual(private_file.repair(path, log=said.append, roots=trusted),
                         private_file.Repair(removed=("S-1-5-32-545",)))
        self.assertEqual((self.others(path), len(said), path.read_text()), ((), 1, "x"))
        self.assertEqual(private_file.repair(path, log=said.append, roots=trusted), private_file.Repair())
        self.assertEqual(private_file.repair(self.folder, log=said.append, roots=trusted).skipped[:6], "failed",
                         "a folder is never opened for repair")
        self.assertEqual(len(said), 1)

    def linked(self):
        """An open file under app/, the trusted folder, reached here through an 8.3 or plain path."""
        app, other = self.folder / "app", self.folder / "app-other"
        for made in (app / "channels" / "ag2space", self.second(app).parent, app / "engine", other):
            os.makedirs(made)
        first = app / "channels" / "ag2space" / ".env"
        first.write_text("x")
        layer = private_file._windows()
        with layer.open_existing(str(first)) as handle:
            found = layer.facts(handle)
        if found.owner != found.me:
            self.icacls(first, "/setowner", f"*{found.me}")
        self.assertEqual(self.others(first), ("S-1-5-32-545",), "the folder hands nothing down: the test proves nothing")
        return app, other, first

    @staticmethod
    def second(app):
        return app / "workspace" / ".claude-sutando" / "channels" / "ag2space" / ".env"

    def lists_names(self, path):
        """Whether Windows lists the names of this file, which must have more than one."""
        layer = private_file._windows()
        with layer.open_existing(str(path)) as handle:
            try:
                layer.names(handle, layer.facts(handle).links)
            except private_file.NamesUnlisted:
                return False
        return True

    def test_a_file_with_every_name_under_the_trusted_folder_is_repaired_for_all_of_them(self):
        app, _, first = self.linked()
        second, said = self.second(app), []
        os.link(first, second)
        self.assertEqual(private_file.repair(first, log=said.append).skipped, NO_ROOT)
        self.assertEqual(private_file.repair(first, log=said.append, roots=[str(app).upper()]),
                         private_file.Repair(removed=("S-1-5-32-545",)))
        self.assertEqual((self.others(first), self.others(second), len(said), second.read_text()), ((), (), 1, "x"))

    def test_a_name_outside_the_trusted_folder_leaves_the_file_as_it_was(self):
        app, other, first = self.linked()
        outside, said = other / ".env", []
        os.link(first, outside)
        why = OUTSIDE if self.lists_names(first) else private_file.UNLISTED
        self.assertEqual(private_file.repair(first, log=said.append, roots=[str(app)]).skipped, why)
        self.assertEqual((self.others(first), self.others(outside), said), (("S-1-5-32-545",),) * 2 + ([],))

    def test_a_name_in_an_app_folder_that_holds_no_sign_ins_is_repaired_only_where_names_are_listed(self):
        app, _, first = self.linked()
        copy, said = app / "engine" / "copy.env", []
        os.link(first, copy)
        done = private_file.repair(first, log=said.append, roots=[str(app)])
        if self.lists_names(first):
            self.assertEqual(done, private_file.Repair(removed=("S-1-5-32-545",)))
            self.assertEqual((self.others(first), self.others(copy), len(said)), ((), (), 1))
        else:
            self.assertEqual(done.skipped, private_file.UNLISTED)
            self.assertEqual((self.others(first), self.others(copy), said), (("S-1-5-32-545",),) * 2 + ([],))

    def test_a_path_through_a_junction_is_judged_by_the_files_real_names(self):
        app, other, first = self.linked()
        second, said = self.second(app), []
        os.link(first, second)
        for target, link in ((app / "workspace", app / "engine" / "workspace"), (app, other / "app")):
            self.junction(link, target)
        through = app / "engine" / "workspace" / ".claude-sutando" / "channels" / "ag2space" / ".env"
        self.assertEqual(private_file.repair(through, log=said.append, roots=[str(other / "app")]),
                         private_file.Repair(removed=("S-1-5-32-545",)), "the trusted folder is resolved through its link")
        self.assertEqual((self.others(first), self.others(second), len(said)), ((), (), 1))

    def junction(self, link, target):
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                              capture_output=True, text=True, env=hermetic_env())
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)

    def test_one_name_behind_a_junction_that_leads_outside_is_left_alone(self):
        app, other, first = self.linked()
        outside, said = other / "token", []
        outside.write_text("x")
        self.junction(app / "engine" / "linked", other)
        through = app / "engine" / "linked" / "token"
        with private_file._windows().open_existing(str(outside)) as handle:
            found = private_file._windows().facts(handle)
        if found.owner != found.me:
            self.icacls(outside, "/setowner", f"*{found.me}")
        self.assertEqual(private_file.repair(through, log=said.append, roots=[str(app)]).skipped, OUTSIDE)
        self.assertEqual((self.others(outside), said), (("S-1-5-32-545",), []))
        self.assertEqual(private_file.repair(first, log=said.append, roots=[str(other)]).skipped, OUTSIDE,
                         "a sibling whose name starts the same is another folder")
        self.assertEqual(private_file.repair(through, log=said.append, roots=[str(other)]),
                         private_file.Repair(removed=("S-1-5-32-545",)), "where the file really is decides")
        self.assertEqual(private_file.repair(first, log=said.append, roots=[str(app).swapcase()]),
                         private_file.Repair(removed=("S-1-5-32-545",)), "the folder is known by what it is, not its spelling")

    def test_a_temp_file_that_gets_no_descriptor_leaves_no_file_and_the_write_fails(self):
        import msvcrt
        path = self.folder / "token"
        private_file.replace_text(path, "old\n", 0o600)
        with mock.patch.object(msvcrt, "open_osfhandle", side_effect=OSError("no descriptor")), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(private_file.NotPrivate):
            private_file.replace_text(path, "new\n", 0o600)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["token"], "the empty temp file is removed")
        self.assertEqual((path.read_bytes().decode().replace("\r\n", "\n"), self.others(path)), ("old\n", ()))

    def test_a_private_file_that_cannot_be_created_leaves_the_one_there_private_and_whole(self):
        path, layer = self.folder / "token", private_file._windows()
        private_file.replace_text(path, "old\n", 0o600)
        self.assertEqual(self.others(path), ())
        with mock.patch.object(layer, "create_private", side_effect=OSError("denied")), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(private_file.NotPrivate):
                private_file.replace_text(path, "new\n", 0o600)
            with self.assertRaises(private_file.NotPrivate):
                private_file.replace_text(self.folder / "absent", "new\n", 0o600)
            private_file.replace_text(self.folder / "open.json", "{}", 0o644)
        self.assertEqual((path.read_bytes().decode().replace("\r\n", "\n"), self.others(path)), ("old\n", ()),
                         "the same bytes under the same private list")
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["open.json", "token"])
        self.assertEqual(self.others(self.folder / "open.json"), ("S-1-5-32-545",), "an open file is written as before")


class ManyNames(Case):
    """A file with more than one name: changed only when every name is found, under a trusted folder."""

    def setUp(self):
        super().setUp()
        self.tmp = Path(enter(self, tempfile.TemporaryDirectory()))
        self.record = self.tmp / "problems.jsonl"
        enter(self, as_windows(self.record))
        self.open_to = [*MINE, (GROUP, READ, 0, 0x10)]

    def run_repair(self, win, path=FIRST, roots=(APP,)):
        said, err = [], io.StringIO()
        with contextlib.redirect_stderr(err):
            done = private_file.repair(path, win=win, log=said.append, roots=roots)
        return done, said, err.getvalue()

    def left_alone(self, win, why, **given):
        done, said, err = self.run_repair(win, **given)
        path = given.get("path", FIRST)
        problem = f"open to another account and left alone: {why}"
        self.assertEqual((done, said, win.set), (private_file.Repair(skipped=why), [], []))
        self.assertEqual(err, f"private_file: {path}: {problem}\n", "the line names the rule and the asked path only")
        rows = [json.loads(line) for line in self.record.read_text().splitlines()]
        self.assertEqual((rows[-1]["path"], rows[-1]["problem"]), (path, problem))

    def test_every_name_inside_the_trusted_folder_is_repaired_once_on_the_examined_handle(self):
        for links, names in ((1, [SECOND]), (2, [FIRST, SECOND]), (3, [FIRST, SECOND, APP + "\\x\\token"])):
            win = FakeWindows(facts(self.open_to, links=links), names=names)
            done, said, err = self.run_repair(win)
            self.assertEqual(done, private_file.Repair(removed=(GROUP,)))
            self.assertEqual((win.set, win.listed, win.closed, err), ([(7, ME)], 1, 1, ""))
            self.assertEqual(said, [f"private_file: {FIRST}: access removed for {GROUP}"])
        self.assertFalse(self.record.exists())

    def test_a_name_outside_the_trusted_folder_leaves_the_file_alone_and_says_so(self):
        for other in (VOLUME + "\\Users\\other\\copy", APP + "-other\\channels\\.env", VOLUME + "\\.env",
                      APP, "C:\\Users\\u\\AppData\\Roaming\\app\\x"):
            self.left_alone(FakeWindows(facts(self.open_to, links=2), names=[FIRST, other]), OUTSIDE)
            self.left_alone(FakeWindows(facts(self.open_to), names=[other]), OUTSIDE)
        # A folder is the trusted one by what it is, never by a name that differs only in case.
        self.left_alone(FakeWindows(facts(self.open_to, links=2), names=[FIRST, SECOND.upper()]), OUTSIDE)
        self.left_alone(FakeWindows(facts(self.open_to), names=[FIRST.lower()]), OUTSIDE)
        self.left_alone(FakeWindows(facts(self.open_to, links=3), names=[FIRST, SECOND, VOLUME + "\\tmp\\t"]), OUTSIDE)

    def test_names_that_cannot_be_listed_or_do_not_match_the_count_leave_the_file_alone(self):
        two = facts(self.open_to, links=2)
        for win in (FakeWindows(two, fail={"names": OSError("no")}),
                    FakeWindows(two, names=[FIRST]),
                    FakeWindows(two, names=[FIRST, SECOND, APP + "\\third"]),
                    FakeWindows(two, names=[FIRST, FIRST]),
                    FakeWindows(facts(self.open_to), fail={"names": OSError("no")}),
                    FakeWindows(facts(self.open_to), names=[FIRST, SECOND]),
                    FakeWindows(facts(self.open_to), names=[FIRST], later=facts(self.open_to, links=2)),
                    FakeWindows(two, names=[FIRST, SECOND], later=facts(self.open_to, links=3)),
                    FakeWindows(two, names=[FIRST, SECOND], later=facts(self.open_to, links=2, owner=OTHER)),
                    FakeWindows(facts(self.open_to, links=3), names=[FIRST, SECOND])):
            self.left_alone(win, NOT_LISTED)

    def test_no_trusted_folder_or_one_that_cannot_be_resolved_leaves_the_file_alone(self):
        for links, names in ((1, [FIRST]), (2, [FIRST, SECOND])):
            given = facts(self.open_to, links=links)
            for roots in ((), None, [""]):
                self.left_alone(FakeWindows(given, names=names), NO_ROOT, roots=roots)
            with mock.patch.dict(os.environ, {private_file.APP_DATA_ENV: "  "}):
                self.left_alone(FakeWindows(given, names=names), NO_ROOT, roots=None)
            self.left_alone(FakeWindows(given, names=names, folders={APP: None}), NO_ROOT)

    def test_the_trusted_folder_and_the_asked_path_are_resolved_before_comparing(self):
        given = "C:\\Users\\U~1\\AppData\\Roaming\\APP"
        junction = given + "\\engine\\sutando\\workspace\\.cfg\\channels\\ag2space\\.env"
        win = FakeWindows(facts(self.open_to, links=2), names=[FIRST, SECOND], folders={given: APP})
        done, said, _ = self.run_repair(win, path=junction, roots=[given])
        self.assertEqual((done, win.set), (private_file.Repair(removed=(GROUP,)), [(7, ME)]))
        self.assertEqual(win.opened, [junction], "one open, of the path asked for, though it is not one of the names")
        elsewhere = FakeWindows(facts(self.open_to, links=2), names=[FIRST, SECOND],
                                folders={given: VOLUME + "\\Users\\other"})
        self.left_alone(elsewhere, OUTSIDE, path=junction, roots=[given])

    def test_the_trusted_folder_is_the_apps_data_folder_read_when_the_call_is_made(self):
        for named, names, done in ((f" {APP} ", [FIRST, SECOND], private_file.Repair(removed=(GROUP,))),
                                   (f" {APP} ", [SECOND], private_file.Repair(removed=(GROUP,))),
                                   (APP + "\\workspace", [FIRST, SECOND], private_file.Repair(skipped=OUTSIDE)),
                                   (APP + "\\workspace", [FIRST], private_file.Repair(skipped=OUTSIDE))):
            win = FakeWindows(facts(self.open_to, links=len(names)), names=names)
            with mock.patch.dict(os.environ, {private_file.APP_DATA_ENV: named}):
                self.assertEqual(self.run_repair(win, roots=None)[0], done)

    def test_a_private_file_with_many_names_is_left_alone_unlisted_and_unreported(self):
        win = FakeWindows(facts(MINE, links=2), names=[FIRST, SECOND])
        self.assertEqual(self.run_repair(win), (private_file.Repair(), [], ""))
        self.assertEqual((win.listed, win.set, self.record.exists()), (0, [], False))

    def test_one_name_reached_through_a_linked_folder_is_judged_where_it_really_is(self):
        asked = APP + "\\engine\\linked\\token"
        outside = FakeWindows(facts(self.open_to), names=[VOLUME + "\\Users\\other\\token"])
        self.left_alone(outside, OUTSIDE, path=asked)
        inside = FakeWindows(facts(self.open_to), names=[SECOND])
        done, _, _ = self.run_repair(inside, path="C:\\elsewhere\\linked\\.env")
        self.assertEqual((done, inside.set, inside.listed), (private_file.Repair(removed=(GROUP,)), [(7, ME)], 1))

    def test_the_rule_needs_every_name_counted_and_a_trusted_folder_above_each(self):
        why = private_file.why_names_not_ours
        one, two = (FIRST, above(FIRST)), (SECOND, above(SECOND))
        for links, names, roots, expected in ((1, [one], [APP], ""), (2, [one, two], [APP, "x"], ""),
                                              (2, [one, two], [above(FIRST)[0]], OUTSIDE), (1, [one], [FIRST], OUTSIDE),
                                              (1, [(FIRST, ())], [APP], OUTSIDE), (1, [one], [], NO_ROOT),
                                              (1, None, [APP], NOT_LISTED), (1, [], [APP], NOT_LISTED),
                                              (2, [one], [APP], NOT_LISTED), (2, [one, one], [APP], NOT_LISTED)):
            self.assertEqual(why(links, names, roots), expected, (links, names, roots))


class DiskWindows(FakeWindows):
    """The layer over real dummy files: names are the paths sharing the file's inode under
    `tree`, another account's access is the group and other mode bits."""

    def __init__(self, tree):
        super().__init__()
        self.tree = tree

    def open_existing(self, path):
        self.opened.append(path)
        return private_file._Handle(os.close, os.open(path, os.O_RDONLY))

    def facts(self, handle):
        st = os.fstat(handle)
        aces = [*MINE, (GROUP, READ, 0, 0)] if st.st_mode & 0o077 else MINE
        return private_file.Facts(stat.S_ISREG(st.st_mode), st.st_nlink, ME, ME, aces)

    @staticmethod
    def identity(folder):
        found = os.lstat(folder)
        return (found.st_dev, found.st_ino)

    def names(self, handle, links):
        self.listed += 1
        mine, found = os.fstat(handle).st_ino, []
        for top, _, files in os.walk(self.tree):
            for name in files:
                if os.lstat(os.path.join(top, name)).st_ino == mine:
                    folders = [top, *(str(p) for p in Path(top).parents)]
                    found.append((os.path.join(top, name), tuple(self.identity(f) for f in folders)))
        return found

    def folder(self, path):
        return self.identity(os.path.realpath(path))

    def set_private(self, handle, me):
        self.set.append((handle, me))
        os.fchmod(handle, 0o600)


@unittest.skipIf(os.name == "nt", "mode bits and inodes stand in for Windows here")
class LinkedDummyFiles(Case):
    def setUp(self):
        super().setUp()
        self.tmp = Path(os.path.realpath(enter(self, tempfile.TemporaryDirectory())))
        enter(self, as_windows(self.tmp / "problems.jsonl"))
        self.app = self.tmp / "app"
        for folder in ("app/channels", "app/workspace/channels", "app-other", "app/engine"):
            (self.tmp / folder).mkdir(parents=True)
        self.first = self.app / "channels" / ".env"
        self.first.write_text("dummy\n")
        os.chmod(self.first, 0o640)

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def run_repair(self, path, roots=None):
        win, said = DiskWindows(self.tmp), []
        with contextlib.redirect_stderr(io.StringIO()) as err:
            done = private_file.repair(str(path), win=win, log=said.append,
                                       roots=[str(self.app)] if roots is None else roots)
        return done, win, said, err.getvalue()

    def test_two_names_inside_are_made_private_by_one_change(self):
        second = self.app / "workspace" / "channels" / ".env"
        os.link(self.first, second)
        done, win, said, _ = self.run_repair(self.first)
        self.assertEqual((done, len(win.set), len(said)), (private_file.Repair(removed=(GROUP,)), 1, 1))
        self.assertEqual((self.mode(self.first), self.mode(second), second.read_text()), (0o600, 0o600, "dummy\n"))
        self.assertEqual(self.run_repair(second)[0], private_file.Repair(), "private now: nothing more to do")

    def test_a_name_outside_leaves_every_name_as_it_was_and_is_reported(self):
        outside = self.tmp / "app-other" / ".env"
        os.link(self.first, outside)
        done, win, said, err = self.run_repair(self.first)
        self.assertEqual((done, win.set, said), (private_file.Repair(skipped=OUTSIDE), [], []))
        self.assertEqual((self.mode(self.first), self.mode(outside)), (0o640, 0o640))
        self.assertEqual(err, f"private_file: {self.first}: open to another account and left alone: {OUTSIDE}\n")

    def test_a_path_through_a_linked_folder_reaches_the_file_and_its_real_names_decide(self):
        second = self.app / "workspace" / "channels" / ".env"
        os.link(self.first, second)
        os.symlink(self.app / "workspace", self.app / "engine" / "workspace")
        through = self.app / "engine" / "workspace" / "channels" / ".env"
        self.assertEqual(self.run_repair(through)[0], private_file.Repair(removed=(GROUP,)))
        self.assertEqual((self.mode(self.first), self.mode(second)), (0o600, 0o600))

    def test_one_name_inside_is_repaired_and_one_whose_folder_is_not_known_is_left_alone(self):
        done, win, _, err = self.run_repair(self.first, roots=[])
        self.assertEqual((done, win.set, self.mode(self.first)), (private_file.Repair(skipped=NO_ROOT), [], 0o640))
        self.assertEqual(err, f"private_file: {self.first}: open to another account and left alone: {NO_ROOT}\n")
        done, win, _, _ = self.run_repair(self.first)
        self.assertEqual((done, len(win.set), self.mode(self.first)), (private_file.Repair(removed=(GROUP,)), 1, 0o600))

    def test_another_spelling_of_the_trusted_folder_counts_only_where_the_disk_says_it_is_the_same(self):
        shouted = self.tmp / "APP"
        done = self.run_repair(self.first, roots=[str(shouted)])[0]
        same = shouted.exists()
        self.assertEqual(done, private_file.Repair(removed=(GROUP,)) if same else private_file.Repair(skipped=NO_ROOT))
        self.assertEqual(self.mode(self.first), 0o600 if same else 0o640)

    def test_one_name_under_a_linked_folder_that_leads_outside_is_left_alone(self):
        outside = self.tmp / "app-other" / "token"
        outside.write_text("dummy\n")
        os.chmod(outside, 0o640)
        os.symlink(self.tmp / "app-other", self.app / "engine" / "linked")
        through = self.app / "engine" / "linked" / "token"
        self.assertTrue(str(through).startswith(str(self.app) + os.sep), "by its spelling the path is under the app folder")
        done, win, said, err = self.run_repair(through)
        self.assertEqual((done, win.set, said, self.mode(outside)), (private_file.Repair(skipped=OUTSIDE), [], [], 0o640))
        self.assertEqual(err, f"private_file: {through}: open to another account and left alone: {OUTSIDE}\n")


class UnlistedWindows(DiskWindows):
    """DiskWindows where the listing is refused, as Windows error 50: names are asked by their
    folder, and only a folder that is given, real and not a link can hold one."""

    def __init__(self, tree):
        super().__init__(tree)
        self.asked = []

    def names(self, handle, links):
        self.listed += 1
        raise private_file.NamesUnlisted("the file's names are not listed here (Windows error 50)")

    def names_in(self, handle, folders):
        self.asked.append(list(folders))
        known = {os.path.realpath(f) for f in folders if os.path.isdir(f) and not os.path.islink(f)}
        found = DiskWindows.names(self, handle, 0)
        if any(os.path.dirname(name) not in known for name, _ in found):
            raise OSError("a name's folder is not one of the known folders")
        return found


@unittest.skipIf(os.name == "nt", "mode bits and inodes stand in for Windows here")
class UnlistedNames(Case):
    """Where Windows refuses to list a file's names, they are matched to the app's sign-in folders."""

    def setUp(self):
        super().setUp()
        self.tmp = Path(os.path.realpath(enter(self, tempfile.TemporaryDirectory())))
        enter(self, as_windows(self.tmp / "problems.jsonl"))
        self.app = self.tmp / "app"
        (self.tmp / "app-other").mkdir()

    def file(self, *names):
        first = self.app.joinpath(names[0])
        for name in names:
            self.app.joinpath(name).parent.mkdir(parents=True, exist_ok=True)
        first.write_text("dummy\n")
        os.chmod(first, 0o640)
        for name in names[1:]:
            os.link(first, self.app.joinpath(name))
        return first

    def run_repair(self, path, roots=None):
        win, said = UnlistedWindows(self.tmp), []
        with contextlib.redirect_stderr(io.StringIO()) as err:
            done = private_file.repair(str(path), win=win, log=said.append,
                                       roots=[str(self.app)] if roots is None else roots)
        return done, win, err.getvalue()

    def modes(self, *names):
        return [stat.S_IMODE(os.stat(self.app.joinpath(n)).st_mode) for n in names]

    def left_alone(self, path, *names):
        done, win, err = self.run_repair(path)
        why = private_file.UNLISTED
        self.assertEqual((done, win.set), (private_file.Repair(skipped=why), []))
        self.assertEqual(self.modes(*names), [0o640] * len(names))
        self.assertEqual(err, f"private_file: {path}: open to another account and left alone: {why}\n")

    def test_with_no_data_folder_known_that_is_the_reason_given(self):
        names = ("channels/ag2space/.env", "workspace/.claude-sutando/channels/ag2space/.env")
        first = self.file(*names)
        for roots in ([], [""], [str(self.tmp / "absent")]):
            with self.subTest(roots=roots):
                done, win, _ = self.run_repair(first, roots=roots)
                self.assertEqual((done, win.set), (private_file.Repair(skipped=NO_ROOT), []))
        self.assertEqual(self.modes(*names), [0o640, 0o640])

    def test_the_relay_login_env_with_its_two_names_is_made_private(self):
        names = ("channels/ag2space/.env", "workspace/.claude-sutando/channels/ag2space/.env")
        first = self.file(*names)
        done, win, err = self.run_repair(first)
        self.assertEqual((done, len(win.set), err), (private_file.Repair(removed=(GROUP,)), 1, ""))
        self.assertEqual(self.modes(*names), [0o600, 0o600])

    def test_upgrade_case_a_codex_sign_in_hard_linked_into_two_agents_is_made_private(self):
        names = ("workspace/.codex-sutando/auth.json", "sparrow/agents/one/codex-home/auth.json",
                 "sparrow/agents/two/codex-home/auth.json")
        first = self.file(*names)
        done, win, err = self.run_repair(first)
        self.assertEqual((done, len(win.set), err), (private_file.Repair(removed=(GROUP,)), 1, ""))
        self.assertEqual(self.modes(*names), [0o600] * 3)
        self.assertEqual(win.asked, [[str(self.app / n) for n in (
            "workspace/.codex-sutando", "workspace", "sparrow/agents/one", "sparrow/agents/two",
            "sparrow/agents/one/codex-home", "sparrow/agents/two/codex-home")]])

    def test_every_folder_the_app_keeps_a_credential_in_can_hold_the_second_name(self):
        for names in (("channels/ag2space/.env", "workspace/agents/helper.bridge/channels/ag2space/.env"),
                      ("workspace/.claude-sutando/.credentials.json", "sparrow/agents/one/claude-config/.credentials.json"),
                      ("workspace/state/agent-api.token", "workspace/state/metering/relay-token"),
                      ("accounts/codex/0123.json", "accounts/codex-local/fedc/0123.json", "sparrow/agents/one/mcp.json"),
                      ("onboarding/device-secret", "cloud-ssh/token.made-up", "connect-delivery/primary.json",
                       "workspace/agent-instances/one/config.env", "workspace/.env")):
            with self.subTest(names=names):
                first = self.file(*names)
                done, win, err = self.run_repair(first)
                self.assertEqual((done, len(win.set), err), (private_file.Repair(removed=(GROUP,)), 1, ""))
                self.assertEqual(self.modes(*names), [0o600] * len(names))

    def test_a_name_in_a_folder_that_is_not_a_sign_in_folder_leaves_the_file_alone_and_says_so(self):
        names = ("channels/ag2space/.env", "engine/copy/.env")
        self.left_alone(self.file(*names), *names)

    def test_a_sign_in_folder_that_is_a_link_to_outside_does_not_count(self):
        first = self.file("workspace/.codex-sutando/auth.json")
        os.link(first, self.tmp / "app-other" / "auth.json")
        (self.app / "sparrow" / "agents" / "one").mkdir(parents=True)
        os.symlink(self.tmp / "app-other", self.app / "sparrow" / "agents" / "one" / "codex-home")
        self.left_alone(first, "workspace/.codex-sutando/auth.json")

    def test_a_name_outside_the_app_folder_leaves_the_file_alone(self):
        first = self.file("channels/ag2space/.env")
        os.link(first, self.tmp / "app-other" / ".env")
        self.left_alone(first, "channels/ag2space/.env")

    def test_sign_in_folders_are_the_files_own_then_the_ones_found_by_listing(self):
        for folder in ("channels/ag2space", "channels/other", "sparrow/agents/b/codex-home",
                       "sparrow/agents/a/codex-home", "sparrow/agents/c/not-codex", "workspace/state/auth",
                       "workspace/agents/seat.bridge/channels/ag2space", "workspace/agents/seat.bridge/channels/other",
                       "workspace/agents/not-a-seat/channels/ag2space", "sparrow/agents/a/claude-config", "engine/copy"):
            (self.app / folder).mkdir(parents=True)
        own = self.app / "channels" / "ag2space" / ".env"
        self.assertEqual(private_file.sign_in_folders(own, [str(self.app), ""]), [str(self.app / f) for f in (
            "channels/ag2space", "channels/other", "workspace/agents/seat.bridge/channels/ag2space", "workspace",
            "workspace/state", "workspace/state/auth", "sparrow/agents/a", "sparrow/agents/b", "sparrow/agents/c",
            "sparrow/agents/a/codex-home", "sparrow/agents/b/codex-home", "sparrow/agents/a/claude-config")])
        self.assertEqual(private_file.sign_in_folders(own, []), [str(own.parent)])

    def test_the_answer_windows_gives_for_a_files_names_is_read_entry_by_entry(self):
        def entry(parent, name, last):
            body = struct.pack("<I4xqI", 0, parent, len(name)) + name.encode("utf-16-le")
            body += bytes(-len(body) % 8)
            return struct.pack("<I", 0 if last else len(body)) + body[4:]
        raw = struct.pack("<II", 999, 2) + entry(5, ".env", False) + entry(2 ** 40 + 9, "auth.json", True) + bytes(64)
        self.assertEqual(private_file.parse_links(raw), [
            ((5).to_bytes(8, "little"), ".env"), ((2 ** 40 + 9).to_bytes(8, "little"), "auth.json")])
        self.assertEqual(private_file.parse_links(struct.pack("<II", 0, 0)), [])
        for broken in (struct.pack("<II", 999, 2) + entry(5, ".env", True),
                       struct.pack("<II", 999, 1) + entry(5, ".env", True)[:22]):
            with self.assertRaises((ValueError, struct.error)):
                private_file.parse_links(broken)


class PackagedUnlistedNames(UnlistedNames):
    copy = PACKAGED


class PackagedManyNames(ManyNames):
    copy = PACKAGED


class PackagedLinkedDummyFiles(LinkedDummyFiles):
    copy = PACKAGED


class PackagedPosixWrite(PosixWrite):
    copy = PACKAGED


class PackagedWindowsWrite(WindowsWrite):
    copy = PACKAGED


class PackagedRepairing(Repairing):
    copy = PACKAGED


class WhyNotPrivate(Case):
    """`why_not_private`: the read-only question a reader asks of the file it has open."""

    def setUp(self):
        super().setUp()
        self.tmp = enter(self, tempfile.TemporaryDirectory())
        self.record = os.path.join(self.tmp, "problems.jsonl")

    def ask(self, **layer):
        win = FakeWindows(**layer)
        with as_windows(self.record), open(__file__) as f:
            return private_file.why_not_private(f.fileno(), win=win), win

    def test_off_windows_it_says_nothing_and_asks_nothing(self):
        win = FakeWindows(fail={"facts": AssertionError("asked")})
        with mock.patch.object(private_file, "_is_windows", lambda: False), open(__file__) as f:
            self.assertEqual(private_file.why_not_private(f.fileno(), win=win), "")

    def test_a_file_only_this_user_can_reach_is_private_and_is_not_changed(self):
        why, win = self.ask(facts=facts())
        self.assertEqual((why, win.set), ("", []))

    def test_each_reason_a_file_is_not_private(self):
        for layer, expected in (
                (dict(facts=facts([*MINE, (OTHER, READ, 0, 0)])), f"open to {OTHER}"),
                (dict(facts=facts(None)), "open to Everyone (the file has no access list)"),
                (dict(facts=facts(owner=OTHER)), "not owned by this user"),
                (dict(facts=facts(regular=False)), "not a regular file"),
                (dict(fail={"facts": OSError("denied")}), "its owner and access list could not be read (OSError)")):
            why, win = self.ask(**layer)
            self.assertEqual((why, win.set), (expected, []), layer)


class PackagedWhyNotPrivate(WhyNotPrivate):
    copy = PACKAGED


if __name__ == "__main__":
    unittest.main(verbosity=2)
