#!/usr/bin/env python3
"""What becomes of "continue" when the session changes right after one of the sender's looks at it, on a real tmux server.

Nothing here is left to timing: the sender's tmux is a shim that makes the change happen after the n-th look and before the
sender hears of that look. So each key is asked for on a screen that has changed since.

Run: python3 tests/tmux-send-line-on-cue.test.py
"""
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.claude_pane import HAS_TMUX, MODE, RULE, SENDER, OnTmux  # noqa: E402

# A look is a command that captures the screen.
SHIM = '''#!/usr/bin/env bash
case " $* " in *capture-pane*)
  out="$("$REAL_TMUX" "$@"; echo "rc=$?")"
  n=$(( $(cat "$CUE_DIR/looks" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$CUE_DIR/looks"
  [ ! -e "$CUE_DIR/cue$n" ] || . "$CUE_DIR/cue$n"
  printf '%s' "${out%rc=*}"; exit "${out##*rc=}" ;;
esac
exec "$REAL_TMUX" "$@"
'''
UNKNOWN = RULE + "  Delete it? (yes/no)\n" + MODE
# The looks of a send with nothing in its way: at the session, before the typing, for the drawn word, before the Enter.
FIRST, BEFORE_TYPING, DRAWN, BEFORE_ENTER = 1, 2, 3, 4


