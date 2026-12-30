#!/usr/bin/env python3
"""delivery/account_screen_record.py: the drawn "belongs to another account" screen is kept locally, masked.

The copy keeps the wrapping (every line the same width as drawn) and which account is which, with no address or
organisation name in it; it is written once per distinct drawing, at most KEEP files, only for this screen, and
the monitor step writes it for a covered screen and a refused one alike. Local only: nothing here reaches a
card, a room, the relay or a PR.

Run:  python3 tests/account-screen-record.test.py
"""
import importlib.util
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from delivery import account_screen_record as rec
from delivery import session_account_gate as sag

_spec = importlib.util.spec_from_file_location("ciw_rec", str(REPO / "src" / "core-input-watch.py"))
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

LEFT, TO = "maria.gonzalez@acme-widgets.example", "mgonzalez@personal-mail.example"
TEAM, TEAM2 = "Acme Widgets (EU) Holdings", "Gonzalez Family Trust"
SECRETS = ("maria", "gonzalez", "acme", "widgets", "personal-mail", "holdings", "family", "trust", "mgonzalez")


def screen(started=f"{LEFT} ({TEAM})", shown=f"{TO} ({TEAM2})", extra=()):
    return "\n".join(["some transcript above", "─" * 40, "  This session belongs to another account", "",
                      f"  Started as    {started}", f"  Logged in as  {shown}", *extra, "",
                      "  ❯ Exit Claude Code", "    Change login", f"    Copy to {shown} and continue", "",
                      "  Enter to confirm · Esc to exit", "  ? for shortcuts"])


class Mask(unittest.TestCase):
    def test_no_address_or_organisation_name_is_left_and_every_line_keeps_its_width(self):
        text = screen()
        original = rec.block(text)
        masked = rec.mask(text)
        self.assertEqual([len(x) for x in masked], [len(x) for x in original], "the wrapping is kept")
        joined = "\n".join(masked).lower()
        for word in SECRETS:
            self.assertNotIn(word, joined)
        self.assertNotIn("transcript", joined, "only the block, title to key hint")
        self.assertNotIn("shortcuts", joined)

    def test_one_letter_per_distinct_name_so_two_accounts_stay_two_and_one_stays_one(self):
        def after(masked, word):
            return next(ln for ln in masked if word in ln).split(word)[1].replace("and continue", "").strip()
        same = rec.mask(screen(started=f"{LEFT} ({TEAM})", shown=f"{LEFT} ({TEAM})"))
        self.assertEqual(after(same, "Started as"), after(same, "Logged in as"), "the same account")
        other = rec.mask(screen())
        self.assertNotEqual(after(other, "Started as"), after(other, "Logged in as"))
        self.assertEqual(after(other, "Logged in as"), after(other, "Copy to"), "the address on the row is the logged-in one")

    def test_parentheses_inside_a_name_and_a_personal_organisation_keep_their_shape(self):
        masked = rec.mask(screen(shown=f"{TO} ({TO}'s Organization)"))
        self.assertIn("'s Organization)", masked[3])
        self.assertNotIn("mgonzalez", "\n".join(masked))
        nested = rec.mask(screen(shown=f"{TO} (Alpha (Beta (Gamma)))"))
        self.assertEqual(nested[3].count("("), 3)
        self.assertEqual(nested[3].count(")"), 3)

    def test_a_wrapped_drawing_is_kept_wrapped_and_a_line_that_is_not_a_known_line_keeps_only_its_shape(self):
        text = screen(started=LEFT, shown=TO, extra=("  (Gonzalez Family Trust)",))
        masked = rec.mask(text)
        self.assertRegex("\n".join(masked), r"\(x{8} x{6} x{5}\)")  # the stray line keeps its shape, not its words
        self.assertEqual(len(rec.block(text)), len(masked))
        self.assertNotIn("Family", "\n".join(masked))

    def test_an_unknown_started_as_text_is_masked_but_the_plain_one_is_kept(self):
        self.assertIn("another account", rec.mask(screen(started="another account"))[2])
        self.assertNotIn("Priya", "\n".join(rec.mask(screen(started="Priya Raman's workspace"))))

    def test_the_organization_title_is_kept_and_the_organisations_named_under_it_are_masked(self):
        text = screen().replace("belongs to another account", "belongs to another organization")
        masked = "\n".join(rec.mask(text))
        self.assertIn("  This session belongs to another organization", masked)
        for secret in SECRETS:
            self.assertNotIn(secret, masked.lower())

    def test_wide_characters_keep_their_display_width_and_colour_codes_are_dropped(self):
        masked = rec.mask(screen(shown=f"{TO} (株式会社テスト)").replace("Logged", "\x1b[1mLogged"))
        self.assertNotIn("\x1b", "\n".join(masked))
        self.assertNotIn("テ", "\n".join(masked))

    def test_other_text_has_no_block(self):
        self.assertEqual(rec.block("✻ Worked for 3s\n❯ \n"), [])
        self.assertEqual(rec.block(""), [])


