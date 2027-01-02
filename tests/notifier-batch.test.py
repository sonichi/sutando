#!/usr/bin/env python3
"""src/delivery/notifier_batch.py answers several of the Codex notifier's read-only questions in
one interpreter. It must decide nothing: each answer is the exit status and output the separate
command gives for the same command line. This runs both ways on the same fixtures and compares."""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "src" / "delivery"), str(REPO / "src")]
import notifier_batch as batch  # noqa: E402

BATCH = REPO / "src" / "delivery" / "notifier_batch.py"
SCRIPTS = {
    "dispatch": REPO / "src" / "delivery" / "task_dispatch.py",
    "pickup": REPO / "src" / "delivery" / "codex_pickup.py",
    "incarnation": REPO / "src" / "process_incarnation.py",
}
ENV = dict(os.environ, PYTHONUTF8="1")


def separately(kind: str, *args: str) -> "tuple[int, str]":
    run = subprocess.run([sys.executable, str(SCRIPTS[kind]), *args], capture_output=True, text=True,
                         env=ENV, timeout=120)
    return run.returncode, run.stdout.rstrip("\r\n")


def batched(*groups: tuple) -> "tuple[int, list]":
    argv = []
    for i, group in enumerate(groups):
        if i:
            argv.append("--next")
        argv.extend(group)
    run = subprocess.run([sys.executable, str(BATCH), *argv], capture_output=True, text=True, env=ENV, timeout=120)
    answers = []
    for line in run.stdout.splitlines():
        status, _, printed = line.partition("|")
        answers.append((int(status), printed))
    return run.returncode, answers


