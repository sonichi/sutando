"""claude-local's account card: the owner asks in their DM which Anthropic account the agent runs on, or
to switch it, and is shown the account and where to switch it.

The shared account card (`account_switch`, routed by `card_desk`), with one difference: a sign-in code
never travels as a chat message. The card carries `account_controls`: in the desktop app, on the computer
that runs the agent, the owner switches account right in the card (the app runs the agent's own sign-in,
`ag2-sparrow-claude-local account --start`, and takes the code in the card's own box, never sent to the
chat). "Switch account", for a client without those controls, shows the saved accounts in the card's
Account menu, in place of the card tapped. English only.

The card also has one "Account" row, in the one shape cards give a setting (`agent_card.choice_row`): the
account in use as its value, and a "Change" menu of the account in use (marked "(current)", not
tappable), each other account the desktop app already saved for this agent on this computer (its
non-secret `index.json`, key -> label; only labels are read), and "Add account…", so the owner can
switch from a phone. "Add account…" starts Claude Code's sign-in here and shows its page and a code box
that carries a public key made for this sign-in (`card_seal`, owner 11-28): the client seals the code to it,
so the code travels and rests only as ciphertext that this card alone opens, once. It reaches this card
through the bridge's one-time store (`card_input`), never the task file, the chat or the model, and only the
sign-in that card was made for takes it. A value that is not sealed is dropped: sign in on the computer. A tap on a saved account (its reply "Use <address>") asks the app to switch (`account_remote`, one switch at a time) and
shows "Switching to <address>…" in place of the card; how it ended is told in that same card. The
session's restart on the new account is signin_watch's, not this card's.

Asked by "/account" or "/login" in the owner's DM, a tap on this card, or the session answering the owner
with the card's mark. The account is Claude Code's own answer for the agent's config dir, read by the
adapter's one reader of it (`account.status`); the address is shown as the shared card shows one.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

from ... import (account_request, account_switch, card_desk, card_input, card_seal, connect_bridge as cb, connect_common as cm, connector_cards,
                 claude_local_records as records)
from ...acp_host import quoted
from ...bounded_file_read import read_regular
from . import account as accounts, account_remote as remote

NAME = "Claude Code"
RUNTIME = "claude"
STATUS_WAIT_S = 10.0     # asked inside the claim: an answer the card cannot wait for reads as unknown
ASKS = ("/account", "/login")
# A "Switch account" tap with none to offer: no other account is saved for this agent yet.
NONE_HERE = ("No other account is saved for this agent yet. Tap Add account… in the Account menu below to sign "
             "in to one.")
# A "Switch account" tap with saved accounts to offer: they are in the card's "Account" menu.
PICK = "Pick an account in the Account menu below to switch to it, or Add account… to sign in to another one."
# "Add account…": Claude Code's sign-in started here (owner 11-27, from the phone); its code is typed into the card
# only, kept out of the task file by the bridge (card_input) and taken once by this card, never the model.
ADD_LABEL = "Add account…"
# The account in use's words in the menu: none of the "Use <address>" picks can share them, even cut short.
IN_USE_WORDS = "In use: "
# The code card's verb: CODE + "." + the waiting sign-in's own nonce, so a code reaches only that sign-in.
CODE = "code"
CODE_VERB_RE = re.compile(r"code\.([0-9a-f]{16})")
CODE_INPUT = "code"
# Claude Code's sign-in page shows "<code>#<state>"; the box takes only that, whole.
# 700 on each side of the '#': 1401 at most, which sealed is under what a click's input may carry (accounts.CODE_RE).
CODE_WORDS = re.compile(r"[A-Za-z0-9_\-.~+/=]{8,700}#[A-Za-z0-9_\-.~+/=]{8,700}")
SIGN_IN_TEXT = ("Open the sign-in page and sign in with the account you want. Then paste the code it shows into the "
                "box below and tap Submit code. The box is encrypted: only this agent can read the code, and it "
                "never appears in the chat. The code works once. Please don't send it as a message.")
STALE_CODE = "That sign-in is no longer the one waiting; start again with Add account…."
# Option B (owner 11-28): a code that did not come sealed for this sign-in is never used, and never kept.
UNSEALED = ("That code did not come sealed for this sign-in, so I dropped it and ended the sign-in. Update the app "
            "and start again with Add account…, or sign in on the computer that runs this agent.")
NO_CODE = ("Paste the code from the sign-in page into the box first. If the card shows no box, this app can't send "
           "the code sealed: sign in on the computer that runs this agent instead.")
NO_SEALED_VALUE = ("This app did not send the code encrypted, so I took nothing and ended the sign-in. Update the app "
                   "and start again with Add account…, or sign in on the computer that runs this agent. Please "
                   "don't send the code as a message.")
# What a client that cannot draw the card shows: never an invitation to send the code as text.
SIGN_IN_FALLBACK = "Sign in on the computer that runs this agent: this app can't send a sign-in code sealed."
NO_SEAL = ("this install cannot encrypt a sign-in code (its `cryptography` package is missing: update the app), and "
           "a code is never taken unencrypted; sign in on the computer instead")
_run = subprocess.run       # Claude Code's own `auth status`, the one command this card runs

# The desktop app's saved accounts for this agent, and the request/answer files it watches in the config dir.
STORE = ("accounts", "claude-local")
INDEX, INDEX_MAX = "index.json", 64 << 10
USE_BUTTONS = 6          # with the one in use and "Add account…", the menu's eight items
KEY_RE = re.compile(r"[0-9a-f]{16}")
NOT_SAVED = "That account is no longer saved on this computer. Send /account for a new card."
# Removing a saved account from the card: the same words as the Codex card, so the two read alike.
REMOVE_WHICH = "Which saved account should I remove from this computer?"
REMOVE_NONE = "No account is saved on this computer, so there is none to remove."
REMOVE_OTHER = "Remove %s from this computer? It is not the account in use: %s"
REMOVE_MOVES = "Remove %s from this computer? It is the account I'm using, so I switch to %s first."
REMOVE_STOPS = ("Remove %s from this computer? It is the account I'm using and no other account is saved, so I will "
                "be signed out and cannot answer until you add an account.")
REMOVE_KEPT = "Nothing was removed. %s"
REMOVE_CHANGED = "The saved accounts changed since that card, so nothing was removed. Send /account for a new card."
REMOVE_ASKED = "Removing %s… The app on this computer does it. Send /account to see which account I'm on."
OTHERS_UNKNOWN = ("I could not check whether another agent shares this agent's Claude config dir, so nothing "
                  "was done")
UNMATCHED = "I couldn't match that button. Send /account for a new card."


def status(cfg: dict, env=None, run=None, show=None) -> dict:
    """{signed_in, account, plan, proxy, ...} for the agent's own config dir, as `account.status` reads it,
    the address shown by the shared card's rule (or by `show`). Unknown reads as signed_in None, never as
    signed out."""
    env = dict(os.environ if env is None else env)
    if cfg.get("CLAUDE_CONFIG_DIR"):
        env["CLAUDE_CONFIG_DIR"] = cfg["CLAUDE_CONFIG_DIR"]
    return accounts.status(dict(cfg, CLAUDE=cfg.get("CLAUDE") or "claude"), env, run=run or _run,
                           show=show or account_switch.masked, wait_s=STATUS_WAIT_S)


# What `label` last read for a config dir: the full address ("email") and whether the proxy decides the
# account ("proxy"), so the card leaves the account in use out of its "Use" buttons without asking again.
SEEN: dict = {}


def label(cfg: dict, env=None, run=None) -> str:
    """The account in use as the card names it; '' when signed out. Raises when it cannot be read, so
    the card says it could not tell (account_switch.using), never that the agent is signed out."""
    st = status(cfg, env, run, show=str)
    SEEN[str(cfg.get("CLAUDE_CONFIG_DIR") or "")] = {"email": st["account"] if st["signed_in"] else "",
                                                     "proxy": st["proxy"]}
    if st["proxy"]:
        return "the credential proxy's account (it decides mine)"
    if st["signed_in"] is None:
        raise RuntimeError("claude auth status gave no answer")
    if not st["signed_in"]:
        return ""
    return account_switch.masked(st["account"]) or "an Anthropic account"      # the account only, never its plan


# ── the accounts the desktop app saved for this agent ───────────────────────────────────────────────────

def saved_key(text: str) -> str:
    """The desktop's store key of an agent id or an account's address: 16 hex of its SHA-256."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def agent_slug(agent: str) -> str:
    """The desktop's folder name for `agent` under `<app data>/sparrow/agents` (sparrow_local.rs agent_slug)."""
    readable = "".join(c if (c.isascii() and c.isalnum()) or c in "._-" else "_" for c in agent.lstrip("@"))[:40]
    return "%s-%s" % (readable, hashlib.sha256(agent.encode("utf-8")).hexdigest()[:12])


