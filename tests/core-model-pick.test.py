#!/usr/bin/env python3
"""The core starts on its own pick, and a worker with none starts on the core's (src/core_model_pick.py).

- The pick is kept exactly as switched to (`sonnet[1m]`, a full id, `default`); a name that is no model
  is refused, and a damaged file reads as no pick.
- `seed` keeps the folder's current default (or `default`) only when the core has no pick yet.
- The core's launch model is its pick, over what the Claude folder resolves (core_limit_hold.launch_model).
- A worker launched with no pick of its own starts on the core's pick with --model, and keeps it as its own;
  with neither, no --model (launch-worker-session.sh, its launch step run here on a scratch workspace).

Run: python3 tests/core-model-pick.test.py
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import core_limit_hold  # noqa: E402
import core_model_pick as cmp  # noqa: E402

LAUNCHER = REPO / "skills" / "worker-pool" / "scripts" / "launch-worker-session.sh"


class Pick(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)

    def test_kept_exactly_and_refused_when_no_model(self):
        self.assertEqual(cmp.get(self.ws), "")
        for model in ("sonnet[1m]", "claude-opus-5-1[1m]", "default", "opus"):
            self.assertEqual((cmp.set(self.ws, model), cmp.get(self.ws)), (model, model))
        for bad in ("--model", "a b", "gpt-5", ""):
            with self.assertRaises(ValueError):
                cmp.set(self.ws, bad)
        self.assertEqual(cmp.get(self.ws), "opus")
        cmp.path(self.ws).write_text("--dangerously-skip-permissions\n")
        self.assertEqual(cmp.get(self.ws), "")

    def test_seed_keeps_the_folders_default_only_when_none_is_kept(self):
        settings = self.ws / "settings.json"
        settings.write_text(json.dumps({"model": "opus[1m]"}))
        self.assertEqual(cmp.seed(self.ws, settings), "opus[1m]")
        settings.write_text(json.dumps({"model": "haiku"}))
        self.assertEqual(cmp.seed(self.ws, settings), "opus[1m]", "a kept pick is never replaced")
        cmp.path(self.ws).unlink()
        settings.write_text("{}")
        self.assertEqual(cmp.seed(self.ws, settings), "default")
        cmp.path(self.ws).unlink()
        self.assertEqual(cmp.seed(self.ws, self.ws / "missing.json"), "default")

    def test_the_command_line(self):
        def run(*argv):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = cmp.main(["core_model_pick.py", *argv])
            return rc, out.getvalue().strip()
        self.assertEqual(run("set", str(self.ws), "sonnet[1m]"), (0, "sonnet[1m]"))
        self.assertEqual(run("get", str(self.ws)), (0, "sonnet[1m]"))
        self.assertEqual(run("seed", str(self.ws), "--settings", str(self.ws / "x.json")), (0, "sonnet[1m]"))
        self.assertEqual(run("set", str(self.ws), "no model")[0], 1)
        self.assertEqual(run("nope")[0], 2)

    def test_the_cores_launch_model_is_its_pick(self):
        cfg = self.ws / "cfg"
        cfg.mkdir()
        (cfg / "settings.json").write_text(json.dumps({"model": "haiku"}))
        self.assertEqual(core_limit_hold.launch_model(self.ws, str(cfg)), "haiku", "nothing kept: the folder's")
        cmp.set(self.ws, "fable[1m]")
        self.assertEqual(core_limit_hold.launch_model(self.ws, str(cfg)), "fable[1m]")


def launch_step() -> str:
    """The launcher's model step, as written: from its comment to the `fi` that closes it."""
    lines = LAUNCHER.read_text().splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("# The owner's model pick for this worker"))
    end = next(i for i in range(start, len(lines)) if lines[i] == "fi")
    return "\n".join(lines[start:end + 1])


class WorkerLaunch(unittest.TestCase):
    WID = "0123456789abcdef0123456789abcdef"

    def run_step(self, ws: Path) -> list:
        script = (f'REPO={json.dumps(str(REPO))}; WORKER_PY={json.dumps(sys.executable)}; '
                  f'SUTANDO_WORKSPACE_DIR={json.dumps(str(ws))}; SUTANDO_WORKER_ID={self.WID}; SESSION_ARGS=()\n'
                  + launch_step() + '\nprintf "%s\\n" ${SESSION_ARGS[@]+"${SESSION_ARGS[@]}"}\n')
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return [ln for ln in out.stdout.splitlines() if ln]

    def test_a_worker_with_no_pick_starts_on_the_cores_and_keeps_it(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            self.assertEqual(self.run_step(ws), [], "neither kept: no --model, as before")
            cmp.set(ws, "sonnet[1m]")
            self.assertEqual(self.run_step(ws), ["--model", "sonnet[1m]"])
            pick = ws / "state" / "workers" / self.WID / "model"
            self.assertEqual(pick.read_text().strip(), "sonnet[1m]")
            cmp.set(ws, "opus")
            self.assertEqual(self.run_step(ws), ["--model", "sonnet[1m]"], "its own pick now stands")


if __name__ == "__main__":
    unittest.main()
