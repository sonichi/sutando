#!/usr/bin/env python3
"""pr_opener.py: a notice for a PR's opener reaches the agent that opened it, or nobody.

- Order: the body's `Opened-By:` line, the sender's own registration, the commits' single
  `Stand:` trailer, the author's own row when the login is not shared, else UNKNOWN.
- A shared login with conflicting trailers is UNKNOWN; no agent is told in the opener's place.
- Trailers count only when every commit, on every page, names the same single agent.
- UNKNOWN asks once, in the room, mentioning nobody; an attempt with no recorded outcome counts
  as asked; once aged it is looked up and, if not found, recorded as unknown and never resent;
  an unconfirmed send is reported as unconfirmed.
- On a repository GitHub does not report as private, an `Opened-By:` line routes nothing.
All GitHub calls and posts are fakes; nothing touches the network or a live roster.
"""
import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "pr_opener", REPO / "skills" / "collaboration-intelligence" / "scripts" / "pr_opener.py")
po = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(po)

ROSTER = {
    "shared": {"gh": "shared", "human": "@owner:example.com", "identity_caveat": "Shared GitHub login"},
    "opener": {"stand": "@opener:example.com", "human": "@owner:example.com",
               "room": "!room:example.com", "stand_label": "Echo Opener"},
    "worker": {"stand": "@worker:example.com", "human": "@owner:example.com",
               "room": "!room:example.com", "stand_label": "Echo Worker"},
    "lead": {"stand": "@lead:example.com", "human": "@owner:example.com",
             "room": "!room:example.com", "role": "Coordinator for the owner's agents"},
    "outsider": {"stand": "@outsider:example.com", "human": "@other:example.com", "room": "!o:example.com"},
    "solo": {"gh": "solo", "stand": "@solo:example.com", "room": "!room:example.com"},
}


def commit(stand=None):
    return "Change it\n\n" + (f"Stand: {stand}\n" if stand else "") + "Co-Authored-By: X <x@example.invalid>"


class Gh:
    """Serves the PR's commits 100 per page, following the `after` cursor."""

    def __init__(self, author="shared", body="", messages=(), page=100, private=True):
        self.author, self.body, self.messages, self.page = author, body, list(messages), page
        self.private = private
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        after = next((a.split("=", 1)[1] for a in args if a.startswith("after=")), "0")
        start = int(after)
        chunk = self.messages[start:start + self.page]
        more = start + self.page < len(self.messages)
        pr = {"author": {"login": self.author}, "body": self.body,
              "commits": {"pageInfo": {"hasNextPage": more, "endCursor": str(start + self.page)},
                          "nodes": [{"commit": {"message": m}} for m in chunk]}}
        repository = {"pullRequest": pr} if self.private == "absent" else {"isPrivate": self.private,
                                                                            "pullRequest": pr}
        return json.dumps({"data": {"repository": repository}})


class Run:
    def __init__(self, roster=ROSTER):
        self.roster, self.posts, self.notices = roster, [], []
        self.dir = Path(tempfile.mkdtemp(prefix="pr-opener-"))

    def __call__(self, gh, *extra):
        out = io.StringIO()
        argv = ["--repo", "o/r", "--number", "7", "--message", "Approved and green: ready to queue.",
                "--room", "!room:example.com", "--send", *extra]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = po.main(argv, gh=gh, roster_loader=lambda: self.roster,
                         post=lambda a: (self.posts.append(a) or ("confirmed", "$e")),
                         run_notice=lambda c: (self.notices.append(c) or ("confirmed", "$n")), state_dir=self.dir)
        return rc, out.getvalue()


def recipient(cmd):
    return cmd[cmd.index("--reviewers") + 1]


class Order(unittest.TestCase):
    def test_body_line_on_a_shared_login_names_the_opener(self):
        r = Run()
        rc, out = r(Gh(body="Fixes a thing.\n\nOpened-By: Echo Opener\n", messages=[commit()]))
        self.assertEqual(rc, 0)
        self.assertIn("roster key opener) via Opened-By line", out)
        self.assertEqual([recipient(c) for c in r.notices], ["opener"])
        self.assertEqual(r.posts, [])

    def test_body_line_beats_a_conflicting_trailer(self):
        r = Run()
        rc, out = r(Gh(body="Opened-By: @opener:example.com", messages=[commit("Echo Worker")]))
        self.assertIn("via Opened-By line", out)
        self.assertEqual([recipient(c) for c in r.notices], ["opener"])

    def test_local_registration_comes_before_trailers(self):
        r = Run()
        rc, out = r(Gh(messages=[commit("Echo Worker")]), "--local-owner", "opener")
        self.assertIn("via local ownership registration", out)
        self.assertEqual([recipient(c) for c in r.notices], ["opener"])

    def test_unanimous_trailers_are_only_an_untagged_hint(self):
        r = Run()
        rc, out = r(Gh(messages=[commit("Echo Opener (@opener:example.com)"), commit("@opener:example.com")]))
        self.assertIn("opener: UNKNOWN", out)
        self.assertEqual(r.notices, [])
        self.assertEqual(len(r.posts), 1)
        argv = r.posts[0]
        self.assertEqual(argv[2], "say")
        self.assertIn("The commits name Echo Opener", argv[4])
        self.assertNotIn("@", argv[4])

    def test_one_unlabeled_commit_gives_no_hint(self):
        r = Run()
        rc, out = r(Gh(messages=[commit(), commit("Echo Worker")]))
        self.assertIn("opener: UNKNOWN", out)
        self.assertEqual(r.notices, [])
        self.assertNotIn("commits name", r.posts[0][4])

    def test_every_page_of_commits_is_read_for_the_hint(self):
        labeled = [commit("Echo Opener")] * 150
        r = Run()
        gh = Gh(messages=labeled)
        r(gh)
        self.assertEqual(len(gh.calls), 2)
        self.assertIn("commits name Echo Opener", r.posts[0][4])
        r = Run()
        r(Gh(messages=labeled + [commit()]))
        self.assertNotIn("commits name", r.posts[0][4])

    def test_a_commit_list_too_long_to_read_gives_no_hint(self):
        r = Run()
        rc, out = r(Gh(messages=[commit("Echo Opener")] * (po.MAX_PAGES * 2 + 1), page=2))
        self.assertIn("opener: UNKNOWN", out)
        self.assertNotIn("commits name", r.posts[0][4])

    def test_a_label_that_is_an_id_is_hinted_by_roster_key(self):
        roster = dict(ROSTER, opener=dict(ROSTER["opener"], stand_label="@opener:example.com"))
        r = Run(roster)
        r(Gh(messages=[commit("@opener:example.com")]))
        self.assertIn("commits name opener", r.posts[0][4])

    def test_a_trailer_naming_another_owners_agent_is_not_trusted(self):
        r = Run()
        rc, out = r(Gh(body="Opened-By: outsider", messages=[commit("@outsider:example.com")]))
        self.assertIn("opener: UNKNOWN", out)
        self.assertEqual(r.notices, [])

    def test_unshared_login_uses_its_own_row(self):
        r = Run()
        rc, out = r(Gh(author="solo"))
        self.assertIn("roster key solo) via author's roster row", out)

    def test_body_line_cannot_contradict_itself(self):
        self.assertEqual(po.opener_from_body("Opened-By: opener\nOpened-By: worker"), "")


