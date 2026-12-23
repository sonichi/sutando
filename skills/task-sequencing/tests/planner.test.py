#!/usr/bin/env python3
"""Behavioral dependency planning and real CLI controls with fictional local inputs."""
from __future__ import annotations

import contextlib
import copy
import io
import itertools
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"  # lint-workspace-resolution: allow-repo-root
sys.path.insert(0, str(SCRIPTS))
import planner  # noqa: E402
import sequence  # noqa: E402


def plan(*tasks):
    return {"version": 1, "tasks": [dict(t) if isinstance(t, dict) else {"id": t} for t in tasks]}


class TargetTests(unittest.TestCase):
    def test_overlapping_targets_keep_only_their_prerequisite_union_in_plan_order(self):
        p = plan({"id": "review", "depends_on": ["draft"]}, "expenses", "research",
                 {"id": "draft", "depends_on": ["research"]}, "package",
                 {"id": "release", "depends_on": ["draft", "package"]},
                 {"id": "archive", "depends_on": ["release"]})
        states = {"research": "completed", "package": "cancelled", "expenses": "running"}
        targets = ["release", "review", "research"]
        before = copy.deepcopy((p, states, targets))
        expected = {
            "version": 1,
            "ready": ["draft"],
            "running": [],
            "completed": ["research"],
            "failed": [],
            "cancelled": ["package"],
            "blocked": [
                {"id": "review", "waiting_for": ["draft"], "blocked_by": []},
                {"id": "release", "waiting_for": ["draft", "package"], "blocked_by": ["package"]},
            ],
            "order": ["research", "package", "draft", "review", "release"],
            "waves": [["research", "package"], ["draft"], ["review", "release"]],
        }
        self.assertEqual(planner.plan_sequence(p, states, targets=targets), expected)
        self.assertEqual(planner.plan_sequence(p, states, targets=tuple(reversed(targets))), expected)
        self.assertEqual((p, states, targets), before)

    def test_deep_selection_preserves_transitive_failure_and_omits_later_waves(self):
        tasks = [{"id": f"t{i}", "depends_on": [f"t{i-1}"] if i else []}
                 for i in range(planner.MAX_TASKS)]
        last_target = f"t{planner.MAX_TASKS - 2}"
        result = planner.plan_sequence(plan(*tasks), {"t0": "failed"}, targets=[last_target])
        self.assertEqual(result["order"], [t["id"] for t in tasks[:-1]])
        self.assertEqual(result["ready"], [])
        self.assertEqual(result["waves"][-1], [last_target])
        self.assertEqual(result["blocked"][-1], {
            "id": last_target, "waiting_for": [f"t{planner.MAX_TASKS - 3}"], "blocked_by": ["t0"],
        })

    def test_supplied_empty_or_non_sequence_targets_are_refused(self):
        for targets in ([], (), "a", {"a": True}):
            with self.subTest(targets=targets), self.assertRaisesRegex(ValueError, "nonempty list or tuple"):
                planner.plan_sequence(plan("a"), targets=targets)


class FrontierTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan("fetch", "lint", {"id": "build", "depends_on": ["fetch"]},
                         {"id": "test", "depends_on": ["build", "lint"]})

    def test_independent_roots_are_ready_and_remaining_work_is_blocked(self):
        result = planner.plan_sequence(self.plan)
        self.assertEqual(result["ready"], ["fetch", "lint"])
        self.assertEqual(result["blocked"], [
            {"id": "build", "waiting_for": ["fetch"], "blocked_by": []},
            {"id": "test", "waiting_for": ["build", "lint"], "blocked_by": []}])
        self.assertEqual(result["order"], ["fetch", "lint", "build", "test"])
        self.assertEqual(result["waves"], [["fetch", "lint"], ["build"], ["test"]])

    def test_replanning_unlocks_only_completed_prerequisites(self):
        result = planner.plan_sequence(self.plan, {"fetch": "completed", "lint": "running"})
        self.assertEqual(result["ready"], ["build"])
        self.assertEqual(result["completed"], ["fetch"])
        self.assertEqual(result["running"], ["lint"])
        self.assertEqual(result["blocked"][0]["waiting_for"], ["build", "lint"])
        self.assertEqual(planner.plan_sequence(self.plan, {
            "fetch": "completed", "lint": "completed", "build": "completed"})["ready"], ["test"])

    def test_waiting_for_omits_completed_prerequisites(self):
        result = planner.plan_sequence(self.plan, {"fetch": "completed", "build": "completed"})
        self.assertEqual(result["blocked"], [
            {"id": "test", "waiting_for": ["lint"], "blocked_by": []},
        ])

    def test_failed_and_cancelled_dependencies_block_transitively(self):
        result = planner.plan_sequence(self.plan, {"fetch": "failed", "lint": "cancelled"})
        self.assertEqual(result["ready"], [])
        self.assertEqual(result["failed"], ["fetch"])
        self.assertEqual(result["cancelled"], ["lint"])
        self.assertEqual(result["blocked"], [
            {"id": "build", "waiting_for": ["fetch"], "blocked_by": ["fetch"]},
            {"id": "test", "waiting_for": ["build", "lint"], "blocked_by": ["fetch", "lint"]}])

    def test_completed_plan_has_no_runnable_or_blocked_work(self):
        result = planner.plan_sequence(self.plan, dict.fromkeys(
            (t["id"] for t in self.plan["tasks"]), "completed"))
        self.assertEqual(result["completed"], ["fetch", "lint", "build", "test"])
        for field in ("ready", "running", "failed", "cancelled", "blocked"):
            self.assertEqual(result[field], [])

    def test_frontier_ties_follow_declaration_order_even_with_forward_references(self):
        p = plan({"id": "child", "depends_on": ["root"]}, "other", "root")
        self.assertEqual(planner.plan_sequence(p)["ready"], ["other", "root"])
        result = planner.plan_sequence(p, {"root": "completed"})
        self.assertEqual(result["ready"], ["child", "other"])
        self.assertEqual(result["waves"], [["other", "root"], ["child"]])

    def test_later_waves_follow_declaration_order(self):
        p = plan("fetch", "lint", {"id": "report", "depends_on": ["lint"]},
                 {"id": "build", "depends_on": ["fetch"]})
        result = planner.plan_sequence(p)
        self.assertEqual(result["waves"], [["fetch", "lint"], ["report", "build"]])

    def test_diamond_has_no_duplicate_readiness_or_terminal_blockers(self):
        p = plan("a", {"id": "b", "depends_on": ["a"]},
                 {"id": "c", "depends_on": ["a"]}, {"id": "d", "depends_on": ["b", "c"]})
        result = planner.plan_sequence(p, {"a": "failed"})
        self.assertEqual(result["blocked"][-1]["blocked_by"], ["a"])
        result = planner.plan_sequence(p, {"a": "completed", "b": "completed", "c": "completed"})
        self.assertEqual(result["ready"], ["d"])

    def test_no_input_mutation_and_repeated_results_are_identical(self):
        states = {"fetch": "completed", "lint": "pending"}
        original = copy.deepcopy((self.plan, states))
        first = planner.plan_sequence(self.plan, states)
        self.assertEqual(first, planner.plan_sequence(self.plan, states))
        self.assertEqual((self.plan, states), original)
        first["waves"][0].append("made-up")
        self.assertEqual((self.plan, states), original)

    def test_maximum_length_chain_uses_no_recursive_graph_walk(self):
        tasks = [{"id": f"t{i}", "depends_on": [f"t{i-1}"] if i else []}
                 for i in range(planner.MAX_TASKS)]
        result = planner.plan_sequence({"version": 1, "tasks": tasks})
        self.assertEqual(len(result["order"]), planner.MAX_TASKS)
        self.assertEqual(result["ready"], ["t0"])
        self.assertEqual(result["order"][-1], f"t{planner.MAX_TASKS-1}")

    def test_all_forward_four_task_dags_and_outcomes_match_a_reachability_oracle(self):
        ids = ["a", "b", "c", "d"]
        possible = list(itertools.combinations(ids, 2))
        checked = 0
        for mask in range(1 << len(possible)):
            deps = {task_id: [] for task_id in ids}
            for index, (parent, child) in enumerate(possible):
                if mask & (1 << index):
                    deps[child].append(parent)
            p = plan(*({"id": task_id, "depends_on": deps[task_id]} for task_id in reversed(ids)))
            for values in itertools.product(("pending", "completed", "failed"), repeat=len(ids)):
                states = dict(zip(ids, values))
                valid = all(states[t] != "completed" or all(states[d] == "completed" for d in deps[t])
                            for t in ids)
                if not valid:
                    with self.assertRaises(ValueError):
                        planner.plan_sequence(p, states)
                else:
                    result = planner.plan_sequence(p, states)
                    self.assertEqual(set(result["ready"]), {
                        t for t in ids if states[t] == "pending"
                        and all(states[d] == "completed" for d in deps[t])})
                    for blocked in result["blocked"]:
                        ancestors, stack = set(), list(deps[blocked["id"]])
                        while stack:
                            ancestor = stack.pop()
                            if ancestor not in ancestors:
                                ancestors.add(ancestor)
                                stack.extend(deps[ancestor])
                        self.assertEqual(set(blocked["blocked_by"]), {
                            t for t in ancestors if states[t] == "failed"})
                checked += 1
        self.assertEqual(checked, 5184)


