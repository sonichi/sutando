#!/usr/bin/env python3
"""A review ask records ledger rows only for the PRs it is FOR, not every PR its body links.

record_asks() wrote one review-asks.jsonl row per github PR URL in the body. An ask for one
PR that linked another PR only as context therefore recorded both, and every silence check
that reads the ledger then saw the context PR as asked-and-ignored. `--pr <url>` now names
the subject PRs; a body linking exactly one PR is for that PR; a body linking several PRs
without `--pr` is refused before anything is sent. The interaction records, the code-owner
gate, the approval-capability probe and the repeat-ask gate judge the subjects too.

Run: python3 tests/notify-reviewers-ask-subjects.test.py   (stdlib only)
"""
import contextlib
import datetime
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = (Path(__file__).resolve().parent.parent / "skills"
          / "collaboration-intelligence" / "scripts" / "notify_reviewers.py")


def _load():
    spec = importlib.util.spec_from_file_location("_nr_ask_subjects", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


OWN_PRS = (Path(__file__).resolve().parent.parent / "skills"
           / "own-pr-shepherd" / "scripts" / "own_prs.py")


def _load_own_prs():
    spec = importlib.util.spec_from_file_location("_own_prs_reader", OWN_PRS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


R = "owner/repo"
A = f"https://github.com/{R}/pull/101"
B = f"https://github.com/{R}/pull/102"
C = f"https://github.com/{R}/pull/103"
WITH_CONTEXT = (f"Please review {A} at its head. A related PR, {B}, is red for an "
                "unrelated reason; this ask is not about it.")
TWO_SUBJECTS = f"Please review {A} and {C}, both at their heads."
ONE_LINK = f"Please review {A} at its head."
CONTEXT_FIRST = f"For context, {B} is red for an unrelated reason. Please review {A} at its head."
OTHER_R = "other/lib"
X = f"https://github.com/{OTHER_R}/pull/7"
OTHER_REPO_FIRST = f"This builds on {X}. Please review {A} at its head."
ROSTER = {
    "alpha": {"stand": "@alpha-stand:x", "room": "!r:x", "allowlisted": True},
    "beta": {"stand": "@beta-stand:x", "room": "!r:x", "allowlisted": True},
}


class _FakeLog:
    """correlation_log's surface main() uses; records instead of writing."""
    LOG_NAME = "interactions.jsonl"

    def __init__(self):
        self.records, self.n = [], 0

    def is_task_id(self, s):
        return True

    def mint_interaction_id(self):
        self.n += 1
        return f"ix_{self.n:012x}"

    def record(self, kind, rec, path=None):
        self.records.append(rec)
        return True


class _Harness(unittest.TestCase):
    """main() with every network, GitHub and room touch stubbed; the ledger is a temp file."""

    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Path(self.tmp.name) / "review-asks.jsonl"
        self.sent, self.log, self.probed = [], _FakeLog(), []
        self.caps, self.cap_probed = {}, []

    def seed_old_asks(self, pr, minutes_ago=90):
        ts = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(self.ledger, "a") as fh:
            for name in ROSTER:
                fh.write(json.dumps({"repo": R, "pr": pr, "reviewer": name, "ts": ts,
                                     "channel": "room"}) + "\n")

    def run_main(self, body, prs=(), send=True, codeowner=False, real_stale=False):
        def fake_cap(repo, login):
            self.cap_probed.append(repo)
            return self.caps.get((repo, login), self.caps.get(repo, (True, "write")))

        m = self.mod
        stale = m._stale_repeat_ask if real_stale else (lambda *a, **k: (False, ""))

        def fake_run(argv, *a, **k):
            if len(argv) > 4 and argv[2] == "mention":
                self.sent.append(argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps(
                {"ok": True, "event_id": f"$ev{len(self.sent)}"}), "")

        def fake_facts(repo, num):
            self.probed.append((repo, str(num)))
            return {"base": "main", "author": "someone", "files": ["a.py"], "head": "b" * 40}

        argv = ["notify_reviewers.py", "--reviewers", "alpha,beta", "--message", body]
        if not codeowner:
            argv += ["--no-codeowner", "test"]
        for u in prs:
            argv += ["--pr", u]
        if send:
            argv.append("--send")
        out, err = io.StringIO(), io.StringIO()
        with patch.object(m, "ledger_path", return_value=self.ledger), \
             patch.object(m, "load_roster", return_value=dict(ROSTER)), \
             patch.object(m, "_github_login", side_effect=lambda name, roster: (name, "test")), \
             patch.object(m, "gate_capability", side_effect=fake_cap), \
             patch.object(m, "acting_worker", return_value=("", "")), \
             patch.object(m, "stand_present_in_room", return_value=(True, "test")), \
             patch.object(m, "_stale_repeat_ask", side_effect=stale), \
             patch.object(m, "_correlation", return_value=self.log), \
             patch.object(m, "pr_facts", side_effect=fake_facts), \
             patch.object(m, "fetch_codeowners", return_value=None), \
             patch.object(m.subprocess, "run", side_effect=fake_run), \
             patch("sys.argv", argv), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = m.main()
        return rc, out.getvalue(), err.getvalue()

    def ledger_prs(self):
        if not self.ledger.exists():
            return []
        return sorted({json.loads(x)["pr"] for x in self.ledger.read_text().splitlines()
                       if x.strip()})


class Subjects(_Harness):
    def test_context_link_gets_no_row(self):
        """An ask for 101 whose body links 102 for context records 101 only."""
        rc, out, err = self.run_main(WITH_CONTEXT, prs=[A])
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.sent), 2, err)
        self.assertEqual(self.ledger_prs(), [101], err)

    def test_control_two_subjects_record_both(self):
        rc, out, err = self.run_main(TWO_SUBJECTS, prs=[A, C])
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.ledger_prs(), [101, 103], err)

    def test_one_link_needs_no_flag(self):
        """Unchanged for the common case: a body linking one PR is for that PR."""
        rc, out, err = self.run_main(ONE_LINK)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.ledger_prs(), [101], err)

    def test_several_links_without_flag_refuse_before_sending(self):
        """Guessing either way is wrong: refuse, say how to fix it, and send nothing."""
        rc, out, err = self.run_main(WITH_CONTEXT)
        self.assertEqual(self.ledger_prs(), [],
                         "a PR linked only for context was recorded as asked")
        self.assertEqual(rc, 7, err)
        self.assertIn("--pr", err)
        self.assertEqual(self.sent, [], "a refused ask must not reach the room")

    def test_several_links_refuse_in_plan_mode_too(self):
        rc, out, err = self.run_main(WITH_CONTEXT, send=False)
        self.assertEqual(rc, 7, err)
        self.assertNotIn("PLAN:", out)

    def test_flag_must_name_a_linked_pr(self):
        rc, out, err = self.run_main(ONE_LINK, prs=[C])
        self.assertEqual(rc, 7, err)
        self.assertIn("does not link", err)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ledger_prs(), [])

    def test_flag_must_be_a_full_pr_url(self):
        rc, out, err = self.run_main(ONE_LINK, prs=[f"{R}#101"])
        self.assertEqual(rc, 7, err)
        self.assertIn("not a full", err)
        self.assertEqual(self.sent, [])

    def test_interaction_records_name_only_the_subject(self):
        rc, out, err = self.run_main(WITH_CONTEXT, prs=[A])
        self.assertEqual(rc, 0, err)
        self.assertEqual({r["object"] for r in self.log.records}, {f"{R}#101"}, err)

    def test_codeowner_gate_checks_only_the_subject(self):
        rc, out, err = self.run_main(WITH_CONTEXT, prs=[A], codeowner=True)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.probed, [(R, "101")], err)


