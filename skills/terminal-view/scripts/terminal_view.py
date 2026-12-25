#!/usr/bin/env python3
"""terminal-view: shows an agent's terminal to its owner on another device, who may also type into it.

One outbound connection per agent credential, to that agent's relay. Several sessions may share one: the
relay is then sent a list of them and names the one to show by its id (terminals.py). The relay asks for a view; a read-only tmux client is attached on a private pty and its output is sent. While
TERMINAL_VIEW_TYPING is off nothing the relay sends reaches a terminal. While it is on, one view at a
time may take the keyboard, and only runs of printable text and the keys `pane_typist` names get in.
With the agent-glance skill on, the same connection carries its events and the owner's answers (glances.py).

sparrowd runs it as the manifest's supervised_worker. While TERMINAL_VIEW_ENABLED is off it connects
to nothing and keeps waiting, so the supervisor never restarts it in a loop.
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import pty
import random
import signal
import struct
import subprocess
import sys
import termios
import time
import urllib.parse
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(SKILL_DIR / "scripts"))
for _d in ("shared", "src"):
    sys.path.insert(0, str(_REPO / _d))

import skill_config
import tmux_probe
from bounded_file_read import read_private
from gateway_credential_sources import gateway_url_problem, raw_token_line
from glances import Glances
from pane_typist import RENEW_S
from terminal_session import TerminalSession
from terminals import FIRST, MAX_TERMINALS, Pool, Terminals, clean
from workspace_default import resolve_workspace

MANIFEST = SKILL_DIR / "manifest.json"
HOST_PATH = "/app/sutando/agent-terminal/host"
MAX_VIEWS = 4
MAX_FRAME = 64 * 1024
# A busy terminal is sent as one batch per PACE_S; tmux skips what a slower reader missed.
BATCH, SETTLE_S, PACE_S = 4 * 1024, 0.005, 0.05
# How long a view waits, sending nothing, for tmux to say which session its client is on, and one asking of it.
CONFIRM_S, PROBE_S = 5.0, 2.0
CONFIG_S, SIZE_S, CREDENTIAL_S, LIST_S = 30.0, 2.0, 5.0, 2.0
RETRY_MIN_S, RETRY_MAX_S, REFUSED_S = 1.0, 60.0, 300.0
SETTLED_S = 60.0
IDLE_S = 300.0
# After a turn: how often to look whether its input line is clear, for the first LOOK_FAST_S and then.
LOOK_S, LOOK_SLOW_S, LOOK_FAST_S = 3.5, 30.0, 60.0
# Replaced by another connection, credential refused, or no such feature there: asking again soon won't help.
REFUSED = (4409, 4401, 4404, 401, 403, 404)
LOCAL = ("localhost", "127.0.0.1", "::1")


def log(text: str) -> None:
    print(f"terminal-view: {text}", file=sys.stderr, flush=True)


def desired() -> "dict[tuple[str, str], tuple[tuple, ...]]":
    """{(tmux socket, token file): ((session, the name to show), ...)} to serve now; {} while off or not readable.
    A last (None, (every session the setting names, bool)) means: and the pool's other workers, those with an
    agent of their own only if the bool is true."""
    if not skill_config.enabled("TERMINAL_VIEW_ENABLED", MANIFEST):
        return {}
    socket = skill_config.config_value("TERMINAL_VIEW_SOCKET", MANIFEST)
    try:
        named = json.loads(skill_config.config_value("TERMINAL_VIEW_SESSIONS", MANIFEST) or "{}")
        if not socket or not isinstance(named, dict):
            raise ValueError
        groups: "dict[tuple[str, str], list]" = {}
        following: "dict[tuple[str, str], bool]" = {}
        for name, value in named.items():
            TerminalSession(socket, name)
            path, shown = (value.get("token"), value.get("name", "")) if isinstance(value, dict) else (value, None)
            if not isinstance(path, str) or not os.path.isabs(os.path.expanduser(path)) or not isinstance(
                    shown, (str, type(None))):
                raise ValueError
            key = (socket, os.path.expanduser(path))
            groups.setdefault(key, []).append((name, shown))
            follow = value.get("workers", False) if isinstance(value, dict) else False
            if not (isinstance(follow, bool) or follow == "all"):
                raise ValueError
            if follow:
                following[key] = following.get(key, False) or follow == "all"
    except ValueError:
        log("TERMINAL_VIEW_SOCKET or TERMINAL_VIEW_SESSIONS is not usable; showing nothing")
        return {}
    out = {}
    for key, entries in groups.items():
        if len(entries) > MAX_TERMINALS:
            log(f"only the first {MAX_TERMINALS} sessions that share a token file are shown")
        # A session named the first way, alone on its credential, is shown without a list.
        alone = entries[0][1] is None and len(entries) == 1
        out[key] = tuple((name, None if alone else clean(shown or "") or f"Terminal {n}")
                         for n, (name, shown) in enumerate(entries[:MAX_TERMINALS], 1))
        if key in following:
            out[key] += ((None, (tuple(named), following[key])),)
    return out


def typing_allowed() -> bool:
    return skill_config.enabled("TERMINAL_VIEW_TYPING", MANIFEST)


def credential(path: str) -> "tuple[str, str]":
    """(websocket URL, secret) from a token file; ValueError says why not, without the content."""
    text, reason = read_private(path)
    if text is None:
        raise ValueError(f"token file: {reason or 'missing'}")
    relay, secret = raw_token_line(text)
    problem = gateway_url_problem(relay)
    if problem or not secret:
        raise ValueError(f"token file: the relay {problem}" if problem else "token file: no secret")
    parts = urllib.parse.urlsplit(relay)
    if parts.scheme.lower() != "https" and parts.hostname not in LOCAL:
        raise ValueError("token file: the relay is not https")
    scheme = "wss" if parts.scheme.lower() == "https" else "ws"
    return f"{scheme}://{parts.netloc}{HOST_PATH}", secret


def dial(url: str, secret: str):
    """The connection, as an async context manager. The secret never follows a redirect."""
    from websockets.asyncio.client import connect
    if not hasattr(connect, "process_redirect"):
        raise RuntimeError("websockets 14 or newer is needed")

    class Direct(connect):
        def process_redirect(self, exc):
            return exc

    return Direct(url, additional_headers={"Authorization": f"Bearer {secret}"}, max_size=MAX_FRAME)


def close_code(exc: BaseException) -> "int | None":
    """The relay's close code, or the HTTP status it refused the handshake with."""
    code = getattr(getattr(exc, "rcvd", None), "code", None)
    return code or getattr(getattr(exc, "response", None), "status_code", None)


