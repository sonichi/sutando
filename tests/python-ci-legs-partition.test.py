#!/usr/bin/env python3
"""Regression pin: the python legs (cost-sharded, then the load-sensitive pair), as ci.yml's
own step computes them, partition discovery.

Runs the `Run Python standalone tests` step body from ci.yml once per matrix leg
in a fixture that has every discovered path, the real selector, sharder, cost table and
list, and a stub lane runner that records the file list and worker count it is handed.
Whatever the workflow does to pick a leg's files — selector, sharder, or anything that
replaces them — is what gets measured. It must hold that every discovered suite runs in
exactly one leg, the listed load-sensitive suites in the load legs (heaviest first, two workers)
except those tagged `serial`, which run alone in the last, and the shared legs none of them; and a
list with a stale or duplicate entry must stop every leg with the selector's exit 3, so a leg that
reads the list without the selector fails.

Run: python3 tests/python-ci-legs-partition.test.py
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CI = REPO / ".github" / "workflows" / "ci.yml"
LIST = "tests/python-load-sensitive-suites.txt"
COSTS = "tests/python-suite-costs.txt"
COPIED = ["scripts/discover-python-tests.sh", "scripts/select-load-sensitive-suites.sh",
          "scripts/shard-by-cost.sh", "scripts/check-suites-ran-once.sh", LIST, COSTS]

LANE_STUB = """#!/usr/bin/env bash
# Records what the step hands the lane runner, and a passing record per file.
cp "$2" "$LEG_OUT/files"; echo "$1" > "$LEG_OUT/workers"; cp "$3"/selector.*.receipt "$LEG_OUT/" 2>/dev/null || true
n=$(wc -l < "$2"); for i in $(seq 1 "$n"); do echo 0 > "$3/$i.rc"; echo 0 > "$3/$i.time"; : > "$3/$i.out"; done
"""
PY_SHIM = """#!/usr/bin/env bash
# Only `python3 -m coverage ...` runs in the step; leave the file it moves.
[ "$1 $2" = "-m coverage" ] && { : > .coverage; exit 0; }
[ "$1" = scripts/real_home_guard.py ] && exit 0
[ "$1" = scripts/slow_test_files.py ] && exit 0
exit 97
"""


def step_body() -> str:
    text = CI.read_text()
    start = text.find("      - name: Run Python standalone tests\n")
    run = text.find("        run: |\n", start)
    if start < 0 or run < 0:
        raise AssertionError("could not find the 'Run Python standalone tests' run: block in ci.yml")
    m = re.match(r"(.*?)(?=\n {6}- name:|\n {2}\w|\Z)", text[run + len("        run: |\n"):], re.S)
    return textwrap.dedent(m.group(1))


def build_fixture(td: Path, discovered) -> Path:
    fx = td / "repo"
    for rel in discovered:
        (fx / rel).parent.mkdir(parents=True, exist_ok=True)
        (fx / rel).touch()
    for rel in COPIED:
        (fx / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, fx / rel)
    (fx / "scripts" / "parallel-suite-lane.sh").write_text(LANE_STUB)
    shim = td / "bin"
    shim.mkdir()
    (shim / "python3").write_text(PY_SHIM)
    (shim / "python3").chmod(0o755)
    return fx


def matrix_legs() -> int:
    job = CI.read_text().split("\n  python-standalone-tests:\n", 1)[1]
    m = re.search(r"^ {8}shard: \[([0-9, ]+)\]$", job, re.M)
    if not m:
        raise AssertionError("could not find python-standalone-tests' `shard:` matrix in ci.yml")
    return len(m.group(1).split(","))


# The leg layout ci.yml encodes: cost-sharded legs, then the load-sensitive legs, then the serial leg last.
SERIAL_LEG = matrix_legs()
_job = CI.read_text().split("\n  python-standalone-tests:\n", 1)[1]
N_SHARED = int(re.search(r"^ {10}SHARED_LEGS=(\d+)$", _job, re.M).group(1))
N_LOAD = int(re.search(r"^ {10}LOAD_LEGS=(\d+)$", _job, re.M).group(1))
assert N_SHARED + N_LOAD + 1 == SERIAL_LEG, "ci.yml's SHARED_LEGS + LOAD_LEGS + 1 must equal the matrix size"
LOAD_LEG = N_SHARED + 1
LOAD_RANGE = range(LOAD_LEG, SERIAL_LEG)
SHARED_LEGS = range(1, N_SHARED + 1)
ALL_LEGS = range(1, SERIAL_LEG + 1)


def run_legs(fx: Path, list_text: str, nproc: int = 8, shards=ALL_LEGS):
    body = step_body()
    (fx / LIST).write_text(list_text)
    getconf = fx.parent / "bin" / "getconf"
    getconf.write_text(f"#!/usr/bin/env bash\necho {nproc}\n")
    getconf.chmod(0o755)
    legs = {}
    for shard in shards:
        out = Path(tempfile.mkdtemp(dir=fx.parent))
        env = dict(os.environ, SHARD=str(shard), LEG_OUT=str(out), PATH=f"{fx.parent / 'bin'}:{os.environ['PATH']}")
        r = subprocess.run(["bash", "-e", "-c", body], cwd=fx, env=env, capture_output=True, text=True)
        files = (out / "files").read_text().split() if (out / "files").exists() else None
        workers = (out / "workers").read_text().strip() if (out / "workers").exists() else None
        legs[shard] = (r.returncode, files, workers, r.stderr[-400:], sorted(x.name for x in out.glob("selector.*.receipt")))
    return legs


def ran_once_check(fx: Path, disc) -> list:
    """The coverage gate's check over the lists these legs left: it passes them, and fails a lost or doubled suite."""
    lists = sorted(fx.glob("suites-run.shard*.txt"))
    if len(lists) != SERIAL_LEG:
        return [f"{len(lists)} legs left a list of the suites they ran, not {SERIAL_LEG}"]
    def check():
        return subprocess.run(["bash", "scripts/check-suites-ran-once.sh", *(p.name for p in lists)], cwd=fx,
                              capture_output=True, text=True)
    fails, first = [], lists[0].read_text()
    victim, rest = first.split("\n", 1)
    for what, text, rc, says in (("as run", first, 0, f"{len(disc)} Python suites, each run once"),
                                 ("one suite lost", rest, 1, "run by no leg"),
                                 ("one suite doubled", first + victim + "\n", 1, "run more than once")):
        lists[0].write_text(text)
        got = check()
        if got.returncode != rc or says not in got.stdout or (rc and victim not in got.stdout):
            fails.append(f"check-suites-ran-once, {what}: exit {got.returncode}: {(got.stdout + got.stderr)[-300:]}")
    lists[0].write_text(first)
    return fails


