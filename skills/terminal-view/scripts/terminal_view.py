#!/usr/bin/env python3
"""terminal-view: shows an agent's terminal, read-only, to its owner on another device.

One outbound connection per configured session, to the relay of the agent it belongs to. The relay
asks for a view; a read-only tmux client is attached on a private pty and its output is sent. Nothing
the relay sends reaches a terminal: the only requests acted on are open and close.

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
for _d in ("shared", "src"):
    sys.path.insert(0, str(_REPO / _d))

import skill_config
import tmux_probe
from bounded_file_read import read_private
from gateway_credential_sources import gateway_url_problem, raw_token_line
from terminal_session import TerminalSession

MANIFEST = SKILL_DIR / "manifest.json"
HOST_PATH = "/app/sutando/agent-terminal/host"
MAX_VIEWS = 4
MAX_FRAME = 64 * 1024
# A busy terminal is sent as one batch per PACE_S; tmux skips what a slower reader missed.
BATCH, SETTLE_S, PACE_S = 4 * 1024, 0.005, 0.05
CONFIG_S, SIZE_S, CREDENTIAL_S = 30.0, 2.0, 5.0
RETRY_MIN_S, RETRY_MAX_S, REFUSED_S = 1.0, 60.0, 300.0
SETTLED_S = 60.0
# Replaced by another connection, credential refused, or no such feature there: asking again soon won't help.
REFUSED = (4409, 4401, 4404, 401, 403, 404)
LOCAL = ("localhost", "127.0.0.1", "::1")


def log(text: str) -> None:
    print(f"terminal-view: {text}", file=sys.stderr, flush=True)


def desired() -> "dict[tuple[str, str], str]":
    """{(tmux socket, session): token file} to serve now; {} while off or not readable."""
    if not skill_config.enabled("TERMINAL_VIEW_ENABLED", MANIFEST):
        return {}
    socket = skill_config.config_value("TERMINAL_VIEW_SOCKET", MANIFEST)
    try:
        named = json.loads(skill_config.config_value("TERMINAL_VIEW_SESSIONS", MANIFEST) or "{}")
        if not socket or not isinstance(named, dict):
            raise ValueError
        for name, path in named.items():
            TerminalSession(socket, name)
            if not isinstance(path, str) or not os.path.isabs(os.path.expanduser(path)):
                raise ValueError
    except ValueError:
        log("TERMINAL_VIEW_SOCKET or TERMINAL_VIEW_SESSIONS is not usable; showing nothing")
        return {}
    return {(socket, name): os.path.expanduser(path) for name, path in named.items()}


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


async def show(ws, session: TerminalSession, view: str) -> None:
    """One view, from attach to the session's end; cancelled when the viewer leaves."""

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
        await tell("ready")
        await tell("size", cols=size[0], rows=size[1])

        async def follow_size(size) -> None:
            while True:
                await asyncio.sleep(SIZE_S)
                now = await asyncio.to_thread(session.client_size)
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
                if not data:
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


def _request(message) -> "tuple[str, str] | None":
    """(open|close, view id) from a relay frame, or None to ignore it."""
    try:
        frame = json.loads(message) if isinstance(message, str) else {}
        kind, view = frame["type"], frame["view"]
        if kind in ("open", "close") and len(bytes.fromhex(view)) == 16:
            return kind, bytes.fromhex(view).hex()
    except (ValueError, TypeError, KeyError):
        pass
    return None


async def answer(ws, session: TerminalSession) -> None:
    """Serve one connection's requests until it closes; its views end with it."""
    views: "dict[str, asyncio.Task]" = {}

    async def run(view: str) -> None:
        try:
            await show(ws, session, view)
        except Exception as e:  # noqa: BLE001 - one view's failure must not end the others
            log(f"{session.name}: view failed ({type(e).__name__})")
            with contextlib.suppress(Exception):
                await ws.send(json.dumps({"type": "exit", "view": view}))
        finally:
            views.pop(view, None)

    try:
        async for message in ws:
            request = _request(message)
            if request is None:
                continue
            kind, view = request
            if kind == "close":
                if view in views:
                    views[view].cancel()
            elif view not in views:
                if len(views) >= MAX_VIEWS:
                    await ws.send(json.dumps({"type": "exit", "view": view}))
                    continue
                views[view] = asyncio.create_task(run(view))
                log(f"{session.name}: view opened")
    finally:
        left = list(views.values())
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


async def keep(session: TerminalSession, token_file: str, *, connect=dial, sleep=asyncio.sleep) -> None:
    """Stay connected for one session, until cancelled."""
    failures, last = 0, None
    while True:
        code, why, began = None, "closed", time.monotonic()
        try:
            used = await asyncio.to_thread(credential, token_file)
            async with connect(*used) as ws:
                log(f"{session.name}: connected")
                last = None
                serving = asyncio.create_task(answer(ws, session))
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
            log(f"{session.name}: not connected ({reason})")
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
                (socket, name), token_file = key
                session = TerminalSession(socket, name, tmux=tmux_probe.tmux_binary())
                running[key] = asyncio.create_task(hold(session, token_file))
            await sleep(CONFIG_S)
    finally:
        for task in running.values():
            task.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve())
