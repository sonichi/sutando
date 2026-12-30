#!/usr/bin/env python3
"""A message that does not go out whole: what is in the chat afterwards, on every bridge that sends one.

The real loops of the Slack, Telegram and Discord bridges run against stand-ins for the three services, with a clock
that only the loops' own sleep moves. Nothing here reaches a network.

Run: python3 tests/unsent-message.test.py
"""
from _helpers.hermetic_env import isolate_os_environ
from _helpers.race import Race

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import asyncio
import contextlib
import errno
import importlib.util
import io
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")]
HOME = Path(tempfile.mkdtemp(prefix="unsent-home-"))
os.environ.update(CLAUDE_CONFIG_DIR=str(HOME), SLACK_BOT_TOKEN="xoxb-test-not-real", SLACK_APP_TOKEN="xapp-test-not-real",
                  TELEGRAM_BOT_TOKEN="test-not-real", DISCORD_BOT_TOKEN="test-not-real", SUTANDO_TEST_MODE="1",
                  SUTANDO_WORKSPACE=str(HOME / "ws"))
(HOME / "ws" / "state").mkdir(parents=True)
for bridge, owner in (("slack", "UOWNER"), ("telegram", "4242"), ("discord", "4242")):
    (HOME / "channels" / bridge).mkdir(parents=True)
    (HOME / "channels" / bridge / "access.json").write_text(json.dumps({"allowFrom": [owner]}))


def stub(name, **attrs):
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name] = module


event = lambda self, *a, **k: (lambda fn: fn)  # noqa: E731
stub("slack_bolt", App=type("App", (), {"__init__": lambda self, **kw: None, "event": event, "client": None}))
stub("slack_bolt.adapter")
stub("slack_bolt.adapter.socket_mode", SocketModeHandler=type("H", (), {"__init__": lambda self, *a, **kw: None}))
stub("slack_sdk")
stub("slack_sdk.errors", SlackApiError=type("SlackApiError", (Exception,), {}))
stub("discord", Intents=type("I", (), {"default": staticmethod(lambda: types.SimpleNamespace(message_content=False))}),
     Client=type("C", (), {"__init__": lambda self, **kw: None, "event": staticmethod(lambda fn: fn)}),
     File=lambda path: ("file", path), Message=type("M", (), {}), DMChannel=type("D", (), {}))


def once(function):
    """The skills of this checkout do not change meanwhile; asking for them again on each of some thousand passes takes
    most of the time here."""
    answers = {}

    def ask(field, roots, *more):
        key = (field, str(roots), str(more))
        if key not in answers:
            answers[key] = function(field, roots, *more)
        return answers[key]
    return ask


skill_roots = importlib.import_module("skill_roots")
skill_roots.declared_scripts, skill_roots.declared_values = once(skill_roots.declared_scripts), once(skill_roots.declared_values)


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_unsent", REPO / "src" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


import dedup_recovery  # noqa: E402
import proactive_recovery as pr  # noqa: E402
import unsent_message as um  # noqa: E402

sb, tb, db = load("slack-bridge"), load("telegram-bridge"), load("discord-bridge")
import slack_result_delivery as srd  # noqa: E402
from policy.egress import account_identity  # noqa: E402

BACKEND = srd.DesignAClaimBackend
PARTLY, UNSURE = um.SAID[um.Fate.PARTLY], um.SAID[um.Fate.UNCONFIRMED]
OFFLINE = urllib.error.URLError(socket.gaierror(8, "nodename nor servname provided"))
TIMEOUT = TimeoutError("The read operation timed out")
ODD = type("ReplyWasNoReply", (Exception,), {})("a broken answer, of a kind nobody here knows")


one, discord_client = importlib.import_module("discord_one_try"), importlib.import_module("channels.discord.client")


def to_send(argv) -> Path:
    """The file dm-result.py is given, with its mark placed as the script does it before its first byte."""
    path = Path(argv[argv.index("--file") + 1])
    if "--marks" in argv and pr.begin(path, "discord") != pr.SENDING:
        raise AssertionError(f"{path.name} is being sent already")
    return path


def while_connecting(error):
    """`error` as Python's HTTP client raises it when it cannot connect."""
    with mock.patch.object(socket, "create_connection", side_effect=error), contextlib.suppress(OSError):
        urllib.request.urlopen("http://127.0.0.1:9/")
    return urllib.error.URLError(error)


CONNECTING = while_connecting(OSError(errno.ENETUNREACH, "unreachable")), while_connecting(TimeoutError("timed out"))


@contextlib.contextmanager
def folders_answer(code):
    """Every flush of a folder is answered with this error; files are flushed as usual."""
    import stat
    real = os.fsync

    def sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(code, "the system's answer")
        real(fd)
    with mock.patch.object(os, "fsync", sync):
        yield


def http(code):
    return urllib.error.HTTPError("https://api.invalid", code, "x", {}, io.BytesIO(b"{}"))


REAL_FSYNC = os.fsync


def no_flush(_fd):
    """One function for every set-up, so that a case which sets up again can still tell that its own patch is gone."""


class Stop(BaseException):
    """Ends a loop; not an Exception, so no handler takes it for a failure."""


class Base(unittest.TestCase):
    gone = None         # a process that has ended

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.results, self.tasks, self.state = (self.ws / d for d in ("results", "tasks", "state"))
        for d in (self.results / "archive", self.tasks / "archive", self.state):
            d.mkdir(parents=True)
        self.now, self.end, self.pace = 1_800_000_000.0, 0.0, 1.0
        self.chat, self.tried = [], 0       # what a person sees, as (place, thread, text or "file name")
        self.broken = lambda kind, what: None
        self.route_is_kept = True   # whether Slack's list of routes can be written
        um._UNTOLD.clear(), um._NOT_FLUSHED.clear(), pr._UNSETTLED.clear(), pr._MINE.clear(), pr._TO_GO.clear()
        self.dies_after = None      # the bridge ends right after this text was taken by the service
        pr._HELD.clear()
        nobody = account_identity.Known((), ())     # what a hermetic run reads anyway, but it looks on every send
        patches = [mock.patch.object(account_identity, "known", lambda *a, **k: nobody)]
        if os.fsync is REAL_FSYNC:      # not over a case's own fault: several set up again while one is on
            patches.append(mock.patch.object(os, "fsync", no_flush))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        for name, fn in (("time", lambda: self.now), ("sleep", self.sleep)):
            p = mock.patch("time." + name, fn)
            p.start()
            self.addCleanup(p.stop)
        for module in (sb, tb, db):
            p = mock.patch.multiple(module, REPO=self.ws, RESULTS_DIR=self.results, TASKS_DIR=self.tasks, STATE_DIR=self.state)
            p.start()
            self.addCleanup(p.stop)
        for module in (sb, tb):
            p = mock.patch.multiple(module, ARCHIVE_RESULTS_DIR=self.results / "archive", ARCHIVE_TASKS_DIR=self.tasks / "archive",
                                    OWNER_ACTIVITY_FILE=self.state / "last-owner-activity.json", _is_path_sendable=lambda p: True)
            p.start()
            self.addCleanup(p.stop)
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def sleep(self, seconds):
        self.now += seconds * self.pace
        if self.now >= self.end:
            raise Stop

    def send(self, place, thread, kind, what):
        """One call to the service: `broken` says what it answers, an exception or None for an ordinary yes."""
        self.tried += 1
        error = self.broken(kind, what)
        if error is not None:
            error.__traceback__ = None      # one error for some thousand tries: else it grows with each
            raise error
        self.chat.append((place, thread, what))
        if self.dies_after == what:
            self.dies_after = None
            raise Stop

    def marks(self):
        folder = self.results / pr._MARKS
        return sorted(folder.glob("*.json")) if folder.exists() else []

    def nothing_can_be_moved(self):
        """Neither undelivered/ nor the archive takes a file, and none can be renamed where it is."""
        (self.results / "undelivered").write_text("in the way")
        moves = mock.patch("task_archive._move_without_clobbering", side_effect=OSError("disk full"))
        moves.start()
        self.addCleanup(moves.stop)
        return lambda: (moves.stop(), (self.results / "undelivered").unlink())

    def bridge_died(self):
        """The process that sent is gone: its marks name one that has ended."""
        if self.gone is None:
            Base.gone = subprocess.Popen([sys.executable, "-c", ""])
            self.gone.wait()
        um._UNTOLD.clear(), pr._HELD.clear(), um._NOT_FLUSHED.clear(), pr._UNSETTLED.clear(), pr._MINE.clear(), pr._TO_GO.clear()        # it knew these only itself
        for mark in self.marks():
            mark.write_text(json.dumps({**json.loads(mark.read_text()), "pid": self.gone.pid}))
        for claim in self.results.glob(".outbox*/.claims/*.claim"):
            claim.write_text(json.dumps({**json.loads(claim.read_text()), "pid": self.gone.pid}))
        pr._HELD.clear()

    def another_bridge_sends(self, message):
        """The mark of a bridge that runs, and is not this one."""
        other = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        self.addCleanup(lambda: (other.stdin.close(), other.wait()))
        note = pr.note_beside(message, ".json")
        note.parent.mkdir(exist_ok=True)
        note.write_text(json.dumps({"bridge": getattr(self, "name", "discord"), "pid": other.pid, "start": pr.process_identity(other.pid).start_usec}))

    @contextlib.contextmanager
    def no_line_can_be_written(self, nor_a_mark=False):
        """The disk is full for the lines about messages; with `nor_a_mark` also for what is added to a mark."""
        def full(*_a, **_k):
            raise OSError(errno.ENOSPC, "no space left")
        real = um._write_once
        with mock.patch.object(um, "_write_once", lambda target, words: False), \
                mock.patch.object(pr, "_add_to_mark", (lambda *a, **k: None) if nor_a_mark else pr._add_to_mark):
            yield
        self.assertIs(um._write_once, real)

    @contextlib.contextmanager
    def lines_fail_at(self, step):
        """One step of writing a line fails: its content is not flushed, its name not given, or its folder not flushed."""
        real_sync, real_link, real_folder = os.fsync, os.link, pr.flush_folder

        def is_line(path):
            return Path(path).name.lstrip(".").startswith(("note-", "proactive-not-sent-")) and Path(path).parent == self.results

        def sync(fd):
            if step == "content" and os.fstat(fd).st_ino in [p.stat().st_ino for p in self.results.glob(".*.tmp") if is_line(p)]:
                raise OSError(errno.EIO, "content not flushed")
            real_sync(fd)

        def link(a, b, **k):
            if step == "name" and is_line(b):
                raise OSError(errno.ENOSPC, "no name given")
            real_link(a, b, **k)

        def folder(path):
            if step == "folder" and Path(path) == self.results:
                raise OSError(errno.EIO, "folder not flushed")
            real_folder(path)
        with mock.patch.object(os, "fsync", sync), mock.patch.object(os, "link", link), mock.patch.object(pr, "flush_folder", folder):
            yield

    @contextlib.contextmanager
    def no_folder_is_flushed_after_the_send(self, tries):
        real = pr.flush_folder

        def flush(folder):
            if tries:
                raise OSError(errno.EIO, "folder not flushed")
            real(folder)
        with mock.patch.object(pr, "flush_folder", flush):
            yield

    def assert_pauses(self, at):
        """Six tries or more, at these times, none before the pause after the one before it was over."""
        self.assertGreaterEqual(len(at), 6, "it is tried again")
        early = [(n, b - a) for n, (a, b) in enumerate(zip(at, at[1:])) if b - a < min(2.0 ** n, um.PACE_MAX_S) - 0.001]
        self.assertEqual(early, [], "(try, seconds until the next)")

    def said(self):
        return [what for _, _, what in self.chat]

    def kept(self):
        folder = self.results / "undelivered"
        return sorted(p.read_text() for p in folder.iterdir()) if folder.exists() else []

    def left(self):
        return sorted(p.name for p in self.results.iterdir() if p.is_file() and not p.name.startswith("."))


class Slack:
    """Reply in thread 1.1 of channel C0ASK1234; the owner's DM is D0OWNER."""
    where, owner = ("C0ASK1234", "1.1"), ("D0OWNER", None)
    module = sb

    def setUp(self):
        super().setUp()
        srd.TRIES.__init__(), sb._OWN_TRIES.__init__(), srd._BACKENDS.clear()
        p = mock.patch.object(srd, "DesignAClaimBackend", lambda *a, **k: BACKEND(*a, clock=lambda: self.now, **k))
        p.start()
        self.addCleanup(p.stop)
        client = types.SimpleNamespace(
            chat_postMessage=lambda channel, text, thread_ts=None, **_: self.send(channel, thread_ts, "text", text) or
            types.SimpleNamespace(status_code=200, data={"ok": True, "ts": "1.2"}),
            files_upload_v2=lambda channel, filename, thread_ts=None, **_: self.send(channel, thread_ts, "file", filename),
            conversations_open=lambda users: {"channel": {"id": "D0OWNER"}})
        for p in (mock.patch.object(sb, "app", types.SimpleNamespace(client=client)),
                  mock.patch.object(sb, "_atomic_write_pending_replies", lambda *a: self.route_is_kept),
                  mock.patch.object(sb, "_other_bridges_configured", lambda: False)):
            p.start()
            self.addCleanup(p.stop)
        sb.pending_replies.clear()

    def answer(self, tid, text):
        (self.tasks / f"{tid}.txt").write_text(f"id: {tid}\nsource: slack\naccess_tier: owner\ntask: hi\n")
        (self.results / f"{tid}.txt").write_text(text)
        sb.pending_replies[tid] = {"channel": self.where[0], "thread_ts": self.where[1], "submitted_at": self.now,
                                   "access_tier": "owner"}

    def test_a_route_without_a_level_is_somebody_elses(self):
        self.answer("task-1", "The answer")
        del sb.pending_replies["task-1"]["access_tier"]
        self.broken = lambda kind, what: self.refusal() if what == "The answer" else None
        self.run_for(um.REFUSED_FOR_S + 300)
        self.assertIn((*self.where, um.not_here()), self.chat)

    def somebody_else_asks(self, tid, text):
        self.answer(tid, text)
        sb.pending_replies[tid]["access_tier"] = "team"
        return self.where

    def run_for(self, seconds):
        self.end, self.pace = self.now + seconds, min(60.0, max(1.0, seconds / 400))      # a day in some hundred passes
        with self.assertRaises(Stop):
            sb.result_watcher()

    restart = staticmethod(lambda: (srd.TRIES.__init__(), sb._OWN_TRIES.__init__(), srd._BACKENDS.clear(),
                                    sb._recover_orphan_sending_files()))

    @staticmethod
    def refusal():
        e = sys.modules["slack_sdk.errors"].SlackApiError("too_large")
        e.response = types.SimpleNamespace(status_code=200, data={"ok": False, "error": "file_too_large"})
        return e

    server_error = staticmethod(lambda: type("E", (Exception,), {"response": types.SimpleNamespace(status_code=503, data={})})())


class Telegram:
    where = owner = (4242, None)
    module = tb

    def setUp(self):
        super().setUp()
        tb._TRIES.__init__()
        (self.state / "last-owner-activity.json").write_text('{"channel": "telegram"}')

        def urlopen(req, timeout=0):
            method = req.full_url.rsplit("/", 1)[-1]
            if method in ("sendMessage", "sendDocument"):
                if method == "sendMessage":
                    said = json.loads(req.data)
                    self.send(said["chat_id"], None, "text", said["text"])
                else:
                    self.send(4242, None, "file", req.data.split(b'filename="')[1].split(b'"')[0].decode())
            return contextlib.closing(io.BytesIO(b'{"ok": true, "result": []}'))
        for p in (mock.patch.object(tb.urllib.request, "urlopen", urlopen), mock.patch.object(tb, "_single_instance_acquire", lambda *a: None),
                  mock.patch.object(tb, "log_privacy_setting", lambda *a: ""), mock.patch.object(tb, "load_allowed", lambda: {"4242"}),
                  mock.patch.object(tb, "ACCESS_FILE", HOME / "channels" / "telegram" / "access.json")):
            p.start()
            self.addCleanup(p.stop)

    def answer(self, tid, text, chat=4242):
        (self.tasks / f"{tid}.txt").write_text(f"id: {tid}\nsource: telegram\nchat_id: {chat}\naccess_tier: owner\ntask: hi\n")
        (self.results / f"{tid}.txt").write_text(text)

    def test_the_owner_too_reads_that_his_file_was_too_big(self):
        doc = self.results / "big.pdf"
        doc.write_text("x")
        self.answer("task-1", f"[file: {doc}]")
        self.broken = lambda kind, what: http(413) if kind == "file" else None
        self.run_for(um.REFUSED_FOR_S + 300)
        self.assertEqual(self.said(), [um.about_a_big_file("telegram")])

    def test_a_file_that_is_too_big_is_said_as_that(self):
        for body, words in (("[file: PLAN]", um.about_a_big_file("telegram")), ("The answer", um.not_here())):
            self.setUp()
            doc = self.results / "big.pdf"
            doc.write_text("x")
            there = self.ask("task-1", text=body.replace("PLAN", str(doc)))
            self.broken = lambda kind, what: http(413) if kind == "file" or what == "The answer" else None
            self.run_for(um.REFUSED_FOR_S + 300)
            self.assertEqual([m[2] for m in self.chat if m[:2] == there], [words])

    def test_in_a_group_the_line_is_a_reply_to_the_question(self):
        for chat, quoted in ((-1001, 55), (77, None)):
            self.setUp()
            self.answer("task-1", "The answer", chat)
            self.headers("task-1", "user_id: 7\nsource_message_id: 55")
            self.broken = lambda kind, what: self.refusal() if what == "The answer" else None
            real, replies = tb.send_reply, []
            with mock.patch.object(tb, "send_reply", lambda c, t, **k: replies.append((c, t.strip(), k.get("reply_to"))) or real(c, t, **k)):
                self.run_for(um.REFUSED_FOR_S + 300)
            self.assertIn((chat, um.not_here(), quoted), replies)

    def somebody_else_asks(self, tid, text):
        self.answer(tid, text, 77)
        return 77, None

    def test_an_access_file_that_cannot_be_read_names_the_owner_by_the_setting_only(self):
        with mock.patch.object(tb, "ACCESS_FILE", self.ws / "gone.json"):
            self.assertFalse(tb._own_messages_go_to(4242))
            with mock.patch.object(tb, "config_get_env_first", lambda *a: "4242"):
                self.assertTrue(tb._own_messages_go_to(4242))

    def run_for(self, seconds):
        self.end, self.pace = self.now + seconds, min(60.0, max(1.0, seconds / 400))      # a day in some hundred passes
        with self.assertRaises(Stop):
            tb.main()

    restart = staticmethod(lambda: tb._TRIES.__init__())
    refusal, server_error = staticmethod(lambda: http(413)), staticmethod(lambda: http(502))


