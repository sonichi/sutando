"""claude-local `account`: which Anthropic account an agent's session runs on, and signing it in again.

Both are Claude Code's own: `claude auth status --json` names the account of a config dir, and
`claude auth login` signs that dir in (it opens the browser of the computer it runs on and waits).
No API key is involved anywhere here.

A sign-in can be done in two steps, for a person who is not at that computer: `start` leaves Claude
Code's sign-in waiting and returns its link, and `give_code` hands it the code the sign-in page showed
them. The waiting sign-in belongs to a small detached process (`supervise`), which ends it after
LOGIN_WAIT_S; the code goes to it through a FIFO only its owner can open, and this module writes it
nowhere else (the message it arrived in is the room's to keep). Claude Code treats the code as
single-use, by its own refusal text; that is not independently tested here. `start`,
`give_code` and `cancel` take one lock, and a process is only ever ended when its pid AND its start
time are the ones this sign-in recorded.

Three agents are not signed in again by this. One with no config dir of its own, or whose dir is the
person's own (~/.claude), the Sutando core's or another agent's: a sign-in there would change a login
that is not this agent's alone. And one whose requests go through the credential proxy (ANTHROPIC_BASE_URL): the proxy
replaces the session's credential with its own, so its sign-in decides the account. Stdlib only.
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

from ... import detached_login
from ...detached_login import ANSI_RE, born  # noqa: F401 - born is this module's name for it too

_ours, _locked, _read_json = detached_login.ours, detached_login.locked, detached_login.read_json

LOGIN_WAIT_S = 600.0        # how long a sign-in in the browser may take
STATUS_WAIT_S = 30.0
LINK_WAIT_S = 20.0          # how long Claude Code may take to print its sign-in link
CODE_WAIT_S = 90.0          # how long it may take to accept or refuse a code
LINK_RE = re.compile(r"https://[^\s\x07\x1b]+/oauth/authorize\?[^\s\x07\x1b]+")
# At most 1401 characters: sealed for a card, that is 1997 of the 2048 a click's input may carry
# (agent_card.CLICK_INPUT_MAX), so a code this accepts is never dropped on its way here.
CODE_RE = re.compile(r"[A-Za-z0-9_\-#.~+/=]{8,1401}")
NOT_WAITING = "no sign-in is waiting for a code; start one first"
SEAL_FILE = "seal"          # a card's private key for this sign-in's code (card_seal): gone when the sign-in ends
PROXY_VAR = "ANTHROPIC_BASE_URL"
SHARED = ("this agent has no Claude config dir of its own (install --claude-config-dir): signing in here would "
          "change your own Claude Code login, so nothing was done")
PERSONAL = ("this agent's Claude config dir is your own Claude Code login (the default one in your home folder): "
            "signing in here would change "
            "what you run by hand, so nothing was done; give the agent a dir of its own (install --claude-config-dir)")
ANOTHER_AGENTS = ("this agent shares its Claude config dir with another agent: signing in here would change that "
                  "agent's account too, so nothing was done")
CORES = ("this agent's Claude config dir is the Sutando core's: signing in here would change the core's account, so "
         "nothing was done; give the agent a dir of its own (install --claude-config-dir)")
CORE_DIR_NAME = ".claude-sutando"       # the core's Claude dir in its workspace, whichever workspace that is
PROXIED = ("this agent's requests go through the credential proxy on this computer, which uses its own sign-in "
           "for every session behind it: switch the account there (the core's), not here; nothing was done")


class Refused(Exception):
    """Nothing was changed; the message is the one line for the caller."""


def masked(address: str) -> str:
    """An address as it may be shown in a room: the first letter of the name, and the domain."""
    name, at, domain = str(address or "").partition("@")
    return "%s…@%s" % (name[:1] if len(name) > 1 else "", domain) if at and name and domain else ""


def _real(path) -> str:
    return os.path.realpath(os.path.expanduser(str(path)))


def own_dir(cfg: dict, others=()) -> str:
    """The agent's own config dir; Refused when it has none, or when the dir is the person's own
    (~/.claude) or one of `others` (the dirs of the other installed agents)."""
    if not cfg.get("CLAUDE_CONFIG_DIR"):
        raise Refused(SHARED)
    mine = _real(cfg["CLAUDE_CONFIG_DIR"])
    if mine == _real(Path.home() / ".claude"):
        raise Refused(PERSONAL)
    if os.path.basename(mine) == CORE_DIR_NAME:
        raise Refused(CORES)
    if any(mine == _real(o) for o in others if o):
        raise Refused(ANOTHER_AGENTS)
    return cfg["CLAUDE_CONFIG_DIR"]


def status(cfg: dict, env: dict, run=subprocess.run, show=None, wait_s: float = STATUS_WAIT_S) -> dict:
    """{signed_in, method, account, plan, proxy}: the account of the agent's config dir, as Claude Code
    reports it. `account` is masked. `proxy` says the session's requests go through the credential
    proxy, whose own sign-in is then the one in use. Unknown reads as signed_in None, never as signed out.
    `show` shortens the address in place of `masked` (the account card's own rule for the owner's DM)."""
    out = {"signed_in": None, "method": "", "account": "", "plan": "", "proxy": bool(env.get(PROXY_VAR))}
    try:
        r = run([cfg["CLAUDE"], "auth", "status", "--json"], capture_output=True, text=True, timeout=wait_s,
                env=env, stdin=subprocess.DEVNULL)
        data = json.loads(r.stdout or "")
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return dict(out, detail="claude auth status did not answer (%s)" % type(e).__name__)
    if not isinstance(data, dict) or not isinstance(data.get("loggedIn"), bool):
        return dict(out, detail="claude auth status gave no answer this understands")
    method = str(data.get("authMethod") or "")
    return dict(out, signed_in=data["loggedIn"], method=method, account=(show or masked)(str(data.get("email") or "")),
                plan=str(data.get("subscriptionType") or ""))


def words(state: dict) -> str:
    """One line a person can read, for the result of `account`."""
    if state.get("proxy"):
        return "My requests go through the credential proxy on this computer; its sign-in decides my account."
    if state.get("signed_in") is None:
        return "I could not read which account I'm using."
    if not state["signed_in"]:
        return "I'm not signed in."
    who = state.get("account") or "an Anthropic account"
    return "I'm signed in as %s%s." % (who, " (%s)" % state["plan"] if state.get("plan") else "")


def sign_in(cfg: dict, env: dict, console: bool = False, run=subprocess.run, wait_s: float = LOGIN_WAIT_S,
            others=(), state_dir=None) -> "tuple[bool, str]":
    """Run Claude Code's own sign-in for the agent's config dir. It opens the sign-in page in the browser
    of this computer and returns when the person has finished there, or after `wait_s`. (ok, why not).
    With `state_dir` it takes the two-step sign-in's lock and ends one that is waiting first."""
    own_dir(cfg, others)
    if env.get(PROXY_VAR):
        raise Refused(PROXIED)
    if state_dir is not None:
        with _locked(state_dir):
            _end(Path(state_dir))
            return sign_in(cfg, env, console, run, wait_s, others)
    argv = [cfg["CLAUDE"], "auth", "login"] + (["--console"] if console else [])
    try:
        r = run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=wait_s,
                env=env)
    except subprocess.TimeoutExpired:
        return False, "the sign-in was not finished in %d minutes" % (wait_s // 60)
    except (OSError, subprocess.SubprocessError) as e:
        return False, "claude auth login did not run (%s)" % type(e).__name__
    return (True, "") if r.returncode == 0 else (False, "claude auth login ended with exit code %d" % r.returncode)


def waiting(state_dir) -> bool:
    """Whether a started sign-in is still waiting for its code."""
    d = Path(state_dir)
    return not (d / "result.json").exists() and bool(_ours(_read_json(d / "pids.json").get("supervisor")))


def _end(d: Path) -> bool:
    """End what is left of a sign-in and forget it; whether there was one. Only a process that is still
    the recorded one (pid and start time) is signalled: the sign-in first, so one whose supervisor has
    died is ended too, and a pid since reused by something else is left alone."""
    pids = _read_json(d / "pids.json")
    for entry in (pids.get("claude"), pids.get("supervisor")):
        detached_login.end(entry)
    there = d.exists()
    shutil.rmtree(d, ignore_errors=True)
    return there


def cancel(state_dir) -> bool:
    """End a waiting sign-in and forget it; whether there was one."""
    with _locked(state_dir):
        return _end(Path(state_dir))


def start(cfg: dict, env: dict, state_dir, console: bool = False, popen=subprocess.Popen, wait_s: float = LINK_WAIT_S,
          sleep=time.sleep, others=(), ready=None) -> str:
    """Leave Claude Code's sign-in for the agent's config dir waiting for its code, and return the link
    of its sign-in page. An earlier waiting sign-in is ended first. Refused as `sign_in` is.

    `ready(link, dir)` runs before the lock is let go: what belongs to this one sign-in (its card's nonce, its
    key) is written there, so no tap, cancel or later start ever sees the sign-in without them. If it raises,
    the sign-in is ended and the error goes on."""
    own_dir(cfg, others)
    if env.get(PROXY_VAR):
        raise Refused(PROXIED)
    d = Path(state_dir)
    with _locked(d):
        link = _start(cfg, env, d, console, popen, wait_s, sleep)
        if ready is not None:
            try:
                ready(link, d)
            except BaseException:
                _end(d)
                raise
        return link


def sweep(state_dir, ttl_s: float, now=None) -> bool:
    """Remove what an ended sign-in left behind (the connector was killed, the Mac restarted): a sign-in folder
    whose process no longer waits, or whose key is past `ttl_s`, is ended and deleted, key and all. Whether
    anything was removed. A waiting sign-in within its time is left alone."""
    d = Path(state_dir)
    if not d.exists():
        return False
    with _locked(d):
        if not d.exists():
            return False
        try:
            aged = (time.time() if now is None else now) - (d / SEAL_FILE).stat().st_mtime > ttl_s
        except OSError:
            aged = False
        return _end(d) if aged or not waiting(d) else False


def _start(cfg, env, d, console, popen, wait_s, sleep) -> str:
    _end(d)
    d.mkdir(parents=True, mode=0o700)
    os.mkfifo(str(d / "code"), 0o600)
    (d / "out.log").touch(mode=0o600)
    child = dict(env, PYTHONPATH=str(Path(__file__).resolve().parents[3]))
    try:
        popen([sys.executable, "-m", __name__, "supervise", str(d), cfg["CLAUDE"], "console" if console else "claudeai"],
              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=child,
              start_new_session=True)
    except (OSError, subprocess.SubprocessError) as e:
        _end(d)
        raise Refused("the sign-in could not be started (%s)" % type(e).__name__)
    end = time.time() + wait_s
    while True:
        link = LINK_RE.search(ANSI_RE.sub("", (d / "out.log").read_text(encoding="utf-8", errors="replace")))
        # Not before the sign-in's processes are on record: a cancel right after must find them to end them.
        if link and _read_json(d / "pids.json"):
            return link.group(0)
        if (d / "result.json").exists() or time.time() >= end:
            _end(d)
            raise Refused("Claude Code's sign-in gave no link; nothing is waiting")
        sleep(0.2)


def give_code(state_dir, code: str, wait_s: float = CODE_WAIT_S, sleep=time.sleep) -> "tuple[bool, str]":
    """Hand the waiting sign-in the code its page showed. (ok, why not); the sign-in is over either way."""
    d = Path(state_dir)
    code = (code or "").strip()
    if not CODE_RE.fullmatch(code):
        return False, "that does not look like a sign-in code; copy the whole code from the sign-in page"
    with _locked(d):
        return _give_code(d, code, wait_s, sleep)


END = object()      # what `give_checked`'s check returns to end the sign-in it looked at, under the same lock


def give_checked(state_dir, check, wait_s: float = CODE_WAIT_S, sleep=time.sleep) -> "tuple[bool, str]":
    """`give_code` with the code decided under the sign-in's own lock: `check()` runs while no other tap, no
    new sign-in and no cancel can touch this folder, and returns the code for this very sign-in or None (then
    nothing is given and (False, "") comes back), or END to end that sign-in there and then. So checking which
    sign-in waits, taking its key, handing the code over and ending it on a bad value are one step."""
    d = Path(state_dir)
    with _locked(d):
        code = check()
        if code is END:
            _end(d)         # this very sign-in, before anyone else can start another in its place
            return False, ""
        if code is None:
            return False, ""
        code = code.strip()
        if not CODE_RE.fullmatch(code):
            _end(d)
            return False, "that does not look like a sign-in code; copy the whole code from the sign-in page"
        return _give_code(d, code, wait_s, sleep)


def _give_code(d, code, wait_s, sleep):
    if not waiting(d):
        _end(d)
        return False, NOT_WAITING
    try:
        fd = os.open(str(d / "code"), os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        _end(d)
        return False, NOT_WAITING
    try:
        os.write(fd, code.encode("ascii") + b"\n")
    finally:
        os.close(fd)
    end = time.time() + wait_s
    while not (d / "result.json").exists() and time.time() < end:
        sleep(0.2)
    result = _read_json(d / "result.json")
    said = ANSI_RE.sub("", (d / "out.log").read_text(encoding="utf-8", errors="replace")) if (d / "out.log").exists() else ""
    _end(d)
    if result.get("exit") == 0:
        return True, ""
    refused = [ln[ln.index("Couldn't log in"):].strip() for ln in said.splitlines() if "Couldn't log in" in ln]
    if refused:
        return False, refused[-1][:300]
    return False, ("the sign-in did not finish in time" if not result else
                   "Claude Code's sign-in ended with exit code %s" % result.get("exit"))


def supervise(state_dir: str, claude: str, how: str, wait_s: float = LOGIN_WAIT_S) -> int:
    """The detached owner of one waiting sign-in: run it with the FIFO as its input, end it after
    `wait_s`, and record how it ended."""
    d = Path(state_dir)
    fifo = os.open(str(d / "code"), os.O_RDWR)      # read-write: the FIFO never reports end of input
    with open(d / "out.log", "ab") as log:
        p = subprocess.Popen([claude, "auth", "login"] + (["--console"] if how == "console" else []), stdin=fifo,
                             stdout=log, stderr=subprocess.STDOUT)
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
    if len(sys.argv) == 5 and sys.argv[1] == "supervise":
        sys.exit(supervise(sys.argv[2], sys.argv[3], sys.argv[4]))
    sys.exit(2)
