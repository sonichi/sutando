#!/usr/bin/env python3
"""Claude Code's own sign-in, left waiting for the code a person types somewhere else (a phone).

`start` runs `claude auth login` under a small detached supervisor and returns the `/oauth/authorize`
link it prints; `give_code` (or `give_checked`) writes the page's `code#state` to the sign-in's stdin
through a FIFO only its owner can open, and waits for it to be accepted or refused. Nothing here writes
the code anywhere else. The supervisor ends the sign-in after LOGIN_WAIT_S and deletes the card key
(SEAL_FILE) kept beside it, so a code that arrives later opens nothing. `start`, `give_*`, `cancel`
and `sweep` take one lock, and a process is ended only when its pid AND start time are the recorded
ones (detached_login).

Callers decide which config dir is signed in: the claude-local adapter signs an agent's own dir in;
the core's account card signs a new, empty folder in (`isolated_env`) and keeps the result as a saved
sign-in. Stdlib only; vendored into ag2-sparrow verbatim.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

try:
    from . import detached_login
except ImportError:
    import detached_login

ANSI_RE, born = detached_login.ANSI_RE, detached_login.born
ours, locked, read_json = detached_login.ours, detached_login.locked, detached_login.read_json

# How long a sign-in in the browser may take; Claude Code may take to print its link; and to judge a code.
LOGIN_WAIT_S, LINK_WAIT_S, CODE_WAIT_S = 600.0, 20.0, 90.0
LINK_RE = re.compile(r"https://[^\s\x07\x1b]+/oauth/authorize\?[^\s\x07\x1b]+")
# At most 1401 characters: sealed for a card, that is 1997 of the 2048 a click's input may carry
# (agent_card.CLICK_INPUT_MAX), so a code this accepts is never dropped on its way here.
CODE_RE = re.compile(r"[A-Za-z0-9_\-#.~+/=]{8,1401}")
NOT_WAITING = "no sign-in is waiting for a code; start one first"
# The only reasons a give answers with: what the CLI printed is read to choose one, never passed on.
NOT_A_CODE = "that does not look like a sign-in code; copy the whole code from the sign-in page"
REFUSED_CODE = "Claude Code did not accept that code"
NOT_FINISHED = "the sign-in did not finish in time"
ENDED = "Claude Code's sign-in ended before it finished"
NOT_HERE = "signing in this way is not available on Windows yet"
SEAL_FILE = "seal"          # a card's private key for this sign-in's code (card_seal): gone when the sign-in ends

END = object()              # what `give_checked`'s check returns to end the sign-in it looked at, under the same lock

# What a sign-in into a folder of its own never inherits: each would point it at another login or server.
INHERITED = ("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
             "CLAUDE_CODE_OAUTH_SCOPES", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
NO_BROWSER = "/usr/bin/true"    # the sign-in opens no browser on this computer: its link goes to the card


class Refused(Exception):
    """Nothing was changed; the message is the one line for the caller."""


def available() -> bool:
    """Whether a sign-in can wait here at all: its code goes in through a FIFO, which Windows lacks."""
    return hasattr(os, "mkfifo")


def isolated_env(base, config_dir) -> dict:
    """`base` for a sign-in into `config_dir` alone: no inherited login, no proxy, no browser here."""
    env = {k: v for k, v in dict(base).items() if k not in INHERITED}
    env.update(CLAUDE_CONFIG_DIR=str(config_dir), BROWSER=NO_BROWSER)
    return env


def waiting(state_dir) -> bool:
    """Whether a started sign-in is still waiting for its code."""
    d = Path(state_dir)
    return not (d / "result.json").exists() and bool(ours(read_json(d / "pids.json").get("supervisor")))


def end(d: Path) -> bool:
    """End what is left of a sign-in and forget it; whether there was one. The sign-in is signalled first,
    so one whose supervisor has died is ended too; a pid since reused by something else is left alone."""
    d = Path(d)
    pids = read_json(d / "pids.json")
    for entry in (pids.get("claude"), pids.get("supervisor")):
        detached_login.end(entry)
    there = d.exists()
    shutil.rmtree(d, ignore_errors=True)
    return there


def cancel(state_dir) -> bool:
    """End a waiting sign-in and forget it; whether there was one."""
    with locked(state_dir):
        return end(Path(state_dir))


def sweep(state_dir, ttl_s: float, now=None) -> bool:
    """Remove what an ended sign-in left behind (its owner was killed, the Mac restarted): a sign-in folder
    whose process no longer waits, or whose key is past `ttl_s`, is ended and deleted, key and all. Whether
    anything was removed. A waiting sign-in within its time is left alone."""
    d = Path(state_dir)
    if not d.exists():
        return False
    with locked(d):
        if not d.exists():
            return False
        try:
            aged = (time.time() if now is None else now) - (d / SEAL_FILE).stat().st_mtime > ttl_s
        except OSError:
            aged = False
        return end(d) if aged or not waiting(d) else False


def _supervisor_argv(env: dict) -> "tuple[list, dict]":
    """How the supervisor is run: by module inside a package (its root on PYTHONPATH), else by this file."""
    if __package__:
        return [sys.executable, "-m", __name__], dict(env, PYTHONPATH=str(Path(__file__).resolve().parents[
            __name__.count(".")]))
    return [sys.executable, str(Path(__file__).resolve())], dict(env)


def start(env: dict, state_dir, claude: str, login_args=(), popen=subprocess.Popen, wait_s: float = LINK_WAIT_S,
          sleep=time.sleep, ready=None) -> str:
    """Leave `claude auth login <login_args>` waiting for its code under `env`, and return the link of its
    sign-in page. An earlier sign-in in `state_dir` is ended first; Refused when none could be left waiting.

    `ready(link, dir)` runs before the lock is let go: what belongs to this one sign-in (its card's nonce, its
    key) is written there, so no tap, cancel or later start ever sees the sign-in without them. If it raises,
    the sign-in is ended and the error goes on."""
    d = Path(state_dir)
    with locked(d):
        link = _start(env, d, claude, list(login_args), popen, wait_s, sleep)
        if ready is not None:
            try:
                ready(link, d)
            except BaseException:
                end(d)
                raise
        return link


def _start(env, d, claude, login_args, popen, wait_s, sleep) -> str:
    if not available():  # said before an earlier sign-in is ended
        raise Refused(NOT_HERE)
    end(d)
    d.mkdir(parents=True, mode=0o700)
    os.mkfifo(str(d / "code"), 0o600)
    (d / "out.log").touch(mode=0o600)
    run, child = _supervisor_argv(env)
    try:
        popen([*run, "supervise", str(d), claude, *login_args],
              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=child,
              start_new_session=True, cwd=str(d))
    except (OSError, subprocess.SubprocessError) as e:
        end(d)
        raise Refused("the sign-in could not be started (%s)" % type(e).__name__)
    deadline = time.time() + wait_s
    while True:
        link = LINK_RE.search(ANSI_RE.sub("", (d / "out.log").read_text(encoding="utf-8", errors="replace")))
        # Not before the sign-in's processes are on record: a cancel right after must find them to end them.
        if link and read_json(d / "pids.json"):
            return link.group(0)
        if (d / "result.json").exists() or time.time() >= deadline:
            end(d)
            raise Refused("Claude Code's sign-in gave no link; nothing is waiting")
        sleep(0.2)


def give_code(state_dir, code: str, wait_s: float = CODE_WAIT_S, sleep=time.sleep) -> "tuple[bool, str]":
    """Hand the waiting sign-in the code its page showed. (ok, why not); the sign-in is over either way."""
    d = Path(state_dir)
    code = (code or "").strip()
    if not CODE_RE.fullmatch(code):
        return False, NOT_A_CODE
    with locked(d):
        return _give_code(d, code, wait_s, sleep)


def give_checked(state_dir, check, wait_s: float = CODE_WAIT_S, sleep=time.sleep) -> "tuple[bool, str]":
    """`give_code` with the code decided under the sign-in's own lock: `check()` runs while no other tap, no
    new sign-in and no cancel can touch this folder, and returns the code for this very sign-in or None (then
    nothing is given and (False, "") comes back), or END to end that sign-in there and then. So checking which
    sign-in waits, taking its key, handing the code over and ending it on a bad value are one step."""
    d = Path(state_dir)
    with locked(d):
        code = check()
        if code is END:
            end(d)          # this very sign-in, before anyone else can start another in its place
            return False, ""
        if code is None:
            return False, ""
        code = code.strip()
        if not CODE_RE.fullmatch(code):
            end(d)
            return False, NOT_A_CODE
        return _give_code(d, code, wait_s, sleep)


def _give_code(d, code, wait_s, sleep):
    if not waiting(d):
        end(d)
        return False, NOT_WAITING
    try:
        fd = os.open(str(d / "code"), os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        end(d)
        return False, NOT_WAITING
    try:
        os.write(fd, code.encode("ascii") + b"\n")
    finally:
        os.close(fd)
    deadline = time.time() + wait_s
    while not (d / "result.json").exists() and time.time() < deadline:
        sleep(0.2)
    result = read_json(d / "result.json")
    said = ANSI_RE.sub("", (d / "out.log").read_text(encoding="utf-8", errors="replace")) if (d / "out.log").exists() else ""
    end(d)
    if result.get("exit") == 0:
        return True, ""
    if "Couldn't log in" in said:
        return False, REFUSED_CODE
    return False, NOT_FINISHED if not result else ENDED


def supervise(state_dir: str, claude: str, login_args=(), wait_s: float = LOGIN_WAIT_S) -> int:
    """The detached owner of one waiting sign-in: run it with the FIFO as its input, end it after
    `wait_s`, and record how it ended."""
    d = Path(state_dir)
    fifo = os.open(str(d / "code"), os.O_RDWR)      # read-write: the FIFO never reports end of input
    with open(d / "out.log", "ab") as log:
        p = subprocess.Popen([claude, "auth", "login", *login_args], stdin=fifo, stdout=log, stderr=subprocess.STDOUT)
        (d / "pids.json").write_text(json.dumps({"supervisor": [os.getpid(), born(os.getpid())],
                                                 "claude": [p.pid, born(p.pid)]}))
        try:
            code = p.wait(timeout=wait_s)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            code = "timeout"
    os.close(fifo)
    try:
        os.unlink(str(d / SEAL_FILE))        # the code can no longer be used: nor can the key that opens it
    except OSError:
        pass
    if d.exists():
        (d / "result.json.tmp").write_text(json.dumps({"exit": code}))
        os.replace(str(d / "result.json.tmp"), str(d / "result.json"))
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "supervise":
        sys.exit(supervise(sys.argv[2], sys.argv[3], sys.argv[4:]))
    sys.exit(2)