class Unknown(unittest.TestCase):
    def test_conflicting_trailers_tell_no_agent_and_ask_the_room_once(self):
        r = Run()
        gh = Gh(messages=[commit("Echo Opener"), commit("Echo Worker")])
        rc, out = r(gh)
        self.assertEqual(rc, 0)
        self.assertIn("opener: UNKNOWN", out)
        self.assertEqual(r.notices, [])
        self.assertEqual(len(r.posts), 1)
        argv = r.posts[0]
        self.assertEqual(argv[2:4], ["say", "!room:example.com"])
        self.assertNotIn("@", argv[4])
        self.assertNotIn("commits name", argv[4])
        self.assertIn("Opened-By: <your agent>", argv[4])
        self.assertNotIn("@worker", " ".join(argv))
        self.assertNotIn("@opener", " ".join(argv))
        rc, out = r(gh)
        self.assertEqual(rc, 3)
        self.assertIn("already asked", out)
        self.assertEqual(len(r.posts), 1)

    def test_no_coordinator_means_a_plain_post(self):
        roster = {k: v for k, v in ROSTER.items() if k != "lead"}
        r = Run(roster)
        rc, out = r(Gh(messages=[commit()]))
        self.assertEqual(rc, 0)
        self.assertEqual(r.posts[0][2:4], ["say", "!room:example.com"])

    def test_two_coordinators_are_not_mentioned_either(self):
        roster = dict(ROSTER, worker=dict(ROSTER["worker"], role="coordinator"))
        r = Run(roster)
        r(Gh())
        self.assertEqual(r.posts[0][2], "say")

    def test_an_uncertain_post_counts_as_asked(self):
        r = Run()
        out = io.StringIO()
        argv = ["--repo", "o/r", "--number", "7", "--message", "m", "--room", "!r:x", "--send"]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = po.main(argv, gh=Gh(), roster_loader=lambda: ROSTER, post=lambda a: ("unknown", "timed out"),
                         state_dir=r.dir)
            self.assertEqual(rc, po.EXIT_NEEDS_PERSON)
            self.assertEqual(po._read(r.dir / "asked.json")["o/r#7"]["state"], "unknown")
            rc = po.main(argv, gh=Gh(), roster_loader=lambda: ROSTER,
                         post=lambda a: self.fail("re-sent after an uncertain attempt"), state_dir=r.dir)
        self.assertEqual(rc, 3)
        self.assertIn("unknown outcome; not sent again", out.getvalue())

    def test_a_reason_after_the_network_keeps_the_record(self):
        from unittest import mock
        r = Run()
        argv = ["--repo", "o/r", "--number", "7", "--message", "m", "--room", "!r:x", "--send"]
        failed = mock.Mock(stdout='{"ok": false, "state": "failed", "reason": "HTTP 403"}')
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(po.subprocess, "run", return_value=failed):
                self.assertEqual(po.main(argv, gh=Gh(), roster_loader=lambda: ROSTER, state_dir=r.dir),
                                 po.EXIT_NEEDS_PERSON)
            self.assertEqual(po._read(r.dir / "asked.json")["o/r#7"]["state"], "unknown")
            with mock.patch.object(po.subprocess, "run", side_effect=AssertionError("re-sent")):
                self.assertEqual(po.main(argv, gh=Gh(), roster_loader=lambda: ROSTER, state_dir=r.dir), 3)

    def test_a_not_sent_refusal_clears_the_record(self):
        from unittest import mock
        r = Run()
        argv = ["--repo", "o/r", "--number", "7", "--message", "m", "--room", "!r:x", "--send"]
        refused = mock.Mock(stdout='{"ok": false, "state": "not_sent", "reason": "client gate denied"}')
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(po.subprocess, "run", return_value=refused):
                self.assertEqual(po.main(argv, gh=Gh(), roster_loader=lambda: ROSTER, state_dir=r.dir), 1)
        self.assertEqual(po._read(r.dir / "asked.json"), {})

    def test_a_failed_post_is_not_recorded(self):
        r = Run()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = po.main(["--repo", "o/r", "--number", "7", "--message", "m", "--room", "!r:x", "--send"],
                         gh=Gh(), roster_loader=lambda: ROSTER, post=lambda a: ("not_sent", "refused"),
                         state_dir=r.dir)
        self.assertEqual(rc, 1)
        self.assertEqual(po._read(r.dir / "asked.json"), {})

    def test_plan_mode_sends_and_records_nothing(self):
        r = Run()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = po.main(["--repo", "o/r", "--number", "7", "--message", "m", "--room", "!r:x"],
                         gh=Gh(), roster_loader=lambda: ROSTER,
                         post=lambda a: self.fail("posted in plan mode"), state_dir=r.dir)
        self.assertEqual(rc, 0)
        self.assertIn("PLAN:", out.getvalue())
        self.assertFalse((r.dir / "asked.json").exists())


