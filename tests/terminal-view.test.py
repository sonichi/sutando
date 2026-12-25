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
import terminals as listing  # noqa: E402 - on the path the worker sets
import tmux_pane_keys as pane_keys  # noqa: E402

TMUX = tv.tmux_probe.tmux_binary()
HAVE_TMUX = shutil.which(TMUX) is not None
A, B = "a" * 32, "b" * 32


class Relay:
    """The relay's end of one connection."""

    def __init__(self):
        self.asked, self.frames = asyncio.Queue(), []
        self.output, self.changed = {}, asyncio.Condition()
        self.sends = 0

    def ask(self, kind, view=A, **more):
        self.asked.put_nowait(json.dumps({"type": kind, "view": view, **more}))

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
        return [f["type"] for f in self.frames if f.get("view") == view]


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
        self.serving = asyncio.create_task(tv.answer(self.relay, tv.Terminals([(self.session, None)])))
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
            held = asyncio.create_task(tv.keep(tv.Terminals([(self.session, None)]), path, connect=connect, sleep=sleep))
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
        [key] = [k for k in tv.LOOKS if k[:2] == self.session.key[:2]]
        task = tv.LOOKS[key]
        self.assertFalse(task.done())
        await tv.stop_looking(key)
        self.assertTrue(task.cancelled())
        self.assertNotIn(key, tv.LOOKS)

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


