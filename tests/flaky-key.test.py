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
  regex literals, after `continue` too, do not unbalance it; a comment may sit between any two
  tokens); a call-shaped string counts too, which errs toward refusing. A key whose object the
  lexer can't be sure of (type arguments or a type assertion in a value, brackets in the file that
  do not pair, a regex right after a "}", an object that spreads itself, a literal that is only part
  of the initializer) is unsure; a file with no defineSurface call is never lexed, and lexing, runs
  of comments and spreads stay near-linear.
- cite_line / parse_cites: the `flaky: OWNER/NAME#N FILE::SCENARIO` line a question carries per
  flake; the scenario runs to the end of the line, and only whole lines count.
"""
import signal
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills" / "flaky-to-author" / "scripts"))
import flaky_key as fk  # noqa: E402
from python_checks import python_check_extent  # noqa: E402


def _generic_tests(n: int) -> str:
    return "import { test } from 'vitest';\n" + "".join(
        f"test('t{i}', () => {{ const id = <T,>(v: T) => v; expect(id(1)).toBe(1); }});\n" for i in range(n))


def _timed(fn, limit: float):
    """(fn's result, seconds it took); fails once `limit` seconds pass instead of running on."""
    def stop(*_):
        raise TimeoutError(f"still running after {limit} s")
    old = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, limit)
    try:
        fk._lexed.cache_clear()
        start = time.monotonic()
        return fn(), time.monotonic() - start
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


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
            "typed parameter": ("const cases = { phantom: run };\nfunction register(cases: Cases): void {\n"
                                "  defineSurface('s', cases);\n}\n"),
            "typed arrow": "const cases = { phantom: run };\nconst f = (cases: Cases): void => defineSurface('s', cases);\n",
            "out of scope": "function h() {\n  const cases = { phantom: run };\n}\ndefineSurface('s', cases);\n",
            "read in a condition": "const cases = { k: run };\nif (cases) {\n  defineSurface('s', cases);\n}\n",
            "rest parameter": ("const cases = { byCard: oldFlow };\nfunction register({...cases}) {\n"
                               "  defineSurface('s', cases);\n}\n"),
            "rest array parameter": "const cases = { k: run };\nfunction f(...cases) {\n  defineSurface('s', cases);\n}\n",
            "rest in destructuring": ("const cases = { k: run };\nfunction f(m) {\n  const { a, ...cases } = m;\n"
                                      "  defineSurface('s', cases);\n}\n"),
        }
        for label, src in ambiguous.items():
            self.assertEqual(fk.scenario_titles(src), [], label)
        mutated = {  # the same binding changed: its declared keys stay listed, none sure
            "a member": ("const cases = { a: run };\ncases.b = run;\ndefineSurface('s', cases);\n", "a"),
            "in a template": ("const cases = { k: old };\nconst msg = `${cases.k = replacement}`;\n"
                              "defineSurface('s', cases);\n", "k"),
            "in JSX": ("const cases = { k: old };\nconst el = <a>{cases.k = replacement}</a>;\n"
                       "defineSurface('s', cases);\n", "k"),
        }
        for label, (src, key) in mutated.items():
            self.assertEqual(fk.scenarios(src), [(key, 0, "unsure-key")], label)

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

    def test_ordinary_comparisons_leave_every_key_sure(self):
        for first in ("count < limit", "count <\n    limit", "count < limit && total > (floor)", "lo < mid > hi",
                      "count < limit || total > (floor)", "count < limit ? total > (floor) : 0"):
            for second in ("total > floor", "total > (floor)", "total >\n    floor"):
                src = f"defineSurface('s', {{\n  first: {first},\n  second: {second},\n  checkout: run,\n}});\n"
                found = [(name, kind) for name, _, kind in fk.scenarios(src)]
                self.assertEqual(found, [("first", "key"), ("second", "key"), ("checkout", "key")], (first, second))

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

    def test_a_generic_or_type_assertion_value_leaves_no_key_sure(self):
        obj = "defineSurface('s', {{\n  a: {value},\n  b: 2,\n}});\n"
        for value, after in (("<T,>(x: T) => x", "// </p>\nfoo(1, c, d)\n"),
                             ("<T,>(x: T) => x", 'const h = "</p>";\nfoo(1, c, d)\n'),
                             ("<any>v", "// </p>\nfoo(1, c, d)\n"), ("<T,>(x: T) => x", "// </p>\n"),
                             ("<any>v", "const h = '</p>';\n")):
            src = obj.format(value=value) + after
            self.assertEqual({kind for _, _, kind in fk.scenarios(src)}, {"unsure-key"}, src)

    def test_a_jsx_span_past_the_objects_close_leaves_no_key_sure(self):
        src = ("describe('d', () => {\n  test('x', () => {\n    defineSurface('s', {\n"
               "      a: <Foo>bar('{{'),\n      b: 2,\n    });\n  }); // </b>\n});\n")
        self.assertEqual([s for s in fk.scenarios(src) if s[2].endswith("key")], [("a", 3, "unsure-key")])

    def test_a_named_object_resolves_only_when_the_literal_is_the_whole_initializer(self):
        for decl in ("const cases = { mobile: { checkout: run } }.mobile;",
                     "const cases = { mobile: { checkout: run } }\n  .mobile;",
                     "const cases = { a: run } || other;", "const cases = { a: run }['a'];",
                     "const cases = { a: run } /* c */.a;", "const cases = { a: run }\n// c\n  .a;"):
            self.assertEqual(fk.scenario_titles(f"{decl}\ndefineSurface('shop', cases);\n"), [], decl)
        for decl in ("const cases = { a: run };", "const cases = { a: run }", "const cases = { a: run } as const;",
                     "const cases = { a: run }, other = 1;", "const cases = { a: run } // the scenarios",
                     "const cases = { a: run }\n\n// register it\n/* here */"):
            self.assertEqual(fk.scenario_titles(f"{decl}\ndefineSurface('shop', cases);\n"), ["a"], decl)
        self.assertEqual(fk.scenario_titles("defineSurface('shop', { mobile: { checkout: run } }.mobile);\n"), [])
        for call in ("defineSurface('shop', { a: run }, options);", "defineSurface('shop', { a: run } /* c */);",
                     "defineSurface('shop', { a: run } as const);"):
            self.assertEqual(fk.scenario_titles(call), ["a"], call)
        for call in ("defineSurface('shop', cases, options);", "defineSurface('shop', cases /* c */, { retries: 2 });",
                     "defineSurface('shop', cases,\n  options,\n);"):
            self.assertEqual(fk.scenario_titles(f"const cases = {{ a: run }};\n{call}\n"), ["a"], call)
        for call in ("defineSurface('shop', cases.mobile, options);", "defineSurface('shop', cases || other, options);"):
            self.assertEqual(fk.scenario_titles(f"const cases = {{ a: run }};\n{call}\n"), [], call)

    def test_spaced_type_arguments_leave_no_key_sure(self):
        for value in ("makeFlow <Context, Extra>({\n    run: () => go(),\n  })",
                      "makeFlow<\n    Context,\n    Extra,\n  >({ run })", "makeFlow < Context, Extra > ({ run })",
                      "make <A, Phantom, B>({ run })", "make <A, Array <B> > /* c */ ({ run })",
                      "make <A <B <C>>, Extra>({ run })", "make <A <B <C <D>>>, Extra> ({ run })"):
            src = f"defineSurface('s', {{\n  byCard: {value},\n  byInvoice: run,\n}});\n"
            self.assertEqual({kind for _, _, kind in fk.scenarios(src)}, {"unsure-key"}, value)

    def test_a_property_named_define_surface_is_not_a_call(self):
        for call in ("x.defineSurface('s', { a: 1 });", "x?.defineSurface('s', { a: 1 });",
                     "x.\n  defineSurface('s', { a: 1 });", "const cases = { a: 1 };\nx.defineSurface('s', cases);",
                     "x. /* c */ defineSurface('s', { a: 1 });", "x // c\n  .defineSurface('s', { a: 1 });"):
            self.assertEqual(fk.scenario_titles(call), [], call)

    def test_of_divides_outside_a_for_header(self):
        src = "defineSurface('s', { a: of / 2, c: of / 3, b: 2 });\n"
        self.assertEqual(fk.scenarios(src), [("a", 0, "key"), ("c", 0, "key"), ("b", 0, "key")])
        loop = "defineSurface('s', {\n  a: () => { for (const x of /[}]/.exec(s)) go(x); },\n  b: run,\n});\n"
        self.assertEqual(fk.scenario_titles(loop), ["a", "b"])

    def test_of_named_in_a_for_header_divides(self):
        for header in ("; of / 2, cases.byCard = replacement, /foo/.exec('bar');",
                       "of / 2, cases.byCard = replacement, /foo/.exec('bar');;",
                       "let i = of / 2, j = (cases.byCard = replacement, /foo/.exec('bar')); ;"):
            src = (f"const cases = {{ byCard: old }};\nlet of = 10;\nfor ({header}) {{}}\n"
                   "defineSurface('s', cases);\n")
            self.assertEqual(fk.scenarios(src), [("byCard", 0, "unsure-key")], header)  # the mutation is seen
            self.assertEqual(fk.scenarios(src.replace("cases.byCard", "other")), [("byCard", 0, "key")], header)
        for loop in ("for (const of of /[}]/.exec(s)) go(of);", "for ([a, b] of /[}]/.exec(s)) go(a);",
                     "for (x of /[}]/.exec(s)) go(x);", "for (obj.item of /[}]/.exec(s)) go(obj);",
                     "for (obj['k'] of /[}]/.exec(s)) go(obj);", "for (x /* c */ of /[}]/.exec(s)) go(x);",
                     "for (obj.of of /[}]/.exec(s)) go(obj);", "for (x! of /[}]/.exec(s)) go(x);"):
            src = f"defineSurface('s', {{\n  a: () => {{ {loop} }},\n  b: run,\n}});\n"
            self.assertEqual(fk.scenario_titles(src), ["a", "b"], loop)

    def test_a_regex_after_break_or_continue_hides_no_key(self):
        for word in ("continue", "break", "debugger", "continue outer", "break /* c */ outer"):
            src = ("defineSurface('s', {\n  byCard: () => {\n    outer: for (const text of texts) {\n"
                   f"      if (!text) {word}\n      /[}}]/.test(text)\n    }}\n  }},\n  byInvoice: run,\n}});\n")
            self.assertEqual(fk.scenarios(src), [("byCard", 1, "key"), ("byInvoice", 7, "key")], word)
            self.assertEqual(fk.key_extent(src, "byCard", 1), (2, 7), word)
        divides = ("defineSurface('s', {\n  byCard: () => {\n    for (;;) {\n      if (done) continue\n      total\n"
                   "      / (a / 2)\n    }\n  },\n  b: run,\n});\n")  # a name on the next line is no label
        self.assertEqual(fk.scenarios(divides), [("byCard", 1, "key"), ("b", 8, "key")])

    def test_a_regex_after_a_closing_brace_leaves_no_key_sure(self):
        divides = "const cases = { k: old };\nconst x = {} / 2; cases.k = replacement; /foo/.test(x);\n"
        block = "const cases = { k: old };\nif (ready) {}\n/[}]/.test(x);\n"
        for src in (divides, block):
            self.assertEqual(fk.scenarios(src + "defineSurface('s', cases);\n"), [("k", 0, "unsure-key")], src)
        alone = "defineSurface('s', { k: run });\nconst n = {} / 2;\n"  # no second "/": it can only divide
        self.assertEqual(fk.scenarios(alone), [("k", 0, "key")])

    def test_a_jsx_closing_tag_inside_a_plain_string_or_comment_leaves_no_key_sure(self):
        for later in ("html('</any>')", 'html("x</any>")', "run, // </any>", "run /* </any> */"):
            src = f"defineSurface('s', {{\n  byCard: <any>value,\n  byInvoice: {later},\n  thirdScenario: run,\n}});\n"
            found = fk.scenarios(src)
            self.assertIn(("byCard", 1, "unsure-key"), found, later)
            self.assertNotIn("key", [kind for _, _, kind in found], later)
        jsx = ("const icon = <i>x</i>;\ndefineSurface('s', {\n  a: <p>{\"it's\"}</p>,\n"
               "  b: <p>\n    it is <b>here</b> // ok\n  </p>,\n  c: <p>x <b>y</b> z</p>,\n});\n")
        self.assertEqual(fk.scenarios(jsx), [("a", 2, "key"), ("b", 3, "key"), ("c", 6, "key")])
        apostrophe = "defineSurface('s', {\n  a: <p>don't</p>,\n  b: run,\n});\n"  # read like the cast above
        self.assertEqual(fk.scenarios(apostrophe), [("a", 1, "unsure-key"), ("b", 2, "unsure-key")])

    def test_a_private_name_is_no_keyword(self):
        mutated = ("const cases = { byCard: old };\nclass C {\n  #return = 1;\n  f() {\n"
                   "    const x = this.#return / 2; cases.byCard = replacement; /foo/.test(x);\n  }\n}\n"
                   "defineSurface('s', cases);\n")
        self.assertEqual(fk.scenarios(mutated), [("byCard", 0, "unsure-key")])  # `cases` is changed: none sure
        inline = "class Page {\n  #return = 1;\n  cases = defineSurface('s', { a: () => this.#return / 2, b: /x/ });\n}\n"
        self.assertEqual(fk.scenarios(inline), [("a", 2, "key"), ("b", 2, "key")])

    def test_brackets_that_do_not_pair_leave_no_key_sure(self):
        for tail in ("  byCard: () => {\n    const n = {} / (a / b)\n  },\n  byInvoice: run,\n});\n",
                     "  byCard: run,\n});\nfunction later() {\n", "  byCard: run,\n});\n}\n",
                     "  byCard: run,\n});\nlater([a), (b]);\n"):
            found = fk.scenarios("defineSurface('s', {\n" + tail)
            self.assertIn(("byCard", 1, "unsure-key"), found, tail)
            self.assertNotIn("key", [kind for _, _, kind in found], tail)

    def test_a_comment_inside_an_entry_hides_no_key(self):
        for entry in ("byInvoice /* platform scenario */: run", "'byInvoice' // the platform\n    : run",
                      "['byInvoice' /* c */]: run", "async /* c */ byInvoice() {}"):
            src = f"defineSurface('s', {{\n  byCard: run,\n  {entry},\n}});\n"
            self.assertEqual(fk.scenarios(src), [("byCard", 1, "key"), ("byInvoice", 2, "key")], entry)
        spread = ("const shared = { byInvoice: run };\n"
                  "defineSurface('s', {\n  byCard: run,\n  ... /* c */ shared,\n});\n")
        self.assertEqual(fk.scenarios(spread), [("byInvoice", 0, "key"), ("byCard", 2, "key")])
        for src in ("defineSurface( /* c */ 's', // the cases\n  { byCard: run } /* c */);\n",
                    "const /* c */ cases /* c */ = // c\n  { byCard: run } as /* c */ const;\n"
                    "defineSurface('s', /* c */ cases /* c */);\n",
                    "const shared = { byCard: run };\nconst /* c */ cases = /* c */ { ...shared };\n"
                    "defineSurface('s', cases);\n"):
            self.assertEqual(fk.scenario_titles(src), ["byCard"], src)

    def test_an_object_that_never_closes_leaves_no_key_sure(self):
        self.assertEqual(fk.scenarios("defineSurface('s', {\n  a: run,\n  b: run,\n"),
                         [("a", 1, "unsure-key"), ("b", 2, "unsure-key")])

    def test_a_proto_key_is_never_sure(self):
        for key in ("__proto__", "'__proto__'"):
            src = f"defineSurface('s', {{\n  {key}: base,\n  b: run,\n}});\n"
            self.assertEqual(fk.scenarios(src), [("__proto__", 1, "unsure-key"), ("b", 2, "key")], key)


