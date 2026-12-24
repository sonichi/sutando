#!/usr/bin/env python3
"""terminal-view: a real throwaway tmux server, with the relay connection replaced in memory.

Run: python3 tests/terminal-view.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
SKILL = REPO / "skills" / "terminal-view"
WORKER = SKILL / "scripts" / "terminal_view.py"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


tv = load("terminal_view_under_test", WORKER)
TMUX = tv.tmux_probe.tmux_binary()
HAVE_TMUX = shutil.which(TMUX) is not None
A, B = "a" * 32, "b" * 32


class Relay:
    """The relay's end of one connection."""

    def __init__(self):
        self.asked, self.frames = asyncio.Queue(), []
        self.output, self.changed = {}, asyncio.Condition()
        self.sends = 0

    def ask(self, kind, view=A):
        self.asked.put_nowait(json.dumps({"type": kind, "view": view}))

    def hang_up(self):
        self.asked.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.asked.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def send(self, data):
        async with self.changed:
            if isinstance(data, bytes):
                self.sends += 1
                view = data[:16].hex()
                self.output[view] = self.output.get(view, b"") + data[16:]
            else:
                self.frames.append(json.loads(data))
            self.changed.notify_all()

    async def until(self, fn):
        async with self.changed:
            await asyncio.wait_for(self.changed.wait_for(fn), 30)

    def kinds(self, view=A):
        return [f["type"] for f in self.frames if f["view"] == view]


