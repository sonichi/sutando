#!/usr/bin/env python3
"""The Windows half of codex_host_instructions and codex_project_trust, on any POSIX host.

`C:` is a directory in a temp folder, and the few Win32 calls are answered from the real files in it, so
refusals that are hard to stage on Windows can be tested too. The real calls run on Windows in
codex-host-instructions.test.py and codex-project-trust.test.py.

Run: python3 tests/codex-host-instructions-windows.test.py
"""
import contextlib
import ctypes
import errno
import io
import ntpath
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import codex_host_instructions as chi, codex_project_trust as trust, file_lock  # noqa: E401, E402

SYMLINK, JUNCTION = 0xA000000C, 0xA0000003
HOME, APP = "C:/Users/me", "C:/Users/me/app/codex"


class NtPath:
    """posixpath over the stand-in drive, with Windows' idea of a drive and of an absolute path."""
    isabs, splitdrive = staticmethod(ntpath.isabs), staticmethod(ntpath.splitdrive)

    def __getattr__(self, name):
        return getattr(os.path, name)

    @staticmethod
    def realpath(path):
        return os.path.relpath(os.path.realpath(path), os.path.realpath("."))


class NtOs:
    path, O_BINARY, O_NOINHERIT = NtPath(), 0, 0

    def __getattr__(self, name):
        return getattr(os, name)

    @staticmethod
    def lstat(path):
        found = os.lstat(path)
        return SimpleNamespace(st_reparse_tag=SYMLINK if stat.S_ISLNK(found.st_mode) else 0)


class Kernel:
    """CreateFileW and its two readers; a handle is an index into what was opened."""

    def __init__(self):
        self.opened, self.paths, self.error, self.refuse = [], {}, 0, set()

    def CreateFileW(self, path, access, share, security, disposition, attributes, template):
        assert not share & 4, "delete sharing would lose the pin"
        try:
            if disposition != 3:
                os.close(os.open(path, os.O_CREAT | os.O_RDWR | (os.O_EXCL if disposition == 1 else 0), 0o600))
            os.lstat(path)
        except OSError as exc:
            self.error = exc.errno
            return None
        self.opened.append((path, access))
        return len(self.opened)

    def GetFileInformationByHandleEx(self, handle, kind, info, size):
        if "information" in self.refuse:
            self.error = errno.EIO
            return 0
        mode = os.lstat(self.opened[handle - 1][0]).st_mode
        info[0] = (stat.FILE_ATTRIBUTE_REPARSE_POINT if stat.S_ISLNK(mode) else 0) \
            | (stat.FILE_ATTRIBUTE_DIRECTORY if stat.S_ISDIR(mode) else 0)
        return 1

    def GetFinalPathNameByHandleW(self, fd, buf, size, flags):
        if "path" in self.refuse:
            self.error = errno.EIO
            return 0
        buf.value = self.paths[fd]
        if buf.value.startswith("S:"):  # a `subst` drive, here a link: its handle names the real folder
            buf.value = NtPath.realpath(buf.value)
        return len(buf.value)

    def CloseHandle(self, handle):
        self.closed = handle

    # msvcrt
    def get_osfhandle(self, fd):
        return fd

    def open_osfhandle(self, handle, flags):
        path, access = self.opened[handle - 1]
        fd = os.open(path, os.O_RDWR if access & 0x40000000 else os.O_RDONLY)
        self.paths[fd] = path
        return fd