class Chat:
    """The same cases for each bridge, once for an answer and once for a message of the bridge's own."""

    def both(self, text, broken, check, seconds=120):
        """`check(own)` after an answer with this text, then after a message of the bridge's own."""
        for own in (False, True):
            with self.subTest(own_message=own):
                self.setUp()
                (self.ws / "plan.pdf").write_text("x")
                self.broken = broken
                words = text.replace("PLAN", str(self.ws / "plan.pdf"))
                if own:
                    (self.results / f"proactive-brief.to-{self.name}.txt").write_text(words)
                else:
                    self.answer("task-1", words)
                self.run_for(seconds)
                check(own)

    def assert_place(self, own):
        self.assertEqual({(p, t) for p, t, _ in self.chat}, {self.owner if own else self.where}, "said where the message was")

    def test_a_file_that_is_refused_leaves_the_text_once_and_one_line(self):
        def check(own):
            self.assertEqual(self.said(), ["Here it is", PARTLY])
            self.assert_place(own)
            self.assertEqual((len(self.kept()), "Here it is" in self.kept()[0], self.left()), (1, True, []))
        self.both("Here it is\n[file: PLAN]", lambda kind, what: self.refusal() if kind == "file" else None, check)

    def test_a_later_part_that_fails_leaves_the_first_once_and_one_line(self):
        long = "a" * 3990 + "\n" + "b" * 3990
        for error in (self.refusal(), TIMEOUT, OFFLINE, self.server_error()):
            failed = []

            def once(kind, what, error=error, failed=failed):
                if what.startswith("b") and not failed:
                    failed.append(1)
                    return error
                return None

            def check(own, error=error, failed=failed):
                self.assertEqual([w[:1] if len(w) > 200 else w for w in self.said()], ["a", PARTLY], repr(error))
                failed.clear()
            self.both(long, once, check)

    def test_a_timeout_or_a_server_error_is_never_tried_again(self):
        for error in (TIMEOUT, self.server_error(), ConnectionResetError(errno.ECONNRESET, "reset"), ODD):
            def check(own, error=error):
                self.assertEqual((self.said(), self.tried), ([UNSURE], 2), repr(error))
                self.assert_place(own)
                self.assertEqual(self.left(), [])
            self.both("The answer", lambda kind, what, error=error: error if what == "The answer" else None, check, 3 * 3600)

    def test_no_network_is_waited_out_and_the_message_comes_once(self):
        for error in (OFFLINE, urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "refused")),
                      *CONNECTING):
            def check(own, error=error):
                self.assertEqual((self.said(), self.kept(), self.left()), (["The answer"], [], []), repr(error))
            self.both("The answer", lambda kind, what, error=error: error if self.now < self.start + 3 * 3600 else None, check, 4 * 3600)

    def test_a_restart_while_offline_loses_nothing_and_repeats_nothing(self):
        self.answer("task-1", "The answer")
        self.broken = lambda kind, what: OFFLINE
        self.run_for(1800)
        self.restart()
        self.broken = lambda kind, what: None
        self.run_for(600)
        self.restart()
        self.run_for(600)
        self.assertEqual(self.said(), ["The answer"])

    def test_the_line_itself_does_not_repeat(self):
        """Whatever becomes of the line, it is sent at most once and nothing is said about it."""
        for error in (self.refusal(), TIMEOUT, self.server_error()):
            lines = []

            def broken(kind, what, error=error, lines=lines):
                if what in (PARTLY, UNSURE):
                    lines.append(what)
                    return error
                return TIMEOUT

            def check(own, error=error, lines=lines):
                self.assertEqual((self.said(), self.left()), ([], []), repr(error))
                self.assertEqual(set(lines), {UNSURE})
                if error is TIMEOUT:
                    self.assertEqual(len(lines), 1, "it may have arrived")
                self.assertFalse(list(self.results.rglob("*not-sent-not-sent*")) + list(self.results.rglob("note-note*")))
                lines.clear()
            self.both("The answer", broken, check, 2 * 3600)

    def test_the_line_waits_for_the_network_too(self):
        self.both("Here it is\n[file: PLAN]", lambda kind, what: self.refusal() if kind == "file" else
                  OFFLINE if what == PARTLY and self.now < self.start + 3600 else None,
                  lambda own: self.assertEqual(self.said(), ["Here it is", PARTLY]), 2 * 3600)

    def test_one_that_is_given_up_on_is_told_to_the_owner(self):
        for error, waits, own in ((e, w, o) for o in (False, True)
                                  for e, w in ((self.refusal(), um.REFUSED_FOR_S), (OFFLINE, um.RETRY_FOR_S))):
            with self.subTest(error=repr(error), own_message=own):
                self.setUp()
                name = f"proactive-brief.to-{self.name}.txt" if own else "task-1.txt"
                if own:
                    (self.results / name).write_text("The answer")
                else:
                    self.answer("task-1", "The answer")
                self.broken = lambda kind, what, error=error: error if what == "The answer" else None
                self.run_for(waits - 60)
                self.assertEqual((self.said(), self.left()), ([], [name]), "still tried")
                self.run_for(1200)
                self.assertEqual([(p, w) for p, _, w in self.chat], [(self.owner[0], um.given_up(self.name))])
                self.assertIn("The answer", self.kept()[0])
                self.assertEqual(self.left(), [])

    def test_somebody_else_whose_answer_did_not_go_out_hears_it_once_where_they_asked(self):
        for error, waits in ((self.refusal(), um.REFUSED_FOR_S), (OFFLINE, um.RETRY_FOR_S)):
            for the_place_too in (False, True):
                for owner_line_waits in (False, True):
                    with self.subTest(error=repr(error), the_place_too=the_place_too, owner_line_waits=owner_line_waits):
                        self.setUp()
                        there = self.somebody_else_asks("task-1", "The answer")
                        never = ("The answer", um.not_here()) if the_place_too else ("The answer",)
                        self.broken = lambda kind, what, error=error, never=never: error if what in never else None
                        real, asked = um._write_once, []

                        def write(target, words, real=real, asked=asked, waits=owner_line_waits):
                            asked.append(words)
                            return real(target, words) if not waits or words == um.not_here() or len(asked) > 4 else False
                        with mock.patch.object(um, "_write_once", write):
                            self.run_for(2 * waits + 3600)
                        self.assertEqual(sorted(self.chat, key=str), sorted(
                            ([] if the_place_too else [(*there, um.not_here())]) + [(*self.owner, um.given_up(self.name))], key=str))
                        self.assertEqual((asked.count(um.not_here()), self.left()), (1, []))

    def headers(self, tid, extra):
        """The task as its bridge writes it: who asked, and where."""
        task = self.tasks / f"{tid}.txt"
        task.write_text(task.read_text().replace("task: hi", f"{extra}\ntask: hi"))

    def ask(self, tid, who="U1", text=None):
        # The files' own times are the real clock's, which this test's clock is far ahead of.
        for where, name in ((dedup_recovery, "ASK_AGAIN_EVERY_S"), (um, "_ASKERS_KEPT_S")):
            p = mock.patch.object(where, name, 1e9)
            p.start()
            self.addCleanup(p.stop)
        there = self.somebody_else_asks(tid, text or f"The answer {tid}")
        self.headers(tid, f"user_id: {who}\nchannel_id: {there[0]}")
        return there

    def test_the_lost_answers_of_one_person_in_one_outage_are_one_line_with_their_number(self):
        for n in range(4):
            there = self.ask(f"task-{n}")
        self.ask("task-9", "U2")
        end = self.now + um.RETRY_FOR_S + 3 * 3600
        self.broken = lambda kind, what: OFFLINE if self.now < end else None
        self.run_for(um.RETRY_FOR_S + 4 * 3600)
        self.assertEqual(sorted(m[2] for m in self.chat if m[:2] == there),
                         ["I couldn't send 4 of my answers here. Please ask me again.", um.not_here()])
        self.assertEqual([m[2] for m in self.chat if m[:2] == self.owner], [um.given_up(self.name)] * 5)
        self.assertEqual(self.left(), [])

    def test_somebody_is_asked_to_ask_again_once_an_hour(self):
        self.broken = lambda kind, what: self.refusal() if what.startswith("The answer") else None
        there = self.ask("task-1")
        self.run_for(um.REFUSED_FOR_S + 300)
        self.ask("task-2")
        self.run_for(um.REFUSED_FOR_S + 300)
        self.assertEqual([m[2] for m in self.chat if m[:2] == there], [um.not_here(), "I couldn't send my answer here."])

    def test_a_line_that_could_not_be_counted_or_noted_loses_nobody(self):
        there = self.ask("task-1")
        self.ask("task-2")
        end = self.now + um.RETRY_FOR_S + 3 * 3600
        self.broken = lambda kind, what: OFFLINE if self.now < end else None
        real, failed = pr.write_flushed, []

        def write(target, text, place):
            if place is os.replace and len(failed) < 3:         # each step fails, some more than once
                failed.append(target.name)
                raise OSError(errno.ENOSPC, "no space left")
            return real(target, text, place)
        with mock.patch.object(pr, "write_flushed", write):
            self.run_for(um.RETRY_FOR_S + 4 * 3600)
        self.assertEqual(len(failed), 3)
        said = [m[2] for m in self.chat if m[:2] == there]
        self.assertTrue(said in ([um.not_here(2)], [um.not_here(), "I couldn't send my answer here."],
                                 ["I couldn't send my answer here.", um.not_here()]), said)

    def test_an_answer_that_could_not_be_counted_in_the_waiting_line_is_tried_again(self):
        for tid in ("task-1", "task-2", "task-3"):
            self.ask(tid)
        line = lambda tid: self.results / f"note-{tid}.txt"
        tell = lambda tid: um.tell_asker(self.results, self.tasks, self.name, tid, "here", line(tid))
        self.assertTrue(tell("task-1"))
        with mock.patch.object(pr, "write_flushed", side_effect=OSError(errno.ENOSPC, "no space left")):
            self.assertFalse(tell("task-2"), "the answer is held, and only its line is tried again")
        self.assertEqual(line("task-1").read_text(), um.not_here() + "\n")
        real = pr.write_flushed
        with mock.patch.object(pr, "write_flushed", lambda t, *a: real(t, *a) if t == line("task-1") else (_ for _ in ()).throw(OSError("full"))):
            self.assertTrue(tell("task-2"))                     # counted, but that could not be noted
        self.assertTrue(tell("task-3"))
        self.assertEqual((line("task-1").read_text(), line("task-3").exists()), (um.not_here(2) + "\n", False), "one too few, nobody is left out")

    def test_an_answer_that_is_counted_is_not_counted_twice_after_a_crash(self):
        for tid in ("task-1", "task-2"):
            self.ask(tid)
        new = lambda tid: self.results / f"note-{tid}.txt"
        tell = lambda tid: um.tell_asker(self.results, self.tasks, self.name, tid, "here", new(tid))
        self.assertEqual([tell("task-1"), tell("task-2"), tell("task-2"), tell("task-1")], [True] * 4)
        self.assertEqual((new("task-1").read_text(), new("task-2").exists()), (um.not_here(2) + "\n", False))
        new("task-1").unlink()                                  # it went out
        self.assertTrue(tell("task-2") and not new("task-2").exists(), "counted in the one that is out")
        self.ask("task-3")
        self.assertTrue(tell("task-3") and new("task-3").exists(), "the next one has a line of its own")
        record, = (self.results / um._ASKERS).iterdir()
        os.utime(record, (0, 0))
        self.ask("task-4", "U2")
        self.assertTrue(tell("task-4") and not record.exists(), "old records go")

    def test_an_agent_is_not_asked_to_ask_again_for_an_answer_that_may_have_arrived_either(self):
        for kind, words in (("sender_kind: agent", "I couldn't confirm that my last message arrived."), ("priority: normal", UNSURE)):
            self.setUp()
            there = self.somebody_else_asks("task-1", "The answer")
            self.headers("task-1", kind)
            self.broken = lambda kind, what: TIMEOUT if what == "The answer" else None
            self.run_for(900)
            self.assertEqual([m[2] for m in self.chat if m[:2] == there], [words])

    def test_a_line_that_is_out_and_could_not_be_put_away_counts_nobody_any_more(self):
        there = self.ask("task-1")
        self.broken = lambda kind, what: self.refusal() if what.startswith("The answer") else None
        real = self.module.archive_file

        def stays(path, *a, **k):               # the line's own file cannot be moved
            return None if Path(path).name.startswith("note-") else real(path, *a, **k)
        with mock.patch.object(self.module, "archive_file", stays):
            self.run_for(um.REFUSED_FOR_S + 300)
            first, = self.results.glob("note-*.txt")
            self.assertEqual([m[2] for m in self.chat if m[:2] == there], [um.not_here()])
            self.ask("task-2")
            self.run_for(um.REFUSED_FOR_S + 300)
        self.assertEqual([m[2] for m in self.chat if m[:2] == there], [um.not_here(), "I couldn't send my answer here."])
        self.assertEqual(first.read_text().strip(), um.not_here())

    def test_an_agent_whose_answer_did_not_go_out_is_not_asked_to_ask_again(self):
        there = self.somebody_else_asks("task-1", "The answer")
        task = self.tasks / "task-1.txt"
        before = task.read_text() if task.exists() else "id: task-1\ntask: hi\n"
        task.write_text(before.replace("task: hi", "sender_kind: agent\ntask: hi"))
        self.broken = lambda kind, what: self.refusal() if what == "The answer" else None
        self.run_for(um.REFUSED_FOR_S * 2 + 3600)
        self.assertEqual([m for m in self.chat if m[:2] == there], [(*there, "I couldn't send my answer here.")])

    def cut_off(self, text, own):
        """A send, then the bridge ends before it put the message away, then a restart."""
        self.setUp()
        (self.ws / "plan.pdf").write_text("x")
        words = text.replace("PLAN", str(self.ws / "plan.pdf"))
        if own:
            (self.results / f"proactive-brief.to-{self.name}.txt").write_text(words)
        else:
            self.answer("task-1", words)
        self.dies_after = "The answer"
        with contextlib.suppress(Stop):
            self.run_for(60)
        self.assertEqual((self.said(), len(self.marks())), (["The answer"], 1))
        self.bridge_died()

    def test_a_send_that_was_cut_off_is_not_repeated_after_a_restart(self):
        for own in (False, True):
            for text in ("The answer", "The answer\n[file: PLAN]"):
                with self.subTest(own_message=own, text=text):
                    self.cut_off(text, own)
                    for _ in range(3):
                        self.restart()
                        self.run_for(120)
                    self.assertEqual(self.said(), ["The answer", UNSURE])
                    self.assertEqual((len(self.kept()), self.left(), self.marks()), (1, [], []))

    def test_nor_when_it_cannot_be_put_away(self):
        for own in (False, True):
            with self.subTest(own_message=own):
                self.cut_off("The answer", own)
                again = self.nothing_can_be_moved()
                for _ in range(3):
                    self.bridge_died()
                    self.restart()
                    self.run_for(120)
                mine = [m for m in self.marks() if "not-sent" not in m.name and not m.name.startswith("note-")]
                self.assertEqual((self.said().count("The answer"), self.said().count(UNSURE) <= 1, len(mine)), (1, True, 1), "the mark still holds it")
                again()
                for _ in range(2):
                    self.bridge_died()
                    self.restart()
                    self.run_for(120)
                self.assertEqual((self.said(), len(self.kept()), self.marks()), (["The answer", UNSURE], 1, []), self.kept())

    def test_one_that_was_surely_refused_before_the_end_is_sent_once(self):
        for own in (False, True):
            for error in (self.refusal(), OFFLINE):
                with self.subTest(own_message=own, error=repr(error)):
                    self.setUp()
                    if own:
                        (self.results / f"proactive-brief.to-{self.name}.txt").write_text("The answer")
                    else:
                        self.answer("task-1", "The answer")
                    self.broken = lambda kind, what, error=error: error
                    self.run_for(30)
                    self.assertEqual((self.said(), self.marks()), ([], []))
                    self.broken = lambda kind, what: None
                    self.now += 600
                    self.bridge_died()
                    self.restart()
                    self.run_for(120)
                    self.assertEqual((self.said(), self.kept(), self.left()), (["The answer"], [], []))

    def test_nothing_is_sent_while_its_send_cannot_be_noted(self):
        for own in (False, True):
            with self.subTest(own_message=own):
                self.setUp()
                (self.results / pr._MARKS).write_text("in the way")
                message = self.results / (f"proactive-brief.to-{self.name}.txt" if own else "task-1.txt")
                message.write_text("The answer") if own else self.answer("task-1", "The answer")
                os.utime(message, (self.now, self.now))
                self.run_for(60)
                self.assertEqual((self.said(), len(self.left())), ([], 1), "it waits")
                (self.results / pr._MARKS).unlink()
                self.now += 600
                self.restart()
                self.run_for(120)
                self.assertEqual(self.said(), ["The answer"])

    def test_a_computer_that_slept_loses_nothing(self):
        """Failed tries, three days asleep, and the network or the server is back so many seconds after waking."""
        for error in (OFFLINE, self.refusal()):
            for tries, back_after in ((1, 0), (1, 60), (6, 0), (6, 20)):
                told = {}

                def broken(kind, what, error=error, tries=tries, back_after=back_after, told=told):
                    if what != "The answer" or self.now >= told.get("back", float("inf")):
                        return None
                    told["n"] = told.get("n", 0) + 1
                    if told["n"] == tries:
                        self.now, self.end = self.now + 3 * 86400, self.end + 3 * 86400
                        told["back"] = self.now + back_after
                    return error

                def check(own, told=told, case=(repr(error), tries, back_after)):
                    self.assertEqual((self.said(), self.kept(), self.left()), (["The answer"], [], []), case)
                    told.clear()
                self.both("The answer", broken, check, 1800)

    def test_twenty_failed_tries_before_the_sleep(self):
        told = []

        def broken(kind, what):
            if what != "The answer" or (told and self.now >= told[-1]):
                return None
            if self.tried == 20:
                self.now, self.end = self.now + 3 * 86400, self.end + 3 * 86400
                told.append(self.now + 20)
            return OFFLINE

        def check(own):
            self.assertEqual((self.said(), self.kept(), self.tried >= 21), (["The answer"], [], True))
            told.clear()
        self.both("The answer", broken, check, 3 * 3600)

    def test_restarts_do_not_stretch_the_time(self):
        """Refused on every try, and the bridge restarts every two minutes: ten minutes of trying, told once."""
        for own in (False, True):
            with self.subTest(own_message=own):
                self.setUp()
                name = f"proactive-brief.to-{self.name}.txt" if own else "task-1.txt"
                if own:
                    (self.results / name).write_text("The answer")
                else:
                    self.answer("task-1", "The answer")
                at = []
                self.broken = lambda kind, what, at=at: at.append(self.now) or self.refusal() if what == "The answer" else None
                for _ in range(12):
                    self.run_for(120)
                    self.bridge_died()
                    self.restart()
                self.assertTrue(um.REFUSED_FOR_S <= at[-1] - at[0] <= um.REFUSED_FOR_S + um.RETRY_PAUSE_MAX_S + 60, at[-1] - at[0])
                self.assertEqual((self.said(), len(self.kept()), self.left()), ([um.given_up(self.name)], 1, []))
                self.assertEqual([p.name for p in (self.results / pr._MARKS).iterdir()], [".lock"], "and nothing is left of it")

    def test_what_another_running_bridge_sends_is_left_alone(self):
        for own in (False, True):
            with self.subTest(own_message=own):
                self.setUp()
                message = self.results / (f"proactive-brief.to-{self.name}.txt" if own else "task-1.txt")
                message.write_text("The answer") if own else self.answer("task-1", "The answer")
                self.another_bridge_sends(message)
                self.run_for(120)
                self.assertEqual((self.said(), self.kept(), len(self.marks())), ([], [], 1))
                self.assertTrue(message.exists() or message.with_suffix(".sending").exists(), "still where it was")
                self.bridge_died()                  # that one ended in the middle
                self.restart()
                for _ in range(2):
                    self.run_for(600)
                self.assertEqual((self.said(), len(self.kept()), self.marks()), ([UNSURE], 1, []))

    def test_a_dedup_report_follows_the_same_rule(self):
        for error, copies, line in ((TIMEOUT, 0, True), (self.refusal(), 0, False), (None, 1, False)):
            with self.subTest(error=repr(error)):
                self.setUp()
                self.answer("task-1", "[deduped: task-2]")
                module = sb if self.name == "slack" else tb
                self.broken = lambda kind, what, error=error: error if what == "Nobody answered" else None
                with mock.patch.object(module, "plan_dedup_recovery", lambda *a, **k: ("report", "Nobody answered")):
                    self.run_for(300)
                    self.assertEqual((self.said().count("Nobody answered"), UNSURE in self.said()), (copies, line))
                    self.assertEqual(self.left(), ["task-1.txt"] if error is not None and not line else [])
                    if error is not None and not line:
                        self.assertLess(self.tried, 20, "not once a second")
                        self.run_for(1200)
                        self.assertEqual((self.left(), self.said()), ([], [um.given_up(self.name)]))

    def test_when_nothing_can_be_noted_its_age_ends_it(self):
        for own in (False, True):
            with self.subTest(own_message=own):
                self.setUp()
                (self.results / pr._MARKS).write_text("in the way")
                message = self.results / (f"proactive-brief.to-{self.name}.txt" if own else "task-1.txt")
                message.write_text("The answer") if own else self.answer("task-1", "The answer")
                os.utime(message, (self.now, self.now))
                for _ in range(26):
                    self.run_for(3600)
                    self.restart()
                self.assertEqual((self.said(), len([k for k in self.kept() if "The answer" in k])), ([um.given_up(self.name)], 1), "not sent, kept, and the line goes out without a mark")

    def test_a_message_that_ended_is_told_even_if_the_line_could_not_be_written_at_first(self):
        """Never sent again meanwhile, whether the bridge goes on or starts anew; then one line, and it is put away."""
        for own in (False, True):
            for restarted in (False, True):
                for nor_a_mark in (False, True):
                    for error, line in ((TIMEOUT, UNSURE), (self.refusal(), um.given_up(self.name))):
                        with self.subTest(own_message=own, restarted=restarted, nor_a_mark=nor_a_mark, error=repr(error)):
                            self.setUp()
                            tries = []
                            self.broken = lambda kind, what, error=error, tries=tries: tries.append(1) or error if what == "The answer" else None
                            self.answer("task-1", "The answer") if not own else (self.results / f"proactive-brief.to-{self.name}.txt").write_text("The answer")
                            with self.no_line_can_be_written(nor_a_mark):
                                self.run_for(1500)
                                offered = len(tries)
                                self.assertEqual((self.said(), len(self.marks())), ([], 1), "ended, not told, and held by its mark")
                                self.assertTrue([f for f in os.listdir(self.results) if f in ("task-1.txt", f"proactive-brief.to-{self.name}.sending")])
                                if restarted:
                                    self.bridge_died()
                                    self.restart()
                                    self.run_for(300)
                            self.run_for(900)
                            if restarted and nor_a_mark:
                                line = UNSURE           # how it ended is not on disk then; that it may have arrived is safe to say
                            self.assertEqual((self.said(), len(tries), self.marks()), ([line], offered, []))
                            self.assertEqual(len([k for k in self.kept() if "The answer" in k]), 1)
                            self.bridge_died()
                            self.restart()
                            self.run_for(900)
                            self.assertEqual((self.said(), len(tries)), ([line], offered), "nor later")

    def test_told_means_flushed(self):
        """Whichever step fails, the line does not count and the message is held; then exactly one line."""
        for own in (False, True):
            for step in ("content", "name", "folder"):
                with self.subTest(own_message=own, step=step):
                    self.setUp()
                    tries = []
                    self.broken = lambda kind, what, tries=tries: tries.append(1) or TIMEOUT if what == "The answer" else None
                    self.answer("task-1", "The answer") if not own else (self.results / f"proactive-brief.to-{self.name}.txt").write_text("The answer")
                    with self.no_folder_is_flushed_after_the_send(tries) if step == "folder" else self.lines_fail_at(step):
                        self.run_for(200)
                        if step == "folder":        # it is there, so it goes out; it counts once it is taken
                            self.assertEqual(self.said(), [UNSURE])
                        else:
                            self.assertEqual((self.said(), len(self.marks()), [f for f in self.left() if "not" in f]), ([], 1, []))
                            self.assertIsNone(pr.read_note(self.marks()[0]).get("told"))
                    self.run_for(900)
                    self.assertEqual((self.said(), len(tries), self.marks()), ([UNSURE], 1, []))

    def test_a_send_whose_mark_is_not_flushed_is_not_made(self):
        """The mark's own folder, or the one above, where the marks' folder and the claim's name are new."""
        for own in (False, True):
            for below in (True, False):
                with self.subTest(own_message=own, marks_folder=below):
                    self.setUp()
                    real = pr.flush_folder

                    def flush(folder, real=real, below=below):
                        if (Path(folder).name == pr._MARKS) is below:
                            raise OSError(errno.EIO, "folder not flushed")
                        real(folder)
                    self.answer("task-1", "The answer") if not own else (self.results / f"proactive-brief.to-{self.name}.txt").write_text("The answer")
                    with mock.patch.object(pr, "flush_folder", flush):
                        self.run_for(300)
                        self.assertEqual((self.tried, self.marks(), self.kept()), (0, [], []), "no request, and no mark that could be taken for one")
                    self.run_for(600)
                    self.assertEqual((self.said(), self.tried, self.left(), self.marks()), (["The answer"], 1, [], []))

    def test_a_power_cut_never_finds_a_sent_message_without_its_mark(self):
        """What the disk surely holds is what was there at the last flush of its folder. Whenever a mark goes after a
        send, the message must be gone from there already, and what it left behind must be there."""
        for own in (False, True):
            for error in (None, TIMEOUT, self.refusal()):
                with self.subTest(own_message=own, error=repr(error)):
                    self.setUp()
                    held, gone, real_flush, real_clear = {}, [], pr.flush_folder, pr._remove_mark

                    def flush(folder, held=held):
                        real_flush(folder)
                        held[Path(folder).name] = set(os.listdir(folder))

                    def clear(mark, known, held=held, gone=gone):
                        name = mark.stem
                        there = [f for f in os.listdir(self.results) if f.startswith(name)]
                        if not there and "not" not in name and mark.exists() and self.tried:
                            self.assertEqual([f for f in held.get(self.results.name, ["never"]) if f.startswith(name)], [], "a power cut would bring it back")
                            kept = [f for f in held.get("undelivered", ()) if f.startswith(name)]
                            self.assertEqual(len(kept), 0 if error is None else 1, "nor would it take the text")
                            gone.append(name)
                        return real_clear(mark, known)
                    self.broken = lambda kind, what, error=error: error if what == "The answer" else None
                    self.answer("task-1", "The answer") if not own else (self.results / f"proactive-brief.to-{self.name}.txt").write_text("The answer")
                    with mock.patch.object(pr, "flush_folder", flush), mock.patch.object(pr, "_remove_mark", clear):
                        self.run_for(1500)
                    self.assertIn("task-1" if not own else f"proactive-brief.to-{self.name}", gone)
                    self.assertEqual((self.marks(), self.said()), ([], ["The answer"] if error is None else [UNSURE if error is TIMEOUT else um.given_up(self.name)]))

    def test_where_folders_cannot_be_flushed_messages_go_out_as_usual(self):
        """The system says that there is no such thing: twice after a power cut does less harm than silence."""
        for own in (False, True):
            for code in sorted({errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}):
                with self.subTest(own_message=own, code=errno.errorcode[code]), folders_answer(code):
                    self.setUp()
                    self.answer("task-1", "The answer") if not own else (self.results / f"proactive-brief.to-{self.name}.txt").write_text("The answer")
                    self.run_for(60)
                    self.assertEqual((self.said(), self.tried, self.left(), self.marks(), pr._UNSETTLED), (["The answer"], 1, [], [], {}))
                    self.assertEqual(pr.try_a_mark(self.results), ("", False, True, True))

    def test_a_folder_that_fails_to_be_flushed_holds_the_message(self):
        for own in (False, True):
            for code in (errno.EIO, errno.ENOSPC, errno.EROFS):
                with self.subTest(own_message=own, code=errno.errorcode[code]):
                    self.setUp()
                    self.answer("task-1", "The answer") if not own else (self.results / f"proactive-brief.to-{self.name}.txt").write_text("The answer")
                    with folders_answer(code):
                        self.run_for(300)
                        self.assertEqual((self.said(), self.tried), ([], 0))
                    self.run_for(600)
                    self.assertEqual((self.said(), self.tried), (["The answer"], 1))

    def test_answers_go_out_on_a_disk_without_links(self):
        """The bridges' own messages wait there, as on main: a claim needs a link."""
        with mock.patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "no links")):
            for error, said in ((None, ["The answer"]), (TIMEOUT, [UNSURE])):
                with self.subTest(error=repr(error)):
                    self.setUp()
                    self.answer("task-1", "The answer")
                    self.broken = lambda kind, what, error=error: error if what == "The answer" else None
                    for _ in range(3):
                        self.run_for(300)
                        self.bridge_died()
                        self.restart()
                    self.assertEqual((self.said(), self.tried), (said, len(said) + (error is not None)), "once, also after a restart")

    def test_the_mark_of_another_send_survives_a_try_that_fails_before_it_could_see_it(self):
        """An old mark, or one of a bridge that is sending; a step fails before the name is taken. Nothing is sent then or
        later, the mark is untouched, and once its sender is gone the line is the one for a send that was cut off."""
        real_sync, real_lstat = os.fsync, os.lstat

        def no_sync(fd):
            # Slack's outbox flushes files of its own, with rules of its own.
            if os.fstat(fd).st_ino in [p.stat().st_ino for p in self.results.glob(".outbox*/**/*")]:
                return real_sync(fd)
            raise OSError(errno.EIO, "not flushed")

        def no_look(path, *a, **k):
            if str(path).endswith(".json"):
                raise OSError(errno.EIO, "not looked at")
            return real_lstat(path, *a, **k)
        for own in (False, True):
            for live in (False, True):
                for fails in ({"fsync": no_sync}, {"lstat": no_look, "fsync": no_sync}):
                    with self.subTest(own_message=own, sender_runs=live, fails=sorted(fails)):
                        self.setUp()
                        message = self.results / (f"proactive-brief.to-{self.name}.txt" if own else "task-1.txt")
                        self.answer("task-1", "The answer") if not own else message.write_text("The answer")
                        self.another_bridge_sends(message)
                        mark = pr.note_beside(message, ".json")
                        mark.write_text(json.dumps({**json.loads(mark.read_text()), "id": "another's", "of": pr._identity(message)}))
                        if not live:
                            self.bridge_died()
                        before = mark.read_bytes()
                        with mock.patch.multiple(os, **fails):
                            self.run_for(300)
                            self.assertEqual((self.tried, mark.read_bytes()), (0, before))
                        self.assertIs(os.fsync, real_sync)
                        if live:
                            self.run_for(300)
                            self.assertEqual((self.said(), mark.read_bytes()), ([], before), "still that one's")
                            self.bridge_died()
                        self.restart()
                        for _ in range(2):
                            self.run_for(600)
                        self.assertEqual((self.said(), len(self.kept()), self.marks()), ([UNSURE], 1, []))

    def test_where_flushing_a_folder_always_fails_the_person_hears_of_it_after_a_day(self):
        for own in (False, True):
            with self.subTest(own_message=own), folders_answer(errno.EIO):
                self.setUp()
                self.answer("task-1", "The answer") if not own else (self.results / f"proactive-brief.to-{self.name}.txt").write_text("The answer")
                self.run_for(um.RETRY_FOR_S - 600)
                self.assertEqual((self.tried, self.kept()), (0, []), "it waits")
                self.run_for(3600)
                self.assertEqual((self.said(), self.tried, [k for k in self.kept() if "The answer" in k]), ([um.given_up(self.name)], 1, ["The answer"]))
                self.assertIn("answer", pr.try_a_mark(self.results)[0])

    def test_the_line_about_a_dedup_report_is_owed_too(self):
        self.answer("task-1", "[deduped: task-2]")
        self.broken = lambda kind, what: TIMEOUT if what == "Nobody answered" else None
        with mock.patch.object(sb if self.name == "slack" else tb, "plan_dedup_recovery", lambda *a, **k: ("report", "Nobody answered")):
            with self.lines_fail_at("name"):
                self.run_for(200)
                self.assertEqual((self.said(), self.left(), self.tried), ([], ["task-1.txt"], 1))
            self.run_for(900)
        self.assertEqual((self.said(), self.left(), self.tried), ([UNSURE], [], 2))

    def test_a_refusal_and_then_an_unclear_part_leave_one_copy(self):
        """The first part is refused, the next one is taken and the answer to it is lost: nothing more is sent."""
        long = "a" * 3990 + "\n" + "b" * 3990 + "\n" + "c" * 3990
        taken = []

        def broken(kind, what):
            if what[:1] == "a" and len(what) > 200:
                return self.refusal()
            if what[:1] == "b" and len(what) > 200:
                taken.append(what)
                return TIMEOUT
            return None

        def check(own):
            self.assertEqual(([w for w in self.said() if len(w) > 200], len(taken) <= 1), ([], True))
            self.assertEqual((self.said() == [UNSURE], len(self.kept())), (bool(taken), 1) if taken else (False, len(self.kept())))
            taken.clear()
        self.both(long, broken, check, 1800)
        self.both("The answer\n[file: PLAN]", lambda kind, what: self.refusal() if kind == "text" and what == "The answer" else TIMEOUT
                  if kind == "file" else None, lambda own: self.assertEqual((self.said(), len(self.kept())), ([UNSURE], 1)), 1800)
        self.both("The answer\n[file: PLAN]", lambda kind, what: TIMEOUT if what == "The answer" else None,
                  lambda own: self.assertEqual(self.said(), [UNSURE], "and no file after it"), 1800)

    def test_awake_the_limits_are_the_real_ones(self):
        """Refused on every try, or no connection: given up after ten minutes, or a day, give or take a pause."""
        for error, limit in ((self.refusal(), um.REFUSED_FOR_S), (OFFLINE, um.RETRY_FOR_S)):
            at = []

            def broken(kind, what, error=error, at=at):
                if what != "The answer":
                    return None
                at.append(self.now)
                return error

            def check(own, at=at, limit=limit):
                self.assertEqual((len(self.kept()), self.left()), (1, []))
                self.assertTrue(limit <= at[-1] - at[0] <= limit + um.RETRY_PAUSE_MAX_S + 60, at[-1] - at[0])
                at.clear()
            self.both("The answer", broken, check, limit + 1800)

    def test_a_failed_message_is_not_tried_again_before_its_pause_is_over(self):
        for error in (OFFLINE, self.refusal()):
            at = []

            def broken(kind, what, error=error, at=at):
                if what != "The answer":
                    return None
                at.append(self.now)
                return error

            def check(own, at=at):
                self.assert_pauses(at)
                at.clear()
            self.both("The answer", broken, check, 200)

    def setUp(self):
        super().setUp()
        self.start = self.now