def app_data_dirs(cfg: dict, home=None, environ=None) -> list:
    """Where the desktop app keeps its data, most likely first: the one the agent's config dir sits in, when
    the app made that dir (`<app data>/sparrow/agents/<slug>/claude-config`), then the app's folders for
    this user as Tauri lays them out (macOS: `space.ag2.desktop`, then the older `space.ag2.app`)."""
    env = os.environ if environ is None else environ
    home = Path(home) if home is not None else Path.home()
    found = []
    agent, config = str(cfg.get("AGENT_ID") or ""), str(cfg.get("CLAUDE_CONFIG_DIR") or "")
    if agent and config:
        p = Path(config)
        if p.name == "claude-config" and p.parent.name == agent_slug(agent) and p.parent.parent.name == "agents" \
                and p.parent.parent.parent.name == "sparrow":
            found.append(p.parents[3])
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
        found += [base / "space.ag2.desktop", base / "space.ag2.app"]
    elif sys.platform.startswith("win"):
        if env.get("APPDATA"):
            found.append(Path(env["APPDATA"]) / "space.ag2.app")
    else:
        found.append(Path(env.get("XDG_DATA_HOME") or home / ".local" / "share") / "space.ag2.app")
    return list(dict.fromkeys(found))


def email_only(text: str) -> str:
    """A saved label without its " (plan)" (the desktop's email_only)."""
    t = text.strip()
    i = t.rfind(" (")
    return t[:i].rstrip() if i >= 0 and t.endswith(")") and not any(c in t[i + 2:-1] for c in "()") else t


