#!/usr/bin/env python3
"""Publish GitHub's merge verdict for a main pull request as the label `ready-to-queue`.

A reader that sees pull request events and labels, but not merge state, learns from the
label that a pull request can be merged into main now. The label is present exactly
while all of these hold: the base is main, the pull request is open and not a draft, its
review decision is APPROVED, GitHub's merge state is CLEAN, and it does not carry the
label `hold`. Review threads are not part of it: main's rule does not require them
resolved, and GitHub starts no workflow when one is resolved, so a reader that cares
reads them itself. main has no merge queue, so none is asked about; the label keeps the
name it has wherever a queue exists, so one reader handles every repository.

The label says "confirmed ready" and is the state to read. A reader that is woken by new
comments, not by labels, gets one too: while a pull request is ready it carries exactly
one comment by this workflow naming the head and base commits of the verdict, posted new
(never edited) and before the label goes on. Each run that finds it ready checks that the
comment is there, so a run that stopped half way is completed by the next. The comment is
deleted, without a word, before the label comes off.

Run by .github/workflows/ready-to-queue-label.yml on the Actions event that may have
changed one of those facts: `targets` names the event's pull requests and writes nothing,
`reconcile` sets the label of one ($PR_NUMBER), in a job of that pull request's own
concurrency group, so no two runs write for one pull request at once. It reads
GITHUB_TOKEN, GITHUB_REPOSITORY, GITHUB_EVENT_NAME and GITHUB_EVENT_PATH, and it only
calls the GitHub API: no pull request code is read.

Each write follows a fresh read: the pull request is read again just before the comment,
the label or their removal is written, and a read that no longer agrees with the plan
starts the plan over.

GitHub computes the merge state lazily, so it is often UNKNOWN just after an event. The
state is read again a few times; if it stays UNKNOWN, readiness is not confirmed and the
label is taken off. A push to the head takes the label off before anything is read.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

READY_LABEL = "ready-to-queue"
HOLD_LABEL = "hold"
BASE = "main"
LABELS = {
    READY_LABEL: ("0e8a16", "Every merge gate passed: this pull request can be merged into main"),
    HOLD_LABEL: ("b60205", "Do not merge this pull request yet"),
}
# Seconds waited before each further read of an UNKNOWN merge state: 59 s in all.
BACKOFF = (2, 4, 8, 15, 30)
# Plans made for one pull request before a state that keeps changing is left to its next event.
ROUNDS = 3
# Start of each comment that announces a verdict of ready.
MARKER = "<!-- ready-to-queue -->"
# The Actions token's own account: a marker in anyone else's comment is not ours.
BOT = "github-actions[bot]"

READY, NOT_READY, UNKNOWN = "ready", "not_ready", "unknown"

QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    ready: label(name: "ready-to-queue") { id }
    hold: label(name: "hold") { id }
    pullRequest(number: $number) {
      number state isDraft baseRefName baseRefOid headRefOid reviewDecision mergeStateStatus
      labels(first: 100) { nodes { name } }
    }
  }
}
"""

LABELLED = """
query($owner: String!, $repo: String!) {
  repository(owner: $owner, name: $repo) {
    label(name: "ready-to-queue") { pullRequests(states: OPEN, first: 100) { nodes { number } } }
  }
}
"""


def decide(pr):
    """(READY | NOT_READY | UNKNOWN, reason) for one pull request's facts."""
    if pr.get("base") != BASE:
        return NOT_READY, f"base is {pr.get('base')}, not {BASE}"
    if pr.get("state") != "OPEN":
        return NOT_READY, f"state is {pr.get('state')}"
    if pr.get("draft"):
        return NOT_READY, "draft"
    if HOLD_LABEL in pr.get("labels", ()):
        return NOT_READY, f"carries the label {HOLD_LABEL}"
    if pr.get("review_decision") != "APPROVED":
        return NOT_READY, f"review decision is {pr.get('review_decision')}"
    merge_state = pr.get("merge_state")
    # Asked last: a pull request that fails an earlier test is not ready whatever this says.
    if merge_state in (None, "UNKNOWN"):
        return UNKNOWN, "merge state is UNKNOWN"
    if merge_state != "CLEAN":
        return NOT_READY, f"merge state is {merge_state}"
    return READY, "every gate passed"


def change(verdict, labels):
    """'add', 'remove' or None: what the verdict asks of the label."""
    has = READY_LABEL in labels
    if verdict == READY:
        return None if has else "add"
    # UNKNOWN too: the label means confirmed ready, so it does not outlive the confirmation.
    return "remove" if has else None