class Trailers(unittest.TestCase):
    def test_correlation_log_emits_the_stand_and_opener_lines(self):
        spec = importlib.util.spec_from_file_location("correlation_log", REPO / "src" / "correlation_log.py")
        cl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cl)
        text = cl.trailers(stand="Echo Opener", opener=True)
        self.assertIn("Stand: Echo Opener", text)
        self.assertIn("Opened-By: Echo Opener", text)
        self.assertEqual(po.opener_from_body(text), "echo opener")
        self.assertEqual(po.stand_from_message("Subject\n\n" + text), "echo opener")


class Edges(unittest.TestCase):
    def quiet(self, argv, **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = po.main(argv, roster_loader=lambda: ROSTER, **kw)
        return rc, out.getvalue() + err.getvalue()

    def test_bad_input_and_unreadable_github(self):
        self.assertEqual(self.quiet(["--repo", "nope", "--number", "7"], gh=Gh())[0], 2)
        def down(args):
            raise LookupError("down")
        self.assertEqual(self.quiet(["--repo", "o/r", "--number", "7"], gh=down)[0], 1)
        self.assertEqual(self.quiet(["--repo", "o/r", "--number", "7"], gh=lambda a: "not json")[0], 1)

    def test_resolution_alone_and_the_planned_notice(self):
        rc, out = self.quiet(["--repo", "o/r", "--number", "7"], gh=Gh(body="Opened-By: opener"))
        self.assertEqual(rc, 0)
        rc, out = self.quiet(["--repo", "o/r", "--number", "7", "--message", "ready"], gh=Gh(body="Opened-By: opener"))
        self.assertIn("notice: ", out)
        self.assertIn("--kind notice", out)

    def test_unknown_without_a_room_sends_nothing(self):
        rc, out = self.quiet(["--repo", "o/r", "--number", "7", "--message", "ready", "--send"], gh=Gh(),
                             post=lambda a: self.fail("posted"))
        self.assertEqual(rc, 3)

    def test_an_empty_login_matches_nobody(self):
        self.assertEqual(po.match_agent(ROSTER, "", set(), "opener", None), [])

    def test_gh_and_post_wrappers(self):
        from unittest import mock
        done = mock.Mock(returncode=0, stdout="x", stderr="")
        with mock.patch.object(po.subprocess, "run", return_value=done):
            self.assertEqual(po.run_gh(["api"]), "x")
        with mock.patch.object(po.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="", stderr="no")):
            with self.assertRaises(LookupError):
                po.run_gh(["api"])
        for stdout, ok in (('{"ok": true, "event_id": "$e"}', "confirmed"),
                           ('{"ok": true, "state": "unconfirmed"}', "unconfirmed"),
                           ('{"ok": true, "event_id": "", "reason": "no event_id"}', "unconfirmed"),
                           ('{"ok": false, "state": "not_sent", "reason": "message required"}', "not_sent"),
                           ('{"ok": false, "state": "failed", "reason": "HTTP 403"}', "unknown"),
                           ('{"ok": false, "state": "failed", "reason": "HTTP 502"}', "unknown"),
                           ('{"ok": false, "state": "failed", "reason": "network error: timed out"}', "unknown"),
                           ('{"ok": false, "reason": "a reason with no state"}', "unknown"),
                           ("[]", "unknown"), ("bad", "unknown")):
            with mock.patch.object(po.subprocess, "run", return_value=mock.Mock(stdout=stdout)):
                self.assertEqual(po._post(["x"])[0], ok)
        with mock.patch.object(po.subprocess, "run", side_effect=OSError("no")):
            self.assertEqual(po._post(["x"])[0], "not_sent")
        with mock.patch.object(po.subprocess, "run", side_effect=po.subprocess.TimeoutExpired("x", 60)):
            self.assertEqual(po._post(["x"])[0], "unknown")

    def test_the_ledger_lives_in_the_workspace(self):
        import sys
        from unittest import mock
        fake = type(sys)("workspace_default")
        fake.resolve_workspace = lambda *a, **k: "/ws"
        with mock.patch.dict(sys.modules, {"workspace_default": fake}):
            self.assertEqual(po.ledger_path(), Path("/ws/state/pr-opener/asked.json"))

    def test_correlation_log_cli_reads_the_configured_stand(self):
        from unittest import mock
        spec = importlib.util.spec_from_file_location("correlation_log", REPO / "src" / "correlation_log.py")
        cl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cl)
        with mock.patch.object(cl.subprocess, "run", return_value=mock.Mock(stdout="Echo Opener\n")):
            self.assertEqual(cl.configured_stand(), "Echo Opener")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cl.main(["trailers", "--opener", "--private-repo"]), 0)
            self.assertIn("Opened-By: Echo Opener", out.getvalue())
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(cl.main(["trailers", "--opener", "--stand"]), 0)
            self.assertNotIn("Opened-By", out.getvalue())
            self.assertIn("Stand: Echo Opener", out.getvalue())
            self.assertIn("private repositories only", err.getvalue())
        with self.assertRaises(ValueError):
            cl.trailers(opener=True)


