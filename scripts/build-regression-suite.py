#!/usr/bin/env python3
"""Build a replay suite from failed benchmark cases without changing their grading."""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

import sutando_bench as bench


def build_regression_suite(suite: Dict[str, Any], run: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    bench.validate_suite(suite)
    bench._validate_saved_run(run)
    if type(run.get("schema")) is not int or run["schema"] != bench.SCHEMA:
        raise ValueError("saved run must have schema=1")
    if run["suite"]["name"] != suite["name"]:
        raise ValueError("saved run and source suite names differ; supply the original suite")
    fingerprints = bench.suite_case_fingerprints(suite)
    if run["suite"].get("case_fingerprints") != fingerprints:
        raise ValueError("saved run case definitions do not match; supply the original fingerprinted suite")
    configuration = run.get("configuration")
    repeat = configuration.get("repeat") if isinstance(configuration, dict) else None
    if type(repeat) is not int or repeat < 1:
        raise ValueError("saved run must declare a positive integer configuration.repeat")
    if not isinstance(run.get("run_id"), str) or not run["run_id"]:
        raise ValueError("saved run must have a nonempty run_id")
    seen = set()
    failed = set()
    rows = run["cases"]
    for row in rows:
        key = (row["case_id"], row["repetition"])
        if key in seen:
            raise ValueError("saved run repeats a case/repetition pair")
        if row["repetition"] > repeat:
            raise ValueError("saved run repetition exceeds configuration.repeat")
        seen.add(key)
        status = row["status"]
        if status not in ("completed", "timeout"):
            raise ValueError("saved run contains an unsupported result status")
        if status == "timeout":
            if row["passed"] or row.get("response") is not None:
                raise ValueError("saved run has an inconsistent timeout result")
        elif not isinstance(row.get("response"), str):
            raise ValueError("saved run completed results must retain their response")
        if not row["passed"]:
            failed.add(row["case_id"])
    if len(seen) != len(fingerprints) * repeat:
        raise ValueError("saved run is incomplete; every case needs every declared repetition")
    summary = run["summary"]
    if "failed" in summary and type(summary["failed"]) is not int:
        raise ValueError("saved run summary.failed must be an integer")
    expected_summary = bench.summarize(rows)
    for field in ("attempts", "passed", "failed", "pass_rate", "no_response"):
        expected = expected_summary[field]
        if (field != "failed" or field in summary) and summary.get(field) != expected:
            raise ValueError("saved run summary disagrees with result rows: " + field)
    if not failed:
        return None
    selected = {field: copy.deepcopy(value) for field, value in suite.items() if field != "cases"}
    selected["cases"] = [copy.deepcopy(case) for case in suite["cases"] if case["id"] in failed]
    selected["regression_source"] = {
        "run_id": run["run_id"],
        "selection": "failed-at-least-once",
        "case_fingerprints": {case["id"]: fingerprints[case["id"]] for case in selected["cases"]},
    }
    bench._validate_json_value(selected, set())
    return selected


def write_new_suite(suite: Dict[str, Any], output: Path) -> None:
    payload = json.dumps(suite, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent,
                                         prefix=".regression-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", required=True, type=Path, help="original source suite")
    parser.add_argument("--run", required=True, type=Path, help="saved run.json or its directory")
    parser.add_argument("--out", required=True, type=Path, help="new regression suite file; never overwritten")
    args = parser.parse_args(argv)
    try:
        suite = build_regression_suite(bench.load_suite(args.suite), bench._load_run(args.run))
        if suite is None:
            print("No failed cases; output unchanged.")
            return 0
        write_new_suite(suite, args.out)
    except (OSError, ValueError, RecursionError) as exc:
        print(f"build-regression-suite: {exc}", file=sys.stderr)
        return 2
    print(f"Wrote {len(suite['cases'])} failed-at-least-once cases to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