class GitHub:
    """The few GitHub API calls this needs, for one repository."""

    def __init__(self, token, repository, api_url="https://api.github.com", opener=urllib.request.urlopen):
        self.owner, self.repo = repository.split("/", 1)
        self._token, self._api, self._open = token, api_url.rstrip("/"), opener

    def call(self, method, path, body=None):
        """(status, parsed JSON or None). A 4xx answer is returned, not raised."""
        request = urllib.request.Request(
            self._api + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self._token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with self._open(request, timeout=30) as response:
                raw, status = response.read(), response.status
        except urllib.error.HTTPError as error:
            if error.code >= 500:
                raise
            with error:
                raw, status = error.read(), error.code
        return status, (json.loads(raw) if raw else None)

    def rest(self, method, path, body=None, allow=()):
        status, data = self.call(method, f"/repos/{self.owner}/{self.repo}{path}", body)
        if status >= 400 and status not in allow:
            raise RuntimeError(f"GitHub answered {status} to {method} {path}: {json.dumps(data)[:300]}")
        return status, data

    def pull_request(self, number):
        """(facts for decide(), names of the two labels the repository lacks); (None, ...) when there is no such PR."""
        status, data = self.call("POST", "/graphql", {"query": QUERY, "variables": {
            "owner": self.owner, "repo": self.repo, "number": number}})
        repository = ((data or {}).get("data") or {}).get("repository")
        if status >= 400 or not repository:
            raise RuntimeError(f"GitHub answered {status} to the pull request query: {json.dumps(data)[:300]}")
        missing = [name for name, alias in ((READY_LABEL, "ready"), (HOLD_LABEL, "hold"))
                   if not repository.get(alias)]
        node = repository.get("pullRequest")
        if not node:
            return None, missing
        return {
            "number": node["number"],
            "base": node["baseRefName"],
            "head_sha": node["headRefOid"],
            "base_sha": node["baseRefOid"],
            "state": node["state"],
            "draft": node["isDraft"],
            "review_decision": node["reviewDecision"],
            "merge_state": node["mergeStateStatus"],
            "labels": [label["name"] for label in node["labels"]["nodes"]],
        }, missing

    def create_label(self, name):
        color, description = LABELS[name]
        # 422: the label is there already (another run made it first).
        self.rest("POST", "/labels", {"name": name, "color": color, "description": description}, allow=(422,))

    def add_label(self, number):
        self.rest("POST", f"/issues/{number}/labels", {"labels": [READY_LABEL]})

    def remove_label(self, number):
        # 404: the label is off already.
        self.rest("DELETE", f"/issues/{number}/labels/{READY_LABEL}", allow=(404,))

    def own_announcements(self, number):
        """(id, body) of each comment on this pull request that this workflow's token wrote to announce ready."""
        found, page = [], 1
        while True:
            _, comments = self.rest("GET", f"/issues/{number}/comments?per_page=100&page={page}")
            found += [(comment["id"], comment["body"]) for comment in comments
                      if (comment.get("user") or {}).get("login") == BOT
                      and (comment.get("user") or {}).get("type") == "Bot"
                      and (comment.get("body") or "").startswith(MARKER)]
            if len(comments) < 100:
                return found
            page += 1

    def announce(self, number, head_sha, base_sha):
        """Leave exactly one announcement, for these commits; True when a new comment was posted."""
        body = f"{MARKER} Ready to queue at head {head_sha} on base {base_sha}."
        earlier = self.own_announcements(number)
        current = next((comment for comment, text in earlier if text == body), None)
        if current is None:
            self.rest("POST", f"/issues/{number}/comments", {"body": body})
        for comment, _ in earlier:
            if comment != current:
                # 404: someone deleted it meanwhile.
                self.rest("DELETE", f"/issues/comments/{comment}", allow=(404,))
        return current is None

    def retract(self, number):
        """Delete this workflow's announcements on the pull request."""
        for comment, _ in self.own_announcements(number):
            self.rest("DELETE", f"/issues/comments/{comment}", allow=(404,))

    def open_pulls_at(self, sha):
        _, pulls = self.rest("GET", f"/commits/{sha}/pulls?per_page=100")
        return [pull["number"] for pull in pulls
                if pull.get("state") == "open" and (pull.get("head") or {}).get("sha") == sha]

    def labelled_pulls(self):
        status, data = self.call("POST", "/graphql", {"query": LABELLED, "variables": {
            "owner": self.owner, "repo": self.repo}})
        repository = ((data or {}).get("data") or {}).get("repository")
        if status >= 400 or not repository:
            raise RuntimeError(f"GitHub answered {status} to the labelled pull requests query: {json.dumps(data)[:300]}")
        return [node["number"] for node in ((repository.get("label") or {}).get("pullRequests") or {}).get("nodes", [])]


def targets(event_name, event, github):
    """The pull request numbers one Actions event may have changed the verdict of."""
    event = event or {}
    if event_name == "workflow_dispatch":
        number = str((event.get("inputs") or {}).get("pr") or "")
        return [int(number)] if number.isdigit() else []
    if event_name in ("workflow_run", "status"):
        # A commit status (a check that is not a workflow) names its commit and nothing else.
        run = event.get("workflow_run") or {}
        numbers = {pull["number"] for pull in run.get("pull_requests") or [] if type(pull.get("number")) is int}
        sha = run.get("head_sha") if event_name == "workflow_run" else event.get("sha")
        # The payload lists no pull request for a fork's head; the commit's own listing does.
        if isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha):
            numbers.update(github.open_pulls_at(sha))
        return sorted(numbers)
    if event_name == "push":
        # A push to the base can leave a labelled pull request in conflict; nothing else tells it.
        return sorted(github.labelled_pulls())
    number = (event.get("pull_request") or {}).get("number")
    return [number] if type(number) is int else []


