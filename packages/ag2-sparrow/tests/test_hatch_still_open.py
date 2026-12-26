"""One line for an item that is still open: `wait` before a hand-over, else the keepawake run after OVERDUE_S.
It is said once, sends no card and keeps the item open.

Run: python3 packages/ag2-sparrow/tests/test_hatch_still_open.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ag2_sparrow import task_hold  # noqa: E402
from ag2_sparrow.adapters.hatch import cli, keepalive, owner_ask, runtime_text, self_upgrade, still_open  # noqa: E402

AGENT, ASKER, ROOM, TID = "@muse.agent:example.org", "@dot.agent:example.org", "!design:example.org", "task-1784700000001"


# matrix.to's link to a member, as the server writes a mention.
MEMBER = "https://matrix.to/" + f"#/{AGENT}"


class StillOpen(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tasks, self.results, self.state = root / "tasks", root / "results", root / "state"
        for d in (self.tasks, self.results, self.state):
            d.mkdir()
        self.cfg = {"AGENT_MXID": AGENT, "RESULT_DIR": str(self.results), "TASK_DIR": str(self.tasks),
                    "STATE_DIR": str(self.state), "GATEWAY_INSTANCE": ""}
        self.enterContext(mock.patch.object(cli, "_installed_config", lambda: self.cfg))
        task_hold.keep_name(self.results, AGENT, "Muse Agent")
        self.asked = self.enterContext(mock.patch.object(owner_ask, "ensure"))
        self.task()

    def task(self, tid=TID, sender=ASKER, text="Please send the mail", age=0.0, extra=""):
        path = self.tasks / f"{tid}.txt"
        path.write_text(f"id: {tid}\nsource: ag2space\nchannel_id: {ROOM}\nuser_id: {sender}\nsource_message_id: $m\n"
                        f"thread_root: $root\nchannel_kind: room\n{extra}task: {text}\n")
        at = time.time() - age
        os.utime(path, (at, at))

    def wait(self, tid=TID):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return cli.main(["wait", str(self.results / f"{tid}.txt")]), out.getvalue() + err.getvalue()

    def lines(self):
        return [p.read_text() for p in sorted(self.results.glob("proactive-*.txt"))]

    def sweep(self):
        return still_open.sweep(self.cfg, self.results, self.tasks)

    def body(self, line, sender=ASKER):
        return f"[channel: {ROOM}]\n[thread: $root]\n{sender} {line}\n"

    def age_line(self, seconds, tid=TID, ts=task_hold.WAIT_TS):
        """The item's line moved `seconds` ago, wherever it is by now."""
        stem = still_open._notice(self.results, tid, ts).stem
        paths = [p for p in self.results.rglob("*") if p.is_file() and p.name.startswith(stem)]
        root = self.results / ".outbox-ag2space-proactive"
        paths += [still_open.outbox._item_path(root, i["item_id"]) for i in still_open.outbox.list_items(root)
                  if i["item_id"].startswith(stem)]
        for path in paths:
            os.utime(path, (time.time() - seconds,) * 2)

    def test_wait_says_one_line_sends_no_card_and_keeps_the_item_open(self):
        code, said = self.wait()
        self.assertEqual((code, self.lines()), (cli.REPLY_POSTED, [self.body(still_open.WAIT_LINE)]), said)
        self.assertEqual(self.wait()[0], cli.REPLY_POSTED)
        self.assertEqual(len(self.lines()), 1)
        self.asked.assert_not_called()
        self.assertIsNone(task_hold.read(self.results, TID))
        self.assertFalse((self.results / f"{TID}.txt").exists())
        self.assertTrue(cli.answer_now(self.results, self.tasks, TID, "", "done"), "the answer still goes out")

    def test_wait_never_reports_a_line_nobody_was_told(self):
        for name, change in (("no room", (f"channel_id: {ROOM}\n", "")), ("a platform event", ("channel_kind", "event_type: room.joined\nchannel_kind"))):
            with self.subTest(name):
                path = self.tasks / f"{TID}.txt"
                self.task()
                path.write_text(path.read_text().replace(*change))
                code, said = self.wait()
                self.assertEqual((code, self.lines()), (cli.REPLY_NOT_POSTED, []))
                self.assertIn("nothing posted", said)

    def test_one_more_line_comes_half_an_hour_after_wait_and_only_one(self):
        posts: list = []
        self.wait()
        self.drain(posts)
        for seconds, count in ((still_open.LATE_S - 30, 0), (still_open.LATE_S + 30, 1), (still_open.LATE_S + 900, 1)):
            self.age_line(seconds)
            self.sweep()
            self.assertEqual(self.lines(), [self.body(still_open.LATE_LINE)] * count)
        self.drain(posts)
        self.age_line(5 * 3600)
        self.age_line(4 * 3600, ts=task_hold.LATE_TS)
        self.assertEqual((self.sweep(), self.lines()), (0, []))
        self.assertEqual(posts, [f"{ASKER} {still_open.WAIT_LINE}", f"{ASKER} {still_open.LATE_LINE}"])

    def test_the_late_line_is_withdrawn_by_an_answer_and_never_said_for_a_held_or_answered_item(self):
        def late():
            self.wait()
            self.drain([])
            self.age_line(still_open.LATE_S + 30)
        with self.fresh("answered before the send"):
            late()
            self.assertEqual(self.sweep(), 1)
            posts: list = []
            self.drain(posts, before_send=lambda: (self.results / f"{TID}.txt").write_text("done"))
            self.assertEqual(posts, [])
        for name, end in (("answered", self.answer), ("held", lambda: task_hold.place(self.results, TID))):
            with self.fresh(name):
                late()
                end()
                self.assertEqual((self.sweep(), self.lines()), (0, []))

    def test_wait_says_nothing_for_an_item_that_is_held_answered_or_gone(self):
        task_hold.place(self.results, TID)
        self.assertEqual((self.wait()[0], self.lines()), (cli.REPLY_NOT_POSTED, []))
        self.task("task-1784700000002")
        (self.results / "task-1784700000002.txt").write_text("answer")
        self.assertEqual((self.wait("task-1784700000002")[0], self.lines()), (cli.REPLY_NOT_POSTED, []))
        self.assertEqual(self.wait("task-1784700000003")[0], 2)

    def test_an_item_nobody_touched_gets_one_line_after_twenty_minutes(self):
        for age, count in ((still_open.OVERDUE_S - 5, 0), (still_open.OVERDUE_S + 5, 1), (still_open.OVERDUE_S + 900, 1)):
            self.task(age=age)
            self.sweep()
            self.assertEqual(self.lines(), [self.body(still_open.OVERDUE_LINE)] * count)

    def test_it_stays_quiet_where_a_line_would_be_wrong(self):
        late = still_open.OVERDUE_S + 60
        cases = {"held": {}, "answered": {}, "told by wait": {}, "a backlog": {"age": still_open.TOO_OLD_S + 60},
                 "its own message": {"sender": AGENT}, "a platform event": {"extra": "event_type: room.joined\n"},
                 "another agent's own such line": {"text": f"{AGENT} {still_open.OVERDUE_LINE}"},
                 "another agent's wait line": {"text": still_open.WAIT_LINE},
                 "another agent's late line": {"text": f"[AG2Space @dot.agent:example.org] {AGENT} {still_open.LATE_LINE}\n\nmore"},
                 "an answer that is only in the outbox": {}}
        for n, (name, more) in enumerate(cases.items()):
            with self.subTest(name):
                for old in (*self.tasks.iterdir(), *self.results.glob("proactive-*")):
                    old.unlink()
                tid = f"task-178470000010{n}"
                self.task(tid, **{"age": late, **more})
                if name == "held":
                    task_hold.place(self.results, tid)
                if name == "answered":
                    (self.results / f"{tid}.txt").write_text("answer")
                if name == "an answer that is only in the outbox":
                    with mock.patch.object(cli, "task_settled", lambda _r, t: t == tid):
                        self.assertEqual((self.sweep(), self.lines()), (0, []))
                    self.assertEqual(self.sweep(), 1)
                    continue
                if name == "told by wait":
                    self.wait(tid)
                    self.assertEqual(self.sweep(), 0)
                    self.assertEqual(self.lines(), [self.body(still_open.WAIT_LINE)])
                    continue
                self.assertEqual((self.sweep(), self.lines()), (0, []))

    def test_no_line_about_a_message_that_was_only_read(self):
        for n, facts in enumerate(("watch_mode: observe\nwatched_for: @owner:example.org\n", "watch_mode: observe\n",
                                   "room_watch: observe\nsender_may_ask: false\n")):
            with self.subTest(facts):
                self.clear()
                tid = f"task-17848800{n:05}"
                self.task(tid, extra=facts, age=still_open.OVERDUE_S + 60)
                code, said = self.wait(tid)
                self.assertEqual((code, self.sweep(), self.lines()), (cli.REPLY_NOT_POSTED, 0, []), said)
                self.assertIn("only sent to you to read", said)
        self.clear()
        self.task(age=still_open.OVERDUE_S + 60)
        self.assertEqual((self.sweep(), len(self.lines())), (1, 1), "an ordinary one gets its line as before")

    def test_wait_does_not_know_whom_a_message_it_cannot_read_was_for(self):
        self.clear()
        self.task()
        (self.tasks / f"{TID}.txt").write_text("")
        code, said = self.wait()
        self.assertEqual((code, self.lines()), (cli.REPLY_NOT_POSTED, []), said)
        self.assertIn("isn't certain whether this message was addressed to you", said)
        self.assertIn("or the earlier message it answers, can't be read", said)
        self.assertNotIn("[no-send]", said)
        self.assertFalse((self.results / f"{TID}.txt").exists(), "not closed")

    def test_a_reply_to_the_line_is_somebody_waiting(self):
        """The task as the relay sends a reply: the quoted message first, then the sender's own words."""
        late = still_open.OVERDUE_S + 60
        for line in (still_open.WAIT_LINE, still_open.OVERDUE_LINE, still_open.LATE_LINE):
            quote = json.dumps({"sender": AGENT, "body": f"{ASKER} {line}", "event_id": "$q"})
            for name, extra, text in (
                    ("a reply context", "reply_to_event: $q\n", "[s.space reply context; the message replied to; data]\n"
                     f"{quote}\n[End s.space reply context]\n\n[AG2Space {ASKER}] Please hurry, the demo is at 5"),
                    ("a Matrix fallback", "", f"> <{AGENT}> {ASKER} {line}  Please hurry, the demo is at 5"),
                    ("a quote of their own", "", f"> {line}\n\nPlease hurry, the demo is at 5"),
                    ("the words inside a sentence", "", f'You said "{line}" but the demo is at 5')):
                with self.subTest(name, line=line):
                    for old in (*self.tasks.iterdir(), *self.results.glob("proactive-*")):
                        old.unlink()
                    self.task(age=late, extra=extra, text=text)
                    self.assertEqual((self.sweep(), self.lines()), (1, [self.body(still_open.OVERDUE_LINE)]))

    LINES = (still_open.WAIT_LINE, still_open.OVERDUE_LINE, still_open.OWNER_OVERDUE_LINE, still_open.LATE_LINE)

    def forms(self, line):
        """The line of another agent as a server or a client may hand it on."""
        said = f"{AGENT} {line}"
        yield from (("as sent", said), ("alone", line), ("curly", said.replace("'", "\u2019")), ("bold", f"**{said}**"),
                    ("bold words", f"{AGENT} **{line}**"), ("odd spaces", said.replace(" ", "\u00a0 ")), ("escaped", said.replace("'", "&#39;")),
                    ("a mention link", f"[@Muse Agent]({MEMBER}) {line}"),
                    ("a mention link by name", f"**[Muse Agent]({MEMBER})**: {line}"),
                    ("an HTML mention", f'<a href="{MEMBER}">Muse Agent</a>: {line}'),
                    ("all of it", f"[Muse Agent]({MEMBER}) *{line}*".replace("'", "\u2019")),
                    ("a prefix", f"[AG2Space {ASKER}] {said}"),
                    ("an escaped mention link", f"[Muse Agent]({MEMBER.replace('@', '%40').replace(':example', '%3Aexample')}) {line}"),
                    ("a link to the plain address", f"[@muse agent: ]({AGENT}), {line}"), ("tags", f"<p><strong>{said}</strong></p>"),
                    ("tagged twice", f"{AGENT} \u2014 {said}"), ("tagged twice, with a colon", f"{AGENT}: {AGENT}: {line}"),
                    ("tagged twice, with a comma", f"{AGENT}, {said}"), ("tagged three times", f"{AGENT} - {AGENT} \u2013 {said}"),
                    ("tagged, then linked", f"{AGENT} \u2014 [Muse Agent]({MEMBER}) {line}"),
                    ("linked, then tagged", f"[Muse Agent]({MEMBER}): {said}"), ("tagged with a dash", f"{AGENT} \u2014 {line}"),
                    ("a link labelled with the address", f"[{AGENT}]({MEMBER}) {line}"),
                    ("the server's own HTML mention", f'<a href="{MEMBER}">{AGENT}</a> {line}'),
                    ("a link labelled with the local part", f"[@{AGENT[1:].split(':')[0]}]({MEMBER}), {line}"),
                    ("tagged, then in emphasis", f"{AGENT} **{AGENT}** _{AGENT}_: {line}"), ("in emphasis, then tagged", f"_{AGENT}:_ {said}"),
                    ("a server name in capitals", f"{AGENT} {AGENT.replace('example', 'EXAMPLE')} {line}"),
                    ("a label in emphasis", f"[**{AGENT}**]({MEMBER}) {line}"), ("a tag in the label", f'<a href="{MEMBER}"><b>Muse Agent</b></a> {line}'))

    def own_words(self, line):
        """The line beside words of the sender's own that a client or a reader may take for wrapping."""
        q = "Which step is blocked?"
        yield from (("a link", f"[{q}](https://example.org/x) {line}"), ("a mention, then a link", f"{AGENT} [{q}](https://example.org/x) {line}"),
                    ("an HTML link", f'<a href="https://example.org/x">{q}</a> {line}'),
                    ("angle brackets", f"<{q}> {line}"), ("a mention, then angle brackets", f"{AGENT} <{q.lower()}> {line}"),
                    ("escaped angle brackets", f"&lt;{q}&gt; {line}"), ("a tag with words", f"<b {q}> {line}"),
                    ("a room link", "[Which room?](https://matrix.to/" + f"#/{ROOM}) {line}"), ("a bare address", f"<https://example.org/x> {line}"),
                    ("a link that only names a member", f"[{q}](https://example.org/{AGENT}) {line}"),
                    ("a handle", f"@which-step? {line}"), ("a prefix of their own", f"[AG2Space {q}] {line}"),
                    ("a quote of their own", f"> <why?> {q}  {line}"), ("a picture", f"[Photo attached: /tmp/a.png] {line}"),
                    ("a file", f"[File attached: /tmp/a.pdf] {line}"),
                    ("a file not fetched", f"[ag2space-media: https://example.org/m name=a.pdf kind=m.file] {line}"),
                    ("a member link asking", f"[{q}]({MEMBER}) {line}"), ("a member link asking, in HTML", f'<a href="{MEMBER}">{q}</a> {line}'),
                    ("the name and more", f"[Muse Agent, {q}]({MEMBER}) {line}"),
                    ("the name and more, in HTML", f'<a href="{MEMBER}">Muse Agent {q}</a> {line}'),
                    ("another one's name", f"[Dot]({MEMBER}) {line}"), ("another one's name, in HTML", f'<a href="{MEMBER}">Dot</a> {line}'),
                    ("a part of the name", f"[Muse]({MEMBER}) {line}"), ("another one's address", f"[{ASKER}]({MEMBER}) {line}"),
                    ("two mentions", f"{AGENT} {ASKER} {line}"), ("two mentions with a dash", f"{AGENT} \u2014 {ASKER} {line}"),
                    ("one, another, and the first again", f"{AGENT} {ASKER} {AGENT} {line}"),
                    ("words between two tags", f"{AGENT} and {AGENT} {line}"), ("words after two tags", f"{AGENT} \u2014 {AGENT} {q} {line}"),
                    ("a link that asks, then a tag", f"[{q}]({MEMBER}) \u2014 {AGENT} {line}"),
                    ("a tag, then a link that asks", f"{AGENT} \u2014 [{q}]({MEMBER}) {line}"), ("the line is a link", f"[{line}](https://example.org/x)"))

    def test_an_agents_own_words_beside_a_line_are_never_closed(self):
        n = 0
        for line in self.LINES:
            for name, text in self.own_words(line):
                for sender in (ASKER, self.PERSON):
                    with self.subTest(name, line=line, sender=sender):
                        self.clear()
                        n += 1
                        tid = f"task-17848600{n:05}"
                        self.task(tid, sender=sender, text=text)
                        code, said = self.wait(tid)
                        self.assertEqual((code, self.lines()), (cli.REPLY_POSTED, [self.body(still_open.WAIT_LINE, sender)]), said)
                        self.assertFalse((self.results / f"{tid}.txt").exists(), "the item stays open")

    # Two members each, whose addresses differ in one character that Markdown, or a careless reading, drops or folds.
    LOOK_ALIKES = [(f"@a{c}b:example.org", "@ab:example.org") for c in "._=-/+"] + [
        ("@_ab_:example.org", "@ab:example.org"), ("@a__b:example.org", "@a_b:example.org"), ("@Ab:example.org", "@ab:example.org"),
        ("@ab:ex-ample.org", "@ab:example.org"), ("@ab:example.org:8448", "@ab:example.org")]

    @staticmethod
    def named(who):
        """A member as a sender or a client writes them, each no more than a mention."""
        to, local = "https://matrix.to/" + f"#/{who}", who[1:].split(":")[0]
        coded = "https://matrix.to/" + "#/" + "".join(c if c.isalnum() else f"%{ord(c):02X}" for c in who)
        return (who, f"**{who}**", f"_{who}_", f"[{who}]({to})", f"[{local}]({coded})", f"[@{local}]({who})", f'<a href="{to}">{who}</a>',
                f'<strong><a href="{coded}">{local}</a></strong>')

    def is_line(self, text, extra=""):
        self.clear()
        self.task(text=text, extra=extra)
        return still_open.is_a_line(self.tasks / f"{TID}.txt", self.results)

    def test_two_members_with_look_alike_addresses_are_two(self):
        for pair in self.LOOK_ALIKES:
            for one, two in (pair, pair[::-1]):
                for a in self.named(one):
                    for b in self.named(two):
                        with self.subTest(a=a, b=b):
                            self.assertFalse(self.is_line(f"{a} {b} {still_open.WAIT_LINE}"))
        self.clear()
        self.task(text=f"@a_b:example.org @ab:example.org {still_open.WAIT_LINE}")
        self.assertEqual((self.wait()[0], len(self.lines())), (cli.REPLY_POSTED, 1))
        self.assertFalse((self.results / f"{TID}.txt").exists(), "not closed")

    def test_the_same_member_in_two_forms_is_one(self):
        for who in sorted({who for pair in self.LOOK_ALIKES for who in pair}):
            for a in self.named(who):
                for b in self.named(who):
                    with self.subTest(a=a, b=b):
                        self.assertTrue(self.is_line(f"{a} \u2014 {b}: {still_open.WAIT_LINE}"))

    def test_a_label_that_names_a_look_alike_is_the_senders_own(self):
        for pair in self.LOOK_ALIKES:
            for one, two in (pair, pair[::-1]):
                labels = [two] + [two[1:].split(":")[0]] * (two.split(":")[0] != one.split(":")[0])
                for label in labels:
                    with self.subTest(to=one, label=label):
                        self.assertFalse(self.is_line(f"[{label}](https://matrix.to/" + f"#/{one}) {still_open.WAIT_LINE}"))
        # The sender's name counts for the sender alone.
        ab, a_b = "@ab.agent:example.org", "@a_b.agent:example.org"
        for to, bare in ((ab, True), (a_b, False)):
            self.clear()
            self.task(sender=ab, extra="sender_name: Dot\n", text="[Dot](https://matrix.to/" + f"#/{to}) {still_open.WAIT_LINE}")
            self.assertEqual(still_open.is_a_line(self.tasks / f"{TID}.txt", self.results), bare)

    def test_an_address_that_goes_on_is_no_mention(self):
        for text in ("@ab:example.org/x", "@ab:example.org.", "@ab:example.org?x", "@ab:example.org:99999", "[ab](@ab:example.org?x)", "@ab"):
            with self.subTest(text):
                self.assertFalse(self.is_line(f"{text} {still_open.WAIT_LINE}"))

    # Messages anybody in the room can write, each long enough that reading a part of it twice takes minutes.
    HOSTILE = """
import sys, tempfile
from pathlib import Path
from ag2_sparrow.adapters.hatch import still_open, task_fields
n, link, at = 300_000, '<a href="@ab:example.org">', "@ab:example.org"
texts = [link + mark * k + end for mark in "*~`_" for k in (28, 255, 40_000) for end in ("", "</a>", " x</a> " + still_open.WAIT_LINE)]
plain = len(texts)
texts += [start + part * (n // len(part)) for start, part in (
    ("", "*"), ("", "~`_*"), ("", "<b> "), ("<b", " "), ("", "<b"), ("<a", " "), ('<a href="', "a"), (link, "<b>"), (link + "<b", " "),
    ("[", "a"), ("", "["), ("[a](", "@"), ("[a](https://", "/"), ("[a](", "%40"), ("[AG2Space", " "), ("[AG2Space x", " "), ("", "[AG2Space "),
    ("[s.space reply context;", " "), ("[s.space reply context; x] ", "[1,"), ("> <a>", " "), ("> <a>", " a"), ("> <", "a"),
    ("", "> <@a:b> "), ("", "> <@a:b>"), ("> ", "<b> "), ("> ", "<mx-reply>"),
    ("@", "a"), ("@a:", "a."), ("@a:a", "-"), ("@a:[", ":"), (at, ":"), (at, "* _"), ("", at + " "), ("", "[ab](" + at + ") "), ("", "&amp"),
    ("a", chr(0x301) + chr(0x327)), ("", chr(0xFDFA)), ("", chr(0x200B)))]
hostile = len(texts) - plain
texts += [t + "\\n x" for t in texts[-hostile:]] + [t + " " + still_open.WAIT_LINE for t in texts[-hostile:]]
with tempfile.TemporaryDirectory() as d:
    for text in texts:
        path = Path(d) / "task-1.txt"
        path.write_text("id: task-1\\nuser_id: @dot.agent:example.org\\ntask: " + text, encoding="utf-8")
        still_open.is_a_line(path, Path(d))
        task_fields.snippet(text)
        still_open._LEAD_LINK.match(text), task_fields.local_task_protocol.SENDER_PREFIX_RE.search(text), task_fields._REPLY_FALLBACK.search(text)
print(len(texts))
"""

    def test_no_message_takes_long_to_read(self):
        """In a process of its own, since a pattern that hangs cannot be stopped from the test itself."""
        env = isolated_child_env(PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        run = subprocess.run([sys.executable, "-c", self.HOSTILE], capture_output=True, text=True, timeout=90, env=env)
        self.assertEqual((run.returncode, run.stdout.strip()), (0, "150"), run.stderr[-2000:])

    def test_a_message_nobody_can_parse_stays_open_and_stops_nobody_elses_line(self):
        deep = "[" * 60000
        for n, (name, text, extra) in enumerate((
                ("a broken link", f"[x](http://[broken) {still_open.WAIT_LINE}", ""),
                ("a broken link in HTML", f'<a href="http://[broken">x</a> {still_open.WAIT_LINE}', ""),
                ("a host that is none", f"[x](http://a\u2100b.org/) {still_open.WAIT_LINE}", ""),
                ("a character number too long to read", f"&#{'9' * 5000}; {still_open.WAIT_LINE}", ""),
                ("a quote nested too deep", f"[s.space reply context; x] {deep}", ""),
                ("a reply nested too deep", f"[s.space reply context; x] {deep}", "reply_to_event: $q\n"))):
            for sender in (ASKER, self.PERSON):
                with self.subTest(name, sender=sender):
                    self.clear()
                    late, (bad, after) = still_open.OVERDUE_S + 60, (f"task-178495{n}000{k}{len(sender):02}" for k in (1, 2))
                    self.task(bad, sender=sender, text=text, extra=extra, age=late + 60)
                    self.task(after, sender="@lee:example.org", age=late)
                    self.assertEqual(self.sweep(), 2)
                    self.assertEqual(sum("@lee:example.org" in line for line in self.lines()), 1)
                    self.assertEqual({i["task_id"] for i in still_open.list_open_tasks(self.tasks, self.results)}, {bad, after})
                    self.clear()
                    self.task(bad, sender=sender, text=text, extra=extra)
                    self.assertEqual((self.wait(bad)[0], len(self.lines())), (cli.REPLY_POSTED, 1))
                    self.assertFalse((self.results / f"{bad}.txt").exists(), "not closed")

    def test_a_senders_name_counts_for_its_own_address_alone(self):
        for n, (to, name, bare) in enumerate(((ASKER, "Dot", True), (ASKER, "Muse Agent", False), (AGENT, "Dot", False), (AGENT, "Muse Agent", True))):
            with self.subTest(to=to, name=name):
                self.clear()
                tid = f"task-17848900{n:05}"
                self.task(tid, extra="sender_name: Dot\n", text=f"[{name}](https://matrix.to/" + f"#/{to}) {still_open.WAIT_LINE}")
                self.assertEqual(self.wait(tid)[0] == cli.REPLY_NOT_POSTED, bare)

    def test_a_listener_without_the_name_answers_a_named_mention_and_closes_nothing(self):
        for n, kept in enumerate((None, "{", '{"agent": 1, "name": 2}')):
            with self.subTest(kept=kept):
                self.clear()
                path = self.results / task_hold.HOLD_DIR / "agent-name.json"
                path.unlink(missing_ok=True)
                if kept is not None:
                    path.write_text(kept)
                first, again = f"task-17849100{n:05}", f"task-17849200{n:05}"
                for tid, code in ((first, cli.REPLY_POSTED), (again, cli.REPLY_NOT_POSTED)):
                    self.task(tid, text=f"[Muse Agent]({MEMBER}) {still_open.WAIT_LINE}")
                    self.assertEqual(self.wait(tid)[0], code)
                    self.assertFalse((self.results / f"{tid}.txt").exists(), "not closed")
                self.assertEqual(len(self.lines()), 1)

    def test_two_agents_stop_at_a_line_that_was_passed_on_with_a_second_tag(self):
        """Whatever hands the line on puts the tag in front once more, as a mention tool may."""
        for pair in ((AGENT, ASKER), self.OLD_AGENTS):
            for how in ("wait", "sweep"):
                with self.subTest(pair=pair, how=how):
                    sides, said = {}, dict.fromkeys(pair, 0)
                    for a in pair:
                        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                        sides[a] = [root / n for n in ("tasks", "results", "state")]
                        for d in sides[a]:
                            d.mkdir()
                    heard, turn = f"{pair[0]} {still_open.WAIT_LINE}", 0
                    for turn in range(40):
                        me, other = pair[turn % 2], pair[(turn + 1) % 2]
                        self.tasks, self.results, self.state = sides[me]
                        self.cfg.update(AGENT_MXID=me, TASK_DIR=str(self.tasks), RESULT_DIR=str(self.results), STATE_DIR=str(self.state))
                        tid = f"task-17849400{turn:05}"
                        self.task(tid, sender=other, text=f"{me} \u2014 {heard}", age=still_open.OVERDUE_S + 60)
                        self.wait(tid) if how == "wait" else self.sweep()
                        posts: list = []
                        self.drain(posts)
                        if not posts:
                            break
                        said[me] += 1
                        heard = posts[0]
                    self.assertLessEqual(max(said.values()), 0 if pair[0] == AGENT else 2, (turn, said))

    def test_agents_whose_names_nobody_knows_stop_by_themselves(self):
        """A client turns each mention into a link with a display name neither listener has."""
        for pair in ((AGENT, ASKER), self.OLD_AGENTS):
            for how in ("wait", "sweep"):
                with self.subTest(pair=pair, how=how):
                    sides = {}
                    for a in pair:
                        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                        sides[a] = [root / n for n in ("tasks", "results", "state")]
                        for d in sides[a]:
                            d.mkdir()
                    heard, turn = still_open.WAIT_LINE, 0
                    for turn in range(40):
                        me, other = pair[turn % 2], pair[(turn + 1) % 2]
                        self.tasks, self.results, self.state = sides[me]
                        self.cfg.update(AGENT_MXID=me, TASK_DIR=str(self.tasks), RESULT_DIR=str(self.results), STATE_DIR=str(self.state))
                        tid = f"task-17849300{turn:05}"
                        self.task(tid, sender=other, text="[Some Name](https://matrix.to/" + f"#/{me}) {heard}", age=still_open.OVERDUE_S + 60)
                        self.wait(tid) if how == "wait" else self.sweep()
                        posts: list = []
                        self.drain(posts)
                        if not posts:
                            break
                        heard = posts[0].split(" ", 1)[1]
                    self.assertTrue(1 <= turn <= 6, turn)

    def test_a_persons_question_after_a_pasted_line_hears_back(self):
        for n, (name, text) in enumerate(self.own_words(still_open.WAIT_LINE)):
            with self.subTest(name):
                self.clear()
                first, second = f"task-17848700{n:05}", f"task-17848800{n:05}"
                for tid, words in ((first, still_open.WAIT_LINE), (second, text)):
                    self.task(tid, sender=self.PERSON, text=words)
                    self.assertEqual(self.wait(tid)[0], cli.REPLY_POSTED)
                self.assertEqual(len(self.lines()), 2)

    def test_another_agents_line_gets_none_back_whatever_became_of_its_characters(self):
        n = 0
        for line in self.LINES:
            for name, text in self.forms(line):
                with self.subTest(name, line=line):
                    for old in self.results.glob("proactive-*"):
                        old.unlink()
                    n += 1
                    tid = f"task-17847100{n:05}"
                    self.task(tid, age=still_open.OVERDUE_S + 60, text=text)
                    self.assertEqual((self.sweep(), self.lines()), (0, []))
                    code, said = self.wait(tid)
                    self.assertEqual((code, self.lines()), (cli.REPLY_NOT_POSTED, []))
                    self.assertIn("nobody waits for a line", said)

    def test_wait_ends_another_agents_line_for_good(self):
        self.task(text=still_open.WAIT_LINE, age=still_open.OVERDUE_S + 60)
        self.wait()
        self.assertEqual((self.results / f"{TID}.txt").read_text(), "[no-send]\n")
        self.assertEqual(still_open.list_open_tasks(self.tasks, self.results), [], "never listed for a wake again")
        posts: list = []
        self.drain(posts)
        self.assertEqual((self.sweep(), self.wait()[0], posts, self.lines()), (0, cli.REPLY_NOT_POSTED, [], []))

    PERSON, OLD_AGENTS = "@kim:example.org", ("@sutando-ann:example.org", "@sutando-bob:example.org")

    def clear(self):
        for old in (*self.tasks.iterdir(), *self.results.glob("proactive-*"), *self.results.glob(".task-holds/*.line")):
            old.unlink()

    def test_a_persons_message_is_never_taken_for_an_agents_line(self):
        """Each form of a line pasted by a person, and own words that a client may hide in a link or angle brackets."""
        for line in self.LINES:
            for name, text in (*self.forms(line), ("own words as a link", f"[which step is it?](https://link.example.org/x) {line}"),
                               ("own words in angle brackets", f"<which step is it?> {line}"),
                               ("a picture's words", f"[Photo attached: /tmp/a.png] {line}")):
                for sender in (self.PERSON, self.OLD_AGENTS[0]):
                    with self.subTest(name, line=line, sender=sender):
                        self.clear()
                        self.task(sender=sender, text=text)
                        code, said = self.wait()
                        self.assertEqual((code, self.lines()), (cli.REPLY_POSTED, [self.body(still_open.WAIT_LINE, sender)]), said)
                        self.assertFalse((self.results / f"{TID}.txt").exists(), "the item stays open")
                        self.clear()
                        self.task(sender=sender, text=text, age=still_open.OVERDUE_S + 60)
                        self.assertEqual((self.sweep(), self.lines()), (1, [self.body(still_open.OVERDUE_LINE, sender)]))

    def test_an_agent_the_server_names_is_one_whatever_its_name(self):
        old = self.OLD_AGENTS[0]
        for n, (name, extra, sender, agent) in enumerate((
                ("listed", f"room_agent_members: {AGENT}, {old}\n", old, True), ("another case", f"room_agent_members: {old.upper()}\n", old, True),
                ("a run of agent messages", "agent_chain_run: 2\n", old, True), ("not listed", f"room_agent_members: {AGENT}\n", old, False),
                ("a person among agents", f"room_agent_members: {AGENT}\n", self.PERSON, False), ("a body that claims it", "", self.PERSON, False))):
            with self.subTest(name):
                self.clear()
                tid = f"task-17847500{n:05}"
                self.task(tid, sender=sender, extra=extra, text=still_open.WAIT_LINE)
                if name == "a body that claims it":
                    path = self.tasks / f"{tid}.txt"
                    path.write_text(path.read_text() + f"room_agent_members: {self.PERSON}\nagent_chain_run: 3\n")
                self.assertEqual((self.wait(tid)[0], len(self.lines())), (cli.REPLY_NOT_POSTED, 0) if agent else (cli.REPLY_POSTED, 1))

    def test_two_agents_nobody_can_tell_from_people_stop_by_themselves(self):
        """Each run hears the other's line as a message and answers it by `wait` or, untouched, by the keepawake run."""
        for how in ("wait", "sweep", "both"):
            with self.subTest(how):
                self.clear()
                sides, turn, said = {}, 0, {a: 0 for a in self.OLD_AGENTS}
                for a in self.OLD_AGENTS:
                    root = self.enterContext(tempfile.TemporaryDirectory())
                    sides[a] = [Path(root) / n for n in ("tasks", "results", "state")]
                    for d in sides[a]:
                        d.mkdir()
                heard = still_open.WAIT_LINE
                for turn in range(40):
                    me, other = self.OLD_AGENTS[turn % 2], self.OLD_AGENTS[(turn + 1) % 2]
                    self.tasks, self.results, self.state = sides[me]
                    self.cfg.update(AGENT_MXID=me, TASK_DIR=str(self.tasks), RESULT_DIR=str(self.results), STATE_DIR=str(self.state))
                    tid = f"task-17848000{turn:05}"
                    self.task(tid, sender=other, text=f"{me} {heard}", age=still_open.OVERDUE_S + 60)
                    if how == "wait" or how == "both" and turn % 3:
                        self.wait(tid)
                    else:
                        self.sweep()
                    posts: list = []
                    self.drain(posts)
                    if not posts:
                        break
                    said[me] += 1
                    heard = posts[0].split(" ", 1)[1]
                self.assertLess(turn, 39, "it ends")
                self.assertLessEqual(max(said.values()), 1 if how == "wait" else 2, said)
                self.assertGreaterEqual(min(said.values()), 1)

    def test_a_person_who_pastes_the_line_and_then_writes_hears_back_on_both(self):
        for n, (text, told) in enumerate(((still_open.WAIT_LINE, True), ("And now?", True), (f"{still_open.WAIT_LINE} So when?", True),
                                          (still_open.OVERDUE_LINE, True), (still_open.WAIT_LINE, False), ("Hello?", True), ("Hello?", True))):
            tid = f"task-17849000{n:05}"
            self.task(tid, sender=self.PERSON, text=text)
            before = len(self.lines())
            code, said = self.wait(tid)
            with self.subTest(text, n=n):
                self.assertEqual((code == cli.REPLY_POSTED, len(self.lines()) - before), (told, int(told)), said)
                self.assertFalse((self.results / f"{tid}.txt").exists(), "never closed")
        self.assertIn("It stays open; answer it with reply", self.wait("task-1784900000004")[1])

    def test_a_pasted_line_gets_no_late_line_on_top(self):
        for text, late in ((still_open.WAIT_LINE, 0), ("Please send it", 1), (f"[Which step?]({MEMBER}) {still_open.WAIT_LINE}", 1)):
            with self.subTest(text):
                self.clear()
                self.task(sender=self.PERSON, text=text)
                self.wait()
                self.age_line(still_open.LATE_S + 60)
                self.assertEqual(self.sweep(), late)

    def test_the_line_back_counts_per_sender_and_thread_and_a_restart_remembers_it(self):
        def wait(n, sender=self.PERSON, root="$root"):
            tid = f"task-17850000{n:05}"
            self.task(tid, sender=sender, text=still_open.WAIT_LINE)
            path = self.tasks / f"{tid}.txt"
            path.write_text(path.read_text().replace("thread_root: $root\n", f"thread_root: {root}\n" if root else ""))
            return self.wait(tid)[0] == cli.REPLY_POSTED
        self.assertEqual([wait(1), wait(2), wait(3, root="$other"), wait(4, root=""), wait(5, root=""), wait(6, sender="@lee:example.org")],
                         [True, False, True, True, False, True])
        # Its own second try after a crash between the claim and the line is not refused.
        with mock.patch.object(cli, "_publish_once", side_effect=OSError("full")):
            self.assertFalse(wait(7, root="$third"))
        self.assertTrue(wait(7, root="$third"))

    def test_a_person_who_quotes_a_line_in_any_form_is_told(self):
        for line in self.LINES:
            for name, text in self.forms(line):
                for how, message in (("before", f"{text} Please hurry"), ("after", f"Please hurry, you said {text}"),
                                     ("to the agent", f"{AGENT} you wrote: {text}"),
                                     ("quote", f"> <{AGENT}> {text}  Please hurry")):
                    with self.subTest(name, how=how, line=line):
                        self.clear()
                        self.task(age=still_open.OVERDUE_S + 60, text=message)
                        self.assertEqual(self.sweep(), 1)

    def test_the_owner_is_not_told_to_ask_their_owner(self):
        self.task(age=still_open.OVERDUE_S + 60, extra="access_tier: owner\n")
        self.sweep()
        (line,) = self.lines()
        self.assertEqual(line, self.body(still_open.OWNER_OVERDUE_LINE))
        self.assertNotIn("my owner", line)

    def test_one_line_speaks_for_all_a_person_had_written_there_by_then(self):
        late, posts = still_open.OVERDUE_S + 60, []
        (self.tasks / f"{TID}.txt").unlink()
        for n in range(12):
            self.task(f"task-17847000002{n:02}", age=late + n)
        self.task("task-1784700000300", age=late, sender="@anna:example.org")
        self.assertEqual(self.sweep(), 2, "one per person")
        self.drain(posts)
        self.assertEqual((self.sweep(), len(posts)), (0, 2))
        # The one it was said on is answered: the others still wait and are told so.
        told = next(t for n in range(12) if still_open._was_said(self.results, still_open._notice(
            self.results, t := f"task-17847000002{n:02}", task_hold.OVERDUE_TS)))
        self.assertTrue(cli.answer_now(self.results, self.tasks, told, "", "done"))
        self.assertEqual(self.sweep(), 1)

    def test_a_message_written_after_the_line_gets_its_own(self):
        self.task(age=still_open.OVERDUE_S + 3000)
        self.assertEqual(self.sweep(), 1)
        self.age_line(still_open.OVERDUE_S + 600, ts=task_hold.OVERDUE_TS)
        self.task("task-1784700000002", age=still_open.OVERDUE_S + 60)
        self.assertEqual(self.sweep(), 1)

    def test_twelve_promises_get_one_late_line(self):
        for n in range(12):
            self.task(f"task-17847000002{n:02}")
            self.wait(f"task-17847000002{n:02}")
            self.age_line(still_open.LATE_S + 60, f"task-17847000002{n:02}")
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(sum(still_open.LATE_LINE in x for x in self.lines()), 1)

    def test_a_line_that_could_not_be_queued_is_tried_again(self):
        self.task(age=still_open.OVERDUE_S + 60)
        with mock.patch.object(cli, "_publish_once", side_effect=OSError("full")), self.assertRaises(OSError):
            self.sweep()
        self.assertEqual((self.sweep(), len(self.lines())), (1, 1))

    def test_the_keepawake_run_does_it_and_a_fault_never_fails_the_run(self):
        self.task(age=still_open.OVERDUE_S + 60)
        keepalive._say_still_open(self.cfg, time.time())
        self.assertEqual(len(self.lines()), 1)
        with mock.patch.object(still_open, "sweep", side_effect=RuntimeError("x")), contextlib.redirect_stderr(io.StringIO()) as err:
            keepalive._say_still_open(self.cfg, time.time())
        self.assertIn("NOTE still open: RuntimeError", err.getvalue())

    def test_the_scheduled_run_itself_does_it_unless_it_may_not_act(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.multiple(keepalive, _keep_listener=lambda *a: ("up", 0, 0, None), _served_setup=lambda *a: None,
                                    _end_lapsed_asks=lambda *a: None, _settle_upgrade=lambda *a: (None, None)), \
                mock.patch.object(self_upgrade, "recovery_blocked", lambda *a: None):
            for fence, count in (("another install", 0), (None, 1)):
                self.task(age=still_open.OVERDUE_S + 60)
                with mock.patch.object(self_upgrade, "env_hold", lambda *a, f=fence: f):
                    keepalive.keepawake(self.cfg, self.state / "keepalive.log")
                self.assertEqual(len(self.lines()), count)

    def drain(self, posts, refuse=None, before_send=None, url="https://chat.s.space/relay", keys=None):
        """One real pass of the drain; `refuse` is raised by the gateway, `before_send` runs once the line is claimed."""
        from ag2_sparrow import remote_gateway_bridge as gb

        def req(method, path, payload=None, timeout=None, **_kw):
            if method == "POST":
                if keys is not None:
                    keys.append(payload["dedupe_key"])
                if refuse is not None:
                    raise refuse
                posts.append(payload["body"])
            return {"ok": True, "event_id": "$evt"}
        real, ran = gb._proactive_dispatch_veto, []

        def veto(*a):
            if before_send is not None and not ran:
                ran.append(before_send())
            return real(*a)
        with mock.patch.multiple(gb, RESULTS_DIR=self.results, ARCHIVE_RESULTS_DIR=self.results / "archive", TASKS_DIR=self.tasks,
                                 UNDELIVERABLE_RESULTS_DIR=self.results / "undelivered", PROACTIVE_ROOM="", URL=url, _req=req,
                                 PROACTIVE_CLAIM_GATE=None, _log=lambda m: None, _STATE=self.state, _proactive_dispatch_veto=veto,
                                 PROACTIVE_DISPATCH_GATE=None), \
                mock.patch.dict(gb._ROUTING, {"owner_dm": "", "loaded": True, "next": time.time() + 3600}), \
                mock.patch.dict(os.environ, {"AGENT_MXID": AGENT}), mock.patch.dict(gb._HOLD_BACKOFF, clear=True):
            gb._post_proactive()

    def answer(self):
        self.assertTrue(cli.answer_now(self.results, self.tasks, TID, "", "done"))

    SAYERS = (("wait", f"{ASKER} {still_open.WAIT_LINE}"), ("the package", f"{ASKER} {still_open.OVERDUE_LINE}"))

    def say(self, who):
        self.wait() if who == "wait" else self.sweep()

    @contextlib.contextmanager
    def fresh(self, *case):
        """An item of its own, old enough for both ways to say the line."""
        with self.subTest(case), tempfile.TemporaryDirectory() as d:
            self.tasks, self.results, self.state = (Path(d) / n for n in ("tasks", "results", "state"))
            for p in (self.tasks, self.results, self.state):
                p.mkdir()
            self.cfg.update(TASK_DIR=str(self.tasks), RESULT_DIR=str(self.results), STATE_DIR=str(self.state))
            self.task(age=still_open.OVERDUE_S + 60)
            yield

    def test_the_line_goes_out_once_however_often_it_is_said(self):
        for who, line in self.SAYERS:
            with self.fresh(who):
                posts: list = []
                for _ in range(3):
                    self.say(who)
                    self.drain(posts)
                    self.wait()
                    self.sweep()
                self.assertEqual(posts, [line])

    def test_an_answer_that_is_ready_before_the_line_is_sent_withdraws_it_for_good(self):
        for who, _line in self.SAYERS:
            with self.fresh(who):
                posts: list = []
                self.say(who)
                self.answer()
                for _ in range(2):
                    self.drain(posts)
                    self.say(who)
                self.assertEqual(posts, [])
                self.assertEqual((self.results / f"{TID}.txt").read_text(), "done", "the answer is untouched")

    def test_an_answer_or_a_hold_between_the_claim_and_the_send_withdraws_it(self):
        for name, meanwhile in (("answer", lambda: (self.results / f"{TID}.txt").write_text("done")),
                                ("hold", lambda: task_hold.place(self.results, TID))):
            for who, _line in self.SAYERS:
                with self.fresh(who, name):
                    posts: list = []
                    self.say(who)
                    self.drain(posts, before_send=meanwhile)
                    self.drain(posts)
                    self.assertEqual(posts, [])

    def test_a_refused_line_is_sent_later_unless_the_answer_came_first(self):
        for answered in (False, True):
            for who, line in self.SAYERS:
                with self.fresh(who, answered):
                    posts: list = []
                    self.say(who)
                    self.drain(posts, refuse=urllib.error.HTTPError("u", 429, "slow down", {}, None))
                    if answered:
                        self.answer()
                    for item in self.results.rglob(".items/*.json"):        # the retry is due now
                        record = json.loads(item.read_text())
                        if record.get("retry"):
                            record["retry"]["next_attempt_at"] = record["retry"]["started_at"]
                            item.write_text(json.dumps(record))
                    self.say(who)
                    self.drain(posts)
                    self.assertEqual(posts, [] if answered else [line])

    def due_again(self):
        for item in self.results.rglob(".items/*.json"):
            record = json.loads(item.read_text())
            if record.get("retry"):
                record["retry"]["next_attempt_at"] = record["retry"]["started_at"]
                item.write_text(json.dumps(record))

    LOST = (urllib.error.HTTPError("u", 503, "down", {}, None), TimeoutError("no answer"), ValueError("cut"))

    def test_a_send_with_no_known_outcome_is_made_again_under_the_same_key(self):
        for who, line in self.SAYERS:
            for lost in self.LOST:
                with self.fresh(who, repr(lost)):
                    posts, keys = [], []
                    self.say(who)
                    self.drain(posts, refuse=lost, keys=keys)
                    self.due_again()
                    self.drain(posts, keys=keys)
                    self.drain(posts, keys=keys)
                    self.assertEqual((posts, len(keys), len(set(keys))), ([line], 2, 1))

    def test_it_is_not_made_again_where_a_repeat_may_post_twice(self):
        for who, _line in self.SAYERS:
            for name, url, late in (("a relay we do not run", "https://relay.example.org", 0),
                                    ("the key may be forgotten", "https://chat.s.space/relay", 1300)):
                with self.fresh(who, name):
                    posts: list = []
                    self.say(who)
                    self.drain(posts, refuse=TimeoutError("no answer"), url=url)
                    self.due_again()
                    with mock.patch("time.time", lambda now=time.time() + late: now):
                        self.drain(posts, url=url)
                        self.say(who)
                    self.assertEqual((posts, self.lines()), ([], []))

    def test_a_line_given_up_is_followed_by_the_late_one(self):
        posts: list = []
        self.task(age=still_open.OVERDUE_S + 60)
        self.sweep()
        self.drain(posts, refuse=TimeoutError("no answer"), url="https://relay.example.org")
        self.assertEqual(self.sweep(), 0)
        self.age_line(still_open.LATE_S + 60, ts=task_hold.OVERDUE_TS)
        self.assertEqual(self.sweep(), 1)
        self.drain(posts)
        self.assertEqual(posts, [f"{ASKER} {still_open.LATE_LINE}"])

    def test_a_crash_before_the_line_is_published_leaves_nothing_that_stops_the_next_try(self):
        code = ("import os, sys\nfrom pathlib import Path\nfrom ag2_sparrow.adapters.hatch import cli, still_open\n"
                "os.link = lambda *a, **k: os._exit(9)\n"
                "still_open.say(Path(sys.argv[1]), sys.argv[2], {'room_id': '!r:x', 'sender': '@a:x'}, 'x', 10**6)\n")
        for who, line in self.SAYERS:
            with self.fresh(who):
                died = subprocess.run([sys.executable, "-c", code, str(self.results), TID], capture_output=True, text=True, timeout=60,
                                      env=isolated_child_env(PYTHONPATH=os.pathsep.join(sys.path)))
                self.assertEqual((died.returncode, self.lines()), (9, []), died.stderr)
                posts: list = []
                self.say(who)
                self.drain(posts)
                self.assertEqual(posts, [line])

    def test_a_crash_after_the_claim_neither_loses_nor_doubles_it(self):
        for who, line in self.SAYERS:
            with self.fresh(who):
                self.say(who)
                queued = next(self.results.glob("proactive-*.txt"))
                queued.rename(queued.with_name(f"{queued.stem}.sending.99999999"))
                self.wait()
                self.sweep()
                self.assertEqual(self.lines(), [], "the claim is the line")

    def test_the_agent_is_told_to_say_it_before_a_hand_over(self):
        text, _source = runtime_text.wake_context(None, {"<REPLY_COMMAND>": "/bin/x"})
        self.assertGreater(text.index("first run `/bin/x wait <its result_file>` once"), text.index(runtime_text.PRECEDENCE))
        self.assertTrue(runtime_text._commands_ok(runtime_text.OWNER_CARD_RULE))


if __name__ == "__main__":
    unittest.main()
