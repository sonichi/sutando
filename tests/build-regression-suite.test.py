#!/usr/bin/env python3
"""Failure-to-replay tests using actual benchmark run artifacts and the CLI."""
import copy
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import sutando_bench as bench  # noqa: E402

SCRIPT = REPO / "scripts" / "build-regression-suite.py"
SPEC = importlib.util.spec_from_file_location("build_regression_suite", SCRIPT)
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


def source_suite():
    return {
        "schema": 1, "name": "improvement-cycle", "description": "Fictional local cases",
        "cases": [
            {"id": "stable", "prompt": "Reply STABLE", "expect": {"equals": "STABLE"}},
            {"id": "retry", "prompt": "Reply a true JSON boolean", "expect": {"json_equals": True},
             "category": "structured", "description": "Retain the original oracle"},
            {"id": "late", "prompt": "Reply READY", "expect": {"equals": "READY", "max_chars": 5}},
        ],
    }


def recorded_run(suite=None, all_pass=False):
    suite = suite or source_suite()
    responses = ["STABLE", "true" if all_pass else "false", "READY" if all_pass else None,
                 "STABLE", "true", "READY"]
    with mock.patch.object(bench, "_submit"), mock.patch.object(
            bench, "_wait_for_result", side_effect=[(value, None, 1.0) for value in responses]):
        return bench.run_suite(Path("fixture-workspace"), suite, 2, 1.0, 0.01, "fixture")


