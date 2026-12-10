#!/usr/bin/env python3
"""merge-gate.py: each decision function on canned gh JSON, and main() end to end
with gh replaced, so no network is touched."""

import base64
import contextlib
import importlib.util
import io
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("merge_gate", REPO / "scripts" / "merge-gate.py")
mg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mg)

failures = []


def check(cond, label):
    print(("ok: " if cond else "FAIL: ") + label)
    if not cond:
        failures.append(label)


HEAD = "a" * 40
OLD = "b" * 40
RULES = [
    {"type": "deletion", "parameters": None},
    {"type": "required_status_checks", "parameters": {"required_status_checks": [
        {"context": "repo lints"}, {"context": "license/cla"}]}},
]
CODEOWNERS = """# comment
* @sonichi @qingyun-wu
/skills/worker-pool/ @keweichen   # trailing comment
*.md @docs-owner
/scripts/x-*.py @script-owner
"""


def job(name, wf, start, end, conclusion="SUCCESS"):
    return {"__typename": "CheckRun", "name": name, "workflowName": wf, "conclusion": conclusion,
            "startedAt": "2026-12-08T10:%s" % start, "completedAt": end and "2026-12-08T10:%s" % end}


def run(wf, start, end, conclusion="success"):
    return {"workflowName": wf, "conclusion": conclusion,
            "startedAt": "2026-12-08T10:%s" % start, "updatedAt": "2026-12-08T10:%s" % end}


# mergeable
check(mg.check_mergeable({"mergeable": "MERGEABLE"})[0] == mg.PASS, "MERGEABLE passes")
check(mg.check_mergeable({"mergeable": "CONFLICTING"})[0] == mg.FAIL, "CONFLICTING fails")
check(mg.check_mergeable({})[0] == mg.FAIL, "missing mergeable state fails")

# required checks
required = mg.required_contexts(RULES)
check(required == ["repo lints", "license/cla"], "required contexts read from the ruleset")
check(mg.required_contexts(None) == [], "no rules -> no required contexts")
green = [job("repo lints", "lint", "00:00Z", "01:00Z"),
         {"__typename": "StatusContext", "context": "license/cla", "state": "SUCCESS"}]
check(mg.check_required(required, green)[0] == mg.PASS, "all required green passes")
status, detail = mg.check_required(required, green[:1] + [
    {"__typename": "StatusContext", "context": "license/cla", "state": "PENDING"}])
check(status == mg.FAIL and "license/cla" in detail, "pending CLA fails and is named")
check(mg.check_required(required, [])[0] == mg.FAIL, "absent checks fail")

# CODEOWNERS
rules = mg.parse_codeowners(CODEOWNERS)
check(rules[1] == ("/skills/worker-pool/", ["keweichen"]), "comments stripped, @ dropped")
check(mg.owners_for("src/a.py", rules) == ["sonichi", "qingyun-wu"], "* is the fallback")
check(mg.owners_for("skills/worker-pool/x.py", rules) == ["keweichen"], "anchored dir: last match wins")
check(mg.owners_for("docs/a.md", rules) == ["docs-owner"], "basename glob matches anywhere")
check(mg.owners_for("scripts/x-a.py", rules) == ["script-owner"], "anchored glob matches")
check(mg.owners_for("scripts/y.py", rules) == ["sonichi", "qingyun-wu"], "anchored glob misses others")
check(mg._matches("lib/", "a/lib/b.py") and not mg._matches("lib/", "a/libx/b.py"),
      "unanchored dir pattern matches at any depth")
check(mg._matches("/docs", "docs/a.txt"), "anchored path without slash covers its subtree")

# approvals
def review(login, state, commit):
    return {"user": {"login": login}, "state": state, "commit_id": commit}

ok = [review("qingyun-wu", "APPROVED", HEAD)]
check(mg.check_approval(ok, HEAD, "author", ["src/a.py"], rules)[0] == mg.PASS,
      "code owner approval on head passes")
check(mg.check_approval([review("qingyun-wu", "APPROVED", OLD)], HEAD, "author", ["src/a.py"], rules)[0]
      == mg.FAIL, "approval on an older head does not count")
check(mg.check_approval([review("stranger", "APPROVED", HEAD)], HEAD, "author", ["src/a.py"], rules)[0]
      == mg.FAIL, "non-owner approval does not count")
check(mg.check_approval([review("sonichi", "APPROVED", HEAD)], HEAD, "sonichi", ["src/a.py"], rules)[0]
      == mg.FAIL, "author's own approval does not count")
later_block = ok + [review("qingyun-wu", "CHANGES_REQUESTED", HEAD), review("qingyun-wu", "COMMENTED", HEAD)]
check(mg.check_approval(later_block, HEAD, "author", ["src/a.py"], rules)[0] == mg.FAIL,
      "a later change request replaces the approval; a comment does not")
status, detail = mg.check_approval(ok, HEAD, "author", ["src/a.py", "skills/worker-pool/x.py"], rules)
check(status == mg.FAIL and "worker-pool" in detail, "every touched path needs one of its owners")

# CI wall-clock (target under 5 minutes)
fast = [job("repo lints", "lint", "00:00Z", "01:00Z"), job("other", "lint", "00:30Z", "04:59Z"),
        job("skipped", "lint", "09:00Z", "00:00Z", "SKIPPED"), job("unrelated", "slow", "00:00Z", "30:00Z")]
