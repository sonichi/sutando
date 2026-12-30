"""An install's wait for its session ends in one decision: either the start stands and what waited on it
runs, or, decided under the agent lock, it is undone and what waited on it withdrawn."""
from __future__ import annotations

import contextlib
import io
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ag2_sparrow import connect_common as cm  # noqa: E402


class DecidesOnce(unittest.TestCase):
    def settle(self, looks):
        """await_started for one pending start whose holder is found (a record) or not (None) at each look."""
        calls = {"then": 0, "failed": 0, "undo": 0}
        self.locked, self.looked_under_lock = False, []

        def step(name, line=""):
            def run():
                calls[name] += 1
                return line
            return run
        shape = mock.Mock(job="probe-job")
        pending = {"shape": shape, "root": "the-root", "before": {}, "advice": "", "holder": None,
                   "undo": [], "then": [step("then")], "failed": [step("failed"), step("failed", "the bridge unit was removed")]}
        left = list(looks)

        def look(*a, **k):
            self.looked_under_lock.append(self.locked)
            return left.pop(0)

        @contextlib.contextmanager
        def lock(root):
            self.locked = True
            try:
                yield
            finally:
                self.locked = False

        def undo(p):
            self.assertTrue(self.locked, "a start is undone only under the agent lock")
            calls["undo"] += 1
            return "the job was stopped"
        err = io.StringIO()
        with mock.patch.object(cm, "_fresh_holder", look), \
                mock.patch.dict(cm._PENDING, {threading.get_ident(): [pending]}), mock.patch.dict(cm._STARTED), \
                mock.patch.object(cm, "_holder_problem", lambda shape, root, rec, p: "" if rec else "no launcher holds it"), \
                mock.patch.object(cm, "agent_lock", lock), \
                mock.patch.object(cm, "_undo_start", undo), mock.patch.object(cm, "linger", lambda shape: None), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = cm.await_started()
        return rc, calls, err.getvalue()

    def test_a_holder_found_at_the_second_look_keeps_what_waited_on_it(self):
        rc, calls, said = self.settle([None, {"pid": 7}])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, {"then": 1, "failed": 0, "undo": 0}, "nothing is withdrawn from a start that stands")
        self.assertEqual(said, "")
        self.assertEqual(self.looked_under_lock, [False, True], "the look that decides is made under the lock")

    def test_a_holder_missing_at_both_looks_is_undone_once_and_says_so(self):
        rc, calls, said = self.settle([None, None])
        self.assertEqual(rc, 1)
        self.assertEqual(calls, {"then": 0, "failed": 2, "undo": 1})
        self.assertIn("the job was stopped; the bridge unit was removed", said)

    def test_a_holder_found_at_once_is_never_looked_at_again(self):
        rc, calls, said = self.settle([{"pid": 7}])
        self.assertEqual((rc, calls), (0, {"then": 1, "failed": 0, "undo": 0}))


if __name__ == "__main__":
    unittest.main()