@unittest.skipIf(os.name == "nt", "the real calls are tested there")
class Drive(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        before = os.getcwd()
        os.chdir(folder.name)
        self.addCleanup(os.chdir, before)
        for made in (HOME, "C:/engine/repo"):
            os.makedirs(made)
        self.host = Path("C:/engine/AGENTS.md")
        self.host.write_text("host\n", encoding="utf-8")
        self.kernel, self.out = Kernel(), io.StringIO()
        nt = SimpleNamespace(platform="win32", stdout=self.out, stderr=self.out, argv=[])
        for patch in (
                mock.patch.object(chi, "os", NtOs()), mock.patch.object(chi, "sys", nt),
                mock.patch.object(trust, "sys", nt), mock.patch.object(trust, "file_lock", file_lock, create=True),
                mock.patch.object(chi, "_win_kernel32", lambda: self.kernel),
                mock.patch.object(stat, "IO_REPARSE_TAG_SYMLINK", SYMLINK, create=True),
                mock.patch.object(stat, "IO_REPARSE_TAG_MOUNT_POINT", JUNCTION, create=True),
                mock.patch.object(ctypes, "get_last_error", lambda: self.kernel.error, create=True),
                mock.patch.object(ctypes, "WinError", lambda code: OSError(code, os.strerror(code)), create=True),
                mock.patch.dict(sys.modules, {"msvcrt": self.kernel})):
            patch.start()
            self.addCleanup(patch.stop)

    def link(self, home=APP):
        return chi.ensure_linked(home, "C:/engine/repo", HOME)

    def test_a_fresh_home_is_created_and_linked_once(self):
        self.assertEqual(chi.check(APP, "C:/engine/repo", HOME), "ok")
        self.assertFalse(os.path.exists(APP))
        self.assertEqual(self.link(), "linked")
        self.assertEqual(Path(APP, "AGENTS.md").read_text(encoding="utf-8"), "host\n")
        self.assertEqual((self.link(), self.link(APP.replace("/", "/./"))), ("already-set", "already-set"))
        self.assertEqual((chi.create_home(APP, HOME), chi.ensure_child_dir(APP, "skills", HOME),
                          chi.ensure_child_dir(APP, "skills", HOME)), ("ok", "ok", "ok"))
        self.assertTrue(os.path.isdir(f"{APP}/skills"))

    def test_the_owners_home_is_refused_in_any_spelling(self):
        for home in (f"{HOME}/.codex", f"{HOME}/.CODEX/below", HOME):
            self.assertEqual(self.link(home), "owner-home")
        os.makedirs(f"{HOME}/real")
        os.symlink("real", f"{HOME}/.codex")
        self.assertEqual(self.link(f"{HOME}/real"), "owner-home")
        os.unlink(f"{HOME}/.codex")
        os.symlink(".codex", f"{HOME}/.codex")
        self.assertEqual(self.link(), "owner-home")         # its links never end
        self.assertFalse(os.path.exists(APP))

    def test_a_directory_that_turns_out_to_be_the_owners_is_refused(self):
        os.makedirs(APP)
        here = os.stat(APP)
        with mock.patch.object(chi, "_owner_anchor", lambda home: ((here.st_dev, here.st_ino), [])):
            self.assertEqual(self.link(), "owner-home")
        os.rmdir(APP)
        with mock.patch.object(chi, "_owner_moved", return_value=True):
            self.assertEqual(self.link(), "owner-home")
            self.assertFalse(os.path.exists(APP))
            os.makedirs(APP)
            self.assertEqual(self.link(), "owner-home")
        self.assertEqual(os.listdir(APP), [])

    def test_a_drive_that_stands_for_a_folder_is_judged_by_that_folder(self):
        for folder, answer in ((f"{HOME}/.codex/below", "owner-home"), (f"{HOME}/.codex", "owner-home"),
                               (HOME, "owner-home"), (f"{HOME}/plain", "linked")):
            os.makedirs(folder, exist_ok=True)
            os.symlink(os.path.abspath(folder), "S:")
            before = sorted(os.listdir(folder))
            home = "S:/.codex/app" if folder == HOME else "S:/app"
            with self.subTest(folder):
                self.assertEqual(self.link(home), answer)
                if answer == "owner-home":
                    self.assertEqual(chi.create_home(home, HOME), answer)
                    self.assertTrue(chi.is_owner_codex_home(home, HOME))
                    self.assertEqual(sorted(os.listdir(folder)), before)
            os.unlink("S:")
        os.symlink(os.path.abspath(HOME), "S:")             # a share of this PC, mapped to a drive
        with mock.patch.object(chi, "win_path", return_value="//localhost/below"):
            self.assertEqual(self.link("S:/app"), "invalid-home")

    def test_a_short_name_for_a_folder_above_the_owners_is_refused(self):
        os.makedirs(f"{HOME}/plain", exist_ok=True)
        real, calls = chi.win_path, []

        def long_name(fd):
            calls.append(fd)                                # the drive root, then the opened folder
            return real(fd) if len(calls) == 1 else HOME
        with mock.patch.object(chi, "win_path", side_effect=long_name):
            self.assertEqual(self.link(f"{HOME}/plain"), "owner-home")
        self.assertEqual(os.listdir(f"{HOME}/plain"), [])
        # ~/.codex leads to a folder that is gone: nothing is made there, whatever name leads to it.
        os.symlink("../../Long Directory/vault", f"{HOME}/.codex")
        os.makedirs("C:/LONGDI~1")
        real = chi._win_undevice
        with mock.patch.object(chi, "_win_undevice", lambda path: real(path).replace("LONGDI~1", "Long Directory")):
            self.assertEqual(self.link("C:/LONGDI~1/vault"), "owner-home")
        self.assertEqual(os.listdir("C:/LONGDI~1"), [])

    def test_spellings_windows_would_rewrite_are_invalid(self):
        for home in ("//server/share/codex", "relative/codex", "C:codex", "C:/app./codex", "C:/app /codex",
                     "C:/app/a:b", "C:/app/../codex"):
            self.assertEqual(self.link(home), "invalid-home", home)
        os.makedirs(APP)
        for name in ("skills.", "a:b", "a?"):
            with self.assertRaises(ValueError):
                chi.ensure_child_dir(APP, name, HOME)

    def test_no_link_or_file_on_the_way_is_followed(self):
        os.makedirs("C:/elsewhere")
        os.symlink(os.path.abspath("C:/elsewhere"), f"{HOME}/app")
        self.assertEqual(self.link(), "invalid-home")
        os.unlink(f"{HOME}/app")
        Path(f"{HOME}/app").write_text("a file")
        self.assertEqual(self.link(), "invalid-home")
        os.unlink(f"{HOME}/app")
        os.makedirs(APP)
        os.symlink(os.path.abspath("C:/elsewhere"), f"{APP}/skills")
        self.assertEqual(chi.ensure_child_dir(APP, "skills", HOME), "invalid-child")
        self.assertEqual(os.listdir("C:/elsewhere"), [])

    def test_a_call_that_fails_is_an_error_not_an_answer(self):
        os.makedirs(APP)
        self.kernel.refuse = {"information"}
        with self.assertRaises(OSError):
            self.link()
        self.assertEqual(self.kernel.closed, len(self.kernel.opened))
        self.kernel.refuse = {"path"}
        with self.assertRaises(OSError):
            self.link()
        self.assertEqual(os.listdir(APP), [])

    def test_a_folder_made_meanwhile_is_used(self):
        def raced(path, *a, **kw):
            os.mkdir(path)
            raise FileExistsError(path)
        with mock.patch.object(NtOs, "mkdir", staticmethod(raced), create=True):
            self.assertEqual(self.link(), "linked")

    def test_what_is_already_there_is_kept(self):
        os.makedirs(APP)
        target = f"{APP}/AGENTS.md"
        Path(target).write_text("mine", encoding="utf-8")
        self.assertEqual(self.link(), "foreign")
        with mock.patch.object(os.path, "samefile", side_effect=OSError):
            self.assertEqual(self.link(), "foreign")
        os.unlink(target)
        for text, answer in (("nowhere", "dangling"), (os.path.abspath("C:/engine"), "foreign")):
            os.symlink(text, target)
            self.assertEqual(self.link(), answer)
            with mock.patch.object(os, "readlink", side_effect=OSError):
                self.assertEqual(chi._win_linked(target, self.host), "foreign")
            os.unlink(target)
        Path(f"{APP}/AGENTS.override.md").write_text("mine", encoding="utf-8")
        self.assertEqual(self.link(), "overridden")

    def test_without_the_symlink_privilege_the_file_is_hard_linked(self):
        def refused(code):
            error = OSError("no")
            error.winerror = code
            return mock.patch.object(os, "symlink", side_effect=error)
        with refused(5), self.assertRaises(OSError):
            self.link()
        with refused(1314):
            self.assertEqual((self.link(), self.link()), ("linked", "already-set"))
        self.assertTrue(os.path.samefile(self.host, f"{APP}/AGENTS.md"))

    def hard_links_only(self):
        error = OSError("no")
        error.winerror = 1314
        patch = mock.patch.object(os, "symlink", side_effect=error)
        patch.start()
        self.addCleanup(patch.stop)
        self.assertEqual(self.link(), "linked")
        return Path(APP, "AGENTS.md")

    def update(self, text="new\n"):
        Path("C:/engine/next").write_text(text, encoding="utf-8")
        os.replace("C:/engine/next", self.host)

    def test_a_host_file_replaced_by_an_update_is_linked_again(self):
        target = self.hard_links_only()
        for text in ("new\n", "newer\n"):
            self.update(text)
            self.assertEqual((self.link(), self.link()), ("linked", "already-set"))
            self.assertEqual(target.read_text(encoding="utf-8"), text)
        with open(self.host, "a", encoding="utf-8") as host:    # the host edits its own file
            host.write("more\n")
        self.assertEqual(self.link(), "already-set")
        self.update()
        self.assertEqual((self.link(), target.read_text(encoding="utf-8")), ("linked", "new\n"))
        self.assertEqual(sorted(os.listdir(APP)), ["AGENTS.md", "AGENTS.md.host-link"])

    def test_what_a_person_wrote_is_kept_after_an_update(self):
        target = self.hard_links_only()
        with open(target, "a", encoding="utf-8") as mine:       # in place: the file ID stays
            mine.write("mine\n")
        self.update()
        self.assertEqual((self.link(), target.read_text(encoding="utf-8")), ("foreign", "host\nmine\n"))
        os.unlink(target)
        self.assertEqual(self.link(), "linked")
        Path(APP, "own").write_text("new\n", encoding="utf-8")  # the same text in another file
        os.replace(Path(APP, "own"), target)
        kept = os.stat(target).st_ino
        self.update("newer\n")
        self.assertEqual((self.link(), os.stat(target).st_ino), ("foreign", kept))

    def test_without_a_readable_note_nothing_is_replaced(self):
        target = self.hard_links_only()
        note = Path(APP, "AGENTS.md.host-link")
        text = note.read_text(encoding="utf-8")
        self.update()
        for broken in ("", "[]", text[:-1]):
            note.write_text(broken, encoding="utf-8")
            self.assertEqual(self.link(), "foreign")
        note.unlink()
        self.assertEqual((self.link(), target.read_text(encoding="utf-8")), ("foreign", "host\n"))
        self.assertFalse(note.exists())

    def test_a_read_only_file_is_not_linked_again_and_leaves_nothing_behind(self):
        target = self.hard_links_only()
        self.update()
        made = []
        real = os.link
        for path in (target, Path(self.host)):
            os.chmod(path, 0o444)
            with mock.patch.object(os, "link", lambda *args: (made.append(args), real(*args))), \
                    self.assertRaises(PermissionError):
                self.link()
            os.chmod(path, 0o644)
            self.assertEqual(target.read_text(encoding="utf-8"), "host\n")
        self.assertEqual(made, [])
        self.assertEqual(self.link(), "linked")

    def test_a_link_that_cannot_be_renewed_leaves_the_old_text(self):
        target = self.hard_links_only()
        self.update()
        for call in ("link", "replace"):
            with mock.patch.object(os, call, side_effect=PermissionError), self.assertRaises(PermissionError):
                self.link()
            self.assertEqual(target.read_text(encoding="utf-8"), "host\n")
        with mock.patch.object(chi, "_owner_moved", return_value=True):
            self.assertEqual(self.link(), "owner-home")
        self.assertEqual(sorted(os.listdir(APP)), ["AGENTS.md", "AGENTS.md.host-link"])

        def raced(source, name):
            os.unlink(target)
            real(self.host, target)
            raise PermissionError(name)
        real = os.link
        with mock.patch.object(os, "link", raced):
            self.assertEqual(self.link(), "already-set")

    def saving(self, target, text, after):
        """A person saves their own file over `target` once `after` has answered."""
        def saved(*args):
            answer = real(*args)
            Path("C:/mine").write_text(text, encoding="utf-8")
            os.replace("C:/mine", target)
            return answer
        real = getattr(chi, after)
        return mock.patch.object(chi, after, saved)

    def test_a_file_saved_while_the_core_starts_is_kept(self):
        target = self.hard_links_only()
        for after in ("_win_linked", "_owner_moved"):
            with self.saving(target, "mine\n", after):         # as it finds its own link
                self.assertEqual(self.link(), "already-set")
            self.update(f"{after}\n")
            self.assertEqual((self.link(), target.read_text(encoding="utf-8")), ("foreign", "mine\n"))
            os.unlink(target)
            self.assertEqual(self.link(), "linked")
        self.update()
        with self.saving(target, "mine\n", "_owner_moved"):    # as it renews the link
            self.assertEqual(self.link(), "foreign")
        self.assertEqual((self.link(), target.read_text(encoding="utf-8")), ("foreign", "mine\n"))
        self.assertEqual(sorted(os.listdir(APP)), ["AGENTS.md", "AGENTS.md.host-link"])

    def test_no_note_is_written_once_the_folder_is_the_owners(self):
        self.hard_links_only()
        Path(APP, "AGENTS.md.host-link").unlink()
        with mock.patch.object(chi, "_owner_moved", return_value=True):
            self.assertEqual(self.link(), "already-set")
        self.assertEqual(os.listdir(APP), ["AGENTS.md"])

    def test_a_temporary_name_already_in_use_is_left_alone(self):
        self.hard_links_only()
        note = Path(APP, "AGENTS.md.host-link")
        note.unlink()
        taken = [Path(f"{APP}/{name}.taken.tmp") for name in ("AGENTS.md", "AGENTS.md.host-link")]
        for path in taken:
            path.write_text("other", encoding="utf-8")
        with mock.patch.object(chi.secrets, "token_hex", return_value="taken"):
            self.assertEqual((self.link(), note.exists()), ("already-set", False))
            taken[1].unlink()
            self.assertEqual((self.link(), note.exists()), ("already-set", True))
            self.update()
            with self.assertRaises(FileExistsError):
                self.link()
        self.assertEqual(taken[0].read_text(encoding="utf-8"), "other")

    def test_a_note_that_cannot_be_written_is_written_at_the_next_start(self):
        with mock.patch.object(os, "replace", side_effect=PermissionError):
            target = self.hard_links_only()
        self.assertEqual(os.listdir(APP), ["AGENTS.md"])
        self.assertEqual(self.link(), "already-set")
        self.update()
        self.assertEqual((self.link(), target.read_text(encoding="utf-8")), ("linked", "new\n"))

    def test_another_launch_that_links_first_wins(self):
        real = os.symlink
        for text, answer in ((None, "already-set"), ("nowhere", "foreign")):
            def raced(source, target, text=text):
                real(text or source, target)
                raise FileExistsError(target)
            with mock.patch.object(os, "symlink", raced):
                self.assertEqual(self.link(), answer)
            os.unlink(f"{APP}/AGENTS.md")

    def test_the_text_of_a_link_loses_its_device_prefix(self):
        for raw, text in (("\\\\?\\C:\\a", "C:\\a"), ("\\\\?\\UNC\\s\\d", "\\\\s\\d"), ("C:\\a", "C:\\a")):
            with mock.patch.object(os, "readlink", return_value=raw):
                self.assertEqual(chi._win_link_text("x"), text)

    def test_the_outcome_is_one_line_without_a_carriage_return(self):
        self.out.reconfigure = mock.Mock()
        with mock.patch.object(Path, "home", return_value=Path(HOME)), contextlib.redirect_stdout(self.out):
            self.assertEqual(chi.main([APP, "C:/engine/repo"]), 0)
        self.assertEqual(self.out.getvalue(), "linked\n")
        self.out.reconfigure.assert_called_once_with(newline="\n")

    def record(self, repo="C:/engine/repo", root="C:\\work"):
        return trust._record(APP, root, repo, HOME)

    def test_a_folder_is_trusted_once_and_the_rest_is_kept(self):
        os.makedirs(APP)
        config = Path(APP, "config.toml")
        self.assertEqual((self.record(), self.record()), ("trusted", "already-set"))
        config.write_text('model = "王"', encoding="utf-8")
        for repo in ("C:/engine/repo", "C:/Users"):         # on a desktop host, and on another
            config.write_text('model = "王"', encoding="utf-8")
            self.assertEqual(self.record(repo), "trusted")
            self.assertEqual(config.read_bytes().decode("utf-8"),
                             'model = "王"\n\n[projects."C:\\\\work"]\ntrust_level = "trusted"\n')
        self.assertEqual(sorted(os.listdir(APP)), ["config.toml", "config.toml.lock"])

    def test_a_config_that_cannot_be_replaced_stays_as_it_was(self):
        os.makedirs(APP)
        config = Path(APP, "config.toml")
        config.write_text("a = 1\n", encoding="utf-8")
        with mock.patch.object(os, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.record()

        def vanished(source, target):
            os.unlink(source)
            raise PermissionError(target)
        with mock.patch.object(os, "replace", vanished), self.assertRaises(PermissionError):
            self.record()
        self.assertEqual(config.read_text(encoding="utf-8"), "a = 1\n")
        self.assertEqual(sorted(os.listdir(APP)), ["config.toml", "config.toml.lock"])

    def test_on_a_desktop_host_no_link_is_written_through(self):
        os.makedirs(APP)
        Path("C:/other.toml").write_text("", encoding="utf-8")
        for name in ("config.toml.lock", "config.toml"):
            os.symlink(os.path.abspath("C:/other.toml"), f"{APP}/{name}")
            with self.assertRaises(OSError) as refused:
                self.record()
            self.assertEqual(refused.exception.errno, errno.ELOOP)
            os.unlink(f"{APP}/{name}")
        self.assertEqual(Path("C:/other.toml").read_text(encoding="utf-8"), "")


class Declarations(unittest.TestCase):
    def test_the_calls_are_declared_once(self):
        loaded = []

        class Library:
            def __init__(self, name, **kw):
                loaded.append(name)

            def __getattr__(self, name):
                self.__dict__[name] = SimpleNamespace()
                return self.__dict__[name]
        with mock.patch.object(chi, "_WIN_KERNEL32", None), mock.patch.object(ctypes, "WinDLL", Library, create=True):
            self.assertIs(chi._win_kernel32(), chi._win_kernel32())
            self.assertIsNotNone(chi._win_kernel32().CreateFileW.restype)
        self.assertEqual(loaded, ["kernel32"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
