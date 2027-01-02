#!/usr/bin/env python3
"""scripts/ready_to_queue_label.py: the label `ready-to-queue` follows GitHub's own merge
verdict for a main pull request, and .github/workflows/ready-to-queue-label.yml wakes it on
every event that can change that verdict without ever running pull request code.

Run: python3 tests/ready-to-queue-label.test.py (needs PyYAML)"""
from __future__ import annotations

import importlib.util
import io
import json
import re
import tempfile
import unittest
import urllib.error
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ready_to_queue_label", ROOT / "scripts/ready_to_queue_label.py")
label = importlib.util.module_from_spec(spec)
spec.loader.exec_module(label)

WORKFLOW = ROOT / ".github/workflows/ready-to-queue-label.yml"
SHA = "a" * 40
BASE_SHA = "b" * 40


class Expr:
    """The subset of GitHub expression syntax the workflow's conditions use: ||, &&, !, ==,
    !=, parentheses, 'strings', context paths with `.*.` filters, and startsWith,
    contains and toJSON. String comparison is case-insensitive, as on GitHub."""
    TOKEN = re.compile(r"\s*(\|\||&&|==|!=|!|\(|\)|,|'(?:[^']|'')*'|[A-Za-z_][\w.*-]*)")

    def __init__(self, text, context):
        self.tokens, pos = [], 0
        text = text.strip()
        while pos < len(text):
            m = self.TOKEN.match(text, pos)
            if not m:
                raise ValueError(f'cannot parse at {text[pos:pos + 20]!r}')
            self.tokens.append(m.group(1))
            pos = m.end()
        self.i, self.context = 0, context

    def value(self):
        result = self.disjunction()
        if self.i != len(self.tokens):
            raise ValueError(f'trailing tokens {self.tokens[self.i:]}')
        return result

    def take(self, token=None):
        t = self.tokens[self.i]
        if token is not None and t != token:
            raise ValueError(f'expected {token}, got {t}')
        self.i += 1
        return t

    def peek(self):
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def disjunction(self):
        left = self.conjunction()
        while self.peek() == '||':
            self.take()
            right = self.conjunction()
            left = left if truthy(left) else right
        return left

    def conjunction(self):
        left = self.comparison()
        while self.peek() == '&&':
            self.take()
            right = self.comparison()
            left = right if truthy(left) else left
        return left

    def comparison(self):
        left = self.unary()
        while self.peek() in ('==', '!='):
            op = self.take()
            right = self.unary()
            equal = fold(left) == fold(right)
            left = equal if op == '==' else not equal
        return left

    def unary(self):
        if self.peek() == '!':
            self.take()
            return not truthy(self.unary())
        if self.peek() == '(':
            self.take()
            inner = self.disjunction()
            self.take(')')
            return inner
        t = self.take()
        if t.startswith("'"):
            return t[1:-1].replace("''", "'")
        if t in ('true', 'false'):
            return t == 'true'
        if self.peek() == '(':
            self.take()
            args = [self.disjunction()]
            while self.peek() == ',':
                self.take()
                args.append(self.disjunction())
            self.take(')')
            return call(t, args)
        return lookup(self.context, t)


def truthy(v):
    return v not in (None, False, '', 0)


def fold(v):
    return v.lower() if isinstance(v, str) else v


def call(name, args):
    if name == 'startsWith':
        return isinstance(args[0], str) and fold(args[0]).startswith(fold(args[1]))
    if name == 'contains':
        hay, needle = args
        if isinstance(hay, list):
            return any(fold(x) == fold(needle) for x in hay)
        return isinstance(hay, str) and fold(needle) in fold(hay)
    if name == 'toJSON':
        return json.dumps(args[0], indent=2)
    raise ValueError(f'unsupported function {name}')


def lookup(context, path):
    values, filtered = [context], False
    for part in path.split('.'):
        if part == '*':
            values = [x for v in values if isinstance(v, list) for x in v]
            filtered = True
        else:
            values = [v.get(part) if isinstance(v, dict) else None for v in values]
    return values if filtered else values[0]


def facts(**changes):
    pr = {"number": 7, "base": "main", "state": "OPEN", "draft": False, "review_decision": "APPROVED",
          "merge_state": "CLEAN", "labels": [], "head_sha": SHA, "base_sha": BASE_SHA}
    pr.update(changes)
    return pr


