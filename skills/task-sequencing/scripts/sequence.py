#!/usr/bin/env python3
"""Read a task plan and outcomes, then print the next dependency frontier as JSON."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from planner import plan_sequence  # noqa: E402

MAX_INPUT_BYTES = 1024 * 1024


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON field: {key!a}")
        value[key] = item
    return value


def _constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def read_json(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError(f"input exceeds {MAX_INPUT_BYTES} bytes")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", action="append", metavar="TASK_ID",
                        help="plan a target and its prerequisites (repeat to select multiple targets)")
    parser.add_argument("plan", type=Path)
    parser.add_argument("--outcomes", type=Path, help="JSON mapping of task ids to observed states")
    parser.add_argument("--retry", action="append", default=[], metavar="TASK_ID",
                        help="preview a failed task as pending (repeatable)")
    args = parser.parse_args(argv)
    try:
        plan = read_json(args.plan)
        outcomes = read_json(args.outcomes) if args.outcomes else {}
        result = plan_sequence(plan, outcomes, targets=args.target, retry_ids=args.retry)
    except (OSError, ValueError, RecursionError) as exc:
        print(f"task-sequencing: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