def retry_after(code: "int | None", failures: int) -> float:
    if code in REFUSED:
        return REFUSED_S
    top = min(RETRY_MAX_S, RETRY_MIN_S * 2 ** min(failures, 10))
    return random.uniform(top / 2, top)


def _set_size(fd: int, size: "tuple[int, int]") -> None:
    cols, rows = size
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _client_env() -> "dict[str, str]":
    # The tmux client needs none of this process's credentials.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "TMPDIR") if k in os.environ}
    return {**env, "TERM": "xterm-256color", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}


async def _readable(fd: int) -> None:
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    loop.add_reader(fd, lambda: ready.done() or ready.set_result(None))
    try:
        await ready
    finally:
        loop.remove_reader(fd)


def _read(fd: int) -> bytes:
    try:
        return os.read(fd, BATCH)
    except OSError:  # Linux reports a finished client this way, macOS as empty
        return b""


async def _batch(fd: int) -> bytes:
    """What the client has printed, up to about BATCH; empty once it has ended."""
    await _readable(fd)
    data = _read(fd)
    while data and len(data) < BATCH:
        try:
            await asyncio.wait_for(_readable(fd), SETTLE_S)
        except asyncio.TimeoutError:
            break
        more = _read(fd)
        if not more:
            break
        data += more
    return data


