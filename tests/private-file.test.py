#!/usr/bin/env python3
"""src/private_file.py: the one temp-and-replace writer for a private file, and its repair.

Pins:
  - on macOS and Linux a write is what it was: the mode is on the temp file before a byte is
    written, the replace is atomic, a failed write leaves no temp file;
  - on Windows (a fake Win32 layer here) a private file's temp is born with the protected list
    and an open mode (0644) is not; a failure to set the list still writes the file and is
    recorded where health-check reads it, without contents;
  - `repair` changes only a regular, single-name file this user owns that another account can
    open, says who lost access, and never raises;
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


class FakeWindows:
    """The Win32 layer's four methods, over ordinary files, recording what was asked."""

    def __init__(self, facts=None, fail=None):
        self.created, self.opened, self.set, self.closed = [], [], [], 0
        self._facts, self._fail = facts, fail or {}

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

    def facts(self, handle):
        self._maybe_fail("facts")
        return self._facts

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

    def test_a_list_that_cannot_be_set_still_writes_and_is_reported_without_contents(self):
        win, path, err = FakeWindows(fail={"create": OSError("denied")}), self.tmp / "token", io.StringIO()
        with contextlib.redirect_stderr(err):
            private_file.replace_text(path, SECRET, 0o600, win=win)
        self.assertEqual(path.read_text(), SECRET, "the agent must keep working")
        said = err.getvalue()
        self.assertEqual(said, f"private_file: {path}: written without the private access list (OSError)\n")
        rows = private_file.recent_problems(self.record, since=0)
        self.assertEqual([(r["path"], r["problem"]) for r in rows],
                         [(str(path), "written without the private access list (OSError)")])
        self.assertNotIn("do-not-print", said + self.record.read_text())
        self.assertEqual(private_file.recent_problems(self.record, since=rows[0]["at"] + 1), [])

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

    def test_when_no_temp_name_is_free_the_file_is_still_written_and_it_is_reported(self):
        win = FakeWindows(fail={"create": FileExistsError("taken")})
        with contextlib.redirect_stderr(io.StringIO()) as err:
            private_file.replace_text(self.tmp / "t", "x", 0o600, win=win)
        self.assertEqual((self.tmp / "t").read_text(), "x")
        self.assertIn("written without the private access list (FileExistsError)", err.getvalue())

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
        return private_file.repair(self.path, win=win, log=said.append), said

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
                           (facts(open_to, links=2), "it has more than one name")):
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
                           (facts(open_to, links=2), "it has more than one name")):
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

    def test_a_seats_repair_names_its_two_files_and_nothing_else(self):
        asked = []
        self.sources.repair_seat_credentials("/seat/channels/ag2space/.env", repair=asked.append)
        self.assertEqual(asked, [os.path.abspath("/seat/channels/ag2space/.env"),
                                 os.path.abspath("/seat/channels/ag2space/token")])


@unittest.skipUnless(os.name == "nt", "needs Windows: not run on other hosts")
class RealWindows(Case):
    """A folder made by plain mkdir under a parent this test gives an inheritable entry for
    Users, so a new file there is open to them unless the writer says otherwise."""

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
        self.assertEqual(private_file.repair(path, log=said.append), private_file.Repair(removed=("S-1-5-32-545",)))
        self.assertEqual((self.others(path), len(said), path.read_text()), ((), 1, "x"))
        self.assertEqual(private_file.repair(path, log=said.append), private_file.Repair())
        self.assertEqual(private_file.repair(self.folder, log=said.append).skipped[:6], "failed",
                         "a folder is never opened for repair")
        self.assertEqual(len(said), 1)


class PackagedPosixWrite(PosixWrite):
    copy = PACKAGED


class PackagedWindowsWrite(WindowsWrite):
    copy = PACKAGED


class PackagedRepairing(Repairing):
    copy = PACKAGED


if __name__ == "__main__":
    unittest.main(verbosity=2)