class PythonChecks(unittest.TestCase):
    """A script-style Python suite's checks, titled by the reporter the file itself defines."""

    def titles(self, reporter, body):
        return [(t, line) for t, line, kind in fk.scenarios(reporter + body) if kind == "check"]

    def test_the_title_is_the_argument_the_reporter_prints_after_its_verdict(self):
        for reporter, call in (
                ("def check(name, cond, detail=''):\n    print(('  ok  ' if cond else '  FAIL ') + name)\n", "check('keeps it', x)"),
                ("def check(cond, label):\n    print(f\"{'PASS' if cond else 'FAIL'}: {label}\")\n", "check(x, 'keeps it')"),
                ("def check(cond, label):\n    print('ok ', label) if cond else print('FAIL', label)\n", "check(x, label='keeps it')"),
                ("def ok(name, cond):\n    print(f\"  {'✓' if cond else '✗'} {name}\")\n", "ok('keeps it', x)")):
            with self.subTest(reporter=reporter):
                self.assertEqual(self.titles(reporter, call + "\n"), [("keeps it", reporter.count("\n"))])

    REPORTER = "def check(name, cond):\n    print(('ok ' if cond else 'FAIL ') + name)\n"

    def test_a_part_filled_in_at_run_time_is_shown_as_a_gap(self):
        src = self.REPORTER + "check(f'stops within {n}s of it', x)\ncheck('part ' + 'one of ' + kind, x)\n"
        self.assertEqual([t for t, _ in self.titles(src, "")], ["stops within …s of it", "part one of …"])
        self.assertEqual(fk.written_name(src, "stops within 15s of it"), "stops within …s of it")

    def test_a_pass_and_a_fail_reporter_make_one_check(self):
        two = "def good(m):\n    print('ok', m)\ndef bad(m):\n    print('FAIL', m)\n"
        self.assertEqual(self.titles(two, "good('keeps it') if x else bad('keeps it')\n"), [("keeps it", 4)])

    def test_a_title_checked_in_two_places_is_listed_twice_so_nobody_is_named_for_it(self):
        self.assertEqual(self.titles(self.REPORTER, "check('keeps it', x)\ncheck('keeps it', y)\n"),
                         [("keeps it", 2), ("keeps it", 3)])

    TABLE = "CASES = [\n    ('keeps it', 1),\n    # why\n    ('drops it',\n     2),\n]\n"
    LOOP = "for name, n in CASES:\n    ok = run(n)\n    print(f\"  {'PASS' if ok else 'FAIL'} {name} (n={n})\")\n"

    def test_the_rows_of_a_table_are_checks_titled_by_the_column_the_loop_prints(self):
        status = "for name, n in CASES:\n    status = 'PASS' if run(n) else 'FAIL'\n    print(f'  {status} {name}')\n"
        inside = "def main():\n" + "".join("    " + line + "\n" for line in self.LOOP.splitlines())
        for loop in (self.LOOP, status, inside):
            with self.subTest(loop=loop):
                self.assertEqual(self.titles(self.TABLE, loop), [("keeps it", 1), ("drops it", 3)])
                self.assertEqual(python_check_extent(self.TABLE + loop, "drops it"), (3, 5), "its own row and the comment")
        second = "CASES = [(1, 'keeps it'), (2, 'drops it')]\n" + self.LOOP.replace("name, n in", "n, name in")
        self.assertEqual([t for t, _ in self.titles(second, "")], ["keeps it", "drops it"])

    def test_a_table_nothing_is_guessed_from(self):
        for what, src in {
                "no verdict before the name": self.TABLE + "for name, n in CASES:\n    print(name)\n",
                "two names after a verdict": self.TABLE + "for a, b in CASES:\n    print('ok', a)\n    print('FAIL', b)\n",
                "a verdict word among other text": self.TABLE + "for name, n in CASES:\n    s = 'ok ' + run(n)\n    print(s, name)\n",
                "a table that is filled later": self.TABLE + "CASES = load()\n" + self.LOOP,
                "a table from a call": "CASES = load()\n" + self.LOOP,
                "rows of another length": "CASES = [('keeps it',)]\n" + self.LOOP,
                "a title that is no text": "CASES = [(NAME, 1)]\n" + self.LOOP}.items():
            with self.subTest(what=what):
                self.assertEqual(self.titles(src, ""), [])

    def test_nothing_is_guessed(self):
        for what, src in {
                "a reporter from another file": "from harness import check\ncheck('keeps it', x)\n",
                "a function that prints no verdict": "def check(name, c):\n    print('running ' + name)\ncheck('keeps it', x)\n",
                "a verdict after the name": "def check(name, c):\n    print(name + ' ok')\ncheck('keeps it', x)\n",
                "a title held in a variable": self.REPORTER + "check(title, x)\n",
                "two parameters printed as the title": "def check(a, b):\n    print('ok', a)\n    print('FAIL', b)\ncheck('keeps it', 'other one')\n",
                "a file that does not parse": self.REPORTER + "check('keeps it', x\n",
                "a JS file": "const check = (n) => console.log('ok ' + n);\ncheck('keeps it');\n"}.items():
            with self.subTest(what=what):
                self.assertEqual(self.titles(src, ""), [])


