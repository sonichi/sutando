#!/usr/bin/env python3
"""skills/ready-asks: the review, the release side and the owner are asked at the same time.

The real case runs through the declared hook script and the commands, as an agent's session calls them,
with a fake `gh` on PATH: a finished change is held as a draft, a review was asked and nobody else was.

Run: python3 tests/ready-asks.test.py
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "skills" / "ready-asks"
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(SKILL / "scripts"))

import owner_asks  # noqa: E402
import ready_asks as ra  # noqa: E402

START_REFRESH = ra.start_refresh
RULES = "acme/shop@main:review+release=the-captain+owner+live,acme/shop:review"
KEY = "acme/shop#12"
LINK = "https://github.com/acme/shop/pull/12"
CREATED = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
           "tool_input": {"command": "cd x && gh pr create --draft --title t --body b"},
           "tool_response": {"stdout": LINK + "\n", "stderr": ""}}
STOP = {"hook_event_name": "Stop"}
FAKE_GH = """import json, os, sys
state = json.load(open(os.environ["FAKE_GH"]))
args = sys.argv[1:]
if args[:2] == ["api", "graphql"]:
    number = next(a[2:] for a in args if a.startswith("n="))
    print(json.dumps({"data": {"repository": {"pullRequest": state["view"][number]}}}))
elif args[0] == "api" and "/pulls/" in args[1]:
    print(state["view"][args[1].rsplit("/", 1)[1]]["headRefOid"])
elif "search/issues" in args:
    print(json.dumps({"items": state.get("search", [])}))
elif args[:2] == ["pr", "list"]:
    print(json.dumps(state.get("list", [])))
else:
    print(json.dumps({"status": state["compare"][args[1].split("/compare/")[1].split("?")[0]]}))
"""


def view(**kw):
    """A pull request as GitHub's GraphQL gives it; lists are written without their `nodes`."""
    pr = {"state": "OPEN", "isDraft": False, "labels": [], "reviewRequests": [], "latestReviews": [],
          "timelineItems": [], "baseRefName": "main", "headRefOid": "h1", "reviewDecision": None,
          "author": {"login": "shared"}, "mergeCommit": None, "mergedAt": None, **kw}
    pr["reviewRequests"] = [{"requestedReviewer": x} for x in pr["reviewRequests"]]
    return {k: {"nodes": v} if isinstance(v, list) else v for k, v in pr.items()}


def stamp(ago=0):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def event(kind, ago, **kw):
    return {"__typename": kind, "createdAt": stamp(ago), **kw}


def review(state, who="b", kind="User", ago=5):
    return {"author": {"login": who, "__typename": kind}, "state": state, "submittedAt": stamp(ago)}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.ws = self.dir / "ws"
        (self.ws / "state").mkdir(parents=True)
        gh = self.dir / "bin" / "gh"
        gh.parent.mkdir()
        gh.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        gh.chmod(0o755)
        self.env = {"SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(self.ws), "SUTANDO_INSTANCE_ID": "agent-a",
                    "READY_ASKS": "on", "READY_ASKS_REPOS": RULES, "FAKE_GH": str(self.dir / "gh.json"),
                    "SUTANDO_PY": sys.executable, "TMPDIR": str(self.dir), "PATH": f"{gh.parent}{os.pathsep}{os.environ['PATH']}"}
        patch = mock.patch.dict(os.environ, self.env)
        patch.start()
        self.addCleanup(patch.stop)
        # A turn end must not start a read of its own here; the tests read when they say so.
        spawn = mock.patch.object(ra, "start_refresh")
        self.spawned = spawn.start()
        self.addCleanup(spawn.stop)
        self.github(view(isDraft=True))

    def github(self, pr, **more):
        (self.dir / "gh.json").write_text(json.dumps({"view": {"12": pr}, **more}))

    def read(self, now=None):
        self.assertEqual(ra.refresh(self.ws, max_age=-1, now=now), [])

    def add(self, **facts):
        with ra.changing(self.ws) as record:
            record[KEY] = ra.new_entry(time.time())
        self.github(view(**facts))
        self.read()

    def asked_review(self, ago=0):
        with open(self.ws / "state" / "review-asks.jsonl", "a") as f:
            f.write(json.dumps({"repo": "acme/shop", "pr": 12, "reviewer": "agent-b", "ts": stamp(ago)}) + "\n")

    def asked_owner(self, kind="merge", ago=0, ask_id="q1"):
        owner_asks.record(owner_asks.path(self.ws), ask_id, [("acme/shop", 12, "h1"), ("acme/shop", 13, "h1")],
                          kind=kind, ts=stamp(ago))

    def names(self, text):
        return [line[2:].split(":")[0] for line in text.splitlines() if line.startswith("- ")]

    def missing(self):
        return self.names(ra.turn_end(self.ws))

    def run_cli(self, *args, text=None):
        cmd = ["bash", str(SKILL / "hooks" / "ready-asks-hook.sh")] if args == ("hook",) else \
            [sys.executable, str(SKILL / "scripts" / "ready_asks.py"), *args]
        out = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=60,
                             env=isolated_child_env(**self.env))
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def turn(self):
        out = self.run_cli("hook", text=json.dumps(STOP))
        return json.loads(out)["reason"] if out else ""