class FollowUps(unittest.TestCase):
    def test_an_organisation_that_holds_an_address_is_masked_once_and_the_width_is_kept(self):
        for shown in (f"{TO} ({TO}'s Organization)", f"{TO} (Dev@Home)", f"{TO} (Dev@Home Continue Go Back)"):
            text = screen(shown=shown)
            original, masked = rec.block(text), rec.mask(text)
            with self.subTest(shown=shown):
                self.assertEqual([len(x) for x in masked], [len(x) for x in original])
                self.assertNotIn("Dev", "\n".join(masked))
                self.assertNotIn("Continue", masked[3], "the organisation is masked whole, screen words in it included")

    def test_the_selection_marker_is_not_a_new_drawing(self):
        ws = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(ws, ignore_errors=True))
        base = screen()
        for row in ("Exit Claude Code", "Change login"):
            moved = base.replace("  ❯ Exit Claude Code\n    Change login", "    Exit Claude Code\n  ❯ Change login") if row == "Change login" else base
            rec.record(ws, moved, width=80, version="v", decided="x")
        self.assertEqual(len(list((ws / "state" / "account-screens").glob("*.json"))), 1)

    def test_accents_and_vowel_signs_are_masked_and_symbols_may_stay(self):
        masked = rec.mask_line("  Started as José Müller e\u0301 \u0e01\u0e34 ★", rec._Names())
        self.assertNotIn("é", masked)
        self.assertNotIn("ü", masked)
        self.assertNotIn("\u0301", masked)
        self.assertNotIn("\u0e34", masked)
        self.assertIn("★", masked)

    def tmux_core(self, base, cols=80):
        """A private tmux server whose core window shows the account screen, with a split second window current."""
        import shutil
        import subprocess
        d = Path(tempfile.mkdtemp(prefix="pw", dir="/tmp"))
        sock = str(d / "s")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        self.addCleanup(lambda s=sock: subprocess.run(["tmux", "-S", s, "kill-server"], capture_output=True))
        (d / "screen.txt").write_text(screen())
        tmux = lambda *a: subprocess.run(["tmux", "-f", "/dev/null", "-S", sock, *a], capture_output=True, text=True, timeout=10)  # noqa: E731
        for _ in range(20):
            made = tmux("start-server", ";", "set", "-g", "base-index", str(base), ";", "new-session", "-d", "-s", "sutando-core",
                        "-x", str(cols), "-y", "30", f"cat {d}/screen.txt; sleep 60")
            if made.returncode == 0:
                break
            time.sleep(0.2)
        self.assertEqual(made.returncode, 0, made.stderr)
        tmux("new-window", "-t", "=sutando-core:", "sleep 60")  # the second window is now the current one
        tmux("split-window", "-h", "-t", "=sutando-core:", "sleep 60")  # and its active pane is narrower
        end = time.monotonic() + 8
        while "Enter to confirm" not in tmux("capture-pane", "-p", "-t", f"=sutando-core:{base}").stdout and time.monotonic() < end:
            time.sleep(0.05)
        return sock, tmux

    def test_the_width_and_the_text_come_from_one_read_of_the_core_pane_on_a_real_tmux(self):
        for base in (0, 1):
            sock, tmux = self.tmux_core(base)
            current = tmux("display-message", "-p", "-t", "=sutando-core:", "#{pane_width}").stdout.strip()
            self.assertLess(int(current), 80, "the current window's active pane is not the core pane")
            got = M.read_with_width(sock, "sutando-core")
            self.assertIsNotNone(got, f"base-index {base}")
            text, pane, width = got
            self.assertEqual(width, 80, f"base-index {base}")
            self.assertIn("Enter to confirm", text)
            self.assertTrue(pane.pane_id.startswith("%"))

    def test_a_pane_that_changes_between_the_identity_and_the_capture_is_not_read(self):
        def lines(first, last):
            return mock.Mock(return_value=mock.Mock(returncode=0, stdout=f"{first}\nscreen text\n{last}\n"))
        with mock.patch.object(M.cli_wedge, "core_target", return_value="=s:0"):
            ok = M.read_with_width("/tmp/none.sock", "s", runner=lines("%1 42 claude 80", "%1 42 claude 80"))
            self.assertEqual((ok[0], ok[2]), ("screen text", 80))
            self.assertIsNone(M.read_with_width("/tmp/none.sock", "s", runner=lines("%1 42 claude 80", "%1 42 claude 39")), "split or resize")
            self.assertIsNone(M.read_with_width("/tmp/none.sock", "s", runner=lines("%1 42 claude 80", "%2 42 claude 80")), "another pane")
            self.assertIsNone(M.read_with_width("/tmp/none.sock", "s", runner=lines("%1 42 claude x", "%1 42 claude x")), "no width")
            self.assertIsNone(M.read_with_width("/tmp/none.sock", "s", runner=mock.Mock(side_effect=OSError("no tmux"))))
            self.assertIsNone(M.read_with_width("/tmp/none.sock", "s", runner=mock.Mock(return_value=mock.Mock(returncode=1, stdout=""))))
        with mock.patch.object(M.cli_wedge, "core_target", return_value=None):
            self.assertIsNone(M.read_with_width("/tmp/none.sock", "s"), "no target: unknown")

    def test_the_whole_read_is_one_tmux_command_list(self):
        runner = mock.Mock(return_value=mock.Mock(returncode=0, stdout="%1 42 claude 80\nx\n%1 42 claude 80\n"))
        with mock.patch.object(M.cli_wedge, "core_target", return_value="=s:0"):
            M.read_with_width("/tmp/none.sock", "s", runner=runner)
        argv = runner.call_args[0][0]
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(argv.count("capture-pane"), 1)
        self.assertEqual(argv.count("#{pane_id} #{pane_pid} #{pane_current_command} #{pane_width}"), 2)

    def test_enclosed_letters_and_flags_are_masked_as_letters(self):
        samples = "\u24b6\u24d1\U0001f1e8\U0001f1ed\U0001f130\u249c\u32d0\u3260\u32bf\u3300\u337f\u3220\U0001f150\U0001f170\u3280\u33a1"
        masked = rec.mask_line("  Started as " + samples, rec._Names())
        for ch in samples:
            self.assertNotIn(ch, masked)
        self.assertEqual(len(masked), len("  Started as " + samples) + sum(1 for ch in samples if rec.unicodedata.east_asian_width(ch) in "WF"))

    def test_every_enclosed_or_squared_letter_in_unicode_is_masked_and_ordinary_text_is_not_touched(self):
        import sys
        import unicodedata
        words = ("CIRCLED", "SQUARED", "SQUARE ", "PARENTHESIZED", "REGIONAL INDICATOR")
        missed = []
        for cp in range(sys.maxunicode + 1):
            ch = chr(cp)
            name = unicodedata.name(ch, "")
            if not name or not any(w in name for w in words):
                continue
            spells = ch.isalnum() or any(c.isalnum() for c in unicodedata.normalize("NFKC", ch)) or "LETTER" in name
            if spells and rec._letters(ch, "x") == ch:
                missed.append(f"U+{cp:04X} {name}")
        self.assertEqual(missed, [])
        self.assertEqual(rec._letters("Ab 12, (x) - ! ? · → ★ ■ ⊕", "x"), "xx xx, (x) - ! ? · → ★ ■ ⊕")
        self.assertEqual(rec._letters("\u2460\u2474\u24ea", "x"), "xxx", "circled and parenthesised digits are masked as before")