def settle(github, number, sleep, backoff):
    """(facts, missing labels, verdict, reason), reading an UNKNOWN merge state again; facts None when there is no such PR."""
    for wait in (0,) + tuple(backoff):
        if wait:
            sleep(wait)
        pr, missing = github.pull_request(number)
        if pr is None:
            return None, missing, NOT_READY, "no such pull request"
        verdict, reason = decide(pr)
        if verdict != UNKNOWN:
            break
    return pr, missing, verdict, reason


def reconcile(github, number, sleep=time.sleep, backoff=BACKOFF, say=print, new_head=False):
    """Bring one pull request's label in line with its verdict; returns (verdict, change made)."""
    if new_head:
        # The label described the head before this push: it goes before the new one is judged.
        github.retract(number)
        github.remove_label(number)
        say(f"#{number}: the head moved; label taken off before the new head is read")

    def view(pr):
        # After the removal above, a read that still lists the label is stale.
        has = READY_LABEL in pr["labels"] and not new_head
        return decide(pr)[0], has, pr["head_sha"], pr["base_sha"]

    def still(pr):
        """True when a read made now gives the plan the same facts it was made from."""
        fresh, _ = github.pull_request(number)
        return fresh is not None and view(fresh) == view(pr)

    announced = False
    for _ in range(ROUNDS):
        pr, missing, verdict, reason = settle(github, number, sleep, backoff)
        if pr is None:
            say(f"#{number}: no such pull request")
            return NOT_READY, None
        for name in missing:
            github.create_label(name)
        action = change(verdict, [READY_LABEL] if view(pr)[1] else [])
        if verdict == READY:
            if not still(pr):
                continue
            # Checked on every ready run, label or no label, and written first: a run that
            # stopped between the two writes is completed by the next one.
            github.announce(number, pr["head_sha"], pr["base_sha"])
            announced = True
            if action == "add":
                if not still(pr):
                    continue
                github.add_label(number)
        elif action == "remove" or announced:
            if not still(pr):
                continue
            # The announcement goes first, so a label is never left without one being due.
            github.retract(number)
            if action == "remove":
                github.remove_label(number)
        did = {"add": "label added", "remove": "label removed", None: "label unchanged"}[action]
        say(f"#{number}: {verdict} ({reason}); {did}")
        return verdict, action
    say(f"#{number}: its state changed between every read and write; left to its next event")
    return UNKNOWN, None


def main(argv=None, environ=None, github=None, sleep=time.sleep, say=print):
    argv = sys.argv[1:] if argv is None else argv
    environ = os.environ if environ is None else environ
    with open(environ["GITHUB_EVENT_PATH"], encoding="utf-8") as handle:
        event = json.load(handle)
    github = github or GitHub(environ["GITHUB_TOKEN"], environ["GITHUB_REPOSITORY"],
                              environ.get("GITHUB_API_URL", "https://api.github.com"))
    if argv == ["targets"]:
        numbers = targets(environ["GITHUB_EVENT_NAME"], event, github)
        with open(environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
            handle.write(f"prs={json.dumps(numbers)}\n")
        say(f"pull requests to look at: {numbers or 'none'}")
        return 0
    if argv == ["reconcile"] and environ.get("PR_NUMBER", "").isdigit():
        number = int(environ["PR_NUMBER"])
        new_head = (environ["GITHUB_EVENT_NAME"] == "pull_request_target" and event.get("action") == "synchronize"
                    and (event.get("pull_request") or {}).get("number") == number)
        reconcile(github, number, sleep=sleep, say=say, new_head=new_head)
        return 0
    say("usage: ready_to_queue_label.py targets | reconcile (with PR_NUMBER)")
    return 2


if __name__ == "__main__":
    sys.exit(main())