class SubjectGates(_Harness):
    """The approval-capability probe and the repeat-ask gate judge the subjects too."""

    def test_capability_probes_the_subject_repo_not_a_context_repo(self):
        rc, out, err = self.run_main(OTHER_REPO_FIRST, prs=[A])
        self.assertEqual(rc, 0, err)
        self.assertEqual(set(self.cap_probed), {R}, err)

    def test_capability_probes_every_subject_repo(self):
        rc, out, err = self.run_main(OTHER_REPO_FIRST, prs=[A, X])
        self.assertEqual(rc, 0, err)
        self.assertEqual(sorted(self.cap_probed), sorted([R, OTHER_R] * 2), err)

    def test_a_subject_repo_the_reviewer_cannot_gate_refuses(self):
        self.caps[OTHER_R] = (False, "read")
        rc, out, err = self.run_main(OTHER_REPO_FIRST, prs=[A, X])
        self.assertEqual(rc, 7, err)
        self.assertIn(f"CANNOT GATE 'alpha': read-only on {OTHER_R}", err)
        self.assertEqual(self.sent, [])

    def test_reviewers_eligible_in_different_repos_are_told_to_split(self):
        """Each repo has a valid reviewer, but no reviewer can approve in both: say how to route."""
        self.caps[(OTHER_R, "alpha")] = (False, "read")
        self.caps[(R, "beta")] = (False, "read")
        rc, out, err = self.run_main(OTHER_REPO_FIRST, prs=[A, X])
        self.assertEqual(rc, 7, err)
        self.assertEqual(self.sent, [], "a refused ask must not reach the room")
        self.assertIn("Split it", err)
        self.assertIn(f"{R}: alpha", err)
        self.assertIn(f"{OTHER_R}: beta", err)

    def test_one_reviewer_short_of_a_repo_is_told_to_split(self):
        self.caps[(OTHER_R, "beta")] = (False, "read")
        rc, out, err = self.run_main(OTHER_REPO_FIRST, prs=[A, X])
        self.assertEqual(rc, 7, err)
        self.assertEqual(self.sent, [])
        self.assertIn("Split it", err)
        self.assertIn(f"{OTHER_R}: alpha", err)

    def test_control_a_reviewer_eligible_nowhere_is_dropped_not_split(self):
        """One repo: a reviewer who cannot approve there is dropped as before."""
        self.caps[(R, "beta")] = (False, "read")
        rc, out, err = self.run_main(ONE_LINK, prs=[A])
        self.assertEqual(rc, 7, err)
        self.assertIn(f"CANNOT GATE 'beta': read-only on {R}", err)
        self.assertNotIn("Split it", err)
        self.assertEqual(self.sent, [])

    def test_old_asks_on_a_context_pr_do_not_block_the_subject(self):
        self.seed_old_asks(102)
        rc, out, err = self.run_main(CONTEXT_FIRST, prs=[A], real_stale=True)
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.sent), 2, err)

    def test_old_asks_on_the_subject_still_block(self):
        self.seed_old_asks(101)
        rc, out, err = self.run_main(CONTEXT_FIRST, prs=[A], real_stale=True)
        self.assertEqual(rc, 6, err)
        self.assertIn(f"already asked on {R}#101", err)
        self.assertEqual(self.sent, [])

    def test_every_subject_is_judged_for_repeat_asks(self):
        self.seed_old_asks(103)
        rc, out, err = self.run_main(TWO_SUBJECTS, prs=[A, C], real_stale=True)
        self.assertEqual(rc, 6, err)
        self.assertIn(f"already asked on {R}#103", err)
        self.assertEqual(self.sent, [])


