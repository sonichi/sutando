"""claude-local's launcher fails, visibly, on a work root that needs attention.

2026-11-30: two agents refused their work root (a phone sign-in's lock in state/), exited with the
"another session holds this root" code, which launchd's entry turns into 0, and were never started
again. The case lives with the adapter's launcher tests; this runs it from the repo suite so the
changed launcher lines are measured.

Run:
    python3 tests/claude-local-root-refusal-exit.test.py
"""
import importlib.util
import sys
import unittest
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "packages" / "ag2-sparrow"
sys.path.insert(0, str(PKG))
spec = importlib.util.spec_from_file_location("claude_code_adapter_tests", PKG / "tests" / "test_claude_code_adapter.py")
adapter_tests = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = adapter_tests
spec.loader.exec_module(adapter_tests)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([adapter_tests.StartupDialogAndRefusals(name) for name in (
        "test_a_layout_refusal_is_a_failure_the_manager_sees_and_an_unreadable_root_is_retried",
    )])


if __name__ == "__main__":
    unittest.main()