class Decide(unittest.TestCase):
    def test_ready_only_when_every_gate_passed(self):
        self.assertEqual(label.decide(facts()), (label.READY, "every gate passed"))
        self.assertEqual(label.decide(facts(labels=["bug", label.READY_LABEL]))[0], label.READY)

    def test_each_reason_not_to_be_ready(self):
        cases = [
            ("another base", {"base": "release"}, "base is release"),
            ("a stacked base", {"base": "feat/base"}, "base is feat/base"),
            ("closed", {"state": "CLOSED"}, "state is CLOSED"),
            ("merged", {"state": "MERGED"}, "state is MERGED"),
            ("draft", {"draft": True}, "draft"),
            ("held", {"labels": ["hold"]}, "carries the label hold"),
            ("no review yet", {"review_decision": "REVIEW_REQUIRED"}, "review decision is REVIEW_REQUIRED"),
            ("changes requested", {"review_decision": "CHANGES_REQUESTED"}, "review decision is CHANGES_REQUESTED"),
            ("no review rule", {"review_decision": None}, "review decision is None"),
            ("a required gate is open", {"merge_state": "BLOCKED"}, "merge state is BLOCKED"),
            ("a check failed", {"merge_state": "UNSTABLE"}, "merge state is UNSTABLE"),
            ("conflict", {"merge_state": "DIRTY"}, "merge state is DIRTY"),
            ("behind", {"merge_state": "BEHIND"}, "merge state is BEHIND"),
        ]
        for name, changes, reason in cases:
            with self.subTest(name):
                verdict, said = label.decide(facts(**changes))
                self.assertEqual(verdict, label.NOT_READY)
                self.assertIn(reason, said)

    def test_unknown_merge_state_is_no_verdict(self):
        self.assertEqual(label.decide(facts(merge_state="UNKNOWN"))[0], label.UNKNOWN)
        self.assertEqual(label.decide(facts(merge_state=None))[0], label.UNKNOWN)

    def test_a_failed_gate_needs_no_merge_state(self):
        for changes in ({"base": "release"}, {"draft": True}, {"labels": ["hold"]},
                        {"review_decision": "REVIEW_REQUIRED"}):
            with self.subTest(changes):
                self.assertEqual(label.decide(facts(merge_state="UNKNOWN", **changes))[0], label.NOT_READY)

    def test_another_base_is_never_ready_whatever_else_holds(self):
        self.assertEqual(label.decide(facts(base="release"))[0], label.NOT_READY)

    def test_no_merge_queue_is_asked_about(self):
        self.assertNotIn("mergeQueueEntry", label.QUERY)
        self.assertEqual(label.decide(facts(queued=True))[0], label.READY)

    def test_the_change_each_verdict_asks_for(self):
        on, off = [label.READY_LABEL, "bug"], ["bug"]
        self.assertEqual(label.change(label.READY, off), "add")
        self.assertIsNone(label.change(label.READY, on))
        self.assertEqual(label.change(label.NOT_READY, on), "remove")
        self.assertIsNone(label.change(label.NOT_READY, off))
        # Not confirmed is not ready: the label never outlives the confirmation.
        self.assertEqual(label.change(label.UNKNOWN, on), "remove")
        self.assertIsNone(label.change(label.UNKNOWN, off))

    def test_review_threads_are_not_read(self):
        self.assertNotIn("reviewThreads", label.QUERY)
        self.assertEqual(label.decide(facts(unresolved_threads=3))[0], label.READY)
        self.assertEqual(label.decide(facts(merge_state="BLOCKED"))[0], label.NOT_READY)

    def test_a_check_that_is_running_is_not_ready(self):
        # GitHub's merge state while a required check (BLOCKED) or any other (UNSTABLE) runs.
        for merge_state in ("BLOCKED", "UNSTABLE"):
            with self.subTest(merge_state):
                verdict, said = label.decide(facts(merge_state=merge_state))
                self.assertEqual(verdict, label.NOT_READY)
                self.assertEqual(label.change(verdict, [label.READY_LABEL]), "remove")
                self.assertIsNone(label.change(verdict, []))
        self.assertNotIn("statusCheckRollup", label.QUERY)


class FakeGitHub:
    """Answers pull_request() from a list, one entry per read, and records every write."""

    def __init__(self, reads, missing=(), at_sha=(), labelled=()):
        self.reads, self.missing, self.at_sha, self.labelled = list(reads), list(missing), list(at_sha), list(labelled)
        self.writes, self.read_count = [], 0

    def pull_request(self, number):
        self.read_count += 1
        pr = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        return pr, self.missing

    def create_label(self, name):
        self.writes.append(("create", name))

    def add_label(self, number):
        self.writes.append(("add", number))

    def remove_label(self, number):
        self.writes.append(("remove", number))

    def announce(self, number, head_sha, base_sha):
        self.writes.append(("announce", number, head_sha, base_sha))

    def retract(self, number):
        self.writes.append(("retract", number))

    def open_pulls_at(self, sha):
        return self.at_sha

    def labelled_pulls(self):
        return self.labelled


def run(github, number=7, **kwargs):
    slept, said = [], []
    result = label.reconcile(github, number, sleep=slept.append, say=said.append, **kwargs)
    return result, slept, said


