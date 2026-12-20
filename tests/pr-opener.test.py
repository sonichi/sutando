#!/usr/bin/env python3
"""pr_opener.py: a notice for a PR's opener reaches the agent that opened it, or nobody.

- Order: the body's `Opened-By:` line, the sender's own registration, the commits' single
  `Stand:` trailer, the author's own row when the login is not shared, else UNKNOWN.
- A shared login with conflicting trailers is UNKNOWN; no agent is told in the opener's place.
- UNKNOWN asks once, in the room, mentioning only the owner's coordinating agent; a second pass
  sends nothing.
All GitHub calls and posts are fakes; nothing touches the network or a live roster.
"""
import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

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
    def __init__(self, author="shared", body="", messages=()):
        self.pr = {"author": {"login": author}, "body": body,
                   "commits": {"nodes": [{"commit": {"message": m}} for m in messages]}}
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        return json.dumps({"data": {"repository": {"pullRequest": self.pr}}})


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
                         post=lambda a: (self.posts.append(a) or (True, "event $e")),
                         run_notice=lambda c: (self.notices.append(c) or 0), state_dir=self.dir)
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

    def test_trailer_only(self):
        r = Run()
        rc, out = r(Gh(messages=[commit("Echo Opener (@opener:example.com)"), commit()]))
        self.assertEqual(rc, 0)
        self.assertIn("via Stand trailer", out)
        self.assertEqual([recipient(c) for c in r.notices], ["opener"])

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
        self.assertEqual(argv[2:4], ["mention", "@lead:example.com"])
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

    def test_two_coordinators_mention_neither(self):
        roster = dict(ROSTER, worker=dict(ROSTER["worker"], role="coordinator"))
        r = Run(roster)
        r(Gh())
        self.assertEqual(r.posts[0][2], "say")

    def test_a_failed_post_is_not_recorded(self):
        r = Run()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = po.main(["--repo", "o/r", "--number", "7", "--message", "m", "--room", "!r:x", "--send"],
                         gh=Gh(), roster_loader=lambda: ROSTER, post=lambda a: (False, "refused"),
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
        for stdout, ok in (('{"ok": true, "event_id": "$e"}', True), ('{"ok": false, "reason": "r"}', False),
                           ("[]", False), ("bad", False)):
            with mock.patch.object(po.subprocess, "run", return_value=mock.Mock(stdout=stdout)):
                self.assertEqual(po._post(["x"])[0], ok)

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
                self.assertEqual(cl.main(["trailers", "--opener"]), 0)
        self.assertIn("Opened-By: Echo Opener", out.getvalue())
        with self.assertRaises(ValueError):
            cl.trailers(opener=True)


if __name__ == "__main__":
    unittest.main()