class SlackChat(Chat, Slack, Base):
    name = "slack"

    def test_a_line_whose_route_cannot_be_kept_is_not_written_and_not_forgotten(self):
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                self.setUp()
                self.answer("task-1", "The answer")
                self.broken = lambda kind, what: TIMEOUT if what == "The answer" else None
                self.route_is_kept = False
                self.run_for(120)
                self.assertEqual((self.said(), len(self.marks()), list(self.results.glob("note-*"))), ([], 1, []))
                if restarted:
                    self.bridge_died()
                    self.restart()
                    self.run_for(120)
                    self.assertEqual(self.said(), [])
                self.route_is_kept = True
                self.run_for(600)
                self.assertEqual((self.said(), self.tried, self.marks()), ([UNSURE], 2, []))

    def test_an_own_message_whose_dm_cannot_be_opened_is_given_up_on_too(self):
        for error, waits in ((self.refusal(), um.REFUSED_FOR_S), (OFFLINE, um.RETRY_FOR_S)):
            with self.subTest(error=repr(error)):
                self.setUp()
                brief = self.results / "proactive-brief.to-slack.txt"
                brief.write_text("The answer")
                sb.app.client.conversations_open = mock.Mock(side_effect=error)
                self.run_for(waits - 60)
                self.assertTrue(brief.exists(), "still tried")
                self.run_for(300)
                self.assertEqual((self.said(), self.kept(), self.left()), ([], ["The answer"], ["proactive-not-sent-brief.to-slack.txt"]))


    def test_an_own_message_that_broke_off_in_the_bridge_itself_is_put_away(self):
        (self.results / "proactive-brief.to-slack.txt").write_text("The answer")
        with mock.patch.object(sb, "_send_reply", side_effect=RuntimeError("bug")) as sending:
            self.run_for(60)
        self.assertEqual((sending.call_count, len(self.kept()), self.marks()), (2, 2, []), "the message, then its line")


