#!/usr/bin/env python3
"""Once the owner has confirmed a sign-in switch A to B, a session that was on A goes on by itself on B.

The approval is the switch's own record (account keys, address left, time), not a text pair matched against
words Claude Code draws: the screen only has to be this dialog, show A's address as "Started as" and B's as
the login. An organisation drawn must be the saved one of that account; none drawn counts for a personal
account only (recorded screens draw a team's name). The second screen belongs to the same flow: it is answered
once, by whoever finds it in the same pane, also after a monitor restart, and the flow then ends. A first try that could not
confirm its selection is looked at again, and its one card follows after a minute.

Unit tests cover the record (skills/account-switch/scripts/signin_moves.py) and the monitor step; the last
class runs the monitor's real answer path against a fake CLI in a private tmux server, so the keys are
fenced by tmux itself. The fake CLI draws the screens as the repo's recorded forms of them do (the real
Claude Code is not run here), and records every byte it receives: "never Escape" means no such byte arrived.

Run: python3 tests/account-switch-covers-sessions.test.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ
from _helpers.launch_seat import seat_env

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "skills" / "account-switch" / "scripts"))

import claude_signins as signins
import signin_moves
from claude_account import account_digest
from delivery import session_account_gate as sag

_spec = importlib.util.spec_from_file_location("ciw_covers", str(REPO / "src" / "core-input-watch.py"))
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

A = {"accountUuid": "uuid-aaaa", "organizationUuid": "org-aaaa", "emailAddress": "from@example.com",
     "organizationName": "Org A"}
B = {"accountUuid": "uuid-bbbb", "organizationUuid": "org-bbbb", "emailAddress": "to@example.com",
     "organizationName": "to@example.com's Organization"}
B_WORK = {**B, "organizationUuid": "org-cccc", "organizationName": "Org B"}
C = {"accountUuid": "uuid-cccc", "organizationUuid": "org-dddd", "emailAddress": "third@example.com",
     "organizationName": "Org C"}
START_A = "from@example.com (Org A)"
NOW = 1_800_000_000


class Switch(unittest.TestCase):
    """A workspace whose folder was switched from A to `dest` by a confirmed tap."""

    dest = B

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws, self.folder = Path(td.name) / "ws", Path(td.name) / "claude"
        (self.ws / "results").mkdir(parents=True)
        self.folder.mkdir()
        env = mock.patch.dict(os.environ, seat_env(self.folder))
        env.start()
        self.addCleanup(env.stop)
        self.switch(self.dest)

    def switch(self, dest, by=signin_moves.TAP, left=True, confirmed=True):
        (self.folder / ".claude.json").write_text(json.dumps({"oauthAccount": dest}))
        self.to = account_digest(dest)
        signins._write_index(self.ws, {self.to: {"label": f"{dest['emailAddress']} · x", "account": dest, "at": 1},
                                       account_digest(A): {"label": "from · x", "account": A, "at": 1}})
        gone = {"key": account_digest(A)} if left else None
        self.assertTrue(signin_moves.record(self.ws, self.folder, self.to, by, now=time.time(), left=gone, confirmed=confirmed))
        return signin_moves.expected(self.ws, self.folder)


class Covers(Switch):
    def covers(self, start, dest, org, got=None):
        return signin_moves.covers(got or signin_moves.expected(self.ws, self.folder), start, dest, org)

    def test_the_confirmed_switch_covers_a_first_screen_drawn_as_its_accounts_are(self):
        # A is in a team (drawn by name), B is personal (none drawn, or its own spelling).
        for org in ("", "to@example.com's Organization", "TO@example.com's organization"):
            for start, want in ((START_A, True), ("FROM@example.com (org a)", True), ("from@example.com (Renamed)", False),
                                ("from@example.com", False), ("from@example.com (to@example.com's Organization)", False)):
                with self.subTest(org=org, start=start):
                    self.assertEqual(self.covers(start, "to@example.com", org), want)

    def test_todays_case_a_team_to_a_personal_account_with_none_drawn_goes_on_by_itself(self):
        got = {"status": "expected", "by": "tap", "confirmed": True, "email": "me@personal.example", "org": "me@personal.example's Organization",
               "from_email": "me@team.example", "from_org": "AG2"}
        self.assertTrue(signin_moves.covers(got, "me@team.example (AG2)", "me@personal.example", ""))
        self.assertTrue(signin_moves.covers(got, None, "me@personal.example", ""))
        self.assertFalse(signin_moves.covers(got, "me@team.example", "me@personal.example", ""), "a team's account draws its name")

    def test_two_organisations_of_one_address_go_on_only_when_the_screen_is_the_confirmed_switch(self):
        """The "another organization" title: a clear screen is answered, any other keeps the owner's card."""
        me, team, own = "me@example.com", "Org A", "me@example.com's Organization"
        def got(org, from_org):
            return {"status": "expected", "by": "tap", "confirmed": True, "email": me, "org": org, "ref": "r",
                    "from_email": me, "from_org": from_org}
        to_personal, to_team = got(own, team), got(team, own)
        cases = ((to_personal, f"{me} ({team})", me, True), (to_team, me, f"{me} ({team})", True),
                 (to_personal, me, f"{me} ({team})", False),   # drawn before the switch: the account left
                 (to_team, me, me, False), (to_personal, me, me, False),   # which organisation is not said
                 (to_team, f"{me} ({team})", me, False), (got("", team), f"{me} ({team})", me, False))
        for info, start, shown, want in cases:
            text = "\n".join(["  This session belongs to another organization", "", f"  Started as    {start}",
                              f"  Logged in as  {shown}", "", "  \u276f Exit Claude Code", "    Change login",
                              f"    Copy to {shown} and continue",
                              f"    Continue, and don't ask again for {start} \u2192 {shown}", "",
                              "  Enter to confirm \u00b7 Esc to exit"])
            def lookup(_script, _ws, _seat, account):
                return {**info, "approved": signin_moves.covers(info, account.start, account.email, account.org)}
            sent = []
            with self.subTest(start=start, shown=shown, org=info["org"]):
                answered, _memo, card = M.account_dialog_step(
                    {}, self.ws, "x", "/s", "core", "", "claude", "blocked-human", sag.KIND, text,
                    lookup=lookup, answer=lambda *a: sent.append(a) or sag.ANSWERED, now=NOW)
                self.assertEqual((answered, bool(sent)), (want, want))
                if not want:
                    self.assertEqual(card["why"], M.NEW_PAIR)
                    self.assertTrue(card["account"], "the card names both accounts, so it has its buttons")

    def test_the_grid_of_start_and_destination_accounts_by_what_the_screen_draws(self):
        """Each account is personal, in a team or not known; the screen draws its own organisation, another or none."""
        def own(kind, email):
            return {"personal": f"{email}'s Organization", "team": "Team One", "unknown": ""}[kind]

        def drawn_for(how, kind, email):
            return {"own": own(kind, email), "other": "Team Two", "none": ""}[how]

        def ok(kind, how, email):  # none drawn is the personal account's; a name must be the saved one; unknown: never
            return (how == "none" and kind == "personal") or (how == "own" and kind in ("personal", "team"))

        for sk in ("personal", "team", "unknown"):
            for dk in ("personal", "team", "unknown"):
                for sh in ("own", "other", "none"):
                    for dh in ("own", "other", "none"):
                        got = {"status": "expected", "by": "tap", "confirmed": True, "email": "to@example.com",
                               "org": own(dk, "to@example.com"), "from_email": "from@example.com",
                               "from_org": own(sk, "from@example.com")}
                        sd, dd = drawn_for(sh, sk, "from@example.com"), drawn_for(dh, dk, "to@example.com")
                        start = f"from@example.com ({sd})" if sd else "from@example.com"
                        want = ok(sk, sh, "from@example.com") and ok(dk, dh, "to@example.com")
                        with self.subTest(start=(sk, sh), dest=(dk, dh)):
                            self.assertEqual(signin_moves.covers(got, start, "to@example.com", dd), want)
                            self.assertEqual(signin_moves.covers(got, None, "to@example.com", dd), ok(dk, dh, "to@example.com"))

    def test_an_organisation_the_screen_draws_that_is_not_the_destinations_is_the_owners(self):
        self.assertFalse(self.covers(START_A, "to@example.com", "Other Org"))
        got = self.switch(B_WORK)
        self.assertTrue(self.covers(START_A, "to@example.com", "Org B", got))
        self.assertFalse(self.covers(START_A, "to@example.com", "", got), "a team draws its name: none is another account")
        self.assertFalse(self.covers(START_A, "to@example.com", "to@example.com's Organization", got), "the personal one is not Org B")
        self.assertFalse(self.covers(START_A, "to@example.com", "Org A", got))
        unknown = {**got, "org": ""}
        self.assertFalse(self.covers(START_A, "to@example.com", "Org X", unknown), "an organisation not saved matches nothing")
        self.assertFalse(self.covers(START_A, "to@example.com", "", unknown))

    def test_an_account_line_that_is_cut_wrapped_or_followed_by_text_is_unreadable_never_no_organisation(self):
        personal = {"status": "expected", "by": "tap", "confirmed": True, "email": "to@example.com",
                    "org": "to@example.com's Organization", "from_email": "me@example.com",
                    "from_org": "me@example.com's Organization"}
        self.assertTrue(signin_moves.covers(personal, "me@example.com", "to@example.com", ""), "none drawn: the personal account")
        for line in ("me@example.com (Some Very Long Te…", "me@example.com (Some Very Long Team",
                     "me@example.com (Team X) · 2d ago", "me@example.com (Team X", "me@example.com (",
                     "me@example.com ()", "me@exam…", "me@example.com…", "me@example.com · 2d ago",
                     "me@example.com (Team (X)", "me@example.com (Team X))", "me@example.com (Some Very Long Te…)"):
            with self.subTest(line=line):
                self.assertIsNone(sag.account_text(line))
                self.assertFalse(signin_moves.covers(personal, line, "to@example.com", ""))
        for line, want in (("me@example.com", ("me@example.com", "")), ("me@example.com (Team (EU))", ("me@example.com", "Team (EU)"))):
            self.assertEqual(sag.account_text(line), want)

    def test_todays_real_case_still_goes_on_when_the_lines_are_whole(self):
        got = {"status": "expected", "by": "tap", "confirmed": True, "email": "me@personal.example",
               "org": "me@personal.example's Organization", "from_email": "me@team.example", "from_org": "AG2"}
        self.assertTrue(signin_moves.covers(got, "me@team.example (AG2)", "me@personal.example", ""))

    def test_a_long_team_name_on_a_narrow_pane_wraps_and_is_never_read_as_no_organisation(self):
        team = "Some Very Long Team Name Incorporated International"
        text = "\n".join(["This session belongs to another account", "",
                          f"Started as me@example.com ({team})", "Logged in as to@example.com", "",
                          "❯ Exit Claude Code", "  Change login", "  Copy to to@example.com and continue", "",
                          "Enter to confirm · Esc to exit"]) + "\n"
        for width in (80, 60, 40):
            with self.subTest(width=width):
                sock = os.path.join(tempfile.mkdtemp(prefix="nw", dir="/tmp"), "s")
                self.addCleanup(shutil.rmtree, os.path.dirname(sock), ignore_errors=True)
                self.addCleanup(lambda s=sock: subprocess.run(["tmux", "-S", s, "kill-server"], capture_output=True))
                f = Path(os.path.dirname(sock)) / "screen.txt"
                f.write_text(text)
                subprocess.run(["tmux", "-u", "-f", os.devnull, "-S", sock, "new-session", "-d", "-s", "w", "-x", str(width), "-y", "30",
                                f"cat {shlex.quote(str(f))}; sleep 30"], check=True, capture_output=True)
                end = time.monotonic() + 8
                seen = ""
                while "Enter to confirm" not in seen and time.monotonic() < end:
                    time.sleep(0.1)
                    seen = subprocess.run(["tmux", "-S", sock, "capture-pane", "-p", "-t", "=w:0"], capture_output=True, text=True).stdout
                line = next(ln for ln in seen.splitlines() if ln.startswith("Started as"))[len("Started as"):].strip()
                personal = {"status": "expected", "by": "tap", "confirmed": True, "email": "to@example.com",
                            "org": "to@example.com's Organization", "from_email": "me@example.com",
                            "from_org": "me@example.com's Organization"}
                whole = sag.parse(seen)
                self.assertEqual(whole is not None, all(len(ln) <= width for ln in text.splitlines()), "the whole screen is read or not at all")
                if line.endswith(")"):  # the line fitted whole: its organisation is the drawn one, not the personal account's
                    self.assertEqual(sag.account_text(line), ("me@example.com", team))
                else:  # wrapped: the first line is unclosed
                    self.assertIsNone(sag.account_text(line))
                self.assertFalse(signin_moves.covers(personal, line, "to@example.com", ""), "not the personal account")

    def test_other_starts_other_destinations_and_unconfirmed_switches_are_not_covered(self):
        self.assertFalse(self.covers("third@example.com (Org C)", "to@example.com", ""), "a session started on a third account")
        self.assertFalse(self.covers(START_A, "third@example.com", ""), "no copying to an account other than B")
        self.assertFalse(self.covers(START_A, "from@example.com", ""), "nor back to A")
        got = self.switch(B, by=signin_moves.AUTO)
        self.assertFalse(self.covers(START_A, "to@example.com", "", got), "an automatic switch is not the owner's")
        got = self.switch(B, confirmed=False)
        self.assertFalse(self.covers(START_A, "to@example.com", "", got), "a tap on Use, not on the card that said sessions continue")
        got = self.switch(B, left=False)
        self.assertFalse(self.covers(START_A, "to@example.com", "", got), "no account left on record: ask")
        self.assertFalse(self.covers(START_A, "to@example.com", "", {"status": "none"}))

    def test_a_second_screen_names_no_start_and_is_covered_by_the_destination_alone(self):
        got = signin_moves.expected(self.ws, self.folder)
        self.assertTrue(self.covers(None, "to@example.com", "", got))
        self.assertTrue(self.covers(None, "TO@example.com", "to@example.com's Organization", got))
        self.assertFalse(self.covers(None, "third@example.com", "", got))
        self.assertFalse(self.covers(None, "to@example.com", "Other Org", got))

    def test_the_record_keeps_the_key_left_and_no_address_and_the_older_shape_still_reads(self):
        rec = signin_moves.read(self.ws)[signin_moves.folder_key(self.folder)]
        self.assertEqual(rec["from"], account_digest(A))
        self.assertNotIn("@", json.dumps(signin_moves.read(self.ws)), "identifiers only")
        self.assertEqual(signin_moves.expected(self.ws, self.folder)["from_email"], "from@example.com", "read from the saved sign-ins")
        signins._write_index(self.ws, {self.to: {"label": "to · x", "account": B, "at": 1}})
        self.assertFalse(self.covers(START_A, "to@example.com", ""), "the account left was not saved: ask")
        path = self.ws.joinpath(*signin_moves.FILE)
        data = json.loads(path.read_text())
        for entry in data["folders"].values():
            for k in ("from", "confirmed"):
                entry.pop(k)
        path.write_text(json.dumps(data))
        got = signin_moves.expected(self.ws, self.folder)
        self.assertEqual(got["status"], "expected")
        self.assertFalse(self.covers(START_A, "to@example.com", "", got), "a record made before this asks as it did")

    def test_the_pair_the_owner_confirms_names_no_personal_organisation(self):
        pairs = signin_moves.move_pairs(A, B)
        self.assertEqual({p[2] for p in pairs}, {""}, "the screen leaves a personal organisation out")
        self.assertEqual([p[:2] for p in pairs], [(START_A, "to@example.com")], "the organisation left, and no other account")
        again = signin_moves.move_pairs(A, B_WORK)
        self.assertEqual({p[2] for p in again}, {"Org B"})

    def test_a_kept_approval_is_for_the_account_the_owner_left_and_no_other_of_that_address(self):
        personal = {**A, "organizationUuid": "org-pers", "organizationName": "from@example.com's Organization"}
        for left, asked, other in ((A, START_A, "from@example.com"), (personal, "from@example.com", START_A)):
            with tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                self.assertEqual(signin_moves.approve_move(ws, signin_moves.move_pairs(left, B), left, B), 1)
                self.assertTrue(signin_moves.approved(ws, asked, "to@example.com", ""), asked)
                for start in (other, "from@example.com (Org C)"):
                    self.assertFalse(signin_moves.approved(ws, start, "to@example.com", ""), (asked, start))
                self.assertFalse(signin_moves.approved(ws, asked, "to@example.com", "Org B"), "another organisation there")

    def test_a_kept_approval_between_two_organisations_of_one_address_leaves_the_personal_one_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, there = Path(tmp), {**A, "organizationUuid": "org-dddd", "organizationName": "Org D"}
            self.assertEqual(signin_moves.approve_move(ws, signin_moves.move_pairs(A, there), A, there), 1)
            self.assertTrue(signin_moves.approved(ws, START_A, "from@example.com", "Org D"))
            self.assertFalse(signin_moves.approved(ws, "from@example.com", "from@example.com", "Org D"))
            self.assertFalse(signin_moves.approved(ws, START_A, "from@example.com", ""))

    def test_an_address_alone_saved_by_an_earlier_version_is_asked_again(self):
        file = self.ws.joinpath(*signin_moves.FILE)
        file.parent.mkdir(parents=True, exist_ok=True)
        for dest in ("to@example.com", "from@example.com"):
            for beside in (True, False):
                with self.subTest(dest=dest, beside=beside):
                    bare, named = ("from@example.com", dest, "Beta"), (START_A, dest, "Beta")
                    kept = [bare, named] if beside else [bare]
                    file.write_text(json.dumps({"v": 1, "folders": {}, "pairs": [
                        {"start": a, "dest": b, "org": c, "at": 100} for a, b, c in kept]}))
                    self.assertFalse(signin_moves.approved(self.ws, *bare), "it may stand for a named organisation")
                    self.assertEqual(signin_moves.approved(self.ws, *named), beside)
                    signin_moves.approve_pair(self.ws, *named, now=200)
                    self.assertFalse(signin_moves.approved(self.ws, *bare), "approving the organisation is not approving it")
                    signin_moves.approve_pair(self.ws, *bare, now=300)
                    self.assertTrue(signin_moves.approved(self.ws, *bare), "the owner was asked, and approved it itself")
                    signin_moves.approve_pair(self.ws, *named, now=400)
                    self.assertTrue(signin_moves.approved(self.ws, *bare), "and that yes stays")

    def test_a_destination_without_its_organisation_saved_by_an_earlier_version_is_asked_again(self):
        file = self.ws.joinpath(*signin_moves.FILE)
        file.parent.mkdir(parents=True, exist_ok=True)
        pair = (START_A, "to@example.com", "")
        file.write_text(json.dumps({"v": 1, "folders": {}, "pairs": [
            {"start": pair[0], "dest": pair[1], "org": pair[2], "at": 100}]}))
        self.assertFalse(signin_moves.approved(self.ws, *pair), "the organisation may not have been known")
        signin_moves.approve_pair(self.ws, *pair, now=200)
        self.assertTrue(signin_moves.approved(self.ws, *pair))

    def test_the_session_account_command_says_which_way_it_was_approved(self):
        import account_card
        out = []
        args = mock.Mock(approve=False, seat="", start=START_A, dest="to@example.com", org="")
        with mock.patch.object(account_card, "_emit", lambda got, code=0: out.append(got) or code):
            account_card.cmd_session_account(self.ws, args)
            self.assertEqual((out[-1]["approved"], out[-1]["via"]), (True, "switch"))
            signin_moves.approve_pair(self.ws, START_A, "to@example.com", "")
            account_card.cmd_session_account(self.ws, args)
            self.assertEqual((out[-1]["approved"], out[-1]["via"]), (True, "pair"))
            args.start = ""
            account_card.cmd_session_account(self.ws, args)
            self.assertEqual((out[-1]["approved"], out[-1]["via"]), (True, "switch"), "a second screen")
            args.dest = "third@example.com"
            account_card.cmd_session_account(self.ws, args)
            self.assertEqual((out[-1]["approved"], out[-1]["via"]), (False, None))