class Reconcile(unittest.TestCase):
    def test_ready_adds_the_label_once(self):
        github = FakeGitHub([facts()])
        result, slept, said = run(github)
        self.assertEqual((result, github.writes, slept),
                         ((label.READY, "add"), [("announce", 7, SHA, BASE_SHA), ("add", 7)], []))
        self.assertEqual(said, ["#7: ready (every gate passed); label added"])
        github = FakeGitHub([facts(labels=[label.READY_LABEL])])
        self.assertEqual(run(github)[0], (label.READY, None))
        # Found still ready: no label write; the announcement is checked all the same.
        self.assertEqual(github.writes, [("announce", 7, SHA, BASE_SHA)])

    def test_not_ready_removes_the_label_and_only_when_it_is_there(self):
        github = FakeGitHub([facts(merge_state="BLOCKED", labels=[label.READY_LABEL])])
        self.assertEqual(run(github)[0], (label.NOT_READY, "remove"))
        self.assertEqual(github.writes, [("retract", 7), ("remove", 7)])
        github = FakeGitHub([facts(merge_state="BLOCKED")])
        self.assertEqual(run(github)[0], (label.NOT_READY, None))
        self.assertEqual(github.writes, [])

    def test_held_and_another_base_and_merged_lose_the_label(self):
        for changes in ({"labels": ["hold", label.READY_LABEL]},
                        {"base": "release", "labels": [label.READY_LABEL]},
                        {"state": "MERGED", "labels": [label.READY_LABEL]}):
            with self.subTest(changes):
                github = FakeGitHub([facts(**changes)])
                self.assertEqual(run(github)[0], (label.NOT_READY, "remove"))

    def test_unknown_is_read_again_until_github_answers(self):
        unknown = facts(merge_state="UNKNOWN")
        github = FakeGitHub([unknown, unknown, facts()])
        result, slept, _ = run(github)
        # Three reads to an answer, then one before each of the two writes.
        self.assertEqual((result, slept, github.read_count), ((label.READY, "add"), [2, 4], 5))

    def test_still_unknown_takes_the_label_off_and_never_puts_it_on(self):
        for labels, action, writes in (([], None, []), ([label.READY_LABEL], "remove", [("retract", 7), ("remove", 7)])):
            with self.subTest(labels):
                github = FakeGitHub([facts(merge_state="UNKNOWN", labels=labels)])
                result, slept, said = run(github)
                self.assertEqual(result, (label.UNKNOWN, action))
                self.assertEqual(github.writes, writes)
                self.assertEqual(slept, list(label.BACKOFF))
                self.assertEqual(github.read_count, len(label.BACKOFF) + 1 + bool(writes))
                self.assertIn("unknown", said[0])
        self.assertLessEqual(sum(label.BACKOFF), 60)

    def test_a_check_running_again_takes_the_label_and_its_announcement_off(self):
        for merge_state in ("BLOCKED", "UNSTABLE"):
            with self.subTest(merge_state):
                github = FakeGitHub([facts(labels=[label.READY_LABEL], merge_state=merge_state)])
                self.assertEqual(run(github)[0], (label.NOT_READY, "remove"))
                self.assertEqual(github.writes, [("retract", 7), ("remove", 7)])

    def test_a_running_check_never_gets_the_label_and_its_end_puts_it_on(self):
        github = FakeGitHub([facts(merge_state="BLOCKED")])
        self.assertEqual(run(github)[0], (label.NOT_READY, None))
        self.assertEqual(github.writes, [])
        github = FakeGitHub([facts()])
        self.assertEqual(run(github)[0], (label.READY, "add"))
        self.assertEqual(github.writes, [("announce", 7, SHA, BASE_SHA), ("add", 7)])

    def test_a_push_to_the_head_takes_the_label_off_before_anything_is_read(self):
        class Ordered(FakeGitHub):
            def pull_request(self, number):
                self.writes.append(("read", number))
                return super().pull_request(number)
        github = Ordered([facts(merge_state="BLOCKED")])
        self.assertEqual(run(github, new_head=True)[0], (label.NOT_READY, None))
        self.assertEqual(github.writes[:3], [("retract", 7), ("remove", 7), ("read", 7)])
        self.assertEqual(set(github.writes[3:]), set())
        # A read that still lists the removed label does not stop it being put back for the new head.
        github = Ordered([facts(labels=[label.READY_LABEL])])
        self.assertEqual(run(github, new_head=True)[0], (label.READY, "add"))
        self.assertEqual(github.writes, [("retract", 7), ("remove", 7), ("read", 7), ("read", 7), ("announce", 7, SHA, BASE_SHA),
                                         ("read", 7), ("add", 7)])

    def test_a_missing_label_is_made_and_a_missing_pull_request_is_left(self):
        github = FakeGitHub([facts()], missing=[label.READY_LABEL, label.HOLD_LABEL])
        run(github)
        self.assertEqual(github.writes[:2], [("create", label.READY_LABEL), ("create", label.HOLD_LABEL)])
        self.assertEqual(github.writes[-1], ("add", 7))
        github = FakeGitHub([None], missing=[label.HOLD_LABEL])
        result, _, said = run(github)
        self.assertEqual((result, github.writes, said), ((label.NOT_READY, None), [], ["#7: no such pull request"]))


class Sequence(FakeGitHub):
    """Answers each read from the list in turn (the last one for good) and logs reads among the writes."""

    def pull_request(self, number):
        self.writes.append("read")
        return super().pull_request(number)


class ReadAgainBeforeEachWrite(unittest.TestCase):
    def look(self, *reads, **kwargs):
        github = Sequence(list(reads))
        result, _, said = run(github, **kwargs)
        return result, github.writes, said

    def test_every_write_directly_follows_a_read(self):
        for name, pr in (("turning ready", facts()), ("stops being ready", facts(merge_state="DIRTY", labels=[label.READY_LABEL]))):
            with self.subTest(name):
                _, log, _ = self.look(pr)
                firsts = [i for i, entry in enumerate(log) if entry != "read" and entry[0] in ("announce", "add", "retract")]
                self.assertTrue(firsts)
                for i in firsts:
                    self.assertEqual(log[i - 1], "read", log)

    def test_ready_when_planned_but_not_when_written_writes_nothing(self):
        result, log, _ = self.look(facts(), facts(merge_state="BLOCKED"))
        self.assertEqual((result, log), ((label.NOT_READY, None), ["read", "read", "read"]))

    def test_not_ready_when_planned_but_ready_when_written_keeps_the_label(self):
        on = [label.READY_LABEL]
        result, log, _ = self.look(facts(merge_state="BLOCKED", labels=on), facts(labels=on))
        self.assertEqual(result, (label.READY, None))
        self.assertNotIn(("remove", 7), log)
        self.assertNotIn(("retract", 7), log)
        self.assertEqual(log[-1], ("announce", 7, SHA, BASE_SHA))

    def test_a_head_or_base_that_moved_since_the_plan_is_never_announced(self):
        for moved in ({"head_sha": "d" * 40}, {"base_sha": "c" * 40}):
            with self.subTest(moved):
                result, log, _ = self.look(facts(), facts(**moved))
                want = facts(**moved)
                self.assertEqual(result, (label.READY, "add"))
                self.assertEqual([e for e in log if e != "read"],
                                 [("announce", 7, want["head_sha"], want["base_sha"]), ("add", 7)])

    def test_a_label_another_writer_put_on_meanwhile_is_not_added_twice(self):
        result, log, _ = self.look(facts(), facts(labels=[label.READY_LABEL]))
        self.assertEqual(result, (label.READY, None))
        self.assertNotIn(("add", 7), log)

    def test_announced_but_not_ready_at_the_label_write_takes_the_announcement_back(self):
        result, log, _ = self.look(facts(), facts(), facts(merge_state="BLOCKED"))
        self.assertEqual(result, (label.NOT_READY, None))
        self.assertEqual([e for e in log if e != "read"], [("announce", 7, SHA, BASE_SHA), ("retract", 7)])
        self.assertEqual(log[-2], "read")

    def test_a_pull_request_gone_at_the_write_is_left(self):
        result, log, said = self.look(facts(), None)
        self.assertEqual((result, [e for e in log if e != "read"]), ((label.NOT_READY, None), []))
        self.assertEqual(said, ["#7: no such pull request"])

    def test_a_state_that_changes_at_every_read_is_left_to_its_next_event(self):
        flip = [facts(), facts(merge_state="BLOCKED", labels=[label.READY_LABEL])] * label.ROUNDS
        result, log, said = self.look(*flip, facts())
        self.assertEqual((result, [e for e in log if e != "read"]), ((label.UNKNOWN, None), []))
        self.assertIn("left to its next event", said[-1])