def main() -> int:
    fails = []
    disc = subprocess.run(["bash", str(REPO / "scripts" / "discover-python-tests.sh")], cwd=REPO,
                          capture_output=True, text=True, check=True).stdout.split()
    rows = [ln.split() for ln in (REPO / LIST).read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    listed = [r[0] for r in rows]
    serial = [r[0] for r in rows if r[1:] == ["serial"]]
    paired = [f for f in listed if f not in serial]
    gated = disc
    cost = {}
    for ln in (REPO / COSTS).read_text().splitlines():
        if ln and not ln.startswith("#"):
            c, f = ln.split(maxsplit=1)
            cost[f] = max(int(c), 1)

    td_obj = tempfile.TemporaryDirectory()
    fx = build_fixture(Path(td_obj.name), disc)
    real = (REPO / LIST).read_text()
    legs = run_legs(fx, real, 8)
    for shard, (rc, files, workers, err, _r) in legs.items():
        if rc != 0 or files is None:
            fails.append(f"leg {shard}: the step did not reach the lane runner (rc={rc}): {err.strip()}")
    fails += ran_once_check(fx, disc)
    if fails:
        td_obj.cleanup()
        for f in fails:
            print("  FAIL", f)
        return 1

    every = [f for s in legs for f in legs[s][1]]
    dups = sorted({f for f in every if every.count(f) > 1})
    if dups:
        fails.append(f"{len(dups)} suite(s) run in more than one leg, e.g. {dups[:3]}")
    missing = sorted(set(gated) - set(every))
    if missing:
        fails.append(f"{len(missing)} discovered suite(s) run in no leg, e.g. {missing[:3]}")
    shared = sorted(set(listed) & {f for s in SHARED_LEGS for f in legs[s][1]})
    if shared:
        fails.append(f"load-sensitive suite(s) in legs 1-{SHARED_LEGS[-1]}: {shared[:3]}")
    leg6 = [f for s in LOAD_RANGE for f in legs[s][1]]
    leg7 = legs[SERIAL_LEG][1]
    if not serial:
        fails.append(f"the list tags no suite `serial`, so leg {SERIAL_LEG} has nothing to run")
    if sorted(leg6) != sorted(paired):
        fails.append(f"legs {LOAD_LEG}-{SERIAL_LEG - 1} run {len(leg6)} suites, not exactly the {len(paired)} listed without `serial`")
    for s_ in LOAD_RANGE:
        if not legs[s_][1]:
            fails.append(f"load leg {s_} runs no suite")
        elif [cost.get(f, 1) for f in legs[s_][1]] != sorted((cost.get(f, 1) for f in legs[s_][1]), reverse=True):
            fails.append(f"leg {s_} is not ordered heaviest first")
    if sorted(leg7) != sorted(serial):
        fails.append(f"leg {SERIAL_LEG} runs {leg7}, not exactly the `serial` suites {serial}")
    # The step's rule: shared legs run three suites per two cores, load legs two, the serial leg one. Checked
    # on a 2-core and an 8-core host so a valid 2-core value is never read as hardcoding.
    for nproc in (2, 8):
        got = legs if nproc == 8 else run_legs(fx, real, nproc)
        shared = {s: got[s][2] for s in SHARED_LEGS}
        if set(shared.values()) != {str(nproc * 3 // 2)}:
            fails.append(f"on a {nproc}-core host legs 1-{SHARED_LEGS[-1]} run with {sorted(set(shared.values()))} workers, not {nproc * 3 // 2}")
        for s_ in LOAD_RANGE:
            if got[s_][2] != "2":
                fails.append(f"on a {nproc}-core host leg {s_} runs with {got[s_][2]} workers, not 2")
        if got[SERIAL_LEG][2] != "1":
            fails.append(f"on a {nproc}-core host leg {SERIAL_LEG} runs with {got[SERIAL_LEG][2]} workers, not 1")

    # The real-tmux suites run on the last leg only: a matrix resized without their steps would drop them.
    tmux_on = re.findall(r"- name: (?:Install tmux|Run the real-tmux suites)\n +if: matrix\.shard == (\d+)\n", CI.read_text())
    if tmux_on != [str(SERIAL_LEG)] * 2:
        fails.append(f"the two real-tmux steps run on legs {tmux_on}, not both on the last leg {SERIAL_LEG}")

    # A list that only partitions correctly when it is valid proves nothing about who reads
    # it: a stale or duplicate entry must stop every leg with the selector's exit 3.
    drifted = {
        "stale entry": real.replace(listed[0], listed[0].replace(".test.py", "-renamed.test.py")),
        "duplicate entry": real + listed[0] + "\n",
        "unknown tag": real + listed[0].replace(".test.py", "") + "-x.test.py later\n",
    }
    for what, text in drifted.items():
        for shard, (rc, files, _w, err, _r) in run_legs(fx, text).items():
            if rc != 3:
                fails.append(f"{what}: leg {shard} exited {rc}, not the selector's 3"
                             f"{' and ran ' + str(len(files)) + ' suites' if files else ''}")

    # No `serial` tag left: the serial leg must stop with a reason, not run nothing.
    untagged = real.replace(f"{serial[0]} serial", serial[0]) if serial else real
    rc, files, _w, err, _r = run_legs(fx, untagged, 8, (SERIAL_LEG,))[SERIAL_LEG]
    if rc != 3 or "serial leg: the selector emitted no serial suites" not in err:
        fails.append(f"no `serial` suite: leg {SERIAL_LEG} exited {rc} without the empty-leg reason: {err.strip()!r}")

    td_obj.cleanup()
    for f in fails:
        print("  FAIL", f)
    if fails:
        return 1
    print(f"PASS: ci.yml's {len(legs)} legs run all {len(gated)} discovered suites exactly once "
          f"({'/'.join(str(len(legs[s][1])) for s in legs)}); {len(paired)} listed across legs {LOAD_LEG}-{SERIAL_LEG - 1} (heaviest first, two "
          f"workers), {len(serial)} `serial` alone in leg {SERIAL_LEG}, on 2- and 8-core hosts; a stale, duplicate or "
          f"badly tagged list entry stops every leg with exit 3; an untagged list stops leg {SERIAL_LEG} with its reason")
    return 0


if __name__ == "__main__":
    sys.exit(main())
