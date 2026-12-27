"""claude-local's stop and model switch, and its /exit into a pane a viewer left in copy mode.

2026-11-26, review of ag2-space/ag2space-cinny-desktop#1317: the app's terminal tab now takes typing,
and a scroll there leaves the agent's tmux pane in copy mode, where /exit was swallowed and the stop
came back uncertain. The real-tmux case lives with the adapter's launcher tests; this runs it from the
repo suite so the changed launcher lines are measured.

Run:
    python3 tests/claude-local-exit-copy-mode.test.py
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
    # The launcher's own branches (every way a stop can go among them), then what needs a real tmux.
    return unittest.TestSuite([*map(loader.loadTestsFromTestCase, (adapter_tests.LauncherUnit, adapter_tests.LauncherBranches))]
                              + [adapter_tests.LauncherTmux(name) for name in (
        "test_exit_reaches_a_pane_a_viewer_left_in_copy_mode",
        # The plain stop: /exit, sent with copy-mode -q in front, still reaches the pane.
        "test_stop_sends_exit_then_kills_the_session_through_the_fence_and_frees_the_root",
        # With a person typing there, /exit is left out and the session still ends.
        "test_a_stop_while_a_person_types_ends_the_session_and_never_sends_their_draft",
        "test_a_claude_that_exits_on_exit_is_stopped_for_the_manager_uninstall_and_the_card",
        "test_a_recorded_tmux_behind_a_link_under_spaces_creates_stops_and_recreates_off_path",
        "test_a_root_with_hostile_bytes_runs_and_never_reaches_the_start_command",
        "test_a_same_name_replacement_with_the_same_start_command_survives_both_fenced_actions",
        "test_a_switch_inside_a_running_conversation_needs_confirm_and_is_cancelled_without_it",
    )] + [adapter_tests.TmuxClientUtf8("test_pane_keys_send_and_fenced_action_reach_tmux_with_u")])


if __name__ == "__main__":
    unittest.main()
