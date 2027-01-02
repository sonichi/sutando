#!/usr/bin/env python3
"""The one-time clean-up of old credential-proxy logs (src/proxy_log_cleanup.py), on made-up logs in a temporary folder.

Run: python3 tests/proxy-log-cleanup.test.py
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import resource
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "skills" / "quota-tracker" / "scripts")]

import proxy_log_cleanup as plc  # noqa: E402
import proxy_retire as pr  # noqa: E402

HEAD = b"10:11:12.345 [Proxy] keychain write FAILED: Command failed: security add-generic-password "
ARGS = b"-U -s Made-up item -a someone -w "
VALUE = json.dumps({"some": {"text": "MADEUPWORDS", "note": "a } \" \\ { b"}}).encode()
PLAIN = b"10:11:12.000 [Proxy] OAuth token refreshed\n"


def blank(data: bytes) -> bytes:
    return b"".join(b"\n" if c == 10 else b" " for c in data)


class Logs(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.ws = Path(box.name) / "ws"
        (self.ws / "logs").mkdir(parents=True)
        self.tmp = Path(box.name) / "tmp.log"
        for patch in (mock.patch.object(plc, "TMP_LOG", self.tmp), mock.patch.object(plc, "_own_home", return_value=True)):
            patch.start()
            self.addCleanup(patch.stop)
        self.log = plc.files(self.ws)[0]

    def clean(self, *parts) -> bytes:
        """The log made of `parts` after a run; a part in a tuple is one that is to be blanked."""
        whole = b"".join(p[0] if isinstance(p, tuple) else p for p in parts)
        want = b"".join(blank(p[0]) if isinstance(p, tuple) else p for p in parts)
        self.log.write_bytes(whole)     # the same inode each time, as a system may hand out again
        plc.status = plc.run(self.ws)
        self.assertEqual(self.log.read_bytes(), want)
        return want


class WhatIsBlanked(Logs):
    def test_an_entry_goes_and_every_other_byte_stays(self):
        odd = b"\x00\xff\xfe not text\r\n\n  \n"
        self.clean(PLAIN, odd, (HEAD + ARGS + VALUE,), b"\nsecurity: a message that stays\n", PLAIN,
                   (HEAD + ARGS + VALUE,), b"\n", b"no line end")
        self.assertEqual(plc.status, 2)

    def test_a_value_over_several_lines_goes_whole(self):
        spread = json.dumps(json.loads(VALUE), indent=2).encode().replace(b"note", b"no\nte")
        self.clean(PLAIN, (HEAD + ARGS + spread,), b"\nsecurity: stays\n", PLAIN)
        self.clean(PLAIN, (HEAD + b"-a some\none " + ARGS + spread + b" -x",), b"\n", PLAIN)

    def test_a_value_whose_end_cannot_be_told_goes_up_to_the_next_entry(self):
        self.clean((HEAD + ARGS + VALUE[:-9] + b"\nmore of it",), b"\n", PLAIN)
        self.clean((HEAD + ARGS + b"word\nmore of it",), b"\n", PLAIN)
        self.clean(PLAIN, (HEAD + ARGS + VALUE[:-9],))

    def test_a_value_that_names_such_a_command_itself_is_one_entry(self):
        inner = json.dumps({"some": "Command failed: security add-generic-password x"}).encode()
        self.clean(PLAIN, (HEAD + ARGS + inner,), b"\n", PLAIN)
        self.assertEqual(plc.status, 1)

    def test_a_hex_value_and_a_full_path_are_taken_too(self):
        self.clean((HEAD.replace(b"security", b"/usr/bin/security") + b"-U -s x -X 6d61646575",), b"\nnext\n")

    def test_what_only_looks_alike_stays(self):
        self.clean(PLAIN, b"10:11:12.345 [Proxy] keychain write FAILED: 51\n", b"Command failed: security find-generic-password -w x\n",
                   b"run security add-generic-password by hand\n", b"10:11:12.345 [Proxy] keychain write FAILED: spawnSync security ETIMEDOUT\n")
        self.assertEqual(plc.status, 0)

    def test_an_entry_over_the_edge_of_a_chunk_is_found_once(self):
        entry = HEAD + ARGS + VALUE
        with mock.patch.object(plc, "CHUNK", 1024):
            for pad in range(1024 - len(entry) - 4, 1030, 7):
                self.clean(b"x" * pad + b"\n", (entry,), b"\n", PLAIN)
                self.assertEqual(plc.status, 1, pad)

    def test_many_entries_are_done_in_batches(self):
        self.clean(*([PLAIN, (HEAD + ARGS + VALUE,), b"\n"] * (plc.BATCH * 2 + 3)))
        self.assertEqual(plc.status, plc.BATCH * 2 + 3)


class TheFile(Logs):
    def test_it_keeps_its_identity_owner_and_mode_and_no_copy_is_left(self):
        self.log.write_bytes(PLAIN + HEAD + ARGS + VALUE + b"\n")
        os.chmod(self.log, 0o640)
        was = os.stat(self.log)
        plc.run(self.ws)
        now = os.stat(self.log)
        self.assertEqual((now.st_ino, now.st_uid, now.st_gid, stat.S_IMODE(now.st_mode), now.st_size),
                         (was.st_ino, was.st_uid, was.st_gid, 0o640, was.st_size))
        self.assertFalse([p for p in self.ws.rglob("*") if p.is_file() and b"MADEUPWORDS" in p.read_bytes()])

    def test_all_three_files_once_each_also_after_a_rotation(self):
        entry = HEAD + ARGS + VALUE + b"\n"
        for p in plc.files(self.ws):
            p.write_bytes(entry)
        self.assertTrue(plc.pending(self.ws))
        self.assertEqual(plc.run(self.ws), 3)
        self.assertFalse(plc.pending(self.ws))
        self.assertIsNone(plc.run(self.ws))
        os.replace(self.log, self.log.with_name(self.log.name + ".1"))
        self.assertFalse(plc.pending(self.ws), "the same file under its new name")
        self.tmp.rename(self.tmp.with_suffix(".old"))
        self.tmp.write_bytes(entry)
        self.assertEqual(plc.run(self.ws), 1, "another file in its place is a new one")

    def test_a_cleaned_file_that_grew_is_still_done_and_one_rewritten_under_its_inode_is_not(self):
        self.log.write_bytes(HEAD + ARGS + VALUE + b"\n" + PLAIN)
        self.assertEqual(plc.run(self.ws), 1)
        with open(self.log, "ab") as f:
            f.write(PLAIN * 300)
        self.assertIsNone(plc.run(self.ws), "only what was added is looked at, and nothing is said of it")
        self.assertFalse(plc.pending(self.ws))
        with open(self.log, "ab") as f:
            f.write(HEAD + ARGS + VALUE + b"\n" + PLAIN)
        with mock.patch.object(plc, "entries", side_effect=plc.entries) as looked:
            self.assertEqual(plc.run(self.ws), 1, "an entry added later is found")
        self.assertGreater(looked.call_args.args[2], 4096)
        self.assertNotIn(b"MADEUPWORDS", self.log.read_bytes())
        self.assertEqual(json.loads((self.ws / "state" / plc.DONE).read_text())[str(self.log)]["entries"], 2)
        inode = self.log.stat().st_ino
        with open(self.log, "r+b") as f:
            f.write(HEAD + ARGS + VALUE)
        self.assertEqual((self.log.stat().st_ino, plc.pending(self.ws)), (inode, True))
        self.assertEqual(plc.run(self.ws), 1)

    def test_a_record_of_another_shape_marks_nothing(self):
        self.log.write_bytes(PLAIN)
        (self.ws / "state").mkdir()
        for text in ("{cut", "[]", '{"a": 1}', '{"a": {"id": "1:2"}}'):
            (self.ws / "state" / plc.DONE).write_text(text)
            self.assertTrue(plc.pending(self.ws), text)

    def test_a_link_an_empty_and_a_missing_file_are_left_alone(self):
        other = self.ws / "other"
        other.write_bytes(HEAD + ARGS + VALUE)
        self.log.symlink_to(other)
        self.tmp.write_bytes(b"")
        self.assertFalse(plc.pending(self.ws))
        self.assertIsNone(plc.run(self.ws))
        self.assertIn(b"MADEUPWORDS", other.read_bytes())
        with self.assertRaises(OSError):
            plc.clean(self.log)

    def test_a_file_that_cannot_be_finished_is_tried_again_and_the_others_are_done(self):
        for p in (self.log, self.tmp):
            p.write_bytes(HEAD + ARGS + VALUE)
        real = plc.clean
        for error in (PermissionError("no"), plc.Changed()):
            def fails(path, since=0):
                if path == self.log:
                    raise error
                return real(path, since)
            with self.subTest(error=error), mock.patch.object(plc, "clean", fails), contextlib.redirect_stdout(io.StringIO()) as out:
                plc.run(self.ws)
                self.assertRegex(out.getvalue(), r"^proxy-log-cleanup: credential-proxy\.log left for the next start \(\w+\)\n$")
                self.assertTrue(plc.pending(self.ws))
        self.assertNotIn(b"MADEUPWORDS", self.tmp.read_bytes())
        self.assertEqual(plc.run(self.ws), 1)

    def test_a_file_cut_short_meanwhile_is_never_made_longer(self):
        self.log.write_bytes(PLAIN * 50 + HEAD + ARGS + VALUE)
        real = plc._finish

        def cut(fd, batch):
            os.truncate(self.log, 10)
            real(fd, batch)
        with mock.patch.object(plc, "_finish", cut), self.assertRaises(plc.Changed):
            plc.clean(self.log)
        self.assertEqual(self.log.read_bytes(), PLAIN[:10])

    def test_a_file_that_ends_early_or_a_write_that_is_cut_short_is_not_taken_as_done(self):
        self.log.write_bytes(HEAD + ARGS + VALUE)
        with mock.patch.object(os, "pwrite", return_value=1), self.assertRaises(OSError):
            plc.clean(self.log)
        fd = os.open(self.log, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        with mock.patch.object(plc, "CHUNK", 64), self.assertRaises(plc.Changed):
            list(plc.entries(fd, 1 << 20))

    def test_a_file_emptied_and_filled_again_keeps_its_new_lines(self):
        whole = PLAIN + HEAD + ARGS + VALUE + b"\n"
        for at in (0, 1):       # before the first step, and between two
            self.log.write_bytes(whole)
            real, steps = plc._blank, []

            def refilled(fd, start, end):
                real(fd, start, end)
                steps.append(1)
                if len(steps) == at:
                    self.log.write_bytes(PLAIN * 20)
            finish = plc._finish

            def first(fd, batch):
                if at == 0:
                    self.log.write_bytes(PLAIN * 20)
                finish(fd, batch)
            with self.subTest(at=at), mock.patch.object(plc, "_blank", refilled), mock.patch.object(plc, "_finish", first), \
                    self.assertRaises(plc.Changed):
                plc.clean(self.log)
            self.assertEqual(self.log.read_bytes(), PLAIN * 20)

    def test_a_record_that_cannot_be_kept_ends_nothing(self):
        import local_record
        for p in (self.log, self.tmp):
            p.write_bytes(HEAD + ARGS + VALUE)
        with mock.patch.object(local_record, "write_whole", side_effect=OSError("full")), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(plc.run(self.ws))
        self.assertEqual(out.getvalue().count("left for the next start (OSError)"), 2)
        self.assertNotIn(b"MADEUPWORDS", self.log.read_bytes() + self.tmp.read_bytes())

    def test_the_tmp_log_is_left_out_under_another_home_folder(self):
        mock.patch.stopall()
        with mock.patch.dict(os.environ, {"HOME": str(self.ws)}):
            self.assertEqual(plc.files(self.ws), [self.log, self.log.with_name(self.log.name + ".1")])
        import pwd
        with mock.patch.dict(os.environ, {"HOME": pwd.getpwuid(os.getuid()).pw_dir}):
            self.assertEqual(len(plc.files(self.ws)), 3)
        with mock.patch.object(pwd, "getpwuid", side_effect=KeyError("no such uid")):
            self.assertEqual(len(plc.files(self.ws)), 2)

    def test_a_second_run_at_the_same_time_leaves_it_to_the_first(self):
        from file_lock import try_lock_fd
        self.log.write_bytes(HEAD + ARGS + VALUE)
        (self.ws / "state").mkdir()
        fd = os.open(str(self.ws / "state" / "proxy-log-cleanup.lock"), os.O_CREAT | os.O_RDWR)
        self.addCleanup(os.close, fd)
        self.assertTrue(try_lock_fd(fd))
        self.assertIsNone(plc.run(self.ws))
        self.assertTrue(plc.pending(self.ws))


class WhileOthersWrite(Logs):
    def test_lines_appended_meanwhile_all_stay(self):
        """A writer that holds the file open, as the proxy does: its lines are all there and it is still the same file."""
        self.log.write_bytes((PLAIN * 200 + HEAD + ARGS + VALUE + b"\n") * 400)
        size = self.log.stat().st_size
        code = ("import os,sys,time\nfd=os.open(sys.argv[1],os.O_WRONLY|os.O_APPEND)\nn=0\nend=time.time()+20\n"
                "print('on',flush=True)\nwhile not os.path.exists(sys.argv[2]) and time.time()<end:\n"
                " os.write(fd,b'appended %07d\\n'%n); n+=1\nprint(n)")
        stop = self.ws / "stop"
        writer = subprocess.Popen([sys.executable, "-c", code, str(self.log), str(stop)], stdout=subprocess.PIPE, text=True)
        writer.stdout.readline()
        for _ in range(5):          # over and over, so that the two really overlap
            plc.clean(self.log)
        stop.touch()
        count = int(writer.communicate(timeout=30)[0])
        data = self.log.read_bytes()
        self.assertGreater(count, 100)
        self.assertEqual(data[size:], b"".join(b"appended %07d\n" % n for n in range(count)))
        self.assertEqual(data[:size], (PLAIN * 200 + blank(HEAD + ARGS + VALUE) + b"\n") * 400)

    def test_a_run_cut_off_at_any_write_is_finished_by_the_next(self):
        whole = PLAIN + (HEAD + ARGS + json.dumps(json.loads(VALUE), indent=1).encode() + b"\nsecurity: stays\n" + PLAIN) * 3
        want = PLAIN + (blank(HEAD + ARGS + json.dumps(json.loads(VALUE), indent=1).encode()) + b"\nsecurity: stays\n" + PLAIN) * 3
        real, writes = os.pwrite, 9     # three for each: its later lines, the rest of the first, the first words
        for stop in range(writes + 1):
            with self.subTest(after=stop):
                self.log.unlink(missing_ok=True)
                self.log.write_bytes(whole)
                pid = os.fork()
                if pid == 0:
                    left = [stop]

                    def dies(*a):
                        if left[0] == 0:
                            os.kill(os.getpid(), signal.SIGKILL)
                        left[0] -= 1
                        return real(*a)
                    with mock.patch.object(os, "pwrite", dies):
                        plc.clean(self.log)
                    os._exit(0)
                _, status = os.waitpid(pid, 0)
                self.assertEqual(os.WIFSIGNALED(status), stop < writes)
                found = self.log.read_bytes()
                self.assertEqual(found.count(b"MADEUPWORDS"), max(0, 3 - stop))
                self.assertTrue(plc.pending(self.ws), "not marked as done")
                plc.clean(self.log)
                self.assertEqual(self.log.read_bytes(), want)

    def test_a_large_file_is_read_in_pieces(self):
        """300 MB, by the program itself: the memory it takes stays far below the size of the file."""
        block = PLAIN * 20000
        seen = hashlib.sha256()
        with open(self.log, "wb") as f:
            for n in range(300_000_000 // len(block)):
                f.write(block)
                seen.update(block)
                if n % 50 == 7:
                    f.write(HEAD + ARGS + VALUE + b"\n")
                    seen.update(blank(HEAD + ARGS + VALUE) + b"\n")
        before = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        env = {**os.environ, "TMPDIR": str(self.ws)}
        code = f"import sys; sys.path.insert(0, {str(REPO / 'src')!r}); import proxy_log_cleanup as p, pathlib; p.TMP_LOG = pathlib.Path({str(self.tmp)!r}); p._own_home = lambda: True; sys.exit(p.main())"
        began = time.monotonic()
        r = subprocess.run([sys.executable, "-c", code, "--workspace", str(self.ws)], env=env, capture_output=True, text=True, timeout=120)
        took = time.monotonic() - began
        self.assertRegex(r.stdout, r"^proxy-log-cleanup: old proxy logs cleaned up, \d+ entries\n$", r.stderr)
        peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
        self.assertLess(peak, 120_000_000, (before, took))
        now = hashlib.sha256()
        with open(self.log, "rb") as f:
            for piece in iter(lambda: f.read(1 << 20), b""):
                now.update(piece)
        self.assertEqual(now.hexdigest(), seen.hexdigest())


class TheProgram(Logs):
    def main(self, *argv) -> str:
        with mock.patch.object(os, "nice") as nice, mock.patch.object(os, "setpriority", create=True, side_effect=OSError("no")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(plc.main(list(argv)), 0)
        nice.assert_called_once_with(19)
        return out.getvalue()

    def test_it_says_one_line_with_the_count_and_then_nothing(self):
        self.log.write_bytes(HEAD + ARGS + VALUE + b"\n" + PLAIN)
        self.assertEqual(self.main("--workspace", str(self.ws)), "proxy-log-cleanup: old proxy logs cleaned up, 1 entry\n")
        import workspace_default
        with mock.patch.object(workspace_default, "resolve_workspace", return_value=self.ws):
            self.assertEqual(self.main(), "")
        kept = json.loads((self.ws / "state" / plc.DONE).read_text())
        self.assertEqual([(k, v["entries"]) for k, v in kept.items()], [(str(self.log), 1)])


class WhoStartsIt(Logs):
    def test_a_launch_starts_it_only_while_no_proxy_runs_and_something_is_left(self):
        started = []
        self.assertFalse(pr.clean_old_logs(self.ws, popen=lambda *a, **k: started.append(a), served=lambda: False))
        self.log.write_bytes(HEAD + ARGS + VALUE)
        self.assertFalse(pr.clean_old_logs(self.ws, popen=lambda *a, **k: started.append(a), served=lambda: True))
        self.assertEqual(started, [])
        self.assertTrue(pr.clean_old_logs(self.ws, popen=lambda a, **k: started.append((a, k["start_new_session"])), served=lambda: False))
        self.assertEqual(started, [([sys.executable, str(REPO / "src" / "proxy_log_cleanup.py"), "--workspace", str(self.ws)], True)])

    def test_the_port_says_whether_a_proxy_runs(self):
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            with mock.patch.object(pr, "PORT", s.getsockname()[1]):
                self.assertFalse(pr._served())
                s.listen(1)
                self.assertTrue(pr._served())

    def test_every_start_of_the_proxy_starts_it_in_the_background(self):
        wrapper = (REPO / "src" / "launchd" / "credential-proxy-wrapper.sh").read_text()
        begin = wrapper.index("# Clean up old proxy logs")
        self.assertLess(wrapper.index("\nkill_stale_holder\n"), begin)
        self.assertLess(begin, wrapper.index('exec "$NODE_BIN"'))
        part = wrapper[begin:wrapper.index("\n\n", begin)]
        self.assertTrue(part.endswith(") < /dev/null &"), part)
        box = self.ws / "repo"
        (box / "src").mkdir(parents=True)
        (box / "scripts").mkdir()
        (box / "scripts" / "python-binary.sh").write_text(f"resolve_python() {{ printf '%s' '{sys.executable}'; }}\n")
        (box / "src" / "proxy_log_cleanup.py").write_text("import time, pathlib; time.sleep(1); pathlib.Path(__file__).with_name('ran').touch()\n")
        began = time.monotonic()
        subprocess.run(["bash", "-c", f"set -euo pipefail\nREPO_ROOT='{box}'\n{part}\necho on"], check=True, stdout=subprocess.DEVNULL, timeout=10)
        self.assertLess(time.monotonic() - began, 0.9, "the proxy does not wait for it")
        deadline = time.monotonic() + 15
        while not (box / "src" / "ran").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue((box / "src" / "ran").exists())
        line = next(l for l in (REPO / "src" / "startup.sh").read_text().splitlines() if "proxy_log_cleanup.py" in l)
        self.assertTrue(line.endswith("&"))


if __name__ == "__main__":
    unittest.main()