@unittest.skipUnless(HAVE_TMUX, "tmux is not installed")
class Several(unittest.IsolatedAsyncioTestCase):
    """Two terminals on one connection."""

    tmux, stop = Views.tmux, Views.stop
    type, states, told = TypingViews.type, TypingViews.states, TypingViews.told

    async def asyncSetUp(self):
        self.dir = tempfile.mkdtemp(prefix="tv-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.sock = os.path.join(self.dir, "s")
        self.addCleanup(self.tmux, "kill-server")
        for name, value in (("typing_allowed", lambda: True), ("LIST_S", 0.2), ("SIZE_S", 0.2)):
            patch = unittest.mock.patch.object(tv, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.first, self.second = (tv.TerminalSession(self.sock, n, tmux=TMUX) for n in ("secret-one", "secret-two"))
        for session, says in ((self.first, "in-one"), (self.second, "in-two")):
            self.run_one(session, says)
        self.terminals = tv.Terminals([(self.first, "Main"), (self.second, "Helper"),
                                       (tv.TerminalSession(self.sock, "not-yet", tmux=TMUX), "Later")])
        self.relay = Relay()
        self.serving = asyncio.create_task(tv.answer(self.relay, self.terminals))
        self.addAsyncCleanup(self.stop)
        await self.relay.until(lambda: self.lists())

    def run_one(self, session, says):
        self.assertEqual(session.start(["sh", "-c", f"echo {says}; exec cat"], cols=90, rows=20), "started")

    def lists(self):
        return [f["list"] for f in self.relay.frames if f["type"] == "terminals"]

    def ids(self):
        return {t["name"]: t["id"] for t in self.lists()[-1]}

    async def test_the_list_names_what_runs_now_by_random_ids(self):
        self.assertEqual([(t["name"], t["state"], "line" in t) for t in self.lists()[0]],
                         [("Main", "idle", False), ("Helper", "idle", False)])
        ids = self.ids()
        self.assertRegex(ids["Main"], r"^t-[0-9a-f]{16}$")
        self.assertNotIn("secret", json.dumps(self.relay.frames))
        self.run_one(tv.TerminalSession(self.sock, "not-yet", tmux=TMUX), "late")
        await self.relay.until(lambda: "Later" in self.ids())
        self.assertEqual({n: self.ids()[n] for n in ids}, ids, "the others keep theirs")

    async def test_a_session_that_ends_leaves_the_list_and_never_gives_its_id_to_the_next(self):
        old = self.ids()["Helper"]
        self.relay.ask("open", A, terminal=old)
        await self.relay.until(lambda: b"in-two" in self.relay.output.get(A, b""))
        self.second.stop()
        await self.relay.until(lambda: "exit" in self.relay.kinds() and "Helper" not in self.ids())
        self.run_one(self.second, "another-one")
        await self.relay.until(lambda: "Helper" in self.ids())
        self.assertNotEqual(self.ids()["Helper"], old)
        self.relay.ask("open", B, terminal=old)
        await self.relay.until(lambda: "exit" in self.relay.kinds(B))
        self.assertEqual((self.relay.kinds(B), self.relay.output.get(B)), (["exit"], None))

    async def test_a_view_shows_the_terminal_it_asked_for_and_says_which(self):
        ids = self.ids()
        self.relay.ask("open", A)
        self.relay.ask("open", B, terminal=ids["Helper"])
        await self.relay.until(lambda: self.relay.output.get(A) and self.relay.output.get(B))
        self.assertIn(b"in-one", self.relay.output[A])
        self.assertIn(b"in-two", self.relay.output[B])
        ready = {f["view"]: f for f in self.relay.frames if f["type"] == "ready"}
        self.assertEqual((ready[A]["terminal"], ready[B]["terminal"]), (ids["Main"], ids["Helper"]))

    async def test_an_id_that_is_not_in_the_list_opens_nothing(self):
        for n, asked in enumerate(("t-0000000000000000", "secret-two", "=secret-two", "$1", "", 7, None, ["x"], {"a": 1})):
            view = f"{n:032x}"
            self.relay.ask("open", view, terminal=asked)
            await self.relay.until(lambda: "exit" in self.relay.kinds(view))
            self.assertEqual((self.relay.kinds(view), self.relay.output.get(view)), (["exit"], None), asked)

    async def test_a_turn_in_one_terminal_leaves_the_other_alone(self):
        ids = self.ids()
        self.relay.ask("open", A, terminal=ids["Main"])
        self.relay.ask("open", B, terminal=ids["Helper"])
        await self.relay.until(lambda: self.relay.output.get(A) and self.relay.output.get(B))
        self.type("take")
        await self.told(A, ("on", None))
        self.assertEqual(self.send("secret-one"), pane_keys.BUSY)
        self.assertEqual(self.send("secret-two"), 0, "an automated line still goes there")
        self.type("take", view=B)
        await self.told(B, ("on", None))
        self.type("text", "for-one")
        self.type("text", "for-two", view=B)
        await self.relay.until(lambda: b"for-one" in self.relay.output[A] and b"for-two" in self.relay.output[B])
        self.assertNotIn("for-two", self.first.read())
        self.assertNotIn("for-one", self.second.read())
        self.type("release")
        await self.told(A, ("on", None), ("off", "released"))
        self.assertEqual(self.states(B), [("on", None)])
        self.assertEqual(self.send("secret-one"), pane_keys.BUSY, "text left unsent in it still holds")

    def send(self, name):
        return subprocess.run(pane_keys.argv(self.sock, f"={name}:", "-l", "robot", tmux=TMUX),
                              capture_output=True, timeout=30).returncode

    def nothing_of_the_other(self):
        self.assertNotIn(b"OTHER", b"".join(self.relay.output.values()))

    async def ended(self, view=A):
        await self.relay.until(lambda: "exit" in self.relay.kinds(view))
        await asyncio.sleep(0.3)
        self.nothing_of_the_other()

    def just_after_choosing(self, change):
        """Do `change` once a view has its session and before it shows it."""
        choose = self.terminals.open

        def chosen(*asked):
            found = choose(*asked)
            change()
            return found
        patch = unittest.mock.patch.object(self.terminals, "open", chosen)
        patch.start()
        self.addCleanup(patch.stop)

    async def test_a_session_replaced_between_choosing_and_opening_is_not_shown(self):
        def replace():
            self.first.stop()
            self.run_one(self.first, "OTHER")
        self.just_after_choosing(replace)
        self.relay.ask("open", A, terminal=self.ids()["Main"])
        await self.ended()
        self.assertEqual((self.relay.kinds(), self.relay.output), (["exit"], {}))

    async def test_a_new_server_on_the_same_socket_is_not_shown_or_typed_into(self):
        chosen, ids = self.terminals.open(self.ids()["Main"])[0], self.ids()

        def restart():
            self.tmux("kill-server")
            while self.tmux("list-sessions"):
                time.sleep(0.02)
            self.run_one(self.second, "OTHER-two")  # now holds the first session's own tmux id
            self.run_one(self.first, "OTHER-one")
        self.just_after_choosing(restart)
        self.relay.ask("open", A, terminal=ids["Main"])
        await self.ended()
        self.assertEqual((self.relay.kinds(), self.relay.output), (["exit"], {}))
        typist = chosen.typist()
        self.assertFalse(typist.take())
        self.assertFalse(typist.text("x"))
        for name in ("secret-one", "secret-two"):
            self.assertEqual(self.tmux("show-options", "-pqv", "-t", f"={name}:", pane_keys.TYPIST_OPTION), "")

    async def test_a_session_replaced_while_it_is_watched_ends_the_view(self):
        self.tmux("set-option", "-g", "detach-on-destroy", "on")
        for moves in ("on", "off"):  # with off, tmux moves a client of an ended session to another one
            with self.subTest(detach_on_destroy=moves):
                self.relay.output.clear()
                view = A if moves == "on" else B
                self.tmux("respawn-pane", "-k", "-t", "=secret-one:", "echo mine; exec cat")
                self.relay.ask("open", view, terminal=self.ids()["Main"])
                await self.relay.until(lambda: self.relay.output.get(view))
                self.tmux("set-option", "-g", "detach-on-destroy", moves)
                self.tmux("respawn-pane", "-k", "-t", "=secret-two:", "while :; do echo OTHER; sleep 0.01; done")
                old = self.ids()["Main"]
                self.first.stop()
                self.run_one(self.first, "OTHER-one")
                await self.ended(view)
                await self.relay.until(lambda: self.ids().get("Main") not in (None, old))
                self.tmux("clear-history", "-t", "=secret-one:")

    async def test_a_view_someone_moves_to_another_session_shows_none_of_it(self):
        self.tmux("respawn-pane", "-k", "-t", "=secret-one:", "while :; do echo mine; sleep 0.01; done")
        self.tmux("respawn-pane", "-k", "-t", "=secret-two:", "while :; do echo OTHER; sleep 0.01; done")
        for there_and_back, view in ((False, A), (True, B)):
            self.relay.ask("open", view, terminal=self.ids()["Main"])
            await self.relay.until(lambda: b"mine" in self.relay.output.get(view, b""))
            client = self.tmux("list-clients", "-F", "#{client_name}")
            switch = ["switch-client", "-c", client, "-t", "=secret-two"]
            self.tmux(*switch, *([";", "run-shell", "sleep 0.03", ";", *switch[:-1], "=secret-one"] if there_and_back else []))
            await self.ended(view)

    async def test_a_view_ends_when_its_session_cannot_be_confirmed(self):
        shim, trouble = Path(self.dir, "tmux"), Path(self.dir, "trouble")
        shim.write_text(f'#!/bin/sh\ncase "$*" in *list-clients*) [ -e {trouble} ] && . {trouble};; esac\nexec "{TMUX}" "$@"\n')
        shim.chmod(0o755)
        self.terminals._sessions = [(tv.TerminalSession(self.sock, "secret-one", tmux=str(shim)), "Main")]
        self.terminals._known.clear()
        for n, (does, limit) in enumerate((("exit 1", {}), ("exit 0", {}), ("echo nonsense; exit 0", {}),
                                           ("exec sleep 30", {"CONFIRM_S": 0.5}))):
            with self.subTest(does=does), unittest.mock.patch.multiple(tv, create=True, **{"CONFIRM_S": 0.5, **limit}):
                trouble.unlink(missing_ok=True)
                view = f"{n:032x}"
                self.tmux("respawn-pane", "-k", "-t", "=secret-one:", "while :; do echo mine; sleep 0.01; done")
                self.relay.ask("open", view)
                await self.relay.until(lambda: b"mine" in self.relay.output.get(view, b""))
                trouble.write_text(does)
                await asyncio.sleep(0.2)  # what was confirmed before
                sent = len(self.relay.output[view])
                await self.relay.until(lambda: "exit" in self.relay.kinds(view))
                self.assertEqual(len(self.relay.output[view]), sent)

    async def test_a_tmux_that_stops_answering_ends_the_view_quietly_and_its_turn(self):
        shim, trouble = Path(self.dir, "tmux"), Path(self.dir, "trouble")
        shim.write_text(f'#!/bin/sh\ncase "$*" in *attach-session*) ;; *) [ -e {trouble} ] && exec sleep 30;; esac\n'
                        f'exec "{TMUX}" "$@"\n')
        shim.chmod(0o755)
        self.terminals._sessions = [(tv.TerminalSession(self.sock, "secret-one", tmux=str(shim)), "Main")]
        self.terminals._known.clear()
        cases = [(draws, held) for draws in (True, False) for held in (False, True)]
        for n, (draws, held) in enumerate(cases):
            with self.subTest(draws=draws, held=held), unittest.mock.patch.multiple(tv, CONFIRM_S=0.5, PROBE_S=0.5):
                trouble.unlink(missing_ok=True)
                view = f"{n:032x}"
                self.tmux("respawn-pane", "-k", "-t", "=secret-one:",
                          "exec yes mine" if draws else "echo mine; exec cat")
                self.relay.ask("open", view)
                await self.relay.until(lambda: b"mine" in self.relay.output.get(view, b""))
                if held:
                    self.type("take", view=view)
                    await self.told(view, ("on", None))
                trouble.write_text("")
                await asyncio.sleep(0.3)  # what was asked before
                sent, began = len(self.relay.output[view]), time.monotonic()
                await self.relay.until(lambda: "exit" in self.relay.kinds(view))
                # One look at the size may be on its way, and then the limit.
                self.assertLess(time.monotonic() - began, tv.SIZE_S + tv.CONFIRM_S + 1.5)
                self.assertEqual(len(self.relay.output[view]), sent, "nothing is sent while it does not answer")
                if held:
                    await self.told(view, ("on", None), ("off", "ended"))
                    self.type("text", "typed-late", view=view)
                    await asyncio.sleep(0.3)
                    trouble.unlink()
                    self.assertNotIn("typed-late", self.first.read())

    async def test_nothing_is_said_before_the_session_is_confirmed(self):
        with unittest.mock.patch.object(tv, "CONFIRM_S", 0.5, create=True), \
                unittest.mock.patch.object(tv.TerminalSession, "shown_by", return_value=None, create=True):
            self.relay.ask("open", A)
            await self.ended()
        self.assertEqual((self.relay.kinds(), self.relay.output), (["exit"], {}))

    async def test_an_answer_that_takes_too_long_is_cut_short_and_refused_when_late(self):
        given = []

        def slow(session, pid, timeout=2):
            given.append(timeout)
            time.sleep(timeout + 0.15)  # past what it was given, and then a yes
            return True
        with unittest.mock.patch.object(tv, "CONFIRM_S", 0.5), unittest.mock.patch.object(tv.TerminalSession, "shown_by", slow):
            began = time.monotonic()
            self.relay.ask("open", A)
            await asyncio.sleep(0.4)
            waiting = (self.relay.kinds(), dict(self.relay.output))
            await self.relay.until(lambda: self.relay.kinds())
            took = time.monotonic() - began
        self.assertEqual(waiting, ([], {}), "nothing while it is not confirmed")
        self.assertEqual((self.relay.kinds(), self.relay.output), (["exit"], {}), "a late yes shows nothing")
        self.assertLess(took, 1.5)
        self.assertTrue(given and max(given) <= 0.5, given)

    async def test_a_server_that_does_not_answer_keeps_the_ids(self):
        ids = self.ids()
        with unittest.mock.patch.object(listing, "live", return_value=None):
            self.assertIsNone(self.terminals.list())
            self.assertIsNone(self.terminals.open(ids["Main"]))
        self.assertEqual(self.terminals.open(ids["Main"])[1], ids["Main"])

    async def test_nothing_is_listed_while_nothing_runs_and_a_failure_is_not_the_views(self):
        self.tmux("kill-server")
        await asyncio.sleep(0.3)
        self.assertEqual(self.terminals.list(), [])
        relay = Relay()
        with contextlib.redirect_stderr(io.StringIO()) as out, \
                unittest.mock.patch.object(self.terminals, "list", side_effect=RuntimeError("a-secret")):
            told = asyncio.create_task(tv.tell_list(relay, self.terminals))
            await asyncio.sleep(0.3)
            told.cancel()
        self.assertEqual(relay.frames, [])
        self.assertIn("RuntimeError", out.getvalue())
        self.assertNotIn("a-secret", out.getvalue())


@unittest.skipUnless(HAVE_TMUX, "tmux is not installed")
class Following(unittest.IsolatedAsyncioTestCase):
    """One connection whose list follows the pool's records."""

    tmux, stop, run_one = Views.tmux, Views.stop, Several.run_one
    lists, ids = Several.lists, Several.ids
    type, states, told = TypingViews.type, TypingViews.states, TypingViews.told

    async def asyncSetUp(self):
        self.dir = tempfile.mkdtemp(prefix="tv-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.sock, self.ws = os.path.join(self.dir, "s"), Path(self.dir, "ws")
        self.addCleanup(self.tmux, "kill-server")
        self.typing = False
        for name, value in (("typing_allowed", lambda: self.typing), ("LIST_S", 0.1), ("SIZE_S", 0.2)):
            patch = unittest.mock.patch.object(tv, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.logged, self.workers = [], {}
        self.connections()
        self.run_one(self.session("agent"), "in-agent")

    def session(self, name):
        return tv.TerminalSession(self.sock, name, tmux=TMUX)

    def write(self, path, value):
        path = self.ws / "state" / path
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(path.name + ".part")
        part.write_text(value if isinstance(value, str) else json.dumps(value))
        part.replace(path)

    def connections(self, *own):
        self.write("connections.json", {"schema_version": 1, "connections": [
            {"server": "relay.example", "instance": f"w-{wid}", "gateway_url": "https://relay.example/relay",
             "token_ref": f"ref-{wid}", "primary": False, "verified": True, "server_source": "gateway",
             "added_by": "agent_link", "added_at": "2026-01-01T00:00:00Z", "agent_mxid": f"@{wid}:relay.example",
             "worker": wid} for wid in own]})

    def roster(self):
        self.write("roster.json", {"version": 1, "workers": self.workers, "bindings": {}})

    def run_of(self, wid, socket=None, **more):
        self.write(f"workers/{wid}/incarnations.json", {"incarnations": [
            {"incarnation_id": "i", "ended_at": None, **more,
             "tmux": {"socket": socket or self.sock, "session_name": f"sutando-worker-{wid}"}}]})

    def add(self, wid, label, **row):
        self.run_one(self.session(f"sutando-worker-{wid}"), f"in-{wid}")
        self.run_of(wid)
        self.workers[wid] = {"state": "live", "label": label, **row}
        self.roster()

    def retire(self, wid, kill=True):
        self.workers[wid]["state"] = "retired"
        self.roster()
        if kill:
            self.session(f"sutando-worker-{wid}").stop()

    def pool(self, named=("agent",), own_agents=False):
        return listing.Pool(self.ws, named, own_agents, self.logged.append)

    def terminals(self, *first, **how):
        return tv.Terminals([(self.session("agent"), "Main"), *first], self.pool(**how))

    async def connect(self, terminals=None):
        self.relay = Relay()
        self.serving = asyncio.create_task(tv.answer(self.relay, terminals or self.terminals()))
        self.addAsyncCleanup(self.stop)
        await self.relay.until(lambda: self.lists())

    async def named(self, *names):
        await self.relay.until(lambda: [t["name"] for t in self.lists()[-1]] == list(names))

    def shown(self, terminals):
        return [t["name"] for t in terminals.list()]

    async def test_workers_come_go_and_are_renamed_while_connected(self):
        await self.connect()
        await self.named("Main")
        self.add("zz", "Writer")
        await self.named("Main", "Writer")
        self.add("aa", "Reviewer")
        await self.named("Main", "Writer", "Reviewer")
        ids = self.ids()
        self.relay.ask("open", A, terminal=ids["Reviewer"])
        await self.relay.until(lambda: b"in-aa" in self.relay.output.get(A, b""))
        self.workers["zz"]["display_label"] = " Edi\u202etor\x1b "
        self.roster()
        await self.named("Main", "Editor", "Reviewer")
        self.assertEqual(self.ids()["Editor"], ids["Writer"], "a new name is still the same terminal")
        self.retire("zz")
        await self.named("Main", "Reviewer")
        self.assertEqual(self.ids(), {"Main": ids["Main"], "Reviewer": ids["Reviewer"]})
        self.assertEqual(self.relay.kinds(), ["ready", "size"], "the open view went on")
        self.assertNotIn("sutando-worker", json.dumps(self.relay.frames))

    async def test_a_retired_workers_id_opens_nothing_even_when_its_name_is_used_again(self):
        self.add("one", "Helper")
        await self.connect()
        await self.named("Main", "Helper")
        old = self.ids()["Helper"]
        self.retire("one", kill=False)
        await self.named("Main")
        self.relay.ask("open", A, terminal=old)
        await self.relay.until(lambda: "exit" in self.relay.kinds())
        self.add("two", "Helper")
        await self.named("Main", "Helper")
        self.relay.ask("open", B, terminal=old)
        await self.relay.until(lambda: "exit" in self.relay.kinds(B))
        self.assertEqual((self.relay.kinds(), self.relay.kinds(B), self.relay.output), (["exit"], ["exit"], {}))
        self.workers["one"]["state"] = "live"
        self.roster()
        await self.named("Main", "Helper", "Helper")
        self.assertNotIn(old, [t["id"] for t in self.lists()[-1]], "nor when the same worker is back")

    async def test_an_unreadable_roster_shows_no_workers(self):
        self.add("one", "Helper")
        terminals = self.terminals()
        before = terminals.list()
        for broken in ('{"workers": {"one": {"st', "", "[]", "{}", '{"workers": []}', '{"workers": null}'):
            self.write("roster.json", broken)
            self.assertEqual(self.shown(terminals), ["Main"], broken)
        self.assertEqual(self.logged, ["roster.json cannot be read; its workers are not shown"])
        self.assertIsNone(terminals.open(before[1]["id"]))
        self.assertEqual(terminals.open(before[0]["id"])[1], before[0]["id"], "the agent's own is not the pool's")
        self.add("two", "Second")
        self.assertEqual(self.shown(terminals), ["Main", "Helper", "Second"])
        self.assertNotIn(before[1]["id"], [t["id"] for t in terminals.list()])
        self.write("roster.json", "{")
        terminals.list()
        self.assertEqual(len(self.logged), 2, "said again after it could be read")
        self.write("roster.json", {"workers": {}})
        self.assertEqual(self.shown(terminals), ["Main"])
        with unittest.mock.patch.object(listing.worker_terminals, "read", side_effect=RuntimeError("a-secret")):
            self.assertEqual(self.shown(terminals), ["Main"])
        self.assertEqual(self.logged[2:], ["the pool's records could not be read (RuntimeError); its workers are not shown"])

    async def test_one_workers_unreadable_run_leaves_only_that_worker_out(self):
        self.add("one", "Helper")
        terminals = self.terminals()
        self.assertEqual(self.shown(terminals), ["Main", "Helper"])
        self.write("workers/one/incarnations.json", "{")
        self.add("two", "Second")
        self.write("workers/two/incarnations.json", "{")
        self.add("three", "Third")
        self.assertEqual(self.shown(terminals), ["Main", "Third"])
        self.run_of("one")
        self.assertEqual(self.shown(terminals), ["Main", "Helper", "Third"])

    def lease(self, wid):
        value = self.tmux("show-options", "-pqv", "-t", f"=sutando-worker-{wid}:", "@sutando_typist")
        return value if value and int(value.split(":")[1]) > time.time() else ""

    async def watching(self, **how):
        """Views A of worker `one`, which holds its keyboard, and B of the agent's own session."""
        self.typing = True
        self.add("one", "Helper")
        await self.connect(self.terminals(**how))
        await self.named("Main", "Helper")
        self.relay.ask("open", A, terminal=self.ids()["Helper"])
        self.relay.ask("open", B, terminal=self.ids()["Main"])
        await self.relay.until(lambda: self.relay.output.get(A) and self.relay.output.get(B))
        self.type("take")
        await self.told(A, ("on", None))
        self.assertTrue(self.lease("one"))

    async def gone(self):
        """The worker's view ended and gave its keyboard back, though its session runs on; the agent's went on."""
        async with self.relay.changed:
            await asyncio.wait_for(self.relay.changed.wait_for(lambda: "exit" in self.relay.kinds()), 5)
        self.assertEqual(self.states(), [("on", None), ("off", "ended")])
        self.assertEqual(self.lease("one"), "")
        self.assertIs(self.session("sutando-worker-one").status(), True)
        sent = len(self.relay.output[A])
        self.type("text", "typed-late")
        self.tmux("send-keys", "-t", "=sutando-worker-one:", "drawn-late", "Enter")
        self.tmux("send-keys", "-t", "=agent:", "still-here", "Enter")
        await self.relay.until(lambda: b"still-here" in self.relay.output[B])
        self.assertEqual(len(self.relay.output[A]), sent, "nothing more of it is sent")
        self.assertNotIn("typed-late", self.session("sutando-worker-one").read())
        self.assertEqual((self.relay.kinds(B), self.states()[-1]), (["ready", "size"], ("off", "ended")))

    async def test_a_worker_that_leaves_the_pool_while_watched_ends_its_view_and_its_turn(self):
        await self.watching()
        self.retire("one", kill=False)
        await self.gone()
        await self.named("Main")

    async def test_a_worker_that_gets_an_agent_of_its_own_while_watched_ends_its_view_and_its_turn(self):
        await self.watching()
        self.connections("one")
        await self.gone()

    async def test_an_unreadable_record_ends_the_view_of_a_worker_and_its_turn(self):
        for path in ("roster.json", "workers/one/incarnations.json", "connections.json"):
            with self.subTest(path=path):
                await self.watching()
                self.write(path, "{")
                await self.gone()
                await self.stop()
                for name in ("agent", "sutando-worker-one"):
                    self.session(name).stop()
                self.connections()
                self.run_one(self.session("agent"), "in-agent")

    async def test_a_worker_asked_for_with_its_own_agent_is_watched_on_whatever_connections_says(self):
        await self.watching(own_agents=True)
        self.connections("one")
        self.write("connections.json", "{")
        await asyncio.sleep(0.6)
        self.assertEqual(("exit" in self.relay.kinds(), self.states()), (False, [("on", None)]))

    async def test_without_a_pool_only_the_configured_sessions_are_listed(self):
        terminals = self.terminals()
        self.assertEqual(self.shown(terminals), ["Main"])
        self.add("one", "Helper")
        self.assertEqual(self.shown(terminals), ["Main", "Helper"])
        (self.ws / "state" / "roster.json").unlink()
        self.assertEqual((self.shown(terminals), self.logged), (["Main"], []))

    async def test_a_worker_with_an_agent_of_its_own_is_shown_only_when_asked_for(self):
        self.add("one", "Helper")
        self.add("two", "Own")
        self.connections("two")
        terminals, every = self.terminals(), self.terminals(own_agents=True)
        self.assertEqual(self.shown(terminals), ["Main", "Helper"])
        self.assertEqual(self.logged, ['not shown: 1 with an agent of their own; "workers": "all" shows them'])
        self.assertEqual(self.shown(every), ["Main", "Helper", "Own"])
        self.write("connections.json", "{")
        self.add("three", "New")
        self.assertEqual(self.shown(terminals), ["Main"], "whose agent any of them is cannot be told")
        self.assertEqual(self.shown(every), ["Main", "Helper", "Own", "New"])
        # Named in the setting, it is shown as written there.
        by_hand = self.terminals((self.session("sutando-worker-two"), "By hand"), named=("agent", "sutando-worker-two"),
                                 own_agents=True)
        self.assertEqual(self.shown(by_hand), ["Main", "By hand", "Helper", "New"])

    async def test_what_is_not_a_workers_terminal_here_is_left_out(self):
        for wid in ("ended", "elsewhere", "seat", "claude", "norun", "noname"):
            self.add(wid, wid if wid == "noname" else wid.title(), runtime="codex" if wid == "seat" else "claude")
        self.run_of("ended", ended_at="2026-01-01T00:00:00Z")
        self.run_of("elsewhere", socket=self.sock + "2")
        for wid in ("seat", "claude"):
            self.write(f"codex-seat/sutando-worker-{wid}/host.json", {})
        (self.ws / "state/workers/norun/incarnations.json").unlink()
        self.assertEqual(self.shown(self.terminals()), ["Main", "Claude", "Worker"])
        self.assertEqual(self.logged, [])

    async def test_at_most_sixteen_and_the_newest_wait(self):
        for n in range(listing.MAX_TERMINALS + 1):
            self.add(f"w{n}", f"W{n}")
        terminals = self.terminals()
        self.assertEqual(self.shown(terminals), ["Main", *(f"W{n}" for n in range(15))])
        self.assertEqual(self.shown(terminals)[-1], "W14")
        self.assertEqual(len(self.logged), 1)
        self.retire("w3")
        self.assertEqual(self.shown(terminals)[-1], "W15")

    async def test_the_setting_reaches_the_pool_and_nothing_does_without_it(self):
        self.add("one", "Helper")
        self.add("two", "Own")
        self.connections("two")
        wants = {None: ["Main"], False: ["Main"], True: ["Main", "Helper"], "all": ["Main", "Helper", "Own"]}
        for workers, want in wants.items():
            entry = {"token": "/t", "name": "Main", **({} if workers is None else {"workers": workers})}
            env = {"TERMINAL_VIEW_ENABLED": "1", "TERMINAL_VIEW_SOCKET": self.sock,
                   "TERMINAL_VIEW_SESSIONS": json.dumps({"agent": entry})}
            seen = []

            async def hold(terminals, token_file):
                seen.append(self.shown(terminals))

            async def sleep(seconds):
                await asyncio.sleep(0.01)
                raise asyncio.CancelledError
            with unittest.mock.patch.dict(os.environ, env), contextlib.redirect_stderr(io.StringIO()), \
                    unittest.mock.patch.object(tv, "resolve_workspace", lambda migrate: self.ws, create=True), \
                    self.assertRaises(asyncio.CancelledError):
                await tv.serve(hold=hold, sleep=sleep)
            self.assertEqual(seen, [want], workers)


class Saying(unittest.TestCase):
    """What the list says about a screen."""

    RULE = "─" * 30

    def claude(self, *above, box="❯ ", below="  ⏵⏵ bypass permissions on (shift+tab to cycle)"):
        return "\n".join([*above, self.RULE, box, self.RULE, below])

    def test_a_state_only_when_it_is_certain(self):
        ask = " ❯ 1. Yes\n   2. No\n\n Esc to cancel · Tab to amend"
        for want, screen in (
                (("idle", ""), self.claude()), (("idle", ""), self.claude(box="❯ half typed")),
                (("working", ""), self.claude("✻ Thinking… (12s · ↓ 1.2k tokens · esc to interrupt)")),
                (("needs", "Waiting for a choice"), "● Bash(rm -rf /secret/path)\n\n Do you want to proceed?\n" + ask),
                (("idle", ""), "$ ls\nsecret"), (("idle", ""), ""),
                (("idle", ""), "Press Enter to continue"), (("idle", ""), " Something new?\n Enter to confirm")):
            self.assertEqual(listing.doing(screen), want, screen)

    def test_the_line_is_one_of_our_own_phrases(self):
        for phrase in listing.NEEDS.values():
            self.assertEqual(phrase, tv.clean(phrase, 80))

    def test_a_name_is_cleaned(self):
        for text, want in (("  A\tb \n c ", "A b c"), ("a\u202eb\u200d\u2066c\x1b[31m", "abc[31m"), ("a\u00a0\u3000b", "a b"),
                           ("\u3164\u2800\u034f", ""), ("x" * 50, "x" * 40), ("Zoë 世界", "Zoë 世界"), ("y" * 39 + " z", "y" * 39)):
            self.assertEqual(tv.clean(text), want)
            self.assertTrue(tv.clean(text).isprintable())

    def test_an_unchanged_screen_is_read_once(self):
        one = tv.TerminalSession("/s", "one")
        shown = tv.Terminals([(one, "One")])
        with unittest.mock.patch.object(listing, "live", return_value={"one": one.pinned("$1", "9", "1", "9")}), \
                unittest.mock.patch.object(listing, "screens", side_effect=[["a"], ["a"], ["b"], None]), \
                unittest.mock.patch.object(listing, "doing", return_value=("needs", "x")) as doing:
            said = [shown.list()[0] for _ in range(4)]
        self.assertEqual(doing.call_count, 2)
        self.assertEqual([(t["state"], t.get("line")) for t in said], [("needs", "x")] * 3 + [("idle", None)])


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
        self.assertEqual(self.settings(TERMINAL_VIEW_SESSIONS=named), {("/s", "/t"): (("agent", None),)})
        self.assertEqual(self.settings(TERMINAL_VIEW_SESSIONS=named, TERMINAL_VIEW_ENABLED="0"), {})

    def test_sessions_that_share_a_token_file_are_one_connections_terminals(self):
        named = {"one": {"token": "/t", "name": " Main\u200b "}, "alone": "/u", "two": {"token": "/t"}, "three": "/t",
                 "named": {"token": "/v", "name": "Just me"}}
        self.assertEqual(self.settings(TERMINAL_VIEW_SESSIONS=json.dumps(named)), {
            ("/s", "/t"): (("one", "Main"), ("two", "Terminal 2"), ("three", "Terminal 3")),
            ("/s", "/u"): (("alone", None),), ("/s", "/v"): (("named", "Just me"),)})
        many = json.dumps({f"s{n}": {"token": "/t", "name": "x"} for n in range(20)})
        self.assertEqual(len(self.settings(TERMINAL_VIEW_SESSIONS=many)[("/s", "/t")]), listing.MAX_TERMINALS)

    def test_following_the_pool_is_part_of_the_setting(self):
        named = {"one": {"token": "/t", "name": "Main", "workers": True}, "two": "/u"}
        want = {("/s", "/t"): (("one", "Main"), (None, (("one", "two"), False))), ("/s", "/u"): (("two", None),)}
        self.assertEqual(self.settings(TERMINAL_VIEW_SESSIONS=json.dumps(named)), want)
        named["two"] = {"token": "/t", "workers": "all"}
        self.assertEqual(self.settings(TERMINAL_VIEW_SESSIONS=json.dumps(named))[("/s", "/t")][-1],
                         (None, (("one", "two"), True)))
        for bad in (1, None, "yes", "", ["all"]):
            named["one"]["workers"] = bad
            self.assertEqual(self.settings(TERMINAL_VIEW_SESSIONS=json.dumps(named)), {}, bad)

    def test_unusable_settings_show_nothing(self):
        for named in ("", "{", "[]", '{"agent": "relative"}', '{"agent": 1}', '{"agent": {"name": "x"}}', '{"agent": {"token": "/t", "name": 1}}',
                      '{"agent:0": "/t"}'):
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

        terminals = tv.Terminals([(tv.TerminalSession("/s", "agent"), None)])
        with unittest.mock.patch.object(tv, "credential", lambda path: ("wss://x", "s3cret")), \
                contextlib.redirect_stderr(out), self.assertRaises(asyncio.CancelledError):
            await tv.keep(terminals, "/t", connect=connect, sleep=sleep)
        self.assertEqual(out.getvalue(), "terminal-view: agent: not connected (OSError)\n")

    async def test_connections_follow_the_settings(self):
        one, two = (("one", None),), (("two", "Two"), ("three", "Three"))
        passes = [{("/s", "/a"): one, ("/s", "/b"): two}] * 2 + [{("/s", "/c"): one}, {}]
        live, seen = set(), []

        async def hold(terminals, token_file):
            live.add((terminals.label, token_file))
            try:
                await asyncio.Event().wait()
            finally:
                live.remove((terminals.label, token_file))

        async def sleep(seconds):
            await asyncio.sleep(0)
            seen.append(set(live))
            if not passes:
                raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await tv.serve(wanted=lambda: passes.pop(0), hold=hold, sleep=sleep)
        both = {("one", "/a"), ("two, three", "/b")}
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