def saved_accounts(cfg: dict, dirs=None) -> dict:
    """{key: address} of the accounts the desktop saved for this agent, from the first app data dir that has
    its index; {} for none. A label that is not a whole address (a masked copy) is left to the app."""
    agent = str(cfg.get("AGENT_ID") or "")
    if not agent:
        return {}
    for d in (app_data_dirs(cfg) if dirs is None else dirs):
        text, _ = read_regular(str(Path(d).joinpath(*STORE) / saved_key(agent) / INDEX), INDEX_MAX)
        if text is None:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            return {}
        out = {}
        for key, value in (data.items() if isinstance(data, dict) else ()):
            email = email_only(value) if isinstance(value, str) else ""
            if email and KEY_RE.fullmatch(str(key)) and "…" not in email and "...@" not in email and account_switch.shown(email) == email:
                out[key] = email
        return out
    return {}


def others(cfg: dict) -> dict:
    """The saved accounts that are not the one in use (`cfg`'s "email", as the card last read it)."""
    using = str(cfg.get("email") or "").lower()
    return {k: v for k, v in saved_accounts(cfg).items()
            if not using or (v.lower() != using and k != saved_key(cfg.get("email") or ""))}


def same_dir(mine, other) -> bool:
    """Whether `other` is the very folder `mine` is (by device and inode, whatever path or link names it):
    `own_dir`'s realpath comparison resolves what it can and compares the rest as text. Only an `other` that
    is not there is a different folder; any other error raises, as Refused (fail closed)."""
    try:
        here = os.stat(mine)
    except OSError as e:
        raise accounts.Refused(OTHERS_UNKNOWN) from e
    try:
        there = os.stat(os.path.expanduser(str(other)))
    except FileNotFoundError:
        return False
    except OSError as e:
        raise accounts.Refused(OTHERS_UNKNOWN) from e
    return (here.st_dev, here.st_ino) == (there.st_dev, there.st_ino)


