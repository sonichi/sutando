#!/usr/bin/env python3
"""skills/agent-mentions: a room task's result that names an agent without its mxid is refused.

Covers the matcher (whole words, derived aliases, ignored regions, ambiguity), the gate over task
files laid out as s.space writes them (signed, headers after `task:`), failing open, and the gate
declared by the manifest running through src/result_publish.py.

Run: python3 tests/agent-mentions.test.py
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "agent-mentions" / "scripts"
PUBLISH = REPO / "src" / "result_publish.py"
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(SCRIPTS))

import agent_mentions as am  # noqa: E402
import agent_mentions_gate as gate  # noqa: E402

import result_publish  # noqa: E402

import task_envelope  # noqa: E402

SRV = "example.invalid"
DOT, PRODEV, MUSE = (f"@owner-{n}.agent:{SRV}" for n in ("dot", "pro-dev", "muse"))
DUET, DUET2, BLUE = (f"@owner-{n}.agent:{SRV}" for n in ("duet", "duet-2", "blue-eng"))
ROOM = "!room:example.invalid"
MEMBERS = ", ".join([f"@alice:{SRV}", DOT, PRODEV, MUSE, DUET, DUET2, BLUE])


class Matcher(unittest.TestCase):
    TABLE = am.aliases([DOT, PRODEV, MUSE, DUET, DUET2, BLUE])

    def names(self, text, table=None):
        return am.unmentioned(text, table or self.TABLE)

    def test_aliases_come_from_the_localpart_and_a_shared_prefix(self):
        self.assertIn(("dot",), self.TABLE[DOT])
        self.assertEqual(self.TABLE[PRODEV], {("owner", "pro", "dev"), ("pro", "dev")})
        self.assertEqual(am.aliases([DOT])[DOT], {("owner", "dot")})

    def test_a_name_without_its_mention_is_found_with_its_mxid(self):
        self.assertEqual(self.names("Ask Dot to review."), [("Dot", DOT)])
        self.assertEqual(self.names("pro-dev, Pro Dev and ProDev agree"), [("pro-dev", PRODEV)])

    def test_the_mention_satisfies_it_even_as_a_link(self):
        self.assertEqual(self.names(f"Ask Dot ({DOT}) to review."), [])
        self.assertEqual(self.names(f"Ask [Dot](https://matrix.to/#/{DOT}) to review."), [])

    def test_a_tilde_opts_one_mention_out(self):
        self.assertEqual(self.names("~Pro-dev takes over; ~Dot's two blockers"), [])
        self.assertEqual(self.names("~Dot said so, but Dot agrees"), [("Dot", DOT)])
        self.assertEqual(self.names("Dot's two blockers"), [("Dot", DOT)])

    def test_strip_optouts_drops_only_the_tilde_before_an_agent_name(self):
        strip = lambda text: am.strip_optouts(text, self.TABLE)  # noqa: E731
        self.assertEqual(strip("~Dot said so, and ~Pro-dev's two blockers"), "Dot said so, and Pro-dev's two blockers")
        self.assertEqual(strip("~dot and ~DOT"), "dot and DOT")
        self.assertEqual(strip("Nothing to strip, Dot agrees"), "Nothing to strip, Dot agrees")

    def test_strip_optouts_leaves_every_other_tilde_alone(self):
        strip = lambda text: am.strip_optouts(text, self.TABLE)  # noqa: E731
        for text in ("~~Dot~~ was replaced", "~/notes and ~5% and ~Someone else", "see `~Dot` here",
                     "> ~Dot quoted", "```\n~Dot in code\n```", "https://x.invalid/~Dot/page",
                     f"{DOT} ~ Dot", "~ Dot with a space"):
            with self.subTest(text=text):
                self.assertEqual(strip(text), text)

    def test_strip_optouts_and_the_check_agree_on_every_line_boundary(self):
        for sep in ("\n", "\r\n", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u2029"):
            with self.subTest(sep=repr(sep)):
                quoted = f"intro{sep}> ~Dot quoted{sep}~Muse is out{sep}"
                self.assertEqual(am.strip_optouts(quoted, self.TABLE),
                                 f"intro{sep}> ~Dot quoted{sep}Muse is out{sep}")
                fenced = f"intro{sep}```{sep}~Dot in code{sep}```{sep}~Muse is out"
                self.assertEqual(am.strip_optouts(fenced, self.TABLE),
                                 f"intro{sep}```{sep}~Dot in code{sep}```{sep}Muse is out")
                self.assertEqual(self.names(quoted), [])
                self.assertEqual(self.names(f"> Dot quoted{sep}Dot is named"), [("Dot", DOT)])

    def test_inline_code_never_reaches_over_a_line_separator_in_either_scan(self):
        for sep in ("\n", "\r\n", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u2029"):
            with self.subTest(sep=repr(sep)):
                open_span = f"intro `x{sep}~Dot y` end"
                self.assertEqual(am.strip_optouts(open_span, self.TABLE), f"intro `x{sep}Dot y` end")
                self.assertEqual(self.names(open_span), [])
                closed = f"intro `~Dot` and ~Muse{sep}more"
                self.assertEqual(am.strip_optouts(closed, self.TABLE), f"intro `~Dot` and Muse{sep}more")

    def test_strip_optouts_matches_what_unmentioned_treats_as_an_opt_out(self):
        text = "~Dot reviewed. Later Dot agreed. ~Muse is out."
        stripped = am.strip_optouts(text, self.TABLE)
        self.assertEqual(stripped, "Dot reviewed. Later Dot agreed. Muse is out.")
        self.assertEqual(self.names(text), [("Dot", DOT)])

    def test_the_mxid_must_be_a_token(self):
        ask = "Ask Dot to look "
        for tail in (DOT, DOT + ".", DOT + ",", f"({DOT})", f"[x](https://matrix.to/#/{DOT})"):
            self.assertEqual(self.names(ask + tail), [], tail)
        for tail in (DOT + ".evil.example", DOT + "-other", DOT + "x", "x" + DOT, DOT + ":8448"):
            self.assertEqual(self.names(ask + tail), [("Dot", DOT)], tail)
        self.assertEqual(self.names(f"> {DOT}\nAsk Dot"), [("Dot", DOT)])
        self.assertEqual(self.names(f"```\n{DOT}\n```\nAsk Dot"), [("Dot", DOT)])
        self.assertEqual(self.names(f"`{DOT}` ask Dot"), [("Dot", DOT)])

    def test_the_longest_name_wins(self):
        self.assertEqual(self.names("Duet 2 is done"), [("Duet 2", DUET2)])
        self.assertEqual(sorted(self.names("Duet and Duet 2")), [("Duet", DUET), ("Duet 2", DUET2)])

    def test_whole_words_only(self):
        for text in ("a dotted line", "dot-matrix", "Dot.com", "museum", "the mid-dot case", "dot:x"):
            self.assertEqual(self.names(text), [], text)
        self.assertEqual(self.names("Dot."), [("Dot", DOT)])
        self.assertEqual(self.names("Dot's turn"), [("Dot", DOT)])

    def test_quoted_fenced_inline_and_url_text_is_ignored(self):
        body = ("> Dot said hi\n```\nask Dot\n```\nrun `notify Dot` or see https://example.invalid/Dot/x\n"
                "~~~\nMuse\n~~~\nand [docs](https://example.invalid/muse) done\n")
        self.assertEqual(self.names(body), [])
        self.assertEqual(self.names(body + "Then Muse."), [("Muse", MUSE)])

    def test_fragments_short_and_common_words_are_not_enforced(self):
        self.assertEqual(self.names("blue sky, pro and dev, Blue Eng"), [("Blue Eng", BLUE)])
        short = am.aliases([f"@ab.agent:{SRV}", f"@fast.agent:{SRV}"])
        self.assertEqual(self.names("ab and fast", short), [])

    def test_an_ambiguous_alias_is_not_enforced(self):
        a, b = f"@x-alpha.agent:{SRV}", f"@y-beta.agent:{SRV}"
        table = am.aliases([a, b], {a: "Twin", b: "Twin"})
        self.assertEqual(self.names("ask Twin", table), [])
        self.assertEqual(self.names("ask x-alpha", table), [("x-alpha", a)])


class _Ws(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.ws = Path(self._td.name)
        for d in ("tasks", "results", "state"):
            (self.ws / d).mkdir()
        self.roster = self.ws / "roster.json"
        self.set_roster({})
        patch = mock.patch.dict("os.environ", {"SUTANDO_SCI_ROSTER": str(self.roster),
                                               "AGENT_MENTIONS_ROOMS": ROOM})
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self._td.cleanup)

    def set_roster(self, rows):
        self.roster.write_text(json.dumps(rows))

    def task(self, tid, kind="room", members=MEMBERS, sign=True, me=None, agents=None):
        """A task as s.space writes it: the headers sit after the `task:` line, and it is signed."""
        lines = [f"id: {tid}", "task_layout: mid", "task: please check", "source: ag2space",
                 "channel_id: !room:example.invalid", "access_tier: owner"]
        if kind:
            lines.append(f"channel_kind: {kind}")
        if members:
            lines.append(f"room_members: {members}")
        if agents is not None:
            lines.append(f"room_agent_members: {agents}")
        if me:
            lines.append(f"receiving_instance: {me}")
        text = "\n".join(lines) + "\n"
        (self.ws / "tasks" / f"{tid}.txt").write_text(task_envelope.stamp_text(text, self.ws) if sign else text)
        return self.ws / "results" / f"{tid}.txt"


class Gate(_Ws):
    def refusal(self, path, body):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = gate.check(path, body)
        if "~" not in body:
            self.assertEqual(out[1], body)
        return out[0], err.getvalue()

    def test_a_named_agent_without_a_mention_is_refused_with_the_mxid(self):
        why, _ = self.refusal(self.task("task-1"), "Dot, look at this.\n")
        self.assertIn(f'"Dot" is named without a mention: add {DOT}', why)

    def test_each_unmentioned_agent_is_listed(self):
        why, _ = self.refusal(self.task("task-1"), f"Dot, look. Muse, you too. Pro-dev ({PRODEV}) agrees.\n")
        self.assertIn(DOT, why)
        self.assertIn(MUSE, why)
        self.assertNotIn(PRODEV, why)

    CHI = "1. Pro-dev takes over #7247: clears Dot's two blockers; John's challenge follows.\n"

    def test_prose_naming_agents_as_the_actor_is_refused_listing_both(self):
        why, _ = self.refusal(self.task("task-1"), self.CHI)
        self.assertIn(f'"Pro-dev" is named without a mention: add {PRODEV}, or write ~Pro-dev', why)
        self.assertIn(f'"Dot" is named without a mention: add {DOT}', why)

    def test_off_by_default_and_only_for_a_listed_room(self):
        for rooms, refused in (("", False), ("!other:example.invalid", False), (f"!x:example.invalid {ROOM}", True)):
            with mock.patch.dict("os.environ", {"AGENT_MENTIONS_ROOMS": rooms}):
                why, err = self.refusal(self.task("task-1"), self.CHI)
            self.assertEqual(bool(why), refused, rooms)
            self.assertEqual(err, "", rooms)

    def test_the_manifest_default_is_empty(self):
        cfg = json.loads((SCRIPTS.parent / "manifest.json").read_text())["config"]
        self.assertEqual(cfg, {"AGENT_MENTIONS_ROOMS": ""})

    def test_a_tilde_is_one_opt_out_per_mention(self):
        self.assertEqual(self.refusal(self.task("task-1"), "~Dot already reviewed this.\n"), ("", ""))
        self.assertIn(DOT, self.refusal(self.task("task-2"), "~Dot reviewed. Later Dot agreed.\n")[0])
        self.assertIn(DOT, self.refusal(self.task("task-3"), "~~Dot~~ was replaced.\n")[0])

    def test_the_opt_out_marker_is_removed_from_the_published_body(self):
        body = "~Dot already reviewed this, and ~Pro-dev's blockers are closed.\n"
        self.assertEqual(gate.check(self.task("task-1"), body),
                         ("", "Dot already reviewed this, and Pro-dev's blockers are closed.\n"))

    def test_a_refused_body_and_an_unchecked_room_keep_their_tildes(self):
        body = "~Dot reviewed. Later Dot agreed.\n"
        refusal, text = gate.check(self.task("task-2"), body)
        self.assertIn(DOT, refusal)
        self.assertEqual(text, body)
        dm = "~Dot is named in a DM.\n"
        self.assertEqual(gate.check(self.task("task-3", kind="dm"), dm), ("", dm))
        with mock.patch.dict("os.environ", {"AGENT_MENTIONS_ROOMS": ""}):
            self.assertEqual(gate.check(self.task("task-4"), dm), ("", dm))

    def test_a_failure_removing_the_marker_publishes_the_body_unchanged(self):
        body = "~Dot already reviewed this.\n"
        err = io.StringIO()
        with mock.patch.object(am, "strip_optouts", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stderr(err):
            out = gate.check(self.task("task-5"), body)
        self.assertEqual(out, ("", body))
        self.assertIn("opt-out marker not removed", err.getvalue())

    def test_a_new_assignment_without_a_mention_is_refused(self):
        self.assertIn(PRODEV, self.refusal(self.task("task-1"), "Pro-dev takes over the next item.\n")[0])

    def test_tagged_or_opted_out_publishes_and_one_tagged_refuses_the_other(self):
        tagged = f"1. {PRODEV} takes over #7247: clears {DOT}'s two blockers.\n"
        opted = "1. ~Pro-dev takes over #7247: clears ~Dot's two blockers.\n"
        self.assertEqual(self.refusal(self.task("task-1"), tagged), ("", ""))
        self.assertEqual(self.refusal(self.task("task-2"), opted), ("", ""))
        why, _ = self.refusal(self.task("task-3"), f"{PRODEV} takes over; clears Dot's blockers.\n")
        self.assertIn(DOT, why)
        self.assertNotIn(PRODEV, why)

    def test_every_untagged_mention_is_refused_not_only_a_direct_address(self):
        for body in ("Dot already reviewed it; no action needed.", "ask Dot to look", "We won\u2019t ask Dot",
                     "The plan was for Dot to review; it is already done.", "waiting on Dot", "cc Dot", "@Dot take it",
                     "Dot, please review"):
            why, _ = self.refusal(self.task("task-1"), body + "\n")
            self.assertIn(f"add {DOT}", why, body)

    def test_a_quoted_or_fenced_mxid_is_not_a_mention(self):
        for body in (f"> {DOT}\nDot, look.", f"```\n{DOT}\n```\nDot, look.", f"Dot, {DOT}.evil.example"):
            self.assertIn(DOT, self.refusal(self.task("task-1"), body + "\n")[0], body)
        self.assertEqual(self.refusal(self.task("task-2"), f"Dot, ({DOT}).\n")[0], "")

    def test_with_the_mxid_it_passes(self):
        self.assertEqual(self.refusal(self.task("task-1"), f"{DOT} should look at this.\n"), ("", ""))

    def test_a_task_that_cannot_be_read_says_so_and_publishes(self):
        path = self.task("task-1")
        with mock.patch.object(gate, "_headers", side_effect=ValueError("boom")):
            why, err = self.refusal(path, "Dot, look.\n")
        self.assertEqual(why, "")
        self.assertIn("task unreadable (ValueError: boom)", err)

    def test_the_replying_agent_may_name_itself(self):
        self.assertEqual(self.refusal(self.task("task-1", me=DOT), "Dot, check.\n"), ("", ""))
        why, _ = self.refusal(self.task("task-2", me=MUSE), "Dot, check.\n")
        self.assertIn(f'"Dot" is named without a mention: add {DOT}', why)

    def test_only_the_exact_mxid_exempts_the_replying_agent(self):
        why, _ = self.refusal(self.task("task-1", me="owner-dot.agent"), "Dot, look.\n")
        self.assertIn(DOT, why)
        self.assertEqual(self.refusal(self.task("task-2", me=DOT), "Dot, look.\n"), ("", ""))

    def test_an_unsigned_receiving_instance_gives_no_exemption(self):
        head = f"id: task-1\nchannel_kind: room\nchannel_id: {ROOM}\nroom_members: {MEMBERS}\nreceiving_instance: {DOT}\ntask: hi\n"
        (self.ws / "tasks" / "task-1.txt").write_text(head)
        self.assertIn(DOT, self.refusal(self.ws / "results" / "task-1.txt", "Dot, look.\n")[0])
        (self.ws / "tasks" / "task-1.txt").write_text(task_envelope.stamp_text(head, self.ws))
        self.assertEqual(self.refusal(self.ws / "results" / "task-1.txt", "Dot, look.\n"), ("", ""))

    def test_another_agent_is_still_refused_beside_the_own_name(self):
        why, _ = self.refusal(self.task("task-1", me=DOT), "Dot, hi. Muse, hi.\n")
        self.assertIn(MUSE, why)
        self.assertNotIn(DOT, why)

    def test_a_receiving_instance_in_the_body_gives_no_exemption(self):
        (self.ws / "tasks" / "task-1.txt").write_text(
            f"id: task-1\nchannel_kind: room\nchannel_id: {ROOM}\nroom_members: {MEMBERS}\ntask: hi\nreceiving_instance: {DOT}\n")
        why, _ = self.refusal(self.ws / "results" / "task-1.txt", "Dot, look.\n")
        self.assertIn(DOT, why)
        (self.ws / "tasks" / "task-2.txt").write_text(task_envelope.stamp_text(
            f"id: task-2\nchannel_kind: room\nchannel_id: {ROOM}\nroom_members: {MEMBERS}\nreceiving_instance: {DOT}\ntask: hi\n", self.ws))
        self.assertEqual(self.refusal(self.ws / "results" / "task-2.txt", "Dot, look.\n"), ("", ""))

    def test_a_dm_and_an_unknown_kind_are_exempt(self):
        self.assertEqual(self.refusal(self.task("task-1", kind="dm"), "Dot knows.\n"), ("", ""))
        self.assertEqual(self.refusal(self.task("task-2", kind=None), "Dot knows.\n"), ("", ""))

    def test_a_skip_marker_is_exempt(self):
        for body in ("[no-send]\nDot knows.\n", "[REPLIED]\nDot knows.\n"):
            self.assertEqual(self.refusal(self.task("task-1"), body), ("", ""), body)

    def test_a_task_without_its_file_or_an_unsigned_one_is_exempt(self):
        self.assertEqual(self.refusal(self.ws / "results" / "task-9.txt", "Dot.\n"), ("", ""))
        path = self.task("task-3", sign=False)
        self.assertEqual(self.refusal(path, "Dot.\n"), ("", ""))

    def test_a_proactive_result_is_exempt(self):
        self.assertEqual(self.refusal(self.ws / "results" / "proactive-1.txt", "Dot.\n"), ("", ""))

    def test_no_roster_and_no_members_fails_open_with_a_note(self):
        path = self.task("task-1", members="")
        self.roster.unlink()
        why, err = self.refusal(path, "Dot, look.\n")
        self.assertEqual(why, "")
        self.assertIn("roster unreadable", err)

    def test_a_roster_only_agent_never_blocks(self):
        rost = f"@owner-grok.agent:{SRV}"
        self.set_roster({"grok": {"stand": rost, "room": "!r:example.invalid"}})
        body = "Grok, please review.\n"
        for kw in ({"members": f"@alice:{SRV}, {DOT} (+9 more)"}, {"members": ""},
                   {"members": f"@alice:{SRV}, {DOT}"}, {"agents": DOT}):
            why, err = self.refusal(self.task("task-1", **kw), body)
            self.assertEqual(why, "", kw)
            self.assertNotIn("consider", err)
        self.assertIn(rost, self.refusal(self.task("task-2", members=f"@alice:{SRV}, {DOT}, {rost}"), body)[0])
        self.assertIn(rost, self.refusal(self.task("task-3", agents=f"{DOT}, {rost}"), body)[0])

    CUT = ", ".join([f"@alice:{SRV}", DOT, MUSE, DUET, DUET2, BLUE]) + " (+9 more)"
    CHI = "1. Pro-dev takes over #7247: clears Dot's two blockers; John's challenge follows.\n"

    def test_a_worker_result_dir_without_a_key_verifies_against_the_workspace(self):
        agent = self.ws / "agents" / "worker"
        for d in ("tasks", "results"):
            (agent / d).mkdir(parents=True)
        text = (f"id: task-1\nchannel_kind: room\nchannel_id: {ROOM}\nroom_agent_members: {DOT}, {MUSE}\n"
                f"receiving_instance: {DOT}\ntask: hi\n")
        (agent / "tasks" / "task-1.txt").write_text(task_envelope.stamp_text(text, self.ws))
        other = text.replace(f"receiving_instance: {DOT}", f"receiving_instance: {MUSE}")
        (agent / "tasks" / "task-2.txt").write_text(task_envelope.stamp_text(other, self.ws))
        with mock.patch("workspace_default.resolve_workspace", lambda migrate=True: self.ws):
            self.assertEqual(self.refusal(agent / "results" / "task-1.txt", "Dot, look.\n"), ("", ""))
            self.assertIn(DOT, self.refusal(agent / "results" / "task-2.txt", "Dot, look.\n")[0])

    def test_the_full_agent_list_catches_agents_the_cut_member_list_hides(self):
        full = ", ".join([DOT, PRODEV, MUSE])
        why, err = self.refusal(self.task("task-1", members=self.CUT, agents=full), self.CHI)
        self.assertIn(PRODEV, why)
        self.assertIn(DOT, why)
        self.assertNotIn("partial check", err)
        why, err = self.refusal(self.task("task-2", members=self.CUT), self.CHI)
        self.assertIn(DOT, why)
        self.assertNotIn(PRODEV, why)

    def test_a_partial_check_says_so_every_time(self):
        for body in (self.CHI, f"{DOT} {PRODEV} fine.\n"):
            _, err = self.refusal(self.task("task-1", members=self.CUT), body)
            self.assertIn("agent-mentions: partial check: room_members is truncated (+9 more) and no "
                          "trusted room_agent_members; agents beyond the visible list are not checked", err)
        _, err = self.refusal(self.task("task-2", members=""), self.CHI)
        self.assertIn("partial check: no room_members or trusted room_agent_members", err)
        for kw in ({"members": MEMBERS}, {"members": self.CUT, "agents": f"{DOT}, {MUSE}"}, {"agents": ""}):
            _, err = self.refusal(self.task("task-3", **kw), self.CHI)
            self.assertNotIn("partial check", err, kw)

    def test_an_unverified_agent_list_is_ignored_and_the_check_is_partial(self):
        members = f"@alice:{SRV}, {DOT}, {MUSE}, {PRODEV}"
        for n, forged in enumerate((MUSE, "")):
            (self.ws / "tasks" / f"task-{n}.txt").write_text(
                f"id: task-{n}\nchannel_kind: room\nchannel_id: {ROOM}\nroom_members: {members}\n"
                f"room_agent_members: {forged}\ntask: hi\n")
            why, err = self.refusal(self.ws / "results" / f"task-{n}.txt", self.CHI)
            self.assertIn(DOT, why)
            self.assertIn(PRODEV, why)
            self.assertIn("partial check: the task envelope is not verified, so room_agent_members is ignored", err)
        why, err = self.refusal(self.task("task-2", members=members, agents=f"{DOT}, {PRODEV}, {MUSE}"), self.CHI)
        self.assertIn(PRODEV, why)
        self.assertIn(DOT, why)
        self.assertNotIn("partial check", err)
        self.assertEqual(self.refusal(self.task("task-3", members=members, agents=""), self.CHI), ("", ""))

    def test_an_empty_agent_list_checks_nothing_and_an_unparseable_one_falls_back(self):
        self.assertEqual(self.refusal(self.task("task-1", agents=""), self.CHI), ("", ""))
        why, err = self.refusal(self.task("task-2", agents="none", members=self.CUT), self.CHI)
        self.assertIn(DOT, why)
        self.assertIn("partial check", err)

    def test_meta_keys_and_one_malformed_entry_do_not_disable_the_gate(self):
        ok = {"stand": f"@owner-dot.agent:{SRV}", "room": "!r:example.invalid"}
        ok2 = {"stand": f"@owner-pro-dev.agent:{SRV}", "room": "!r:example.invalid", "stand_label": "Pro-dev"}
        self.set_roster({"_merge_log": [{"host": "a"}], "_meta": {"v": 1}, "dot": ok, "prodev": ok2,
                         "broken": "just a string", "nostand": {"room": "!r:example.invalid"},
                         "weird": {"stand": f"@owner-weird.agent:{SRV}", "stand_label": ["x"]}, "nul": None})
        body = "1. Pro-dev takes over #7247: clears Dot's two blockers; John's challenge follows.\n"
        path = self.task("task-1", members=f"{DOT}, {PRODEV}")
        why, err = self.refusal(path, body)
        self.assertIn(DOT, why)
        self.assertIn(PRODEV, why)
        self.assertIn("roster entry 'broken' skipped", err)
        self.assertNotIn("_merge_log", err)

    def test_the_roster_stand_label_is_an_alias(self):
        self.set_roster({"rv": {"stand": f"@reviewer-bot:{SRV}", "room": "!r:example.invalid",
                                "stand_label": "Quill"}})
        why, _ = self.refusal(self.task("task-1", members=f"@reviewer-bot:{SRV}"), "Quill, please.\n")
        self.assertIn(f"@reviewer-bot:{SRV}", why)

    def test_headers_after_the_task_line_are_read(self):
        path = self.task("task-1")
        self.assertEqual(task_envelope.attested_task_headers(
            (self.ws / "tasks" / "task-1.txt").read_text(), self.ws).headers["channel_kind"], "room")
        self.assertNotEqual(self.refusal(path, "Dot, look.\n")[0], "")


class PublishThroughTheGate(_Ws):
    def publish(self, path, body, *flags):
        env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws),
                                 SUTANDO_SCI_ROSTER=str(self.roster), AGENT_MENTIONS_ROOMS=ROOM)
        return subprocess.run([sys.executable, str(PUBLISH), *flags, str(path)], input=body, text=True,
                              capture_output=True, env=env)

    def test_declared_by_the_manifest(self):
        self.assertIn(SCRIPTS / "agent_mentions_gate.py", [Path(p).resolve() for p in result_publish.result_gates()])

    def test_refused_then_published_with_the_mention(self):
        path = self.task("task-10")
        proc = self.publish(path, "Dot, look.\ncommitment: none\n")
        self.assertEqual(proc.returncode, result_publish.EXIT_RESULT_GATE_REFUSED, proc.stderr)
        self.assertIn(f'"Dot" is named without a mention: add {DOT}', proc.stderr)
        self.assertIn("nothing was published", proc.stderr)
        self.assertFalse(path.exists())
        proc = self.publish(path, f"Ask {DOT} to look.\ncommitment: none\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_text(), f"Ask {DOT} to look.\n")

    def test_a_status_report_is_refused_until_tagged(self):
        path = self.task("task-12")
        proc = self.publish(path, "Dot already reviewed it; no action needed.\ncommitment: none\n")
        self.assertEqual(proc.returncode, result_publish.EXIT_RESULT_GATE_REFUSED, proc.stderr)
        self.assertIn("or write ~Dot if it should not notify", proc.stderr)
        proc = self.publish(path, "~Dot already reviewed it.\ncommitment: none\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_text(), "Dot already reviewed it.\n")

    def test_a_dm_result_publishes(self):
        path = self.task("task-11", kind="dm")
        proc = self.publish(path, "Dot, look.\ncommitment: none\nowner-ask: none\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