async def show(ws, session: TerminalSession, view: str, terminal: "str | None" = None) -> None:
    """One view of one running session, from attach to that session's end; cancelled when the viewer leaves.
    `terminal` is its id, for a viewer that chooses from a list. Whatever the client drew is sent only once tmux
    has said, after it was read, that the client is on that session and was never on another."""

    async def tell(kind: str, **more) -> None:
        await ws.send(json.dumps({"type": kind, "view": view, **more}))

    size = await asyncio.to_thread(session.client_size)
    if size is None:
        await tell("exit")
        return
    master, slave = pty.openpty()
    client = None
    try:
        try:
            _set_size(slave, size)
            client = subprocess.Popen(session.attach_argv(read_only=True), stdin=slave, stdout=slave,
                                      stderr=slave, start_new_session=True, env=_client_env())
        finally:
            os.close(slave)

        async def confirmed() -> bool:
            give_up = time.monotonic() + CONFIRM_S
            while client.poll() is None and (left := give_up - time.monotonic()) > 0:
                shown = await asyncio.to_thread(session.shown_by, client.pid, min(PROBE_S, left))
                # An answer that comes after the limit is no answer, whatever it says.
                if shown is not None or time.monotonic() > give_up:
                    return shown is True and time.monotonic() <= give_up
                await asyncio.sleep(0.05)
            return False

        if not await confirmed():
            log(f"{session.name}: its session could not be confirmed; view ended")
            await tell("exit")
            return
        # Said only when it is so: a viewer offers the keyboard on this word alone.
        await tell("ready", **({"terminal": terminal} if terminal else {}), **({"typing": True} if await asyncio.to_thread(typing_allowed) else {}))
        await tell("size", cols=size[0], rows=size[1])

        async def follow_size(size) -> None:
            while True:
                await asyncio.sleep(SIZE_S)
                # First, and alone on its limit: a view that draws nothing ends here when tmux stops answering.
                if not await confirmed():
                    client.kill()
                    return
                now = await asyncio.to_thread(session.client_size, PROBE_S)
                if now is not None and now != size:
                    size = now
                    _set_size(master, size)
                    client.send_signal(signal.SIGWINCH)
                    await tell("size", cols=size[0], rows=size[1])

        sizes = asyncio.create_task(follow_size(size))
        try:
            head = bytes.fromhex(view)
            while True:
                data = await _batch(master)
                if not data or not await confirmed():
                    break
                # Awaited before the next read, so a slow relay slows tmux and nothing piles up here.
                await ws.send(head + data)
                await asyncio.sleep(PACE_S)
        finally:
            sizes.cancel()
            await asyncio.gather(sizes, return_exceptions=True)
        await tell("exit")
    finally:
        if client is not None:
            client.kill()
        os.close(master)
        if client is not None:
            # Only after the pty is closed: a client with output nobody reads does not exit.
            await asyncio.to_thread(client.wait)


LOOKS: "dict[tuple, asyncio.Task]" = {}


async def look(typist, *, sleep=asyncio.sleep, clock=time.monotonic) -> None:
    """Watch a pane that was given back until no finished turn holds automated typing there. Sends no key."""
    began = clock()
    while True:
        await sleep(LOOK_S if clock() - began < LOOK_FAST_S else LOOK_SLOW_S)
        if await asyncio.to_thread(typist.look):
            return


async def stop_looking(key: tuple) -> None:
    task = LOOKS.pop(key, None)
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class Typing:
    """Whose turn it is at one terminal's keyboard among the views of it. What is typed is never logged."""

    def __init__(self, ws, session: TerminalSession):
        self._ws, self._session, self._turn = ws, session, asyncio.Lock()
        self._view, self._typist, self._renewing, self._used = "", None, None, 0.0
        self.key = session.key

    async def ask(self, view: str, do: str, value) -> None:
        async with self._turn:
            if do == "take":
                await self._take(view)
            elif view != self._view:
                return  # keys still on their way after the turn ended
            elif do == "release":
                await self._off("released")
            else:
                await self._type(do, value)

    async def ended(self, view: str) -> None:
        async with self._turn:
            if view == self._view:
                await self._off("ended")

    async def _take(self, view: str) -> None:
        if not await asyncio.to_thread(typing_allowed):
            await self._tell(view, "off", why="disabled")
            return
        typist = self._session.typist()
        if not await asyncio.to_thread(typist.take):
            await self._tell(view, "off", why="failed")
            return
        if self._view:
            await self._off("taken", tell=view != self._view)
        self._view, self._typist, self._used = view, typist, time.monotonic()
        self._renewing = asyncio.create_task(self._renew(typist))
        log(f"{self._session.name}: typing on")
        await self._tell(view, "on", idle_s=int(IDLE_S))

    async def _type(self, do: str, value) -> None:
        self._used = time.monotonic()
        try:
            typed = await asyncio.to_thread(self._typist.text if do == "text" else self._typist.key, value)
        except ValueError:
            await self._tell(self._view, "on", why="refused", idle_s=int(IDLE_S))
            return
        except Exception as e:  # noqa: BLE001 - the viewer must hear that the turn is over
            log(f"{self._session.name}: typing failed ({type(e).__name__})")
            typed = False
        if not typed:
            await self._off("lost")

    async def _renew(self, typist) -> None:
        while True:
            await asyncio.sleep(RENEW_S)
            async with self._turn:
                if typist is not self._typist:
                    return
                try:
                    if not await asyncio.to_thread(typing_allowed):
                        why = "disabled"
                    elif time.monotonic() - self._used >= IDLE_S:
                        why = "idle"
                    elif not await asyncio.to_thread(typist.renew):
                        why = "lost"
                    else:
                        continue
                except Exception as e:  # noqa: BLE001 - this task's failure would leave the viewer in control of nothing
                    log(f"{self._session.name}: renewing failed ({type(e).__name__})")
                    why = "lost"
                self._renewing = None  # this task: _off must not cancel it
                await self._off(why)
                return

    async def _off(self, why: str, *, tell: bool = True) -> None:
        view, typist, renewing = self._view, self._typist, self._renewing
        self._view, self._typist, self._renewing = "", None, None
        if renewing is not None:
            renewing.cancel()
        try:
            await asyncio.to_thread(typist.release)
        except Exception as e:  # noqa: BLE001 - the lease lapses by itself; the viewer must still hear "off"
            log(f"{self._session.name}: giving the pane back failed ({type(e).__name__})")
        # Kept apart from this connection: a lost link ends the turn, not the watch on what it left.
        await stop_looking(self._session.key)
        LOOKS[self._session.key] = asyncio.create_task(look(typist))
        log(f"{self._session.name}: typing off ({why})")
        if tell:
            await self._tell(view, "off", why=why)

    async def _tell(self, view: str, state: str, **more) -> None:
        with contextlib.suppress(Exception):  # a closed connection is the receive loop's to report
            await self._ws.send(json.dumps({"type": "typing", "view": view, "state": state, **more}))


