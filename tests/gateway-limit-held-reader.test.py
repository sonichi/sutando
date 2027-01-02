#!/usr/bin/env python3
"""The bridge asks about the usage limit of the agent its lane serves: the core, or its own worker.

Run: python3 tests/gateway-limit-held-reader.test.py
"""
import ast
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import core_limit_hold as clh  # noqa: E402

LOADER = REPO / "src" / "remote-gateway-bridge.py"


class Reader(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.tree = ast.parse(LOADER.read_text())

    def reader(self, own_dirs):
        fn = next(n for n in self.tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == "_sutando_limit_held_reader")
        ns = {"WS": self.ws, "os": os, "_OWN_DIRS": own_dirs}
        exec(compile(ast.Module([fn], []), str(LOADER), "exec"), ns)
        return ns["_sutando_limit_held_reader"]()

    def worker(self, name="w1", seat="seat-w1"):
        base = self.ws / "state" / "workers" / name
        base.mkdir(parents=True)
        (base / "current.json").write_text(json.dumps({"incarnation_id": "i1"}))
        (base / "incarnations.json").write_text(json.dumps(
            {"incarnations": [{"incarnation_id": "i1", "tmux": {"session_name": seat}}]}))

    def test_it_is_set_before_the_bridge_source_runs(self):
        names = [ast.unparse(n) for n in self.tree.body]
        set_at = names.index("_SUTANDO_LIMIT_HELD_READER = _sutando_limit_held_reader()")
        self.assertLess(set_at, next(i for i, n in enumerate(names) if n.startswith("exec(compile(_IMPL")))

    def test_each_lane_reads_its_own_hold(self):
        ahead = time.time() + 3600
        self.worker()
        clh._write_hold(self.ws, {"status": "held", "until": ahead}, "seat-w1")
        with mock.patch("connections.lane_worker", return_value="w1"):
            self.assertIsNone(self.reader(False)(), "the worker's limit is not the core's")
            self.assertAlmostEqual(self.reader(True)(), time.time(), delta=30)
            clh._write_hold(self.ws, {"status": "held", "until": ahead})
            clh._write_hold(self.ws, {}, "seat-w1")
            self.assertAlmostEqual(self.reader(False)(), time.time(), delta=30)
            self.assertIsNone(self.reader(True)(), "nor the core's the worker's")
        with mock.patch("connections.lane_worker", return_value=None):
            self.assertIsNone(self.reader(True)())


if __name__ == "__main__":
    unittest.main()