class TelegramChat(Chat, Telegram, Base):
    name = "telegram"

    def test_an_answer_and_its_files_go_out_in_one_place(self):
        (self.ws / "plan.pdf").write_text("x")
        self.answer("task-1", f"[channel: C0123456]\nHere it is\n[file: {self.ws}/plan.pdf]")
        self.run_for(30)
        self.assertEqual((self.said(), self.left()), (["Here it is", "plan.pdf"], []))


class Discord(Base):
    """The forwarding of a phone or voice answer; its loop runs every 30 seconds for up to a day."""

    def setUp(self):
        super().setUp()
        (self.ws / "plan.pdf").write_text("x")
        (self.tasks / "task-1.txt").write_text("id: task-1\nsource: voice\naccess_tier: owner\ntask: hi\n")
        self.result = self.results / "task-1.txt"
        self.passes = 0
        db.pending_replies.clear()      # an answer the test before left waiting is not this one's

        async def put(*args, file=None):
            self.send(77, None, "file" if file else "text", os.path.basename(file[1]) if file else args[0])
        channel = types.SimpleNamespace(send=put, name="desk", id=77)

        async def sleep(seconds):
            self.passes += 1
            self.now += seconds * self.pace
            if self.passes >= 20:
                raise Stop
        for p in (mock.patch.object(db, "client", types.SimpleNamespace(get_channel=lambda _id: channel)),
                  mock.patch.object(db.asyncio, "sleep", sleep), mock.patch.object(db, "ARCHIVE_RESULTS_DIR", self.results / "archive"),
                  mock.patch.object(db, "ARCHIVE_TASKS_DIR", self.tasks / "archive"),
                  mock.patch.object(db, "_classify_attachment", lambda p: (db._ATTACH_SEND, p)),
                  mock.patch.object(db, "_redirect_destination_tier", lambda *a: "owner"),
                  mock.patch.object(db, "guard_proactive_for_destination", lambda *a, **k: (a[0], None)),
                  mock.patch.object(db, "notify_agent_api_task_done", lambda *a: None)):
            p.start()
            self.addCleanup(p.stop)

    def forward(self, text, again=False):
        if not again:
            self.result.write_text(text)
            os.utime(self.result, (self.now - 100,) * 2)
        with self.assertRaises(Stop):
            asyncio.run(db.poll_dm_fallback())

    def note(self):
        found = [p.read_text() for p in self.results.glob("proactive-not-sent-*.to-discord.txt")]
        return found[0].strip() if len(found) == 1 else found

    def test_a_forwarded_answer_whose_file_fails_is_not_posted_again(self):
        self.broken = lambda kind, what: RuntimeError("413 Payload Too Large") if kind == "file" else None
        self.forward(f"[channel: 123456789012345678]\nHere it is\n[file: {self.ws}/plan.pdf]")
        self.assertEqual((self.said(), self.left()), (["Here it is"], ["proactive-not-sent-task-1.to-discord.txt"]))
        self.assertEqual(self.note(), f"[channel: 123456789012345678]\n{PARTLY}")
        self.assertEqual((len(self.kept()), (self.tasks / "task-1.txt").exists()), (1, False))

    def test_one_that_did_not_start_is_tried_again_unless_it_may_have_arrived(self):
        self.broken = lambda kind, what: http(403) if self.passes < 3 else None
        self.forward("[channel: 123456789012345678]\nHere it is")
        self.assertEqual((self.said(), self.kept(), self.left()), (["Here it is"], [], []))
        self.setUp()
        self.broken = lambda kind, what: asyncio.TimeoutError()
        self.forward("[channel: 123456789012345678]\nHere it is")
        self.assertEqual((self.tried, self.note()), (1, f"[channel: 123456789012345678]\n{UNSURE}"))

    def test_the_direct_message_script_says_when_not_to_repeat(self):
        for code, words in ((3, PARTLY), (4, UNSURE)):
            self.setUp()
            runs = []
            with mock.patch.object(db.subprocess, "run", lambda *a, **k: runs.append(1) or subprocess.CompletedProcess(a, code, "", "broke")):
                self.forward("The answer")
            self.assertEqual((len(runs), self.note(), len(self.kept())), (1, words, 1))
        self.setUp()
        runs = []
        with mock.patch.object(db.subprocess, "run", lambda *a, **k: runs.append(1) or subprocess.CompletedProcess(a, 6, "", "no")):
            self.forward("The answer")
        self.assertEqual((len(runs) > 9, self.note(), self.left()), (True, [], ["task-1.txt"]), "nothing went out: tried again")

    def test_a_script_that_had_to_be_stopped_is_not_run_again(self):
        given = []

        def stopped(argv, timeout=None, **_):
            given.append(timeout)
            raise subprocess.TimeoutExpired(argv, timeout)
        with mock.patch.object(db.subprocess, "run", stopped):
            self.forward(f"The answer\n[file: {self.ws}/plan.pdf]")
        self.assertEqual((len(given), self.note(), len(self.kept())), (1, UNSURE, 1))
        self.assertGreater(given[0], 30, "one request in it may take 30 seconds")


    def own(self, outcome="CONFIRMED", passes=1, broken=None):
        """The loop for the bridge's own messages, up to `passes` times; what the service answers is `outcome`."""
        from ag2_sparrow.delivery_core.contract import DeliveryOutcome, DeliveryReceipt

        def deliver(_item, payload, _key):
            words, said = json.loads(payload)["content"], outcome
            if broken is not None and outcome != "CONFIRMED" and broken("text", words) is None:
                said = "CONFIRMED"
            if broken is None or said == "CONFIRMED":
                self.send(4242, None, "text", words)
            return DeliveryReceipt(outcome=getattr(DeliveryOutcome, said), detail="x", provider_ref="1")

        async def user(_id):
            if broken is not None and outcome == "CONFIRMED" and any(self.results.glob("proactive-brief*")):
                raise broken("text", "The answer")          # offline, the owner cannot even be looked up
            return types.SimpleNamespace(bot=False, name="owner", create_dm=dm)

        async def dm():
            async def put(*args, file=None):
                self.send(4242, None, "file" if file else "text", os.path.basename(file[1]) if file else args[0])
            return types.SimpleNamespace(id=4242, send=put)
        db._PROACTIVE_FENCE = None
        self.passes = 20 - passes
        with mock.patch.object(db, "_PROACTIVE_PROVIDER", types.SimpleNamespace(deliver=deliver)), \
                mock.patch.object(db.client, "fetch_user", user, create=True), \
                mock.patch.object(db, "ACCESS_FILE", HOME / "channels" / "discord" / "access.json"), \
                contextlib.suppress(Stop):
            db._recover_orphan_sending_files()
            asyncio.run(db.poll_proactive())

    def test_an_own_message_whose_send_was_cut_off_is_not_repeated(self):
        for blocked in (False, True):
            with self.subTest(cannot_be_put_away=blocked):
                self.setUp()
                (self.results / "proactive-brief.to-discord.txt").write_text("The brief")
                self.dies_after = "The brief"
                self.own()
                self.assertEqual((self.said(), len(self.marks())), (["The brief"], 1))
                if blocked:
                    (self.results / "undelivered").write_text("in the way")
                    for _ in range(2):
                        self.bridge_died()
                        self.own()
                    self.assertEqual((self.said().count("The brief"), self.said().count(UNSURE), len(self.marks())), (1, 1, 1), "said once meanwhile")
                    (self.results / "undelivered").unlink()
                for _ in range(3):
                    self.bridge_died()
                    self.own(passes=2)
                self.assertEqual((self.said(), self.kept(), self.left(), self.marks()), (["The brief", UNSURE], ["The brief"], [], []))

    ROUTES = ("own", "script", "channel", "answer")

    def answers(self, passes=20):
        """The loop for the answers to what was asked in Discord, for some passes."""
        async def put(*args, file=None, reference=None):
            self.send(99, None, "file" if file else "text", os.path.basename(file[1]) if file else args[0])
        channel = types.SimpleNamespace(send=put, name="desk", id=99, recipient=None)

        async def fetch(_id):
            return channel
        task = self.tasks / "task-1.txt"
        if task.exists():
            task.write_text("id: task-1\nsource: discord\nchannel_id: 123456789012345678\naccess_tier: owner\ntask: hi\n")
        db.pending_replies.clear()
        self.passes = 20 - passes
        with mock.patch.object(db.client, "fetch_channel", fetch, create=True), mock.patch.object(db.client, "is_ready", lambda: False, create=True), \
                mock.patch.object(db, "save_pending_replies", lambda: None), mock.patch.object(db, "DELIVERED_DIR", self.state / "delivered"), \
                mock.patch.object(db, "_recovered_replies", {}), mock.patch.object(db, "resolve_route_tier", lambda *a: "owner"), \
                mock.patch.object(db, "guard_result_for_tier", lambda text, *a, **k: (text, None)), contextlib.suppress(Stop):
            asyncio.run(db.poll_results())

    def way(self, way, words="The answer"):
        """Put a message on this way; the file it is in."""
        message = self.results / ("proactive-brief.to-discord.txt" if way == "own" else "task-1.txt")
        message.write_text(f"[channel: 123456789012345678]\n{words}" if way == "channel" else words)
        os.utime(message, (self.now - 100,) * 2)
        return message

    def life(self, way, passes=20, script=None):
        """One start of the bridge, and its loop for this way."""
        db._TRIES.__init__()
        db._recover_orphan_sending_files()
        if way == "own":
            self.own(passes=passes)
        elif way == "answer":
            self.answers(passes)
        else:
            self.passes = 20 - passes
            with mock.patch.object(db.subprocess, "run", script or self.script), contextlib.suppress(Stop):
                asyncio.run(db.poll_dm_fallback())

    def script(self, argv, **_):
        if (self.results / pr._MARKS).is_file():
            return subprocess.CompletedProcess(argv, 6, "", "its send could not be noted")
        self.send(4242, None, "text", to_send(argv).read_text())
        return subprocess.CompletedProcess(argv, 0, "", "")

    def test_an_error_nobody_knows_ends_it_on_every_way(self):
        for way in self.ROUTES:
            with self.subTest(way=way):
                self.setUp()
                self.way(way)

                def broken(kind, what):
                    if what == "The answer":
                        self.chat.append((0, None, what))       # it was taken; only the reply was no reply
                        return ODD
                    return None
                self.broken = broken
                odd = lambda argv, **_: self.script(argv) if "The answer" not in Path(argv[3]).read_text() else (  # noqa: E731
                    self.chat.append((0, None, "The answer")) or subprocess.CompletedProcess(argv, 1, "", "Traceback"))
                if way == "own":
                    with mock.patch.object(db.discord_proactive_send, "deliver_text", side_effect=lambda *a: self._raise(ODD) if broken("text", a[2]) else self.chat.append((0, None, a[2]))):
                        self.own(passes=6)
                else:
                    self.life(way, 8, odd)
                self.assertEqual(self.said().count("The answer"), 1)
                self.assertTrue(any("couldn't confirm" in w for w in self.told()), self.told())
                self.assertEqual(len([k for k in self.kept() if "The answer" in k]), 1)

    @staticmethod
    def _raise(error):
        raise error

    def test_a_message_that_ended_is_told_even_if_the_line_could_not_be_written_at_first(self):
        for way in self.ROUTES:
            for restarted in (False, True):
                with self.subTest(way=way, restarted=restarted):
                    self.setUp()
                    self.way(way)
                    asked = []
                    self.broken = lambda kind, what, asked=asked: asked.append(1) or TIMEOUT if what == "The answer" else None

                    def script(argv, asked=asked, **_):
                        if "The answer" not in to_send(argv).read_text():
                            return subprocess.CompletedProcess(argv, 0, "", "")
                        asked.append(1)
                        return subprocess.CompletedProcess(argv, 4, "", "")

                    def life(passes, start=True, way=way, script=script):
                        if way == "own":
                            db._recover_orphan_sending_files() if start else None
                            self.own("OUTCOME_UNKNOWN", passes=passes, broken=self.broken)
                        else:
                            self.life(way, passes, script)
                    with self.no_line_can_be_written():
                        life(3)
                        self.assertEqual((len(asked), self.told(), len(self.marks())), (1, [], 1))
                        if restarted:
                            self.bridge_died()
                            self.now += 900
                            life(3)
                            self.assertEqual((len(asked), self.told()), (1, []))
                    self.now += 900         # the outbox frees a dead bridge's claim after a while
                    if restarted:
                        self.bridge_died()
                        life(3)
                    um.tell_rest()
                    lines = [w for w in self.told() if "I couldn't confirm" in w]
                    self.assertEqual((len(asked), len(lines), len(self.told())), (1, 1, 1), self.told())
                    self.assertEqual([m for m in self.marks() if "not-sent" not in m.name], [])

    def test_folders_that_cannot_be_flushed_and_those_that_fail(self):
        for way in self.ROUTES:
            for code, goes in ((errno.EINVAL, True), (errno.EIO, False)):
                with self.subTest(way=way, code=errno.errorcode[code]), folders_answer(code):
                    self.setUp()
                    self.way(way)
                    if way == "own":
                        self.own(passes=3)
                    else:
                        # The script notes its send itself.
                        self.life(way, 6, self.script if goes else lambda argv, **_: subprocess.CompletedProcess(argv, 6, "", ""))
                    self.assertEqual((self.said().count("The answer"), self.told()), (int(goes), []))

    def test_the_mark_of_another_send_survives_a_try_that_fails_before_it_could_see_it(self):
        real_lstat = os.lstat

        def no_look(path, *a, **k):
            if str(path).endswith(".json"):
                raise OSError(errno.EIO, "not looked at")
            return real_lstat(path, *a, **k)
        for way in self.ROUTES:
            with self.subTest(way=way):
                self.setUp()
                message = self.way(way)
                self.another_bridge_sends(message)
                self.bridge_died()
                mark = pr.note_beside(message, ".json")
                before = mark.read_bytes()
                with mock.patch.object(os, "lstat", no_look):
                    if way == "own":
                        self.own(passes=4)
                    else:
                        self.life(way, 8, self.script)
                    self.assertEqual((self.said(), mark.read_bytes()), ([], before))
                self.bridge_died()
                self.now += 900
                if way == "own":
                    self.own(passes=2)
                else:
                    self.life(way, 4)
                self.assertEqual((self.said().count("The answer"), len([k for k in self.kept() if "The answer" in k])), (0, 1))
                self.assertTrue(any("couldn't confirm" in w for w in self.told()), self.told())

    def test_answers_go_out_on_a_disk_without_links(self):
        for way in ("script", "channel", "answer"):
            with self.subTest(way=way), mock.patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "no links")):
                self.setUp()
                self.way(way)
                self.life(way, 8)
                self.bridge_died()
                self.now += 900
                self.life(way, 8)
                self.assertEqual((self.said().count("The answer"), self.told()), (1, []))

    def test_two_lines_about_one_answer_are_each_written_once(self):
        """Asked in a channel: a line there, and one for the owner. The second cannot be written at first."""
        self.way("answer")
        send = db._answer_send("task-1", types.SimpleNamespace(id=99), self.results / "task-1.txt", tier="team")
        send.error = TIMEOUT
        real, wrote = um._write_once, []

        def write(target, words):
            wrote.append(target.name)
            return real(target, words) if "-owner" not in target.name or wrote.count(target.name) > 2 else False
        audit = mock.patch.object(db.result_audit, "record")
        with mock.patch.object(um, "_write_once", write), audit as rows:
            self.assertTrue(send.start())
            self.assertFalse(send.failed(um.Fate.UNCONFIRMED))
            for _ in range(3):
                self.now += 70
                um.tell_rest()
        self.assertEqual(([wrote.count(n) for n in dict.fromkeys(wrote)], rows.call_count, self.marks(), um._UNTOLD), ([1, 3], 1, [], {}))

    def test_an_empty_answer_and_old_ones_stay_until_their_line_is_written(self):
        for n in (1, 2):
            (self.tasks / f"task-{n}.txt").write_text(f"id: task-{n}\nsource: voice\naccess_tier: owner\ntask: hi\n")
            (self.results / f"task-{n}.txt").write_text(f"answer {n}")
            os.utime(self.results / f"task-{n}.txt", (self.now - 90_000,) * 2)
        for step in ("content", "name", "folder"):
            with self.lines_fail_at(step):
                self.life("script", 3)
                self.assertEqual((self.said(), self.kept(), [f for f in self.left() if f.startswith("task")]), ([], [], ["task-1.txt", "task-2.txt"]), step)
        self.life("script", 3)
        self.assertEqual((self.said(), len(self.kept()), len(self.told())), ([], 2, 1))
        self.setUp()
        self.way("answer", "")
        with self.no_line_can_be_written(), mock.patch.object(db.result_router, "note_empty_result", lambda *a: "empty"):
            self.answers(3)
        self.assertEqual((self.told(), self.left()), ([], ["task-1.txt"]))
        with mock.patch.object(db.result_router, "note_empty_result", lambda *a: "empty"):
            self.answers(3)
        self.assertEqual((len(self.told()), (self.results / "task-1.txt").exists()), (1, False))

    def test_other_exit_codes_of_the_script_are_unclear(self):
        for code in (1, 2, -9, 77):
            self.setUp()
            self.way("script")
            runs = []
            self.life("script", 10, lambda argv, **_: runs.append(1) or subprocess.CompletedProcess(argv, code, "", ""))
            self.assertEqual((len(runs), self.note()), (1, UNSURE), code)

    def test_without_a_mark_nothing_is_sent_and_its_age_ends_it_on_every_way(self):
        for way in self.ROUTES:
            with self.subTest(way=way):
                self.setUp()
                (self.results / pr._MARKS).write_text("in the way")
                message = self.way(way)
                self.life(way, 15)
                self.assertEqual((self.said(), message.exists(), self.told()), ([], True, []), "it waits")
                self.now += 90_000
                self.life(way, 1 if way == "own" else 3)
                self.assertEqual((self.said(), message.exists(), len([k for k in self.kept() if "The answer" in k])), ([], False, 1))
                self.assertIn("older than a day" if way in ("script", "channel") else "couldn't deliver", self.told()[0])
                if way == "own":
                    (self.results / "undelivered").chmod(0o755)
                    self.life(way, 3)
                    self.assertIn(um.given_up("discord"), self.said(), "the line goes out without a mark")

    def test_what_another_running_bridge_sends_is_left_alone(self):
        for way in self.ROUTES:
            with self.subTest(way=way):
                self.setUp()
                message = self.way(way)
                self.another_bridge_sends(message)
                self.life(way, 8)
                self.assertEqual((self.said(), self.kept(), self.told()), ([], [], []))
                self.bridge_died()
                self.life(way, 3)
                self.assertEqual((self.said().count("The answer"), len([k for k in self.kept() if "The answer" in k])), (0, 1))
                self.assertIn("couldn't confirm", self.told()[0])

    def test_a_dedup_report_follows_the_same_rule(self):
        for error, copies in ((TIMEOUT, 0), (None, 1)):
            with self.subTest(error=repr(error)):
                self.setUp()
                self.way("answer", "[deduped: task-2]")
                self.broken = lambda kind, what, error=error: error if what == "Nobody answered" else None
                with mock.patch.object(db, "plan_dedup_recovery", lambda *a, **k: ("report", "Nobody answered")):
                    self.life("answer", 10)
                self.assertEqual((self.said().count("Nobody answered"), self.tried, (self.results / "task-1.txt").exists()), (copies, 1, False))
                self.assertEqual(any("couldn't confirm" in w for w in self.told()), error is not None)

    def test_a_forwarded_answer_that_is_stuck_does_not_hold_up_the_next(self):
        import threading
        stuck, sent = threading.Event(), []
        self.addCleanup(stuck.set)
        for n in (1, 2, 3):
            (self.tasks / f"task-{n}.txt").write_text(f"id: task-{n}\nsource: voice\naccess_tier: owner\ntask: hi\n")
            (self.results / f"task-{n}.txt").write_text(f"answer {n}")
            os.utime(self.results / f"task-{n}.txt", (self.now - 100,) * 2)

        def script(argv, **_):
            words = to_send(argv).read_text()
            if words == "answer 1":
                stuck.wait(30)
            sent.append(words)
            return subprocess.CompletedProcess(argv, 0, "", "")

        async def soon(seconds):
            self.passes += 1
            if self.passes == 4:
                self.assertEqual(sorted(sent), ["answer 2", "answer 3"], "the others are through")
                stuck.set()
            await asyncio.wait([asyncio.get_running_loop().create_future()], timeout=0.2)
            if self.passes >= 8:
                raise Stop
        self.passes = 0
        with mock.patch.object(db, "FORWARD_TURN_S", 0.3), mock.patch.object(db.asyncio, "sleep", soon), \
                mock.patch.object(db.subprocess, "run", script), mock.patch.object(db.RESULTS_DIR.__class__, "iterdir", lambda p: iter(sorted(
                    p.joinpath(n) for n in os.listdir(p)))), contextlib.suppress(Stop):
            asyncio.run(db.poll_dm_fallback())
        self.assertEqual((sorted(sent), self.left()), (["answer 1", "answer 2", "answer 3"], []))

    def test_no_more_than_so_many_are_under_way_and_one_that_breaks_harms_no_other(self):
        for n in (1, 2, 3):
            (self.tasks / f"task-{n}.txt").write_text(f"id: task-{n}\nsource: voice\naccess_tier: owner\ntask: hi\n")
            (self.results / f"task-{n}.txt").write_text("" if n == 2 else f"answer {n}")
            os.utime(self.results / f"task-{n}.txt", (self.now - 100,) * 2)
        with mock.patch.object(db, "FORWARDS_MAX", 0):
            self.life("script", 3)
        self.assertEqual(self.said(), [])
        with mock.patch.object(db, "_forward", mock.AsyncMock(side_effect=OSError("broke"))):
            self.life("script", 3)
        self.assertEqual((self.said(), db._FORWARDS), ([], {}))
        self.life("script", 3)
        self.assertEqual((sorted(self.said()), self.left()), (["answer 1", "answer 3"], []), "an empty one is dropped")

    def test_a_file_that_is_refused_after_the_text_ends_it(self):
        self.broken = lambda kind, what: http(413) if kind == "file" else None
        for way in ("own", "answer", "channel"):
            with self.subTest(way=way):
                self.setUp()
                self.broken = lambda kind, what: http(413) if kind == "file" else None
                self.way(way, f"The answer\n[file: {self.ws / 'plan.pdf'}]")
                with mock.patch.object(db, "_is_path_sendable", lambda p: True):
                    self.life(way, 8)
                self.assertEqual((self.said().count("The answer"), len([k for k in self.kept() if "The answer" in k])), (1, 1))
                self.assertIn("Part of my last message" if way != "answer" else "was too big for Discord", self.told()[0])

    def test_a_text_that_is_refused_for_its_size_is_not_called_a_file(self):
        whole = " ".join(f"word{n}" for n in range(400))
        self.broken = lambda kind, what: http(413) if kind == "text" and "word399" in what else None
        self.way("answer", f"{whole}\n[file: {self.ws / 'plan.pdf'}]")
        with mock.patch.object(db, "_is_path_sendable", lambda p: True):
            self.life("answer", 8)
        self.assertIn("word0 ", self.said()[0])
        self.assertIn("Part of my last message", self.told()[0])

    def test_an_answer_that_is_there_is_delivered_even_if_the_note_about_it_breaks(self):
        self.way("answer")
        with mock.patch.object(db, "_emit_channel", side_effect=RuntimeError("log")):
            self.life("answer", 4)
        self.assertEqual((self.said(), self.left(), self.kept()), (["The answer"], [], []))

    def test_an_answer_quotes_the_question_or_goes_without_after_a_plain_no_only(self):
        for error, copies, told in ((http(400), 2, False), (http(502), 1, True)):
            with self.subTest(error=repr(error)):
                self.setUp()
                self.way("answer")
                (self.tasks / "task-1.txt").write_text("id: task-1\nsource: discord\ntask: hi\n")
                tries = []

                def broken(kind, what, error=error, tries=tries):
                    if what == "The answer":
                        tries.append(1)
                        return error if len(tries) == 1 else None
                    return None
                self.broken = broken
                with mock.patch.object(db, "_anchor_from_task_file", lambda _id: 7), \
                        mock.patch.object(db.discord, "HTTPException", type(error), create=True), \
                        mock.patch.object(db.discord, "MessageReference", lambda **k: k, create=True):
                    self.life("answer", 5)
                self.assertEqual((len(tries), any("couldn't confirm" in w for w in self.told())), (copies, told))

    def discord_tries(self, way, fails, seconds, restart_every, nap=0):
        """A message that fails each time, for so long: when it was tried, and what became of it."""
        self.setUp()
        at, slept = [], []
        if way == "own":
            (self.results / "proactive-brief.to-discord.txt").write_text("The answer")
        else:
            self.result.write_text("[channel: 123456789012345678]\nThe answer" if way == "channel" else "The answer")
            os.utime(self.result, (self.now - 100,) * 2)

        def script(argv, **_):
            if "The answer" not in Path(argv[3]).read_text():
                return subprocess.CompletedProcess(argv, 0, "", "")
            at.append(self.now)
            return subprocess.CompletedProcess(argv, 5 if fails == "refused" else 6, "", "")

        def broken(_kind, what):
            if what != "The answer":
                return None
            at.append(self.now)
            return Refused("no") if fails == "refused" else OFFLINE

        class Refused(RuntimeError):
            status = 403
        self.broken = broken
        end = self.now + seconds
        while self.now < end:
            if nap and at and not slept:
                slept.append(self.now)
                self.now, end = self.now + nap, end + nap
            db._TRIES.__init__()
            self.bridge_died()
            step = max(3.0, restart_every / 20)
            self.pace = step / {"own": 3.0, "answer": 1.0}.get(way, 30.0)
            if way == "own":
                self.own("NOT_DELIVERED" if fails == "refused" else "CONFIRMED", passes=20, broken=broken)
            elif way == "answer":
                self.answers()
            else:
                self.passes = 0
                with mock.patch.object(db.subprocess, "run", script), contextlib.suppress(Stop):
                    asyncio.run(db.poll_dm_fallback())
        return at

    def told(self):
        """The lines, by the name of their file: the one about the message is before the owner's own (`…-why`)."""
        lines = sorted(self.results.glob("proactive-not-sent-*.to-discord.txt"), key=lambda p: p.name.split(".")[0])
        return [p.read_text().strip() for p in lines] or [
            w for w in self.said() if w != "The answer"]

    def test_restarts_and_sleep_neither_stretch_nor_cut_the_time(self):
        for way in self.ROUTES:
            for fails, limit in (("refused", um.REFUSED_FOR_S), ("offline", um.RETRY_FOR_S)):
                for nap in (0, 3 * 86400):
                    with self.subTest(way=way, fails=fails, nap=nap):
                        at = self.discord_tries(way, fails, limit + 1800, 120 if fails == "refused" else 1200, nap)
                        tried = at[-1] - at[0] - nap
                        old = way in ("script", "channel") and (nap or fails == "offline")     # a day old: not sent any more
                        self.assertTrue((tried <= limit + 300) if old else limit - 120 <= tried <= limit + 300, tried)
                        self.assertEqual((len(self.told()), self.told()[0].split("\n")[0], [k for k in self.kept() if "The answer" in k] != []),
                                         (1, "1 answer from a call is older than a day and wasn't sent; ask me for it." if old else um.given_up("discord"), True))
                        self.assertNotIn("The answer", self.said())

    def test_a_failed_message_is_not_tried_again_before_its_pause_is_over_on_any_way(self):
        for way in self.ROUTES:
            for fails in ("refused", "offline"):
                with self.subTest(way=way, fails=fails):
                    self.assert_pauses(self.discord_tries(way, fails, 200, 60))

    def test_a_channel_that_may_have_it_is_not_followed_by_the_dm(self):
        """A message of its own for a channel: refused there it goes to the DM, as before; unclear there, it does not."""
        (self.results / "proactive-brief.to-discord.txt").write_text("[channel: 123456789012345678]\nThe brief")
        self.own("OUTCOME_UNKNOWN", passes=4)
        self.assertEqual((self.said().count("The brief"), len([k for k in self.kept() if "The brief" in k])), (1, 1))
        self.assertEqual([w for w in self.told() if w != "The brief"], [UNSURE])

    def test_forwarded_answers_older_than_a_day_are_kept_and_told_in_one_line(self):
        for n, line in ((1, "1 answer from a call is older than a day and wasn't sent; ask me for it."),
                        (3, "3 answers from a call are older than a day and weren't sent; ask me for them.")):
            with self.subTest(n=n):
                self.setUp()
                for k in range(1, n + 1):
                    (self.tasks / f"task-{k}.txt").write_text(f"id: task-{k}\nsource: voice\naccess_tier: owner\ntask: hi\n")
                    (self.results / f"task-{k}.txt").write_text(f"[channel: 123456789012345678]\nanswer {k}" if k == 2 else f"answer {k}")
                for name, words in (("task-8.txt", "[no-send]"), ("task-9.txt", "")):
                    (self.tasks / name).write_text("id: x\nsource: voice\ntask: hi\n")
                    (self.results / name).write_text(words)
                for f in self.results.glob("task-*.txt"):
                    os.utime(f, (self.now - 90_000,) * 2)
                self.life("script", 4)
                self.assertEqual((self.said(), [w.strip() for w in self.told()], len(self.kept())), ([], [line], n))
                self.assertEqual([f for f in self.left() if f.startswith("task")], [])

    def test_a_forwarded_answer_cut_off_during_the_voice_check_stays_for_voice(self):
        self.way("script")

        def killed(argv, **_):      # voice is asked first, and nothing is noted before
            raise Stop
        self.life("script", 3, killed)
        self.assertEqual((self.marks(), self.left()), ([], ["task-1.txt"]))
        self.life("script", 3)
        self.assertEqual((self.said(), self.kept()), (["The answer"], []))

    def test_an_answer_another_process_sends_is_left_alone(self):
        self.way("script")
        self.life("script", 3, lambda argv, **_: self.another_bridge_sends(Path(argv[3])) or subprocess.CompletedProcess(argv, 7, "", ""))
        self.assertEqual((self.told(), self.kept(), len(self.marks())), ([], [], 1), "its mark is not this bridge's to remove")

    def test_an_own_message_with_no_answer_is_not_tried_again(self):
        (self.results / "proactive-brief.to-discord.txt").write_text("The brief")
        self.own("OUTCOME_UNKNOWN", passes=4)
        self.assertEqual(self.said().count("The brief"), 1)
        self.own(passes=2)
        self.assertEqual((self.said().count("The brief"), self.said()[-1], self.kept()), (1, UNSURE, sorted(["The brief", f"{UNSURE}\n"])), "nor the line")

    def test_nothing_is_sent_while_its_send_cannot_be_noted(self):
        (self.results / pr._MARKS).write_text("in the way")
        brief = self.results / "proactive-brief.to-discord.txt"
        brief.write_text("The brief")
        os.utime(brief, (self.now, self.now))
        self.own(passes=2)
        self.assertEqual((self.said(), self.left()), ([], ["proactive-brief.to-discord.txt"]))
        self.passes = 0
        with mock.patch.object(db.subprocess, "run") as script:
            self.forward("[channel: 123456789012345678]\nHere it is")
        self.assertEqual((self.said(), script.called, self.result.exists()), ([], False, True))

    def test_a_forwarded_answer_leaves_no_mark_when_nothing_went_out(self):
        done = lambda *a, **k: subprocess.CompletedProcess(a, 0, "voice connected, skipping DM", "")  # noqa: E731
        for script in (done, mock.Mock(side_effect=FileNotFoundError("cannot start"))):
            self.setUp()
            with mock.patch.object(db.subprocess, "run", script):
                self.forward("Here it is")
            self.assertEqual((self.marks(), self.left()), ([], ["task-1.txt"]))

    def test_a_forwarded_answer_that_was_sent_and_cannot_be_archived_is_not_sent_again(self):
        self.nothing_can_be_moved()
        self.forward("[channel: 123456789012345678]\nHere it is")
        self.assertEqual((self.said(), self.result.exists(), len(self.marks())), (["Here it is"], True, 1))

    def test_a_forwarded_answer_whose_send_was_cut_off_is_not_repeated(self):
        for text in ("[channel: 123456789012345678]\nHere it is", "Here it is"):
            for blocked in (False, True):
                with self.subTest(text=text, cannot_be_put_away=blocked):
                    self.setUp()
                    if text == "Here it is":
                        def script(argv, **_):
                            self.send(4242, None, "text", to_send(argv).read_text())
                    else:
                        script = None
                    self.dies_after = "Here it is"
                    with mock.patch.object(db.subprocess, "run", script):
                        self.forward(text)
                        self.assertEqual((self.said(), len(self.marks())), (["Here it is"], 1))
                        if blocked:
                            again = self.nothing_can_be_moved()
                        for _ in range(2):
                            self.bridge_died()
                            self.passes = 0
                            if self.result.exists():
                                self.forward("", again=True)
                    self.assertEqual(self.said(), ["Here it is"])
                    self.assertEqual((len(self.marks()), self.result.exists()), (1, True) if blocked else (0, False))
                    if blocked:
                        again()
                    if not blocked:
                        self.assertTrue(self.note().endswith(UNSURE))