class RealCase(Base):
    def test_a_finished_draft_with_only_a_review_asked(self):
        self.run_cli("hook", text=json.dumps(CREATED))
        until = time.time() + 60
        while not (ra.load(self.ws).get(KEY) or {}).get("facts") and time.time() < until:
            time.sleep(0.05)
        self.assertTrue(ra.load(self.ws)[KEY]["facts"]["draft"], "read from GitHub beside the turn")
        self.assertEqual(self.turn(), "", "a draft nobody was asked about is still being built")
        self.asked_review()
        said = self.turn()
        self.assertEqual(self.names(said), ["release", "owner"], "exactly the two that were not asked")
        self.assertIn("the-captain", said)
        self.assertIn(KEY, said)
        self.assertEqual(self.turn(), "", "told once")

        self.run_cli("ask", LINK, "release", "--who", "the-captain", "--link", "$event1")
        self.asked_owner()
        self.assertEqual(self.turn(), "")
        self.assertEqual(self.turn(), "")
        shown = self.run_cli("status")
        self.assertIn(f"{KEY} (open draft) review: asked agent-b", shown)
        self.assertIn("release: asked the-captain", shown)
        self.assertIn("owner: asked the owner", shown)
        self.assertNotIn("NOT ASKED", shown)

    def test_a_change_that_is_live_only_after_a_second_pull_request(self):
        """Merged into a branch that is not live, the owner still waits, and nothing takes it there."""
        merged = view(state="MERGED", baseRefName="dev", mergeCommit={"oid": "m1"}, mergedAt="2026-12-31T10:00:00Z")
        with ra.changing(self.ws) as record:
            record[KEY] = ra.new_entry(time.time())
        self.github(merged, compare={"main...m1": "ahead", "m1...h9": "diverged", "m1...h10": "ahead"})
        self.read()
        self.assertEqual(self.missing(), [], "no ask of the owner depends on this merge")
        row = {"id": "cm-00000001", "status": "due", "trigger": f"pr:{KEY}:merged"}
        store = self.ws / "state" / "commitments.json"
        store.write_text(json.dumps({"commitments": [row]}))
        other = {"url": "https://github.com/acme/shop/pull/9", "headRefOid": "h9", "state": "OPEN", "mergedAt": None}
        self.github(merged, compare={"main...m1": "ahead", "m1...h9": "diverged", "m1...h10": "ahead"}, list=[other])
        self.read()
        self.assertEqual(self.missing(), ["promotion"])
        self.assertEqual(self.missing(), [], "told once")
        takes_it = {**other, "url": "https://github.com/acme/shop/pull/10", "headRefOid": "h10"}
        self.github(merged, compare={"main...m1": "ahead", "m1...h9": "diverged", "m1...h10": "ahead"},
                    list=[other, takes_it])
        self.read()
        self.assertIn("pull/10", ra.status(self.ws))
        with ra.changing(self.ws) as record:
            record[KEY]["facts"]["promoted"] = None
        old = {"html_url": "https://github.com/acme/shop/pull/3", "state": "open", "pull_request": {"merged_at": None}}
        self.github(merged, compare={"main...m1": "ahead"}, search=[old])
        self.read()
        self.assertIn("pull/3", ra.status(self.ws), "an open one is found however old it is")
        store.write_text(json.dumps({"commitments": [{**row, "status": "done"}]}))
        self.assertEqual(ra.status(self.ws), "no open change")

    def test_a_merge_into_the_live_branch_ends_the_record(self):
        self.add(state="MERGED", mergeCommit={"oid": "m1"}, mergedAt="2026-12-31T10:00:00Z")
        self.assertEqual(ra.load(self.ws), {})


