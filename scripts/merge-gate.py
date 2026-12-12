#!/usr/bin/env python3
"""Check a PR against the merge criteria in CONTRIBUTING.md ("Merge criteria").

Usage: python3 scripts/merge-gate.py <PR> [--repo owner/name]
Read-only: every call is a `gh` read. Prints PASS / FAIL / UNKNOWN per check
and exits 0 only when no check FAILs (UNKNOWN and WARN are reported, not failed;
exit 2 when the PR cannot be read).
"""
import argparse
import base64
import fnmatch
import json
import re
import statistics
import subprocess
import sys
from datetime import datetime
from typing import Dict, List, Optional, Tuple

PASS, FAIL, UNKNOWN, WARN = "PASS", "FAIL", "UNKNOWN", "WARN"
CI_SLOWDOWN_LIMIT = 0.10
CI_WALLCLOCK_TARGET_S = 300
BASELINE_RUNS = 5
BODY_LINES = ("Benefit:", "Worst case:")

Result = Tuple[str, str]


def gh(args: List[str]):
    out = subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout
    return json.loads(out) if out.strip() else None


def check_mergeable(pr: dict) -> Result:
    state = pr.get("mergeable") or "UNKNOWN"
    return (PASS if state == "MERGEABLE" else FAIL), "mergeable=" + state


def required_contexts(rules: list) -> List[Tuple[str, Optional[int]]]:
    found = []
    for rule in rules or []:
        if rule.get("type") == "required_status_checks":
            for check in (rule.get("parameters") or {}).get("required_status_checks", []):
                found.append((check["context"], check.get("integration_id")))
    return found


def check_required(required: List[Tuple[str, Optional[int]]], rollup: list,
                   check_runs: Optional[list] = None) -> Result:
    if not required:
        return UNKNOWN, "no required status checks read from the ruleset"
    green = {(i.get("name") or i.get("context")) for i in rollup or []
             if (i.get("conclusion") or i.get("state")) == "SUCCESS"}
    missing, unknown = [], []
    for name, app_id in required:
        if app_id is None:
            ok = name in green
        else:
            runs = [c for c in check_runs or [] if c.get("name") == name]
            ok = any(c.get("conclusion") == "success" and (c.get("app") or {}).get("id") == app_id
                     for c in runs)
            if not ok and name in green and (check_runs is None or not runs
                                              or any(not (c.get("app") or {}).get("id") for c in runs)):
                unknown.append(name)
                continue
        if not ok:
            missing.append(name)
    if missing:
        return FAIL, "not green on head: " + ", ".join(missing)
    if unknown:
        return UNKNOWN, "reporting app not verifiable for: " + ", ".join(unknown)
    return PASS, "%d required checks green" % len(required)


def parse_codeowners(text: str) -> List[Tuple[str, List[str]]]:
    rules = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            parts = line.split()
            rules.append((parts[0], [o.lstrip("@").lower() for o in parts[1:]]))
    return rules


def _matches(pattern: str, path: str) -> bool:
    if pattern == "*":
        return True
    anchored = pattern.startswith("/")
    pat = pattern.lstrip("/")
    if pat.endswith("/"):
        return path.startswith(pat) if anchored else ("/" + path).find("/" + pat) >= 0
    if anchored or "/" in pat:
        return fnmatch.fnmatch(path, pat) or path.startswith(pat + "/")
    return fnmatch.fnmatch(path.rsplit("/", 1)[-1], pat)


def owners_for(path: str, rules: List[Tuple[str, List[str]]]) -> List[str]:
    owners: List[str] = []
    for pattern, names in rules:
        if _matches(pattern, path):
            owners = names
    return owners


def head_approvers(reviews: list, head: str, author: str) -> set:
    latest: Dict[str, dict] = {}
    for review in reviews or []:
        if review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[(review.get("user") or {}).get("login", "").lower()] = review
    return {login for login, r in latest.items()
            if r["state"] == "APPROVED" and r.get("commit_id") == head and login != author.lower()}


def check_approval(reviews: list, head: str, author: str, files: List[str],
                   codeowners: List[Tuple[str, List[str]]]) -> Result:
    approvers = head_approvers(reviews, head, author)
    if not approvers:
        return FAIL, "no approval on the current head " + head[:8]
    uncovered = [f for f in files if not approvers & set(owners_for(f, codeowners))]
    if uncovered:
        return FAIL, "no code-owner approval on head for: " + ", ".join(uncovered[:5])
    return PASS, "approved on head by " + ", ".join(sorted(approvers))