class DmResult(unittest.TestCase):
    def codes(self, *outcomes, files=0):
        dm = load("dm-result")
        receipts = iter(types.SimpleNamespace(outcome=getattr(dm.DeliveryOutcome, o), detail="") for o in outcomes)
        client = types.SimpleNamespace(send_message=lambda *a: next(receipts), upload_files=lambda *a: next(receipts))
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.multiple(dm, _load_token=lambda: "t", _resolve_owner_id=lambda t: "1", _open_dm_channel=lambda *a: "2",
                                    _client=lambda t: client, _is_path_sendable=lambda p: True, voice_connected=lambda: False):
            path = Path(d) / "plan.pdf"
            path.write_text("x")
            text = "a" * 1800 + "\n" + "b" * 1800 + f"\n[file: {path}]" * files
            with mock.patch.object(sys, "argv", ["dm-result.py", text]), self.assertRaises(SystemExit) as done:
                dm.main()
        return done.exception.code

    def test_its_exit_code_tells_what_became_of_the_message(self):
        yes, no, unknown = "CONFIRMED", "NOT_DELIVERED", "OUTCOME_UNKNOWN"
        self.assertEqual(self.codes(yes, yes), 0)
        self.assertEqual((self.codes(no), db.DM_RESULT[self.codes(no)]), (5, um.Fate.REFUSED))
        self.assertEqual(self.codes(unknown), 4)
        self.assertEqual((self.codes(yes, no), self.codes(yes, unknown), self.codes(yes, yes, no, files=1)), (3, 3, 3))

    def test_a_message_that_was_never_offered_has_a_code_of_its_own(self):
        dm = load("dm-result")
        offline = types.SimpleNamespace(send_message=lambda *a: discord_client.DiscordRestClient("t", transport=refuse).send_message("2", {"content": "x"}))

        def refuse(*_a, **_k):
            raise urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "refused"))
        good = {"_load_token": lambda: "t", "_resolve_owner_id": lambda t: "1", "_open_dm_channel": lambda *a: "2", "_client": lambda t: offline}
        for broken in ({"_load_token": lambda: ""}, {"_resolve_owner_id": lambda t: ""}, {"_open_dm_channel": mock.Mock(side_effect=OSError)}, {}):
            ended = []
            with mock.patch.multiple(dm, **{**good, **broken}), contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(dm.send_dm("hello", ended))
                self.assertEqual(ended, [dm.NOT_OFFERED])
                self.assertFalse(dm.send_dm("hello"))
        self.assertIs(db.DM_RESULT[dm.NOT_OFFERED], um.Fate.NO_CONNECTION)

    def test_the_bridges_mark_is_placed_after_voice_was_asked_and_before_the_first_byte(self):
        dm = load("dm-result")
        yes = types.SimpleNamespace(outcome=dm.DeliveryOutcome.CONFIRMED, detail="")
        for voice, before, code, marks, posts in ((True, None, None, 0, 0), (False, None, 0, 1, 1), (False, "mark", 7, 1, 0), (False, "in the way", 6, 0, 0)):
            with self.subTest(voice=voice, before=before), tempfile.TemporaryDirectory() as d:
                path = Path(d) / "task-1.txt"
                path.write_text("The answer")
                if before == "in the way":
                    (Path(d) / pr._MARKS).write_text("x")
                elif before:
                    pr.begin(path, "discord")
                seen = []
                client = types.SimpleNamespace(send_message=lambda *a, seen=seen, d=d: seen.append(len(list((Path(d) / pr._MARKS).glob("*.json")))) or yes)
                with mock.patch.multiple(dm, _load_token=lambda: "t", _resolve_owner_id=lambda t: "1", _open_dm_channel=lambda *a: "2",
                                         _client=lambda t, client=client: client, voice_connected=lambda voice=voice: voice), \
                        mock.patch.object(sys, "argv", ["dm-result.py", "--file", str(path), "--marks"]), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    try:
                        got = dm.main()
                    except SystemExit as e:
                        got = e.code
                self.assertEqual((got, len(list((Path(d) / pr._MARKS).glob("*.json"))), seen), (code, marks, [1] * posts))
        self.assertEqual(dm.NOT_MINE, db.DM_RESULT_NOT_MINE)

    def test_the_script_takes_its_own_mark_away_after_a_plain_no_only(self):
        dm = load("dm-result")
        for outcome, detail, code, marks in (("NOT_DELIVERED", "no", 5, 0), ("NOT_DELIVERED", dm.NEVER_LEFT, 6, 0), ("OUTCOME_UNKNOWN", "", 4, 1)):
            with self.subTest(outcome=outcome, detail=detail), tempfile.TemporaryDirectory() as d:
                path = Path(d) / "task-1.txt"
                path.write_text("The answer")
                receipt = types.SimpleNamespace(outcome=getattr(dm.DeliveryOutcome, outcome), detail=detail)
                client = types.SimpleNamespace(send_message=lambda *a, receipt=receipt: receipt)
                with mock.patch.multiple(dm, _load_token=lambda: "t", _resolve_owner_id=lambda t: "1", _open_dm_channel=lambda *a: "2",
                                         _client=lambda t, client=client: client, voice_connected=lambda: False), \
                        mock.patch.object(sys, "argv", ["dm-result.py", "--file", str(path), "--marks"]), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as done:
                    dm.main()
                self.assertEqual((done.exception.code, len(list((Path(d) / pr._MARKS).glob("*.json")))), (code, marks))

    def test_a_connection_that_was_never_made_is_a_plain_no(self):
        def refuse(*_a, **_k):
            raise urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "refused"))
        client = discord_client.DiscordRestClient("t", transport=refuse)
        receipt, status, body = client.send_message_with_response("2", {"content": "x"})
        self.assertEqual((receipt.outcome.name, receipt.detail, status, body), ("NOT_DELIVERED", discord_client.NEVER_LEFT, None, None))
        with tempfile.NamedTemporaryFile() as f:
            self.assertEqual(client.upload_files("2", {"content": "x"}, [("plan.txt", b"x")]).detail, discord_client.NEVER_LEFT)
        client = discord_client.DiscordRestClient("t", transport=mock.Mock(side_effect=TIMEOUT))
        self.assertEqual(client.send_message("2", {"content": "x"}).outcome.name, "OUTCOME_UNKNOWN")
        with self.assertRaises(ConnectionRefusedError) as never:
            db.discord_proactive_send.deliver_text(types.SimpleNamespace(deliver=lambda *a: receipt), "2", "x", "id", lambda text: [text])
        self.assertIs(um.fate(0, never.exception), um.Fate.NO_CONNECTION)