class DefaultIsMasked(unittest.TestCase):
    """Everything is masked unless it is an exact known phrase of the screen, on every line."""
    NAMES = ("priya.raman@initech-global.example", "priya.raman@initech-global.example (Initech Global Holdings)",
             "Priya Raman", "Priya Raman (Initech Global Holdings)", "Initech (EU) Holdings")
    SECRET_WORDS = ("priya", "raman", "initech", "global", "holdings")
    LINES = (
        "Started as {n}", "Logged in as {n}", "Copy to {n} and continue", "Continue, and don't ask again for {n}",
        "Continue, and don't ask again for {n} → {m}", "Copy this session to {n}?", "Continue this session as {n}",
        "Continuing this conversation under {n}", "You won't be asked again for {n}",
        "You won't be asked again about sessions started as {n} while you're logged in as {m}.",
        "Please ask {n} about it", "{n}", "x{n}y and {m}",
    )

    def test_every_line_with_a_name_in_every_place_it_can_stand_keeps_no_name_and_its_width(self):
        count = 0
        for template in self.LINES:
            for n in self.NAMES:
                for m in self.NAMES:
                    line = "  " + template.format(n=n, m=m)
                    masked = rec.mask_line(line, rec._Names())
                    with self.subTest(line=line):
                        self.assertEqual(len(masked), len(line))
                        for word in self.SECRET_WORDS:
                            self.assertNotIn(word, masked.lower())
                    count += 1
        self.assertGreaterEqual(count, 300)

    def test_the_fixed_text_around_a_name_stays_readable_and_a_line_nobody_foresaw_keeps_only_its_shape(self):
        names = rec._Names()
        self.assertEqual(rec.mask_line("  Continue, and don't ask again for Priya Raman", names),
                         "  Continue, and don't ask again for xxxxx xxxxx")
        self.assertEqual(rec.mask_line("  Continuing this conversation under Priya Raman", names),
                         "  Continuing this conversation under xxxxx xxxxx")
        self.assertEqual(rec.mask_line("  Started as another account", names), "  Started as another account")
        self.assertEqual(rec.mask_line("  Enter to confirm · Esc to exit", names), "  Enter to confirm · Esc to exit")
        self.assertEqual(rec.mask_line("  Your Initech trial ends 12 Dec", names), "  xxxx xxxxxxx xxxxx xxxx xx xxx")

    def test_a_name_that_only_looks_like_part_of_a_phrase_is_masked(self):
        names = rec._Names()
        self.assertEqual(rec.mask_line("  Continued Priya", names), "  xxxxxxxxx xxxxx")
        self.assertEqual(rec.mask_line("  Go Backwards", names), "  xx xxxxxxxxx")