class StandParsing(unittest.TestCase):
    def test_trailer_shapes(self):
        self.assertEqual(po.stand_from_message(123), "")
        self.assertEqual(po.stand_from_message("one paragraph"), "")
        self.assertEqual(po.stand_from_message("Subject\n\nprose, not a trailer"), "")
        squash = ("Change (#1)\n\n* a\n\nStand: @a:example.com\n\n---------\n\n"
                  "Co-authored-by: X <x@example.invalid>")
        self.assertEqual(po.stand_from_message(squash), "@a:example.com")


class BodyAndRecord(unittest.TestCase):
    def test_agreeing_line_and_record_name_the_opener(self):
        r = Run()
        rc, out = r(Gh(body="Opened-By: opener"), "--local-owner", "opener")
        self.assertIn("via Opened-By line and local ownership record", out)
        self.assertEqual([recipient(c) for c in r.notices], ["opener"])

    def test_disagreeing_line_and_record_tell_nobody_and_name_neither(self):
        r = Run()
        rc, out = r(Gh(body="Opened-By: opener", messages=[commit()]), "--local-owner", "worker")
        self.assertIn("opener: UNKNOWN", out)
        self.assertEqual(r.notices, [])
        self.assertEqual(len(r.posts), 1)
        body = r.posts[0][4]
        self.assertEqual(r.posts[0][2], "say")
        self.assertIn("name different agents, so neither was told", body)
        for name in ("@", "Echo Opener", "Echo Worker", "worker"):
            self.assertNotIn(name, body)

    def test_a_conflict_carries_no_commit_hint(self):
        r = Run()
        r(Gh(body="Opened-By: opener", messages=[commit("Echo Opener")] * 3), "--local-owner", "worker")
        self.assertIn("name different agents", r.posts[0][4])
        self.assertNotIn("commits name", r.posts[0][4])

    def test_each_alone_names_the_opener(self):
        r = Run()
        r(Gh(body="Opened-By: opener"))
        r(Gh(), "--local-owner", "worker")
        self.assertEqual([recipient(c) for c in r.notices], ["opener", "worker"])


class LinePlacement(unittest.TestCase):
    def test_only_a_column_zero_line_outside_fences_counts(self):
        for body in ("```\nOpened-By: opener\n```", "~~~text\nOpened-By: opener\n~~~",
                     "> Opened-By: opener", "    Opened-By: opener", "Use `Opened-By: opener` here",
                     "````\n```\nOpened-By: opener\n````"):
            self.assertEqual(po.opener_from_body(body), "", body)
        self.assertEqual(po.opener_from_body("```\nOpened-By: worker\n```\nOpened-By: opener"), "opener")
        self.assertEqual(po.opener_from_body("~~~\n```\n~~~\nOpened-By: opener"), "opener")
        self.assertEqual(po.opener_from_body(None), "")


class Ledger(unittest.TestCase):
    def test_an_unreadable_record_sends_nothing_and_keeps_a_copy(self):
        r = Run()
        path = r.dir / "asked.json"
        path.write_text("{not json")
        rc, out = r(Gh())
        self.assertEqual(rc, 3)
        self.assertEqual(r.posts, [])
        self.assertEqual(path.read_text(), "{not json")
        self.assertEqual((r.dir / "asked.json.corrupt").read_text(), "{not json")
        path.write_text("[]")
        self.assertEqual(r(Gh())[0], 3)
        self.assertEqual(r.posts, [])

    def test_other_prs_keys_survive_a_new_ask(self):
        r = Run()
        (r.dir / "asked.json").write_text(json.dumps({"o/r#1": {"state": "asked", "at": "x"}}))
        r(Gh())
        self.assertEqual(sorted(po._read(r.dir / "asked.json")), ["o/r#1", "o/r#7"])

    def test_two_racing_processes_make_one_post_attempt(self):
        import subprocess
        import sys
        d = Path(tempfile.mkdtemp(prefix="pr-opener-race-"))
        script = (
            "import importlib.util, sys, time\n"
            f"spec = importlib.util.spec_from_file_location('po', {str(_spec.origin)!r})\n"
            "po = importlib.util.module_from_spec(spec); spec.loader.exec_module(po)\n"
            "d = sys.argv[1]\n"
            "def post(argv):\n"
            "    open(d + '/posts', 'a').write('x\\n'); time.sleep(0.5); return 'confirmed', '$e'\n"
            "while not __import__('os').path.exists(d + '/go'): time.sleep(0.01)\n"
            "sys.exit(po.ask_unknown('o/r#7', '!r:x', 'm', __import__('pathlib').Path(d) / 'asked.json', True, post))\n")
        procs = [subprocess.Popen([sys.executable, "-c", script, str(d)], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) for _ in range(2)]
        (d / "go").write_text("")
        for p in procs:
            p.communicate(timeout=30)
        codes = sorted(p.returncode for p in procs)
        self.assertEqual(codes, [0, 3])
        self.assertEqual((d / "posts").read_text(), "x\n")
        self.assertEqual(po._read(d / "asked.json")["o/r#7"]["state"], "asked")