def _ts(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")


def run_seconds(run: dict) -> float:
    return (_ts(run["updatedAt"]) - _ts(run["startedAt"])).total_seconds()


def required_workflows(required: List[Tuple[str, Optional[int]]], rollup: list) -> set:
    names = {name for name, _ in required}
    return {i["workflowName"] for i in rollup or [] if i.get("workflowName") and i.get("name") in names}


def check_ci_wallclock(workflows: set, rollup: list) -> Result:
    jobs = [i for i in rollup or [] if i.get("workflowName") in workflows
            and i.get("conclusion") != "SKIPPED"]
    if not jobs or any(not (j.get("startedAt") and j.get("completedAt")) for j in jobs):
        return UNKNOWN, "required workflows have not all finished on head"
    seconds = (max(_ts(j["completedAt"]) for j in jobs)
               - min(_ts(j["startedAt"]) for j in jobs)).total_seconds()
    detail = "%ds across %s (target %ds)" % (seconds, ", ".join(sorted(workflows)), CI_WALLCLOCK_TARGET_S)
    return (WARN if seconds > CI_WALLCLOCK_TARGET_S else PASS), detail


def check_ci_time(workflows: set, head_runs: list, baselines: Dict[str, list]) -> Result:
    latest: Dict[str, dict] = {}
    for run in head_runs or []:
        if run.get("conclusion") == "success":
            latest.setdefault(run["workflowName"], run)
    missing = [w for w in sorted(workflows) if w not in latest or not baselines.get(w)]
    if missing or not workflows:
        return UNKNOWN, "no head run or main baseline for: " + (", ".join(missing) or "any required workflow")
    pr_total = sum(run_seconds(latest[w]) for w in workflows)
    base_total = sum(statistics.median(run_seconds(r) for r in baselines[w]) for w in workflows)
    detail = "head %ds vs main median %ds" % (pr_total, base_total)
    if pr_total > base_total * (1 + CI_SLOWDOWN_LIMIT):
        return FAIL, detail + " (more than %d%% slower)" % (CI_SLOWDOWN_LIMIT * 100)
    return PASS, detail


def check_flaky(head_runs: list, check_runs: Optional[list]) -> Result:
    if not head_runs or check_runs is None:
        return UNKNOWN, "no workflow or check runs on head"
    workflow = {r.get("databaseId"): r["workflowName"] for r in head_runs}
    failed, flaky = set(), set()
    for c in sorted(check_runs, key=lambda c: c.get("started_at") or ""):
        match = re.search(r"/actions/runs/(\d+)", c.get("details_url") or "")
        if not match or int(match.group(1)) not in workflow:
            continue
        key = (int(match.group(1)), c["name"])
        if c.get("conclusion") == "failure":
            failed.add(key)
        elif c.get("conclusion") == "success" and key in failed:
            flaky.add("%s / %s" % (workflow[key[0]], key[1]))
    if flaky:
        return FAIL, "failed then passed on rerun: " + ", ".join(sorted(flaky))
    return PASS, "no failure before a pass"


def check_body(body: str) -> List[Tuple[str, Result]]:
    lines = [ln.strip().lstrip("-*> ").replace("**", "") for ln in (body or "").splitlines()]
    out = []
    for label in BODY_LINES:
        found = any(ln.startswith(label) and ln[len(label):].strip() for ln in lines)
        out.append((label[:-1].lower(), (PASS, "line present") if found
                    else (FAIL, "PR body has no '%s' line" % label)))
    return out


def gather(pr_number: str, repo: str) -> List[Tuple[str, Result]]:
    pr = gh(["pr", "view", pr_number, "--repo", repo, "--json",
             "headRefOid,mergeable,body,author,statusCheckRollup,baseRefName,number"])
    head = pr["headRefOid"]
    base = pr["baseRefName"]
    rules = gh(["api", "repos/%s/rules/branches/%s" % (repo, base)])
    reviews = gh(["api", "--paginate", "--slurp", "repos/%s/pulls/%s/reviews" % (repo, pr["number"])])
    reviews = [r for page in reviews for r in page]
    pages = gh(["api", "--paginate", "--slurp", "repos/%s/pulls/%s/files?per_page=100" % (repo, pr["number"])])
    files = [f["filename"] for page in pages or [] for f in page]
    owners_file = gh(["api", "repos/%s/contents/.github/CODEOWNERS?ref=%s" % (repo, base)])
    codeowners = parse_codeowners(base64.b64decode(owners_file["content"]).decode())
    head_runs = gh(["run", "list", "--repo", repo, "--commit", head, "--json",
                    "workflowName,conclusion,startedAt,updatedAt,databaseId"])
    pages = gh(["api", "--paginate", "--slurp",
                "repos/%s/commits/%s/check-runs?filter=all&per_page=100" % (repo, head)])
    check_runs = [c for page in pages or [] for c in page.get("check_runs", [])] if pages else None
    required = required_contexts(rules)
    rollup = pr.get("statusCheckRollup")
    workflows = required_workflows(required, rollup)
    baselines = {}
    for name in workflows:
        baselines[name] = gh(["run", "list", "--repo", repo, "--branch", base, "--workflow", name,
                              "--status", "success", "--limit", str(BASELINE_RUNS),
                              "--json", "startedAt,updatedAt"])
    return [
        ("mergeable", check_mergeable(pr)),
        ("required checks", check_required(required, rollup, check_runs)),
        ("code-owner approval", check_approval(reviews, head, pr["author"]["login"], files, codeowners)),
        ("ci wall-clock", check_ci_wallclock(workflows, rollup)),
        ("ci vs main", check_ci_time(workflows, head_runs, baselines)),
        ("no flaky test", check_flaky(head_runs, check_runs)),
    ] + check_body(pr.get("body"))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pr")
    parser.add_argument("--repo", default="sonichi/sutando")
    args = parser.parse_args(argv)
    try:
        results = gather(args.pr, args.repo)
    except (subprocess.CalledProcessError, KeyError, ValueError, OSError) as exc:
        print("FAIL  could not read the PR: %s" % exc)
        return 2
    for name, (status, detail) in results:
        print("%-7s %-20s %s" % (status, name, detail))
    return 1 if any(status == FAIL for _, (status, _) in results) else 0


if __name__ == "__main__":
    sys.exit(main())
