"""claude-local `account`: which Anthropic account an agent's session runs on, and signing it in again.

Both are Claude Code's own: `claude auth status --json` names the account of a config dir, and
`claude auth login` signs that dir in (it opens the browser of the computer it runs on and waits).
No API key is involved anywhere here.

A sign-in can be done in two steps, for a person who is not at that computer: `start` leaves Claude
Code's sign-in waiting and returns its link, and `give_code` hands it the code the sign-in page showed
them. Both are the shared `claude_signin_handoff` (the core's account card adds accounts through it too);
this module only decides whose config dir may be signed in. Claude Code treats the code as single-use,
by its own refusal text; that is not independently tested here.

Three agents are not signed in again by this. One with no config dir of its own, or whose dir is the
person's own (~/.claude), the Sutando core's or another agent's: a sign-in there would change a login
that is not this agent's alone. And one whose requests go through the credential proxy (ANTHROPIC_BASE_URL): the proxy
replaces the session's credential with its own, so its sign-in decides the account. Stdlib only.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from ... import claude_signin_handoff as handoff
from ...claude_signin_handoff import (ANSI_RE, CODE_RE, CODE_WAIT_S, END, LINK_RE, LINK_WAIT_S, LOGIN_WAIT_S,
                                      NOT_WAITING, REFUSED_CODE, SEAL_FILE, Refused, born, cancel, give_checked,
                                      give_code, sweep, waiting)

__all__ = ["ANSI_RE", "CODE_RE", "CODE_WAIT_S", "END", "LINK_RE", "LINK_WAIT_S", "LOGIN_WAIT_S", "NOT_WAITING",
           "REFUSED_CODE", "SEAL_FILE", "Refused", "born", "cancel", "give_checked", "give_code", "sweep", "waiting"]

STATUS_WAIT_S = 30.0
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
        with handoff.locked(state_dir):
            handoff.end(Path(state_dir))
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


def _login_args(console: bool) -> list:
    return ["--console"] if console else []


def start(cfg: dict, env: dict, state_dir, console: bool = False, popen=subprocess.Popen, wait_s: float = LINK_WAIT_S,
          sleep=time.sleep, others=(), ready=None) -> str:
    """Leave Claude Code's sign-in for the agent's config dir waiting for its code, and return the link
    of its sign-in page (`claude_signin_handoff.start`). Refused as `sign_in` is."""
    own_dir(cfg, others)
    if env.get(PROXY_VAR):
        raise Refused(PROXIED)
    return handoff.start(env, state_dir, cfg["CLAUDE"], _login_args(console), popen=popen, wait_s=wait_s, sleep=sleep,
                         ready=ready)


def supervise(state_dir: str, claude: str, how: str, wait_s: float = LOGIN_WAIT_S) -> int:
    """The detached owner of one waiting sign-in (`claude_signin_handoff.supervise`)."""
    return handoff.supervise(state_dir, claude, _login_args(how == "console"), wait_s)