@unittest.skipUnless(HAVE_TMUX, "tmux is not installed")
class Views(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.mkdtemp(prefix="tv-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.sock = os.path.join(self.dir, "s")
        self.addCleanup(self.tmux, "kill-server")
        self.session = tv.TerminalSession(self.sock, "agent", tmux=TMUX)
        self.assertEqual(self.session.start(["sh", "-c", "echo hello-view; exec cat"], cols=90, rows=20),
                         "started")
        self.relay = Relay()
        self.serving = asyncio.create_task(tv.answer(self.relay, self.session))
        self.addAsyncCleanup(self.stop)

    def tmux(self, *args):
        return subprocess.run([TMUX, "-S", self.sock, *args], capture_output=True, text=True).stdout.strip()

    async def stop(self):
        self.serving.cancel()
        await asyncio.gather(self.serving, return_exceptions=True)

    def clients(self):
        return self.tmux("list-clients", "-F", "#{client_readonly}").split()

    async def test_a_view_shows_the_screen_read_only_and_leaves_the_size_alone(self):
        before = self.tmux("display-message", "-p", "-t", "=agent:", "#{window_width}x#{window_height}")
        self.relay.ask("open")
        await self.relay.until(lambda: b"hello-view" in self.relay.output.get(A, b""))
        self.assertEqual(self.relay.frames[0], {"type": "ready", "view": A})
        cols, rows = self.session.client_size()
        self.assertEqual(self.relay.frames[1], {"type": "size", "view": A, "cols": cols, "rows": rows})
        self.assertEqual(self.clients(), ["1"])
        after = self.tmux("display-message", "-p", "-t", "=agent:", "#{window_width}x#{window_height}")
        self.assertEqual(after, before)

    async def test_nothing_the_relay_sends_reaches_the_terminal(self):
        self.relay.ask("open")
        await self.relay.until(lambda: b"hello-view" in self.relay.output.get(A, b""))
        for message in (b"typed-bytes\r", "typed-text\r", json.dumps({"type": "input", "view": A, "data": "typed\r"}),
                        "[]", "7", json.dumps({"type": "open", "view": 7}), json.dumps({"type": "open", "view": "zz"})):
            self.relay.asked.put_nowait(message)
        # A second view opening proves every message before it was read.
        self.relay.ask("open", B)
        await self.relay.until(lambda: b"hello-view" in self.relay.output.get(B, b""))
        self.assertNotIn("typed", self.session.read())

    async def test_a_nonstop_printer_is_paced_and_its_last_screen_arrives(self):
        self.relay.ask("open")
        await self.relay.until(lambda: b"hello-view" in self.relay.output.get(A, b""))
        stop = os.path.join(self.dir, "stop")
        flood = f"while [ ! -e {stop} ]; do seq 1 2000; done; echo the-last-line; exec cat"
        self.tmux("respawn-pane", "-k", "-t", "=agent:", flood)
        await self.relay.until(lambda: b"1999" in self.relay.output[A])
        sends, began, loop = self.relay.sends, len(self.relay.output[A]), asyncio.get_running_loop()
        start = loop.time()
        await asyncio.sleep(1)
        windows = (loop.time() - start) / tv.PACE_S + 2
        self.assertGreater(self.relay.sends, sends)
        self.assertLessEqual(self.relay.sends - sends, windows)
        self.assertLess(len(self.relay.output[A]) - began, windows * 2 * tv.BATCH)
        Path(stop).touch()
        await self.relay.until(lambda: b"the-last-line" in self.relay.output[A])

    def drawn(self, output, cols, rows):
        """The screen those bytes leave in a second terminal of that size, as rows of text."""
        Path(self.dir, "output").write_bytes(output)
        self.tmux("kill-session", "-t", "=viewer")
        self.tmux("new-session", "-d", "-s", "viewer", "-x", str(cols), "-y", str(rows), "exec cat")
        self.tmux("set-option", "-t", "=viewer:", "status", "off")
        self.tmux("resize-window", "-t", "=viewer:", "-x", str(cols), "-y", str(rows))
        self.tmux("respawn-pane", "-k", "-t", "=viewer:", f"stty -echo; cat {self.dir}/output; exec cat")
        for _ in range(20):
            yield self.tmux("capture-pane", "-p", "-t", "=viewer:").splitlines()

    async def test_the_viewer_ends_on_the_terminals_own_screen_after_a_burst_and_a_resize(self):
        self.relay.ask("open")
        await self.relay.until(lambda: b"hello-view" in self.relay.output.get(A, b""))
        stop = os.path.join(self.dir, "stop")
        self.tmux("respawn-pane", "-k", "-t", "=agent:",
                  f"while [ ! -e {stop} ]; do seq 1 2000; done; seq 70001 70040; echo the-last-line; exec cat")
        await self.relay.until(lambda: b"1999" in self.relay.output[A])
        with unittest.mock.patch.object(tv, "SIZE_S", 0.05):
            self.tmux("resize-window", "-t", "=agent:", "-x", "70", "-y", "15")
            await self.relay.until(lambda: self.relay.kinds().count("size") == 2)
        Path(stop).touch()
        await self.relay.until(lambda: b"the-last-line" in self.relay.output[A])
        await asyncio.sleep(10 * tv.PACE_S)
        screen = self.tmux("capture-pane", "-p", "-t", "=agent:").splitlines()
        self.assertIn("the-last-line", screen)
        cols, rows = self.session.client_size()
        seen = []
        for seen in self.drawn(self.relay.output[A], cols, rows):
            if seen[:len(screen)] == screen:
                break
            await asyncio.sleep(0.1)
        self.assertEqual(seen[:len(screen)], screen)

    async def test_close_ends_only_that_view(self):
        self.relay.ask("open")
        self.relay.ask("open", B)
        await self.relay.until(lambda: self.relay.output.get(A) and self.relay.output.get(B))
        self.relay.ask("close")
        await self.attached(1)
        self.assertEqual(self.relay.kinds(B), ["ready", "size"])

    async def test_a_repeated_open_is_one_view(self):
        self.relay.ask("open")
        self.relay.ask("open")
        self.relay.ask("open", B)
        await self.relay.until(lambda: self.relay.output.get(A) and self.relay.output.get(B))
        self.assertEqual((self.relay.kinds(), len(self.clients())), (["ready", "size"], 2))

    async def test_views_past_the_limit_are_refused(self):
        views = [f"{n:032x}" for n in range(tv.MAX_VIEWS + 1)]
        for view in views:
            self.relay.ask("open", view)
        await self.relay.until(lambda: "exit" in self.relay.kinds(views[-1]))
        self.assertEqual(self.relay.kinds(views[-1]), ["exit"])

    async def test_the_session_ending_ends_the_view(self):
        self.relay.ask("open")
        await self.relay.until(lambda: self.relay.output.get(A))
        self.session.stop()
        await self.relay.until(lambda: "exit" in self.relay.kinds())
        self.relay.ask("open", B)
        await self.relay.until(lambda: self.relay.kinds(B))
        self.assertEqual(self.relay.kinds(B), ["exit"])

    async def test_a_resize_is_followed(self):
        with unittest.mock.patch.object(tv, "SIZE_S", 0.05):
            self.relay.ask("open")
            await self.relay.until(lambda: self.relay.output.get(A))
            self.tmux("resize-window", "-t", "=agent:", "-x", "70", "-y", "15")
            await self.relay.until(lambda: self.relay.kinds().count("size") == 2)
        size = self.relay.frames[-1]
        self.assertEqual((size["cols"], size["rows"]), self.session.client_size())
        self.assertEqual(size["cols"], 70)

    async def test_the_connection_ending_leaves_no_client(self):
        self.relay.ask("open")
        await self.relay.until(lambda: self.relay.output.get(A))
        self.relay.hang_up()
        await self.serving
        await self.attached(0)

    async def attached(self, count):
        async def settle():
            while len(self.clients()) != count:
                await asyncio.sleep(0.05)

        await asyncio.wait_for(settle(), 30)

    async def credential_change(self, change):
        """Open a view through keep(), change the token file, and return what was dialled with."""
        path = os.path.join(self.dir, "token")
        with open(path, "w") as f:
            f.write("https://relay.example/relay|first")
        os.chmod(path, 0o600)
        relay = Relay()  # setUp's own answer() reads self.relay
        dialled, closed, waiting = [], asyncio.Event(), asyncio.Event()

        @contextlib.asynccontextmanager
        async def connect(url, secret):
            dialled.append(secret)
            try:
                yield relay
            finally:
                closed.set()

        async def sleep(seconds):
            waiting.set()
            await asyncio.Event().wait()

        with unittest.mock.patch.object(tv, "CREDENTIAL_S", 0.05), contextlib.redirect_stderr(io.StringIO()) as out:
            held = asyncio.create_task(tv.keep(self.session, path, connect=connect, sleep=sleep))
            try:
                relay.ask("open")
                await relay.until(lambda: relay.output.get(A))
                self.assertFalse(closed.is_set())
                change(path)
                await asyncio.wait_for(waiting.wait(), 30)
                self.assertTrue(closed.is_set())
                await self.attached(0)
            finally:
                held.cancel()
                await asyncio.gather(held, return_exceptions=True)
        self.assertEqual(dialled, ["first"])
        self.assertIn("not connected (credential changed)", out.getvalue())

    async def test_a_replaced_credential_ends_the_open_views(self):
        def replace(path):
            with open(path, "w") as f:
                f.write("https://relay.example/relay|second")
        await self.credential_change(replace)

    async def test_a_removed_credential_ends_the_open_views(self):
        await self.credential_change(os.unlink)

    async def test_an_unreadable_credential_ends_the_open_views(self):
        await self.credential_change(lambda path: os.chmod(path, 0o644))


@unittest.skipUnless(HAVE_TMUX, "tmux is not installed")
class TypingViews(unittest.IsolatedAsyncioTestCase):
    """Whose turn it is among the views, with typing allowed unless a test says otherwise."""

    asyncSetUp, tmux, stop = Views.asyncSetUp, Views.tmux, Views.stop

    async def allowed(self, on=True, **limits):
        for name, value in (("typing_allowed", lambda: self.on), *limits.items()):
            patch = unittest.mock.patch.object(tv, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.on = on
        self.relay.ask("open")
        self.relay.ask("open", B)
        await self.relay.until(lambda: self.relay.output.get(A) and self.relay.output.get(B))

    def type(self, do, value=None, view=A):
        frame = {"type": "typing", "view": view, "do": do}
        self.relay.asked.put_nowait(json.dumps(frame if value is None else {**frame, "v": value}))

    def states(self, view=A):
        return [(f["state"], f.get("why")) for f in self.relay.frames if f["type"] == "typing" and f["view"] == view]

    async def told(self, view, *states):
        await self.relay.until(lambda: len(self.states(view)) >= len(states))
        self.assertEqual(self.states(view), list(states))

    async def shown(self, text):
        await self.relay.until(lambda: text in self.relay.output[A])

    def lease(self):
        # One that ended stays as a mark where no input box can be read.
        value = self.tmux("show-options", "-pqv", "-t", "=agent:", "@sutando_typist")
        return value if value and int(value.split(":")[1]) > time.time() else ""

    async def lapsed(self):
        for _ in range(100):
            if not self.lease():
                return
            await asyncio.sleep(0.05)
        self.fail("the lease was left behind")

    def ready(self, view):
        return next(f for f in self.relay.frames if f["type"] == "ready" and f["view"] == view)

    async def test_ready_offers_typing_only_when_allowed(self):
        await self.allowed()
        self.assertEqual(self.ready(A), {"type": "ready", "view": A, "typing": True})

    async def test_a_turn(self):
        await self.allowed()
        self.type("take")
        self.type("text", "typed; #{pane_id}")
        self.type("key", "Enter")
        await self.shown(b"typed; #{pane_id}")
        self.assertEqual(self.relay.frames[-1].get("idle_s"), int(tv.IDLE_S))
        self.type("release")
        await self.told(A, ("on", None), ("off", "released"))
        self.assertEqual(self.lease(), "")
        self.type("text", "too-late")
        self.type("take", view=B)
        await self.told(B, ("on", None))
        self.assertNotIn("too-late", self.session.read())

    async def test_a_view_without_the_turn_types_nothing(self):
        await self.allowed()
        self.type("take")
        self.type("text", "from-b", view=B)
        self.type("release", view=B)
        self.type("text", "from-c", view="c" * 32)
        self.type("take", view="c" * 32)
        self.type("text", "from-a")
        await self.shown(b"from-a")
        self.assertNotIn("from-b", self.session.read())
        self.assertNotIn("from-c", self.session.read())
        self.assertEqual((self.states(), self.states(B)), ([("on", None)], []))

    async def test_the_other_view_takes_over(self):
        await self.allowed()
        self.type("take")
        self.type("take", view=B)
        await self.told(A, ("on", None), ("off", "taken"))
        self.type("text", "from-a")
        self.type("text", "from-b", view=B)
        await self.shown(b"from-b")
        self.assertNotIn("from-a", self.session.read())
        self.type("take", view=B)
        await self.told(B, ("on", None), ("on", None))

    async def test_refused_input_keeps_the_turn(self):
        await self.allowed()
        self.type("take")
        for do, value in (("text", "two\rlines"), ("text", 7), ("text", None), ("key", "C-d"), ("key", "C-s"), ("key", ["Enter"])):
            self.type(do, value)
        await self.told(A, ("on", None), *[("on", "refused")] * 6)
        self.type("text", "fine")
        await self.shown(b"fine")
        self.assertNotIn("two", self.session.read())

    async def test_malformed_typing_frames_are_ignored(self):
        await self.allowed()
        for frame in ({"type": "typing", "view": A}, {"type": "typing", "view": A, "do": "kill"},
                      {"type": "typing", "view": A, "do": ["take"]}, {"type": "typing", "do": "take"}):
            self.relay.asked.put_nowait(json.dumps(frame))
        self.type("take", view=B)
        await self.told(B, ("on", None))
        self.assertEqual(self.states(), [])

    async def test_a_turn_left_alone_ends(self):
        await self.allowed(RENEW_S=0.05, IDLE_S=0.3)
        self.type("take")
        await self.told(A, ("on", None), ("off", "idle"))
        self.assertEqual(self.lease(), "")

    async def test_turning_the_setting_off_ends_the_turn(self):
        await self.allowed(RENEW_S=0.05)
        self.type("take")
        await self.told(A, ("on", None))
        self.on = False
        await self.told(A, ("on", None), ("off", "disabled"))
        self.assertEqual(self.lease(), "")

    async def test_a_restarted_program_ends_the_turn(self):
        await self.allowed()
        self.type("take")
        await self.told(A, ("on", None))
        self.tmux("respawn-pane", "-k", "-t", "=agent:", "echo second; exec cat")
        await self.shown(b"second")
        self.type("text", "for-the-first")
        await self.told(A, ("on", None), ("off", "lost"))
        self.assertNotIn("for-the-first", self.session.read())

    async def test_a_turn_that_cannot_be_given_back_still_ends_for_the_viewer(self):
        await self.allowed()
        with unittest.mock.patch.object(tv.TerminalSession, "typist") as made:
            typist = made.return_value
            typist.release.side_effect = RuntimeError("a-secret")
            self.type("take")
            self.type("release")
            await self.told(A, ("on", None), ("off", "released"))

    async def test_an_unexpected_error_while_renewing_ends_the_turn(self):
        await self.allowed(RENEW_S=0.05)
        with unittest.mock.patch.object(tv.TerminalSession, "typist") as made:
            made.return_value.renew.side_effect = RuntimeError
            self.type("take")
            await self.told(A, ("on", None), ("off", "lost"))
            self.type("take")
            made.return_value.text.side_effect = RuntimeError
            self.type("text", "x")
            await self.told(A, ("on", None), ("off", "lost"), ("on", None), ("off", "lost"))

    async def drawn(self, *rows):
        # What the pane shows from now on; its program goes on reading what is typed.
        Path(self.dir, "shown").write_text("\x1b[2J\x1b[H" + "\r\n".join(rows))
        self.tmux("send-keys", "-t", "=agent:", "-l", "draw")
        await asyncio.sleep(0.3)

    async def drawing(self):
        log, script = Path(self.dir, "log"), Path(self.dir, "draw.py")
        script.write_text("import os, sys, tty\ntty.setraw(0)\nwhile True:\n"
                          "    open(sys.argv[1], 'ab').write(os.read(0, 99))\n"
                          "    print(open(sys.argv[2], newline='').read(), end='', flush=True)\n")
        self.tmux("respawn-pane", "-k", "-t", "=agent:",
                  f"exec '{sys.executable}' {script} {log} {os.path.join(self.dir, 'shown')}")
        await asyncio.sleep(0.5)
        return log

    def mark(self):
        return self.tmux("show-options", "-pqv", "-t", "=agent:", "@sutando_typist")

    async def unmarked(self, seconds=30):
        for _ in range(seconds * 20):
            if not self.mark():
                return True
            await asyncio.sleep(0.05)
        return False

    EMPTY, HELD = ("─" * 40, "❯ ", "─" * 40, "  footer"), ("─" * 40, " Trust this?", " ❯ 1. Yes")

    async def test_a_clean_turn_is_settled_without_any_automated_send(self):
        await self.allowed(LOOK_S=0.5)
        log = await self.drawing()
        await self.drawn(*self.EMPTY)
        before = log.read_bytes()
        self.type("take")
        self.type("release")
        await self.told(A, ("on", None), ("off", "released"))
        self.assertTrue(await self.unmarked(8), self.tmux("capture-pane", "-p", "-t", "=agent:"))
        self.assertEqual(log.read_bytes(), before, "looking sends no key")

    async def test_a_dialog_that_closes_later_frees_the_pane(self):
        await self.allowed(LOOK_S=0.5)
        await self.drawing()
        await self.drawn(*self.HELD)
        self.type("take")
        self.type("release")
        await self.told(A, ("on", None), ("off", "released"))
        await asyncio.sleep(4)
        self.assertTrue(self.mark(), "held while the dialog shows")
        self.type("take", view=B)
        await self.told(B, ("on", None))  # looking holds no lock a person needs
        self.type("release", view=B)
        await self.told(B, ("on", None), ("off", "released"))
        await self.drawn(*self.EMPTY)
        self.assertTrue(await self.unmarked())

    async def test_looking_stops_with_the_worker_and_outlives_the_connection(self):
        await self.allowed(LOOK_S=0.5)
        await self.drawing()
        await self.drawn(*self.HELD)
        self.type("take")
        await self.told(A, ("on", None))
        self.relay.hang_up()
        await asyncio.wait_for(self.serving, 30)
        task = tv.LOOKS[self.session]
        self.assertFalse(task.done())
        await tv.stop_looking(self.session)
        self.assertTrue(task.cancelled())
        self.assertNotIn(self.session, tv.LOOKS)

    async def test_looking_is_slower_after_a_minute_and_ends_with_the_mark(self):
        waits, now = [], [0.0]

        async def sleep(seconds):
            waits.append(seconds)
            now[0] += seconds
        typist = unittest.mock.Mock()
        typist.look.side_effect = lambda: len(waits) == 22
        await tv.look(typist, sleep=sleep, clock=lambda: now[0])
        self.assertEqual((set(waits[:18]), set(waits[18:])), ({tv.LOOK_S}, {tv.LOOK_SLOW_S}))

    async def test_closing_the_view_ends_the_turn(self):
        await self.allowed()
        self.type("take")
        await self.told(A, ("on", None))
        self.relay.ask("close")
        await self.told(A, ("on", None), ("off", "ended"))
        self.assertEqual(self.lease(), "")

    async def test_the_connection_ending_ends_the_turn(self):
        await self.allowed()
        self.type("take")
        await self.told(A, ("on", None))
        self.relay.hang_up()
        await asyncio.wait_for(self.serving, 30)
        await self.lapsed()

    async def test_a_cancelled_connection_ends_the_turn(self):
        await self.allowed()
        self.type("take")
        await self.told(A, ("on", None))
        await self.stop()
        await self.lapsed()

    async def test_nothing_is_typed_while_the_setting_is_off(self):
        await self.allowed(on=False)
        self.assertEqual(self.ready(A), {"type": "ready", "view": A})
        self.type("take")
        self.type("text", "typed")
        self.type("key", "Enter")
        await self.told(A, ("off", "disabled"))
        self.type("take", view=B)
        await self.told(B, ("off", "disabled"))
        self.assertNotIn("typed", self.session.read())
        self.assertEqual(self.lease(), "")

    async def test_what_is_typed_is_not_logged(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            await self.allowed()
            self.type("take")
            self.type("text", "a-secret")
            self.type("text", "a-secret\r")
            await self.told(A, ("on", None), ("on", "refused"))
        self.assertIn("typing on", out.getvalue())
        self.assertNotIn("a-secret", out.getvalue())


class Files(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tv-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def token(self, text, mode=0o600):
        path = os.path.join(self.dir, "token")
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, mode)
        return path

    def test_the_address_is_the_relays_own_origin(self):
        self.assertEqual(tv.credential(self.token("https://relay.example/relay|s3cret\n")),
                         ("wss://relay.example/app/sutando/agent-terminal/host", "s3cret"))
        self.assertEqual(tv.credential(self.token("http://127.0.0.1:81/relay|s"))[0],
                         "ws://127.0.0.1:81/app/sutando/agent-terminal/host")

    def test_an_unusable_file_is_refused_without_quoting_it(self):
        for text, mode in (("http://relay.example/relay|s3cret", 0o600), ("https://relay.example|", 0o600),
                           ("s3cret", 0o600), ("", 0o600), ("https://relay.example/relay|s3cret", 0o644)):
            with self.assertRaises(ValueError) as raised:
                tv.credential(self.token(text, mode))
            self.assertNotIn("s3cret", str(raised.exception))
            os.unlink(os.path.join(self.dir, "token"))
        with self.assertRaises(ValueError):
            tv.credential(os.path.join(self.dir, "absent"))

    def settings(self, **values):
        env = {"TERMINAL_VIEW_ENABLED": "1", "TERMINAL_VIEW_SOCKET": "/s", **values}
        with unittest.mock.patch.dict(os.environ, env), contextlib.redirect_stderr(io.StringIO()):
            return tv.desired()

    def test_configured_sessions(self):
        named = json.dumps({"agent": "/t"})
        self.assertEqual(self.settings(TERMINAL_VIEW_SESSIONS=named), {("/s", "agent"): "/t"})
        self.assertEqual(self.settings(TERMINAL_VIEW_SESSIONS=named, TERMINAL_VIEW_ENABLED="0"), {})

    def test_unusable_settings_show_nothing(self):
        for named in ("", "{", "[]", '{"agent": "relative"}', '{"agent": 1}', '{"agent:0": "/t"}'):
            self.assertEqual(self.settings(TERMINAL_VIEW_SESSIONS=named), {}, named)


class Retrying(unittest.IsolatedAsyncioTestCase):
    def test_the_pace(self):
        for code in tv.REFUSED:
            self.assertEqual(tv.retry_after(code, 1), tv.REFUSED_S)
        self.assertLessEqual(tv.retry_after(1011, 1), 2)
        self.assertGreaterEqual(tv.retry_after(None, 50), tv.RETRY_MAX_S / 2)
        self.assertLessEqual(tv.retry_after(None, 50), tv.RETRY_MAX_S)

    def test_codes_are_read_from_a_close_and_from_a_refused_handshake(self):
        self.assertEqual(tv.close_code(SimpleNamespace(rcvd=SimpleNamespace(code=4409))), 4409)
        self.assertEqual(tv.close_code(SimpleNamespace(response=SimpleNamespace(status_code=403))), 403)
        self.assertIsNone(tv.close_code(OSError()))

    async def test_a_failed_connection_is_retried_and_logged_once(self):
        waits, out = [], io.StringIO()
        # On a slow machine asyncio's debug mode writes its own warning to the same stderr.
        asyncio.get_running_loop().slow_callback_duration = 60

        def connect(url, secret):
            raise OSError("s3cret in the message")

        async def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                raise asyncio.CancelledError

        session = tv.TerminalSession("/s", "agent")
        with unittest.mock.patch.object(tv, "credential", lambda path: ("wss://x", "s3cret")), \
                contextlib.redirect_stderr(out), self.assertRaises(asyncio.CancelledError):
            await tv.keep(session, "/t", connect=connect, sleep=sleep)
        self.assertEqual(out.getvalue(), "terminal-view: agent: not connected (OSError)\n")

    async def test_connections_follow_the_settings(self):
        one, two = ("/s", "one"), ("/s", "two")
        passes = [{one: "/a", two: "/b"}, {one: "/a", two: "/b"}, {one: "/c"}, {}]
        live, seen = set(), []

        async def hold(session, token_file):
            live.add((session.name, token_file))
            try:
                await asyncio.Event().wait()
            finally:
                live.remove((session.name, token_file))

        async def sleep(seconds):
            await asyncio.sleep(0)
            seen.append(set(live))
            if not passes:
                raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await tv.serve(wanted=lambda: passes.pop(0), hold=hold, sleep=sleep)
        both = {("one", "/a"), ("two", "/b")}
        self.assertEqual(seen, [both, both, {("one", "/c")}, set()])


@unittest.skipUnless(importlib.util.find_spec("websockets"), "websockets is not installed")
class Dialling(unittest.TestCase):
    def test_a_redirect_is_not_followed(self):
        async def look():
            refused = RuntimeError("302")
            return tv.dial("wss://relay.example/", "s").process_redirect(refused) is refused
        self.assertTrue(asyncio.run(look()))


class DiallingAsAsked(unittest.TestCase):
    """What the library is asked for, where it is not installed too."""

    def dial(self, **has):
        connect = type("connect", (), {"__init__": lambda self, *a, **k: setattr(self, "asked", (a, k)), **has})
        client = SimpleNamespace(connect=connect)
        with unittest.mock.patch.dict(sys.modules, {"websockets": SimpleNamespace(), "websockets.asyncio": SimpleNamespace(),
                                                    "websockets.asyncio.client": client}):
            return tv.dial("wss://relay.example/", "s3cret")

    def test_the_secret_goes_in_a_header_and_never_after_a_redirect(self):
        made = self.dial(process_redirect=lambda self, exc: "followed")
        self.assertEqual(made.asked, (("wss://relay.example/",), {
            "additional_headers": {"Authorization": "Bearer s3cret"}, "max_size": tv.MAX_FRAME}))
        self.assertEqual(made.process_redirect("302"), "302")

    def test_a_library_that_cannot_refuse_a_redirect_is_not_used(self):
        with self.assertRaisesRegex(RuntimeError, "14 or newer"):
            self.dial()


class Hosting(unittest.TestCase):
    def test_shipped_off_and_started_only_with_an_interpreter(self):
        manifest = json.loads((SKILL / "manifest.json").read_text())
        self.assertIs(manifest["enabled"], False)
        self.assertEqual((manifest["config"]["TERMINAL_VIEW_ENABLED"], manifest["config"]["TERMINAL_VIEW_PYTHON"]),
                         ("0", ""))
        sparrowd = load("sparrowd_for_terminal_view", REPO / "src" / "sparrowd.py")
        specs, skipped = sparrowd._skill_worker_specs()
        self.assertFalse([s for s in specs if s.name == "terminal-view"])
        self.assertTrue([w for w in skipped if "TERMINAL_VIEW_PYTHON" in w], skipped)
        with unittest.mock.patch.dict(os.environ, {"TERMINAL_VIEW_PYTHON": sys.executable}):
            specs, _ = sparrowd._skill_worker_specs()
        self.assertEqual([s.argv for s in specs if s.name == "terminal-view"], [[sys.executable, str(WORKER)]])


if __name__ == "__main__":
    sys.exit(unittest.main())