class Receipts(unittest.TestCase):
    """An unconfirmed send is reported as such; a cut-off attempt is looked up once, never resent."""
    ARGV = ["--repo", "o/r", "--number", "7", "--message", "m", "--room", "!r:x", "--send"]
    KEY = "o/r#7"

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="pr-opener-receipt-"))
        self.posts, self.lookups = [], []

    def ledger(self):
        return po._read(self.dir / "asked.json")

    def seed(self, hours_ago, **entry):
        import datetime
        at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours_ago)
        entry = dict({"state": "attempting", "at": at.isoformat(timespec="seconds"), "room": "!r:x",
                      "body_sha256": "abc"}, **entry)
        (self.dir / "asked.json").write_text(json.dumps({self.KEY: entry}))

    def run_main(self, outcome=("confirmed", "$new"), found=("", "not among the latest messages"),
                 argv=None):
        def post(a):
            self.posts.append(a)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = po.main(argv or self.ARGV, gh=Gh(), roster_loader=lambda: ROSTER, post=post,
                         state_dir=self.dir, lookup=lambda *a: (self.lookups.append(a) or found))
        return rc, out.getvalue()

    def test_unconfirmed_is_reported_as_unconfirmed_and_kept(self):
        rc, out = self.run_main(outcome=("unconfirmed", "no event_id"))
        self.assertEqual(rc, po.EXIT_UNCONFIRMED)
        self.assertIn("UNCONFIRMED", out)
        self.assertNotIn("sent (event", out)
        self.assertEqual(self.ledger()[self.KEY]["state"], "unconfirmed")
        rc, out = self.run_main()
        self.assertEqual((rc, len(self.posts)), (3, 1))
        self.assertIn("never confirmed", out)

    def test_a_confirmed_send_records_its_event(self):
        rc, out = self.run_main()
        self.assertEqual(rc, 0)
        self.assertEqual(self.ledger()[self.KEY]["event"], "$new")
        self.assertNotIn("attempt", self.ledger()[self.KEY])

    def test_fresh_attempting_sends_nothing(self):
        self.seed(1)
        rc, out = self.run_main()
        self.assertEqual((rc, self.posts, self.lookups), (3, [], []))
        self.assertIn("treated as sent", out)

    def test_unreadable_or_naive_time_never_ages(self):
        for at in ("not a time", "2000-01-01T00:00:00"):
            self.seed(0, at=at)
            self.assertEqual(self.run_main()[0], 3)
        self.assertEqual(self.posts, [])

    def test_aged_attempting_missed_in_history_is_unknown_and_never_resent(self):
        self.seed(48)
        rc, out = self.run_main(found=("", "not among the latest 100 messages"))
        self.assertEqual((rc, self.posts), (po.EXIT_NEEDS_PERSON, []))
        self.assertEqual([l[:2] for l in self.lookups], [("!r:x", "abc")])
        self.assertIn("outcome unknown — needs a person", out)
        entry = self.ledger()[self.KEY]
        self.assertEqual(entry["state"], "unknown")
        self.assertNotIn("attempt", entry)
        rc, out = self.run_main()
        self.assertEqual((rc, self.posts, len(self.lookups)), (3, [], 1))
        self.assertNotIn("needs a person", out)

    def test_aged_attempting_with_an_unreadable_room_is_unknown_and_never_resent(self):
        self.seed(48)
        rc, out = self.run_main(found=("", "the room's messages could not be read"))
        self.assertEqual((rc, self.posts), (po.EXIT_NEEDS_PERSON, []))
        self.assertEqual(self.ledger()[self.KEY]["state"], "unknown")
        self.seed(10_000, state="unknown")
        self.assertEqual(self.run_main()[0], 3)
        self.assertEqual(self.posts, [])

    def test_aged_attempt_found_in_the_room_is_recorded_not_resent(self):
        self.seed(48)
        rc, out = self.run_main(found=("$old", ""))
        self.assertEqual((rc, self.posts), (0, []))
        entry = self.ledger()[self.KEY]
        self.assertEqual((entry["state"], entry["event"], entry["found_by"]), ("asked", "$old", "lookup"))

    def test_aged_attempt_in_plan_mode_looks_nothing_up(self):
        self.seed(48)
        rc, out = self.run_main(argv=self.ARGV[:-1])
        self.assertEqual((rc, self.posts, self.lookups), (0, [], []))
        self.assertIn("would look for it in the room, and never send it again", out)

    def test_settled_outcomes_never_age(self):
        for state in ("asked", "unconfirmed", "unknown"):
            self.seed(10_000, state=state)
            self.assertEqual(self.run_main()[0], 3)
        self.assertEqual((self.posts, self.lookups), ([], []))

    def test_the_bound_comes_from_the_manifest_config(self):
        self.assertEqual(po.lookup_after_hours({}), 24.0)
        self.assertEqual(po.lookup_after_hours({"PR_OPENER_LOOKUP_AFTER_HOURS": "2"}), 2.0)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            for bad in ("soon", "nan", "NaN", "inf", "-inf", "-3", "0", "0.5"):
                self.assertEqual(po.lookup_after_hours({"PR_OPENER_LOOKUP_AFTER_HOURS": bad}), 24.0, bad)
        self.assertEqual(err.getvalue().count("using 24"), 8)
        self.assertEqual(po.lookup_after_hours({"PR_OPENER_LOOKUP_AFTER_HOURS": "1"}), 1.0)
        self.assertEqual(json.loads(po.MANIFEST.read_text())["config"]["PR_OPENER_LOOKUP_AFTER_HOURS"], "24")

    def test_lookup_reads_the_room(self):
        from unittest import mock
        body, at = "the ask", "2026-12-01T10:00:00+00:00"
        mine = {"body": body, "sender": "@me:x", "event_id": "$x", "ts": 1796119200000}
        for stdout, event in ((json.dumps({"ok": True, "messages": [{"body": "other"}, mine]}), "$x"),
                              (json.dumps({"ok": False}), ""), ("[]", ""), ("bad", "")):
            with mock.patch.object(po.subprocess, "run", return_value=mock.Mock(stdout=stdout)) as run:
                self.assertEqual(po._lookup("!r:x", po._digest(body), at, "@me:x")[0], event)
            self.assertEqual(run.call_args[0][0][2:5], ["read", "!r:x", "--limit"])
        with mock.patch.object(po.subprocess, "run", side_effect=OSError("no")):
            self.assertIn("could not be read", po._lookup("!r:x", "d", at, "@me:x")[1])


