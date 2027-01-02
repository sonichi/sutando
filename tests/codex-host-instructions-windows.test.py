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