class Targets(unittest.TestCase):
    def test_pull_request_events_name_their_own_pull_request(self):
        github = FakeGitHub([])
        for name in ("pull_request_target", "pull_request_review"):
            self.assertEqual(label.targets(name, {"pull_request": {"number": 9}}, github), [9])
        self.assertEqual(label.targets("pull_request_target", {}, github), [])
        self.assertEqual(label.targets("pull_request_target", None, github), [])

    def test_a_finished_run_maps_to_the_open_pull_requests_at_its_head(self):
        github = FakeGitHub([], at_sha=[12, 3])
        run_event = {"workflow_run": {"head_sha": SHA, "pull_requests": [{"number": 3}, {"number": 5}, {"number": "x"}]}}
        self.assertEqual(label.targets("workflow_run", run_event, github), [3, 5, 12])
        # A fork's run lists no pull request: only the commit's own listing finds it.
        self.assertEqual(label.targets("workflow_run", {"workflow_run": {"head_sha": SHA, "pull_requests": []}}, github), [3, 12])
        self.assertEqual(label.targets("workflow_run", {"workflow_run": {"head_sha": "not a sha"}}, github), [])
        self.assertEqual(label.targets("workflow_run", {}, github), [])

    def test_a_push_looks_again_at_the_labelled_pull_requests_only(self):
        self.assertEqual(label.targets("push", {"ref": "refs/heads/main"}, FakeGitHub([], labelled=[8, 2])), [2, 8])

    def test_a_commit_status_maps_to_the_open_pull_requests_at_its_commit(self):
        github = FakeGitHub([], at_sha=[12, 3])
        self.assertEqual(label.targets("status", {"sha": SHA, "context": "license/cla", "state": "success"}, github), [3, 12])
        # Only the status's own commit is asked about, never a field a run would carry.
        self.assertEqual(label.targets("status", {"workflow_run": {"head_sha": SHA}}, github), [])
        self.assertEqual(label.targets("status", {"sha": "not a sha"}, github), [])

    def test_a_manual_run_takes_its_input(self):
        github = FakeGitHub([])
        self.assertEqual(label.targets("workflow_dispatch", {"inputs": {"pr": "41"}}, github), [41])
        self.assertEqual(label.targets("workflow_dispatch", {"inputs": {"pr": 41}}, github), [41])
        self.assertEqual(label.targets("workflow_dispatch", {"inputs": {"pr": "4; rm"}}, github), [])
        self.assertEqual(label.targets("workflow_dispatch", {}, github), [])


