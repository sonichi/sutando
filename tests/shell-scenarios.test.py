#!/usr/bin/env python3
"""skills/flaky-to-author/scripts/shell_scenarios.py: the checks a shell suite names.

- The title is the argument the suite's own reporter prints after ok/PASS/FAIL, wherever that
  argument sits (through a local, a shift, printf, or another reporter), or a title echoed directly.
- A variable part reads as `…`, so a name survives from run to run; a title that is mostly
  variable names nothing. Comments, heredocs, strings and reporter bodies hold no check.
- ok/bad pairs are one check; a title that can pass in two places stays two, so nobody is named.
- A file with no shell shebang, or one that doesn't lex, gives none.
- The real suites: nearly all name their checks, and the names match what a suite prints.
"""
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "skills" / "flaky-to-author" / "scripts"))
import flaky_key as fk  # noqa: E402
import shell_scenarios as sh  # noqa: E402

CHECK = 'check() { if [ "$1" = "0" ]; then echo "  ok  $2"; else echo "  FAIL $2"; fi; }\n'
OK_BAD = 'ok()  { printf \'  ok   %s\\n\' "$1"; }\nbad() { printf \'  FAIL %s %s\\n\' "$1" "${2:-}"; }\n'


def titles(body: str, head: str = "#!/usr/bin/env bash\n") -> list:
    return [t for t, _ in sh.shell_scenarios(head + body)]


class Titles(unittest.TestCase):
    def test_the_reporter_says_which_argument_is_the_title(self):
        cases = {
            CHECK + 'check $? "waits for the port"\n': ["waits for the port"],
            OK_BAD + '[ -f x ] && ok "the file exists" || bad "the file exists" "missing"\n': ["the file exists"],
            'say() { if [ "$1" = ok ]; then echo "  ok: $2"; else echo "  FAIL: $2"; fi; }\n'
            'say ok "a probe is bounded"\n': ["a probe is bounded"],
            'assert_eq() {\n  local desc="$1" want="$2" got="$3"\n  if [ "$want" = "$got" ]; then echo "  OK: $desc"\n'
            '  else echo "  FAIL: $desc — expected \'$want\'"; fi\n}\nassert_eq "one alert is sent" 1 "$n"\n':
                ["one alert is sent"],
            'run_case() {\n  local cmd="$1"; shift\n  local name="$1"\n  if $cmd; then echo "PASS: $name"; '
            'else echo "FAIL: $name"; fi\n}\nrun_case true "shifted title"\n': ["shifted title"],
            OK_BAD + 'check() { if [ "$1" = 0 ]; then ok "$2"; else bad "$2"; fi; }\ncheck $? "through ok and bad"\n':
                ["through ok and bad"],
            "ok() { printf 'ok   - %s\\n' \"$1\"; }\nok 'a dash before the title'\n": ["a dash before the title"],
            'if [ -d d ]; then echo "  OK: the folder is made"; else echo "  FAIL: the folder is made"; fi\n':
                ["the folder is made"],
        }
        for body, want in cases.items():
            with self.subTest(want=want):
                self.assertEqual(titles(body), want)

    def test_a_variable_part_reads_the_same_in_every_run(self):
        body = CHECK + 'check $? "skips the wait (fast path, ${_elapsed}s elapsed)"\n' \
                       'check $? "re-polled ($(cat "$T/probes" 2>/dev/null || echo 0) probes, `date`)"\n' \
                       "check $? 'costs $5 and \"quoted\"'\n" \
                       'check $? "keeps \\$HOME and \\"quotes\\" as text"\n'
        self.assertEqual(titles(body), ["skips the wait (fast path, …s elapsed)", "re-polled (… probes, …)",
                                        'costs $5 and "quoted"', 'keeps $HOME and "quotes" as text'])

    def test_a_title_that_is_mostly_variable_names_nothing(self):
        self.assertEqual(titles(CHECK + 'check $? "$name"\ncheck $? "13"\ncheck 0 "case $i"\ncheck 0 "${a}: ${b} ok"\n'), [])

    def test_what_is_not_a_check_is_not_listed(self):
        body = CHECK + ('# check $? "in a comment"\n'
                        'cat > stub <<\'EOF\'\ncheck $? "in a heredoc"\necho "FAIL: printed by a stub"\nEOF\n'
                        'x="check 0 \'in a string\'"\n'
                        'printf \'#!/bin/sh\\necho "FAIL: written to a stub"\\n\' > stub\n'
                        'echo "FAIL — $fail failed, $pass passed"\necho "PASS"\necho "okay: not a verdict"\n'
                        'echo "$out" | grep -q "FAIL: text searched for"\n')
        self.assertEqual(titles(body), [])

    def test_a_reporter_this_file_does_not_define_is_not_guessed(self):
        self.assertEqual(titles('. ./lib.sh\ncheck $? "defined elsewhere"\nassert_eq "also elsewhere" 1 1\n'), [])
        swapped = 'check() { if $x; then echo "ok $1"; else echo "FAIL $2"; fi; }\ncheck "one" "two"\n'
        self.assertEqual(titles(swapped), [], "its two verdicts take the title from different arguments")

    def test_only_a_file_that_is_and_reads_as_shell_counts(self):
        body = CHECK + 'check $? "waits for the port"\n'
        for head in ("", "#!/usr/bin/env python3\n", "#!/usr/bin/env node\n", "\n#!/bin/bash\n"):
            self.assertEqual(titles(body, head), [], repr(head))
        self.assertEqual(titles(body, "#!/bin/sh\n"), ["waits for the port"])
        for broken in ('echo "never closed\n', "x=$(never closed\n", "y='never closed\n"):
            self.assertEqual(titles(body + broken), [], broken)
            self.assertTrue(sh.unreadable("#!/bin/bash\n" + body + broken), broken)
        for fine in ("#!/bin/bash\n" + body, "#!/bin/bash\n", "def test_a():\n    x = 'don\\'t'\n", "it's prose", ""):
            self.assertFalse(sh.unreadable(fine), "read, or not a shell suite")