class Cost(unittest.TestCase):
    """The lexer reads only a file with a defineSurface call, in time near-linear in its length."""

    def test_a_file_with_no_define_surface_call_is_never_lexed(self):
        src = _generic_tests(18).replace("'vitest';", "'vitest';\nimport { defineSurface } from 'h';")
        fk._lexed.cache_clear()
        with mock.patch.object(fk, "_lexed", side_effect=AssertionError("lexed")):
            self.assertEqual(fk.scenario_titles(src), [f"t{i}" for i in range(18)])

    def test_generic_arrows_in_many_blocks_lex_fast(self):
        src = _generic_tests(40) + "defineSurface('s', {\n  a: run,\n  b: run,\n});\n"
        found, took = _timed(lambda: fk.scenarios(src), 20)
        self.assertLess(took, 2)
        self.assertEqual([s for s in found if s[2].endswith("key")], [("a", 42, "key"), ("b", 43, "key")])

    def test_flat_top_level_generics_lex_fast(self):
        src = "".join(f"const id{i} = <T{',' * (i % 2)}>(v: T) => v;\n" for i in range(2000))
        src += "defineSurface('s', { a: run });\n"
        found, took = _timed(lambda: fk.scenarios(src), 20)
        self.assertLess(took, 2)
        self.assertEqual(found, [("a", 2000, "key")])

    def test_a_spread_that_assigns_hides_the_object(self):
        for use in ("const copy = { ...cases = { byCard: replacement } };",
                    "const copy = { ...cases } = replacement;", "const copy = { ...cases }\n  = replacement;",
                    "const copy = { a: 1, ...cases /* c */ = { byCard: replacement } };"):
            src = f"let cases = {{ byCard: oldFlow }};\n{use}\ndefineSurface('s', cases);\n"
            self.assertEqual([k for k in fk.scenarios(src) if k[2] == "key"], [], use)
        for use in ("const copied = { ...cases };\ncopied.byCard.run = currentFlow;",
                    "const copied = { ...cases };\nmutate(copied);",
                    "const copied = { ...cases };\nconst again = { ...copied };\nagain.byCard = currentFlow;"):
            src = f"let cases = {{ byCard: oldFlow }};\n{use}\ndefineSurface('s', cases);\n"
            self.assertEqual(fk.scenarios(src), [("byCard", 0, "unsure-key")], use)  # the copy shares byCard's object
        for use in ("const copy = { ...cases };", "const copy = { ...cases, b: 1 }", "const copy = { ...cases /* c */ };",
                    "const copy = { ...cases };\ndefineSurface('t', copy);", "const a = { ...cases };\nconst b = { ...a };"):
            src = f"let cases = {{ byCard: oldFlow }};\n{use}\ndefineSurface('s', cases);\n"
            self.assertEqual(fk.scenario_titles(src), ["byCard"], use)

    def test_chained_spreads_read_each_object_once(self):
        doubled = "const o0 = { a: run };\n" + "".join(f"const o{i} = {{ ...o{i - 1}, ...o{i - 1} }};\n"
                                                         for i in range(1, 26))
        fib = "const o0 = { a: run };\nconst o1 = { ...o0, b: run };\n" + "".join(
            f"const o{i} = {{ ...o{i - 1}, ...o{i - 2} }};\n" for i in range(2, 31))
        for src, last in ((doubled, 25), (fib, 30)):
            found, took = _timed(lambda: fk.scenario_titles(f"{src}defineSurface('s', o{last});\n"), 20)
            self.assertLess(took, 2)
            self.assertEqual(sorted(found), ["a"] if src is doubled else ["a", "b"])
        cycle = "const a = { ...b, x: run };\nconst b = { ...a, y: run };\ndefineSurface('s', a);\n"
        self.assertEqual(fk.scenarios(cycle), [("x", 0, "unsure-key"), ("y", 1, "unsure-key")])

    def test_runs_of_comments_match_in_linear_time(self):
        for src in ("const defineSurface" + "/*c*/" * 26 + " = other;\n",
                    "const defineSurface //" + " //" * 15 + "\n = other;\n",
                    "defineSurface('s', {\n  a" + "/*c*/" * 26 + " b,\n});\n",
                    "defineSurface('s', cases" + "/*c*/" * 10_000 + " + 1);\n"):
            _, took = _timed(lambda: fk.scenarios(src), 60)
            self.assertLess(took, 2, src[:40])

    def test_a_lexer_out_of_budget_leaves_no_key_sure(self):
        src = "".join(f"x{i} = <Foo>{{ a: {i} }};\n" for i in range(2000)) + "defineSurface('s', { a: run });\n"
        found, took = _timed(lambda: fk.scenarios(src), 20)
        self.assertLess(took, 2)
        self.assertEqual(found, [("a", 2000, "unsure-key")])


if __name__ == "__main__":
    unittest.main()
