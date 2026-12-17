#!/usr/bin/env python3
"""skills/flaky-to-author/scripts/flaky_key.py: the identity of a flaky-test tracker issue and the run links it may publish.

- make_key / read_key round-trip any repo, file and scenario, even one holding "-->" or "}";
  a body with no key, a malformed one or one missing a field reads as None.
- key_matches is exact on file and scenario; only the repo ignores case.
- canonical_run accepts only https://github.com/<repo>/actions/runs/<id>[/job/<id>] in the given
  repo and rebuilds it from the ids, so query, fragment and trailing slash never survive.
- runs_in / all_runs find those links in prose, canonical and de-duplicated.
- scenarios / scenario_titles list a test file's scenarios in file order: Python test functions and
  classes, quoted test()/it()/describe() titles (.only/.skip and .each table forms), pytest
  parametrize ids, and the top-level keys of a defineSurface('name', {...}) object, also one held
  in a `const` or spread into it (not a computed key, a nested key or a key in a comment, and
  regex literals do not unbalance it); a call-shaped string counts too, which errs toward refusing.
- cite_line / parse_cites: the `flaky: OWNER/NAME#N FILE::SCENARIO` line a question carries per
  flake; the scenario runs to the end of the line, and only whole lines count.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills" / "flaky-to-author" / "scripts"))
import flaky_key as fk  # noqa: E402


class Key(unittest.TestCase):
    def test_round_trip(self):
        for scenario in ("test_x", "drains the queue", "odd --> }{ name"):
            body = f"text\n\n{fk.make_key('o/r', 'tests/a b.test.ts', scenario)}\n"
            self.assertEqual(fk.read_key(body), {"repo": "o/r", "file": "tests/a b.test.ts",
                                                 "scenario": scenario})

    def test_absent_or_malformed_is_none(self):
        for body in ("", "no key", "<!-- flaky-key {not json} -->",
                     '<!-- flaky-key {"repo": "o/r", "file": "f"} -->', None):
            self.assertIsNone(fk.read_key(body))

    def test_match_is_exact(self):
        key = fk.read_key(fk.make_key("O/R", "tests/t.py", "test_a"))
        self.assertTrue(fk.key_matches(key, "o/r", "tests/t.py", "test_a"))
        self.assertFalse(fk.key_matches(key, "o/r", "tests/t.py", "test_ab"))
        self.assertFalse(fk.key_matches(key, "o/r", "tests/T.py", "test_a"))
        self.assertFalse(fk.key_matches(None, "o/r", "tests/t.py", "test_a"))


class Run(unittest.TestCase):
    def test_canonical(self):
        cases = {
            "https://github.com/o/r/actions/runs/1": "https://github.com/o/r/actions/runs/1",
            "https://GitHub.com/O/R/actions/runs/1/job/2/?x=1#frag": "https://github.com/o/r/actions/runs/1/job/2",
            " https://github.com/o/r/actions/runs/1/ ": "https://github.com/o/r/actions/runs/1",
        }
        for raw, want in cases.items():
            self.assertEqual(fk.canonical_run(raw, "o/r"), want, raw)

    def test_refused(self):
        for raw in ("http://github.com/o/r/actions/runs/1", "https://github.com/o/x/actions/runs/1",
                    "https://github.com.evil.example/o/r/actions/runs/1", "https://u@github.com/o/r/actions/runs/1",
                    "https://github.com/o/r/actions/runs/1/attempts/2", "https://github.com/o/r/actions/runs/abc",
                    "https://github.com/o/r/pull/1", "", None):
            self.assertIsNone(fk.canonical_run(raw, "o/r"), raw)
        self.assertIsNone(fk.canonical_run("https://[github.com/o/r/actions/runs/1", "o/r"))

    def test_runs_in_prose(self):
        text = ("failed in https://github.com/o/r/actions/runs/5?pr=1, again "
                "(https://github.com/o/r/actions/runs/5/job/6) and https://github.com/x/y/actions/runs/7.")
        self.assertEqual(fk.runs_in(text, "o/r"), ["https://github.com/o/r/actions/runs/5",
                                                    "https://github.com/o/r/actions/runs/5/job/6"])

    def test_all_runs_keeps_each_repo(self):
        text = ("https://github.com/O/R/actions/runs/5?x=1 and https://github.com/x/y/actions/runs/7/job/8, "
                "https://github.com/o/r/pull/1")
        self.assertEqual(fk.all_runs(text), ["https://github.com/O/R/actions/runs/5",
                                             "https://github.com/x/y/actions/runs/7/job/8"])


class Cite(unittest.TestCase):
    def test_round_trip_and_rest_of_line_scenario(self):
        line = fk.cite_line("o/r", 12, "tests/t.test.ts", "drains the queue")
        self.assertEqual(line, "flaky: o/r#12 tests/t.test.ts::drains the queue")
        text = f"Skip these?\n{line}\n  flaky: a/b#3 tests/x.py::test_x  \n{line}\n"
        self.assertEqual([(c["repo"], c["number"], c["file"], c["scenario"]) for c in fk.parse_cites(text)],
                         [("o/r", 12, "tests/t.test.ts", "drains the queue"), ("a/b", 3, "tests/x.py", "test_x")])

    def test_only_whole_lines_count(self):
        for text in ("see flaky: o/r#12 tests/t.py::test_a", "flaky: o/r 12 tests/t.py::test_a",
                     "flaky: o/r#12 tests/t.py test_a", "flaky: test_a in tests/t.py"):
            self.assertEqual(fk.parse_cites(text), [], text)



class Titles(unittest.TestCase):
    def test_python_js_and_parameterized_scenarios(self):
        src = ('test("drains the queue", () => {});\nit.only(\'retries once\', async () => {});\n'
               'describe.each([1])(`suite %s`, () => {});\ntest.each`\n a\n ${1}\n`("table %s", () => {});\n'
               'test.skip("drains the queue", () => {});\nconst s = "test(\'not a call\')";\n'
               '@pytest.mark.parametrize("x", [1, 2], ids=["one", "two"])\ndef test_a(x): pass\n'
               'class TestB:\n    async def test_c(self): pass\n    def helper(self): pass\n'
               'CASES = [pytest.param(3, id="three")]\n')
        self.assertEqual(fk.scenario_titles(src),
                         ["drains the queue", "retries once", "suite %s", "table %s", "not a call",
                          "one", "two", "test_a", "TestB", "test_c", "three"])
        self.assertEqual([(t, line, kind) for t, line, kind in fk.scenarios(src) if t in ("table %s", "test_a")],
                         [("table %s", 3, "call"), ("test_a", 10, "def")])
        self.assertEqual(fk.scenario_titles(""), [])

    def test_top_level_keys_of_a_define_surface_object_are_scenarios(self):
        src = ("const helper = { notAScenario: 1 };\n"
               "defineSurface('sample-surface', {\n"
               "  ...spread,\n"
               "  byCard: makeFlow('dm'),\n"
               "  'quoted-name': { desktop: true, run: async (t) => {\n"
               "    const s = `${a}-{`; // },\n"
               "    t.check('x, y: 1', { nested: 1 });\n"
               "  } },\n"
               "  async methodForm(t) {},\n"
               "  shorthand,\n"
               "  /* commented: out, */\n"
               "  byInvoice: makeFlow('room'),\n"
               "});\n"
               "defineSurface('elsewhere', scenarios);\n")
        self.assertEqual(fk.scenarios(src), [("byCard", 3, "key"), ("quoted-name", 4, "key"),
                                             ("methodForm", 8, "key"), ("shorthand", 9, "key"),
                                             ("byInvoice", 11, "key")])

    def test_surface_keys_survive_regex_literals_spreads_and_a_named_object(self):
        src = ("const shared = {\n"
               "  fromSpread: { run: () => /a\\/\\//.test(x) },\n"
               "};\n"
               "const scenarios = {\n"
               "  ...shared,\n"
               "  regexBody: { run: () => { if (x) return /^(a|b)\\(/.test(y); } },\n"
               "  afterRegex: run,\n"
               "};\n"
               "defineSurface('named', scenarios);\n")
        self.assertEqual(fk.scenario_titles(src), ["fromSpread", "regexBody", "afterRegex"])

    def test_surface_keys_skip_comments_and_read_a_regex_after_a_condition(self):
        src = ("// const cases = { disabled: run };\n"
               "/* defineSurface('old', { gone: run }); */\n"
               "const cases = {\n"
               "  active: { run: () => { if (x) /[}]/.test(y); } },\n"
               "  after: run,\n"
               "};\n"
               "defineSurface('s', cases,);\n"
               "// defineSurface('older', { alsoGone: run });\n")
        self.assertEqual(fk.scenario_titles(src), ["active", "after"])

    def test_a_named_object_resolves_only_through_one_top_level_binding(self):
        hoisted = "function build() {\n  defineSurface('s', cases);\n}\nconst cases = { later: run };\n"
        self.assertEqual(fk.scenario_titles(hoisted), ["later"])
        other_object = "const cases = { k: run };\nt.cases = 1;\ndefineSurface('s', cases);\n"
        self.assertEqual(fk.scenario_titles(other_object), ["k"])
        copied = "const cases = { k: run };\nconst all = { ...cases, more: run };\ndefineSurface('s', cases);\n"
        self.assertEqual(fk.scenario_titles(copied), ["k"])
        ambiguous = {
            "helper-local": ("function helper() {\n  const cases = { helperOnly: run };\n  return cases;\n}\n"
                             "const cases = { registered: run };\ndefineSurface('s', cases);\n"),
            "local call": ("const cases = { outer: run };\nfunction build() {\n"
                           "  const cases = { inner: run };\n  defineSurface('s', cases);\n}\n"),
            "redeclared var": ("var cases = { byCard: old };\nconst registered = { ...cases };\n"
                               "var cases = { byCard: replacement };\ndefineSurface('s', registered);\n"),
            "parameter": ("const cases = { phantom: run };\nfunction register(cases) {\n"
                          "  defineSurface('s', cases);\n}\n"),
            "arrow parameter": "const cases = { phantom: run };\nconst f = (cases) => defineSurface('s', cases);\n",
            "import": "import { cases } from './x';\nconst other = { k: run };\ndefineSurface('s', cases);\n",
            "bare arrow parameter": "const cases = { phantom: run };\nconst f = cases => defineSurface('s', cases);\n",
            "destructured": ("const cases = { phantom: run };\nfunction f(mod) {\n  const { cases } = mod;\n"
                             "  defineSurface('s', cases);\n}\n"),
            "reassigned": "let cases = { byCard: old };\ncases = { byCard: cur };\ndefineSurface('s', cases);\n",
            "mutated": "const cases = { a: run };\ncases.b = run;\ndefineSurface('s', cases);\n",
            "typed parameter": ("const cases = { phantom: run };\nfunction register(cases: Cases): void {\n"
                                "  defineSurface('s', cases);\n}\n"),
            "typed arrow": "const cases = { phantom: run };\nconst f = (cases: Cases): void => defineSurface('s', cases);\n",
            "out of scope": "function h() {\n  const cases = { phantom: run };\n}\ndefineSurface('s', cases);\n",
            "read in a condition": "const cases = { k: run };\nif (cases) {\n  defineSurface('s', cases);\n}\n",
            "mutated in a template": ("const cases = { k: old };\nconst msg = `${cases.k = replacement}`;\n"
                                      "defineSurface('s', cases);\n"),
            "mutated in JSX": "const cases = { k: old };\nconst el = <a>{cases.k = replacement}</a>;\ndefineSurface('s', cases);\n",
            "rest parameter": ("const cases = { byCard: oldFlow };\nfunction register({...cases}) {\n"
                               "  defineSurface('s', cases);\n}\n"),
            "rest array parameter": "const cases = { k: run };\nfunction f(...cases) {\n  defineSurface('s', cases);\n}\n",
            "rest in destructuring": ("const cases = { k: run };\nfunction f(m) {\n  const { a, ...cases } = m;\n"
                                      "  defineSurface('s', cases);\n}\n"),
        }
        for label, src in ambiguous.items():
            self.assertEqual(fk.scenario_titles(src), [], label)

    def test_a_regex_after_a_comment_or_a_condition_with_a_quoted_paren(self):
        for body in ("return /* hi */ /[}]/.test(x);", 'if (s === ")") /[}]/.test(y);',
                     "if (/[(]/.test(s)) /[}]/.test(y);", "return `${ {x: '}'}.x }/`;",
                     "for await (const x of xs) /[}]/.test(x);"):
            src = f"defineSurface('s', {{\n  a: () => {{ {body} }},\n  b: run,\n}});\n"
            self.assertEqual(fk.scenario_titles(src), ["a", "b"], body)

    def test_jsx_text_and_a_multiline_division_hide_no_key(self):
        for body in ("return <div>Don't wait</div>;", "return (<A x=\"'\" y={{z: '}'}}>it's {n} <>ok</></A>);",
                     "const ratio = value\n    / (total / 100);"):
            src = f"defineSurface('s', {{\n  a: () => {{ {body} }},\n  b: run,\n}});\n"
            self.assertEqual(fk.scenario_titles(src), ["a", "b"], body)
        self.assertEqual(fk.scenario_titles("defineSurface('s', {\n  a: () => i < n && n > 0,\n  b: run,\n});\n"),
                         ["a", "b"])

    def test_a_division_after_a_postfix_increment_hides_no_key(self):
        for expr in ("const r = n++ / (t / 100);", "x = i-- / 2;", "x = ++i; y = /[}]/.test(z);",
                     "const pct = count! / (total / 100);", "const p = (a.b)! / (t / 2);",
                     "if (ok) !/[}]/.test(s);", "x = y !== /[}]/;", "go()\n!/[}]/.test(s);",
                     "const pct = stats.return / (total / 100);", "x = a?.in / (b / 2);"):
            src = f"defineSurface('s', {{\n  a: () => {{ {expr} }},\n  b: run,\n}});\n"
            self.assertEqual(fk.scenario_titles(src), ["a", "b"], expr)

    def test_a_key_an_unreadable_entry_may_override_is_listed_but_not_sure(self):
        override = "defineSurface('s', {\n  byCard: oldFlow,\n  ['byCard']: currentFlow,\n});\n"
        self.assertEqual([s for s in fk.scenarios(override) if s[2].endswith("key")], [("byCard", 2, "key")])
        for entry in ("[x]: y", "...imported", "...make()"):
            src = f"defineSurface('s', {{\n  a: run,\n  {entry},\n  b: run,\n}});\n"
            self.assertEqual(fk.scenarios(src), [("a", 1, "unsure-key"), ("b", 3, "key")], entry)
        for entry in ("get byCard() { return currentFlow; }", "['by\\u0043ard']: currentFlow",
                      "'by\\u0043ard': currentFlow", "1: run"):
            src = f"defineSurface('s', {{\n  byCard: oldFlow,\n  {entry},\n}});\n"
            self.assertEqual(fk.scenarios(src), [("byCard", 1, "unsure-key")], entry)
        typed = "defineSurface('s', {\n  byCard: make<A, Phantom, B>({ run }),\n  byInvoice: run,\n});\n"
        self.assertEqual({kind for _, _, kind in fk.scenarios(typed)}, {"unsure-key"})
        plain = "defineSurface('s', {\n  a: run,\n  // last\n  b: run,\n});\n"
        self.assertEqual(fk.scenarios(plain), [("a", 1, "key"), ("b", 3, "key")])
        nested = "const extra = { ...imported };\ndefineSurface('s', {\n  byCard: oldFlow,\n  ...extra,\n});\n"
        self.assertEqual(fk.scenarios(nested), [("byCard", 2, "unsure-key")])
        readable = "const extra = { more: run };\ndefineSurface('s', {\n  byCard: oldFlow,\n  ...extra,\n});\n"
        self.assertEqual(fk.scenarios(readable), [("more", 0, "key"), ("byCard", 2, "key")])

    def test_a_comparison_is_not_a_type_argument(self):
        for value in ("count<3 ? makeFlow('dm') : makeFlow('room')", "count<<2", "n<=limit", "a<-1"):
            src = f"defineSurface('s', {{\n  byCard: {value},\n  byInvoice: run,\n}});\n"
            self.assertEqual(fk.scenarios(src), [("byCard", 1, "key"), ("byInvoice", 2, "key")], value)

    def test_a_typescript_generic_is_not_jsx(self):
        for generic in ("const identity = <T>(x: T) => x;", "const id = <T,>(x: T) => <div>Don't</div>;"):
            src = f"{generic}\ndefineSurface('s', {{ byCard: run, byInvoice: run }});\n"
            self.assertEqual(fk.scenario_titles(src), ["byCard", "byInvoice"], generic)

    def test_a_nearest_binding_that_is_not_an_object_resolves_to_nothing(self):
        src = ("const cases = { byCard: old };\nfunction f() {\n  const cases = importedCases;\n"
               "  defineSurface('s', cases);\n}\n")
        self.assertEqual(fk.scenario_titles(src), [])

    def test_a_later_key_overrides_one_from_a_spread(self):
        src = ("const shared = { byCard: old, keep: run };\n"
               "defineSurface('s', {\n  ...shared,\n  byCard: replacement,\n});\n")
        self.assertEqual(fk.scenarios(src), [("keep", 0, "key"), ("byCard", 3, "key")])


if __name__ == "__main__":
    unittest.main()