class LookupReceipt(unittest.TestCase):
    """A history match is a receipt only when the recorded actor posted it, with an id, after the attempt."""
    AT = "2026-12-01T10:00:00+00:00"
    AFTER_MS = 1796119200000 + 60_000
    BODY = "the ask"

    def hit(self, me="@me:x", **message):
        m = dict({"body": self.BODY, "sender": "@me:x", "event_id": "$x", "ts": self.AFTER_MS}, **message)
        return po.receipt_in(["junk", {"body": "other"}, m], po._digest(self.BODY), me, self.AT)

    def test_own_post_with_an_id_after_the_attempt_is_a_receipt(self):
        self.assertEqual(self.hit(), ("$x", ""))
        self.assertEqual(self.hit(ts="2026-12-01T10:01:00Z")[0], "$x")
        self.assertEqual(self.hit(ts=1796119200 + 60)[0], "$x")

    def test_same_text_from_another_sender_is_unknown(self):
        event, why = self.hit(sender="@other:x")
        self.assertEqual(event, "")
        self.assertIn("not posted by the recorded actor", why)

    def test_own_post_without_an_event_id_is_unknown(self):
        for missing in (None, "", "  ", 7):
            self.assertEqual(self.hit(event_id=missing)[0], "")

    def test_own_post_older_than_the_attempt_is_unknown(self):
        event, why = self.hit(ts=1796119200000 - 3_600_000)
        self.assertEqual(event, "")
        self.assertIn("older than the attempt", why)
        for bad in ("yesterday", "2026-12-01T10:01:00", True, 10 ** 20):
            self.assertEqual(self.hit(ts=bad)[0], "")

    def test_a_post_one_second_before_the_attempt_is_unknown(self):
        self.assertEqual(self.hit(ts=1796119200000 - 1_000)[0], "")
        self.assertEqual(self.hit(ts=1796119200000)[0], "$x")

    def test_no_timestamp_is_never_a_receipt(self):
        event, why = self.hit(ts=None)
        self.assertEqual(event, "")
        self.assertIn("no readable timestamp", why)

    def test_no_actor_no_text_or_no_attempt_time_is_never_a_hit(self):
        self.assertIn("recorded no posting agent", self.hit(me="")[1])
        self.assertIn("no copy", po.receipt_in([], "", "@me:x", self.AT)[1])
        self.assertIn("unreadable", po.receipt_in([], "d", "@me:x", "?")[1])

    def test_the_acting_agent_comes_from_the_room_connection(self):
        import sys
        from unittest import mock
        fake = type(sys)("connections")
        for answer, env, want in (("@row:x", "", "@row:x"), (None, "@env:x", "@env:x"), ("", "@env:x", ""),
                                  (None, "", "")):
            fake.room_agent_mxid = lambda room, a=answer: a
            with mock.patch.dict(sys.modules, {"connections": fake}), \
                    mock.patch.dict(po.os.environ, {"AGENT_MXID": env}):
                self.assertEqual(po.acting_agent("!r:x"), want)
        def boom(room):
            raise RuntimeError("no record")
        fake.room_agent_mxid = boom
        with mock.patch.dict(sys.modules, {"connections": fake}):
            self.assertEqual(po.acting_agent("!r:x"), "")

    def ledger_after(self, record, room_messages, acting="@now:x"):
        """Run an aged pass against `record` with the room read faked; (exit, ledger entry, out)."""
        from unittest import mock
        d = Path(tempfile.mkdtemp(prefix="pr-opener-actor-"))
        (d / "asked.json").write_text(json.dumps({"o/r#7": record}))
        stdout = json.dumps({"ok": True, "messages": room_messages})
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(po.subprocess, "run", return_value=mock.Mock(stdout=stdout)):
            rc = po.ask_unknown("o/r#7", "!r:x", "m", d / "asked.json", True, lambda a: self.fail("sent"),
                                acting=lambda room: acting)
        return rc, po._read(d / "asked.json")["o/r#7"], out.getvalue()

    def aged(self, **extra):
        return dict({"state": "attempting", "at": "2000-01-01T00:00:00.000+00:00", "room": "!r:x",
                     "body_sha256": po._digest(self.BODY)}, **extra)

    def post_by(self, sender):
        return {"body": self.BODY, "sender": sender, "event_id": "$x", "ts": 946684800000 + 5_000}

    def test_the_actor_is_recorded_at_send_time(self):
        d = Path(tempfile.mkdtemp(prefix="pr-opener-actor-"))
        with contextlib.redirect_stdout(io.StringIO()):
            po.ask_unknown("o/r#7", "!r:x", "m", d / "asked.json", True, lambda a: ("unknown", "cut"),
                           acting=lambda room: "@then:x")
        self.assertEqual(po._read(d / "asked.json")["o/r#7"]["actor"], "@then:x")

    def test_only_the_recorded_actor_matches_after_the_actor_changed(self):
        rc, entry, _ = self.ledger_after(self.aged(actor="@then:x"), [self.post_by("@now:x")])
        self.assertEqual((rc, entry["state"]), (po.EXIT_NEEDS_PERSON, "unknown"))
        rc, entry, out = self.ledger_after(self.aged(actor="@then:x"), [self.post_by("@then:x")])
        self.assertEqual((rc, entry["state"], entry["event"]), (0, "asked", "$x"))
        self.assertIn("recorded, nothing sent", out)

    def test_the_lookup_reads_the_saved_room_not_the_current_one(self):
        from unittest import mock
        d = Path(tempfile.mkdtemp(prefix="pr-opener-room-"))
        (d / "asked.json").write_text(json.dumps({"o/r#7": self.aged(room="!saved:x", actor="@then:x")}))
        reads = []
        def run(argv, **kw):
            reads.append(argv[3])
            return mock.Mock(stdout=json.dumps({"ok": True, "messages": [self.post_by("@then:x")]}))
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(po.subprocess, "run", side_effect=run):
            rc = po.ask_unknown("o/r#7", "!now:x", "m", d / "asked.json", True, lambda a: self.fail("sent"))
        self.assertEqual((rc, reads), (0, ["!saved:x"]))

    def test_a_legacy_record_without_an_actor_is_unknown(self):
        rc, entry, out = self.ledger_after(self.aged(), [self.post_by("@now:x")], acting="@now:x")
        self.assertEqual((rc, entry["state"]), (po.EXIT_NEEDS_PERSON, "unknown"))
        self.assertIn("recorded no posting agent", out)