class Phase(unittest.TestCase):
    """Real connections of Python's own client, as Slack's and Telegram's bridges use it, to servers that misbehave."""
    def asked(self, scheme, serve, timeout=5):
        import threading
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def one_client():
            with contextlib.suppress(OSError):
                client, _ = server.accept()
                with client:
                    serve(client)
        thread = threading.Thread(target=one_client, daemon=True)
        thread.start()
        try:
            urllib.request.urlopen(urllib.request.Request(f"{scheme}://127.0.0.1:{server.getsockname()[1]}/", data=b"hello"), timeout=timeout)
        except Exception as e:      # noqa: BLE001 - which it is, is the question
            return um.fate(0, e)
        self.fail("it was answered")

    def test_which_errors_come_before_anything_was_sent(self):
        import threading
        hold = threading.Event()
        self.addCleanup(hold.set)
        cut = lambda c: c.recv(65536) and c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0")  # noqa: E731
        for name, scheme, serve, want in (
                ("no TLS there", "https", lambda c: c.recv(10) and c.sendall(b"HTTP/1.1 400 no\r\n\r\n"), um.Fate.NO_CONNECTION),
                ("cut in the handshake", "https", cut, um.Fate.NO_CONNECTION),
                ("a handshake nobody answers", "https", lambda c: hold.wait(3), um.Fate.NO_CONNECTION),
                ("taken, then cut", "http", cut, um.Fate.UNCONFIRMED),
                ("taken, never answered", "http", lambda c: c.recv(65536) and hold.wait(3), um.Fate.UNCONFIRMED)):
            with self.subTest(name):
                self.assertIs(self.asked(scheme, serve, 1), want)


class OneTry(unittest.TestCase):
    def test_a_second_post_within_one_send_does_not_go_out(self):
        """The hooks alone; tests/discord-bridge-killed.test.py runs them in the real library."""
        def asks(method="POST", path="/api/v10/channels/1/messages"):
            return one._starts(None, None, types.SimpleNamespace(method=method, url=types.SimpleNamespace(path=path)))

        def answered(status):
            return one._ended(None, None, types.SimpleNamespace(response=types.SimpleNamespace(status=status)))

        async def send(*steps):
            for step in steps:
                await step
            return "sent"

        def post(*steps):
            return asyncio.run(one.post(types.SimpleNamespace(send=send), *steps))
        self.assertEqual(post(asks("GET", "/api/v10/users/1"), asks("GET", "/api/v10/users/1"), asks()), "sent")
        self.assertEqual(post(asks(), answered(429), asks()), "sent", "a plain no may be followed by another try")
        with self.assertRaises(one.SendNotRepeated) as stopped:
            post(asks(), answered(502), asks())
        self.assertIs(um.fate(0, stopped.exception), um.Fate.UNCONFIRMED)
        asyncio.run(send(asks(), answered(502), asks()))        # not one of the bridge's sends: left alone
        with mock.patch.dict(sys.modules, {"aiohttp": None}):
            self.assertIsNone(one.trace())
        hooks = types.SimpleNamespace(on_request_start=[], on_request_end=[])
        with mock.patch.dict(sys.modules, {"aiohttp": types.SimpleNamespace(TraceConfig=lambda: hooks)}):
            self.assertIs(one.trace(), hooks)
        self.assertEqual((hooks.on_request_start, hooks.on_request_end), ([one._starts], [one._ended]))