class Asks(Base):
    def test_ready_is_read_from_the_work(self):
        cases = {"open": ({}, True), "draft": ({"isDraft": True}, False),
                 "hold": ({"labels": [{"name": "HOLD"}]}, False),
                 "a draft somebody was asked to review": ({"isDraft": True, "reviewRequests": [{"login": "b"}]}, True)}
        for name, (facts, ready) in cases.items():
            with self.subTest(name):
                self.add(**facts)
                self.assertEqual(bool(self.missing()), ready)
        self.add(isDraft=True)
        with ra.changing(self.ws) as record:
            record[KEY]["ready"] = time.time()
        self.assertEqual(self.missing(), ["review", "release", "owner"])

    def test_the_branch_says_which_asks_apply(self):
        self.add(baseRefName="dev")
        self.assertEqual(self.missing(), ["review"], "the owner is not asked about a development branch")
        with mock.patch.dict(os.environ, {"READY_ASKS_REPOS": ""}):
            self.add()
            self.assertEqual(self.missing(), ["review"], "an unknown repository needs a review only")
        for bad in ("acme/shop review", "acme/shop:review+live", "acme/shop@main:review owner"):
            with self.assertRaises(ValueError):
                ra.parse_rules(bad)

    def test_the_settings_shown_survive_a_shell_that_sources_them(self):
        lines = [x for x in (SKILL / "SKILL.md").read_text().splitlines() if x.startswith("READY_ASKS")]
        env = self.dir / "env"
        env.write_text("\n".join(lines).replace("<instance id>", "agent-a") + "\n")
        out = subprocess.run(["bash", "-ec", f'. "{env}"; printf %s "$READY_ASKS_ONLY $READY_ASKS_REPOS"'],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual((out.returncode, out.stderr, out.stdout), (0, "", f"agent-a,core {RULES}"))

    def test_an_unanswered_ask_comes_back_once_per_round(self):
        self.add(baseRefName="dev")
        self.asked_review(ago=29)
        self.assertEqual(self.missing(), [])
        (self.ws / "state" / "review-asks.jsonl").unlink()
        self.asked_review(ago=45)
        said = ra.turn_end(self.ws)
        self.assertIn("agent-b was asked 45 minutes ago and has not answered. Ask again or ask somebody else", said)
        self.assertEqual(self.missing(), [])
        self.asked_review(ago=0)
        self.assertEqual(self.missing(), [], "a new round has started")
        later = time.time() + 1860
        self.read(now=later)
        self.assertEqual(self.names(ra.turn_end(self.ws, now=later)), ["review"])

    def test_the_owner_is_never_asked_again_for_being_slow(self):
        self.add()
        with ra.changing(self.ws) as record:
            record[KEY]["skip"] = {"review": "-", "release": "-"}
        self.asked_owner(ago=9000)
        self.assertEqual(self.missing(), [])

    def test_a_pause_is_answered_with_an_ask_for_an_exception(self):
        self.add()
        self.asked_review()
        self.asked_owner()
        ra.main(["ask", KEY, "release", "--who", "the-captain"])
        self.assertEqual(self.missing(), [])
        ra.main(["answer", KEY, "release", "pause", "--who", "the-captain", "--link", "$e2", "--date", "Monday"])
        self.assertIn("the-captain said it is paused", ra.turn_end(self.ws))
        ra.main(["ask", KEY, "release", "--who", "the-captain", "--link", "$e3"])
        self.assertEqual(self.missing(), [])
        ra.main(["answer", KEY, "release", "no", "--who", "the-captain", "--link", "$e4", "--date", "January 5"])
        self.assertEqual(self.missing(), [], "a no settles it")
        self.assertIn("-> no, date January 5 from the-captain ($e4)", ra.status(self.ws))

    def test_another_question_about_the_change_is_not_the_merge_question(self):
        self.add(isDraft=True)
        self.asked_owner(kind="other")
        self.asked_owner(kind="")
        self.assertEqual(self.missing(), [], "still a draft nobody was asked to review or merge")
        self.add()
        self.assertEqual(self.missing(), ["review", "release", "owner"])

    def test_a_hold_or_draft_newer_than_the_last_ask_wins_until_ready(self):
        held = {"labels": [{"name": "HOLD"}]}
        label = {"label": {"name": "hold"}}
        for name, facts, kind, more in (("hold", held, "LabeledEvent", label),
                                        ("draft", {"isDraft": True}, "ConvertToDraftEvent", {})):
            with self.subTest(name):
                (self.ws / "state" / "review-asks.jsonl").unlink(missing_ok=True)
                self.asked_review(ago=10)
                self.add(**facts, timelineItems=[event(kind, 20, **more)])
                self.assertEqual(self.missing(), ["release", "owner"], "it was held already when they were asked")
                self.add(**facts, timelineItems=[event(kind, 20, **more), event(kind, 5, **more)])
                self.assertEqual(self.missing(), [])
                self.assertIn("still being built", ra.status(self.ws))
                ra.main(["ready", KEY])
                self.assertEqual(self.missing(), ["release", "owner"])
        self.add(isDraft=True, reviewRequests=[{"login": "b"}], timelineItems=[
            event("ReviewRequestedEvent", 20, requestedReviewer={"login": "b"}), event("ConvertToDraftEvent", 5)])
        (self.ws / "state" / "review-asks.jsonl").unlink()
        self.assertEqual(self.missing(), [], "GitHub's request is older than the return to draft")

    def test_the_owners_own_pause_settles_his_ask(self):
        self.add()
        self.asked_review()
        ra.main(["skip", KEY, "release", "--reason", "-"])
        ra.main(["ask", KEY, "owner", "--who", "the owner"])
        ra.main(["answer", KEY, "owner", "pause", "--link", "$e1"])
        self.assertEqual(self.missing(), [])
        self.assertIn("-> pause", ra.status(self.ws))
        self.assertNotIn("EXCEPTION", ra.status(self.ws).splitlines()[0])

    def test_an_ask_of_the_owner_goes_to_the_shared_ledger(self):
        self.add()
        ra.main(["ask", KEY, "owner", "--who", "the owner", "--link", "$e1"])
        row, = owner_asks.read_rows(owner_asks.path(self.ws))
        self.assertEqual([row[k] for k in ("repo", "pr", "sha", "kind", "link")],
                         ["acme/shop", 12, "h1", "merge", "$e1"])
        self.assertEqual(ra.load(self.ws)[KEY]["asks"], {})
        self.assertNotIn("owner", self.missing())

    def test_an_answer_needs_a_link(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            ra.main(["answer", KEY, "release", "yes"])

    def test_a_change_can_name_one_more_ask_or_say_one_is_not_needed(self):
        self.add(baseRefName="dev")
        ra.main(["need", KEY, "try", "--who", "agent-c"])
        ra.main(["skip", KEY, "review", "--reason", "text only"])
        said = ra.turn_end(self.ws)
        self.assertEqual(self.names(said), ["try"])
        self.assertIn("Ask agent-c now", said)
        self.assertIn("review: not needed (text only)", ra.status(self.ws))

    def test_a_review_is_the_answer(self):
        self.add(baseRefName="dev", latestReviews=[review("APPROVED")])
        self.assertEqual(self.missing(), [])
        self.assertIn("-> yes from b", ra.status(self.ws))

    def test_a_bots_comment_is_not_an_answer_and_one_approval_settles_it(self):
        self.add(baseRefName="dev", latestReviews=[review("COMMENTED", "helper", "Bot"), review("DISMISSED")])
        self.assertEqual(self.missing(), ["review"])
        self.asked_review(ago=45)
        self.add(baseRefName="dev", latestReviews=[review("APPROVED", ago=90)])
        self.assertEqual(self.missing(), ["review"], "asked after the approval, and GitHub doesn't call it enough")
        self.add(baseRefName="dev", latestReviews=[review("APPROVED", ago=90)], reviewDecision="APPROVED")
        self.assertEqual(self.missing(), [])
        self.assertIn("-> yes from b", ra.status(self.ws))

    def test_a_card_that_no_longer_waits_is_shown_as_closed(self):
        self.add()
        self.asked_owner()
        for waiting, closed in (([{"ask_id": "q1"}], False), ([], True)):
            with mock.patch("pending_questions_reader.gather_recent",
                            return_value={"waiting": waiting, "unavailable": False}):
                self.read()
            self.assertEqual("the card is closed" in ra.status(self.ws), closed)


class Hook(Base):
    def opened(self, command, stdout=LINK + "\n"):
        return ra.opened({"tool_name": "Bash", "tool_input": {"command": command}, "tool_response": {"stdout": stdout}})

    def test_only_a_command_that_opens_one_is_recorded(self):
        for command in ("gh pr create --fill", "URL=$(gh pr create --fill); echo $URL", "GH_TOKEN=x gh -R a/b pr create",
                        "gh pr create --body-file - <<'E'\ntext\nE", "git push &&\n  gh pr create --fill 2>&1 | tail -1"):
            with self.subTest(command):
                self.assertEqual(self.opened(command), (True, [KEY]))
        for command in ("gh pr view 12", "echo gh pr create", "grep 'gh pr create' notes",
                        "cat <<'E'\ngh pr create\nE\necho done"):
            with self.subTest(command):
                self.assertEqual(self.opened(command), (False, []))
        self.assertEqual(self.opened("gh pr ready 12"), (True, []))
        self.assertEqual(self.opened("gh pr create", "no link"), (True, []))
        self.assertEqual(self.opened("gh pr create; gh pr list", f"{LINK}\nsee https://github.com/a/b/pull/3 x"),
                         (True, [KEY]))

    def test_each_agent_hears_only_of_its_own(self):
        self.add()
        with mock.patch.dict(os.environ, {"SUTANDO_INSTANCE_ID": "agent-b"}):
            self.assertEqual(ra.turn_end(self.ws), "")

    def test_it_is_silent_when_off_for_a_guest_and_on_a_fault(self):
        self.add()
        for change in ({"READY_ASKS": "off"}, {"READY_ASKS_ONLY": "core"}, {"SUTANDO_INSTANCE_ID": ""},
                       {"READY_ASKS_REPOS": "nonsense"}):
            with self.subTest(change), mock.patch.dict(self.env, change):
                self.assertEqual(self.run_cli("hook", text=json.dumps(STOP)), "")
        self.assertEqual(self.run_cli("hook", text="not json \"Stop\""), "")
        ra.record_path(self.ws).write_text("[broken")
        self.assertEqual(self.turn(), "")

    def test_a_turn_end_never_reads_github_itself(self):
        self.add(baseRefName="dev")
        with mock.patch.object(ra, "gh_json", side_effect=AssertionError("network")):
            self.assertIn("review", ra.hook(STOP, self.ws))
            self.assertFalse(self.spawned.called, "fresh facts")
            with ra.changing(self.ws) as record:
                record[KEY]["facts"]["at"] -= ra.REREAD_S + 1
            ra.hook(STOP, self.ws)
        self.assertTrue(self.spawned.called, "old facts are read again beside the turn")

    def main(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return ra.main(list(args)), out.getvalue(), err.getvalue()

    def test_the_entry_point_blocks_once_and_lets_every_fault_go(self):
        self.add(baseRefName="dev")
        code, out, _ = self.main("hook", stdin=json.dumps(STOP))
        self.assertEqual((code, json.loads(out)["decision"]), (0, "block"))
        self.assertEqual(self.main("hook", stdin=json.dumps(STOP)), (0, "", ""))
        self.assertIn("not checked", self.main("hook", stdin="nonsense")[2])
        with mock.patch.dict(os.environ, {"SUTANDO_INSTANCE_ID": "", "SUTANDO_CORE_SESSION": ""}):
            self.assertEqual(self.main("hook", stdin=json.dumps(STOP)), (0, "", ""))
        with mock.patch.dict(os.environ, {"READY_ASKS_ONLY": "core,agent-z"}):
            self.assertFalse(ra.watched())
        with mock.patch.dict(os.environ, {"READY_ASKS_AGAIN_MINUTES": "soon"}):
            self.assertEqual(ra.again_s(), 1800)

    def test_opening_one_records_it_and_starts_one_read(self):
        self.assertEqual(self.main("hook", stdin=json.dumps(CREATED)), (0, "", ""))
        self.assertEqual(list(ra.load(self.ws)), [KEY])
        self.assertEqual(self.spawned.call_args.kwargs, {"gap": 0})
        self.assertEqual(ra.opened({"tool_name": "Read"}), (False, []))
        self.assertEqual(ra.hook({"hook_event_name": "Other"}, self.ws), "")
        self.assertIn("not read from GitHub yet", ra.status(self.ws))
        with mock.patch.object(ra.subprocess, "Popen") as popen:
            START_REFRESH(self.ws, time.time())
            START_REFRESH(self.ws, time.time())
        self.assertEqual(popen.call_count, 1)

    def test_the_commands_say_what_they_could_not_do(self):
        self.github(view(isDraft=True))
        self.assertIn("still being built", self.main("add", LINK)[1])
        self.assertIn("review: NOT ASKED", self.main("ready", KEY)[1])
        self.assertIn("no open change", self.main("drop", KEY)[1])
        with mock.patch.dict(os.environ, {"READY_ASKS_REPOS": "nonsense"}):
            self.assertEqual(self.main("status")[::2], (1, "ready-asks: READY_ASKS_REPOS: can't read 'nonsense'\n"))
        with self.assertRaises(SystemExit):
            self.main("add", "the big one")
        (self.dir / "gh.json").unlink()
        self.assertIn("not read", self.main("add", KEY)[2])

    def age(self, seconds):
        with ra.changing(self.ws) as record:
            record[KEY]["facts"]["at"] -= seconds

    def test_old_facts_are_not_judged_and_speak_once_read_again(self):
        self.add(baseRefName="dev")
        self.asked_review(ago=720)
        self.age(12 * 3600)
        self.assertEqual(ra.hook(STOP, self.ws), "", "nobody knows whether that review arrived")
        self.assertEqual(ra.load(self.ws)[KEY]["told"], [])
        self.assertTrue(self.spawned.called)
        self.assertEqual(len(self.main("refresh")[2]), 0)
        self.assertIn("has not answered", ra.hook(STOP, self.ws))

    def test_unreachable_github_ends_in_silence_not_in_old_news(self):
        self.add()
        (self.dir / "gh.json").unlink()
        self.assertEqual(len(ra.refresh(self.ws, max_age=-1)), 1)
        self.assertEqual(self.missing(), ["review", "release", "owner"], "read minutes ago")
        with ra.changing(self.ws) as record:
            record[KEY]["told"] = []
        self.age(3600)
        self.assertEqual(self.missing(), [])
        self.assertIn("facts from", ra.status(self.ws))

    def test_an_unknown_commit_is_empty(self):
        self.assertEqual(owner_asks.head_sha("acme/shop", 12), "h1")
        (self.dir / "gh.json").unlink()
        self.assertEqual(owner_asks.head_sha("acme/shop", 12), "")
        (self.dir / "bin" / "gh").unlink()
        with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):
            self.assertEqual(owner_asks.head_sha("acme/shop", 12), "")

    def test_a_long_turn_reads_again_while_it_works(self):
        """Through the hook script: any tool call, at most every five minutes, never waiting for GitHub."""
        self.add(baseRefName="dev")
        self.age(3600)
        before = ra.load(self.ws)[KEY]["facts"]["at"]
        work = json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {"file_path": "x"}})
        self.run_cli("hook", text=work)
        until = time.time() + 60
        while ra.load(self.ws)[KEY]["facts"]["at"] == before and time.time() < until:
            time.sleep(0.05)
        self.assertGreater(ra.load(self.ws)[KEY]["facts"]["at"], before)
        self.assertEqual(self.names(self.turn()), ["review"])
        mark = next(self.dir.glob("ready-asks-*"))
        seen = mark.stat().st_mtime_ns
        self.run_cli("hook", text=work)
        self.assertEqual(mark.stat().st_mtime_ns, seen, "no second start of Python")

    def test_the_hooks_are_registered_only_while_it_is_on(self):
        import skill_hooks
        for value, events in (("off", []), ("on", ["PostToolUse", "Stop"])):
            with mock.patch.dict(os.environ, {"READY_ASKS": value}):
                found = [e for e, token, _, _ in skill_hooks.discover(REPO) if token == "ready-asks-hook.sh"]
            self.assertEqual(found, events)


if __name__ == "__main__":
    unittest.main()