def _request(message) -> "tuple[str, str, dict] | None":
    """(open|close|typing|glance_answer, view id, the frame) from a relay frame, or None to ignore it. A
    glance_answer has no view."""
    try:
        frame = json.loads(message) if isinstance(message, str) else {}
        if frame["type"] == "glance_answer":
            return frame["type"], "", frame
        kind, view = frame["type"], frame["view"]
        if len(bytes.fromhex(view)) == 16 and (kind in ("open", "close") or (
                kind == "typing" and frame["do"] in ("take", "release", "text", "key"))):
            return kind, bytes.fromhex(view).hex(), frame
    except (ValueError, TypeError, KeyError, RecursionError):
        pass
    return None


async def tell_list(ws, terminals: Terminals, looked=None) -> None:
    """Send the list now and whenever it changes. Nothing is sent while no session of it runs.
    `looked` is awaited after each look, before the list of it is sent."""
    last = None
    while True:
        try:
            now = await asyncio.to_thread(terminals.list)
        except Exception as e:  # noqa: BLE001 - the views do not need the list
            log(f"{terminals.label}: the list could not be made ({type(e).__name__})")
            now = None
        if looked is not None:
            await looked()
        if now and now != last:
            await ws.send(json.dumps({"type": "terminals", "list": now}))
            last = now
        await asyncio.sleep(LIST_S)


async def answer(ws, terminals: Terminals, glances: "Glances | None" = None) -> None:
    """Serve one connection's requests until it closes; its views end with it."""
    views: "dict[str, asyncio.Task]" = {}
    # Each view's own keyboard, set once it is open: one per running session, never changed.
    keyboards: "dict[str, Typing]" = {}
    showing: "dict[str, TerminalSession]" = {}

    async def end_unlisted() -> None:
        """End each view of a terminal that is no longer one of these, and with it its turn at the keyboard."""
        for view, session in list(showing.items()):
            task = views.get(view)
            if task is None or terminals.shows(session):
                continue
            log(f"{session.name}: no longer shown; view ended")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            with contextlib.suppress(Exception):  # a closed connection is the receive loop's to report
                await ws.send(json.dumps({"type": "exit", "view": view}))

    async def run(view: str, asked) -> None:
        name = terminals.label
        try:
            found = await asyncio.to_thread(terminals.open, asked)
            if found is None:
                await ws.send(json.dumps({"type": "exit", "view": view}))
                return
            session, ident = found
            name = session.name
            showing[view] = session
            log(f"{name}: view opened")
            keyboards[view] = next((k for k in keyboards.values() if k.key == session.key), None) or Typing(ws, session)
            await show(ws, session, view, ident if terminals.listed else None)
        except Exception as e:  # noqa: BLE001 - one view's failure must not end the others
            log(f"{name}: view failed ({type(e).__name__})")
            with contextlib.suppress(Exception):
                await ws.send(json.dumps({"type": "exit", "view": view}))
        finally:
            views.pop(view, None)
            showing.pop(view, None)
            keyboard = keyboards.pop(view, None)
            if keyboard is not None:
                await keyboard.ended(view)

    listing = asyncio.create_task(tell_list(ws, terminals, end_unlisted)) if terminals.listed else None

    async def quietly(work) -> None:
        with contextlib.suppress(Exception):  # a closed connection is the receive loop's to report
            await work

    glancing = {asyncio.create_task(quietly(glances.tell(ws)))} if glances else set()

    try:
        async for message in ws:
            request = _request(message)
            if request is None:
                continue
            kind, view, frame = request
            if kind == "glance_answer":
                if glances:
                    glancing.add(task := asyncio.create_task(quietly(glances.reply(ws, frame))))
                    task.add_done_callback(glancing.discard)
            elif kind == "typing":
                if view in keyboards:
                    # Awaited here, so keys land in the order they were pressed.
                    await keyboards[view].ask(view, frame["do"], frame.get("v"))
            elif kind == "close":
                if view in views:
                    views[view].cancel()
            elif view not in views:
                if len(views) >= MAX_VIEWS:
                    await ws.send(json.dumps({"type": "exit", "view": view}))
                    continue
                views[view] = asyncio.create_task(run(view, frame.get("terminal", FIRST)))
    finally:
        left = [*views.values(), *([listing] if listing else []), *glancing]
        for task in left:
            task.cancel()
        await asyncio.gather(*left, return_exceptions=True)


