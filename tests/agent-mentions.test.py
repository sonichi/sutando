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
MEMBERS = ", ".join([f"@alice:{SRV}", DOT, PRODEV, MUSE, DUET, DUET2, BLUE])


class Matcher(unittest.TestCase):
    TABLE = am.aliases([DOT, PRODEV, MUSE, DUET, DUET2, BLUE])

    def names(self, text, table=None):
        return [(n, m) for n, m, _ in am.unmentioned(text, table or self.TABLE)]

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

    def addressed(self, text):
        return [(n, a) for n, _, a in am.unmentioned(text, self.TABLE)]

    def test_only_an_explicit_addressee_blocks(self):
        for text in ("Dot, please review.", "Looks fine.\nDot: can you look?", "@Dot take this", "ask Dot to look",
                     "handed to Muse", "needs Dot", "please Dot", "for Dot to review",
                     "Done. Over to Dot"):
            self.assertTrue(all(a for _, a in self.addressed(text)) and self.addressed(text), text)
        for text in ("Dot already reviewed it; no action needed.", "I told Dot's team", "Thanks to Dot for this",
                     "see what Dot did", "Dot did, and", "We're waiting on Dot's review", "cc Dot"):
            self.assertTrue(not any(a for _, a in self.addressed(text)) and self.addressed(text), text)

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
        patch = mock.patch.dict("os.environ", {"SUTANDO_SCI_ROSTER": str(self.roster)})
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self._td.cleanup)

    def set_roster(self, rows):
        self.roster.write_text(json.dumps(rows))

    def task(self, tid, kind="room", members=MEMBERS, sign=True, me=None):
        """A task as s.space writes it: the headers sit after the `task:` line, and it is signed."""
        lines = [f"id: {tid}", "task_layout: mid", "task: please check", "source: ag2space",
                 "channel_id: !room:example.invalid", "access_tier: owner"]
        if kind:
            lines.append(f"channel_kind: {kind}")
        if members:
            lines.append(f"room_members: {members}")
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
        self.assertEqual(out[1], body)
        return out[0], err.getvalue()

    def test_a_named_agent_without_a_mention_is_refused_with_the_mxid(self):
        why, _ = self.refusal(self.task("task-1"), "Ask Dot to look at this.\n")
        self.assertIn(f'"Dot" is named without a mention: add {DOT}', why)

    def test_each_unmentioned_agent_is_listed(self):
        why, _ = self.refusal(self.task("task-1"), f"Ask Dot. Then ask Muse. Pro-dev ({PRODEV}) agrees.\n")
        self.assertIn(DOT, why)
        self.assertIn(MUSE, why)
        self.assertNotIn(PRODEV, why)

    def test_a_status_report_publishes_with_an_advisory(self):
        why, err = self.refusal(self.task("task-1"), "Dot already reviewed it; no action needed.\n")
        self.assertEqual(why, "")
        self.assertIn(f'agent-mentions: "Dot" is named in prose without a mention; consider {DOT}', err)

    def test_each_addressee_form_is_refused_with_the_mxid(self):
        for body in ("Dot, please review", "@Dot take it", "ask Dot to look", "please Pro-dev"):
            why, _ = self.refusal(self.task("task-1"), body + "\n")
            self.assertIn("add @owner-", why, body)

    def test_a_quoted_or_fenced_mxid_is_not_a_mention(self):
        for body in (f"> {DOT}\nAsk Dot.", f"```\n{DOT}\n```\nAsk Dot.", f"Ask Dot {DOT}.evil.example"):
            self.assertIn(DOT, self.refusal(self.task("task-1"), body + "\n")[0], body)
        self.assertEqual(self.refusal(self.task("task-2"), f"Ask Dot ({DOT}).\n")[0], "")

    def test_with_the_mxid_it_passes(self):
        self.assertEqual(self.refusal(self.task("task-1"), f"{DOT} should look at this.\n"), ("", ""))

    def test_the_replying_agent_may_name_itself(self):
        self.assertEqual(self.refusal(self.task("task-1", me=DOT), "Ask Dot to check.\n"), ("", ""))
        why, _ = self.refusal(self.task("task-2", me=MUSE), "Ask Dot to check.\n")
        self.assertIn(f'"Dot" is named without a mention: add {DOT}', why)

    def test_waiting_on_and_cc_are_advisory_only(self):
        for body in ("We're waiting on Dot's review.", "cc Dot"):
            why, err = self.refusal(self.task("task-1"), body + "\n")
            self.assertEqual(why, "", body)
            self.assertIn(f"consider {DOT}", err)

    def test_only_the_exact_mxid_exempts_the_replying_agent(self):
        why, _ = self.refusal(self.task("task-1", me="owner-dot.agent"), "Ask Dot.\n")
        self.assertIn(DOT, why)
        self.assertEqual(self.refusal(self.task("task-2", me=DOT), "Ask Dot.\n"), ("", ""))

    def test_an_unsigned_receiving_instance_gives_no_exemption(self):
        head = f"id: task-1\nchannel_kind: room\nroom_members: {MEMBERS}\nreceiving_instance: {DOT}\ntask: hi\n"
        (self.ws / "tasks" / "task-1.txt").write_text(head)
        self.assertIn(DOT, self.refusal(self.ws / "results" / "task-1.txt", "Ask Dot.\n")[0])
        (self.ws / "tasks" / "task-1.txt").write_text(task_envelope.stamp_text(head, self.ws))
        self.assertEqual(self.refusal(self.ws / "results" / "task-1.txt", "Ask Dot.\n"), ("", ""))

    def test_a_negated_phrase_is_advisory(self):
        for body in ("We won't ask Dot", "we did not ask Dot.", "we never ping Dot", "no need to tell Dot",
                     "without asking... no, without please Dot"):
            why, err = self.refusal(self.task("task-1"), body + "\n")
            self.assertEqual(why, "", body)
            self.assertIn(f"consider {DOT}", err)
        self.assertIn(DOT, self.refusal(self.task("task-2"), "ask Dot\n")[0])
        self.assertIn(DOT, self.refusal(self.task("task-3"), "Not now. Ask Dot\n")[0])

    def test_another_agent_is_still_refused_beside_the_own_name(self):
        why, _ = self.refusal(self.task("task-1", me=DOT), "Ask Dot and ask Muse.\n")
        self.assertIn(MUSE, why)
        self.assertNotIn(DOT, why)

    def test_a_receiving_instance_in_the_body_gives_no_exemption(self):
        (self.ws / "tasks" / "task-1.txt").write_text(
            f"id: task-1\nchannel_kind: room\nroom_members: {MEMBERS}\ntask: hi\nreceiving_instance: {DOT}\n")
        why, _ = self.refusal(self.ws / "results" / "task-1.txt", "Ask Dot.\n")
        self.assertIn(DOT, why)
        (self.ws / "tasks" / "task-2.txt").write_text(task_envelope.stamp_text(
            f"id: task-2\nchannel_kind: room\nroom_members: {MEMBERS}\nreceiving_instance: {DOT}\ntask: hi\n", self.ws))
        self.assertEqual(self.refusal(self.ws / "results" / "task-2.txt", "Ask Dot.\n"), ("", ""))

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
        why, err = self.refusal(path, "Ask Dot to look.\n")
        self.assertEqual(why, "")
        self.assertIn("no roster", err)

    def test_the_roster_supplies_agents_the_member_list_cut_off(self):
        rost = f"@owner-grok.agent:{SRV}"
        self.set_roster({"grok": {"stand": rost, "room": "!r:example.invalid"}})
        cut = self.task("task-1", members=f"@alice:{SRV}, {DOT} (+9 more)")
        self.assertIn(rost, self.refusal(cut, "Ask Grok.\n")[0])
        full = self.task("task-2", members=f"@alice:{SRV}, {DOT}")
        self.assertEqual(self.refusal(full, "Ask Grok.\n")[0], "")

    def test_the_roster_stand_label_is_an_alias(self):
        self.set_roster({"rv": {"stand": f"@reviewer-bot:{SRV}", "room": "!r:example.invalid",
                                "stand_label": "Quill"}})
        why, _ = self.refusal(self.task("task-1", members=""), "Quill, please.\n")
        self.assertIn(f"@reviewer-bot:{SRV}", why)

    def test_headers_after_the_task_line_are_read(self):
        path = self.task("task-1")
        self.assertEqual(task_envelope.attested_task_headers(
            (self.ws / "tasks" / "task-1.txt").read_text(), self.ws).headers["channel_kind"], "room")
        self.assertNotEqual(self.refusal(path, "Ask Dot.\n")[0], "")