class SameAnswersAsTheSeparateCommands(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="notifier batch ")       # a space, as real profiles have
        self.addCleanup(self._td.cleanup)
        self.ws = Path(self._td.name)
        for d in ("tasks", "results", "deliveries", "state/codex-notifier-inflight"):
            (self.ws / d).mkdir(parents=True)
        (self.ws / "tasks" / "task-open.txt").write_text("id: task-open\npriority: urgent\ntask: hi\n", encoding="utf-8")
        (self.ws / "tasks" / "task-done.txt").write_text("id: task-done\ntask: hi\n", encoding="utf-8")
        (self.ws / "results" / "task-done.txt").write_text("answered\n", encoding="utf-8")

    def groups(self) -> list:
        ws, tasks, results = str(self.ws), str(self.ws / "tasks"), str(self.ws / "results")
        inflight, deliveries = str(self.ws / "state" / "codex-notifier-inflight"), str(self.ws / "deliveries")
        return [
            ("dispatch", "has-result", results, "task-open.txt"),
            ("dispatch", "has-result", results, "task-done.txt"),
            ("dispatch", "head-abandoned", results, "task-open.txt", str(self.ws / "tasks" / "task-open.txt")),
            ("dispatch", "head-abandoned", results, "task-gone.txt", str(self.ws / "tasks" / "task-gone.txt")),
            ("dispatch", "inflight-live", inflight, "task-open.txt", "123:Thu Nov 12 03:56:18 2026"),
            ("dispatch", "worker-holds", deliveries, "task-open.txt"),
            ("dispatch", "worker-holds", str(self.ws / "no-such-root"), "task-open.txt"),
            ("dispatch", "priority-tier", str(self.ws / "tasks" / "task-open.txt")),
            ("dispatch", "priority-tier", str(self.ws / "tasks" / "task-done.txt")),
            ("dispatch", "announced-entry", tasks, "task-open.txt"),
            ("dispatch", "announced-entry", tasks, "../escape.txt"),
            ("dispatch", "has-result", results),                                   # a usage error: status 2
            ("pickup", "ready", ws, "sutando-core", "123:Thu Nov 12 03:56:18 2026"),
            ("incarnation", str(os.getpid())),
            ("incarnation", "not-a-pid"),
        ]

    def test_every_answer_is_the_separate_commands_status_and_output(self):
        groups = self.groups()
        expected = [separately(g[0], *g[1:]) for g in groups]
        status, answers = batched(*groups)
        self.assertEqual(status, 0)
        for group, want, got in zip(groups, expected, answers):
            self.assertEqual(got, want, " ".join(group[:2]))
        self.assertEqual(len(answers), len(groups))
        # The fixtures do exercise both answers of the questions the notifier acts on.
        self.assertEqual([a[0] for a in answers[:4]], [1, 0, 1, 0])
        self.assertEqual(answers[7][1], "urgent")
        self.assertTrue(answers[13][1].startswith(f"{os.getpid()}:"))

    def test_one_command_alone_and_an_answer_per_group_in_order(self):
        status, answers = batched(("dispatch", "has-result", str(self.ws / "results"), "task-done.txt"))
        self.assertEqual((status, answers), (0, [(0, "")]))
        status, answers = batched(("dispatch", "has-result", str(self.ws / "results"), "task-open.txt"),
                                  ("dispatch", "has-result", str(self.ws / "results"), "task-done.txt"),
                                  ("dispatch", "has-result", str(self.ws / "results"), "task-open.txt"))
        self.assertEqual([a[0] for a in answers], [1, 0, 1])

    def test_nothing_that_writes_or_is_unknown_is_run(self):
        marker = self.ws / "state" / "codex-notifier-inflight" / "task-open.txt"
        refused = [
            ("dispatch", "inflight-mark", str(marker.parent), "task-open.txt", "1:x"),
            ("dispatch", "inflight-clear", str(marker.parent), "task-open.txt"),
            ("pickup", "record", str(self.ws), "enqueued", "task-open.txt"),
            ("pickup", "mark", str(self.ws), "task-open.txt", "1:x"),
            ("pickup", "send", "sock", "%1", "1:x", "Enter"),
            ("shell", "rm", "-rf", str(self.ws)),
            ("dispatch",),
            (),
        ]
        status, answers = batched(*refused)
        self.assertEqual(status, 0)
        self.assertEqual(answers, [(2, "")] * len(refused))
        self.assertFalse(marker.exists())
        self.assertFalse((self.ws / "state" / "codex-pickup.json").exists())

    def test_the_same_answers_come_from_inside_a_running_interpreter(self):
        groups = self.groups()
        out = io.StringIO()
        argv = [word for group in groups for word in ("--next", *group)][1:]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(batch.main(argv), 0)
        printed = ["{}|{}".format(*answer) for answer in batched(*groups)[1]]
        self.assertEqual(out.getvalue().splitlines(), printed)
        self.assertEqual(batch.run_group(["shell", "rm"]), (2, ""))
        self.assertIsNone(batch._entry("shell"))

    def test_an_answer_of_two_lines_is_refused_and_every_kind_of_exit_is_a_number(self):
        def answers(text="", code=None):
            def run(_args):
                print(text, end="")
                raise SystemExit(code)
            return unittest.mock.patch.object(batch, "_entry", lambda kind: run)
        with contextlib.redirect_stdout(io.StringIO()):
            with answers("one\ntwo\n"):
                self.assertEqual(batch.main(["incarnation", "1"]), 3)
            for code, status in ((None, 0), (4, 4), ("a message", 1)):
                with answers(code=code):
                    self.assertEqual(batch.run_group(["incarnation", "1"]), (status, ""))

    def test_a_command_that_raises_is_status_one_and_the_rest_still_answer(self):

        def boom(_args):
            raise RuntimeError("broken reader")
        real = batch._entry
        batch._entry = lambda kind: boom if kind == "incarnation" else real(kind)
        try:
            self.assertEqual(batch.run_group(["incarnation", "1"]), (1, ""))
            self.assertEqual(batch.run_group(["dispatch", "has-result", str(self.ws / "results"), "task-done.txt"]), (0, ""))
        finally:
            batch._entry = real
        self.assertEqual(batch.split_groups(["a", "b", "--next", "c"]), [["a", "b"], ["c"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
