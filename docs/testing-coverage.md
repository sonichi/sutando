# Unit-test coverage gate

CI enforces **≥ 95% unit-test coverage on every changed Python line** in a PR
(the `coverage-gate` job in `.github/workflows/ci.yml` → `scripts/coverage-gate.sh`).

## The rule

If your PR adds or modifies executable Python lines, at least 95% of those
lines must be exercised by the standalone test suite (`tests/**/*.test.py`).
PRs that touch no Python pass trivially.

Run it locally before pushing:

```bash
python3 -m pip install coverage diff-cover   # once (venv on Homebrew pythons)
bash scripts/coverage-gate.sh                # gates your branch vs origin/main
```

The failure output lists exactly which changed lines are uncovered, per file.

## Why diff coverage, not a global 95% floor

The tree's historical global coverage is far below 95% — there is a large
legacy surface (bridges with live APIs, GUI automation, launchd installers)
that predates the test push. A global floor at 95% would red every PR
immediately and block all merges, punishing whoever shows up next for debt
they didn't create. The diff gate applies the full 95% bar to **new code
only**: the number the gate protects can't get worse, every merged PR is
held to the target, and the global number converges upward with each change
to legacy files (touch a file → cover your changes).

The whole-tree number is printed in every gate run (job log, "whole-tree
coverage (informational)") so the trend is visible. Once it approaches the
target, flip the gate to a global floor by adding a
`python3 -m coverage report --fail-under=95` step.

## Where the numbers show up

Every gate run posts a **sticky PR comment** (one comment, updated per push
— marker `<!-- coverage-gate-comment -->`) with the diff-coverage verdict,
the whole-tree percentage, and the per-file uncovered-lines table on
failure. The same content lands in the Actions job summary.

The advisory **Not measured** section names changed Python files absent from
coverage.py's JSON report. JSON retains repository-relative paths, so a reported
`src/nested/shared.py` cannot hide an unmeasured `scripts/nested/shared.py` or
`outside/nested/shared.py`. Discovered files with zero executed lines remain in
the report and count as measured. XML is still used for the diff-coverage check.
The job log and Markdown advisory preserve spaces and literal shell metacharacters
in each emitted path; filenames are never expanded as shell patterns.
If JSON generation fails, the gate reports that this diagnostic is unavailable
and preserves the diff-coverage verdict without reading an older JSON report.
To run the diagnostic directly, generate `python3 -m coverage json --quiet`, then
run `python3 scripts/coverage_unmeasured.py origin/main coverage.json`.

Mechanically this is one suite run and two jobs in `ci.yml`, then a second
workflow. `python-standalone-tests` runs the suite once under `coverage run`,
as fifteen matrix legs: legs 1-12 balanced by measured cost (`scripts/shard-by-cost.sh` over `tests/python-suite-costs.txt`, regenerated with `scripts/gen-suite-costs.sh` from job logs), heaviest suite first, six at a time (three per two cores: suites wait more than they compute); legs 13-14 the load-sensitive suites, cost-balanced across the two and heaviest first, two at a time; leg 15 the ones tagged `serial`, alone, and then the real-tmux suites without coverage. They
upload their combined data as `coverage-data-<shard>`; the `coverage-gate`
job (`needs:` that job, `pull_request` only — where fork PRs get a read-only
token) downloads every leg, combines the fragments into one `.coverage` +
`coverage.xml`, runs `diff-cover` (`COVERAGE_GATE_PRECOMPUTED=1
scripts/coverage-gate.sh`, which then runs no tests itself), and uploads
`coverage-summary.md`; `coverage-comment.yml`
fires on `workflow_run` of `CI` in the base-repo context with
`pull-requests: write` and posts it. It never checks out PR code, which is
what keeps the write token safe. Note `workflow_run` executes the default
branch's copy of the file, so the comment half activates once merged to
main; until then the numbers are in the job summary.

## Lane worktree isolation

`scripts/parallel-suite-lane.sh` pins the caller's input commit once and runs each
worker in its own disposable worktree. Between suites it restores that commit
with detached HEAD and removes non-ignored untracked files. A suite's commits,
revision checkouts, staged changes and unstaged changes are reset before the next
suite starts. Recovery leaves a branch selected by a suite at its existing tip.
Ignored files, coverage fragments and the shared `node_modules` link survive.
The scheduler resolves the source repository before clearing Git's repository-local
environment variables, so suite commands and recovery cannot use the caller's
worktree or staged index through inherited Git selectors.

If a worker cannot restore its worktree, it stops before taking another suite
and the scheduler exits nonzero. Other workers finish their remaining work;
the run must be fixed and repeated before treating its results as complete.
Recovery validates each worker's original directory identity, canonical path and
Git/index identity before destructive operations, refusing redirected Git metadata or a replaced
worktree path. An identity mismatch retains the suspect worktree for inspection
instead of removing it through redirected metadata. Checkout and clean run from
the checked directory held as the current directory, so replacing its old pathname
cannot redirect those commands. Each suite's owned process group is terminated
and joined before recovery, including descendants left after normal suite exit.
Interrupts defer exit through worktree creation and identity capture, and until
newly launched workers and suites are registered. They then terminate owned
process groups and wait before worktree cleanup.
If descendant termination cannot be confirmed, the run fails and retains that
worker and its registration for inspection.

Worktrees are not an OS security sandbox: suites run with the caller's permissions
and share repository objects and refs. These guards protect scheduler recovery;
they do not prevent a suite from directly changing files outside its worktree.
Processes deliberately escaping the scheduler's process groups are also outside
its cancellation contract.

## What counts / doesn't count

- **Scope**: `hooks/`, `packages/ag2-sparrow/`, `src/`, `scripts/`, and
  `skills/` Python (see `.coveragerc`). Package files generated byte-for-byte
  from canonical `src/` modules are omitted; the canonical file is measured
  and `tests/ag2-sparrow-drift.test.py` proves the package copy is identical.
- **Excluded lines**: `# pragma: no cover` and `if __name__ == "__main__":`
  blocks. Use the pragma sparingly and only for genuinely untestable
  branches (interactive prompts, macOS-only GUI calls) — a reviewer should
  be able to agree at a glance.
- **Subprocess boundaries**: code exercised only via `subprocess` calls in
  tests is not traced. Prefer importing the module under test (importlib
  pattern — see `tests/_helpers/`) so coverage sees it; this also makes
  tests faster and failures more debuggable.
- **Other languages**: TypeScript and bash are not yet gated. TS is the
  natural next step (`c8` around the existing `tsx --test` run + diff-cover
  on its lcov output); bash has no practical coverage tooling worth the
  complexity. Tracked as a follow-up.

## Escape hatch

`COVERAGE_GATE_FAIL_UNDER=<n>` overrides the bar locally for
experimentation. CI always runs the default (95). If a specific PR
legitimately cannot meet the bar (rare — e.g. a pure launchd-installer
change), the owner can merge over a red gate; the gate is a required
conversation, not an unappealable veto.

### Fewer legs, not more

The account runs at most 40 Linux jobs at once, across every run of every workflow. A PR run that asks for
most of them makes the next run queue, so a leg is worth adding only when it saves more than that wait. Fill
the runner a leg already has before adding one, and keep the longest suite below a leg's fair share. More
than one suite per core makes suites with short waits fail, so the shared legs stay at one. A long
unittest suite can be split across files with `tests/_helpers/suite_parts.py`, which puts every test in
exactly one part.
Outside CI the base file runs the whole suite and its part files run nothing, so running every
file locally also runs each test once.

Every leg uploads the list of suites it ran, and the coverage gate fails unless those lists together hold
each discovered suite exactly once (`scripts/check-suites-ran-once.sh`). The shell legs are checked the same
way, without running the suites, by `tests/shell-ci-legs-partition.test.py`.

Shell suites that read the host's process table (`run-shell-suites.sh tail`) each run in a PID namespace of
their own, so they can share a runner without seeing one another; two runners take three at a time each.
Where a namespace can't be made, the script runs them one at a time.

### Load-sensitive suites (legs 13-15)

`tests/python-load-sensitive-suites.txt` lists the suites CI keeps off the shared
six-worker legs; `scripts/select-load-sensitive-suites.sh` is the only reader, and
an entry that is not discovered or is listed twice fails the leg (exit 3). Selecting writes a
receipt (mode, list hash, output hash), and every leg runs `select-load-sensitive-suites.sh verify`
before its suites: no receipt, or a list changed after selection, fails the leg (exit 4).

**Admission rule.** A suite is added on cited evidence that it misses its own wait
windows or timing margins under load: either a CI run where it failed that way while
sharing a leg with heavier suites (cite the run id), or a tracked flake issue naming it
(cite the number). A suite split out of an admitted one, sharing its harness, is admitted
with it. A suite that fails in a load leg itself, beside another listed suite, is tagged `serial`
(cite that run) and runs alone in the last leg. Current entries and their evidence:

| suite | evidence |
|---|---|
| bare-directory-event | CI run 36881230233 (and the run before it), PR #5000 at 51dba11ab; also issue #4862 |
| readiness-window-decision-instant | CI run 36888802147 attempt 2, PR #5000 at 7dee69d8c |
| readiness-window-held-task-recovery, -unreadable-config | split with decision-instant from one suite (#4630), same harness |
| config-hot-reload, inbox-and-workspace-env, malformed-roster-row, priority-sweep, sentinel-ownership | flake issue #4862 (failed together under host load) |
| handler-terminal-rc (`serial`: the last leg, alone) | flake issue #4855; timed out on the two-worker leg (then leg 6 of a six-leg layout) in CI run 36914315349 |
| tests/codex-core-launcher.test.py (and its -part2, -part3) | PR #5266 at 99fc2cb01: a leg-7 table reassignment (off the prior leg 5) failed `test_unassigned_notifier_task_bypasses_slow_history_scan`'s `elapsed < 2.5s` assertion twice at the same head sharing the leg with heavier suites (CI run 37875583615, attempts 1-2: 3.417s, 2.636s), against an unloaded control of 1.978-2.116s across three local runs; reviewed by kewei-red-ag2space |
| tests/skills/worker-pool/worker-config-directory.test.py | `interrupt()` timed out waiting for the SIGINT'd runtime to exit (10s window) in CI run 40187362038 job 121152480033 (leg 3, beside a 152s and a 100s suite) and CI run 40212369441 jobs 121226210870 and 121228062989 (attempts 1-2, leg 1, beside a 121s and a 67s suite), each at a head that does not touch the suite; it ran 38-45s there against ~21s in three unloaded local runs |