def own_job(cfg: dict):
    """The job `cfg` is the config of: the one serving its agent (the agent's own under agents/<key>/, or an
    earlier install's single job), so its config is never read as another agent's. ValueError when that
    cannot be told (two jobs serve the agent, or the job records another)."""
    from .shape import LOCAL
    agent = cfg.get("AGENT_ID") or ""
    if not agent:
        return LOCAL
    job, problem = cm.agent_job(LOCAL, agent)
    if job is None:
        raise ValueError(problem)
    return job


def config_dir_for_switch(cfg: dict) -> str:
    """The agent's own config dir; accounts.Refused when it has none, or it is not this agent's alone, or the
    credential proxy decides the account (the rules of a sign-in, `account.own_dir`)."""
    try:
        from .cli import other_agents_dirs
        dirs = other_agents_dirs(own_job(cfg), strict=True)
    except Exception as e:  # noqa: BLE001 - fail closed: a dir shared with another agent cannot be ruled out
        raise accounts.Refused(OTHERS_UNKNOWN) from e
    mine = accounts.own_dir(cfg, dirs)
    if any(same_dir(mine, other) for other in dirs):
        raise accounts.Refused(accounts.ANOTHER_AGENTS)
    if os.environ.get(accounts.PROXY_VAR):
        raise accounts.Refused(accounts.PROXIED)
    return mine


