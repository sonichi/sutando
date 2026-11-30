"""Antigravity's account card, in the owner's DM with the agent (Commons "switch account / API key", part A).

The owner says "switch account" or "use API key" (in English or Chinese, or /account, or the turn answers
with the account card's mark) and gets a card with "Switch account" and "Use API key" (plus "Stop using API
key" while a key is saved). Its words are English only. The card carries `account_controls`: in the desktop
app, on the computer that runs the agent, the owner switches account or enters a key right in the card
(nothing typed there reaches the room); elsewhere the client says where to open it. It is a card
of card_desk's `Desk`, asked for and tapped as the Codex account card is (account_switch): only the owner's
tap in their DM acts.

No secret is ever taken in chat: every card reply and card input in the web client is sent as a room
message, so neither a sign-in code nor a key may travel that way.

- "Switch account" (for a client without the in-card controls) says to open the card on the computer that
  runs the agent, where the desktop runs `agy acp --login` headless and takes the code in the card. agy
  keeps one Google sign-in per Mac, so this moves every Antigravity agent here; the card says so. The next
  owner turn reads which account agy authenticated (`applyAuthResult` in agy's own log, `signed_in_as`) and
  says when it changed.
- Where the desktop app on this computer takes switch requests (account_request's consumer marker in the
  agent's state folder), the card lists the Google accounts the app remembers (desktop_accounts.agy_saved). A
  pick is answered by a card that says the switch moves every Antigravity agent on this Mac; only its
  "Switch all" button writes the request, and the app's receipt is shown in its place (`tick`).
- "Use API key" says the same for the key field (the Keychain item gemini_key reads).
- "Stop using API key" deletes this agent's own Keychain item (gemini_key.clear_key).
- A sign-in code, a landing address with one, a Gemini key, or the bridge's redaction marker for one, sent
  in chat is never passed to agy (`carries_secret`): the owner is asked to delete the message.
- When a turn fails on agy's quota (RESOURCE_EXHAUSTED, "Individual quota reached", a 429), the connector
  posts this card (`quota_card`) in the owner's DM on its own, once per limit (quota_notice).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
import uuid
from pathlib import Path

from ... import (account_request, account_switch, card_desk, card_input, card_seal, connector_cards,
                 desktop_accounts)
from ...bounded_file_read import read_regular
from . import agy_signin, gemini_key

SWITCH, KEY, UNKEY = "switch", "key", "unkey"
LABELS = {SWITCH: "Switch account", KEY: "Use API key", UNKEY: "Stop using API key", "add": "Add account…"}
SHARED = ("Note: every Antigravity agent on this Mac shares one Google sign-in, so switching moves them all to "
          "the new account.")
# The card's own words; its marker and the line for another computer are the shared account card's.
BELOW = "Switch this agent's account or API key below."
RUNTIME = "antigravity"             # as the desktop's consumer marker names this runtime
ALL, KEEP = "all-", "keep"          # the confirm card's verbs: "all-<key>" switches, "keep" changes nothing
CONFIRM = ("Switch to %s? This changes the account of every Antigravity agent on this Mac, not only this one: "
           "they all share one Google sign-in.")
ALL_LABEL, KEEP_LABEL = "Switch all agents", "Cancel"
KEPT = "Nothing changed."
# Adding a Google account from any device: agy's own sign-in, run here, its code typed into the card's sealed box.
ADD, ADD_OK, CODE = "add", "addok", "code"
ADD_LABEL, ADD_OK_LABEL = "Add account…", "Sign in to another account"
CODE_INPUT = "code"
CODE_VERB_RE = re.compile(r"code\.([0-9a-f]{16})")
SEAL_FILE = "agy-sign-in.seal"      # under state/: this sign-in's private key (card_seal), opened once
ADD_CONFIRM = ("Sign in to another Google account? This changes the account of every Antigravity agent on this Mac, "
               "not only this one: they all share one Google sign-in. The account in use stays saved, so you can "
               "switch back to it.")
ADD_KEEPING = "Saving the account in use first, so you can switch back to it… The app on this computer does that."
ADD_TEXT = ("Open the sign-in page and sign in with the Google account you want. Then paste the code it shows into "
            "the box below and tap Submit code. The box is encrypted: only this agent can read the code, and it "
            "never appears in the chat. The code works once. Please don't send it as a message.")
ADD_FALLBACK = "Sign in to another Google account for %s"
ADD_NOT_KEPT = "The app on this computer could not save the account in use (%s), so I did not start a sign-in. Nothing was changed."
ADD_UNCLAIMED = ("The app on this computer did not pick this up: it is not running, or it is a version that cannot "
                 "add an Antigravity account from the phone yet. Nothing was changed.")
ADD_NOT_STARTED = "I could not start a sign-in: %s. Nothing was changed."
ADD_ELSEWHERE = ("Another Antigravity agent on this Mac is changing the account right now. Send /account again in a "
                 "minute.")
ADD_NO_LOCK = "this computer's account list could not be locked for the change"
ADD_CHANGED = ("The account on this Mac was changed while this sign-in waited, so I ended it before it replaced "
               "anything. Send /account to see the account in use, then start again with Add account….")
ADD_STALE = "That sign-in is no longer the one waiting; start again with Add account…."
ADD_NO_CODE = "Paste the code from the sign-in page into the box first."
ADD_UNSEALED = ("That code did not come encrypted for this sign-in, so I dropped it and ended the sign-in. Update "
                "the app you tapped from, or sign in on the computer.")
ADD_FAILED = "The sign-in did not finish, so the account was not changed. Start again with Add account…."
ADD_EXPIRED = "That sign-in was not finished in time, so I ended it. Nothing was changed."
ADD_DONE = ("Signed in. Every Antigravity agent on this Mac uses the new account from its next message. The app is "
            "saving it to the list now.")
ADDED = "Every Antigravity agent on this Mac now uses %s."
ADDED_UNLISTED = ("Signed in, but the app on this computer has not confirmed the new account is in its saved list. "
                  "Send /account to see the accounts saved here.")
# Removing a remembered Google account from the card. It is this Mac's one agy sign-in, so removing the one
# in use moves, or signs out, every Antigravity agent here: each card says so before anything is asked.
REMOVE_WHICH = "Which saved Google account should I remove from this computer?"
REMOVE_NONE = "No Google account is saved on this computer, so there is none to remove."
REMOVE_OTHER = "Remove %s from this computer? It is not the account in use. %s"
REMOVE_MOVES = ("Remove %s from this computer? Every Antigravity agent on this Mac is using it, so they all switch "
                "to %s first.")
REMOVE_STOPS = ("Remove %s from this computer? Every Antigravity agent on this Mac is using it and no other account "
                "is saved, so they will all be signed out and cannot answer until an account is added.")
REMOVE_KEPT = "Nothing was removed. %s"
REMOVE_CHANGED = "The saved accounts changed since that card, so nothing was removed. Send /account for a new card."
REMOVE_ASKED = "Removing %s… The app on this computer does it. Send /account to see which account I'm on."
REMOVED = "Removed %s from this computer."
REMOVED_MOVED = "Removed %s from this computer. Every Antigravity agent on this Mac now uses %s, from its next message."
REMOVED_STOPPED = ("Removed %s from this computer. Every Antigravity agent on this Mac is signed out: send /account "
                   "to add an account.")
REMOVE_REFUSED = "Could not remove %s: %s."
REMOVE_UNCLAIMED = ("The app on this computer did not pick this up: it is not running, or it is a version that cannot "
                    "remove Antigravity accounts from the phone yet. Nothing was removed.")
REMOVE_UNTOLD = ("The app on this computer has not said whether %s was removed. Send /account to see the accounts "
                 "saved here.")
SWITCH_FILE = "agy-switch.json"     # under state/: the pick waiting for the app's answer (one at a time)
SWITCH_UNCLAIMED_S, SWITCH_GIVE_UP_S = 90.0, 600.0
NOT_SAVED = "That account is no longer saved on this computer. Send /account for a new card."
SWITCH_BUSY = "A switch is already waiting for the app on this computer. Send /account again in a minute."
SWITCH_ASKED = ("Switching every Antigravity agent on this Mac to %s… The app on this computer makes the switch. "
                "Send /account to see which account I'm on.")
SWITCHED = "Every Antigravity agent on this Mac now uses %s, from its next message."
SWITCH_REFUSED = "Could not switch to %s: %s. Nothing was changed."
SWITCH_RESTARTED = "The app restarted during the switch. Send /account to see which account I'm on."
SWITCH_UNCLAIMED = ("The app on this computer did not pick this up: it is not running, or it is a version that cannot "
                    "switch Antigravity accounts from the phone yet. Nothing was changed.")
SWITCH_UNTOLD = ("The app on this computer has not said how the switch to %s ended. Send /account to see which "
                 "account I'm on.")
CONTROLS, elsewhere = account_switch.CONTROLS, account_switch.elsewhere
_MXID_RE = re.compile(r"^@[^\s:]+:\S+$")


STATE_NAME = "agy-account.json"
QUOTA_TEXT_MAX = 400     # a completed turn's text counts as agy's quota error only when it is this short
# Words that ask for this card beyond the shared ones (account_switch.asks_for_card): the API key's.
ASK_RE = re.compile(r"^\s*(?:(?:改)?用\s*api\s*key|use (?:an |a |the )?(?:gemini )?api key)\s*[。.!！?？]?\s*$", re.I)
KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]{35}")
REDACTED_KEY = "[REDACTED-Google API Key]"
KEY_IN_CHAT = ("This message looks like it has a sign-in code or an API key, so I did not pass it to Antigravity "
               "and did not keep it. Please delete it from the chat. Send /account instead: on the computer that "
               "runs me, the account card takes the code or the key without sending it to the chat.")
# agy's own error, at the opening of an answer or of a failed turn's error (after the request's name): the
# code or sentence, then its end or its detail. A sentence about one ("429 Too Many Requests is what...") is not it.
_QUOTA_ERROR = (r"(?:RESOURCE_EXHAUSTED(?=\s*(?:[:(\[.,]|$))|Individual quota reached(?=\s*(?:[:.!]|$))"
                r"|(?:HTTP\W{0,3})?429\W{1,3}Too Many Requests(?=\s*(?:[:.(]|$))|(?:status|code)\W{0,3}429(?=\s*(?:[:.,)]|$))"
                r"|you(?:'ve| have) exceeded your (?:current )?quota(?=\s*(?:[:.,!]|$)))")
QUOTA_ANSWER_RE = re.compile(r"\s*(?:error\W{1,3})?" + _QUOTA_ERROR, re.I)
QUOTA_DETAIL_RE = re.compile(r"\s*(?:session/\w+:\s*)?(?:error\W{1,3})?" + _QUOTA_ERROR, re.I)
# Google's sign-in code (4/0...), alone (a full stop may end it) or as a `code=` value, plain or %2F, with or
# without an address around it; not a path ("docs/4/...") nor another site's code.
_SIGN_IN_CODE = re.compile(r"(?<![\w/.\-])4/0[0-9A-Za-z_\-]{20,}(?![\w/]|\.\w)")
_CODE_URL = re.compile(r"(?:^|[?&\s])code=4(?:/|%2F)0[^&\s]{4,}", re.I)
_AUTH_LINE = re.compile(r"applyAuthResult: email=([^,\s]+@[^,\s]+)")


SIGNED_OUT_MARK = "is not signed in on this computer"   # the connector's NOT_SIGNED_IN, for session/new's -32000
SIGNED_OUT_TEXT = ("%s is not signed in on this computer, so I couldn't answer. Sign in below, then send your "
                   "message again.")
SIGNED_OUT_BODY = "%s is not signed in on this computer: open this DM in the desktop app there to sign in."


def signed_out_error(status, detail) -> bool:
    """Whether a turn failed because agy is not signed in (acp_host's not_signed_in on Authentication required)."""
    return status == "failed" and SIGNED_OUT_MARK in (detail or "")


def quota_error(status, text, detail) -> bool:
    """Whether a turn ended on agy's quota: a failed turn whose error says so, or a completed one whose
    (short) answer opens with that error, as agy has answered it. An answer that only mentions one is not."""
    said = (text or "").strip()
    answered = 0 < len(said) <= QUOTA_TEXT_MAX and bool(QUOTA_ANSWER_RE.match(said))
    if status == "completed":
        return answered
    # A failed turn's partial answer is judged as an answer too: only the error itself is searched.
    return status in ("failed", "refused") and (answered or bool(QUOTA_DETAIL_RE.match(detail or "")))


def asks_for_card(text) -> bool:
    return account_switch.asks_for_card(text) or (bool(ASK_RE.match(text or "")) and len(text or "") <= 60)


def carries_key(text) -> bool:
    """A Gemini API key, or the bridge's marker for one it redacted."""
    return bool(KEY_RE.search(text or "")) or REDACTED_KEY in (text or "")


def carries_secret(text) -> bool:
    """A Gemini API key or its redaction marker, a Google sign-in code (4/0A...), or an address carrying one."""
    said = text or ""
    return carries_key(said) or bool(_SIGN_IN_CODE.search(said)) or bool(_CODE_URL.search(said))


def signed_in_as(log_dir, pid) -> str:
    """The account agy process `pid` authenticated as, from its own log (`acp-server-<time>-<pid>.log`,
    `applyAuthResult: email=...`), shortened (account_switch.masked); '' when it says none. Only that line
    is read."""
    try:
        names = [n for n in os.listdir(log_dir) if n.startswith("acp-server-") and n.endswith("-%d.log" % int(pid))]
    except (OSError, TypeError, ValueError):
        return ""
    for name in sorted(names, reverse=True)[:1]:    # the newest only: an older log of a reused pid is another process
        try:
            with open(os.path.join(log_dir, name), encoding="utf-8", errors="replace") as f:
                found = [m.group(1) for m in (_AUTH_LINE.search(line) for line in f) if m]
        except OSError:
            continue
        if found:
            return account_switch.masked(found[-1])
    return ""


def agy_log_dir(env) -> str:
    """Where agy writes its logs by default: <HOME>/.gemini/antigravity-cli/log."""
    home = (env or {}).get("HOME") or os.path.expanduser("~")
    return os.path.join(home, ".gemini", "antigravity-cli", "log")


class AgyAccount:
    KIND, ASK, MARK, HINT, IN_DM = "account", "/account", account_switch.MARK, account_switch.HINT, account_switch.IN_DM
    asks = staticmethod(lambda text: asks_for_card(text))
    CARD_ID = account_switch.CARD

    def __init__(self, state_dir, bridge_state, name, agent_id, publish, quoted, log, saved=None, clear=None,
                 marker=None, root=None, app_dirs=None, acp_argv=None, child_env=None, signin=None):
        # The agent's own agy command and environment: its sign-in is run with them (agy_signin).
        self.acp_argv, self.child_env, self.signin = acp_argv, child_env, signin or agy_signin.SignIn
        # login: the sign-in running now. held: (keep nonce, card, sign-in nonce) until that card is delivered.
        # change: the Mac-wide lock's descriptor while this agent changes agy's sign-in.
        self.login, self.held, self.change = None, None, None
        # `root`: the agent's folder (its issued cards); the app reads a switch request in `state_dir`.
        self.root, self.app_dirs = root, app_dirs
        self.state_dir, self.bridge_state, self.name, self.agent_id = state_dir, bridge_state, name, agent_id or ""
        self.publish, self.quoted, self.log = publish, quoted, log
        self.saved = saved or (lambda: gemini_key.key_saved(self.agent_id))
        self.clear = clear or (lambda: gemini_key.clear_key(self.agent_id))
        self.marker = marker or (lambda: gemini_key.key_marker(self.agent_id))

    # ── state (no secret: the account's shortened name and when the quota card was last shown) ──
    def record(self) -> dict:
        try:
            with open(os.path.join(self.state_dir, STATE_NAME), encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    def keep(self, **changes) -> None:
        state = dict(self.record(), **changes)
        path = os.path.join(self.state_dir, STATE_NAME)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(state, f, sort_keys=True)
        os.replace(path + ".tmp", path)

    def usable(self) -> bool:
        return card_desk.usable(self.bridge_state)

    def keyed(self) -> bool:
        try:
            return bool(self.saved())
        except Exception as e:  # noqa: BLE001 - unknown reads as the sign-in, which agy falls back to
            self.log("Gemini API key not checked:", type(e).__name__)
            return False

    def key_marker(self) -> str:
        """This agent's own key item's change marker (gemini_key.key_marker): no secret, '' when none is saved."""
        return self.marker()

    def using(self, keyed=None) -> str:
        keyed = self.keyed() if keyed is None else keyed
        if keyed:
            return "I'm using this agent's own Gemini API key."
        who = str(self.record().get("account") or "")
        return "I'm using this computer's Google sign-in%s." % (" (%s)" % who if who else "")

    # ── the accounts the desktop app remembers (one list for this computer) ──
    def listed(self):
        """{key: address} of the Google accounts a pick can switch to; None where nothing takes a pick (no app
        watching this agent's folder), so the card keeps its "Switch account" button."""
        if not self.root or not account_request.consumer_takes(self.state_dir, RUNTIME):
            return None
        try:
            return desktop_accounts.agy_saved(self.app_dirs)
        except Exception as e:  # noqa: BLE001 - fail closed: the card as it is without the list
            self.log("saved accounts not read:", type(e).__name__)
            return None

    def current(self, saved, keyed) -> str:
        """The listed address agy last answered with (the one whose shortened form is the account kept); ''
        on the API key, when none is kept, or when two listed ones shorten alike."""
        who = "" if keyed else str(self.record().get("account") or "")
        same = [e for e in saved.values() if who and account_switch.masked(e) == who]
        return same[0] if len(same) == 1 else ""

    def auth_marker(self):
        """What the long-lived agy authenticated under: this agent's key marker and the app's last switch of the
        computer's sign-in (either moving starts agy afresh); None when the key could not be told."""
        key = self.marker()
        if key is None:
            return None
        try:
            switched = desktop_accounts.agy_switch_marker(self.app_dirs)
        except Exception:  # noqa: BLE001 - an unreadable list is no switch
            switched = ""
        return "%s|%s" % (key, switched) if switched else key

    def adds(self) -> bool:
        """Whether an account can be added from this card: the agent's agy command is known, and the app here
        keeps the account in use on request (without that it could not be switched back to)."""
        try:
            agy_signin.login_argv(self.acp_argv)
        except agy_signin.Refused:
            return False
        try:
            return bool(self.root) and account_request.consumer_keeps(self.state_dir, RUNTIME)
        except Exception as e:  # noqa: BLE001 - fail closed: the card says to sign in on the computer
            self.log("add account not checked:", type(e).__name__)
            return False

    def choice(self, state, text, actions, groups=None):
        """An account card that asks one thing: `actions` are (label, verb); `groups`, a menu to pick from."""
        agent_card, _ = connector_cards._core()
        buttons = [agent_card.button(label, "reply", reply=label, command=agent_card.reply("account", "agent", verb))
                   for label, verb in actions]
        return agent_card.build(account_switch.CARD, state, title="Antigravity account",
                                body="Account of %s" % self.name, text=text,
                                **({"buttons": buttons} if buttons else {}), **({"groups": groups} if groups else {}))

    def card(self, state, text, menu=False, keyed=False, url="", saved=None, confirm=""):
        agent_card, _ = connector_cards._core()
        buttons, groups = [], None
        add = ADD if menu and self.adds() else SWITCH       # "Add account…": the sign-in here, else on the computer
        if confirm:
            buttons = [agent_card.button(ALL_LABEL, "reply", reply=ALL_LABEL,
                                         command=agent_card.reply("account", "agent", ALL + confirm)),
                       agent_card.button(KEEP_LABEL, "reply", reply=KEEP_LABEL,
                                         command=agent_card.reply("account", "agent", KEEP))]
        if menu and saved:
            # The desktop's dropdown; "Add account…" is the sign-in on the computer (SWITCH).
            groups = account_switch.account_menu(saved, self.current(saved, keyed), add_verb=add,
                                                 remove=self.removes())
            buttons = [agent_card.button(LABELS[v], "reply", reply=LABELS[v],
                                         command=agent_card.reply("account", "agent", v))
                       for v in ((KEY, UNKEY) if keyed else (KEY,))]
        elif menu:
            verbs = (add, KEY, UNKEY) if keyed else (add, KEY)
            buttons = [agent_card.button(LABELS[v], "reply", reply=LABELS[v],
                                         command=agent_card.reply("account", "agent", v)) for v in verbs]
        if url:
            buttons.append(agent_card.button("Open sign-in page", "url", url=url))
        # The confirm card acts (its buttons are taps on the account card), so it is one, not a notice.
        body, built = agent_card.build(account_switch.CARD if menu or confirm else account_switch.NOTE, state,
                                       title="Antigravity account", body="Account of %s" % self.name, text=text,
                                       **({"buttons": buttons} if buttons else {}),
                                       **({"groups": groups} if groups else {}))
        if menu:
            # The marker the desktop app draws this agent's account controls from; older clients ignore it.
            marker = {"runtime": "antigravity"}
            if _MXID_RE.match(self.agent_id):
                marker["agent"] = self.agent_id
            built = dict(built, **{CONTROLS: marker})
        return body, built

    def signed_out_card(self):
        """The card for a turn agy refused as signed out: the desktop draws this agent's sign-in in it (the
        `account_controls` marker, `signed_out` on); a client without it shows the text or the body."""
        agent_card, _ = connector_cards._core()
        body, built = agent_card.build(account_switch.NOTE, "pending", title="Antigravity account",
                                       body=SIGNED_OUT_BODY % self.name, text=SIGNED_OUT_TEXT % self.name)
        marker = {"runtime": "antigravity", "signed_out": True}
        if _MXID_RE.match(self.agent_id):
            marker["agent"] = self.agent_id
        return body, dict(built, **{CONTROLS: marker})

    def menu(self, lead=""):
        keyed = self.keyed()
        saved = self.listed()
        note = " " + SHARED if saved else ""
        return self.card("pending", "%s%s %s%s" % (lead + " " if lead else "", self.using(keyed), BELOW, note),
                         menu=True, keyed=keyed, saved=saved)

    def post(self, room, built, key: str = "", edit: str = "", below: bool = False) -> bool:
        return card_desk.post(self.bridge_state, room, built, self.log, key=key, edit=edit, below=below)

    def say(self, room, built, result_file, edit: str = "") -> None:
        posted = self.post(room, built, edit=edit, below=bool(edit))
        self.publish(result_file, account_switch.ANSWERED if posted else self.quoted(built[1]["text"]) + "\n")

    # ── card_desk's card ──
    def offer(self, sent, result_file) -> str:
        self.say(sent.get("channel_id"), self.menu(), result_file)
        return "account-card"

    def asked_for(self, words, sent, result_file) -> str:
        return self.offer(sent, result_file)

    def expired(self, sent, result_file) -> str:
        fresh = self.post(sent.get("channel_id"), self.menu())
        self.publish(result_file, self.quoted(account_switch.EXPIRED if fresh else account_switch.EXPIRED_NO_CARD) + "\n")
        return "account-card-expired"

    # ── a pick of a saved account: confirmed first, then asked of the app ──
    def offered(self, sent, verb) -> bool:
        """Whether the owner tapped, in their DM, a card of this agent's that offers `verb`."""
        agent_card, issued_cards = connector_cards._core()
        if agent_card.owner_may_act(sent) is not None or card_desk.in_room(sent) or not self.root:
            return False
        entry = issued_cards.live(Path(self.root), card_desk.tapped_event(sent))
        return bool(entry) and agent_card.reply("account", "agent", verb) in entry["offers"].values()

    # ── removing a remembered account ──
    def removes(self) -> bool:
        """Whether the app on this computer removes a remembered Antigravity account on request (its marker)."""
        try:
            return bool(self.root) and account_request.consumer_removes(self.state_dir, RUNTIME)
        except Exception as e:  # noqa: BLE001 - fail closed: the menu without "Remove an account…"
            self.log("removal not checked:", type(e).__name__)
            return False

    def remove_saved(self, verb, sent, result_file) -> str:
        """The owner's taps that remove a remembered account: "Remove an account…" (which one), an account (a
        card that says what removing it does to every Antigravity agent here, and asks), "Remove" and "Cancel"."""
        room, tapped = str(sent.get("channel_id") or ""), card_desk.tapped_event(sent)
        if not self.offered(sent, verb):
            self.publish(result_file, self.quoted(account_switch.UNMATCHED) + "\n")
            return "account-unknown"
        keyed = self.keyed()
        if verb == account_switch.RM_KEEP:
            self.say(room, self.choice("info", REMOVE_KEPT % self.using(keyed), []), result_file, tapped)
            return "account-remove-kept"
        saved = (self.listed() or {}) if self.removes() else {}
        current = self.current(saved, keyed).strip().lower()
        if verb == account_switch.REMOVE:
            if not saved:
                self.say(room, self.choice("info", REMOVE_NONE, []), result_file, tapped)
                return "account-remove-none"
            self.say(room, self.choice("pending", REMOVE_WHICH, [(account_switch.KEEP_LABEL, account_switch.RM_KEEP)],
                                       account_switch.remove_menu(saved, current)), result_file, tapped)
            return "account-remove-which"
        confirmed = verb.startswith(account_switch.RM_OK)
        # The confirm card's verb says what the card said: "rmok-<key>" (not in use), ".<then>" (moves there), ".-".
        key, _, named = verb[len(account_switch.RM_OK if confirmed else account_switch.RM):].partition(".")
        email = saved.get(key) if account_switch.KEY_RE.fullmatch(key) else ""
        if not email:
            self.say(room, self.card("error", NOT_SAVED), result_file, tapped)
            return "account-not-saved"
        in_use = bool(current) and email.lower() == current
        others = sorted(((e.lower(), k, e) for k, e in saved.items() if k != key))
        then = others[0] if in_use and others else None
        if not confirmed:
            text = (REMOVE_MOVES % (email, then[2]) if then else REMOVE_STOPS % email) if in_use \
                else REMOVE_OTHER % (email, self.using(keyed))
            ok = account_switch.RM_OK + key + (("." + then[1] if then else account_switch.RM_SIGNS_OUT) if in_use else "")
            self.say(room, self.choice("pending", text, [(account_switch.REMOVE_LABEL, ok),
                                                         (account_switch.KEEP_LABEL, account_switch.RM_KEEP)]),
                     result_file, tapped)
            return "account-remove-confirm"
        # Only what the card said is done: forgetting one not in use, the move it named, or the sign-out it warned of.
        signs_out = "." + named == account_switch.RM_SIGNS_OUT
        then = next((o for o in others if o[1] == named), None) if in_use and named and not signs_out else None
        if in_use != bool(named) or (in_use and not signs_out and not then):
            self.say(room, self.card("error", REMOVE_CHANGED), result_file, tapped)
            return "account-remove-changed"
        if self.busy():
            self.say(room, self.card("info", SWITCH_BUSY), result_file, tapped)
            return "account-busy"
        if self.hold_change() == "busy":
            self.say(room, self.card("info", ADD_ELSEWHERE), result_file, tapped)
            return "account-busy"
        nonce = str(uuid.uuid4())
        try:
            self.delegate(nonce)
            account_request.write_removal(self.state_dir, key, then[1] if then else None, nonce, time.time(),
                                          signs_out=signs_out)
        except OSError as e:
            self.settle()
            self.log("removal request not written:", type(e).__name__)
            self.say(room, self.card("error", "Could not remove: the request for the app could not be written."),
                     result_file, tapped)
            return "account-not-asked"
        self.keep_switch({"nonce": nonce, "email": email, "room": room, "edit": tapped, "at": time.time(),
                          "remove": "moved" if then else "stopped" if in_use else "other",
                          "then": then[2] if then else ""})
        self.say(room, self.card("pending", REMOVE_ASKED % email), result_file, tapped)
        return "account-removing"

    def remove_tick(self, rec, now) -> str:
        """The app's answer to a removal, shown in place of the "Removing…" card; '' while it still waits. Only
        the receipt says it was removed, and only what it says happened is said."""
        nonce, email, at = rec["nonce"], str(rec.get("email") or ""), float(rec.get("at") or 0)
        receipt = os.path.join(self.state_dir, account_request.RESULT % nonce)
        text, _ = read_regular(receipt, account_request.FILE_MAX, follow=False)
        said, moved = None, None
        if text is not None:
            data = account_request._parsed(text, nonce)
            if data.get("unknown") is True or data.get("unreadable"):
                said = ("info", REMOVE_UNTOLD % email)
            elif data.get("ok"):
                kind, then = rec["remove"], str(rec.get("then") or "")
                said = ("done", REMOVED_MOVED % (email, then) if kind == "moved"
                        else REMOVED_STOPPED % email if kind == "stopped" else REMOVED % email)
                moved = then if kind == "moved" else "" if kind == "stopped" else None
            else:
                why = account_request.one_line(data.get("error") or "the app refused")
                said = ("error", REMOVE_REFUSED % (email, why.rstrip(".")))
        elif account_request.request_nonce(self.state_dir) == nonce and now - at >= SWITCH_UNCLAIMED_S:
            if account_request.withdraw(self.state_dir, nonce):
                said = ("error", REMOVE_UNCLAIMED)
        elif now - at >= SWITCH_GIVE_UP_S:
            Path(self.state_dir, account_request.CLAIMED % nonce).unlink(missing_ok=True)
            said = ("info", REMOVE_UNTOLD % email)
        if said is None:
            return ""
        if not self.post(rec.get("room"), self.card(*said), key="agy-remove:" + nonce, edit=str(rec.get("edit") or "")):
            return ""       # told on a later look
        if text is not None:
            Path(receipt).unlink(missing_ok=True)
        if moved is not None:
            self.keep(account=account_switch.masked(moved) if moved else "")
        self.keep_switch({})
        self.settle()
        self.log("account removal ->", said[0])
        return said[1]

    def pick(self, key, sent, result_file) -> str:
        """The owner picked saved account `key`: nothing is asked of the app yet. The card in its place says what
        the switch changes (every Antigravity agent here) and offers it."""
        room, tapped = str(sent.get("channel_id") or ""), card_desk.tapped_event(sent)
        if not self.offered(sent, key):
            self.publish(result_file, self.quoted(account_switch.UNMATCHED) + "\n")
            return "account-unknown"
        email = (self.listed() or {}).get(key)
        if not email:
            self.say(room, self.card("error", NOT_SAVED), result_file, tapped)
            return "account-not-saved"
        self.say(room, self.card("pending", CONFIRM % email, confirm=key), result_file, tapped)
        return "account-confirm"

    def switch_all(self, key, sent, result_file) -> str:
        """The owner confirmed the switch to saved account `key`: the request for the app (account_request's, in
        this agent's state folder), one at a time, and the card that says it is waiting."""
        room, tapped = str(sent.get("channel_id") or ""), card_desk.tapped_event(sent)
        if not account_switch.KEY_RE.fullmatch(key) or not self.offered(sent, ALL + key):
            self.publish(result_file, self.quoted(account_switch.UNMATCHED) + "\n")
            return "account-unknown"
        email = (self.listed() or {}).get(key)
        if not email:
            self.say(room, self.card("error", NOT_SAVED), result_file, tapped)
            return "account-not-saved"
        # One change at a time, this agent's own included: while its "Add account" sign-in waits for its code, or
        # any request of its still waits for the app, a switch is refused and nothing is written.
        if self.busy():
            self.say(room, self.card("info", SWITCH_BUSY), result_file, tapped)
            return "account-busy"
        # Another agent adding an account on this Mac holds the lock: a switch waits for it. Where there is
        # nothing to lock, a switch goes on as before (the app makes it, one at a time).
        if self.hold_change() == "busy":
            self.say(room, self.card("info", ADD_ELSEWHERE), result_file, tapped)
            return "account-busy"
        nonce = str(uuid.uuid4())
        try:
            self.delegate(nonce)
            account_request.write_request(self.state_dir, key, nonce, time.time())
        except OSError as e:
            self.settle()
            self.log("switch request not written:", type(e).__name__)
            self.say(room, self.card("error", "Could not switch: the request for the app could not be written."),
                     result_file, tapped)
            return "account-not-asked"
        self.keep_switch({"nonce": nonce, "email": email, "room": room, "edit": tapped, "at": time.time()})
        self.say(room, self.card("pending", SWITCH_ASKED % email), result_file, tapped)
        return "account-switching"

    def delegate(self, nonce: str = "") -> None:
        """Name in the lock this agent holds the one request the app may carry out for it (none without a
        nonce). Not holding the lock, nothing is written: the app then treats the request as anyone's."""
        if self.change is not None:
            desktop_accounts.agy_change_delegate(self.change, self.agent_id, nonce)

    def keep_switch(self, rec) -> None:
        path = os.path.join(self.state_dir, SWITCH_FILE)
        if not rec:
            Path(path).unlink(missing_ok=True)
            try:
                self.delegate()         # that request is over: the lock, if still held, names none
            except OSError as e:
                self.log("lock not updated:", type(e).__name__)
            return
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(rec, f, sort_keys=True)
        os.replace(path + ".tmp", path)

    def switch_waiting(self) -> dict:
        try:
            with open(os.path.join(self.state_dir, SWITCH_FILE), encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            return {}
        return rec if isinstance(rec, dict) and account_request.NONCE_RE.fullmatch(str(rec.get("nonce") or "")) else {}

    def tick(self, now=None) -> str:
        """The pick waiting for the app: its answer (the receipt in this agent's state folder), shown in place of the
        "Switching…" card; what was told, '' while it still waits. Only the receipt says the switch was made."""
        self.end_stale_sign_in()
        rec = self.switch_waiting()
        if not rec or not self.root:
            self.settle()
            return ""
        now = time.time() if now is None else now
        if rec.get("op") == "keep":
            return self.keep_tick(rec, now)
        if rec.get("remove"):
            return self.remove_tick(rec, now)
        nonce, email, at = rec["nonce"], str(rec.get("email") or ""), float(rec.get("at") or 0)
        receipt = os.path.join(self.state_dir, account_request.RESULT % nonce)
        text, _ = read_regular(receipt, account_request.FILE_MAX, follow=False)
        said, switched = None, ""
        if text is not None:
            data = account_request._parsed(text, nonce)
            if data.get("unknown") is True or data.get("unreadable"):
                said = ("info", SWITCH_RESTARTED)
            elif data.get("ok"):
                switched = account_switch.shown(desktop_accounts.email_only(data["label"])) or email
                said = ("done", SWITCHED % switched)
            else:
                why = account_request.one_line(data.get("error") or "the app refused")
                said = ("error", SWITCH_REFUSED % (email, why.rstrip(".")))
        elif account_request.request_nonce(self.state_dir) == nonce and now - at >= SWITCH_UNCLAIMED_S:
            if account_request.withdraw(self.state_dir, nonce):
                said = ("error", SWITCH_UNCLAIMED)
        elif now - at >= SWITCH_GIVE_UP_S:
            # This pick's claim, never answered: it no longer holds later picks back.
            Path(self.state_dir, account_request.CLAIMED % nonce).unlink(missing_ok=True)
            said = ("info", SWITCH_UNTOLD % email)
        if said is None:
            return ""
        if not self.post(rec.get("room"), self.card(*said), key="agy-switch:" + nonce, edit=str(rec.get("edit") or "")):
            return ""       # told on a later look
        if text is not None:
            Path(receipt).unlink(missing_ok=True)
        if switched:
            self.keep(account=account_switch.masked(switched))      # the card said it; the next turn need not
        self.keep_switch({})
        self.settle()
        self.log("account switch ->", said[0])
        return said[1]

    # ── adding a Google account: agy's own sign-in, its code typed into the card's sealed box ──
    def busy(self) -> bool:
        """A request of this agent's waits for the app, or a sign-in runs: one change at a time."""
        account_request.retire_claims(self.state_dir, SWITCH_GIVE_UP_S)
        return bool(account_request.request_nonce(self.state_dir) is not None
                    or account_request.claimed_any(self.state_dir) or self.switch_waiting()
                    or (self.login and self.login["run"].alive()))

    def hold_change(self) -> str:
        """Take the Mac-wide lock for a change to agy's one sign-in: "" once held, else why not ("busy": another
        agent holds it; "none": there is nothing to lock). Held until the change is over (`settle`)."""
        if self.change is not None:
            return ""
        try:
            self.change = desktop_accounts.agy_change_lock(self.app_dirs, self.agent_id)
        except Exception as e:  # noqa: BLE001 - no lock is no change
            self.log("account change lock not taken:", type(e).__name__)
            return "none"
        return "" if self.change is not None else "busy"

    def settle(self) -> None:
        """Let the lock go once nothing of this agent's change is left: no sign-in, no request waiting."""
        if self.change is not None and not self.login and not self.switch_waiting():
            desktop_accounts.agy_change_unlock(self.change)
            self.change = None

    def switch_mark(self) -> str:
        try:
            return desktop_accounts.agy_switch_marker(self.app_dirs)
        except Exception:  # noqa: BLE001 - an unreadable list is its own answer
            return "?"

    def ask_keep(self, stage: str, room: str, edit: str) -> bool:
        """Ask the app to keep the account agy is signed in with; False when the request could not be written."""
        nonce = str(uuid.uuid4())
        try:
            self.delegate(nonce)
            account_request.write_keep(self.state_dir, nonce, time.time())
        except OSError as e:
            self.log("keep request not written:", type(e).__name__)
            return False
        self.keep_switch({"nonce": nonce, "op": "keep", "stage": stage, "room": room, "edit": edit, "at": time.time()})
        return True

    def add_account(self, verb, sent, result_file) -> str:
        """"Add account…" asks first (the sign-in moves every Antigravity agent on this Mac); its yes asks the app
        to keep the account in use, and the sign-in starts once the app has (`keep_tick`)."""
        room, tapped = str(sent.get("channel_id") or ""), card_desk.tapped_event(sent)
        if not self.offered(sent, verb):
            self.publish(result_file, self.quoted(account_switch.UNMATCHED) + "\n")
            return "account-unknown"
        if not self.adds():
            self.say(room, self.card("info", "%s Never send a sign-in code in this chat. %s"
                                     % (elsewhere(self.name), SHARED)), result_file, tapped)
            return "account-switch-where"
        if verb == ADD:
            self.say(room, self.choice("pending", ADD_CONFIRM, [(ADD_OK_LABEL, ADD_OK), (KEEP_LABEL, KEEP)]),
                     result_file, tapped)
            return "account-add-confirm"
        if self.busy():
            self.say(room, self.card("info", SWITCH_BUSY), result_file, tapped)
            return "account-busy"
        # From here to the new account's listing, no other Antigravity agent on this Mac changes the sign-in.
        held = self.hold_change()
        if held:
            self.say(room, self.card("info", ADD_ELSEWHERE) if held == "busy"
                     else self.card("error", ADD_NOT_STARTED % ADD_NO_LOCK), result_file, tapped)
            return "account-busy" if held == "busy" else "account-not-asked"
        if not self.ask_keep("before", room, tapped):
            self.settle()
            self.say(room, self.card("error", ADD_NOT_STARTED % "the request for the app could not be written"),
                     result_file, tapped)
            return "account-not-asked"
        self.say(room, self.card("pending", ADD_KEEPING), result_file, tapped)
        return "account-add-keeping"

    def keep_tick(self, rec, now) -> str:
        """The app's answer to a keep. Before a sign-in: start it and show its page and sealed box, or say why
        not. After one: name the account now in use."""
        nonce, before = rec["nonce"], rec.get("stage") == "before"
        room, at = str(rec.get("room") or ""), float(rec.get("at") or 0)
        receipt = os.path.join(self.state_dir, account_request.RESULT % nonce)
        text, _ = read_regular(receipt, account_request.FILE_MAX, follow=False)
        built = None
        if text is not None:
            data = account_request._parsed(text, nonce)
            kept = account_switch.shown(desktop_accounts.email_only(str(data.get("label") or ""))) if data.get("ok") else ""
            if before:
                built = self.sign_in_card(rec, room) if data.get("ok") else self.card(
                    "error", ADD_NOT_KEPT % account_request.one_line(data.get("error") or "it did not say why").rstrip("."))
            elif kept:
                self.keep(account=account_switch.masked(kept))
                built = self.card("done", ADDED % kept)
            else:
                built = self.card("info", ADDED_UNLISTED)
        elif account_request.request_nonce(self.state_dir) == nonce and now - at >= SWITCH_UNCLAIMED_S:
            if account_request.withdraw(self.state_dir, nonce):
                built = self.card("error", ADD_UNCLAIMED) if before else self.card("info", ADDED_UNLISTED)
        elif now - at >= SWITCH_GIVE_UP_S:
            Path(self.state_dir, account_request.CLAIMED % nonce).unlink(missing_ok=True)
            built = self.card("error", ADD_UNCLAIMED) if before else self.card("info", ADDED_UNLISTED)
        if built is None:
            return ""
        # A sign-in's card keeps one delivery key however often it is sent; the word that it ended has its own,
        # so it is shown even where that card did arrive.
        ended = bool(rec.get("started")) and not (self.held and self.held[1] is built)
        if not self.post(room, built, key="agy-keep%s:%s" % ("-ended" if ended else "", nonce),
                         edit=str(rec.get("edit") or "")):
            return ""       # told on a later look
        if text is not None:
            Path(receipt).unlink(missing_ok=True)
        self.held = None
        self.keep_switch({})
        self.settle()
        self.log("account keep ->", built[1].get("state") or "")
        return built[1]["text"]

    def sign_in_card(self, rec, room):
        """The card of the one sign-in this keep's answer starts. A card that could not be delivered is sent
        again as it is: the sign-in behind it is never started twice. Once that sign-in is over (out of time,
        its process gone, the connector restarted), the card says so and a new tap is needed."""
        held = self.held
        if held and held[0] == rec["nonce"]:
            login = self.login
            if login and login["nonce"] == held[2] and login["run"].alive() and not login["run"].expired():
                return held[1]
            self.end_sign_in()
            return self.card("error", ADD_EXPIRED)
        if rec.get("started"):
            return self.card("error", ADD_EXPIRED)
        built = self.start_sign_in(room)
        if self.login:
            # The account list as it stands now: a change to it before the code is in ends this sign-in.
            self.login["marker"] = self.switch_mark()
            self.held = (rec["nonce"], built, self.login["nonce"])
            try:
                self.keep_switch(dict(rec, started=True))
            except OSError as e:
                self.log("sign-in start not recorded:", type(e).__name__)
        return built

    def start_sign_in(self, room):
        """Run agy's sign-in and build its card: the page, and a box sealed for this sign-in alone."""
        self.end_sign_in()
        seal_path = os.path.join(self.state_dir, SEAL_FILE)
        try:
            run = self.signin(agy_signin.login_argv(self.acp_argv), env=self.child_env)
        except (agy_signin.Refused, OSError) as e:
            self.log("sign-in not started:", type(e).__name__)
            return self.card("error", ADD_NOT_STARTED % (e if isinstance(e, agy_signin.Refused) else "it did not start"))
        try:
            card_seal.forget(seal_path)
            seal = card_seal.new_key(seal_path)
        except (OSError, ValueError) as e:
            run.end()
            self.log("sign-in key not made:", type(e).__name__)
            return self.card("error", ADD_NOT_STARTED % "this sign-in's key could not be made")
        nonce = secrets.token_hex(8)
        self.login = {"run": run, "nonce": nonce, "room": room}
        agent_card, _ = connector_cards._core()
        return agent_card.build(
            account_switch.NOTE, "pending", title="Antigravity account", body=ADD_FALLBACK % self.name, text=ADD_TEXT,
            input_={"name": CODE_INPUT, "label": "Sign-in code", "hint": "The code the sign-in page shows",
                    "pattern": "^(?:%s)$" % agy_signin.CODE_RE.pattern, "seal": seal},
            buttons=[agent_card.button("Open sign-in page", "url", url=run.link),
                     agent_card.button("Submit code", "reply", reply="Submit code", uses_input=True,
                                       command=agent_card.reply("account", "agent", "%s.%s" % (CODE, nonce)))])

    def forget_seal(self) -> None:
        """Delete the sign-in key, and any claim of it a killed connector left mid-open (card_seal renames the
        key to `<name>.taken-…` before reading it): either would still open the sealed code in the room."""
        card_seal.forget(os.path.join(self.state_dir, SEAL_FILE))
        try:
            left = [n for n in os.listdir(self.state_dir) if n.startswith(SEAL_FILE + ".taken-")]
        except OSError:
            left = []
        for name in left:
            card_seal.forget(os.path.join(self.state_dir, name))

    def end_sign_in(self) -> None:
        if self.login:
            self.login["run"].end()
        self.login = None
        self.forget_seal()

    def end_stale_sign_in(self) -> None:
        """A sign-in nobody finished in time, or whose process went away, is ended and said so once."""
        login = self.login
        if not login:
            # No sign-in runs in this process: a key on disk is one a killed connector left, and it is deleted
            # (past its time it would open nothing, which is not the same as being gone).
            self.forget_seal()
        if login and (login["run"].expired() or not login["run"].alive()):
            undelivered = bool(self.held and self.held[2] == login["nonce"])
            self.end_sign_in()
            if undelivered:
                return      # its card never arrived: the keep's own look says it ended (sign_in_card)
            self.settle()
            self.post(login["room"], self.card("error", ADD_EXPIRED), key="agy-signin-expired:" + login["nonce"])

    def code_tapped(self, verb, sent, result_file) -> str:
        """"Submit code": the value typed into the card, taken once from the bridge's store for this very click,
        opened with this sign-in's key and typed into the sign-in that card was made for. A value that does not
        open ends the sign-in; it never reaches agy."""
        agent_card, _ = connector_cards._core()
        room, tapped = str(sent.get("channel_id") or ""), card_desk.tapped_event(sent)
        click = agent_card.card_click(sent) or {}
        typed = str(card_input.take(self.bridge_state, click.get("input_ref"), click).get(CODE_INPUT) or "")
        if agent_card.owner_may_act(sent) is not None or card_desk.in_room(sent):
            self.publish(result_file, self.quoted(account_switch.UNMATCHED) + "\n")
            return "account-unknown"
        if not typed.strip():
            self.publish(result_file, self.quoted(ADD_NO_CODE) + "\n")
            return "account-signin-no-code"
        bound, login = CODE_VERB_RE.fullmatch(verb), self.login
        if not bound or not login or bound.group(1) != login["nonce"]:
            # A card of an earlier sign-in: the value is dropped, and a sign-in waiting now is left alone.
            self.say(room, self.card("error", ADD_STALE), result_file, tapped)
            return "account-signin-stale"
        code = card_seal.open_value(os.path.join(self.state_dir, SEAL_FILE), typed.strip(),
                                    card_seal.binding(click.get("card_id", ""), click.get("action", "")))
        if code is None:
            self.end_sign_in()
            self.settle()
            self.say(room, self.card("error", ADD_UNSEALED), result_file, tapped)
            return "account-signin-unsealed"
        if self.change is None or self.switch_mark() != login.get("marker"):
            # The app (or someone at the computer) changed the account since this sign-in began: agy is not
            # given the code, so nothing is replaced.
            self.end_sign_in()
            self.settle()
            self.say(room, self.card("error", ADD_CHANGED), result_file, tapped)
            return "account-signin-changed"
        signed_in = login["run"].give(code.strip())
        self.end_sign_in()
        if not signed_in:
            self.settle()
            self.say(room, self.card("error", ADD_FAILED), result_file, tapped)
            return "account-signin-failed"
        # The new account is in agy's sign-in now; the app lists it (and keeps its copy) on this second ask.
        self.say(room, self.card("done", ADD_DONE), result_file, tapped)
        self.ask_keep("after", room, "")
        self.settle()
        return "account-signed-in"

    def tapped(self, verb, sent, result_file) -> str:
        room = str(sent.get("channel_id") or "")
        verb = str(verb or "")
        if verb in (ADD, ADD_OK):
            return self.add_account(verb, sent, result_file)
        if verb in (account_switch.REMOVE, account_switch.RM_KEEP) \
                or verb.startswith((account_switch.RM, account_switch.RM_OK)):
            return self.remove_saved(verb, sent, result_file)
        if verb.startswith(CODE + "."):
            return self.code_tapped(verb, sent, result_file)
        if account_switch.KEY_RE.fullmatch(verb):
            return self.pick(verb, sent, result_file)
        if verb.startswith(ALL):
            return self.switch_all(verb[len(ALL):], sent, result_file)
        if verb == KEEP:
            self.say(room, self.card("info", "%s %s" % (KEPT, self.using())), result_file,
                     card_desk.tapped_event(sent))
            return "account-kept"
        if verb == SWITCH:
            self.say(room, self.card("info", "%s Never send a sign-in code in this chat. %s I'll name the new account "
                                             "in my next reply." % (elsewhere(self.name), SHARED)), result_file)
            return "account-switch-where"
        if verb == KEY:
            self.say(room, self.card("info", "Open this on the computer that runs %s to enter a Gemini API key: it is "
                                             "kept in that Mac's Keychain and used from the next message. A key sent "
                                             "in this chat is masked by the platform, so I never receive or keep it."
                                             % self.name), result_file)
            return "account-key-where"
        if verb == UNKEY:
            try:
                outcome = self.clear()
            except Exception as e:  # noqa: BLE001 - said as a failure, never raised into the task
                self.log("Gemini API key not removed:", type(e).__name__)
                outcome = gemini_key.FAILED
            if outcome == gemini_key.REMOVED:
                self.say(room, self.card("done", "Stopped using the API key and deleted it from the Keychain. From the next "
                                                 "message I use the Google sign-in, in a new session."),
                         result_file)
                return "account-key-cleared"
            if outcome == gemini_key.ABSENT:
                # A tap on an older card, after the key was already removed: nothing to do, and said so.
                self.say(room, self.card("info", "This agent has no saved API key, so nothing changed. " + self.using(False)), result_file)
                return "account-key-absent"
            self.log("Gemini API key not removed (security failed)")
            self.say(room, self.card("error", "I could not delete the API key (the Keychain refused), so it is still in "
                                              "use. Send /account to try again."),
                     result_file)
            return "account-key-not-cleared"
        self.publish(result_file, self.quoted("I couldn't match that button. Send /account for a new card.") + "\n")
        return "account-unknown"

    # ── which account agy used ──
    def saw(self, who) -> str:
        """A turn's agy authenticated as `who` (masked, '' unknown): the words to lead the answer with when
        that is another account than the last one seen, else ''. The first account seen is only kept."""
        if not who:
            return ""
        before = str(self.record().get("account") or "")
        if before == who:
            return ""
        self.keep(account=who)
        return "(Switched to the %s account.)" % who if before else ""

    # ── out of quota (quota_notice posts it) ──
    def quota_card(self, text):
        """The account card for the quota notice, led by `text` (which already names the account in use)."""
        keyed, saved = self.keyed(), self.listed()
        return self.card("pending", "%s %s%s" % (text, BELOW, " " + SHARED if saved else ""), menu=True, keyed=keyed,
                         saved=saved)