MIXED = "Owner/Repo"
A_MIXED = f"https://github.com/{MIXED}/pull/101"


class RepoCase(_Harness):
    """GitHub matches owner/repo case-insensitively, so every comparison here does too."""

    def seed(self, repo, pr, minutes_ago=90):
        ts = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(self.ledger, "a") as fh:
            for name in ROSTER:
                fh.write(json.dumps({"repo": repo, "pr": pr, "reviewer": name, "ts": ts,
                                     "channel": "room"}) + "\n")

    def test_flag_spelled_differently_from_the_body_is_the_same_pr(self):
        rc, out, err = self.run_main(ONE_LINK, prs=[A_MIXED])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("does not link", err)
        self.assertEqual(len(self.sent), 2, err)
        self.assertEqual(self.ledger_prs(), [101], err)

    def test_the_ledger_stores_one_identity_per_repo(self):
        rc, out, err = self.run_main(ONE_LINK, prs=[A_MIXED])
        self.assertEqual(rc, 0, err)
        rows = [json.loads(x) for x in self.ledger.read_text().splitlines() if x.strip()]
        self.assertEqual({r["repo"] for r in rows}, {R}, err)

    def test_a_refusal_shows_the_spelling_it_was_given(self):
        rc, out, err = self.run_main(ONE_LINK, prs=[f"https://github.com/{MIXED}/pull/103"])
        self.assertEqual(rc, 7, err)
        self.assertIn(f"{MIXED}#103", err)

    def test_the_shepherd_reads_what_this_writer_wrote(self):
        """Writer to reader: an ask sent with either spelling covers the PR in own_prs."""
        rc, out, err = self.run_main(ONE_LINK, prs=[A_MIXED])
        self.assertEqual(rc, 0, err)
        op = _load_own_prs()
        asks = op.load_asks(self.ledger)
        pr = {"commits": {"nodes": [{"commit": {"committedDate": "2000-01-01T00:00:00Z",
                                                "parents": {"totalCount": 1}}}]}}
        for key in (f"{R}#101", f"{MIXED}#101"):
            self.assertTrue(op.asked_since_content(asks, key, "needs_reviewer", pr), (key, asks))

    def test_both_spellings_without_a_flag_are_one_pr(self):
        rc, out, err = self.run_main(f"Please review {A} (also {A_MIXED}).")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("links 2 PRs", err)
        self.assertEqual(len(self.sent), 2, err)
        rows = [json.loads(x) for x in self.ledger.read_text().splitlines() if x.strip()]
        self.assertEqual(len(rows), len(ROSTER), "one row per reviewer, not per spelling")

    def test_control_a_different_pr_still_refuses(self):
        rc, out, err = self.run_main(ONE_LINK, prs=[f"https://github.com/{MIXED}/pull/103"])
        self.assertEqual(rc, 7, err)
        self.assertIn("does not link", err)
        self.assertEqual(self.sent, [])

    def test_mixed_case_ledger_row_still_blocks_a_repeat_ask(self):
        self.seed(MIXED, 101)
        rc, out, err = self.run_main(ONE_LINK, prs=[A], real_stale=True)
        self.assertEqual(rc, 6, err)
        self.assertEqual(self.sent, [])

    def test_ledger_row_with_no_repo_still_blocks(self):
        self.seed(None, 101)
        rc, out, err = self.run_main(ONE_LINK, prs=[A], real_stale=True)
        self.assertEqual(rc, 6, err)
        self.assertEqual(self.sent, [])

    def test_control_another_repos_row_does_not_block(self):
        self.seed(OTHER_R, 101)
        rc, out, err = self.run_main(ONE_LINK, prs=[A], real_stale=True)
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.sent), 2, err)

    def test_one_repo_in_two_spellings_is_probed_once_per_reviewer(self):
        """PR 101 as Owner/Repo and PR 103 as owner/repo are one repo: one capability probe each."""
        C_LOWER = f"https://github.com/{R}/pull/103"
        rc, out, err = self.run_main(f"Please review {A_MIXED} and {C_LOWER}.", prs=[A_MIXED, C_LOWER])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Split it", err)
        self.assertEqual(len(self.cap_probed), len(ROSTER), (self.cap_probed, err))
        self.assertEqual({r.lower() for r in self.cap_probed}, {R}, err)
        self.assertEqual(self.ledger_prs(), [101, 103], err)

    def test_shorthand_spelled_differently_from_its_url_is_recordable(self):
        self.assertEqual(self.mod.unrecordable_pr_refs(f"{A} (that is {MIXED}#101)"), [])

    def test_control_shorthand_for_another_number_is_still_unrecordable(self):
        self.assertEqual(len(self.mod.unrecordable_pr_refs(f"{A} and {MIXED}#109")), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
