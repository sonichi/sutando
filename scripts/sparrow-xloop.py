#!/usr/bin/env python3
"""Compare a fixed set of native, offline Sparrow cases on two checkouts."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


# Explicit selectors keep a removed case from quietly disappearing on either side.
CASES = (
    ("Owner at intake", "packages/ag2-sparrow/tests/test_latency_intake_owner.py", (
        "TestIntakeOwner.test_held_long_poll_and_once_use_current_lease_only",
        "TestIntakeOwner.test_rotation_back_to_original_still_requires_registry")),
    ("Late ACK and new lease", "packages/ag2-sparrow/tests/test_latency_terminal_ack.py", (
        "TerminalAck.test_result_won_only_its_ack_is_obsolete",
        "TerminalAck.test_new_lease_wins_during_post")),
    ("Poll recovery and retry", "tests/gateway-longpoll-timeout.test.py", (
        "GatewayStatusEvidenceTest.test_empty_and_task_responses_restore_serving_and_ack_after_timeout",
        "SlowAckTest.test_a_retry_the_budget_cannot_cover_is_left_to_the_pending_ack_retry")),
    ("Seat dispatch", "tests/codex-app-server-seat.test.py", (
        "Turns.test_one_turn_per_task_in_dispatch_order",
        "Turns.test_a_task_that_already_has_a_result_gets_no_turn")),
    ("Runtime profile", "tests/gateway-runtime-profile.test.py", (
        "Carriage.test_a_standalone_sparrow_has_no_reader",
        "Carriage.test_a_broken_or_oversized_profile_never_costs_the_beat")),
    ("Result publication", "tests/result-publish.test.py", (
        "PublisherContract.test_publishes_the_exact_body_and_nothing_else",
        "PublisherContract.test_failed_publish_leaves_neither_target_nor_staging")),
    ("Result readiness", "tests/task-dispatch-contract.test.py", (
        "HasReadyResultTest.test_zero_byte_live_result_is_not_ready",
        "MixedStateTest.test_ready_archive_behind_empty_live_is_a_delivery")),
    ("Duplicate writes and recovery", "tests/gateway-orphan-result-reconciler.test.py", (
        "DoubleWrite.test_real_double_write_pair_moves_aside_never_delivers",
        "GenuinelyUndelivered.test_network_error_leaves_for_next_sweep")),
)


def measure(root, relative, cases):
    """Return only a fixed verdict. Child output never goes into the job summary."""
    suite = root / relative
    if not suite.is_file() or not suite.resolve().is_relative_to(root):
        return "missing"
    if relative.startswith("packages/"):
        cwd = suite.parent
        args = ["-m", "unittest", "-v", *(f"{suite.stem}.{case}" for case in cases)]
    else:
        cwd = root
        args = [relative, "-v", *cases]
    with tempfile.TemporaryDirectory() as home:
        env = dict(HOME=home, TMPDIR=home, PATH=os.defpath, PYTHONNOUSERSITE="1",
                   SUTANDO_TELEMETRY="0", DO_NOT_TRACK="1")
        try:
            run = subprocess.run([sys.executable, "-B", *args], cwd=cwd, env=env, timeout=45,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.PIPE, text=True, errors="replace")
        except (OSError, subprocess.TimeoutExpired):
            return "unavailable"
    if run.returncode:
        return "failed"
    # unittest can exit zero with no tests or skipped tests. Require each named case and a clean footer.
    report = run.stderr
    footer = rf"\nRan {len(cases)} tests in \d+\.\d+s\n\nOK\s*\Z"
    if not re.search(footer, report):
        return "invalid"
    for case in cases:
        method = case.rsplit(".", 1)[1]
        if len(re.findall(rf"^{re.escape(method)} \([\w.]+\.{re.escape(case)}\)", report, re.M)) != 1:
            return "invalid"
    return "pass"


def compare(base, candidate):
    print("### Sparrow XLoop\n")
    if base == candidate:
        print("Two independent checkouts are required.")
        return 1
    print("| Offline check | Cases | PR base | Proposed merge |")
    print("| --- | ---: | --- | --- |")
    failed = False
    for label, suite, cases in CASES:
        before, after = (measure(root, suite, cases) for root in (base, candidate))
        print(f"| {label} | {len(cases)} | {before} | {after} |")
        failed |= (before, after) != ("pass", "pass")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(compare(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()))
