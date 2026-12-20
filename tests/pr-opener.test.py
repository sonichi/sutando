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


if __name__ == "__main__":
    unittest.main()