class AccountCard(account_switch.AccountSwitch):
    """The account card, its "Switch account" pointing to the app instead of starting a sign-in here, and an
    "Account" menu of the accounts the app saved for this agent plus "Add account…"."""

    def __init__(self, root, cfg: dict, publish, log, ask: str = "/account", run=None, popen=None):
        self.root, self.cfg, self.popen = root, cfg, popen
        super().__init__(str(records.state_dir(root)), str(cb.bridge_state(cfg)), NAME, publish, quoted, log,
                         read=lambda: label(cfg, run=run), begin=None, cancel=None, opener=None, runtime=RUNTIME)
        self.ASK = ask
        self.seen: dict = {}

    def status(self) -> tuple:
        """The shared card's reading, keeping what it read of the account in use for `offers`."""
        self.sweep_sign_in()
        SEEN.pop(str(self.cfg.get("CLAUDE_CONFIG_DIR") or ""), None)
        try:
            return super().status()
        finally:
            self.seen = SEEN.pop(str(self.cfg.get("CLAUDE_CONFIG_DIR") or ""), {})

    def refusal(self) -> str:
        """Why a switch here would be refused ('' when it would not)."""
        if self.seen.get("proxy"):
            return accounts.PROXIED
        try:
            config_dir_for_switch(self.cfg)
        except accounts.Refused as e:
            return str(e)
        return ""

    def offers(self) -> dict:
        """{key: address} the card offers: the saved accounts but the one in use, none when a switch here
        would be refused, sorted by address, at most USE_BUTTONS."""
        if self.refusal():
            return {}
        found = others(dict(self.cfg, email=self.seen.get("email") or ""))
        return dict(sorted(found.items(), key=lambda kv: kv[1].lower())[:USE_BUTTONS])

    def card(self, state: str, text: str, url: str = "", ask: bool = False, signed_out: bool = False,
             offered=None):
        """The shared card plus the "Account" menu of `offered` (default: `offers()` read now), so a caller that
        worded the card from one reading of the offers shows the very same items. No menu where a switch is refused."""
        body, card = super().card(state, text, url, ask, signed_out)
        if not ask:
            return body, card
        try:
            remote.settle_late(self.root, self.log)     # a switch told late is told before the new card
        except OSError as e:
            self.log("late switches not settled:", "%s: %s" % (type(e).__name__, str(e)[:200]))
        offered = self.offers() if offered is None else offered
        if not offered and self.refusal():
            return body, card
        agent_card, _ = connector_cards._core()
        cap = agent_card.LIMITS["label"]
        using = "" if self.seen.get("proxy") else str(self.seen.get("email") or "")
        # A pick's reply stays "Use <address>" with the same command as the old buttons, so a tap acts as before.
        items = [agent_card.current_item(using, (IN_USE_WORDS + using)[:cap])] if using else []
        items += [agent_card.button(email[:cap], "reply", reply=("Use " + email)[:cap],
                                    command=agent_card.reply(self.KIND, "agent", key)) for key, email in offered.items()]
        items.append(agent_card.button(ADD_LABEL, "reply", reply=ADD_LABEL,
                                       command=agent_card.reply(self.KIND, "agent", "add")))
        if self.removable():
            # One item fewer to pick from, so the menu keeps to its limit with "Remove an account…" in it.
            if len(offered) >= USE_BUTTONS:
                del items[-2]
            items.append(agent_card.button(account_switch.REMOVE_ITEM, "reply", reply=account_switch.REMOVE_WORDS,
                                           command=agent_card.reply(self.KIND, "agent", account_switch.REMOVE)))
        out = dict(card, groups=list(card.get("groups") or []) + [{"rows": [agent_card.choice_row("Account", using, items)]}])
        found = agent_card.problem(out)
        if found:
            self.log("account menu left out:", found)
            return body, card
        return body, out

    def none_here(self) -> str:
        """Why nothing is offered: a switch here refused (its reason), or no other account to switch to."""
        why = self.refusal()
        return "No account can be switched here: %s." % why if why else NONE_HERE

    def sign_in_dir(self) -> Path:
        return Path(records.state_dir(self.root)) / "account-sign-in"

    def sweep_sign_in(self) -> None:
        """What a sign-in that ended without its code left behind (its key above all) is deleted."""
        try:
            if accounts.sweep(self.sign_in_dir(), card_seal.TTL_S):
                self.log("an ended sign-in's files were removed")
        except OSError as e:
            self.log("ended sign-in not removed:", type(e).__name__)

    def sign_in(self, sent, result_file) -> str:
        """"Add account…": start Claude Code's sign-in here and show its page and the code box in place of the
        card tapped. The code card's command names this sign-in's own nonce (kept beside it, gone with it)."""
        room, tapped = sent.get("channel_id"), card_desk.tapped_event(sent)
        try:
            self.status()       # what decides a proxy, read now: a stale card's tap is checked against today
            why = self.refusal()
            if why:
                raise accounts.Refused(why)
            env = dict(os.environ, CLAUDE_CONFIG_DIR=str(self.cfg.get("CLAUDE_CONFIG_DIR") or ""))
            made = {}

            def ready(link, d):
                """Under the sign-in's own lock: this sign-in's nonce and key, or it is ended there."""
                if not account_switch.page_ok(link):
                    raise accounts.Refused("the sign-in page I was given is not one I can show")
                made["nonce"] = secrets.token_hex(8)
                fd = os.open(str(d / "card"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(made["nonce"])
                try:
                    made["seal"] = card_seal.new_key(d / accounts.SEAL_FILE)
                except (ImportError, OSError, ValueError) as e:
                    self.log("sign-in key not made:", type(e).__name__)
                    raise accounts.Refused(NO_SEAL)

            link = accounts.start(dict(self.cfg, CLAUDE=self.cfg.get("CLAUDE") or "claude"), env, self.sign_in_dir(),
                                  ready=ready, **({"popen": self.popen} if self.popen else {}))
            nonce, seal = made["nonce"], made["seal"]
        except (accounts.Refused, OSError) as e:
            self.say(room, self.card("error", "I could not start a sign-in: %s" % e), result_file, tapped)
            return "account-signin-refused"
        agent_card, _ = connector_cards._core()
        built = agent_card.build(account_switch.NOTE, "pending", title="Account", body=SIGN_IN_FALLBACK,
                                 text=SIGN_IN_TEXT,
                                 input_={"name": CODE_INPUT, "label": "Sign-in code",
                                         "hint": "The code the sign-in page shows",
                                         "pattern": "^(?:%s)$" % CODE_WORDS.pattern, "seal": seal},
                                 buttons=[agent_card.button("Open sign-in page", "url", url=link),
                                          agent_card.button("Submit code", "reply", reply="Submit code", uses_input=True,
                                                            command=agent_card.reply(self.KIND, "agent",
                                                                                     "%s.%s" % (CODE, nonce)))])
        self.say(room, built, result_file, tapped)
        return "account-signin-started"

    def waiting_nonce(self) -> str:
        """The nonce of the sign-in waiting here, '' when none is."""
        try:
            return (self.sign_in_dir() / "card").read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def code_tapped(self, verb, sent, result_file) -> str:
        """"Submit code": the value typed into the card, taken once from the bridge's store for this very click,
        opened with this sign-in's key (bound to the card and the action tapped) and handed only to the sign-in
        that card was made for. A value that does not open ends the sign-in; it never reaches `give_code`."""
        agent_card, _ = connector_cards._core()
        click = agent_card.card_click(sent) or {}
        code = str(card_input.take(cb.bridge_state(self.cfg), click.get("input_ref"), click).get(CODE_INPUT) or "")
        bound = CODE_VERB_RE.fullmatch(str(verb))
        if not code.strip() and not click.get("input_ref") and bound:
            # No sealed value at all (an app that cannot seal, or a plain value the bridge dropped): the card's
            # "encrypted box" is not true there, so this sign-in ends and says where to sign in instead.
            room, tapped = sent.get("channel_id"), card_desk.tapped_event(sent)
            mine = []
            accounts.give_checked(self.sign_in_dir(), lambda: mine.append(1) or accounts.END
                                  if bound.group(1) == self.waiting_nonce() else None)
            if mine:
                self.say(room, self.card("error", NO_SEALED_VALUE), result_file, tapped)
                return "account-signin-no-sealed-value"
        if not code.strip():
            self.publish(result_file, self.quoted(NO_CODE) + "\n")
            return "account-signin-no-code"
        why = {}

        def check():
            """Under the sign-in's lock: this card is the one waiting, and its key opens the value."""
            if not bound or bound.group(1) != self.waiting_nonce():
                why["said"] = "stale"
                return None
            opened = card_seal.open_value(self.sign_in_dir() / accounts.SEAL_FILE, code.strip(),
                                          card_seal.binding(click.get("card_id", ""), click.get("action", "")))
            if opened is None or not CODE_WORDS.fullmatch(opened.strip()):
                # Ended here, under the lock: a sign-in started after this one is never the one ended.
                why["said"] = "unsealed" if opened is None else "bad"
                return accounts.END
            return opened

        room, tapped = sent.get("channel_id"), card_desk.tapped_event(sent)
        ok, failed = accounts.give_checked(self.sign_in_dir(), check)
        if why.get("said") == "stale":
            # A card of an earlier sign-in: the value is dropped, and the sign-in waiting now is left alone.
            self.say(room, self.card("error", STALE_CODE), result_file, tapped)
            return "account-signin-stale"
        if why:
            words = UNSEALED if why["said"] == "unsealed" else ("That is not the code the sign-in page shows; start "
                                                                 "again with Add account….")
            self.say(room, self.card("error", words), result_file, tapped)
            return "account-signin-unsealed" if why["said"] == "unsealed" else "account-signin-bad-code"
        if not ok:
            self.say(room, self.card("error", "The sign-in did not finish: %s" % failed), result_file, tapped)
            return "account-signin-failed"
        text, refused = self.status()
        self.say(room, self.card("done", "Signed in. %s New conversations use this account." % text,
                                 signed_out=refused), result_file, tapped)
        return "account-signed-in"

    def tapped(self, verb, sent, result_file) -> str:
        """"Switch account": the saved accounts to switch to, in the card's Account menu, shown in place of the
        card tapped. "Add account…": a sign-in started here, its code typed into the card (`sign_in`). A saved
        account's key: ask the app to switch to it (`use`)."""
        if verb == "add":
            return self.sign_in(sent, result_file)
        if verb == "switch":
            # From the phone (owner 11-27): never "open this on the computer". Accounts switchable here are offered
            # in place; a new one is "Add account…" in the same menu.
            text, refused = self.status()
            offered = self.offers()             # after status(): the account in use decides what is offered
            self.say(sent.get("channel_id"), self.card("pending", "%s %s" % (text, PICK if offered else self.none_here()),
                                                       ask=True, signed_out=refused, offered=offered),
                     result_file, card_desk.tapped_event(sent))
            return "account-picks" if offered else "account-none-here"
        if str(verb or "").startswith(CODE):
            return self.code_tapped(verb, sent, result_file)
        if verb in (account_switch.REMOVE, account_switch.RM_KEEP) \
                or str(verb or "").startswith((account_switch.RM, account_switch.RM_OK)):
            return self.remove_saved(str(verb), sent, result_file)
        if KEY_RE.fullmatch(str(verb or "")):
            return self.use(verb, sent, result_file)
        self.publish(result_file, self.quoted(account_switch.EXPIRED_NO_CARD) + "\n")
        return "account-unknown"

    def removable(self) -> dict:
        """{key: address} of the saved accounts that can be removed from the card: all of this agent's, where
        the app on this computer removes Claude Code accounts on request (its marker) and the agent's config
        folder is its own. {} anywhere else, so the menu has no "Remove an account…"."""
        try:
            if not account_request.consumer_removes(config_dir_for_switch(self.cfg), RUNTIME):
                return {}
            return dict(saved_accounts(self.cfg))
        except Exception as e:  # noqa: BLE001 - fail closed: the menu without the item
            self.log("removal not checked:", type(e).__name__)
            return {}

    def remove_saved(self, verb: str, sent, result_file) -> str:
        """The owner's taps that remove a saved account: "Remove an account…" (which one), an account (a card
        that says what removing it does, and asks), "Remove" (the request for the app) and "Cancel". Removing
        the one in use moves to another saved account first; with none, the card says the agent is signed out."""
        room, tapped = str(sent.get("channel_id") or ""), card_desk.tapped_event(sent)
        if not self.offered(tapped, verb):
            self.publish(result_file, self.quoted(UNMATCHED) + "\n")
            return "account-unknown"
        using, _ = self.status()
        if verb == account_switch.RM_KEEP:
            self.say(room, self.choice("info", REMOVE_KEPT % using), result_file, tapped)
            return "account-remove-kept"
        saved = self.removable()
        current = "" if self.seen.get("proxy") else str(self.seen.get("email") or "").strip().lower()
        if verb == account_switch.REMOVE:
            if not saved:
                self.say(room, self.choice("info", REMOVE_NONE), result_file, tapped)
                return "account-remove-none"
            self.say(room, self.choice("pending", REMOVE_WHICH, [(account_switch.KEEP_LABEL, account_switch.RM_KEEP)],
                                       account_switch.remove_menu(saved, current)), result_file, tapped)
            return "account-remove-which"
        confirmed = verb.startswith(account_switch.RM_OK)
        # The confirm card's verb says what the card said: "rmok-<key>" (not in use), ".<then>" (moves there), ".-".
        key, _, named = verb[len(account_switch.RM_OK if confirmed else account_switch.RM):].partition(".")
        email = saved.get(key) if KEY_RE.fullmatch(key) else ""
        if not email:
            self.say(room, remote.note("error", NOT_SAVED), result_file, tapped)
            return "account-not-saved"
        in_use = bool(current) and email.lower() == current
        others = sorted(((e.lower(), k, e) for k, e in saved.items() if k != key))
        then = others[0] if in_use and others else None
        if not confirmed:
            text = (REMOVE_MOVES % (email, then[2]) if then else REMOVE_STOPS % email) if in_use \
                else REMOVE_OTHER % (email, using)
            ok = account_switch.RM_OK + key + (("." + then[1] if then else account_switch.RM_SIGNS_OUT) if in_use else "")
            self.say(room, self.choice("pending", text, [(account_switch.REMOVE_LABEL, ok),
                                                         (account_switch.KEEP_LABEL, account_switch.RM_KEEP)]),
                     result_file, tapped)
            return "account-remove-confirm"
        # Only what the card said is done: forgetting one not in use, the move it named, or the sign-out it warned of.
        signs_out = "." + named == account_switch.RM_SIGNS_OUT
        then = next((o for o in others if o[1] == named), None) if in_use and named and not signs_out else None
        if in_use != bool(named) or (in_use and not signs_out and not then):
            self.say(room, remote.note("error", REMOVE_CHANGED), result_file, tapped)
            return "account-remove-changed"
        kind = "moved" if then else "stopped" if in_use else "other"
        try:
            config_dir = config_dir_for_switch(self.cfg)
            nonce = remote.publish(self.root, config_dir, key, email, room, tapped, self.bridge_state, self.log,
                                   claude=str(self.cfg.get("CLAUDE") or ""),
                                   removal={"kind": kind, "then": then[1] if then else None,
                                            "then_label": then[2] if then else ""})
        except accounts.Refused as e:
            self.say(room, remote.note("error", "Could not remove: %s" % e), result_file, tapped)
            return "account-refused"
        except OSError as e:
            self.log("removal request not written:", "%s: %s" % (type(e).__name__, str(e)[:200]))
            self.say(room, remote.note("error", "Could not remove: the request for the app could not be written."),
                     result_file, tapped)
            return "account-not-asked"
        if nonce is None:
            self.say(room, remote.note("info", remote.busy_words(self.root, config_dir)), result_file, tapped)
            return "account-busy"
        text = REMOVE_ASKED % email
        if not remote.start(self.root, nonce, self.popen):
            text += " I could not start watching for the app's answer, so I won't confirm here."
        self.say(room, remote.note("pending", text), result_file, tapped)
        return "account-removing"

    def offered(self, event: str, key: str) -> bool:
        """Whether the card at `event` is one this agent posted that offers `key` (its issued record)."""
        agent_card, issued_cards = connector_cards._core()
        entry = issued_cards.live(Path(self.root), event) if event else None
        return bool(entry) and agent_card.reply(self.KIND, "agent", key) in entry["offers"].values()

    def use(self, key, sent, result_file) -> str:
        """The owner picked "Use <address>" in the menu of a card that offered it: write the app's switch request, show
        "Switching to <address>…" in place of the card, and leave the answer to its watcher (`account_remote`)."""
        room, tapped = str(sent.get("channel_id") or ""), card_desk.tapped_event(sent)
        if not self.offered(tapped, key):
            self.publish(result_file, self.quoted(UNMATCHED) + "\n")
            return "account-unknown"
        email = saved_accounts(self.cfg).get(key)
        if not email:
            self.say(room, remote.note("error", NOT_SAVED), result_file, tapped)
            return "account-not-saved"
        try:
            config_dir = config_dir_for_switch(self.cfg)
            nonce = remote.publish(self.root, config_dir, key, email, room, tapped, self.bridge_state, self.log,
                                   claude=str(self.cfg.get("CLAUDE") or ""))
        except accounts.Refused as e:
            self.say(room, remote.note("error", "Could not switch: %s" % e), result_file, tapped)
            return "account-refused"
        except OSError as e:
            self.log("switch request not written:", "%s: %s" % (type(e).__name__, str(e)[:200]))
            self.say(room, remote.note("error", "Could not switch: the request for the app could not be written."),
                     result_file, tapped)
            return "account-not-asked"
        if nonce is None:
            self.say(room, remote.note("info", remote.busy_words(self.root, config_dir)), result_file, tapped)
            return "account-busy"
        text = "Switching to %s…" % email
        if not remote.start(self.root, nonce, self.popen):
            text += " I could not start watching for the app's answer, so I won't confirm here."
        self.say(room, remote.note("pending", text), result_file, tapped)
        return "account-switching"


def cards(root, cfg: dict, publish, log, run=None) -> list:
    """The account card once per way of asking for it ("/account", "/login")."""
    return [AccountCard(root, cfg, publish, log, ask=a, run=run) for a in ASKS]