class PublicRepository(unittest.TestCase):
    """A public PR body's Opened-By line is ignored; the sender's private record still resolves it."""

    def run_main(self, gh, *extra):
        r = Run()
        rc, out = r(gh, *extra)
        return r, rc, out

    def test_a_public_opened_by_line_routes_nothing(self):
        r, rc, out = self.run_main(Gh(body="Opened-By: opener", private=False))
        self.assertEqual(r.notices, [])
        self.assertIn("opener: UNKNOWN", out)
        self.assertIn("public repository, no private record", out)
        body = r.posts[0][4]
        self.assertIn("reply in this room to claim it", body)
        self.assertNotIn("Opened-By", body)

    def test_a_null_or_missing_visibility_ignores_the_line(self):
        for private in (None, "absent"):
            gh = Gh(body="Opened-By: opener", private=private)
            self.assertIs(po.fetch_pr("o/r", 7, gh)["private"], False)
            r, rc, out = self.run_main(gh)
            self.assertEqual(r.notices, [])
            self.assertIn("opener: UNKNOWN", out)

    def test_a_claim_after_the_ask_tells_the_opener_exactly_once(self):
        r = Run()
        gh = Gh(private=False)
        rc, out = r(gh)
        self.assertEqual((rc, len(r.posts), r.notices), (0, 1, []))
        rc, out = r(gh, "--local-owner", "opener")
        self.assertEqual(rc, 0)
        self.assertEqual([recipient(c) for c in r.notices], ["opener"])
        entry = po._read(r.dir / "asked.json")["o/r#7"]
        self.assertEqual((entry["state"], entry["notified_to"]), ("notified", "opener"))
        rc, out = r(gh, "--local-owner", "opener")
        self.assertEqual((rc, len(r.notices), len(r.posts)), (0, 1, 1))
        self.assertIn("already told", out)
        rc, out = r(gh)
        self.assertEqual((rc, len(r.notices), len(r.posts)), (3, 1, 1))

    def claim(self, r, outcome, gh=None):
        sent = []
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = po.main(["--repo", "o/r", "--number", "7", "--message", "m", "--local-owner", "opener", "--send"],
                         gh=gh or Gh(private=False), roster_loader=lambda: ROSTER, state_dir=r.dir,
                         run_notice=lambda c: (sent.append(c) or outcome))
        return rc, sent, po._read(r.dir / "asked.json")["o/r#7"], out.getvalue()

    def test_a_refused_claim_notice_restores_the_record_for_a_retry(self):
        r = Run()
        r(Gh(private=False))
        rc, sent, entry, _ = self.claim(r, ("not_sent", "gate denied"))
        self.assertEqual((rc, len(sent), entry["state"]), (1, 1, "asked"))
        rc, sent, entry, _ = self.claim(r, ("confirmed", "$n"))
        self.assertEqual((rc, len(sent), entry["state"], entry["event"]), (0, 1, "notified", "$n"))

    def test_a_confirmed_claim_notice_records_its_event(self):
        r = Run()
        r(Gh(private=False))
        rc, sent, entry, _ = self.claim(r, ("confirmed", "$n"))
        self.assertEqual((rc, entry["state"], entry["event"], entry["notified_to"]), (0, "notified", "$n", "opener"))
        self.assertTrue(entry["room"])

    def test_a_notice_that_may_have_landed_is_never_sent_again(self):
        for outcome in (("unknown", "the send failed after it started"), ("unconfirmed", "no event id")):
            r = Run()
            r(Gh(private=False))
            rc, sent, entry, out = self.claim(r, outcome)
            self.assertEqual((rc, len(sent), entry["state"]), (po.EXIT_NEEDS_PERSON, 1, "notice_unknown"))
            self.assertIn("outcome unknown — needs a person", out)
            rc, sent, entry, _ = self.claim(r, ("confirmed", "$n"))
            self.assertEqual((rc, sent, entry["state"]), (3, [], "notice_unknown"))

    def test_a_notice_cut_off_mid_send_is_never_resent(self):
        r = Run()
        r(Gh(private=False))
        def died(c):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt), contextlib.redirect_stdout(io.StringIO()):
            po.main(["--repo", "o/r", "--number", "7", "--message", "m", "--local-owner", "opener", "--send"],
                    gh=Gh(private=False), roster_loader=lambda: ROSTER, state_dir=r.dir, run_notice=died)
        self.assertEqual(po._read(r.dir / "asked.json")["o/r#7"]["state"], "notifying")
        rc, sent, entry, out = self.claim(r, ("confirmed", "$n"))
        self.assertEqual((rc, sent, entry["state"]), (3, [], "notifying"))
        self.assertIn("an earlier notice", out)
        data = po._read(r.dir / "asked.json")
        data["o/r#7"]["at"] = "2000-01-01T00:00:00.000+00:00"
        (r.dir / "asked.json").write_text(json.dumps(data))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = po.main(["--repo", "o/r", "--number", "7", "--message", "m", "--local-owner", "opener", "--send"],
                         gh=Gh(private=False), roster_loader=lambda: ROSTER, state_dir=r.dir,
                         run_notice=lambda c: self.fail("resent"), lookup=lambda *a: ("", "not found"))
        self.assertEqual((rc, po._read(r.dir / "asked.json")["o/r#7"]["state"]), (po.EXIT_NEEDS_PERSON, "notice_unknown"))

    def test_without_a_record_a_resolved_notice_is_sent_unrecorded(self):
        r = Run()
        r(Gh(private=False), "--local-owner", "opener")
        r(Gh(private=False), "--local-owner", "opener")
        self.assertEqual(len(r.notices), 2)
        self.assertFalse((r.dir / "asked.json").exists() and po._read(r.dir / "asked.json"))

    def test_a_missing_visibility_counts_as_public(self):
        pr = {"author": "shared", "body": "Opened-By: opener", "messages": []}
        self.assertEqual(po.resolve_opener(pr, ROSTER, po.load_notify())[0], "")
        self.assertEqual(po.resolve_opener(dict(pr, private=True), ROSTER, po.load_notify())[0], "opener")

    def test_the_private_record_resolves_a_public_pr(self):
        r, rc, out = self.run_main(Gh(body="Opened-By: worker", private=False), "--local-owner", "opener")
        self.assertEqual(rc, 0)
        self.assertEqual([recipient(c) for c in r.notices], ["opener"])
        self.assertIn("local ownership registration", out)

    def test_visibility_is_read_from_github(self):
        self.assertIs(po.fetch_pr("o/r", 7, Gh(private=False))["private"], False)
        self.assertIs(po.fetch_pr("o/r", 7, Gh())["private"], True)


