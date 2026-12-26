#!/usr/bin/env python3
"""Regression pin: cost-balanced leg assignment is a partition, deterministic, and balanced.

`scripts/shard-by-cost.sh <shards> <shard> <table>` reads the discovery output on
stdin and prints one leg. Across all legs every file must appear exactly once
(a file assigned twice runs twice; one assigned nowhere never runs), the same
input must give the same legs on every call (a leg must not depend on timing),
a file missing from the table must still be assigned (it costs 60, and leg 1 names it), the
heaviest leg must not exceed the even share by more than one suite's cost — the
bound longest-first-onto-lightest guarantees — a cost of 0 must count as 1 (a 0
never moves the lightest-leg pointer, so every 0-cost file landed on one leg),
and a leg is printed heaviest first so lane workers claim the long suites first.

Run: python3 tests/python-shard-by-cost.test.py
"""
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "shard-by-cost.sh"


def legs(shards, files, table):
    out = []
    for s in range(1, shards + 1):
        r = subprocess.run(["bash", str(SCRIPT), str(shards), str(s), str(table)],
                           input="\n".join(files) + "\n", capture_output=True, text=True, check=True)
        out.append([ln for ln in r.stdout.splitlines() if ln])
    return out


def notes(shards, shard, files, table) -> str:
    """What one leg says on stderr."""
    return subprocess.run(["bash", str(SCRIPT), str(shards), str(shard), str(table)], input="\n".join(files) + "\n",
                          capture_output=True, text=True, check=True).stderr


def main() -> int:
    fails = []
    with tempfile.TemporaryDirectory() as td:
        table = Path(td) / "costs.txt"
        files = [f"tests/s{i:03d}.test.py" for i in range(40)]
        costs = {f: (i % 7) * 10 + 1 for i, f in enumerate(files)}   # 1..61s, repeating
        known = files[:-3]                                             # three files unknown → cost 60
        table.write_text("# comment line\n" + "".join(f"{costs[f]} {f}\n" for f in known))
        cost = lambda f: costs[f] if f in known else 60

        a = legs(3, files, table)
        flat = [f for leg in a for f in leg]
        if sorted(flat) != sorted(files):
            fails.append(f"partition: {len(flat)} assignments for {len(files)} files, "
                         f"missing={sorted(set(files) - set(flat))[:3]} dup={sorted(f for f in set(flat) if flat.count(f) > 1)[:3]}")
        if a != legs(3, files, table):
            fails.append("determinism: a second call assigned differently")
        loads = [sum(cost(f) for f in leg) for leg in a]
        even = sum(cost(f) for f in files) / 3
        if max(loads) > even + max(cost(f) for f in files):
            fails.append(f"balance: heaviest leg {max(loads)} exceeds even share {even:.0f} by more than one suite")
        if not all(any(f in leg for leg in a) for f in files[-3:]):
            fails.append("a file absent from the table was left unassigned")
        said = [notes(3, s, files, table) for s in (1, 2, 3)]
        if not (said[0].startswith("::notice::3 file(s) not in ") and all(f in said[0] for f in files[-3:])
                and said[1:] == ["", ""]):
            fails.append(f"note: leg 1, and only leg 1, should name the 3 unlisted files, said {said}")
        many = notes(1, 1, [f"tests/n{i}.test.py" for i in range(12)], table)
        if "12 file(s)" not in many or many.count("tests/n") != 10 or " ..." not in many:
            fails.append(f"note: 12 unlisted files should be counted and the first 10 named, said {many!r}")
        if notes(3, 1, known, table):
            fails.append("note: nothing is unlisted, yet something was said")
        r = subprocess.run(["bash", str(SCRIPT), "3", "4", str(table)], input="x\n", capture_output=True, text=True)
        if r.returncode == 0:
            fails.append("shard 4 of 3 was accepted")

        zero = Path(td) / "zero.txt"
        zfiles = [f"tests/z{i}.test.py" for i in range(4)]
        zero.write_text("".join(f"0 {f}\n" for f in zfiles))
        sizes = [len(leg) for leg in legs(2, zfiles, zero)]
        if sorted(sizes) != [2, 2]:
            fails.append(f"floor: four 0-cost files split {sizes} over 2 legs, not 2/2 — a 0 cost never moves the lightest leg")

        order = Path(td) / "order.txt"
        order.write_text("1 tests/a.test.py\n2 tests/b.test.py\n3 tests/c.test.py\n")
        if legs(1, ["tests/a.test.py", "tests/new.test.py"], order)[0][0] != "tests/new.test.py":
            fails.append("order: an unlisted file starts after a listed one of 1 s")
        one = legs(1, ["tests/a.test.py", "tests/b.test.py", "tests/c.test.py"], order)[0]
        if one != ["tests/c.test.py", "tests/b.test.py", "tests/a.test.py"]:
            fails.append(f"order: one leg printed {one}, not heaviest first")

    for f in fails:
        print("  FAIL", f)
    if fails:
        return 1
    print(f"PASS: cost-balanced legs partition the files, deterministically, within one suite of even ({loads}); "
          "0 costs as 1; a leg prints heaviest first")
    return 0


if __name__ == "__main__":
    sys.exit(main())