class RegressionSuiteTests(unittest.TestCase):
    def test_passing_retry_does_not_erase_an_earlier_failure(self):
        selected = builder.build_regression_suite(source_suite(), recorded_run())
        self.assertIsNotNone(selected)
        self.assertEqual([case["id"] for case in selected["cases"]], ["retry", "late"])

    def test_any_failure_retains_one_case_in_source_order_and_original_oracle(self):
        suite = source_suite()
        run = recorded_run(suite)
        run["cases"].reverse()
        before = copy.deepcopy((suite, run))
        selected = builder.build_regression_suite(suite, run)
        self.assertEqual(selected["cases"], suite["cases"][1:])
        self.assertEqual(selected["name"], suite["name"])
        self.assertEqual(selected["description"], suite["description"])
        self.assertEqual(selected["regression_source"], {
            "run_id": run["run_id"], "selection": "failed-at-least-once",
            "case_fingerprints": {case["id"]: run["suite"]["case_fingerprints"][case["id"]]
                                  for case in selected["cases"]},
        })
        self.assertEqual((suite, run), before)
        selected["cases"][0]["expect"]["json_equals"] = "mutated"
        self.assertIs(suite["cases"][1]["expect"]["json_equals"], True)

    def test_selected_suite_can_drive_the_next_evaluation_and_comparison(self):
        suite = source_suite()
        run = recorded_run(suite)
        selected = builder.build_regression_suite(suite, run)
        with tempfile.TemporaryDirectory() as directory:
            ws = Path(directory)
            (ws / "tasks").mkdir()
            (ws / "results").mkdir()
            with mock.patch.object(bench, "_wait_for_result", side_effect=[
                    ("true", None, 1.0), ("READY", None, 1.0)]):
                improved = bench.run_suite(ws, selected, 1, 1.0, 0.01, "candidate")
            self.assertEqual(len(list((ws / "tasks").glob("task-bench-*.txt"))), 2)
        comparison, _ = bench.compare_runs(run, improved)
        self.assertEqual(improved["summary"]["passed"], 2)
        self.assertEqual(comparison["cases"]["transitions"]["fail_to_pass"], 2)
        self.assertTrue(comparison["suite_compatibility"]["shared_case_definitions_verified"])
        self.assertIn("case_set_changed", comparison["suite_compatibility"]["warnings"])
        with mock.patch.object(bench, "_submit"), mock.patch.object(
                bench, "_wait_for_result", side_effect=[("true", None, 1.0), (None, None, 1.0)]):
            next_run = bench.run_suite(Path("fixture-workspace"), selected, 1, 1.0, 0.01, "next")
        refined = builder.build_regression_suite(selected, next_run)
        self.assertEqual([case["id"] for case in refined["cases"]], ["late"])

    def test_all_pass_returns_no_suite_without_executing_tasks(self):
        with mock.patch.object(bench, "_submit", side_effect=AssertionError("must not execute")):
            self.assertIsNone(builder.build_regression_suite(source_suite(), recorded_run(all_pass=True)))

    def test_changed_or_unverifiable_case_definitions_are_rejected(self):
        suite, run = source_suite(), recorded_run()
        invalid = []
        changed = copy.deepcopy(suite)
        changed["cases"][1]["prompt"] += " now"
        invalid.append((changed, run))
        changed = copy.deepcopy(suite)
        changed["cases"][1]["expect"]["json_equals"] = False
        invalid.append((changed, run))
        changed = copy.deepcopy(suite)
        changed["cases"].pop()
        invalid.append((changed, run))
        changed = copy.deepcopy(run)
        del changed["suite"]["case_fingerprints"]
        invalid.append((suite, changed))
        for fingerprints in ([], {}, {"stable": "sha256:" + "g" * 64}):
            changed = copy.deepcopy(run)
            changed["suite"]["case_fingerprints"] = fingerprints
            invalid.append((suite, changed))
        changed = copy.deepcopy(run)
        changed["suite"]["name"] = "other"
        invalid.append((suite, changed))
        for original, saved in invalid:
            with self.subTest(suite=original, run=saved), self.assertRaises(ValueError):
                builder.build_regression_suite(original, saved)

    def test_incomplete_duplicate_and_unsupported_runs_are_rejected(self):
        suite, run = source_suite(), recorded_run()
        invalid = []
        changed = copy.deepcopy(run)
        changed["cases"].pop()
        changed["summary"] = bench.summarize(changed["cases"])
        invalid.append(changed)
        changed = copy.deepcopy(run)
        changed["cases"].append(copy.deepcopy(changed["cases"][0]))
        changed["summary"] = bench.summarize(changed["cases"])
        invalid.append(changed)
        changed = copy.deepcopy(run)
        changed["cases"][0]["repetition"] = 3
        invalid.append(changed)
        changed = copy.deepcopy(run)
        changed["cases"][0]["status"] = "unknown"
        invalid.append(changed)
        changed = copy.deepcopy(run)
        changed["cases"][2]["passed"] = True
        invalid.append(changed)
        changed = copy.deepcopy(run)
        changed["cases"][2]["response"] = "unexpected"
        invalid.append(changed)
        changed = copy.deepcopy(run)
        del changed["cases"][0]["response"]
        invalid.append(changed)
        for configuration in ({}, None, {"repeat": 0}, {"repeat": True}, {"repeat": 10 ** 30}):
            changed = copy.deepcopy(run)
            changed["configuration"] = configuration
            invalid.append(changed)
        for schema in (None, True, 2):
            changed = copy.deepcopy(run)
            changed["schema"] = schema
            invalid.append(changed)
        changed = copy.deepcopy(run)
        changed["run_id"] = ""
        invalid.append(changed)
        for field in ("attempts", "passed", "failed", "pass_rate", "no_response"):
            changed = copy.deepcopy(run)
            changed["summary"][field] = 0
            invalid.append(changed)
        changed = copy.deepcopy(run)
        changed["summary"]["failed"] = True
        invalid.append(changed)
        for saved in invalid:
            with self.subTest(run=saved), self.assertRaises(ValueError):
                builder.build_regression_suite(suite, saved)

    def test_optional_failed_summary_and_omitted_empty_expect_are_compatible(self):
        suite = {"schema": 1, "name": "defaults", "cases": [{"id": "one", "prompt": "Reply"}]}
        with mock.patch.object(bench, "_submit"), mock.patch.object(
                bench, "_wait_for_result", return_value=("", None, 1.0)):
            run = bench.run_suite(Path("fixture-workspace"), suite, 1, 1.0, 0.01, "fixture")
        del run["summary"]["failed"]
        suite["cases"][0]["expect"] = {}
        self.assertEqual(builder.build_regression_suite(suite, run)["cases"], suite["cases"])

    def test_output_rejects_non_json_case_metadata(self):
        suite = source_suite()
        suite["cases"][1]["metadata"] = float("nan")
        with self.assertRaises(ValueError):
            builder.build_regression_suite(suite, recorded_run(suite))

    def test_writer_refuses_an_existing_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "suite.json"
            path.write_text("keep existing data")
            with self.assertRaises(FileExistsError):
                builder.write_new_suite(source_suite(), path)
            self.assertEqual(path.read_text(), "keep existing data")
            self.assertEqual(list(path.parent.glob(".regression-*")), [])


class RegressionCliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.suite = self.root / "suite.json"
        self.run = self.root / "run.json"
        self.output = self.root / "new" / "suite.json"
        self.suite.write_text(json.dumps(source_suite()))
        self.run.write_text(json.dumps(recorded_run()))

    def invoke(self):
        return subprocess.run([sys.executable, str(SCRIPT), "--suite", str(self.suite),
                               "--run", str(self.run), "--out", str(self.output)],
                              capture_output=True, text=True, timeout=10)

    def test_cli_exports_a_loadable_suite_without_modifying_inputs(self):
        original = (self.suite.read_bytes(), self.run.read_bytes())
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        selected = bench.load_suite(self.output)
        self.assertEqual([case["id"] for case in selected["cases"]], ["retry", "late"])
        self.assertIn("2 failed-at-least-once", result.stdout)
        self.assertEqual((self.suite.read_bytes(), self.run.read_bytes()), original)
        self.assertEqual(list(self.output.parent.glob(".regression-*")), [])
        if os.name == "posix":
            self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)

    def test_cli_refuses_existing_output_and_never_changes_inputs(self):
        self.output.parent.mkdir()
        self.output.write_text("preserve existing artifact")
        before = (self.suite.read_bytes(), self.run.read_bytes(), self.output.read_bytes())
        result = self.invoke()
        self.assertEqual(result.returncode, 2)
        self.assertEqual((self.suite.read_bytes(), self.run.read_bytes(), self.output.read_bytes()), before)
        self.assertEqual(list(self.output.parent.glob(".regression-*")), [])

    def test_cli_invalid_input_preserves_existing_artifacts(self):
        self.output.parent.mkdir()
        self.output.write_text("preserve")
        invalid = ("[]", "{", self.run.read_text().replace('"schema": 1', '"schema": 1, "schema": 1', 1))
        for raw in invalid:
            with self.subTest(raw=raw):
                self.run.write_text(raw)
                result = self.invoke()
                self.assertEqual(result.returncode, 2)
                self.assertIn("build-regression-suite:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.output.read_text(), "preserve")

    def test_cli_all_pass_does_not_write_or_overwrite(self):
        self.run.write_text(json.dumps(recorded_run(all_pass=True)))
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No failed cases", result.stdout)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.output.parent.exists())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(builder.main(["--suite", str(self.suite), "--run", str(self.run),
                                           "--out", str(self.output)]), 0)
        self.output.parent.mkdir()
        self.output.write_text("keep")
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.output.read_text(), "keep")

    def test_cli_never_publishes_over_either_input(self):
        before = (self.suite.read_bytes(), self.run.read_bytes())
        for path in (self.suite, self.run):
            with self.subTest(path=path):
                self.output = path
                result = self.invoke()
                self.assertEqual(result.returncode, 2)
                self.assertEqual((self.suite.read_bytes(), self.run.read_bytes()), before)

    def test_cli_accepts_a_run_directory(self):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = builder.main(["--suite", str(self.suite), "--run", str(self.root),
                                 "--out", str(self.output)])
        self.assertEqual(code, 0)
        self.assertEqual(len(bench.load_suite(self.output)["cases"]), 2)

    def test_publication_failure_leaves_no_partial_output(self):
        with mock.patch.object(builder.os, "link", side_effect=OSError("fixture publication failure")):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = builder.main(["--suite", str(self.suite), "--run", str(self.run),
                                     "--out", str(self.output)])
        self.assertEqual(code, 2)
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.output.parent.glob(".regression-*")), [])


if __name__ == "__main__":
    unittest.main()
