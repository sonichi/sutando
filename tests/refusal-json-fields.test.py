#!/usr/bin/env python3
"""What a refusal says as JSON: other layers' words in it are cleaned of what was typed, and a new field cannot be added
without saying which kind it is.

Run: python3 tests/refusal-json-fields.test.py
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import ast
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
sys.path[:0] = [str(SRC), str(SRC / "runtime-cli"), str(SRC / "runtime-api")]
import quiet_args  # noqa: E402

WORD, PUT = "dummy-token-7f3a", quiet_args.UNSAID
READER, RUNTIME = SRC / "pending_questions_reader.py", SRC / "runtime-cli" / "sutando-runtime.py"
ASK_STORE = REPO / "skills" / "pending-questions" / "scripts" / "pending_questions_room_db.py"
API = SRC / "runtime-api"

# Fields that hold a code word, a number, a path of ours or a record that was found: never cleaned, never typed words.
CODES = {
    "status": {"row", "card", "cards", "unreadable_cards", "verdict", "exit"},
    "verify": {"ok", "receipt"},
    "runtime": {"ok", "state", "stage", "pid", "endpoint", "opened", "argv", "resolved", "store_corrupt", "conflict", "candidates", "stand_id",
                "link", "verified_unlinked"},
}


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_") + "_fields", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(module, *words):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = module.main(list(words))
    return code, out.getvalue(), err.getvalue()


def function(path, name):
    return next(n for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.FunctionDef) and n.name == name)


def fields_made(node):
    """The keys of the answer a function builds: of the dicts it returns or starts `out` with, and of `out[...] = `."""
    made = set()
    for n in ast.walk(node):
        value = n.value if isinstance(n, (ast.Return, ast.Assign)) else None
        targets = getattr(n, "targets", [])
        if isinstance(value, ast.Dict) and (isinstance(n, ast.Return) or any(isinstance(t, ast.Name) and t.id == "out" for t in targets)):
            made |= {k.value for k in value.keys if isinstance(k, ast.Constant)}
        for target in targets:
            for t in target.elts if isinstance(target, ast.Tuple) else [target]:
                if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == "out" and isinstance(t.slice, ast.Constant):
                    made.add(t.slice.value)
    return made


def fields_cleaned(path):
    """What each `unsaid_fields(...)` call of a command names, in the order of the file."""
    return [set(ast.literal_eval(n.args[1])) for n in ast.walk(ast.parse(path.read_text()))
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "unsaid_fields"]


class Cleaned(unittest.TestCase):
    """Without the cleaning of the field in question each of these fails."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": tmp.name, "SUTANDO_WORKSPACE": tmp.name, "SUTANDO_TEST_MODE": "1"})
        env.start()
        self.addCleanup(env.stop)

    def test_the_error_and_reasons_of_status(self):
        reader = load(READER)
        for field in ("error", "why", "row_error"):
            found = {"query": WORD, "ask_id": WORD, "row": None, "card": None, "cards": 0, "unreadable_cards": [], "verdict": "refused",
                     field: f"adapter failed (KeyError: '{WORD}')"}
            with self.subTest(field=field), mock.patch.object(reader, "row_state", lambda *a, found=found: dict(found)):
                code, out, _ = run(reader, "status", WORD, "--json")
                self.assertEqual(json.loads(out), {**found, "query": PUT, "ask_id": PUT, field: f"adapter failed (KeyError: '{PUT}')", "exit": code})
                self.assertNotIn(WORD, run(reader, "status", WORD)[1])

    def test_the_refusals_of_verify(self):
        reader = load(READER)
        got = {"ok": False, "room": WORD, "receipt": None, "refusals": [f"no question {WORD} in the room", "refused"]}
        with mock.patch.object(reader, "room_question_receipt", lambda *a: dict(got)):
            code, out, _ = run(reader, "verify", "--question-id", WORD, "--json")
            self.assertEqual((code, json.loads(out)), (1, {**got, "room": PUT, "refusals": [f"no question {PUT} in the room", "refused"]}))
            self.assertIn(f"NOT verified: no question {PUT} in the room; refused", run(reader, "verify", "--question-id", WORD)[1])

    def test_what_the_runtime_raises(self):
        runtime = load(RUNTIME)
        for error in (RuntimeError(f"-32602: unknown task: '{WORD}'"), OSError(2, "No such file or directory", WORD), ValueError(WORD)):
            with self.subTest(error=repr(error)), mock.patch.object(runtime, "_rpc", mock.Mock(side_effect=error)):
                code, out, err = run(runtime, "task", "status", WORD)
                self.assertEqual((code, out, json.loads(err)), (1, "", {"error": str(error).replace(WORD, PUT)}))

    def test_an_identity_nobody_has(self):
        runtime = load(RUNTIME)
        for extra in ({}, {"store_corrupt": True}, {"conflict": True, "candidates": [{"stand_id": "s1"}]}):
            answer = {"resolved": False, "provider": WORD, "subject": f"{WORD}:7", **extra}
            with self.subTest(extra=extra), mock.patch.object(runtime, "_rpc", lambda *a, answer=answer, **k: dict(answer)):
                _, out, _ = run(runtime, "sutando", "stand", "resolve", WORD, f"{WORD}:7", "--json")
                self.assertEqual(json.loads(out), {"resolved": False, "provider": PUT, "subject": PUT, **extra})
                self.assertNotIn(WORD, "".join(run(runtime, "sutando", "stand", "resolve", WORD, f"{WORD}:7")[1:]))


class Known(unittest.TestCase):
    """A field is either cleaned or named above as a code field. A new one has to be put in one of the two."""
    def check(self, made, cleaned, codes):
        self.assertTrue(made, "nothing was found: the function was renamed or builds its answer another way")
        self.assertEqual(made - cleaned - codes, set(), "clean it in the command, or name it in CODES if it can hold no typed word")
        self.assertEqual(cleaned & codes, set())

    def test_the_pending_questions_reader(self):
        status, verify = sorted(fields_cleaned(READER), key=lambda f: "error" not in f)
        self.check(fields_made(function(ASK_STORE, "row_state")) | fields_made(function(READER, "row_state")), status, CODES["status"])
        self.check(fields_made(function(ASK_STORE, "room_question_receipt")) | fields_made(function(READER, "room_question_receipt")), verify, CODES["verify"])

    def test_the_runtime_command(self):
        cleaned, = fields_cleaned(RUNTIME)
        made = set()
        for path, names in ((API / "instance_registry.py", ("start_instance", "attach", "attach_command")), (API / "identity_view.py", ("resolve",)),
                            (SRC / "runtime-cli" / "terminal_open.py", ("open_instance",))):
            for name in names:
                found = fields_made(function(path, name))
                self.assertTrue(found, name)
                made |= found
        self.check(made, cleaned, CODES["runtime"])

    def test_a_new_field_is_noticed(self):
        made = fields_made(ast.parse('def f():\n    out = {"ok": False}\n    out["hint2"], out["x"] = "a", 1\n    return {"error": "b"}\n'))
        self.assertEqual(made, {"ok", "hint2", "x", "error"})
        with self.assertRaises(AssertionError):
            self.check(made, {"error"}, {"ok", "x"})


if __name__ == "__main__":
    unittest.main()