@unittest.skipUnless(HAS_TMUX, "tmux not installed")
class OnCue(OnTmux):
    def cued(self, make=lambda t: {}, rows=RULE + MODE, **say):
        """The sender's exit, and what the pane shows and got then. `make(self)`: {look: shell lines run right after it}."""
        self.pane(rows=rows, helpers=True, **say)
        (self.dir / "bin").mkdir()
        shim = self.dir / "bin" / "tmux"
        shim.write_text(SHIM)
        shim.chmod(0o755)
        for look, lines in make(self).items():
            (self.dir / f"cue{look}").write_text(lines)
        env = {**os.environ, "PATH": f"{self.dir}/bin:{os.environ['PATH']}", "REAL_TMUX": shutil.which("tmux"), "CUE_DIR": str(self.dir)}
        r = subprocess.run(["bash", SENDER, self.SEAT, "continue", "--socket", self.sock, "--refuse-if-pending", "--require-stopped"],
                           env=env, capture_output=True, text=True, timeout=120)
        self.said = r.stderr
        return r.returncode, self.box(), self.got("enters"), self.got()

    def shows(self, text):
        return f'until "$REAL_TMUX" -S {self.sock} capture-pane -p -t {self.SEAT} | grep -qF -- "{text}"; do sleep 0.05; done\n'

    def types(self, words):
        return f'"$REAL_TMUX" -S {self.sock} send-keys -t {self.SEAT} -l "{words}"\n' + self.shows(words)

    def presses_enter(self):
        return f'"$REAL_TMUX" -S {self.sock} send-keys -t {self.SEAT} Enter\nuntil [ -e "$CUE_DIR/taken" ]; do sleep 0.05; done\n'

    def draws(self, rows, sign):
        (self.dir / f"rows-{sign[:4]}").write_text(rows)
        return f'cp "$CUE_DIR/rows-{sign[:4]}" "$CUE_DIR/next"; mv "$CUE_DIR/next" "$CUE_DIR/below"\n' + self.shows(sign)

    def test_with_nothing_on_cue_the_word_goes_out_after_four_looks(self):
        self.assertEqual(self.cued(), (0, "", "x", "continue\n"), self.said)
        self.assertGreaterEqual(int((self.dir / "looks").read_text()), 4)

    def test_somebody_types_right_before_our_typing(self):
        """The empty box was seen, then their words stand in it: ours is not put behind them."""
        got = self.cued(lambda t: {BEFORE_TYPING: t.types("and stop")})
        self.assertEqual(got, (5, "and stop", "", ""), self.said)

    def test_whatever_look_it_comes_after_no_words_of_a_person_are_mixed_with_ours_or_sent(self):
        def types(pane, look):
            return pane.cued(lambda t: {look: t.types("and stop")})
        for look, (code, box, enters, taken), said in self.each(types, range(FIRST, BEFORE_ENTER + 2)):
            with self.subTest(look):
                self.assertIn((code, box, taken), ((5, "and stop", ""), (9, "continueand stop", ""), (0, "and stop", "continue\n")), said)

    def test_an_unknown_row_goes_as_somebody_types(self):
        """The first look refuses for the row; on the next the rows are known, but the box is no longer empty."""
        got = self.cued(lambda t: {BEFORE_TYPING: t.types("and stop") + t.draws(RULE + MODE, "bypass")}, rows=UNKNOWN)
        self.assertEqual(got, (5, "and stop", "", ""), self.said)

    def test_an_unknown_row_goes_as_the_session_goes_on(self):
        got = self.cued(lambda t: {BEFORE_TYPING: 'touch "$CUE_DIR/go_on"\n' + t.shows("Thinking") + t.draws(RULE + MODE, "bypass")},
                            rows=UNKNOWN)
        self.assertEqual(got, (8, "", "", ""), self.said)

    def test_an_unknown_row_comes_while_the_word_is_drawn_or_the_screen_settles(self):
        for look in (BEFORE_TYPING, DRAWN):
            with self.subTest(look):
                got = self.cued(lambda t: {look: t.draws(UNKNOWN, "Delete it")})
                self.assertEqual(got, (10, "", "", ""), self.said)
                self.assertIn("an unknown line stands below its input box: 'Delete it? (yes/no)'", self.said)

    def test_the_last_look_gets_no_answer(self):
        """One late look hangs for longer than a look may take. Our word goes all the same; not once somebody typed behind it,
        and where they sent it meanwhile, that is no "nothing went" (10), or the caller sends it again."""
        def late(t, then):
            hang = ('[ -e "$CUE_DIR/hung" ] || { [ $(($(date +%s) - $(cat "$CUE_DIR/began"))) -lt 7 ] || { touch "$CUE_DIR/hung"\n'
                    + then + 'exec sleep 6; }; }\n')
            return {BEFORE_TYPING: 'date +%s > "$CUE_DIR/began"\n' + t.draws(UNKNOWN, "Delete it"), **{n: hang for n in range(BEFORE_ENTER, 60)}}

        def go(pane, typed):
            got = pane.cued(lambda t: late(t, {"words": t.types(" with the"), "enter": t.presses_enter(), "": ""}[typed]))
            return got, (pane.dir / "hung").exists()
        for typed, (got, hung), said in self.each(go, ("", "words", "enter")):
            with self.subTest(typed=typed):
                self.assertTrue(hung, "no look was held")
                self.assertEqual(got, {"words": (9, "continue with the", "", ""), "enter": (9, "", "x", "continue\n"), "": (10, "", "", "")}[typed], said)

    def test_somebody_types_behind_our_word_at_every_later_look(self):
        for look in (DRAWN, BEFORE_ENTER):
            with self.subTest(look):
                got = self.cued(lambda t: {look: t.types(" with the")})
                self.assertEqual(got, (9, "continue with the", "", ""), self.said)

    def test_the_session_goes_on_while_our_word_stands_there(self):
        got = self.cued(lambda t: {DRAWN: 'touch "$CUE_DIR/go_on"\n' + t.shows("Thinking")})
        self.assertEqual(got, (10, "", "", ""), self.said)

    def test_a_second_enter_is_asked_for_anew(self):
        """The first Enter was not taken; then a row comes, or somebody types, right after a look that found the word alone."""
        for what, want in ((lambda t: t.draws(UNKNOWN, "Delete it"), (10, "", "x", "")),
                           (lambda t: t.types(" with the"), (9, "continue with the", "x", ""))):
            got = self.cued(lambda t: {BEFORE_ENTER + 1: what(t)}, ignore=99)
            self.assertEqual(got, want, self.said)


if __name__ == "__main__":
    unittest.main()