# ── the monitor and a fake CLI in a private tmux ──────────────────────────────────────────────────────

FAKE_CLI = r'''
import os, sys, tty
log, start, shown, flags = sys.argv[1], sys.argv[2], sys.argv[3], set(filter(None, sys.argv[4].split(",")))
tty.setraw(0)
state, caret, drops = "first", 0, 0
def draw(lines):
    sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(lines) + "\r\n"); sys.stdout.flush()
def screen():
    if state == "first":
        rows = ["Exit Claude Code", "Change login", f"Copy to {shown} and continue",
                f"Continue, and don't ask again for {start} → {shown}"]
        draw(["  This session belongs to another account", "", f"  Started as    {start}", f"  Logged in as  {shown}", ""]
             + [("  ❯ " if i == caret else "    ") + r for i, r in enumerate(rows)] + ["", "  Enter to confirm · Esc to exit"])
    elif state == "copy":
        draw([f"  Copy this session to {shown if 'second-names-org' in flags else shown.split(' (')[0]}?", "",
              "  Continuing this conversation in a new account shares its history, including the files that",
              "  Claude read, with that account.", "", ("  ❯ " if caret == 0 else "    ") + "Continue",
              ("  ❯ " if caret == 1 else "    ") + "Go Back", "", "  Enter to confirm · Esc to cancel"])
    elif state == "continue-as":
        draw([f"  Continue this session as {shown.split(' (')[0]}", "", "  You won't be asked again about these sessions.", "",
              ("  ❯ " if caret == 0 else "    ") + "Continue", ("  ❯ " if caret == 1 else "    ") + "Go Back", "",
              "  Enter to confirm · Esc to cancel"])
    else:
        draw(["✻ ready", "─" * 60, "❯ ", "─" * 60, "  ⏵⏵ bypass permissions on (shift+tab to cycle)"])
screen()
with open(log, "ab", buffering=0) as out:
    while True:
        got = os.read(0, 64)
        if not got:
            break
        out.write(got)
        import re
        for tok in re.findall(rb"\x1b\[[AB]|\x1bO[AB]|\r|\n|.", got, re.S):
            key = {b"\x1b[B": "down", b"\x1bOB": "down", b"\x1b[A": "up", b"\x1bOA": "up", b"\r": "enter", b"\n": "enter"}.get(tok)
            if state == "idle" or key is None:
                continue
            if key in ("down", "up"):
                if "drop-first-move" in flags and drops == 0:
                    drops += 1
                    continue
                n = 4 if state == "first" else 2
                caret = max(0, min(n - 1, caret + (1 if key == "down" else -1)))
            elif state == "first":
                state, caret = ("copy" if caret == 2 else "continue-as" if caret == 3 else "first"), 1
            elif caret == 0:
                if "stall-second-once" in flags and drops < 2:
                    drops = 2
                    continue
                state = "idle"
        screen()
'''


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class RealTmux(Switch):
    """The monitor's own step (account_dialog_step, with its real lookup and key sender) against a fake CLI."""

    def setUp(self):
        super().setUp()
        self.dir = tempfile.mkdtemp(prefix="acs", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.sock = os.path.join(self.dir, "s")
        self.addCleanup(lambda: subprocess.run(["tmux", "-S", self.sock, "kill-server"], capture_output=True))
        self.script = REPO / "skills" / "account-switch" / "scripts" / "account_card.py"
        for name, value in (("SETTLE_S", 0.05), ("WAIT_S", 2.0)):
            patch = mock.patch.object(sag, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.count = 0

    def cli(self, start=START_A, shown="to@example.com", flags=""):
        self.count += 1
        self.log = Path(self.dir) / f"bytes-{self.count}"
        self.log.write_bytes(b"")
        script = Path(self.dir) / "cli.py"
        script.write_text(FAKE_CLI)
        subprocess.run(["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        cmd = " ".join(shlex.quote(a) for a in [sys.executable, str(script), str(self.log), start, shown, flags])
        for _ in range(20):  # a server that was just killed may still hold the socket
            time.sleep(0.2)
            made = subprocess.run(["tmux", "-u", "-f", os.devnull, "-S", self.sock, "new-session", "-d", "-s",
                                   "sutando-core", "-x", "120", "-y", "30", cmd], capture_output=True, timeout=10)
            if made.returncode == 0:
                break
        self.assertEqual(made.returncode, 0, made.stderr)
        self.wait("belongs to another account")

    def screen(self):
        return subprocess.run(["tmux", "-S", self.sock, "capture-pane", "-p", "-t", "=sutando-core:0"],
                              capture_output=True, text=True, timeout=10).stdout

    def wait(self, text, gone=False):
        end = time.monotonic() + 8
        while (text in self.screen()) == gone and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.2)

    def keys(self):
        time.sleep(0.2)
        return self.log.read_bytes()

    def step(self, memo=None, now=None, seat=""):
        """One tick of a monitor (a new one when `memo` is None) looking at the pane as it is now."""
        got = M.read_identified(self.sock, "sutando-core")
        self.assertIsNotNone(got, "the pane could not be read")
        with mock.patch.object(M, "send_fenced", lambda s, pane, pred, key, ans=False: M.send_fenced.__wrapped__(
                self.sock, pane, pred, key, ans)) if False else mock.patch.object(M, "_held", lambda what: False):
            return M.account_dialog_step(memo or {}, self.ws, str(self.script), self.sock, "sutando-core", seat,
                                         "claude", "blocked-human", sag.KIND, got[0], True, now=now)

    def step_with(self, just_before_enter):
        """What one tick sent, `just_before_enter(tty)` run after its last read and before Enter."""
        tty = subprocess.run(["tmux", "-S", self.sock, "display-message", "-p", "-t", "=sutando-core:0", "#{pane_tty}"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        real, sent = M.send_fenced, []

        def send(sock, pane, pred, key, answer=False):
            if key == "Enter" and not any(k == "Enter" for k, _ in sent):
                just_before_enter(tty)
            sent.append((key, real(sock, pane, pred, key, answer)))
            return sent[-1][1]
        with mock.patch.object(M, "send_fenced", send):
            self.step()
        return sent

    def printed(self, text):
        def run(tty):
            with open(tty, "w") as out:
                out.write(text)
            self.wait("(y/n)")
        return run

    def test_a_prompt_or_a_resize_after_the_last_read_gets_no_enter(self):
        def resize(*size):
            return lambda tty: subprocess.run(["tmux", "-S", self.sock, "resize-window", "-t", "=sutando-core:0", *size],
                                              check=True, capture_output=True, timeout=10)
        for name, change in (("under it", self.printed("\r\n  Delete all files? (y/n) ")),
                             ("scrolling", self.printed("\r\n" * 40 + "  Delete all files? (y/n) ")),
                             ("wider", resize("-x", "140")), ("taller", resize("-y", "34"))):
            with self.subTest(name):
                self.cli()
                self.assertEqual(self.step_with(change)[-1], ("Enter", "not-sent"), self.screen())
                self.assertNotIn(b"\r", self.keys())

    def test_a_change_that_leaves_cursor_scroll_and_size_alone_is_not_detected(self):
        self.cli()
        sent = self.step_with(self.printed("\x1b7\r\n\r\n  Delete all files? (y/n) \x1b8"))
        self.assertIn(("Enter", "sent"), sent)

    def test_the_whole_flow_without_an_organisation_goes_on_by_itself(self):
        self.cli()
        acted, memo, card = self.step()
        self.assertEqual((acted, card["why"]), (True, sag.ANSWERED), self.screen())
        self.assertIn("ready", self.screen())
        self.assertNotIn(b"\x1b\x1b", self.keys())
        self.assertNotIn(b"\x1b", self.keys().replace(b"\x1b[B", b"").replace(b"\x1b[A", b""), "Escape is never pressed")
        log = (self.ws / "logs" / "account-move.log").read_text()
        self.assertIn('"outcome": "answered"', log)
        self.assertFalse(sag.flow_open(self.ws, card["ref"], sag.CORE), "answered: the yes is used up")

    def test_a_screen_that_names_the_destinations_own_organisation_goes_on_too_and_another_one_does_not(self):
        self.switch(B_WORK)
        self.cli(shown="to@example.com (Org B)", flags="second-names-org")
        acted, _, card = self.step()
        self.assertEqual((acted, card["why"]), (True, sag.ANSWERED))
        self.cli(shown="to@example.com (Org X)")
        sent = self.keys()
        acted, _, card = self.step()
        self.assertEqual((acted, card["why"], self.keys()), (False, M.NEW_PAIR, sent), "asked, and no key")

    def test_a_session_started_on_another_account_is_asked_about_and_gets_no_key(self):
        for start in ("third@example.com (Org C)", "from@example.com (Org Z)"):  # a third address; A's address, another organisation
            self.cli(start=start)
            acted, _, card = self.step()
            self.assertEqual((acted, card["why"], self.keys()), (False, M.NEW_PAIR, b""), start)
            self.assertIn("belongs to another account", self.screen())

    def test_an_unconfirmed_switch_gets_no_key(self):
        for kw in ({"by": signin_moves.AUTO}, {"confirmed": False}):
            self.switch(B, **kw)
            self.cli()
            acted, _, card = self.step()
            self.assertEqual((acted, card["why"], self.keys()), (False, M.NEW_PAIR, b""), kw)

    def test_a_second_screen_left_after_an_unknown_outcome_is_the_owners_even_for_a_restarted_monitor(self):
        self.cli(flags="stall-second-once")
        acted, memo, card = self.step()
        self.assertEqual((acted, card["why"]), (False, sag.UNCONFIRMED), "the first screen was answered, the second stalled")
        self.assertIn("Copy this session to", self.screen())
        sent = self.keys()
        acted, _, card = self.step(None)  # a new monitor: the unknown outcome closed the yes, so the owner is asked
        self.assertEqual((acted, card["why"], self.keys()), (False, M.LONE_SECOND, sent), self.screen())

    def test_a_second_screen_nobody_opened_a_flow_for_is_the_owners(self):
        self.cli()
        subprocess.run(["tmux", "-S", self.sock, "send-keys", "-t", "=sutando-core:0", "Down", "Down", "Enter"], check=True)
        self.wait("Copy this session to")
        acted, _, card = self.step()
        self.assertEqual((acted, card["why"]), (False, M.LONE_SECOND))
        self.assertEqual(self.keys().count(b"\r"), 1, "only the test's own Enter reached the pane")

    def test_a_try_that_could_not_confirm_its_selection_is_looked_at_again_and_the_card_waits_a_minute(self):
        self.cli(flags="drop-first-move")
        now = 1000.0
        acted, memo, card = self.step(now=now)
        self.assertEqual((acted, card["why"], card.get("retrying")), (False, sag.UNVERIFIED, True), self.screen())
        self.assertIn('"detail"', (self.ws / "logs" / "account-move.log").read_text(), "the log says why")
        acted, memo2, card = self.step(memo, now=now + 1)
        self.assertEqual((acted, card.get("retrying")), (False, True), "not due yet: no key, no lookup, no card")
        acted, _, card = self.step(memo, now=now + M.RETRY_S + 1)
        self.assertEqual((acted, card["why"]), (True, sag.ANSWERED), "looked at again, and answered")
        self.assertIn("ready", self.screen())

    def test_when_the_minute_is_up_one_card_follows(self):
        self.cli()
        stuck = {"tried": [], "why": sag.UNVERIFIED, "prompt": "x", "card": {"why": sag.UNVERIFIED, "ref": "r"},
                 "retry": {"at": 1000.0, "n": 2, "since": 1000.0}}
        _, _, card = self.step(stuck, now=1000.0 + M.CARD_AFTER_S + 5)
        self.assertFalse(card.get("retrying"), "past the minute the card is raised")
        with mock.patch.object(M, "MAX_TRIES", 1):
            _, _, card = self.step(stuck, now=1003.0)
        self.assertFalse(card.get("retrying"), "and after the last try")


if __name__ == "__main__":
    unittest.main()