class PublishThroughTheGate(_Ws):
    def publish(self, path, body, *flags):
        env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws),
                                 SUTANDO_SCI_ROSTER=str(self.roster))
        return subprocess.run([sys.executable, str(PUBLISH), *flags, str(path)], input=body, text=True,
                              capture_output=True, env=env)

    def test_declared_by_the_manifest(self):
        self.assertIn(SCRIPTS / "agent_mentions_gate.py", [Path(p).resolve() for p in result_publish.result_gates()])

    def test_refused_then_published_with_the_mention(self):
        path = self.task("task-10")
        proc = self.publish(path, "Ask Dot to look.\ncommitment: none\n")
        self.assertEqual(proc.returncode, result_publish.EXIT_RESULT_GATE_REFUSED, proc.stderr)
        self.assertIn(f'"Dot" is named without a mention: add {DOT}', proc.stderr)
        self.assertIn("nothing was published", proc.stderr)
        self.assertFalse(path.exists())
        proc = self.publish(path, f"Ask {DOT} to look.\ncommitment: none\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_text(), f"Ask {DOT} to look.\n")

    def test_a_status_report_publishes_with_an_advisory(self):
        path = self.task("task-12")
        proc = self.publish(path, "Dot already reviewed it; no action needed.\ncommitment: none\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"consider {DOT}", proc.stderr)

    def test_a_dm_result_publishes(self):
        path = self.task("task-11", kind="dm")
        proc = self.publish(path, "Ask Dot to look.\ncommitment: none\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