class Rule(unittest.TestCase):
    def test_fate(self):
        f = um.Fate
        for want, shown, error in ((f.PARTLY, 1, OFFLINE), (f.PARTLY, 2, None), (f.REFUSED, 0, None), (f.REFUSED, 0, http(413)),
                                   (f.REFUSED, 0, http(429)), (f.UNCONFIRMED, 0, http(408)), (f.UNCONFIRMED, 0, http(503)),
                                   (f.UNCONFIRMED, 0, TIMEOUT), (f.UNCONFIRMED, 0, urllib.error.URLError(TIMEOUT)),
                                   (f.UNCONFIRMED, 0, ConnectionResetError(errno.ECONNRESET, "x")), (f.UNCONFIRMED, 0, ValueError("x")),
                                   (f.NO_CONNECTION, 0, OFFLINE), (f.NO_CONNECTION, 0, ConnectionRefusedError(errno.ECONNREFUSED, "x"))):
            self.assertIs(um.fate(shown, error), want, repr(error))
        loop = urllib.error.URLError("x")
        loop.reason = loop
        self.assertFalse(um.never_connected(loop))

    def test_only_the_time_spent_trying_counts(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        message = Path(tmp.name) / "task-1.txt"
        message.write_text("The answer")

        def fresh():
            um.Tries().forget(message)
            return um.Tries()
        refused, offline, day = um.Fate.REFUSED, um.Fate.NO_CONNECTION, 86400.0
        self.assertEqual([fresh().over(message, refused, 0), fresh().over(message, offline, 10 * day)], [False] * 2, "one try is none")

        def ends(tries, what, gap, due=None):
            """After how many tries a message with this gap between them is given up on."""
            for n in range(5000):
                if tries.over(message, what, n * gap, None if due is None else (n - 1) * gap + due):
                    return n
        self.assertEqual(ends(fresh(), refused, 10.0), 60)
        self.assertEqual(ends(fresh(), offline, 60.0), 1440)
        self.assertEqual(ends(fresh(), refused, 3 * day), 8, "each sleep counts as its pause and one try")
        self.assertEqual(ends(fresh(), refused, 3 * day, due=40.0), 6)
        self.assertEqual(ends(fresh(), refused, 40.0, due=10.0), 15, "a slow try counts in full")
        back = fresh()
        self.assertEqual([back.over(message, refused, t) for t in (10 * day, 0, 5 * day, 0)], [False] * 4)
        both = fresh()
        self.assertEqual([both.over(message, (refused, offline)[n % 2], n * 60.0) for n in range(21)].index(True), 20, "each reason has its own sum")
        both.forget(message)
        self.assertFalse(both.over(message, refused, 90 * day))

    def test_the_pauses_between_tries(self):
        with tempfile.TemporaryDirectory() as d:
            message = Path(d) / "task-1.txt"
            message.write_text("The answer")
            now, pauses = 1000.0, []
            self.assertTrue(um.Tries().due(message, now))
            for _ in range(9):
                um.Tries().over(message, um.Fate.NO_CONNECTION, now)
                pauses.append(next(s for s in range(100) if um.Tries().due(message, now + s)))
                now += pauses[-1]
            self.assertEqual(pauses, [1, 2, 4, 8, 16, 32, 60, 60, 60])
            self.assertFalse(um.Tries().due(message, now - 1))
            self.assertTrue(um.Tries().due(message, now - 3600), "a clock that was set back holds nothing back")

    def test_which_error_counts(self):
        refused, unclear, offline = http(400), TIMEOUT, OFFLINE
        for errors, want in (((refused, unclear), unclear), ((unclear, refused), unclear), ((None, unclear), unclear), ((refused, None), refused),
                             ((refused, offline), refused), ((offline, refused), offline), ((None, None), None)):
            counts = None
            for e in errors:
                counts = um.outranks(counts, e)
            self.assertIs(counts, want, repr(errors))

    def test_the_time_is_kept_beside_the_message(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out:
            root, message = Path(d), Path(d) / "proactive-brief.to-slack.txt"
            message.write_text("The brief")
            t0 = message.stat().st_mtime
            note = root / pr._MARKS / "proactive-brief.to-slack.tried"

            def tried(minutes, path=message, start=t0):
                """A bridge that is new each time, one refusal a minute; whether the last one ends it."""
                return [um.Tries().over(path, um.Fate.REFUSED, start + n * 60.0) for n in range(minutes)][-1]
            self.assertEqual((tried(10), note.exists()), (False, True))
            claim = pr.claim_for_delivery(message, "x")
            self.assertTrue(um.Tries().over(claim, um.Fate.REFUSED, t0 + 600), "its claim is the same message")
            pr.release_claim(claim)
            for odd in ("", "[]", '{"last": "x"}', json.dumps({**json.loads(note.read_text()), "spent": {"refused": float("nan")}})):
                note.write_text(odd)
                self.assertFalse(um.Tries().over(message, um.Fate.REFUSED, t0 + 660), "a record that says nothing: from the start")
            note.write_text(json.dumps({**json.loads(note.read_text()), "spent": {"refused": 599.0}}))
            message.unlink()
            message.write_text("Another brief")
            os.utime(message, (t0 + 9, t0 + 9))
            self.assertFalse(um.Tries().over(message, um.Fate.REFUSED, t0 + 720), "a new message of the same name is another one")
            message.unlink()
            pr.recover_orphan_sending_files(root)
            self.assertFalse(note.exists(), "its message is gone")
            message.write_text("The brief")
            note.parent.rmdir()
            note.parent.write_text("in the way")
            memory = um.Tries()
            self.assertEqual([memory.over(message, um.Fate.REFUSED, t0 + n * 60.0) for n in range(11)], [False] * 10 + [True], "in memory then")
            for _ in range(3):      # no store, and a restart at every try: its age ends it, a day after it was written
                self.assertFalse(um.Tries().over(message, um.Fate.REFUSED, t0 + 80_000))
            self.assertTrue(um.Tries().over(message, um.Fate.REFUSED, t0 + 86_500))
            memory.forget(message)
            self.assertIn("in memory only", out.getvalue())

    def test_a_kept_message_never_replaces_another_and_a_failure_loses_nothing(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            root = Path(d)
            for text in ("first", "second"):
                claim = root / "proactive-brief.to-slack.sending"
                claim.write_text(text)
                self.assertTrue(um.Send(claim, root, "slack", um.Tries()).end(um.Fate.PARTLY))
            self.assertEqual(sorted(p.read_text() for p in (root / "undelivered").iterdir()), ["first", "second"])
            self.assertEqual([p.name for p in root.glob("*.txt")], ["proactive-not-sent-brief.to-slack.txt"], "one line")
            claim.write_text("third")
            with mock.patch.object(um.undelivered_quarantine, "place_as", side_effect=OSError("disk full")):
                self.assertFalse(um.Send(claim, root, "slack", um.Tries()).end(um.Fate.PARTLY))
            self.assertEqual(claim.read_text(), "third")
            with mock.patch.object(um.os, "link", side_effect=OSError("disk full")):
                self.assertFalse(um.note_as_answer(root, "note-x", "words"))
            self.assertFalse((root / "note-x.txt").exists())

    def test_whose_send_a_mark_is(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            root, mine = Path(d), Path(d) / "proactive-brief.to-slack.sending"
            mine.write_text("The brief")
            self.assertEqual((pr.begin(mine, "slack"), pr.begin(mine, "slack")), (pr.SENDING, pr.CUT_OFF), "one send at a time")
            mark, = (root / pr._MARKS).glob("*.json")
            self.assertEqual((pr.recover_orphan_sending_files(root, "telegram"), mine.exists()), (0, True), "a running bridge sends it")
            mark.write_text(json.dumps({**json.loads(mark.read_text()), "start": 1}))       # its number is another process's now
            pr.recover_orphan_sending_files(root, "telegram")
            self.assertEqual((mine.exists(), mark.exists()), (False, False))
            self.assertEqual([p.name for p in root.glob("*.txt")], ["proactive-not-sent-brief.to-slack.txt"], "told by the bridge that sent it")
            self.assertEqual((pr.begin(mine, "slack"), mark.exists()), (pr.GONE, False), "another took it meanwhile")
            for junk in ("not json", "[]"):
                mine.write_text("The brief")
                mark.write_text(junk)
                self.assertEqual(pr.begin(mine, "slack"), pr.BUSY, "it may be being written")
                os.utime(mark, (time.time() - 601,) * 2)
                self.assertEqual(pr.begin(mine, "slack"), pr.CUT_OFF)
                mine.unlink()
                pr.recover_orphan_sending_files(root)
                self.assertFalse(mark.exists(), "nothing is left it could be about")
            mine.write_text("The brief")
            with mock.patch.object(Path, "iterdir", side_effect=PermissionError):
                pr._sweep_marks(root)
            with mock.patch.object(pr.os, "link", side_effect=PermissionError):
                self.assertEqual(pr.begin(mine, "slack"), pr.NO_MARK, "a folder that cannot be looked into is no mark")
            with mock.patch.object(pr.os, "lstat", side_effect=PermissionError):
                self.assertEqual((pr.recover_orphan_sending_files(root), mine.exists()), (0, True), "nor a reason to send it again")
            with mock.patch.object(Path, "unlink", side_effect=PermissionError):
                pr.clear_send(mine)
            brief = root / "briefing-today.sending"
            brief.write_text("Good morning")
            pr.recover_orphan_sending_files(root)
            self.assertTrue((root / "briefing-today.txt").exists(), "Telegram claims these too")
            forwarded = root / "briefing-today.txt"         # Discord forwards it under this name, and died doing so
            pr.begin(forwarded, "discord")
            mark, = (root / pr._MARKS).glob("*.json")
            mark.write_text(json.dumps({**json.loads(mark.read_text()), "start": 1}))
            pr.recover_orphan_sending_files(root)
            self.assertEqual(pr.begin(forwarded, "discord"), pr.CUT_OFF)

    def test_unknown_is_unclear(self):
        def answered(status):
            e = RuntimeError("x")
            e.status = status
            return e
        reached = type("ClientConnectorDNSError", (type("ClientConnectorError", (OSError,), {}),), {})()
        slow = type("ConnectionTimeoutError", (TimeoutError,), {})()
        said_no = type("ProviderSendFailed", (RuntimeError,), {})()
        f = um.Fate
        for error, want in ((ODD, f.UNCONFIRMED), (ValueError("x"), f.UNCONFIRMED), (TIMEOUT, f.UNCONFIRMED), (answered(502), f.UNCONFIRMED),
                            (answered(408), f.UNCONFIRMED), (answered(429), f.REFUSED), (answered(413), f.REFUSED), (said_no, f.REFUSED),
                            (OFFLINE, f.NO_CONNECTION), (reached, f.NO_CONNECTION), (slow, f.NO_CONNECTION),
                            (OSError(errno.EHOSTUNREACH, "x"), f.UNCONFIRMED), (OSError(errno.ENETDOWN, "x"), f.UNCONFIRMED),
                            *((e, f.NO_CONNECTION) for e in CONNECTING),
                            (OSError(errno.EADDRNOTAVAIL, "x"), f.NO_CONNECTION), (ssl.SSLCertVerificationError(1, "x"), f.NO_CONNECTION)):
            self.assertIs(um.fate(0, error), want, repr(error))
            self.assertIs(um.fate(1, error), f.PARTLY)

    def test_a_mark_whose_sender_cannot_be_told_counts_for_ten_minutes(self):
        unknown = types.SimpleNamespace(state=pr.OwnerState.UNKNOWN, start_usec=None)
        alive = types.SimpleNamespace(state=pr.OwnerState.ALIVE, start_usec=77)
        for name, who, kill, record, age, live in (
                ("its start cannot be read", unknown, None, {"start": 5}, 60, True),
                ("nor can it later", unknown, None, {"start": 5}, 601, False),
                ("the clock was set back", unknown, None, {"start": 5}, -601, False),
                ("another user's process", unknown, PermissionError, {"start": 5}, 1, False),
                ("our own, with another start", alive, None, {"start": 5}, 1, False),
                ("our own", alive, None, {"start": 77}, 90_000, True),
                ("the mark names no start", alive, None, {}, 60, True),
                ("nor does it later", alive, None, {}, 601, False)):
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                message = Path(d) / "task-1.txt"
                message.write_text("The answer")
                claim = Path(d) / "proactive-brief.to-slack.sending"
                claim.write_text("The brief")
                for path in (message, claim):
                    mark = pr.note_beside(path, ".json")
                    mark.parent.mkdir(exist_ok=True)
                    mark.write_text(json.dumps({"bridge": "slack", "pid": 4242, **record}))
                    os.utime(mark, (time.time() - age,) * 2)
                with mock.patch.object(pr, "process_identity", lambda pid: who), mock.patch.object(pr.os, "kill", mock.Mock(side_effect=kill)), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(pr.begun_by_another(message), pr.BUSY if live else pr.CUT_OFF)
                    self.assertEqual(pr.begin(message, "slack"), pr.BUSY if live else pr.CUT_OFF)
                    pr.recover_orphan_sending_files(Path(d), "slack")
                self.assertEqual(claim.exists(), live, "kept and told at the start")

    def test_a_mark_that_names_a_system_process_holds_nothing(self):
        """The real pid 1: on a Mac its start cannot be read, and it is not our user's."""
        with tempfile.TemporaryDirectory() as d:
            message = Path(d) / "task-1.txt"
            message.write_text("The answer")
            pr.note_beside(message, ".json").parent.mkdir()
            pr.note_beside(message, ".json").write_text(json.dumps({"bridge": "slack", "pid": 1, "start": 5}))
            self.assertEqual(pr.begin(message, "slack"), pr.CUT_OFF)

    def test_the_line_goes_out_without_a_mark(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            (Path(d) / pr._MARKS).write_text("in the way")
            for name, goes in (("proactive-not-sent-x.to-slack.sending", True), ("note-x.txt", True), ("proactive-x.to-slack.sending", False)):
                (Path(d) / name).write_text("words")
                self.assertIs(um.Send(Path(d) / name, d, "slack", um.Tries()).start(), goes, name)

    def test_a_line_or_an_archive_that_breaks_is_no_line_and_ends_no_loop(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            message = Path(d) / "task-1.txt"
            message.write_text("The answer")
            say, stop, tries = mock.Mock(side_effect=OSError("full")), mock.Mock(side_effect=RuntimeError("archive")), um.Tries()
            send = um.Send(message, d, "slack", tries, say=say, stop=stop, about="task-1")
            self.assertTrue(send.start())
            self.assertFalse(send.failed(None))
            self.assertEqual((say.call_count, stop.call_count, pr.ended_as(message), pr.is_held(message)), (1, 0, "unconfirmed", True))
            um.tell_rest()
            self.assertEqual(say.call_count, 1, "after its pause")
            say.side_effect = lambda line: True
            with mock.patch.object(tries, "due", lambda path: True):
                um.tell_rest()
                um.tell_rest()
            self.assertEqual((say.call_count, stop.call_count, message.exists()), (2, 1, True))
            pr.let_go(message)
            um._UNTOLD[str(message)] = (send, um.Fate.UNCONFIRMED)
            message.unlink()
            um.tell_rest()
            self.assertEqual(um._UNTOLD, {}, "somebody took it away")

    def test_a_line_that_is_there_already_is_flushed_before_it_counts(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            line, flushed = Path(d) / "note-task-1.txt", []
            line.write_text("words")
            real = os.fsync
            with mock.patch.object(os, "fsync", lambda fd: flushed.append(os.fstat(fd).st_ino) or real(fd)):
                self.assertTrue(um.note_as_answer(d, "note-task-1", "words"))
            self.assertIn(line.stat().st_ino, flushed)
            if os.name != "nt":
                self.assertEqual(flushed[-1], Path(d).stat().st_ino, "its folder last")
            with mock.patch.object(pr, "flush_existing", side_effect=OSError(errno.EIO, "x")):
                self.assertFalse(um.note_as_answer(d, "note-task-1", "words"))
            self.assertTrue(line.exists(), "one that was there is not taken away")
            with mock.patch.object(pr, "flush_existing", side_effect=FileNotFoundError):
                self.assertTrue(um.note_as_answer(d, "note-task-1", "words"), "taken by the bridge meanwhile")

    def test_slacks_route_is_flushed_before_it_counts(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            routes = Path(d) / "routes.json"
            broke = OSError(errno.EIO, "x")
            with mock.patch.object(sb, "PENDING_REPLIES_FILE", routes):
                for step in ((os, "fsync"), (os, "replace"), (pr, "flush_folder")):
                    with self.subTest(step=step[1]), mock.patch.object(*step, side_effect=broke):
                        self.assertIs(sb._atomic_write_pending_replies({"note-task-1": {}}), False)
                self.assertIs(sb._atomic_write_pending_replies({"note-task-1": {}}), True)
            self.assertEqual(([p.name for p in Path(d).iterdir()], json.loads(routes.read_text())), (["routes.json"], {"note-task-1": {}}))

    def test_only_a_flushed_first_mark_counts_and_later_facts_may_be_lost(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            message = Path(d) / "task-1.txt"
            message.write_text("The answer")
            mark = pr.note_beside(message, ".json")
            for step in ((pr, "flush_folder"), (os, "fsync"), (os, "link")):
                with self.subTest(step=step[1]), mock.patch.object(*step, side_effect=OSError(errno.EIO, "x")):
                    self.assertEqual((pr.begin(message, "slack"), mark.exists()), (pr.NO_MARK, False))
            flushed, real = [], pr.flush_folder
            with mock.patch.object(pr, "flush_folder", lambda folder: flushed.append(Path(folder)) or real(folder)):
                self.assertEqual(pr.begin(message, "slack"), pr.SENDING)
            self.assertEqual(flushed, [mark.parent, Path(d)], "the mark's folder, then the one it may be new in")
            with mock.patch.object(pr, "flush_folder", side_effect=OSError(errno.EIO, "x")):
                pr.note_ended(message, "unconfirmed")
                pr.note_told(message)
            self.assertEqual((pr.ended_as(message), pr.was_told(message)), ("unconfirmed", True))

    def test_a_mark_goes_only_after_the_message_left_for_good(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            message = Path(d) / "task-1.txt"
            message.write_text("The answer")
            mark = pr.note_beside(message, ".json")
            self.assertEqual((pr.begin(message, "slack"), pr.settle(message), mark.exists()), (pr.SENDING, False, True))
            message.unlink()
            with mock.patch.object(pr, "flush_folder", side_effect=OSError(errno.EIO, "x")):
                self.assertFalse(pr.settle(message))
                um.tell_rest()
                self.assertTrue(mark.exists())
                message.write_text("A later one of this name")
                self.assertEqual(pr.begin(message, "slack"), pr.NO_MARK, "it waits, and is not taken for the first")
            self.assertEqual(pr.begin(message, "slack"), pr.SENDING)
            message.unlink()
            um.tell_rest()
            self.assertEqual((pr.settle(message), mark.exists(), pr._UNSETTLED), (True, False, {}))

    def test_what_was_put_away_is_flushed_before_the_mark_goes(self):
        """Where it went, new folders included, and where it left; and the mark can be asked to go again."""
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            root, real = Path(d), pr.flush_folder
            message = root / "proactive-x.to-slack.sending"
            for bad in ("undelivered", "2026-12", "archive", root.name, "the mark"):
                with self.subTest(fails=bad):
                    message.write_text("The answer")
                    self.assertEqual(pr.begin(message, "slack"), pr.SENDING)
                    mark = pr.note_beside(message, ".json")
                    (root / "archive" / "2026-12").mkdir(parents=True, exist_ok=True)
                    self.assertTrue(um.keep(message, root, move=True))

                    def flush(folder, bad=bad):
                        if Path(folder).name == bad:
                            raise OSError(errno.EIO, "x")
                        real(folder)
                    unlink = mock.patch.object(Path, "unlink", side_effect=PermissionError) if bad == "the mark" else contextlib.nullcontext()
                    with mock.patch.object(pr, "flush_folder", flush), unlink:
                        self.assertEqual((pr.settle(message), mark.exists()), (False, True))
                    pr.settle_rest()
                    self.assertEqual((mark.exists(), pr._UNSETTLED), (False, {}))

    def test_a_mark_left_behind_by_a_message_that_is_gone_says_nothing(self):
        for fails in (False, True):
            with self.subTest(flush_fails=fails), tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
                for name in ("task-1.txt", "proactive-x.to-slack.sending", "briefing-x.sending"):
                    mark = pr.note_beside(Path(d) / name, ".json")
                    mark.parent.mkdir(exist_ok=True)
                    mark.write_text(json.dumps({"bridge": "slack", "pid": 1, "start": 5}))
                with mock.patch.object(pr, "flush_folder", side_effect=OSError(errno.EIO, "x")) if fails else contextlib.nullcontext():
                    pr.recover_orphan_sending_files(Path(d), "slack")
                self.assertEqual(len(list((Path(d) / pr._MARKS).glob("*.json"))), 3 if fails else 0)
                pr.settle_rest()
                self.assertEqual(([p.name for p in Path(d).iterdir()], list((Path(d) / pr._MARKS).glob("*.json"))), ([pr._MARKS], []))

    def test_trying_a_mark_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual((pr.try_a_mark(d), os.listdir(d)), (("", os.name != "nt", True, True), []))
            with mock.patch.object(os, "link", side_effect=OSError(errno.EIO, "Input/output error")):
                self.assertIn("Input/output error", pr.try_a_mark(d)[0])
            with mock.patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "Operation not supported")):
                self.assertEqual(pr.try_a_mark(d), ("", os.name != "nt", False, True))
            self.assertEqual(os.listdir(d), [])

    def test_a_disk_without_links_gets_its_mark_the_second_way(self):
        real_open = os.open
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            message = Path(d) / "task-1.txt"
            message.write_text("The answer")
            mark = pr.note_beside(message, ".json")
            for code in sorted({errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL, errno.EPERM}):
                with self.subTest(code=errno.errorcode[code]), mock.patch.object(os, "link", side_effect=OSError(code, "no links")):
                    self.assertEqual(pr.begin(message, "slack"), pr.SENDING)
                    self.assertEqual(pr.read_note(mark)["pid"], os.getpid())
                    self.assertEqual(pr.begin(message, "slack"), pr.CUT_OFF, "one send at a time")
                    self.assertTrue(um.note_as_answer(d, f"note-{code}", "words"))
                    self.assertEqual((Path(d) / f"note-{code}.txt").read_text(), "words\n")
                    pr.clear_send(message)

            def refused(path, flags, *more, **k):
                if flags & os.O_EXCL:
                    raise PermissionError(errno.EPERM, "not allowed")
                return real_open(path, flags, *more, **k)
            for code in (errno.EIO, errno.ENOSPC, errno.EACCES, errno.EPERM):
                with self.subTest(holds=errno.errorcode[code]), mock.patch.object(os, "link", side_effect=OSError(code, "no")), \
                        mock.patch.object(os, "open", refused):
                    self.assertEqual((pr.begin(message, "slack"), mark.exists()), (pr.NO_MARK, False))
            real_sync, calls = os.fsync, []

            def sync(fd):
                calls.append(fd)
                if len(calls) == 2:         # the first is the private file's, the second the mark's own
                    raise OSError(errno.ENOSPC, "full")
                real_sync(fd)
            with mock.patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "no links")), mock.patch.object(os, "fsync", sync):
                self.assertEqual((pr.begin(message, "slack"), mark.exists(), len(calls)), (pr.NO_MARK, False, 2), "taken back")

    def test_an_empty_mark_is_one_being_written_until_it_is_ten_minutes_old(self):
        """What a reader meets between the creation and the content, or after a kill there."""
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            message = Path(d) / "task-1.txt"
            message.write_text("The answer")
            mark = pr.note_beside(message, ".json")
            killed = subprocess.run([sys.executable, "-c", (
                "import os, sys\nsys.path[:0] = sys.argv[2:]\nimport errno, proactive_recovery as pr\n"
                "def no(*a, **k): raise OSError(errno.ENOTSUP, 'no links')\nos.link = no\n"
                "class Dies:\n    def __init__(self, *a): pass\n    def read_bytes(self): os._exit(9)\n"
                "real = pr.Path\ndef path(p):\n    return Dies() if str(p).endswith('.tmp') else real(p)\n"
                "place = pr.place_new\ndef dying(tmp, at):\n    pr.Path = path\n    return place(tmp, at)\npr.place_new = dying\n"
                "pr.begin(real(sys.argv[1]), 'slack')\n"), str(message), str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")], timeout=60)
            self.assertEqual((killed.returncode, mark.read_bytes()), (9, b""))
            self.assertEqual((pr.begin(message, "slack"), pr.begun_by_another(message)), (pr.BUSY, pr.BUSY))
            os.utime(mark, (time.time() - 601,) * 2)
            self.assertEqual((pr.begin(message, "slack"), pr.begun_by_another(message)), (pr.CUT_OFF, pr.CUT_OFF))

    def race(self, rounds, wait, limit, step="", which=(), what=""):
        """Two processes begin the same send, `rounds` times; what each of them was told. At `step` those in
        `which` stand still or have ended: each waits for a word before it goes on, so that is certain."""
        racer = ("import os, sys, time\nsys.path[:0] = sys.argv[4:]\nimport errno, proactive_recovery as pr\nfrom pathlib import Path\n"
                 "def no(*a, **k): raise OSError(errno.ENOTSUP, 'no links')\nos.link = no\n"
                 "pr._LOCK_WAIT_S = None\n"  # the race is for the mark: however slow the disk, nobody gives up on the lock
                 "def word():\n    if sys.stdin.readline() == 'stand still\\n': time.sleep(600)\n"
                 "root, rounds, wait = Path(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3])\n"
                 "print('started', flush=True)\nword()\nprint('ready', flush=True)\nword()\n"
                 "for n in range(rounds):\n"
                 "    (root / f'here-{n}-{os.getpid()}').touch()\n"
                 "    end = time.monotonic() + wait\n"
                 "    while len(list(root.glob(f'here-{n}-*'))) < 2:\n"
                 "        if time.monotonic() > end: sys.exit(print(f'round {n}: the other process did not come within {wait:g} s', flush=True))\n"
                 "    print(pr.begin(root / f'task-{n}.txt', 'slack'), flush=True)\nword()\n")    # one that is gone is "cut off"
        with tempfile.TemporaryDirectory() as d:
            for n in range(rounds):
                (Path(d) / f"task-{n}.txt").write_text("The answer")
            race = Race(self, [[sys.executable, "-c", racer, d, str(rounds), str(wait), str(REPO / "src"),
                                str(REPO / "packages" / "ag2-sparrow")]] * 2, 60)
            race.expect({"started"})
            race.limit = limit
            for now in ("ready", "the race"):
                hurt = which if step == now else ()
                if what == "has ended":
                    for n in hurt:
                        race.children[n].kill()
                        race.children[n].wait(timeout=60)
                race.send("stand still", to=hurt)
                race.send("go on", to=[n for n in (0, 1) if n not in hurt])
                if now == "ready":
                    race.expect({"ready"})
            told = [race.expect({pr.BUSY, pr.SENDING}) for _ in range(rounds)]
            race.send("go on")
            race.finish()
        return list(zip(*told))

    def test_a_race_ends_whatever_becomes_of_one_of_the_two(self):
        """In time, with a message that says what happened, and with no process left."""
        still, ended, alone = "stands still", "has ended", "round 0: the other process did not come within 1 s"
        for step, which, what, why in (("ready", (0,), still, "nothing from process 1 within 5 s"),
                                       ("ready", (1,), still, "nothing from process 2 within 5 s"),
                                       ("ready", (0,), ended, "process 1 ended early"), ("ready", (1,), ended, "process 2 ended early"),
                                       ("the race", (0,), still, f"process 2 said: {alone}"), ("the race", (1,), still, f"process 1 said: {alone}"),
                                       ("the race", (0,), ended, "process 1 ended early"), ("the race", (1,), ended, "process 2 ended early")):
            with self.subTest(step=step, which=which, what=what):
                with self.assertRaises(AssertionError) as failed:
                    self.race(1, 1 if what == still else 30, 5 if step == "ready" and what == still else 60, step, which, what)
                self.assertEqual(str(failed.exception).split("\n")[0], why)

    def test_two_processes_race_for_one_mark_without_links(self):
        said = self.race(150, 30, 60)
        self.assertEqual({tuple(sorted(pair)) for pair in zip(*said)}, {(pr.BUSY, pr.SENDING)}, "one posts it, the other leaves it alone")

    def test_a_mark_is_taken_away_by_who_placed_it_only(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            message = Path(d) / "task-1.txt"
            message.write_text("The answer")
            mark = pr.note_beside(message, ".json")
            self.assertEqual(pr.begin(message, "slack"), pr.SENDING)
            mine = mark.read_text()
            for other in ({"id": "another's"}, {}):
                mark.write_text(json.dumps({**json.loads(mine), **other} if other else {}))
                known = dict(pr._MINE)
                self.assertTrue(pr.clear_send(message) and mark.exists(), "it is not the one that was placed")
                self.assertFalse(pr.clear_send(message))
                pr._MINE.update(known)
            mark.write_text(mine)
            self.assertEqual((pr.clear_send(message), mark.exists(), str(mark) in pr._MINE), (True, False, False))
            # An end after a day of tries that failed here, beside a mark of a send that is not known to have failed.
            mark.write_text(json.dumps({"bridge": "slack", "pid": 1, "start": 5, "id": "old"}))
            said = []
            send = um.Send(message, d, "slack", um.Tries(), say=lambda line: said.append(line) or True, stop=lambda what: message.unlink(), about="task-1")
            self.assertTrue(send.end(um.Fate.NO_CONNECTION))
            self.assertEqual((said, mark.exists()), ([UNSURE], False))
            message.write_text("The answer")
            mark.write_text(json.dumps({"bridge": "slack", "pid": os.getppid(), "start": pr.process_identity(os.getppid()).start_usec, "id": "live"}))
            left = mock.Mock()
            self.assertFalse(um.Send(message, d, "slack", um.Tries(), busy=left).end(um.Fate.REFUSED))
            self.assertEqual((left.call_count, mark.exists(), message.exists()), (1, True, True), "the one that is sending ends it")
            message.unlink()
            self.assertTrue(pr.settle(message))
            self.assertTrue(mark.exists())

    def test_a_released_message_keeps_the_mark_of_an_earlier_send_at_the_next_start(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            brief = Path(d) / "proactive-brief.to-slack.txt"
            brief.write_text("The brief")
            mark = pr.note_beside(brief, ".json")
            for of, stays in ((pr._identity(brief), True), (None, True), ([1, 2], False)):
                mark.parent.mkdir(exist_ok=True)
                mark.write_text(json.dumps({"bridge": "slack", "pid": 1, "start": 5, "id": "old", "of": of}))
                pr.recover_orphan_sending_files(Path(d), "slack")
                self.assertEqual(mark.exists(), stays, "another message has its name now" if not stays else of)

    # What a second process does, without the harness: argv is the results folder, then the places of the modules.
    OTHER = ("import os, sys, time\nsys.path[:0] = sys.argv[2:]\nimport proactive_recovery as pr\nfrom pathlib import Path\nroot = Path(sys.argv[1])\n")

    def other(self, d, code):
        process = subprocess.Popen([sys.executable, "-c", self.OTHER + code, str(d), str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (process.kill(), process.wait(), process.stdin.close(), process.stdout.close()))
        return process

    def test_a_mark_placed_between_the_look_and_the_removal_survives(self):
        """The other process has read the old mark's value and is about to remove it; meanwhile this one removes the old
        mark and begins a new send of the same name."""
        rounds = 40
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            root = Path(d)
            (root / pr._MARKS).mkdir()
            sweeper = self.other(d, (
                "real = pr.read_note\ndef look(mark):\n    found = real(mark)\n    print('looked', flush=True)\n"
                "    until = time.monotonic() + 0.05\n    while time.monotonic() < until and not (root / f'{mark.stem}.placed').exists(): time.sleep(0.001)\n"
                "    return found\npr.read_note = look\n"
                "for line in sys.stdin:\n    pr._remove_mark(pr.note_beside(root / line.strip(), '.json'), 'old')\n    print('done', flush=True)\n"))
            for n in range(rounds):
                message = root / f"task-{n}.txt"
                message.write_text("The answer")
                mark = pr.note_beside(message, ".json")
                mark.write_text(json.dumps({"bridge": "slack", "pid": 1, "start": 5, "id": "old"}))
                sweeper.stdin.write(f"{message.name}\n")
                sweeper.stdin.flush()
                self.assertEqual(sweeper.stdout.readline(), "looked\n")
                pr._remove_mark(mark, "old")
                self.assertEqual(pr.begin(message, "slack"), pr.SENDING)
                (root / f"task-{n}.placed").touch()
                self.assertEqual(sweeper.stdout.readline(), "done\n")
                self.assertEqual(pr.read_note(mark).get("id"), pr._MINE[str(mark)], f"round {n}: the mark of the new send is gone")

    def test_a_process_that_dies_with_the_lock_or_hangs_with_it(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            message = Path(d) / "task-1.txt"
            message.write_text("The answer")
            (Path(d) / pr._MARKS).mkdir()
            holder = self.other(d, "with pr._marks_lock(root / pr._MARKS) as held:\n    print(held, flush=True)\n    sys.stdin.readline()\n")
            self.assertEqual(holder.stdout.readline(), "True\n")
            with mock.patch.object(pr, "_LOCK_WAIT_S", 0.2):
                self.assertEqual((pr.begin(message, "slack"), pr.note_beside(message, ".json").exists()), (pr.NO_MARK, False), "it waits")
                self.assertIn("held", pr.try_a_mark(d).why)
            holder.kill()
            holder.wait()
            self.assertEqual(pr.begin(message, "slack"), pr.SENDING, "the system freed it")

    def test_a_disk_without_locks_goes_on_and_one_that_fails_holds(self):
        import file_lock
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            message = Path(d) / "task-1.txt"
            message.write_text("The answer")
            for code in sorted({errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL, errno.ENOLCK}):
                with self.subTest(goes=errno.errorcode[code]), mock.patch.object(file_lock, "lock_fd", side_effect=OSError(code, "no locks")):
                    self.assertEqual(pr.begin(message, "slack"), pr.SENDING)
                    pr.note_told(message)
                    self.assertTrue(pr.was_told(message) and pr.clear_send(message))
                    self.assertEqual(pr.try_a_mark(d)[2:], (True, False))
            with mock.patch.object(file_lock, "lock_fd", side_effect=OSError(errno.EIO, "x")):
                self.assertEqual(pr.begin(message, "slack"), pr.NO_MARK)

    def test_an_own_mark_that_could_not_be_taken_away_is_still_known_as_ours(self):
        """A message that was refused is tried again, and not counted as cut off."""
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            message = Path(d) / "task-1.txt"
            message.write_text("The answer")
            mark = pr.note_beside(message, ".json")
            self.assertEqual(pr.begin(message, "slack"), pr.SENDING)
            with mock.patch.object(Path, "unlink", side_effect=PermissionError):
                self.assertFalse(pr.clear_send(message))
                self.assertEqual((pr.begin(message, "slack"), pr.not_ours(message)), (pr.NO_MARK, ""))
            before = pr.read_note(mark)["id"]
            self.assertEqual(pr.begin(message, "slack"), pr.SENDING)
            self.assertNotEqual(pr.read_note(mark)["id"], before)
            self.assertEqual((pr.begin(message, "slack"), pr._TO_GO), (pr.CUT_OFF, {}), "one send at a time")

    def test_a_sweep_leaves_a_mark_that_was_placed_since_it_looked(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            message = Path(d) / "task-1.txt"
            mark = pr.note_beside(message, ".json")
            mark.parent.mkdir()
            mark.write_text(json.dumps({"bridge": "slack", "pid": 1, "start": 5, "id": "new"}))
            self.assertTrue(pr.settle(message, {"bridge": "slack", "pid": 1, "start": 5, "id": "old"}))
            self.assertTrue(mark.exists())

    def test_whether_the_next_part_may_go(self):
        for error, on in ((None, True), (http(413), True), (http(502), False), (OFFLINE, False), (ODD, False)):
            self.assertIs(um.goes_on(error), on)
            if not isinstance(error, urllib.error.HTTPError):
                self.assertIs(srd.goes_on(error), on)
        self.assertFalse(um.goes_on(None, 1))

    def test_two_lines_about_two_messages_with_a_dot_in_their_ids(self):
        with tempfile.TemporaryDirectory() as d:
            for about in ("task-1712.5", "task-1712.6", "proactive-brief.to-slack.sending"):
                um.note_as_message(d, "slack", about, "words")
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), ["proactive-not-sent-brief.to-slack.txt",
                             "proactive-not-sent-task-1712_5.to-slack.txt", "proactive-not-sent-task-1712_6.to-slack.txt"])

    def test_slacks_errors_that_may_have_been_carried_out(self):
        for name, want in (("internal_error", um.Fate.UNCONFIRMED), ("fatal_error", um.Fate.UNCONFIRMED), ("channel_not_found", um.Fate.REFUSED)):
            e = RuntimeError("x")
            e.response = types.SimpleNamespace(status_code=200, data={"ok": False, "error": name})
            self.assertIs(srd.fate(srd.receipt_for_error(e)), want)

    def test_names(self):
        self.assertEqual(um.chat_of_note(um.note_id("task-1.b", -100123) + ".txt"), -100123)
        self.assertIsNone(um.chat_of_note(um.note_id("task-1") + ".txt"))
        self.assertTrue(um.is_note("proactive-not-sent-x.to-slack.txt") and um.is_note(um.note_id("task-1")))
        self.assertFalse(um.is_note("proactive-x.to-slack.txt") or um.is_note("task-1"))


if __name__ == "__main__":
    from _helpers import suite_parts
    suite_parts.main(__file__)