class ExitCodes(unittest.TestCase):
    """Refused-before-sending and outcome-unknown never share an exit code; --help lists them all."""

    def test_refused_and_unknown_are_distinct(self):
        codes = {}
        for state in ("not_sent", "unknown", "unconfirmed", "confirmed"):
            d = Path(tempfile.mkdtemp(prefix="pr-opener-exit-"))
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                codes[state] = po.ask_unknown("o/r#7", "!r:x", "m", d / "asked.json", True,
                                              lambda a, s=state: (s, "$e"))
        self.assertEqual(codes, {"not_sent": po.EXIT_GITHUB, "unknown": po.EXIT_NEEDS_PERSON,
                                 "unconfirmed": po.EXIT_UNCONFIRMED, "confirmed": 0})
        self.assertEqual(len({po.EXIT_GITHUB, po.EXIT_INPUT, po.EXIT_UNKNOWN, po.EXIT_UNCONFIRMED,
                              po.EXIT_NEEDS_PERSON, 0}), 6)

    def test_help_lists_every_exit_code(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            po.main(["--help"])
        for code in range(6):
            self.assertRegex(out.getvalue(), rf"(?m)^  {code}  ")


class NoticeOutcome(unittest.TestCase):
    """notify_reviewers' --outcome-json lines read as the same receipt states as a room post."""

    def outcome(self, stdout="", returncode=0, raises=None):
        from unittest import mock
        kw = {"side_effect": raises} if raises else {
            "return_value": mock.Mock(stdout=stdout, returncode=returncode)}
        with mock.patch.object(po.subprocess, "run", **kw) as run:
            state = po._notice(["notify"])[0]
        if not raises:
            self.assertEqual(run.call_args[0][0], ["notify", "--outcome-json"])
        return state

    def line(self, **o):
        return "x: ok=True\nOUTCOME " + json.dumps(dict({"reviewer": "opener"}, **o)) + "\n"

    def test_each_outcome(self):
        self.assertEqual(self.outcome(self.line(ok=True, event_id="$n", posted=True)), "confirmed")
        self.assertEqual(self.outcome(self.line(ok=True, event_id="$n", posted=True), returncode=1), "confirmed")
        self.assertEqual(self.outcome(self.line(ok=True, event_id="", posted=True)), "unknown")
        self.assertEqual(self.outcome(self.line(ok=False, event_id="", posted=None), returncode=1), "unknown")
        self.assertEqual(self.outcome(self.line(ok=False, event_id="", posted=False), returncode=1), "not_sent")
        self.assertEqual(self.outcome("OUTCOME [1]\n", returncode=1), "unknown")
        self.assertEqual(self.outcome("OUTCOME {bad\n", returncode=1), "unknown")

    def test_no_outcome_line(self):
        for rc in (2, 4, 8, 9):
            self.assertEqual(self.outcome("", returncode=rc), "not_sent")
        for rc in (0, 1, 10, -9):
            self.assertEqual(self.outcome("", returncode=rc), "unknown")

    def test_the_process_itself(self):
        self.assertEqual(self.outcome(raises=OSError("no")), "not_sent")
        self.assertEqual(self.outcome(raises=po.subprocess.TimeoutExpired("x", 1)), "unknown")

    def test_the_notice_text_hash(self):
        nr = po.load_notify()
        room, digest = po.notice_target("opener", ROSTER, nr, "ready")
        self.assertEqual(room, "!room:example.com")
        self.assertEqual(len(digest), 64)
        from unittest import mock
        with mock.patch.object(nr, "command_for", side_effect=KeyError("x")):
            self.assertEqual(po.notice_target("opener", ROSTER, nr, "ready"), ("!room:example.com", ""))


if __name__ == "__main__":
    unittest.main()