class ValidationTests(unittest.TestCase):
    def test_wrong_plan_and_task_shapes_are_rejected(self):
        cases = [None, [], {}, {"version": True, "tasks": [{"id": "a"}]},
                 {"version": 2, "tasks": [{"id": "a"}]}, {"version": 1, "tasks": []},
                 {"version": 1, "tasks": {}}, {"version": 1, "tasks": [None]},
                 {"version": 1, "tasks": [{}]}, {"version": 1, "tasks": [{"id": "a", "run": "bad"}]},
                 {"version": 1, "tasks": [{"id": "a"}], "extra": True}]
        for p in cases:
            with self.subTest(plan=p), self.assertRaises(ValueError):
                planner.plan_sequence(p)

    def test_ids_and_dependencies_have_strict_types_and_bounds(self):
        for value in (None, 1, True, "", "has space", "../a", "a" * 129, "a\n"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                planner.plan_sequence(plan({"id": value}))
        for value in (None, "a", {}, [1], ["a", "a"]):
            with self.subTest(dependencies=value), self.assertRaises(ValueError):
                planner.plan_sequence(plan("a", {"id": "b", "depends_on": value}))
        self.assertEqual(planner.plan_sequence(plan("a" * 128))["ready"], ["a" * 128])

    def test_duplicate_ids_unknown_edges_and_self_edges_are_rejected(self):
        for p in (plan("a", "a"), plan({"id": "a", "depends_on": ["missing"]}),
                  plan({"id": "a", "depends_on": ["a"]})):
            with self.subTest(plan=p), self.assertRaises(ValueError):
                planner.plan_sequence(p)

    def test_cycles_are_rejected_even_with_an_independent_root(self):
        p = plan("root", {"id": "a", "depends_on": ["b"]},
                 {"id": "b", "depends_on": ["a"]}, {"id": "child", "depends_on": ["b"]})
        with self.assertRaisesRegex(ValueError, "cycle"):
            planner.plan_sequence(p)

    def test_graph_size_limits_are_enforced(self):
        with self.assertRaisesRegex(ValueError, "tasks"):
            planner.plan_sequence(plan(*(f"t{i}" for i in range(planner.MAX_TASKS + 1))))
        with patch.object(planner, "MAX_DEPENDENCIES", 1):
            with self.assertRaisesRegex(ValueError, "dependencies"):
                planner.plan_sequence(plan("a", "b", {"id": "c", "depends_on": ["a", "b"]}))

    def test_outcomes_reject_null_unknown_ids_and_unknown_states(self):
        for states in (None, [], {"missing": "completed"}, {"a": True},
                       {"a": "done"}, {"a": "skipped"}, {"a": "COMPLETED"}):
            with self.subTest(states=states), self.assertRaises(ValueError):
                planner.plan_sequence(plan("a"), states)

    def test_running_or_completed_children_require_completed_direct_dependencies(self):
        p = plan("a", {"id": "b", "depends_on": ["a"]})
        for parent in ("pending", "running", "failed", "cancelled"):
            for child in ("running", "completed"):
                with self.subTest(parent=parent, child=child), self.assertRaisesRegex(
                        ValueError, "before its dependencies completed"):
                    planner.plan_sequence(p, {"a": parent, "b": child})


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.plan_file = self.directory / "plan.json"
        self.plan_file.write_text(json.dumps(plan("a", {"id": "b", "depends_on": ["a"]})))
        self.outcomes = self.directory / "outcomes.json"
        self.outcomes.write_text('{"a":"completed"}')

    def call_main(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = sequence.main(args)
        return rc, stdout.getvalue(), stderr.getvalue()

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(SCRIPTS / "sequence.py"), *map(str, args)],
                              text=True, capture_output=True, timeout=15)

    def test_actual_cli_replans_selected_deliverables_without_releasing_unrelated_work(self):
        self.plan_file.write_text(json.dumps(plan(
            "expenses", "research", {"id": "draft", "depends_on": ["research"]},
            {"id": "publish", "depends_on": ["draft"]})))
        base = self.run_cli(self.plan_file)
        initial = self.run_cli(self.plan_file, "--target", "publish", "--target", "draft")
        self.outcomes.write_text('{"research":"completed"}')
        before = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        next_step = self.run_cli(self.plan_file, "--outcomes", self.outcomes, "--target", "publish")
        self.assertEqual([(r.returncode, r.stderr) for r in (base, initial, next_step)],
                         [(0, ""), (0, ""), (0, "")])
        self.assertEqual(json.loads(base.stdout)["ready"], ["expenses", "research"])
        self.assertEqual(json.loads(initial.stdout)["ready"], ["research"])
        self.assertEqual(json.loads(next_step.stdout)["ready"], ["draft"])
        self.assertEqual(json.loads(next_step.stdout)["order"], ["research", "draft", "publish"])
        self.assertEqual({p.name: p.read_bytes() for p in self.directory.iterdir()}, before)

    def test_target_errors_exit_two_with_empty_stdout(self):
        cases = (
            (["missing"], "unknown target task: missing"),
            (["a", "a"], "duplicate target task: a"),
            (["a\nb"], "target must be a plain identifier"),
        )
        for targets, message in cases:
            args = [str(self.plan_file), *(f"--target={target}" for target in targets)]
            with self.subTest(targets=targets):
                rc, out, err = self.call_main(args)
                self.assertEqual((rc, out), (2, ""))
                self.assertIn(message, err)
                self.assertEqual(len(err.splitlines()), 1)

    def test_target_does_not_hide_invalid_outcomes_or_cycles_outside_the_selection(self):
        args = [str(self.plan_file), "--target", "a"]
        self.outcomes.write_text('{"b":"completed"}')
        rc, out, err = self.call_main([*args, "--outcomes", str(self.outcomes)])
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("b is completed before its dependencies completed", err)
        self.plan_file.write_text(json.dumps(plan(
            "a", {"id": "b", "depends_on": ["c"]}, {"id": "c", "depends_on": ["b"]})))
        rc, out, err = self.call_main(args)
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("cycle", err)

    def test_main_without_outcomes_outputs_only_roots(self):
        rc, out, err = self.call_main([str(self.plan_file)])
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(json.loads(out)["ready"], ["a"])

    def test_main_with_outcomes_unlocks_work_without_mutating_files(self):
        before = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        rc, out, err = self.call_main([str(self.plan_file), "--outcomes", str(self.outcomes)])
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(json.loads(out)["ready"], ["b"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.directory.iterdir()})

    def test_invalid_inputs_exit_two_without_partial_stdout(self):
        for raw in ('{', 'null', '{"version":1,"tasks":[{"id":"a","id":"b"}]}',
                    '{"version":1,"tasks":[{"id":"a"}],"version":1}',
                    '{"version":NaN,"tasks":[]}', '{"version":Infinity,"tasks":[]}'):
            self.plan_file.write_text(raw)
            with self.subTest(raw=raw):
                rc, out, err = self.call_main([str(self.plan_file)])
                self.assertEqual((rc, out), (2, ""))
                self.assertIn("task-sequencing:", err)

    def test_invalid_utf8_missing_files_and_oversized_files_are_controlled(self):
        self.plan_file.write_bytes(b"\xff")
        self.assertEqual(self.call_main([str(self.plan_file)])[0], 2)
        self.assertEqual(self.call_main([str(self.directory / "missing.json")])[0], 2)
        self.plan_file.write_bytes(b" " * (sequence.MAX_INPUT_BYTES + 1))
        rc, out, err = self.call_main([str(self.plan_file)])
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("exceeds", err)

    def test_nested_json_recursion_error_is_controlled(self):
        with patch.object(sequence, "read_json", side_effect=RecursionError("too deeply nested")):
            self.assertEqual(self.call_main([str(self.plan_file)])[:2], (2, ""))

    def test_null_and_duplicate_outcomes_are_refused(self):
        for raw in ('null', '{"a":"completed","a":"failed"}'):
            self.outcomes.write_text(raw)
            with self.subTest(raw=raw):
                self.assertEqual(self.call_main(
                    [str(self.plan_file), "--outcomes", str(self.outcomes)])[:2], (2, ""))

    def test_invalid_outcome_id_gets_a_single_line_diagnostic(self):
        self.outcomes.write_text(json.dumps({"first\nsecond": "pending"}))
        result = self.run_cli(self.plan_file, "--outcomes", self.outcomes)
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertEqual(result.stderr.splitlines(), [
            "task-sequencing: outcomes key must be a plain identifier of 1 to 128 characters",
        ])

    def test_duplicate_json_field_is_escaped_in_diagnostic(self):
        self.outcomes.write_text(r'{"first\nsecond":"pending","first\nsecond":"failed"}')
        result = self.run_cli(self.plan_file, "--outcomes", self.outcomes)
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertEqual(result.stderr.splitlines(), [
            r"task-sequencing: duplicate JSON field: 'first\nsecond'",
        ])

    def test_actual_cli_replans_from_pending_through_completion(self):
        first = self.run_cli(self.plan_file)
        second = self.run_cli(self.plan_file, "--outcomes", self.outcomes)
        self.outcomes.write_text('{"a":"completed","b":"completed"}')
        third = self.run_cli(self.plan_file, "--outcomes", self.outcomes)
        self.assertEqual([r.returncode for r in (first, second, third)], [0, 0, 0])
        self.assertEqual([json.loads(r.stdout)["ready"] for r in (first, second, third)],
                         [["a"], ["b"], []])
        self.assertEqual(json.loads(third.stdout)["completed"], ["a", "b"])

    def test_actual_cli_refuses_cycles_and_propagates_failure(self):
        self.outcomes.write_text('{"a":"failed"}')
        failed = self.run_cli(self.plan_file, "--outcomes", self.outcomes)
        self.assertEqual(failed.returncode, 0)
        self.assertEqual(json.loads(failed.stdout)["blocked"][0]["blocked_by"], ["a"])
        self.plan_file.write_text(json.dumps(plan(
            {"id": "a", "depends_on": ["b"]}, {"id": "b", "depends_on": ["a"]})))
        cycle = self.run_cli(self.plan_file)
        self.assertEqual((cycle.returncode, cycle.stdout), (2, ""))
        self.assertIn("cycle", cycle.stderr)

    def test_actual_cli_previews_selected_retries_without_changing_observations(self):
        self.plan_file.write_text(json.dumps(plan(
            "prepare", "fetch", {"id": "build", "depends_on": ["fetch", "prepare"]},
            "audit", "approval", "report",
            {"id": "ship", "depends_on": ["build", "audit", "approval"]},
        )))
        self.outcomes.write_text(json.dumps({
            "prepare": "completed", "fetch": "failed", "build": "failed",
            "audit": "failed", "approval": "cancelled", "report": "running",
        }))
        before = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        args = (self.plan_file, "--outcomes", self.outcomes)
        observed = self.run_cli(*args)
        preview = self.run_cli(*args, "--retry", "build", "--retry", "fetch")
        self.assertEqual((preview.returncode, preview.stderr), (0, ""))
        self.assertEqual(json.loads(preview.stdout), {
            "version": 1, "ready": ["fetch"], "running": ["report"],
            "completed": ["prepare"], "failed": ["audit"], "cancelled": ["approval"],
            "blocked": [
                {"id": "build", "waiting_for": ["fetch"], "blocked_by": []},
                {"id": "ship", "waiting_for": ["build", "audit", "approval"],
                 "blocked_by": ["audit", "approval"]},
            ],
            "order": ["prepare", "fetch", "audit", "approval", "report", "build", "ship"],
            "waves": [["prepare", "fetch", "audit", "approval", "report"], ["build"], ["ship"]],
            "retry_requested": ["fetch", "build"],
        })
        self.assertEqual(observed.returncode, 0)
        self.assertNotIn("retry_requested", json.loads(observed.stdout))
        self.assertEqual(json.loads(observed.stdout)["failed"], ["fetch", "build", "audit"])
        self.assertEqual(self.run_cli(*args).stdout, observed.stdout)
        self.assertEqual({p.name: p.read_bytes() for p in self.directory.iterdir()}, before)

    def test_target_preview_retries_only_within_the_selected_work(self):
        self.plan_file.write_text(json.dumps(plan(
            "fetch", "report", {"id": "ship", "depends_on": ["fetch"]},
        )))
        self.outcomes.write_text(json.dumps({"fetch": "failed", "report": "failed"}))
        args = (self.plan_file, "--outcomes", self.outcomes, "--target", "ship")
        preview = self.run_cli(*args, "--retry", "fetch")
        self.assertEqual((preview.returncode, preview.stderr), (0, ""))
        self.assertEqual(json.loads(preview.stdout), {
            "version": 1, "ready": ["fetch"], "running": [], "completed": [],
            "failed": [], "cancelled": [],
            "blocked": [{"id": "ship", "waiting_for": ["fetch"], "blocked_by": []}],
            "order": ["fetch", "ship"], "waves": [["fetch"], ["ship"]],
            "retry_requested": ["fetch"],
        })
        rc, stdout, stderr = self.call_main([*map(str, args), "--retry", "report"])
        self.assertEqual((rc, stdout), (2, ""))
        self.assertEqual(stderr.splitlines(), [
            "task-sequencing: retry task is outside the selected targets and prerequisites: report",
        ])

    def test_main_refuses_invalid_retry_selections(self):
        self.plan_file.write_text(json.dumps(plan("a", "b", "c", "d", "e", "f")))
        self.outcomes.write_text(json.dumps({
            "a": "failed", "b": "cancelled", "c": "completed", "d": "running", "e": "pending",
        }))
        args = (self.plan_file, "--outcomes", self.outcomes)
        cases = [
            ((*args, "--retry", task_id), "must be reported failed")
            for task_id in ("missing", "b", "c", "d", "e", "f")
        ] + [
            ((self.plan_file, "--retry", "a"), "must be reported failed"),
            ((*args, "--retry", "a", "--retry", "a"), "duplicate retry task: a"),
            ((*args, "--retry", "first\nsecond"), "retry task must be a plain identifier"),
        ]
        for argv, diagnostic in cases:
            with self.subTest(argv=argv):
                rc, out, err = self.call_main(list(map(str, argv)))
                self.assertEqual((rc, out), (2, ""))
                self.assertIn(diagnostic, err)
                self.assertEqual(len(err.splitlines()), 1)

    def test_retry_input_does_not_mutate_caller_outcomes(self):
        states = {"fetch": "failed"}
        selected = ["fetch"]
        p = plan("fetch", {"id": "build", "depends_on": ["fetch"]})
        self.assertEqual(planner.plan_sequence(p, states, retry_ids=selected)["ready"], ["fetch"])
        self.assertEqual((states, selected), ({"fetch": "failed"}, ["fetch"]))
        with self.assertRaisesRegex(ValueError, "list or tuple"):
            planner.plan_sequence(p, states, retry_ids="fetch")


if __name__ == "__main__":
    unittest.main(verbosity=2)
