#!/usr/bin/env python3
"""result_publish.py and current-track-write.py end when nothing ever arrives on stdin, and only then.

An agent that starts one of them without its text used to leave a process that waits forever. A writer
that is slow to start, or slow between two parts, still gets its whole text in.

Run: python3 tests/stdin-body-wait-limit.test.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
# Each script through its own main, with a short limit in place of its minutes.
RUN = ("import runpy, sys; sys.path.insert(0, {src!r}); import result_publish; "
       "result_publish.STDIN_WAIT_S = {wait}; sys.argv = sys.argv[1:]; "
       "{main}")
PUBLISH = "sys.exit(result_publish.main(sys.argv))"
TRACK = "runpy.run_path(sys.argv[0], run_name='__main__')"


class StdinWait(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = Path(td.name)
        (self.dir / "results").mkdir()
        self.targets = (
            ("publish", PUBLISH, ["result_publish.py"], self.dir / "results" / "proactive-1.txt", 2),
            ("track", TRACK, [str(REPO / "scripts" / "current-track-write.py"), "append"], self.dir / "current-track.md", 1),
        )

    def start(self, main, argv, target, stdin, wait=1.0):
        code = RUN.format(src=str(REPO / "src"), wait=wait, main=main)
        return subprocess.run([sys.executable, "-c", code, *argv, str(target)], stdin=stdin, capture_output=True,
                              text=True, timeout=25, env=isolated_child_env())

    def test_a_stdin_that_never_sends_or_closes_ends_and_writes_nothing(self):
        for name, main, argv, target, rc in self.targets:
            with self.subTest(name):
                r, keep = os.pipe()
                try:
                    done = self.start(main, argv, target, r)
                finally:
                    os.close(r)
                    os.close(keep)
                self.assertEqual(done.returncode, rc, done.stderr)
                self.assertIn("nothing arrived on stdin", done.stderr)
                self.assertFalse(target.exists())

    def test_a_closed_stdin_is_said_plainly(self):
        for name, main, argv, target, rc in self.targets:
            with self.subTest(name):
                code = RUN.format(src=str(REPO / "src"), wait=20, main=main)
                done = subprocess.run(["bash", "-c", 'exec "$@" <&-', "bash", sys.executable, "-c", code, *argv, str(target)],
                                      capture_output=True, text=True, timeout=15,
                                      env=isolated_child_env())
                self.assertEqual(done.returncode, rc, done.stderr)
                self.assertIn("stdin is closed", done.stderr)
                self.assertNotIn("Traceback", done.stderr)
                self.assertFalse(target.exists())

    def test_a_slow_writer_gets_its_whole_text_in(self):
        """Slow to start within the limit, then a pause longer than the whole limit."""
        for name, main, argv, target, _ in self.targets:
            with self.subTest(name):
                r, w = os.pipe()

                def write():
                    time.sleep(1.0)
                    os.write(w, b"## first part\n")
                    time.sleep(5.0)
                    os.write(w, b"second part\n")
                    os.close(w)
                t = threading.Thread(target=write)
                t.start()
                try:
                    done = self.start(main, argv, target, r, wait=4.0)
                finally:
                    t.join()
                    os.close(r)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("## first part\nsecond part\n", target.read_text())

    def test_each_copy_refuses_in_its_own_process_too(self):
        sys.path[:0] = [str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")]
        import result_publish
        from ag2_sparrow import result_publish as vendored
        spec = importlib.util.spec_from_file_location("current_track_write", REPO / "scripts" / "current-track-write.py")
        track = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(track)
        out = self.dir / "results" / "proactive-2.txt"
        for name, limited, call, rc in (
                ("src", result_publish, lambda: result_publish.main(["result_publish.py", str(out)]), 2),
                ("vendored", vendored, lambda: vendored.main(["result_publish.py", str(out)]), 2),
                ("track", result_publish, lambda: track.main(["append", str(out)]), 1)):
            r, keep = os.pipe()
            with self.subTest(name), os.fdopen(r) as silent, os.fdopen(keep, "w"):
                for stdin, says in ((silent, "nothing arrived on stdin"), (None, "stdin is closed")):
                    err = io.StringIO()
                    with mock.patch.object(sys, "stdin", stdin), mock.patch.object(limited, "STDIN_WAIT_S", 0.1), \
                            contextlib.redirect_stderr(err):
                        self.assertEqual(call(), rc)
                    self.assertIn(says, err.getvalue())
                    self.assertFalse(out.exists())

    def test_an_empty_pipe_is_refused_and_publishes_nothing(self):
        """An agent that pipes nothing by mistake must not answer the owner with an empty file."""
        sys.path[:0] = [str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")]
        import result_publish
        from ag2_sparrow import result_publish as vendored
        for result in ("task-1.txt", "proactive-1.txt"):
            out = self.dir / "results" / result
            for body in ("", " \n\n"):
                for run in ("command", result_publish, vendored):
                    with self.subTest(result=result, body=body, run=getattr(run, "__name__", run)):
                        if run == "command":
                            done = subprocess.run([sys.executable, str(REPO / "src" / "result_publish.py"), str(out)],
                                                  input=body, capture_output=True, text=True, env=isolated_child_env())
                            rc, said = done.returncode, done.stderr
                        else:
                            err = io.StringIO()
                            with mock.patch.object(sys, "stdin", io.StringIO(body)), contextlib.redirect_stderr(err):
                                rc = run.main(["result_publish.py", str(out)])
                            said = err.getvalue()
                        self.assertEqual(rc, 2, said)
                        self.assertIn("no text arrived on stdin; nothing was published", said)
                        self.assertIn("[no-send]", said, "how to end a task without a reply")
                        self.assertEqual(list((self.dir / "results").iterdir()), [])

    def test_the_limit_leaves_minutes_to_a_slow_start(self):
        sys.path.insert(0, str(REPO / "src"))
        import result_publish
        self.assertGreaterEqual(result_publish.STDIN_WAIT_S, 600)


if __name__ == "__main__":
    unittest.main()