class Response:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self):
        return b"" if self._body is None else json.dumps(self._body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Wire:
    """A urlopen stand-in: answers in order and keeps each request."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, request, timeout):
        self.requests.append((request.get_method(), request.full_url,
                              json.loads(request.data) if request.data else None, dict(request.header_items())))
        status, body = self.answers.pop(0)
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "refused", {}, io.BytesIO(json.dumps(body).encode()))
        return Response(status, body)


def graphql(node=True, ready=True, hold=True, **changes):
    pr = {"number": 7, "state": "OPEN", "isDraft": False, "baseRefName": "main", "reviewDecision": "APPROVED",
          "mergeStateStatus": "CLEAN", "labels": {"nodes": [{"name": "bug"}]},
          "headRefOid": SHA, "baseRefOid": BASE_SHA}
    pr.update(changes)
    return 200, {"data": {"repository": {"ready": {"id": "L1"} if ready else None,
                                         "hold": {"id": "L2"} if hold else None,
                                         "pullRequest": pr if node else None}}}


def client(*answers):
    wire = Wire(*answers)
    return label.GitHub("tok", "acme/app", "https://api.example/", opener=wire), wire


class Api(unittest.TestCase):
    def test_one_query_reads_every_fact_and_both_labels(self):
        github, wire = client(graphql(isDraft=True))
        pr, missing = github.pull_request(7)
        self.assertEqual(pr, {"number": 7, "base": "main", "state": "OPEN", "draft": True,
                              "review_decision": "APPROVED", "merge_state": "CLEAN",
                              "labels": ["bug"], "head_sha": SHA, "base_sha": BASE_SHA})
        self.assertEqual(missing, [])
        method, url, body, headers = wire.requests[0]
        self.assertEqual((method, url), ("POST", "https://api.example/graphql"))
        self.assertEqual(body["variables"], {"owner": "acme", "repo": "app", "number": 7})
        self.assertEqual(headers["Authorization"], "Bearer tok")
        for field in ("reviewDecision", "mergeStateStatus", "headRefOid", "baseRefOid", "baseRefName", "isDraft"):
            self.assertIn(field, body["query"])

    def test_an_announcement_is_a_new_comment_and_only_this_workflows_earlier_ones_go(self):
        bot = {"login": label.BOT, "type": "Bot"}
        first_page = [{"id": n, "body": "chat", "user": {"login": "someone", "type": "User"}} for n in range(97)] + [
            {"id": 501, "body": label.MARKER + " Ready to queue at head old on base old.", "user": bot},
            {"id": 502, "body": ready_at(SHA), "user": {"login": "mallory", "type": "User"}},
            {"id": 503, "body": ready_at(SHA), "user": {"login": label.BOT, "type": "User"}}]
        second_page = [{"id": 504, "body": "tests passed", "user": bot}, {"id": 505, "body": None, "user": None},
                       {"id": 506, "body": label.MARKER + " older", "user": bot}]
        github, wire = client((200, first_page), (200, second_page), (201, {}), (204, None), (404, {}))
        self.assertIs(github.announce(7, SHA, BASE_SHA), True)
        self.assertEqual([(m, u.rsplit("/app", 1)[1]) for m, u, _, _ in wire.requests], [
            ("GET", "/issues/7/comments?per_page=100&page=1"), ("GET", "/issues/7/comments?per_page=100&page=2"),
            ("POST", "/issues/7/comments"),
            ("DELETE", "/issues/comments/501"), ("DELETE", "/issues/comments/506")])
        self.assertEqual(wire.requests[2][2], {"body": ready_at(SHA)})

    def test_a_matching_announcement_is_kept_and_only_stale_ones_go(self):
        bot = {"login": label.BOT, "type": "Bot"}
        comments = [{"id": 1, "body": ready_at("c" * 40), "user": bot}, {"id": 2, "body": ready_at(SHA), "user": bot},
                    {"id": 3, "body": ready_at(SHA, "c" * 40), "user": bot}, {"id": 4, "body": ready_at(SHA), "user": bot}]
        github, wire = client((200, comments), (204, None), (204, None), (204, None))
        self.assertIs(github.announce(7, SHA, BASE_SHA), False)
        self.assertEqual([(m, u.rsplit("/", 1)[1]) for m, u, _, _ in wire.requests[1:]],
                         [("DELETE", "1"), ("DELETE", "3"), ("DELETE", "4")])
        github, wire = client((200, comments[1:2]))
        self.assertIs(github.announce(7, SHA, BASE_SHA), False)
        self.assertEqual(len(wire.requests), 1)

    def test_missing_labels_and_a_missing_pull_request_are_reported(self):
        github, _ = client(graphql(ready=False, hold=False))
        self.assertEqual(github.pull_request(7)[1], [label.READY_LABEL, label.HOLD_LABEL])
        github, _ = client(graphql(node=False, hold=False))
        self.assertEqual(github.pull_request(7), (None, [label.HOLD_LABEL]))

    def test_a_refused_query_fails_the_run(self):
        for answer in ((200, {"errors": [{"message": "no"}], "data": None}), (403, {"message": "rate limited"})):
            with self.subTest(answer[0]):
                github, _ = client(answer)
                with self.assertRaisesRegex(RuntimeError, "pull request query"):
                    github.pull_request(7)
        github, _ = client((502, {"message": "bad gateway"}))
        with self.assertRaises(urllib.error.HTTPError) as refused:
            github.pull_request(7)
        refused.exception.close()

    def test_label_writes(self):
        github, wire = client((201, {}), (422, {"message": "already_exists"}), (200, []), (200, []), (404, {}))
        github.create_label(label.READY_LABEL)
        github.create_label(label.HOLD_LABEL)
        github.add_label(7)
        github.remove_label(7)
        github.remove_label(7)
        self.assertEqual([(m, u.removeprefix("https://api.example/repos/acme/app")) for m, u, _, _ in wire.requests], [
            ("POST", "/labels"), ("POST", "/labels"), ("POST", "/issues/7/labels"),
            ("DELETE", "/issues/7/labels/ready-to-queue"), ("DELETE", "/issues/7/labels/ready-to-queue")])
        self.assertEqual(wire.requests[0][2]["name"], "ready-to-queue")
        self.assertEqual(wire.requests[1][2]["name"], "hold")
        self.assertEqual(wire.requests[2][2], {"labels": ["ready-to-queue"]})
        github, _ = client((403, {"message": "Resource not accessible by integration"}))
        with self.assertRaisesRegex(RuntimeError, "403"):
            github.add_label(7)

    def test_listings_keep_open_pull_requests_only(self):
        github, wire = client(
            (200, [{"number": 1, "state": "open", "head": {"sha": SHA}}, {"number": 2, "state": "closed", "head": {"sha": SHA}},
                   {"number": 3, "state": "open", "head": {"sha": "b" * 40}}]),
            (200, {"data": {"repository": {"label": {"pullRequests": {"nodes": [{"number": 4}, {"number": 9}]}}}}}),
            (204, None), (200, {"data": {"repository": {"label": None}}}), (200, {"errors": [{"message": "no"}]}))
        self.assertEqual(github.open_pulls_at(SHA), [1])
        self.assertEqual(github.labelled_pulls(), [4, 9])
        self.assertIn(f"/commits/{SHA}/pulls", wire.requests[0][1])
        self.assertIn('label(name: "ready-to-queue")', wire.requests[1][2]["query"])
        self.assertIn("states: OPEN", wire.requests[1][2]["query"])
        self.assertEqual(github.call("DELETE", "/x"), (204, None))
        # No such label yet: no pull request carries it.
        self.assertEqual(github.labelled_pulls(), [])
        with self.assertRaisesRegex(RuntimeError, "labelled pull requests query"):
            github.labelled_pulls()


class Hub:
    """One pull request on an in-memory GitHub, behind the real client: labels and comments as GitHub keeps them."""

    def __init__(self, **changes):
        self.pr = graphql(**changes)[1]["data"]["repository"]["pullRequest"]
        self.pr["labels"] = {"nodes": []}
        self.comments, self.next_id = [], 1
        self.github = label.GitHub("tok", "acme/app", "https://api.example", opener=self)

    def comment(self, body, login=label.BOT, kind="Bot"):
        self.comments.append({"id": self.next_id, "body": body, "user": {"login": login, "type": kind}})
        self.next_id += 1

    def labels(self):
        return [node["name"] for node in self.pr["labels"]["nodes"]]

    def announcements(self):
        return [c["body"] for c in self.comments if c["user"] == {"login": label.BOT, "type": "Bot"}]

    def __call__(self, request, timeout):
        method, path = request.get_method(), request.full_url.removeprefix("https://api.example").split("?")[0]
        body = json.loads(request.data) if request.data else None
        if path == "/graphql":
            return Response(200, {"data": {"repository": {"ready": {"id": "L1"}, "hold": {"id": "L2"}, "pullRequest": self.pr}}})
        path = path.removeprefix("/repos/acme/app")
        if (method, path) == ("POST", "/issues/7/labels"):
            self.pr["labels"]["nodes"].append({"name": body["labels"][0]})
        elif (method, path) == ("DELETE", "/issues/7/labels/ready-to-queue"):
            self.pr["labels"]["nodes"] = [n for n in self.pr["labels"]["nodes"] if n["name"] != "ready-to-queue"]
        elif (method, path) == ("GET", "/issues/7/comments"):
            return Response(200, list(self.comments))
        elif (method, path) == ("POST", "/issues/7/comments"):
            self.comment(body["body"])
        elif method == "DELETE" and path.startswith("/issues/comments/"):
            self.comments = [c for c in self.comments if c["id"] != int(path.rsplit("/", 1)[1])]
        else:
            raise AssertionError(f"unexpected {method} {path}")
        return Response(200, {})

    def look(self, new_head=False):
        return label.reconcile(self.github, 7, sleep=lambda _: None, say=lambda _: None, new_head=new_head)


def ready_at(head, base=BASE_SHA):
    return f"<!-- ready-to-queue --> Ready to queue at head {head} on base {base}."


class Announcements(unittest.TestCase):
    def test_turning_ready_posts_once_and_looking_again_posts_nothing(self):
        hub = Hub()
        self.assertEqual(hub.look(), (label.READY, "add"))
        self.assertEqual((hub.labels(), hub.announcements()), (["ready-to-queue"], [ready_at(SHA)]))
        first = hub.comments[0]["id"]
        for _ in range(3):
            self.assertEqual(hub.look(), (label.READY, None))
        # The same comment, not a rewritten or a second one: nothing was posted, edited or deleted.
        self.assertEqual([c["id"] for c in hub.comments], [first])

    def test_the_comment_is_written_before_the_label(self):
        hub, order = Hub(), []
        inner = hub.__call__

        def spy(request, timeout):
            if request.get_method() == "POST" and "graphql" not in request.full_url:
                order.append(request.full_url.rsplit("/", 1)[1])
            return inner(request, timeout)
        hub.github._open = spy
        hub.look()
        self.assertEqual(order, ["comments", "labels"])

    def test_a_label_without_its_announcement_gets_one_once(self):
        # What a run that stopped between its two writes, or a label put on by hand, leaves behind.
        hub = Hub()
        hub.pr["labels"]["nodes"].append({"name": "ready-to-queue"})
        self.assertEqual(hub.look(), (label.READY, None))
        self.assertEqual(hub.announcements(), [ready_at(SHA)])
        only = hub.comments[0]["id"]
        self.assertEqual(hub.look(), (label.READY, None))
        self.assertEqual([c["id"] for c in hub.comments], [only])

    def test_an_announcement_without_its_label_gets_the_label_and_no_second_comment(self):
        hub = Hub()
        hub.comment(ready_at(SHA))
        self.assertEqual(hub.look(), (label.READY, "add"))
        self.assertEqual((hub.labels(), [c["id"] for c in hub.comments]), (["ready-to-queue"], [1]))

    def test_still_ready_on_a_moved_base_is_announced_for_the_new_base(self):
        hub = Hub()
        hub.look()
        moved = "c" * 40
        hub.pr["baseRefOid"] = moved
        self.assertEqual(hub.look(), (label.READY, None))
        self.assertEqual(hub.announcements(), [ready_at(SHA, moved)])

    def test_a_new_head_takes_the_label_off_and_is_announced_only_when_ready_again(self):
        hub = Hub()
        hub.look()
        new = "d" * 40
        hub.pr.update(headRefOid=new, mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED")
        self.assertEqual(hub.look(new_head=True), (label.NOT_READY, None))
        # Not ready: the label and the old head's announcement are gone, and nothing is said.
        self.assertEqual((hub.labels(), hub.comments), ([], []))
        hub.pr.update(reviewDecision="APPROVED")
        self.assertEqual(hub.look(), (label.NOT_READY, None))
        self.assertEqual(hub.comments, [])
        hub.pr.update(mergeStateStatus="CLEAN")
        self.assertEqual(hub.look(), (label.READY, "add"))
        self.assertEqual((hub.labels(), hub.announcements()), (["ready-to-queue"], [ready_at(new)]))

    def test_ready_again_at_the_same_head_is_a_new_comment(self):
        hub = Hub()
        hub.look()
        first = hub.comments[0]["id"]
        hub.pr["labels"]["nodes"].append({"name": "hold"})
        self.assertEqual(hub.look(), (label.NOT_READY, "remove"))
        self.assertEqual((hub.labels(), hub.comments), (["hold"], []))
        hub.pr["labels"]["nodes"] = []
        self.assertEqual(hub.look(), (label.READY, "add"))
        self.assertEqual(hub.announcements(), [ready_at(SHA)])
        self.assertNotEqual(hub.comments[0]["id"], first)

    def test_a_marker_comment_by_another_author_is_ignored(self):
        hub = Hub()
        hub.comment(ready_at(SHA), login="mallory", kind="User")
        hub.comment(ready_at(SHA), login=label.BOT, kind="User")
        self.assertEqual(hub.look(), (label.READY, "add"))
        # It does not stand in for the announcement: the workflow still posts its own.
        self.assertEqual([c["user"] for c in hub.comments], [
            {"login": "mallory", "type": "User"}, {"login": label.BOT, "type": "User"}, {"login": label.BOT, "type": "Bot"}])
        self.assertEqual(hub.github.own_announcements(7), [(hub.comments[2]["id"], ready_at(SHA))])
        # Nor is it deleted as one when the label comes off.
        hub.pr.update(mergeStateStatus="UNKNOWN")
        self.assertEqual(hub.look(), (label.UNKNOWN, "remove"))
        self.assertEqual([c["user"]["type"] for c in hub.comments], ["User", "User"])
        self.assertEqual(hub.github.own_announcements(7), [])


class Main(unittest.TestCase):
    def environ(self, name, event):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        self.addCleanup(Path(handle.name).unlink)
        with handle:
            json.dump(event, handle)
        return {"GITHUB_EVENT_NAME": name, "GITHUB_EVENT_PATH": handle.name,
                "GITHUB_TOKEN": "tok", "GITHUB_REPOSITORY": "acme/app"}

    def test_targets_names_the_pull_requests_for_the_matrix_and_writes_nothing(self):
        for at_sha, written in (([8, 7], "prs=[7, 8]\n"), ([], "prs=[]\n")):
            with self.subTest(at_sha):
                github = FakeGitHub([facts()], at_sha=at_sha)
                environ = self.environ("workflow_run", {"workflow_run": {"head_sha": SHA}})
                output = tempfile.NamedTemporaryFile("w", delete=False)
                output.close()
                self.addCleanup(Path(output.name).unlink)
                environ["GITHUB_OUTPUT"] = output.name
                self.assertEqual(label.main(["targets"], environ, github, say=lambda _: None), 0)
                self.assertEqual(Path(output.name).read_text(), written)
                self.assertEqual((github.writes, github.read_count), ([], 0))

    def test_reconcile_writes_for_its_one_pull_request(self):
        github = FakeGitHub([facts()], at_sha=[7, 8])
        environ = {**self.environ("workflow_run", {"workflow_run": {"head_sha": SHA}}), "PR_NUMBER": "8"}
        self.assertEqual(label.main(["reconcile"], environ, github, sleep=lambda _: None, say=lambda _: None), 0)
        self.assertEqual([w[:2] for w in github.writes], [("announce", 8), ("add", 8)])

    def test_only_a_push_to_this_head_takes_the_label_off_first(self):
        for action, number, first in (("synchronize", 7, ("retract", 7)), ("opened", 7, ("announce", 7, SHA, BASE_SHA)),
                                      ("synchronize", 9, ("announce", 7, SHA, BASE_SHA))):
            with self.subTest(action=action, number=number):
                github = FakeGitHub([facts()])
                environ = {**self.environ("pull_request_target", {"action": action, "pull_request": {"number": number}}),
                           "PR_NUMBER": "7"}
                label.main(["reconcile"], environ, github, sleep=lambda _: None, say=lambda _: None)
                self.assertEqual(github.writes[0], first)

    def test_anything_else_is_refused_and_the_real_client_is_built_from_the_environment(self):
        said = []
        environ = self.environ("workflow_dispatch", {"inputs": {}})
        for argv, extra in (([], {}), (["reconcile"], {}), (["reconcile"], {"PR_NUMBER": "7; rm"}), (["sweep"], {})):
            with self.subTest(argv=argv, extra=extra):
                self.assertEqual(label.main(argv, {**environ, **extra}, say=said.append), 2)
        self.assertIn("usage", said[0])


def pr_event(action, base="main", **event):
    return {"event_name": "pull_request_target",
            "event": {"action": action, "pull_request": {"number": 7, "base": {"ref": base}}, **event}}


def run_event(event, bases=()):
    return {"event_name": "workflow_run", "event": {"workflow_run": {
        "event": event, "head_sha": SHA, "pull_requests": [{"number": 7, "base": {"ref": base}} for base in bases]}}}


class Workflow(unittest.TestCase):
    def setUp(self):
        self.doc = yaml.safe_load(WORKFLOW.read_text())
        self.on = self.doc.get(True, self.doc.get("on"))
        self.find, self.job = self.doc["jobs"]["targets"], self.doc["jobs"]["label"]

    def test_event_driven_only(self):
        self.assertEqual(set(self.on), {"pull_request_target", "workflow_run", "status", "push", "workflow_dispatch"})
        self.assertEqual(set(self.on["pull_request_target"]["types"]), {
            "opened", "synchronize", "reopened", "closed", "ready_for_review", "converted_to_draft",
            "labeled", "unlabeled", "edited"})
        # No branch filter: a pull request moved from main to another base must lose its label.
        self.assertNotIn("branches", self.on["pull_request_target"])
        self.assertEqual(self.on["workflow_run"]["types"], ["completed"])
        self.assertEqual(self.on["push"], {"branches": ["main"]})
        # A review never starts this file directly: that would run the pull request's copy of it.
        self.assertNotIn("pull_request_review", self.on)

    def test_every_workflow_that_can_run_on_a_main_pull_request_wakes_it(self):
        expected = set()
        for path in sorted((ROOT / ".github/workflows").glob("*.y*ml")):
            doc = yaml.safe_load(path.read_text())
            on = doc.get(True, doc.get("on"))
            if not isinstance(on, dict) or path == WORKFLOW:
                continue
            for trigger in ("pull_request", "pull_request_target", "pull_request_review"):
                branches = (on.get(trigger) or {}).get("branches")
                if trigger in on and (branches is None or "main" in branches):
                    expected.add(doc["name"])
        self.assertEqual(set(self.on["workflow_run"]["workflows"]), expected)
        # Its own end must never start it again.
        self.assertNotIn(self.doc["name"], self.on["workflow_run"]["workflows"])
        # The review wake-up: this workflow runs on every review, can write nothing and runs no code.
        wake = yaml.safe_load((ROOT / ".github/workflows/review-wake.yml").read_text())
        self.assertIn(wake["name"], expected)
        self.assertEqual(wake.get(True, wake.get("on")),
                         {"pull_request_review": {"types": ["submitted", "edited", "dismissed"]}})
        self.assertEqual(wake["permissions"], {})
        steps = [step for job in wake["jobs"].values() for step in job["steps"]]
        self.assertEqual(steps, [{"run": "true"}])
        self.assertFalse(any("permissions" in job for job in wake["jobs"].values()))

    def test_which_events_reach_the_job(self):
        cases = [
            ("main PR opened", pr_event("opened"), True),
            ("main PR pushed", pr_event("synchronize"), True),
            ("PR into another base pushed", pr_event("synchronize", base="release"), False),
            ("hold put on", pr_event("labeled", label={"name": "hold"}), True),
            ("hold taken off", pr_event("unlabeled", label={"name": "hold"}), True),
            ("this workflow's own label put on", pr_event("labeled", label={"name": "ready-to-queue"}), False),
            ("this workflow's own label taken off", pr_event("unlabeled", label={"name": "ready-to-queue"}), False),
            ("another label", pr_event("labeled", label={"name": "bug"}), False),
            ("title edited", pr_event("edited", changes={"title": {"from": "x"}}), False),
            ("base moved off main", pr_event("edited", base="release", changes={"base": {"ref": {"from": "main"}}}), True),
            ("base moved to main", pr_event("edited", changes={"base": {"ref": {"from": "release"}}}), True),
            ("main PR checks finished", run_event("pull_request", ["main"]), True),
            ("main PR reviewed", run_event("pull_request_review", ["main"]), True),
            ("main PR trusted check finished", run_event("pull_request_target", ["main"]), True),
            ("trusted check of a PR into another base finished", run_event("pull_request_target", ["release"]), False),
            ("run started by a comment", run_event("issue_comment"), False),
            ("checks of a PR into another base finished", run_event("pull_request", ["release"]), False),
            ("run listing no PR (fork)", run_event("pull_request"), True),
            ("scheduled run finished", run_event("schedule"), False),
            ("push run finished", run_event("push"), False),
            ("commit status", {"event_name": "status", "event": {"sha": SHA, "context": "license/cla"}}, True),
            ("push to main", {"event_name": "push", "event": {}}, True),
            ("manual", {"event_name": "workflow_dispatch", "event": {"inputs": {"pr": "7"}}}, True),
        ]
        for name, github, reaches in cases:
            with self.subTest(name):
                value = Expr(self.find["if"], {"github": github}).value()
                self.assertIs(truthy(value), reaches)

    def test_every_write_for_a_pull_request_is_made_in_its_own_group(self):
        self.assertEqual(set(self.doc["jobs"]), {"targets", "label"})
        self.assertNotIn("concurrency", self.doc)
        # One job per pull request, whatever the event: a sweep after a push to main and a
        # pull request's own event meet in the same group.
        self.assertEqual(self.job["needs"], "targets")
        self.assertEqual(self.job["strategy"]["matrix"], {"pr": "${{ fromJSON(needs.targets.outputs.prs) }}"})
        self.assertIs(self.job["strategy"]["fail-fast"], False)
        self.assertEqual(self.job["concurrency"],
                         {"group": "ready-to-queue-label-${{ matrix.pr }}", "cancel-in-progress": False})
        self.assertEqual(self.find["outputs"], {"prs": "${{ steps.find.outputs.prs }}"})
        for prs, runs in (("", False), ("[]", False), ("[7]", True), ("[7, 8]", True)):
            with self.subTest(prs):
                value = Expr(self.job["if"], {"needs": {"targets": {"outputs": {"prs": prs}}}}).value()
                self.assertIs(truthy(value), runs)

    def test_only_the_per_pull_request_job_can_write(self):
        self.assertEqual(self.doc["permissions"], {})
        self.assertEqual(self.find["permissions"], {"contents": "read", "pull-requests": "read"})
        self.assertNotIn("concurrency", self.find)
        self.assertEqual(self.job["permissions"], {"contents": "read", "pull-requests": "write"})

    def test_no_pull_request_code_is_checked_out_or_run(self):
        text = WORKFLOW.read_text()
        for candidate in ("pull_request.head", "head_sha }}", "refs/pull", "head_branch"):
            self.assertNotIn(candidate, text.split("jobs:", 1)[1].split("steps:", 1)[1])
        for job, mode in ((self.find, "targets"), (self.job, "reconcile")):
            with self.subTest(mode):
                steps = job["steps"]
                checkout = steps[0]
                self.assertEqual(checkout["with"]["ref"], "${{ github.event.repository.default_branch }}")
                self.assertIs(checkout["with"]["persist-credentials"], False)
                self.assertEqual(checkout["with"]["sparse-checkout"], "scripts/ready_to_queue_label.py")
                for step in steps:
                    if "uses" in step:
                        self.assertRegex(step["uses"], r"^actions/[\w-]+@[0-9a-f]{40}$")
                runs = [step["run"] for step in steps if "run" in step]
                self.assertEqual(len(runs), 1)
                self.assertTrue(runs[0].startswith(f"python3 scripts/ready_to_queue_label.py {mode} "))
                self.assertNotIn("${{", runs[0])
        self.assertEqual(self.job["steps"][-1]["env"]["PR_NUMBER"], "${{ matrix.pr }}")


if __name__ == "__main__":
    unittest.main()