check(mg.check_ci_wallclock(required, fast)[0] == mg.PASS, "299 s across required workflows passes")
at_limit = [job("repo lints", "lint", "00:00Z", "05:00Z")]
check(mg.check_ci_wallclock(required, at_limit)[0] == mg.PASS, "exactly 300 s passes")
over = [job("repo lints", "lint", "00:00Z", "01:00Z"), job("tests", "lint", "00:10Z", "05:01Z")]
status, detail = mg.check_ci_wallclock(required, over)
check(status == mg.FAIL and "301s" in detail, "301 s fails, earliest start to latest completion")
check(mg.check_ci_wallclock(required, [job("repo lints", "lint", "00:00Z", None)])[0] == mg.UNKNOWN,
      "a running required workflow is unknown")
check(mg.check_ci_wallclock(required, [])[0] == mg.UNKNOWN, "no data is unknown")

# CI vs main
head_runs = [run("CI", "00:00Z", "05:00Z"), run("CI", "00:00Z", "50:00Z"),
             run("lint", "00:00Z", "01:00Z", "skipped"), run("new", "00:00Z", "09:00Z")]
base = {"CI": [run("CI", "00:00Z", "04:40Z"), run("CI", "00:00Z", "04:50Z"), run("CI", "00:00Z", "09:00Z")]}
status, detail = mg.check_ci_time(head_runs, base)
check(status == mg.PASS and "300s" in detail and "290s" in detail,
      "latest head run vs main median, workflows without a baseline ignored")
slow = {"CI": [run("CI", "00:00Z", "04:00Z")]}
check(mg.check_ci_time(head_runs, slow)[0] == mg.FAIL, "more than 10% slower than main fails")
check(mg.check_ci_time(head_runs, {})[0] == mg.UNKNOWN, "no baseline is unknown, not a failure")

# no flaky test
def cr(name, conclusion, start):
    return {"name": name, "conclusion": conclusion, "started_at": "2026-12-08T10:%s" % start}

first = [dict(run("CI", "00:00Z", "05:00Z"), attempt=1)]
check(mg.check_flaky(first, [cr("lint", "success", "00:00Z")])[0] == mg.PASS,
      "first attempt with no failures passes")
status, detail = mg.check_flaky([dict(run("CI", "00:00Z", "05:00Z"), attempt=2)], [])
check(status == mg.FAIL and "reruns: CI" in detail, "run_attempt > 1 fails and names the workflow")
status, detail = mg.check_flaky(first, [cr("tests", "success", "09:00Z"), cr("tests", "failure", "01:00Z")])
check(status == mg.FAIL and "failed then passed: tests" in detail,
      "a failure before a later success for the same check fails")
check(mg.check_flaky(first, [cr("tests", "success", "01:00Z"), cr("tests", "failure", "09:00Z")])[0]
      == mg.PASS, "a failure after the pass is not a flake (the required-checks line catches it)")
check(mg.check_flaky([], [])[0] == mg.UNKNOWN, "no workflow runs is unknown")
check(mg.check_flaky(first, None)[0] == mg.UNKNOWN, "unreadable check runs is unknown")

# body lines
body = "## Summary\n- **Benefit:** faster merges\nWorst case: the script misreads; humans still decide"
check(all(r[0] == mg.PASS for _, r in mg.check_body(body)), "Benefit and Worst case lines pass")
results = dict(mg.check_body("Benefit:\nnothing else"))
check(results["benefit"][0] == mg.FAIL and results["worst case"][0] == mg.FAIL,
      "an empty or absent line fails")
check(all(r[0] == mg.FAIL for _, r in mg.check_body(None)), "no body fails both")

# main() end to end, gh replaced
PR = {"number": 7, "headRefOid": HEAD, "baseRefName": "main", "mergeable": "MERGEABLE",
      "author": {"login": "author"}, "body": body, "files": [{"path": "src/a.py"}],
      "statusCheckRollup": green}
CANNED = {
    "pr view 7 ": PR,
    "api repos/o/r/rules/branches/main": RULES,
    "api --paginate --slurp repos/o/r/pulls/7/reviews": [ok],
    "api repos/o/r/contents/.github/CODEOWNERS?ref=main":
        {"content": base64.b64encode(CODEOWNERS.encode()).decode()},
    "run list --repo o/r --commit " + HEAD: [run("CI", "00:00Z", "05:00Z")],
    "api --paginate --slurp repos/o/r/commits/" + HEAD: [{"check_runs": [cr("lint", "success", "00:00Z")]}],
    "run list --repo o/r --branch main --workflow CI": [run("CI", "00:00Z", "05:00Z")],
}


def fake_gh(args):
    key = " ".join(args)
    for prefix, value in CANNED.items():
        if key.startswith(prefix):
            return value
    raise subprocess.CalledProcessError(1, args)


def run_main(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = mg.main(argv)
    return code, buf.getvalue()


mg.gh = fake_gh
code, out = run_main(["7", "--repo", "o/r"])
check(code == 0 and "FAIL" not in out and out.count("PASS") == 8, "all criteria met -> exit 0")
PR["body"] = "no lines"
code, out = run_main(["7", "--repo", "o/r"])
check(code == 1 and "Worst case:" in out, "missing body line -> exit 1")
code, out = run_main(["8", "--repo", "o/r"])
check(code == 2 and "could not read" in out, "gh failure -> exit 2")

# the real gh wrapper parses JSON and tolerates empty output
real = importlib.util.module_from_spec(spec)
spec.loader.exec_module(real)
orig_run = subprocess.run
try:
    subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout='{"x": 1}')
    check(real.gh(["api", "x"]) == {"x": 1}, "gh() parses JSON stdout")
    subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="")
    check(real.gh(["api", "x"]) is None, "gh() returns None on empty stdout")
finally:
    subprocess.run = orig_run

if failures:
    raise SystemExit("%d failure(s)" % len(failures))
print("all merge-gate checks passed")