class Extent(unittest.TestCase):
    TEXT = "#!/bin/bash\n" + CHECK + ('\n# 1. The first.\nout=$(run a)\ncheck $? "the first check"\n'
                                      '[ -z "$out" ]\ncheck $? "the second check"\n\nsetup\n\n'
                                      '# 3.\nif run c; then\n  echo "  OK: the third check"\nelse\n'
                                      '  echo "  FAIL: the third check"\nfi\n')

    def test_a_check_is_the_lines_that_make_and_report_it(self):
        lines = self.TEXT.splitlines()
        def at(title):
            first, last = sh.shell_extent(self.TEXT, title)
            return lines[first - 1:last]
        self.assertEqual(at("the first check"), lines[3:6])
        self.assertEqual(at("the second check"), lines[6:8])
        self.assertEqual(at("the third check")[0], "# 3.")
        self.assertIn('  echo "  FAIL: the third check"', at("the third check"))

    def test_a_title_that_passes_in_two_places_is_two_scenarios(self):
        body = OK_BAD + 'a && ok "same name" || bad "same name"\nb && ok "same name" || bad "same name"\n'
        self.assertEqual(titles(body), ["same name", "same name"])
        body = OK_BAD + 'a || { bad "one name"; exit; }\nb || { bad "one name"; exit; }\nok "one name"\n'
        self.assertEqual(titles(body), ["one name"])


class WrittenName(unittest.TestCase):
    TEXT = "#!/bin/bash\n" + CHECK + ('check $? "waits at most (${s}s)"\ncheck $? "copies $n files to $d"\n'
                                      'check $? "copies $n files to the vault"\n')

    def test_the_printed_name_finds_the_written_one(self):
        self.assertEqual(fk.written_name(self.TEXT, "waits at most (6s)"), "waits at most (…s)")
        self.assertEqual(fk.written_name(self.TEXT, "waits at most (…s)"), "waits at most (…s)")

    def test_a_name_no_check_or_more_than_one_prints_is_left_alone(self):
        for name in ("waits at most", "waits at most (6s) and more", "copies 3 files to the vault", "test_x"):
            self.assertEqual(fk.written_name(self.TEXT, name), name)

    def test_other_languages_are_never_matched_loosely(self):
        self.assertEqual(fk.written_name("def test_a():\n    pass\n", "test_ab"), "test_ab")
        self.assertEqual(fk.written_name('test("a … title of its own", f);\n', "a 1 title of its own"),
                         "a 1 title of its own")


class Printed(unittest.TestCase):
    def test_fixed_text_in_order_and_anything_for_the_rest(self):
        for title, name, want in (("waits (…s)", "waits (6s)", True), ("waits (…s)", "waits (6s) twice", False),
                                  ("… of … done", "3 of 4 done", True), ("a … b", "a b", False), ("aba…aba", "aba", False),
                                  ("plain", "plain", True), ("plain", "plainer", False), ("a …", "a x\ny", False)):
            self.assertEqual(sh.printed_as(title, name), want, (title, name))

    def test_prose_that_names_a_printed_title(self):
        for title, prose, want in (
                ("waits (…s)", "the check Waits (6s) failed", True), ("waits (…s)", "awaits (6s)", False),
                ("waits (…s)", "waits\n(6s)", False), ("…s elapsed", "it took 6s elapsed", True),
                ("polls … times", "polls 3 timesheets, then 4 times", True), ("polls … times", "polls 3 timesheets", False),
                ("no variable", "no variable", False)):
            self.assertEqual(sh.named_in(title, prose), want, (title, prose))

    def test_a_title_of_many_variable_parts_stays_fast(self):
        start = time.monotonic()
        self.assertFalse(sh.named_in("a…" * 40 + "zz", "a " * 100_000))
        self.assertFalse(sh.printed_as("a…" * 40 + "zz", "a " * 100_000))
        self.assertLess(time.monotonic() - start, 5)


class RealSuites(unittest.TestCase):
    def test_nearly_every_shell_suite_names_its_checks(self):
        suites = sorted(p for p in (REPO / "tests").rglob("*.test.sh") if "node_modules" not in p.parts)
        silent = [p.name for p in suites if not sh.shell_scenarios(p.read_text(errors="replace"))]
        self.assertGreater(len(suites), 100)
        self.assertLess(len(silent), len(suites) * 0.15, silent)
        self.assertEqual([p.name for p in suites if sh.unreadable(p.read_text(errors="replace"))], [])

    def test_every_check_a_suite_prints_is_one_it_names(self):
        for name in ("host-label-scutil-bash", "gitignore-editor-swap-files", "migration-safety-helpers", "gather-remote"):
            path = REPO / "tests" / f"{name}.test.sh"
            with self.subTest(suite=name):
                run = subprocess.run(["bash", str(path)], capture_output=True, text=True, timeout=120)
                printed = re.findall(r"^\s*(?:ok|OK|PASS|FAIL)(?![\w-])[ ]*(?::|- )?[ ]*([A-Za-z].*?)\s*$", run.stdout, re.M)
                named = fk.scenario_titles(path.read_text())
                self.assertGreater(len(printed), 3)
                self.assertEqual([p for p in printed if not any(sh.printed_as(t, p) for t in named)], [])


if __name__ == "__main__":
    unittest.main()