class Record(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)

    def files(self):
        return sorted((self.ws / "state" / "account-screens").glob("*.json"))

    def test_one_file_per_distinct_drawing_with_width_version_and_decision(self):
        path = rec.record(self.ws, screen(), width=80, version="2.1.99", decided="answered")
        self.assertEqual(self.files(), [path])
        data = json.loads(path.read_text())
        self.assertEqual((data["width"], data["claude_code"], data["decided"]), (80, "2.1.99", "answered"))
        text = path.read_text().lower()
        for word in SECRETS:
            self.assertNotIn(word, text)
        self.assertIsNone(rec.record(self.ws, screen(), width=80, version="2.1.99", decided="again"), "the same drawing: nothing new")
        self.assertEqual(len(self.files()), 1)
        rec.record(self.ws, screen(extra=("  more",)), width=80, version="v", decided="x")
        self.assertEqual(len(self.files()), 2)

    def test_the_same_drawing_of_other_names_is_one_drawing(self):
        rec.record(self.ws, screen(), width=80, version="v", decided="a")
        rec.record(self.ws, screen(started=f"{LEFT.replace('maria', 'mario')} ({TEAM.replace('Acme', 'Ecma')})",
                                     shown=f"{TO.replace('mgonzalez', 'mgonzalaz')} ({TEAM2.replace('Family', 'Famyly')})"),
                   width=80, version="v", decided="b")
        self.assertEqual(len(self.files()), 1, "only the placeholders are kept, so the same shape is the same file")

    def test_at_most_a_handful_are_kept_and_the_oldest_go(self):
        for i in range(rec.KEEP + 3):
            rec.record(self.ws, screen(extra=(f"  line {'x' * i}",)), width=80, version="v", decided=str(i), now=1000 + i)
            time.sleep(0.01)
        self.assertEqual(len(self.files()), rec.KEEP)
        decided = {json.loads(p.read_text())["decided"] for p in self.files()}
        self.assertNotIn("0", decided)
        self.assertIn(str(rec.KEEP + 2), decided)

    def test_nothing_is_written_for_other_screens_and_the_width_is_asked_only_when_writing(self):
        asked = []
        self.assertIsNone(rec.record(self.ws, "✻ Worked for 3s\n❯ \n", width=lambda: asked.append(1), version="v", decided="x"))
        self.assertEqual((self.files(), asked), ([], []))
        rec.record(self.ws, screen(), width=lambda: asked.append(1) or 80, version="v", decided="x")
        rec.record(self.ws, screen(), width=lambda: asked.append(1) or 80, version="v", decided="x")
        self.assertEqual(len(asked), 1, "the second look asks nobody")

    def test_the_folder_and_files_are_the_owners_alone(self):
        path = rec.record(self.ws, screen(), width=80, version="v", decided="x")
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(path.parent.stat().st_mode & 0o777), "0o700")
        self.assertEqual(path.parent, self.ws / "state" / "account-screens")

    def test_a_record_that_cannot_be_kept_never_raises(self):
        with mock.patch("workspace_default.write_status", side_effect=OSError("disk full")):
            self.assertIsNone(rec.record(self.ws, screen(), width=80, version="v", decided="x"))
        self.assertIsNone(rec.record(Path("/proc/none/x"), screen(), width=80, version="v", decided="x"))