async def until_changed(token_file: str, used: "tuple[str, str]") -> None:
    """Return once the token file no longer holds the credential in use."""
    while True:
        await asyncio.sleep(CREDENTIAL_S)
        try:
            if await asyncio.to_thread(credential, token_file) != used:
                return
        except ValueError:
            return


async def keep(terminals: Terminals, token_file: str, *, connect=dial, sleep=asyncio.sleep) -> None:
    """Stay connected for the terminals of one credential, until cancelled."""
    glances = Glances(terminals, log)
    try:
        await _connections(terminals, glances, token_file, connect, sleep)
    finally:
        glances.close()
        for key in [k for k in LOOKS if k[:2] in terminals.addresses]:
            await stop_looking(key)


async def _connections(terminals: Terminals, glances: Glances, token_file: str, connect, sleep) -> None:
    failures, last = 0, None
    while True:
        code, why, began = None, "closed", time.monotonic()
        try:
            used = await asyncio.to_thread(credential, token_file)
            async with connect(*used) as ws:
                log(f"{terminals.label}: connected")
                last = None
                serving = asyncio.create_task(answer(ws, terminals, glances))
                changed = asyncio.create_task(until_changed(token_file, used))
                try:
                    await asyncio.wait((serving, changed), return_when=asyncio.FIRST_COMPLETED)
                    revoked = changed.done()
                    if serving.done():
                        serving.result()
                finally:
                    for task in (serving, changed):
                        task.cancel()
                    await asyncio.gather(serving, changed, return_exceptions=True)
            if revoked:
                why = "credential changed"
            else:
                code = getattr(ws, "close_code", None)
        except ValueError as e:
            why = str(e)
        except Exception as e:  # noqa: BLE001 - every connection failure is retried, at a pace
            code, why = close_code(e), type(e).__name__
        failures = 0 if time.monotonic() - began > SETTLED_S else failures + 1
        reason = f"{why}{f' {code}' if code else ''}"
        if reason != last:  # a relay that stays down is one line, not one per attempt
            log(f"{terminals.label}: not connected ({reason})")
            last = reason
        await sleep(retry_after(code, failures))


async def serve(*, wanted=desired, hold=keep, sleep=asyncio.sleep) -> None:
    """Keep the running connections equal to the configured ones, forever."""
    running: "dict[tuple, asyncio.Task]" = {}
    try:
        while True:
            now = set((await asyncio.to_thread(wanted)).items())
            for key in [k for k in running if k not in now or running[k].done()]:
                task = running.pop(key)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            for key in now - set(running):
                (socket, token_file), entries = key
                pool = next((Pool(resolve_workspace(migrate=False), *of, log) for name, of in entries if name is None), None)
                terminals = Terminals([(TerminalSession(socket, name, tmux=tmux_probe.tmux_binary()), shown)
                                       for name, shown in entries if name is not None], pool)
                running[key] = asyncio.create_task(hold(terminals, token_file))
            await sleep(CONFIG_S)
    finally:
        for task in running.values():
            task.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve())