class Monitor(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name) / "ws"
        for d in ("state", "tasks", "results"):
            (self.ws / d).mkdir(parents=True)
        M._CLAUDE_VERSION[:] = ["2.1.99"]
        self.addCleanup(lambda: M._CLAUDE_VERSION.clear())

    def step(self, prompt, kind=sag.KIND, info=None):
        lookup = lambda script, ws, seat, account=None: info or {"status": "none", "why": "no-record"}  # noqa: E731
        return M.account_dialog_step({}, self.ws, "x", "/tmp/none.sock", "sutando-core", "", "claude", "blocked-human", kind,
                                     prompt, True, lookup=lookup)

    def files(self):
        return list((self.ws / "state" / "account-screens").glob("*.json"))

    def test_a_refused_screen_is_recorded_with_what_was_decided_and_nothing_secret(self):
        self.step(screen().replace("Esc to exit", "Esc to exit"))
        [path] = self.files()
        data = json.loads(path.read_text())
        self.assertEqual(data["claude_code"], "2.1.99")
        self.assertTrue(data["decided"])
        text = path.read_text().lower()
        for word in SECRETS:
            self.assertNotIn(word, text)

    def test_the_version_is_read_once_and_an_unknown_version_and_width_are_recorded_as_unknown(self):
        M._CLAUDE_VERSION.clear()
        run = mock.Mock(return_value=mock.Mock(stdout="2.1.99 (Claude Code)\n"))
        with mock.patch.object(M.subprocess, "run", run):
            self.assertEqual((M._claude_version(), M._claude_version()), ("2.1.99 (Claude Code)",) * 2)
            self.assertEqual(run.call_count, 1, "asked once per monitor process")
        M._CLAUDE_VERSION.clear()
        with mock.patch.object(M.subprocess, "run", side_effect=OSError("no claude")):
            self.assertIsNone(M._claude_version())
        M._CLAUDE_VERSION[:] = [None]
        with mock.patch.object(M, "read_with_width", return_value=None):
            self.step(screen())
        [path] = self.files()
        data = json.loads(path.read_text())
        self.assertEqual((data["width"], data["claude_code"]), (None, None))
        M._CLAUDE_VERSION[:] = ["2.1.99"]

    def test_the_recorded_width_is_the_one_read_with_the_screen_and_only_when_that_read_shows_it(self):
        ws_read = lambda text, width: (text, M.sag.Pane("%1", 42, "claude"), width)  # noqa: E731
        with mock.patch.object(M, "read_with_width", return_value=ws_read(screen(), 77)):
            self.step(screen())
        [path] = self.files()
        self.assertEqual(json.loads(path.read_text())["width"], 77)
        path.unlink()
        # the screen is already gone from the read (answered): the width of that read says nothing about the drawing
        with mock.patch.object(M, "read_with_width", return_value=ws_read("✻ Worked for 3s\n❯ \n", 55)):
            self.step(screen())
        [path] = self.files()
        self.assertIsNone(json.loads(path.read_text())["width"])

    def test_a_recorder_that_raises_never_disturbs_the_monitor_step(self):
        with mock.patch("delivery.account_screen_record.record", side_effect=RuntimeError("boom")):
            acted, memo, card = self.step(screen())
        self.assertFalse(acted)
        self.assertTrue(card["why"])

    def test_an_unclosed_organisation_is_masked_by_shape(self):
        masked = rec.mask(screen(shown=f"{TO} (Gonzalez Family"))
        self.assertNotIn("Gonzalez", "\n".join(masked))
        self.assertNotIn("mgonzalez", "\n".join(masked))

    def test_text_after_the_account_on_a_started_as_or_logged_in_line_keeps_only_its_shape(self):
        masked = "\n".join(rec.mask(screen(started=f"{LEFT} ({TEAM}) · Acme Corp", shown=f"{TO} ({TEAM2}) last used by Maria")))
        self.assertNotIn("Maria", masked)
        self.assertNotIn("Acme Corp", masked)

    def test_another_kind_of_screen_writes_nothing(self):
        self.step("✻ Worked for 3s\n❯ \n", kind=None)
        self.step(screen(), kind="unknown")
        self.assertEqual(self.files(), [])


if __name__ == "__main__":
    unittest.main()
