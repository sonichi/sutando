#!/usr/bin/env python3
"""The core's account card (skills/account-switch/scripts/account_card.py): card, tap, switch, outcome.

- The card names the core's account masked: a Codex core's from codex_account, a Claude core's from
  `claude auth status --json`. A Codex core's card has a "Use" button per other account in the
  engine's own store (codex_signins.py) and always "Add account"; a Claude core's lists its own saved
  sign-ins (claude_signins.py), with or without the desktop app.
- `post` saves the signed-in Codex account in that store (the Keychain; the key rule is 16 hex of
  sha256(account id|email)), and moves in once the copies the desktop kept in its own data folder.
- Only the owner's tap in the DM on a card this agent posted acts. "Add account" points to
  Settings and starts nothing. "Use" starts the detached switch for a key that card offered and the
  store still holds; the account already in use, a second switch under way, or a Claude core start
  nothing.
- `switch` puts the saved sign-in in place, restarts the core, and posts the outcome; when the
  restart fails the previous sign-in is put back; a sign-in that is not the wanted one after the
  restart is reported as a failure.
- No token appears in any output or card.
- The choices are two row menus any client draws: "Account" (the account in use marked, the other saved
  accounts as many as fit in 8 items with the rest counted in the text, "Add account…") and "Runs on"
  (Claude Code / Codex, the core runtime card's own commands, which `reply` hands to that card's handler).

The Action call, the core's row, the restart and the process launch are fakes; no network, no tmux.

Run: python3 tests/account-card.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ
from _helpers.launch_seat import seat_env

isolate_os_environ()

import base64
import contextlib
import functools
import hashlib
import importlib.util
import io
import itertools
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "account-switch" / "scripts" / "account_card.py"
_spec = importlib.util.spec_from_file_location("account_card", SCRIPT)
acc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(acc)
ac = acc.ac
REAL_CLAUDE_CORE_DIR = acc.claude_core_dir  # the tests' Base stands in for it; its own test calls this

import claude_account  # noqa: E402
import connections  # noqa: E402

DM, ROOM, OWNER = "!dm:s.space", "!team:s.space", "@owner:s.space"
CORE = {"instance": "s_dspace", "owner_mxid": OWNER, "agent_mxid": "@owner-mini.agent:s.space"}
SECRET_A, SECRET_B, SECRET_C = "tok-SECRET-alpha", "tok-SECRET-bravo", "tok-SECRET-charlie"


TASKS = itertools.count(1)      # each tap is a message, and a task, of its own

def jwt(claims: dict) -> str:
    def part(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def auth(email: str, plan: str, account_id: str, secret: str) -> str:
    claims = {"email": email, "https://api.openai.com/auth": {"chatgpt_plan_type": plan}}
    return json.dumps({"tokens": {"id_token": jwt(claims), "access_token": secret, "refresh_token": secret + "-r",
                                  "account_id": account_id}})


A = auth("alice@example.com", "plus", "acct-a", SECRET_A)
B = auth("bob@work.io", "pro", "acct-b", SECRET_B)
C = auth("carol@example.org", "team", "acct-c", SECRET_C)


def worker_on_record(record: Path, alive: bool) -> None:
    """The record's attempt, with a worker that still runs (this process) or one that has exited."""
    import subprocess as sp
    import holder_lock
    if alive:
        pid = os.getpid()
    else:
        proc = sp.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        pid = proc.pid
    attempt = json.loads(record.read_text())["attempt"]
    record.with_name(record.stem + ".worker.json").write_text(json.dumps(
        {"attempt": attempt, "pid": pid, "start": holder_lock.start_time(os.getpid())}))


PEOPLE = {"acct-a": "alice@example.com", "acct-b": "bob@work.io", "acct-c": "carol@example.org",
          "acct-a1": "alma@example.net", "acct-a2": "adam@example.net"}


def key_of(account_id: str) -> str:
    """The desktop's store key: the workspace id and the person's email."""
    ident = f"{account_id}|{PEOPLE[account_id]}" if account_id in PEOPLE else account_id
    return hashlib.sha256(ident.encode()).hexdigest()[:16]


def task(said, *, tier="owner", user=OWNER, kind="dm", room=DM, **extra):
    head = {"id": "task-1", "task_layout": "mid"}
    tail = {"source": "ag2space", "channel_id": room, "channel_kind": kind, "user_id": user, "access_tier": tier,
            "source_message_id": "$ask", "task_id": "task-1", **extra}
    return "\n".join([f"{k}: {v}" for k, v in head.items()] + [f"task: {said}"]
                     + [f"{k}: {v}" for k, v in tail.items()]) + "\n"


def account_menu(card: dict) -> list:
    """The items of the card's "Account" row menu."""
    row = card["groups"][0]["rows"][0]
    assert row["title"] == "Account", row
    return row["actions"][0]["items"]


def picks(card: dict) -> list:
    """The account menu's tappable items: the other saved accounts' "Use" and "Add account…"."""
    return [i for i in account_menu(card) if not i.get("disabled")]


class Fake:
    def __init__(self):
        self.calls = []

    replay = False  # True: a reused operation id gets its first event back, as the platform answers

    def execute(self, action, arguments, *, operation_id, room_id):
        self.calls.append((action, arguments, operation_id, room_id))
        if self.replay:
            self.__dict__.setdefault("given", {}).setdefault(operation_id, f"$card{len(self.calls)}")
            return {"result": {"event_id": self.given[operation_id]}}
        return {"result": {"event_id": f"$card{len(self.calls)}"}}

    def cards(self):
        return [c[1]["extra_content"][ac.CARD_KEY] for c in self.calls]


class Bridge:
    """The gateway's room endpoint: an edit with a `dedupe_key` seen before is the same send, and edits nothing more."""

    def __init__(self):
        self.asked, self.applied, self.answers = [], {}, []

    def __call__(self, payload):
        """`answers`: what the next calls meet: an (http status, body), an exception, or "lost" (done, no answer)."""
        self.asked.append(payload)
        way = self.answers.pop(0) if self.answers else None
        if isinstance(way, tuple):
            return way
        if isinstance(way, Exception):
            raise way
        self.applied.setdefault(payload["dedupe_key"], payload)
        if way == "lost":
            raise TimeoutError("no answer")
        return 200, {"ok": True, "event_id": "$edit"}


class Launch:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        return mock.Mock(pid=os.getpid())      # a worker that still runs; a made-up number may be a process that ends


def codex_read_from(home_holder):
    """codex_account.read as a stand-in: Codex confirms the account the home's auth.json names."""
    def read(home):
        import codex_account
        got = codex_account.from_auth_file(home)
        return dict(got, verified=True) if got else got
    return read


# A stand-in for macOS `security` on PATH: items in a JSON file, every argv logged; never the real Keychain.
FAKE_SECURITY = r'''#!/usr/bin/env python3
import json, shlex, sys
STORE, LOG = %r, %r
def load():
    try:
        return json.load(open(STORE))
    except (OSError, ValueError):
        return []
def opts(args):
    out, i = {}, 0
    while i < len(args):
        if args[i] in ("-U", "-w") and (i + 1 == len(args) or args[i + 1].startswith("-")):
            out[args[i]] = True; i += 1
        elif args[i].startswith("-"):
            out[args[i]] = args[i + 1]; i += 2
        else:
            i += 1
    return out
def find(items, o):
    return [it for it in items if it["s"] == o.get("-s") and ("-a" not in o or it["a"] == o["-a"])]
def run(args, items):
    cmd, o = args[0], opts(args[1:])
    if cmd == "find-generic-password":
        hit = find(items, o)
        if not hit:
            sys.stderr.write("security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain.\n")
            return 44
        if o.get("-w"):
            print(hit[0]["p"])
        else:
            print('keychain: "fake"\nattributes:\n    "acct"<blob>="%%s"\n    "svce"<blob>="%%s"' %% (hit[0]["a"], hit[0]["s"]))
        return 0
    if cmd == "add-generic-password":
        secret = bytes.fromhex(o["-X"]).decode() if "-X" in o else o.get("-w")
        try:
            if o["-s"] in open(STORE + ".frozen").read().split("\n"):
                return 0  # says it wrote, keeps the old value: only a read-back tells
        except OSError:
            pass
        hit = [it for it in items if it["s"] == o["-s"] and it["a"] == o["-a"]]
        if hit and not o.get("-U"):
            return 45
        if hit:
            hit[0]["p"] = secret
        else:
            items.append({"s": o["-s"], "a": o["-a"], "p": secret})
        return 0
    if cmd == "delete-generic-password":
        hit = find(items, o)
        if not hit:
            return 44
        items.remove(hit[0])
        return 0
    return 1
def main(argv, stdin):
    with open(LOG, "a") as f:
        f.write(json.dumps(argv) + "\n")
    items, rc = load(), 0
    if argv == ["-i"]:
        for line in stdin:
            if len(line.encode()) > 4096:
                rc = 1
                continue
            rc = run(shlex.split(line), items)
    else:
        rc = run(argv, items)
    with open(STORE, "w") as f:
        json.dump(items, f)
    return rc
if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin))
'''

REAL_RUN = subprocess.run


def security_in_process(fake: Path, source: str):
    """`subprocess.run` that answers `security` with the fake's own code, with no process of its own:
    the suite asks it thousands of times. Anything else, or another `security` on PATH, runs as before."""
    scope = {"__name__": "fake_security"}
    exec(compile(source, str(fake), "exec"), scope)

    def run(*args, **kw):
        argv = args[0] if args else kw["args"]
        if not (isinstance(argv, list) and argv[:1] == ["security"] and shutil.which("security") == str(fake)):
            return REAL_RUN(*args, **kw)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = scope["main"](list(argv[1:]), io.StringIO(kw.get("input") or ""))
        return subprocess.CompletedProcess(argv, rc, out.getvalue(), err.getvalue())
    return run


class Base(unittest.TestCase):
    RUNTIME = "codex"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ws, self.home, self.app = root / "ws", root / "codex-home", root / "app-support"
        self.cdir = root / "claude-core"  # the core's Claude config dir (CLAUDE_CONFIG_DIR)
        for d in (self.ws, self.home, self.app, self.cdir):
            d.mkdir()
        self.store = self.app / "accounts" / "codex"
        self.keychain, self.security_log = root / "keychain.json", root / "security-argv.log"
        (root / "bin").mkdir()
        fake = root / "bin" / "security"
        source = FAKE_SECURITY % (str(self.keychain), str(self.security_log))
        fake.write_text(source)
        fake.chmod(0o700)
        patch = mock.patch.object(subprocess, "run", security_in_process(fake, source))
        patch.start()
        self.addCleanup(patch.stop)
        self.agent_homes = []      # local Codex agents' homes on this computer
        self.fake, self.launch, self.restarts, self.outputs = Fake(), Launch(), [], []
        self.restart_rc, self.restart_writes = 0, None
        self.ready_ok, self.live_answer, self.ready_since = True, None, []
        self.claude_json = {"loggedIn": True, "email": "susan@example.com", "subscriptionType": "max"}
        for target, name, value in ((acc, "_owner_dm", lambda ws, core: DM),
                                    (acc, "runtime", lambda: self.RUNTIME),
                                    (acc, "codex_home", lambda: self.home),
                                    (acc, "claude_core_dir", lambda: self.cdir),
                                    (claude_account, "core_config_dir", lambda: str(self.cdir)),
                                    (acc, "local_codex_homes", lambda user_home=None: list(self.agent_homes)),
                                    (acc, "MOVE_SCRIPT", root / "no-pool" / "pool_account_move.py"),
                                    (connections, "read_rows", lambda ws=None: [CORE])):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        env = mock.patch.dict(os.environ, {"SUTANDO_APP_SUPPORT": str(self.app),
                                           "PATH": f"{root / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"})
        env.start()
        self.addCleanup(env.stop)

    def signed_in(self, text):
        (self.home / "auth.json").write_text(text)

    def live(self):
        return (self.home / "auth.json").read_text()

    def keep(self, text):
        """A saved account, as the desktop writes it."""
        acc.save_current(self.ws, text)

    def claude_run(self, argv, **kw):
        self.assertEqual(argv[:3], ["claude", "auth", "status"])
        return mock.Mock(stdout=json.dumps(self.claude_json), returncode=0)

    def restart(self):
        self.restarts.append(self.live())
        if self.restart_writes is not None:
            self.signed_in(self.restart_writes)
        return self.restart_rc

    def ready(self, ws, since):
        self.ready_since.append(since)
        return self.ready_ok

    def live_account(self, home):
        """Codex's answer for the restarted core: the home's sign-in unless a test says otherwise."""
        if self.live_answer is not None:
            return self.live_answer
        import codex_account
        return codex_account.from_auth_file(home) or {}

    def run_(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = acc.main(["--workspace", str(self.ws)] + argv, core=CORE, popen=self.launch, run=self.claude_run,
                          execute=lambda *a, **k: self.fake.execute(*a, **k), codex_read=codex_read_from(self),
                          restart=self.restart, sleep=lambda s: None, ready=self.ready, live=self.live_account,
                          room_op=getattr(self, "bridge", None))
        self.outputs.append(out.getvalue())
        return rc, json.loads(out.getvalue())

    def post(self):
        return self.run_(["post", "--room", DM])

    def tap(self, label, *, event="$card1", card_id=acc.CARD_ID, **kw):
        kw.setdefault("reply_to_event", event)
        kw.setdefault("card_click", json.dumps({"card_id": card_id, "action": label}))
        path = self.ws / f"task-{next(TASKS)}.txt"
        path.write_text(task(label, **kw))
        return self.run_(["reply", "--task-file", str(path)])

    def leaked(self):
        seen = "".join(self.outputs) + json.dumps([c[1] for c in self.fake.calls])
        log = self.ws / "logs" / "account-card.log"
        seen += log.read_text() if log.exists() else ""
        return [s for s in (SECRET_A, SECRET_B, SECRET_C, "refresh_token", "id_token") if s in seen]

    def tearDown(self):
        self.assertEqual(self.leaked(), [], "a token reached an output, a card or the log")


class CodexCard(Base):
    def test_card_names_the_account_masked_and_offers_the_other_saved_ones(self):
        self.signed_in(A)
        self.keep(B)
        self.keep(C)
        rc, out = self.post()
        self.assertEqual((rc, out["status"]), (0, "posted"))
        card = self.fake.cards()[0]
        self.assertIsNone(ac.problem(card))
        self.assertEqual(card["id"], acc.CARD_ID)
        self.assertIn("alice@example.com", card["text"])
        self.assertNotIn("(plus)", json.dumps(card))  # the full email, never a plan
        labels = [b["reply"] for b in picks(card)]
        self.assertEqual(labels, ["Use bob@work.io", "Use carol@example.org", "Add account", "Add API key"])
        self.assertEqual([b["command"] for b in picks(card)],
                         [f"card:account:core:{key_of('acct-b')}", f"card:account:core:{key_of('acct-c')}",
                          "card:account:core:add", "card:account:core:apikey-add"])
        self.assertEqual(self.fake.calls[0][3], DM)

    def test_the_in_use_line_names_the_workspace_codex_reports(self):
        for workspace, want in (("Acme", "alice@example.com · Acme"), (None, "alice@example.com"),
                                (" Ac\nme\x1b[2J ", "alice@example.com · Ac me [2J"), ("A" * 200, "alice@example.com · " + "A" * 120),
                                (42, "alice@example.com")):
            with self.subTest(workspace=workspace):
                cur = acc.current("codex", codex_read=lambda home: {"kind": "chatgpt", "verified": True,
                                                                    "email": "alice@example.com", "workspace": workspace})
                self.assertEqual((cur["shown"], cur["email"]), (want, "alice@example.com"))
                self.assertEqual(acc.in_use_words(cur), f"I'm using {ac.md_escape(want)}.")

    def test_post_saves_the_signed_in_account_in_the_engines_store_privately(self):
        self.signed_in(A)
        self.post()
        self.assertEqual(acc.codex_signins.auth_of(self.ws, key_of("acct-a")), A)
        index = self.ws / "state" / "codex-signins.json"
        self.assertEqual(stat.S_IMODE(index.stat().st_mode), 0o600)
        self.assertNotIn(SECRET_A, index.read_text())
        self.assertFalse(self.store.exists(), "the desktop's folder is not written")
        self.assertEqual([b["reply"] for b in picks(self.fake.cards()[0])], ["Add account", "Add API key"])
        self.assertIn("No other account is saved", self.fake.cards()[0]["text"])

    def test_an_api_key_sign_in_is_named_and_not_saved(self):
        self.signed_in(json.dumps({"OPENAI_API_KEY": "sk-SECRET-key"}))
        self.post()
        self.assertIn("an OpenAI API key", self.fake.cards()[0]["text"])
        self.assertFalse(self.store.exists())
        self.assertNotIn("sk-SECRET-key", "".join(self.outputs))

    def test_the_quota_notice_posts_to_the_owner_dm_led_by_its_words(self):
        self.signed_in(A)
        lead = "Codex has reached its usage limit (resets 3:05 PM), so I can't answer until then."
        rc, out = self.run_(["post", "--owner-dm", "--lead", lead])
        self.assertEqual((rc, out["status"]), (0, "posted"))
        self.assertEqual(self.fake.calls[0][3], DM)
        card = self.fake.cards()[0]
        self.assertIsNone(ac.problem(card))
        self.assertTrue(card["text"].startswith(lead))
        self.assertNotIn("I'm using", card["text"], "the lead stands in for it; the Account row names the account")
        self.assertNotIn("Settings", card["note"])
        self.assertNotIn("Retry", [b["label"] for b in card.get("buttons", [])])
        # The desktop draws the core's own account controls (saved accounts, Add account…) in it.
        self.assertEqual(card["account_controls"], {"runtime": "codex", "core": True})
        # A signed-out core says so in the marker: the client leads with "Sign in again".
        out_card = acc.menu_card({"runtime": "codex", "signed_in": False, "shown": "", "key": ""}, [],
                                 signed_out=True)[1]
        self.assertEqual(out_card["account_controls"], {"runtime": "codex", "core": True, "signed_out": True})
        # Only the Claude core's limit hold acts on "retry now": a Codex core's card offers no Retry.
        for runtime, offered in (("claude", 1), ("codex", 0)):
            acc_card = acc.menu_card({"runtime": runtime, "signed_in": True, "shown": "alice@example.com",
                                      "key": ""}, [], lead, retry=True)[1]
            retry = [b for b in acc_card.get("buttons", []) if b["label"] == "Retry"]
            self.assertEqual(len(retry), offered, runtime)
            self.assertEqual([(b["reply"], b.get("command")) for b in retry], [("retry now", None)] * offered)
        rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", lead])
        self.assertEqual((rc, out["status"]), (0, "posted"))
        self.assertIsNone(ac.problem(self.fake.cards()[-1]))
        self.assertNotIn("Retry", [b["label"] for b in self.fake.cards()[-1].get("buttons", [])])
        self.assertTrue(self.fake.calls[0][1]["body"].startswith(lead))
        self.assertEqual(picks(card)[-1]["reply"], "Add API key")

    def test_the_quota_card_says_the_limit_alone_never_that_the_core_is_not_signed_in(self):
        # 2026-11-25: at the limit the card read "... The core (Claude Code) is not signed in." over the account it
        # showed below: a probe at the limit may read a signed-in core as signed out.
        lead = "The core has reached its usage limit (resets 3:05 PM), so I can't answer until then."
        for runtime in ("claude", "codex"):
            for signed in (True, False, None):
                cur = {"runtime": runtime, "signed_in": signed, "shown": "alice@example.com" if signed else "", "key": ""}
                body, card = acc.menu_card(cur, [], lead=lead, retry=True)
                self.assertTrue(card["text"].startswith(lead), (runtime, signed))
                for said in (card["text"], body):
                    self.assertNotIn("not signed in", said, (runtime, signed))
                    self.assertNotIn("I'm using", said, (runtime, signed))
                # The app lists it with what the core waits on: out of usage, not an account menu.
                self.assertEqual(card["account_controls"], {"runtime": runtime, "core": True, "limit": True})
                self.assertEqual(card["state"], "pending", "the bar lists pending/error cards only")
        # The account menu the owner asks for still names the account, or says plainly that none is signed in.
        menu = acc.menu_card({"runtime": "claude", "signed_in": False, "shown": "", "key": ""}, [])[1]
        self.assertIn("The core (Claude Code) is not signed in.", menu["text"])
        self.assertNotIn("limit", menu["account_controls"])
        self.assertEqual(menu["state"], "info", "the owner's own menu waits on nobody")
        self.assertEqual(acc.menu_card({"runtime": "codex", "signed_in": False, "shown": "", "key": ""}, [],
                                       signed_out=True)[1]["state"], "pending")

    def test_the_quota_cards_account_row_never_says_not_signed_in_from_the_probe(self):
        lead = "The core has reached its usage limit (resets 3:05 PM), so I can't answer until then."

        def who(cur, **kw):
            row = acc.menu_card(cur, [], lead=lead, **kw)[1]["groups"][0]["rows"][0]
            self.assertEqual(row["title"], "Account")
            return row["subtitle"]
        for runtime in ("claude", "codex"):
            unread = {"runtime": runtime, "signed_in": False, "shown": "", "key": ""}
            self.assertEqual(who(unread, retry=True), "Unknown", runtime)
            self.assertEqual(who({**unread, "signed_in": None}, retry=True), "Unknown", runtime)
            named = {"runtime": runtime, "signed_in": True, "shown": "alice@example.com", "key": ""}
            self.assertEqual(who(named, retry=True), "alice@example.com", runtime)
            # A refused login is authoritative, at the limit too; so is the probe on the owner's own menu.
            self.assertEqual(who(unread, retry=True, signed_out=True), "Not signed in", runtime)
            self.assertEqual(who(unread), "Not signed in", runtime)
        # The posted quota card, end to end: a Claude probe that reads "not logged in" at the limit.
        self.RUNTIME, self.claude_json = "claude", {"loggedIn": False}
        rc, _ = self.run_(["post", "--owner-dm", "--retry", "--lead", lead])
        self.assertEqual(rc, 0)
        self.assertNotIn("Not signed in", json.dumps(self.fake.cards()[-1]))

    def test_add_another_account_is_a_button_too_for_a_client_that_draws_no_menus(self):
        import issued_cards
        self.signed_in(A)
        self.keep(B)
        for extra in ([], ["--signed-out"], ["--retry", "--lead", "At the limit."]):
            rc, _ = self.run_(["post", "--room", DM, *extra])
            card = self.fake.cards()[-1]
            self.assertEqual(rc, 0, extra)
            self.assertIsNone(ac.problem(card))
            add = [b for b in card["buttons"] if b["label"] == "Add account"]
            self.assertEqual([(b["kind"], b["reply"], b["command"]) for b in add],
                             [("reply", "Add account", "card:account:core:add")], extra)
            # Same words and command as the menu's item, so the tap is one the card's record offers.
            self.assertEqual(issued_cards.offered(card)["Add account"], "card:account:core:add")
            self.assertNotIn("Use ", " ".join(b["label"] for b in card["buttons"]))
        self.RUNTIME = "claude"
        rc, _ = self.run_(["post", "--room", DM, "--retry", "--lead", "At the limit."])
        self.assertEqual([b["label"] for b in self.fake.cards()[-1]["buttons"]],
                         ["Retry", "Add account", "Add API key"])

    def test_the_quota_notice_with_no_owner_dm_posts_nothing(self):
        self.signed_in(A)
        with mock.patch.object(acc, "_owner_dm", lambda ws, core: ""):
            rc, out = self.run_(["post", "--owner-dm", "--lead", "x"])
        self.assertEqual((rc, out["status"]), (1, "failed"))
        self.assertEqual(self.fake.calls, [])

    def test_the_quota_notice_with_no_core_lane_says_so_and_posts_nothing(self):
        self.signed_in(A)
        with mock.patch.object(acc, "_owner_dm", side_effect=RuntimeError("no core lane")):
            rc, out = self.run_(["post", "--owner-dm", "--lead", "x"])
        self.assertEqual((rc, out["status"], out["why"]), (1, "failed", "RuntimeError: no core lane"))
        self.assertEqual(self.fake.calls, [])

    def test_the_card_goes_only_to_the_owner_dm(self):
        self.signed_in(A)
        rc, out = self.run_(["post", "--room", ROOM])
        self.assertEqual((rc, out["status"]), (1, "failed"))
        self.assertEqual(self.fake.calls, [])

    def test_a_signed_out_card_goes_to_the_owner_dm_and_says_so_first(self):
        # The Codex seat's call when the core's login is refused even after a restart: no --room.
        self.signed_in(A)
        self.keep(B)
        rc, out = self.run_(["post", "--signed-out"])
        self.assertEqual((rc, out["status"]), (0, "posted"))
        card = self.fake.cards()[0]
        self.assertTrue(card["text"].startswith(acc.SIGNED_OUT + " Pick an account"), card["text"])
        self.assertNotIn("signed in as", card["text"])
        self.assertEqual([b["reply"] for b in picks(card)], ["Use bob@work.io", "Add account", "Add API key"])
        self.assertEqual(self.fake.calls[0][3], DM)

    def test_a_lead_replaces_the_signed_out_line_and_owner_dm_is_the_default_dm(self):
        self.signed_in(A)
        rc, out = self.run_(["post", "--owner-dm", "--signed-out", "--lead", "Out of usage."])
        self.assertEqual((rc, out["status"]), (0, "posted"))
        card = self.fake.cards()[0]
        self.assertTrue(card["text"].startswith("Out of usage. No other account"), card["text"])
        self.assertNotIn(acc.SIGNED_OUT, card["text"])
        self.assertNotIn("signed in as", card["text"])
        self.assertEqual(self.fake.calls[0][3], DM)

    def test_status_lists_in_use_and_saved_masked(self):
        self.signed_in(A)
        self.keep(B)
        rc, out = self.run_(["status"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["runtime"], "codex")
        self.assertEqual([s["label"] for s in out["saved"]], ["bob@work.io"])


class ClaudeCard(Base):
    RUNTIME = "claude"

    def test_claude_core_card_names_the_account_and_offers_only_settings(self):
        rc, out = self.post()
        self.assertEqual(rc, 0)
        card = self.fake.cards()[0]
        self.assertIn("I'm using susan@example.com", card["text"])
        self.assertNotIn("(max)", card["text"])  # the email alone, never the plan
        self.assertEqual([b["reply"] for b in picks(card)], ["Add account", "Add API key"])
        self.assertFalse(self.store.exists())

    def test_a_replayed_answer_to_an_older_message_keeps_the_newer_cards_buttons(self):
        # A for $a, then B for $b, then A retried: the platform hands back A's event; B must still act.
        import argparse
        import issued_cards
        self.fake.replay = True
        import time
        t = time.time()
        for at, ask in ((t, "$a"), (t + 1, "$b"), (t + 2, "$a")):
            args = argparse.Namespace(room=DM, owner_dm=False, reply_to=ask, print=False, lead="", retry=False,
                                      signed_out=False)
            with contextlib.redirect_stdout(io.StringIO()):
                acc.cmd_post(self.ws, args, core=CORE, execute=self.fake.execute, now=lambda at=at: at,
                             run=self.claude_run)
        events = [self.fake.given[c[2]] for c in self.fake.calls if c[0] == "room.message.send"]
        self.assertEqual((events[0] == events[2], events[0] == events[1]), (True, False))
        self.assertIsNotNone(issued_cards.live(self.ws, events[1]), "the newer card's buttons still act")
        self.assertIsNone(issued_cards.live(self.ws, events[0]), "the superseded card stays superseded")

    def test_a_send_intent_that_cannot_be_noted_posts_nothing(self):
        import argparse
        import issued_cards
        args = argparse.Namespace(room=DM, owner_dm=False, reply_to="$ask", print=False, lead="", retry=False,
                                  signed_out=False)
        with mock.patch.object(issued_cards, "intend", side_effect=OSError("disk full")), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = acc.cmd_post(self.ws, args, core=CORE, execute=self.fake.execute, now=lambda: 100.0,
                             run=self.claude_run)
        self.assertNotEqual(rc, 0)
        self.assertEqual([c for c in self.fake.calls if c[0] == "room.message.send"], [])

    def test_a_replay_whose_first_record_was_lost_keeps_the_newer_cards_buttons(self):
        # A's send lands but its record is lost; B is recorded; A retried gets A's event back: B must still act.
        import argparse
        import issued_cards
        self.fake.replay = True
        real, lost = issued_cards.record, []

        def record(*a, **k):
            if not lost:
                lost.append(a[1])
                raise OSError("disk full")
            return real(*a, **k)
        import time
        t = time.time()
        with mock.patch.object(issued_cards, "record", record):
            for at, ask in ((t, "$a"), (t + 1, "$b"), (t + 2, "$a")):
                args = argparse.Namespace(room=DM, owner_dm=False, reply_to=ask, print=False, lead="", retry=False,
                                  signed_out=False)
                with contextlib.redirect_stdout(io.StringIO()):
                    acc.cmd_post(self.ws, args, core=CORE, execute=self.fake.execute, now=lambda at=at: at,
                                 run=self.claude_run)
        events = [self.fake.given[c[2]] for c in self.fake.calls if c[0] == "room.message.send"]
        self.assertEqual((events[0] == events[2], events[0] == events[1]), (True, False))
        self.assertIsNotNone(issued_cards.live(self.ws, events[1]), "the newer card's buttons still act")
        self.assertIsNone(issued_cards.live(self.ws, events[0]), "the older card does not come back")

    def test_a_retried_answer_reuses_its_id_and_gets_the_earlier_post_back_even_if_edited(self):
        # A reused id returns the earlier post, even if that card was since edited to its outcome; the retry
        # then records that event as its card. Intended: never a second card for one message.
        import argparse
        for at, ask in ((100.0, "$ask1"), (107.0, "$ask1"), (107.0, "$ask2"), (108.0, ""), (109.0, "")):
            args = argparse.Namespace(room=DM, owner_dm=False, reply_to=ask, print=False, lead="", retry=False,
                                      signed_out=False)
            with contextlib.redirect_stdout(io.StringIO()):
                acc.cmd_post(self.ws, args, core=CORE, execute=self.fake.execute, now=lambda at=at: at,
                             run=self.claude_run)
        ops = [c[2] for c in self.fake.calls]
        self.assertEqual(ops[0], ops[1])
        self.assertEqual(len(set(ops[1:])), 4, "another message, or none to answer, is a new card")

    def test_signed_out_and_unreadable(self):
        self.claude_json = {"loggedIn": False}
        self.post()
        self.assertIn("is not signed in", self.fake.cards()[0]["text"])
        self.claude_json = "nonsense"
        self.post()
        self.assertNotIn("could not read", self.fake.cards()[1]["text"])
        self.assertNotIn("signed in", self.fake.cards()[1]["text"])

    def test_a_use_tap_on_a_claude_core_starts_nothing(self):
        self.post()
        rc, out = self.tap("Use x", card_click=json.dumps({"card_id": acc.CARD_ID, "action": "Use x"}))
        self.assertNotEqual(out.get("status"), "started")
        self.assertEqual(self.launch.calls, [])


def ckey(email: str) -> str:
    """The desktop's key of a saved Claude account: 16 hex of the SHA-256 of its email."""
    return hashlib.sha256(email.encode()).hexdigest()[:16]


MARKER = {"v": 2, "runtimes": ["claude"], "target": "core"}


def live(**kw):
    """The core's marker as a running desktop keeps it (#1351): MARKER, dated now."""
    return {**MARKER, "at": int(time.time()), **kw}
NONCE = "0f8fad5b-d9cb-469f-a165-70867728950e"


class Taps(Base):
    def setUp(self):
        super().setUp()
        self.signed_in(A)
        self.keep(B)
        self.post()
        self.use_b = "Use bob@work.io"

    def test_add_points_to_settings_and_starts_nothing(self):
        rc, out = self.tap("Add account")
        self.assertEqual((rc, out["status"]), (0, "say"))
        self.assertIn("Settings → Connections", out["say"])
        self.assertIn("never in this chat", out["say"])
        self.assertEqual(self.launch.calls, [])
        self.assertEqual(self.fake.cards()[-1]["id"], acc.NOTE_ID)

    def test_the_add_button_acts_with_no_menu_involved(self):
        button = [b for b in self.fake.cards()[0]["buttons"] if b["command"] == "card:account:core:add"][0]
        rc, out = self.tap(button["reply"])
        self.assertEqual((rc, out["status"]), (0, "say"))
        self.assertIn("Settings → Connections", out["say"])
        self.assertEqual(self.launch.calls, [])

    def test_add_answers_each_tap_once_however_often_it_is_retried(self):
        for msg in ("$tap1", "$tap1", "$tap2"):
            self.tap("Add account", source_message_id=msg)
        ops = [c[2] for c in self.fake.calls[1:]]
        self.assertEqual((ops[0] == ops[1], ops[1] == ops[2]), (True, False))

    def test_the_owners_use_tap_starts_the_detached_switch(self):
        rc, out = self.tap(self.use_b)
        self.assertEqual((rc, out["status"]), (0, "started"))
        argv, kw = self.launch.calls[0]
        self.assertIn("switch", argv)
        self.assertEqual(argv[argv.index("--key") + 1], key_of("acct-b"))
        self.assertEqual(argv[argv.index("--room") + 1], DM)
        self.assertTrue(kw["start_new_session"])
        self.assertIn("Switching the core to bob@work.io", out["say"])
        self.assertEqual(self.fake.cards()[-1]["state"], "pending")
        self.assertEqual(self.live(), A, "nothing is swapped before the detached step")

    def test_saved_accounts_that_mask_alike_get_a_button_each(self):
        alike = {"acct-a1": auth("alma@example.net", "plus", "acct-a1", SECRET_C),
                 "acct-a2": auth("adam@example.net", "plus", "acct-a2", SECRET_C)}
        for text in alike.values():
            self.keep(text)
        self.post()
        by_key = {b["command"].rsplit(":", 1)[1]: b["reply"] for b in picks(self.fake.cards()[-1])}
        first, second = sorted(key_of(a) for a in alike)
        self.assertEqual((by_key[first], by_key[second]), ("Use alma@example.net", "Use adam@example.net"))
        for key in (first, second):
            with self.subTest(key=key):
                self.ws.joinpath(*acc.RUNNING).unlink(missing_ok=True)
                rc, out = self.tap(by_key[key], event="$card2", source_message_id=f"$tap-{key}")
                self.assertEqual((rc, out["status"]), (0, "started"), out)
                argv = self.launch.calls[-1][0]
                self.assertEqual(argv[argv.index("--key") + 1], key)
                self.assertIn(by_key[key][len("Use "):], out["say"])

    def test_someone_else_or_another_room_starts_nothing(self):
        for kw in ({"user": "@guest:s.space", "tier": "guest"}, {"kind": "group", "room": ROOM}):
            rc, out = self.tap(self.use_b, **kw)
            self.assertEqual(rc, 1, kw)
            self.assertEqual(out["status"], ac.FORGED, kw)
        self.assertEqual(self.launch.calls, [])

    def test_a_key_the_store_no_longer_holds_is_gone(self):
        acc.codex_signins.forget(self.ws, key_of("acct-b"))
        rc, out = self.tap(self.use_b)
        self.assertEqual((rc, out["say"]), (2, acc.GONE))
        self.assertEqual(self.launch.calls, [])

    def test_the_account_in_use_changes_nothing(self):
        self.signed_in(B)
        rc, out = self.tap(self.use_b)
        self.assertEqual(out["status"], "say")
        self.assertEqual(out["say"], "You're already on bob@work.io.")
        self.assertEqual(self.launch.calls, [])

    def test_a_second_switch_while_one_runs_is_refused(self):
        self.tap(self.use_b, source_message_id="$tap1")
        rc, out = self.tap(self.use_b, source_message_id="$tap2")
        self.assertEqual(out["say"], acc.BUSY)
        self.assertEqual(len(self.launch.calls), 1)

    def test_a_switch_whose_worker_died_no_longer_blocks_a_tap(self):
        self.tap(self.use_b, source_message_id="$tap1")
        record = self.ws.joinpath(*acc.RUNNING)
        worker_on_record(record, alive=True)
        self.assertEqual(self.tap(self.use_b, source_message_id="$tap2")[1]["say"], acc.BUSY,
                         "a running worker still holds the switch")
        worker_on_record(record, alive=False)
        before = json.loads(record.read_text())["attempt"]
        rc, out = self.tap(self.use_b, source_message_id="$tap3")
        self.assertEqual((rc, out["status"]), (0, "started"))
        self.assertTrue(out["say"].startswith(acc.STOPPED + " I'm using alice@example.com."), out["say"])
        self.assertIn("Switching the core to bob@work.io", out["say"])
        self.assertNotEqual(json.loads(record.read_text())["attempt"], before, "the dead attempt's record is replaced")


class RemoteTaps(Base):
    """A "Use" tap from the web or a phone is the same task as one from the desktop: the owner's card
    reply, carrying only the choice. It acts once per tap message, and every outcome is audited."""

    def setUp(self):
        super().setUp()
        self.signed_in(A)
        self.keep(B)
        self.post()
        self.use_b = "Use bob@work.io"

    def audited(self):
        path = self.ws / "state" / "recovery" / "audit.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_a_tap_delivered_again_starts_no_second_switch(self):
        rc, out = self.tap(self.use_b, source_message_id="$phone-tap")
        self.assertEqual((rc, out["status"]), (0, "started"))
        self.ws.joinpath(*acc.RUNNING).unlink()     # the first switch has finished and failed
        rc, out = self.tap(self.use_b, source_message_id="$phone-tap")
        self.assertEqual((rc, out["status"], out["say"]), (0, "say", acc.ACTED))
        self.assertEqual(len(self.launch.calls), 1)
        rc, out = self.tap(self.use_b, source_message_id="$phone-tap-2")
        self.assertEqual(out["status"], "started", "a new tap still acts")

    def test_each_tap_is_audited_with_ids_and_no_address(self):
        self.tap(self.use_b, source_message_id="$t1")
        self.tap(self.use_b, source_message_id="$t2")
        self.tap(self.use_b, source_message_id="$t1")
        rows = self.audited()
        self.assertEqual([r["outcome"] for r in rows], ["started", "busy", "refused:tap_acted_on"])
        self.assertEqual({r["action_id"] for r in rows}, {f"switch_account:{key_of('acct-b')}"})
        self.assertEqual(rows[0]["sender"], OWNER)
        self.assertEqual((rows[0]["room"], rows[0]["event"], rows[0]["tap"]), (DM, "$card1", "$t1"))
        self.assertNotIn("bob@", json.dumps(rows))

    def test_a_refused_tap_is_audited(self):
        acc.codex_signins.forget(self.ws, key_of("acct-b"))
        self.tap(self.use_b, source_message_id="$t1")
        self.assertEqual([r["outcome"] for r in self.audited()], ["refused:gone"])

    def test_a_key_the_card_did_not_offer_is_audited(self):
        path = self.ws / f"task-{next(TASKS)}.txt"
        path.write_text(task("x", reply_to_event="$card1"))
        with mock.patch.object(acc.ac, "click_verdict", return_value=acc.ac.Click(
                acc.ac.COMMAND, acc.ac.parse_reply(acc.ac.reply(acc.KIND, acc.TARGET, "0" * 16)))):
            rc, out = self.run_(["reply", "--task-file", str(path)])
        self.assertEqual((rc, out["say"]), (2, acc.GONE))
        self.assertEqual([r["outcome"] for r in self.audited()][-1], "refused:gone")
        self.assertEqual(self.launch.calls, [])

    def test_the_tap_ledger_and_audit_never_stop_a_tap(self):
        with mock.patch("file_lock.locked_file", side_effect=OSError("ro")):
            acc.release_tap(self.ws, "$t1")     # an unwritable ledger is left as it is
        import builtins
        real = builtins.__import__

        def no_hitl(name, *a, **k):
            if name == "hitl":
                raise ImportError(name)
            return real(name, *a, **k)
        with mock.patch.object(builtins, "__import__", no_hitl):
            acc.audit(self.ws, {}, "-", "started", 0)
        self.assertEqual(self.audited(), [])

    def test_add_says_it_needs_the_computer_that_runs_the_core(self):
        rc, out = self.tap("Add account")
        self.assertIn("needs the computer that runs the core", out["say"])
        self.assertEqual(self.launch.calls, [])


def legacy_key(account_id: str) -> str:
    """The key an earlier engine filed an account under: the workspace id alone."""
    return hashlib.sha256(account_id.encode()).hexdigest()[:16]


class LegacyStore(Base):
    """A store and a card made before the key followed the desktop's rule (workspace id and email)."""

    def setUp(self):
        super().setUp()
        self.store.mkdir(parents=True)
        for acct, text, label in (("acct-a", A, "alice@example.com"), ("acct-b", B, "bob@work.io")):
            (self.store / f"{legacy_key(acct)}.json").write_text(json.dumps({"label": label, "auth": text}))
        self.signed_in(A)
        acc.import_desktop_codex(self.ws)  # the desktop's earlier files, moved in under their current keys

    def test_a_legacy_saved_account_is_offered_once_under_its_current_key(self):
        self.post()
        buttons = {b["reply"]: b["command"].rsplit(":", 1)[1] for b in picks(self.fake.cards()[-1])
                   if b["reply"].startswith("Use ")}
        self.assertEqual(buttons, {"Use bob@work.io": key_of("acct-b")}, "the account in use is not offered")
        self.assertEqual([s["key"] for s in acc.saved(self.ws, key_of("acct-a")) if s["current"]], [key_of("acct-a")])
        self.assertEqual(len(acc.saved(self.ws)), 2, "a legacy file and its new copy are one account")

    def test_a_card_made_before_the_change_asks_for_a_fresh_one(self):
        """Review on #6837: the workspace-only key was shared by everyone in the workspace, so the file behind an
        old button may since hold another person; such a button never switches."""
        with mock.patch.object(acc, "saved", lambda ws, current_key="": [
                {"key": legacy_key("acct-b"), "label": "bob@work.io", "current": False}]):
            self.post()
        rc, out = self.tap("Use bob@work.io")
        self.assertEqual((rc, out["status"], out["say"]), (2, "refused", acc.OLD_CARD))
        self.assertEqual((self.launch.calls, self.live()), ([], A), "nothing started, nothing written")
        state, words = acc.do_switch(self.ws, legacy_key("acct-b"), restart=self.restart, ready=self.ready,
                                     live=self.live_account, held=lambda home, key: False)
        self.assertEqual((state, self.live(), self.restarts), ("error", A, []), words)
        # A fresh card names each person once, under their own key.
        self.post()
        buttons = {b["reply"]: b["command"].rsplit(":", 1)[1] for b in picks(self.fake.cards()[-1])
                   if b["reply"].startswith("Use ")}
        self.assertEqual(buttons, {"Use bob@work.io": key_of("acct-b")})

    def test_the_holder_check_applies_to_an_account_filed_under_the_old_key(self):
        agent = self.home.parent / "agent-home"
        agent.mkdir()
        (agent / "auth.json").write_text(B)
        state, words = acc.do_switch(self.ws, key_of("acct-b"), restart=self.restart, ready=self.ready,
                                     live=self.live_account, held=lambda home, key: acc.held_elsewhere(home, key, [agent]))
        self.assertEqual((state, self.live(), self.restarts), ("error", A, []))
        self.assertIn("another Codex on this computer is signed in with that account", words)
        state, words = acc.do_switch(self.ws, key_of("acct-b"), restart=self.restart, ready=self.ready,
                                     live=self.live_account, held=lambda home, key: False)
        self.assertEqual((state, self.live()), ("done", B), words)


class ChoiceRows(Base):
    """The card carries its own choices as two row menus, so a phone or a browser gets them too."""

    def people(self, n: int) -> list:
        """`n` other saved accounts, kept as the desktop keeps them; their emails sorted."""
        emails = [f"user{i:02d}@example.com" for i in range(n)]
        for i, email in enumerate(emails):
            PEOPLE[f"acct-u{i:02d}"] = email
            self.keep(auth(email, "plus", f"acct-u{i:02d}", SECRET_C))
        return emails

    def card(self) -> dict:
        rc, out = self.post()
        self.assertEqual((rc, out["status"]), (0, "posted"), out)
        card = self.fake.cards()[-1]
        self.assertIsNone(ac.problem(card))
        return card

    def rows(self, card: dict) -> list:
        return [(r["title"], r.get("subtitle"), [a["kind"] for a in r["actions"]]) for r in card["groups"][0]["rows"]]

    def runtime_menu(self, card: dict) -> list:
        row = card["groups"][0]["rows"][1]
        self.assertEqual(row["title"], "Runs on")
        return row["actions"][0]["items"]

    def assert_shape(self, card: dict, who: str, on: str) -> None:
        self.assertEqual(card["v"], 1, "menus in rows are v1 for every client that draws cards")
        self.assertEqual(self.rows(card), [("Account", who, ["menu"]), ("Runs on", on, ["menu"])])
        adds = ["Add account", "Add API key"]
        self.assertEqual([b["label"] for b in card["buttons"]], adds, "saved accounts are menu items only")
        self.assertEqual(card["account_controls"]["core"], True, "the desktop's marker stays")

    def test_codex_with_no_other_saved_account(self):
        self.signed_in(A)
        card = self.card()
        self.assert_shape(card, "alice@example.com", "Codex")
        menu = account_menu(card)
        self.assertEqual([(i["label"], i.get("disabled", False)) for i in menu],
                         [("alice@example.com (current)", True), ("Add account…", False), ("Add API key…", False)])
        # Review on #6929: the account in use is information on Codex too, as on Claude: no switch command.
        self.assertNotIn("command", menu[0])

    def test_codex_with_one_and_three_other_saved_accounts(self):
        self.signed_in(A)
        self.keep(B)
        self.assertEqual([i["label"] for i in account_menu(self.card())],
                         ["alice@example.com (current)", "bob@work.io", "Add account…", "Add API key…"])
        self.keep(C)
        PEOPLE["acct-d"] = "dave@example.com"
        self.keep(auth("dave@example.com", "plus", "acct-d", SECRET_C))
        card = self.card()
        self.assertEqual([i["label"] for i in account_menu(card)],
                         ["alice@example.com (current)", "bob@work.io", "carol@example.org", "dave@example.com",
                          "Add account…", "Add API key…"])
        self.assertEqual([i["reply"] for i in account_menu(card)],
                         ["In use: alice@example.com", "Use bob@work.io", "Use carol@example.org",
                          "Use dave@example.com", "Add account", "Add API key"])
        self.assertNotIn("not listed", card["text"])

    def test_the_menu_holds_eight_items_and_says_how_many_are_left_out(self):
        self.signed_in(A)
        emails = self.people(9)
        card = self.card()
        menu = account_menu(card)
        self.assertEqual(len(menu), ac.LIMITS["menu_items"])
        self.assertEqual([i["label"] for i in menu],
                         ["alice@example.com (current)", *emails[:5], "Add account…", "Add API key…"],
                         "by label, the first that fit")
        self.assertIn("4 more saved accounts are not listed here", card["text"])
        # The card offers exactly what it lists: the account in use and the five shown.
        offered = acc.offered_keys(self.ws, "$card1")
        self.assertEqual(offered, [key_of("acct-a")] + [key_of(f"acct-u{i:02d}") for i in range(5)])
        # A signed-out core has no account in use to list: one more place for the others.
        cur = {"runtime": "codex", "signed_in": False, "shown": "", "key": key_of("acct-a")}
        others = [{"key": key_of(f"acct-u{i:02d}"), "label": e} for i, e in enumerate(emails)]
        in_use, shown, left = acc.listed(cur, others, signed_out=True)
        self.assertEqual((in_use, len(shown), left), (False, 6, 3))
        out = acc.menu_card(cur, others[:1], signed_out=True)[1]
        self.assertEqual([i["label"] for i in account_menu(out)], ["user00@example.com", "Add account…", "Add API key…"])
        self.assertEqual(out["groups"][0]["rows"][0]["subtitle"], "Not signed in")
        self.assertIn("1 more saved account is not listed", acc.menu_card(
            {"runtime": "codex", "signed_in": True, "shown": "a@b.co", "key": "0" * 16}, others[:6])[1]["text"])

    def test_claude_lists_the_account_in_use_and_add_only(self):
        self.RUNTIME = "claude"
        card = self.card()
        self.assert_shape(card, "susan@example.com", "Claude Code")
        self.assertEqual([i["label"] for i in account_menu(card)], ["Add account…", "Add API key…"])
        self.assertEqual([(i["label"], i.get("disabled", False)) for i in self.runtime_menu(card)],
                         [("Claude Code (current)", True), ("Codex", False)])

    def test_the_runtime_row_marks_the_runtime_in_use(self):
        self.signed_in(A)
        menu = self.runtime_menu(self.card())
        self.assertEqual([(i["label"], i["reply"], i["command"], i.get("disabled", False)) for i in menu],
                         [("Claude Code", "Switch the core to Claude Code", "card:runtime:core:claude", False),
                          ("Codex (current)", "Switch the core to Codex", "card:runtime:core:codex", True)])

    def test_every_command_is_one_its_handler_accepts(self):
        self.signed_in(A)
        self.keep(B)
        card = self.card()
        rtc = acc.runtime_card()
        for item in account_menu(card):
            if item.get("disabled"):
                self.assertNotIn("command", item, "the account in use switches nothing")
                continue
            cmd = ac.parse_reply(item["command"])
            self.assertEqual((cmd.kind, cmd.target, cmd.confirmed), (acc.KIND, acc.TARGET, False), item)
            self.assertTrue(cmd.verb in (acc.ADD, acc.KEY_ADD) or acc.KEY_RE.fullmatch(cmd.verb), item)
            self.assertEqual(item["command"], ac.reply(acc.KIND, acc.TARGET, cmd.verb))
        for item in self.runtime_menu(card):
            cmd = ac.parse_reply(item["command"])
            self.assertEqual((cmd.kind, cmd.target), (rtc.KIND, rtc.TARGET), item)
            self.assertIn(cmd.verb, rtc.NAMES)
            # The runtime card's own button for that runtime sends the same words and command.
            mine = [b for b in rtc.menu_card("codex")[1]["buttons"] if b["command"] == item["command"]]
            self.assertEqual([b["reply"] for b in mine], [item["reply"]])
        import issued_cards
        offers = issued_cards.offered(card)
        for item in account_menu(card) + self.runtime_menu(card):
            self.assertEqual(offers[item["reply"]], item.get("command", ""), "each pick's words name one command")

    def test_picks_act_through_the_existing_handlers(self):
        self.signed_in(A)
        self.keep(B)
        self.card()
        # The account in use (a client that ignores `disabled`): plain words, nothing starts.
        rc, out = self.tap("In use: alice@example.com")
        self.assertEqual((rc, out["status"]), (1, ac.WORDS))
        # The runtime in use: the runtime card's handler answers, from the account card's tap.
        rtc = acc.runtime_card()
        with mock.patch.object(rtc, "runtime", lambda: "codex"):
            rc, out = self.tap("Switch the core to Codex", source_message_id="$t2")
        self.assertEqual((rc, out["status"]), (0, "say"))
        self.assertIn("already running on Codex", out["say"])
        # The other runtime: handed to that handler as it is, with this tap.
        seen = []
        with mock.patch.object(rtc, "cmd_reply", lambda ws, args, **kw: seen.append((ws, args.task_file, kw)) or 0):
            rc, _ = self.run_tap_raw("Switch the core to Claude Code")
        self.assertEqual((rc, seen[0][0], seen[0][2]["core"]), (0, self.ws, CORE))
        # Then "Use" and "Add" act as before.
        self.assertEqual(self.tap("Use bob@work.io", source_message_id="$t3")[1]["status"], "started")
        self.assertEqual(self.tap("Add account", source_message_id="$t4")[1]["status"], "say")
        self.assertEqual(self.launch.calls[0][0][self.launch.calls[0][0].index("--key") + 1], key_of("acct-b"))

    def run_tap_raw(self, label):
        path = self.ws / f"task-{next(TASKS)}.txt"
        path.write_text(task(label, reply_to_event="$card1",
                             card_click=json.dumps({"card_id": acc.CARD_ID, "action": label})))
        with contextlib.redirect_stdout(io.StringIO()):
            rc = acc.main(["--workspace", str(self.ws), "reply", "--task-file", str(path)], core=CORE,
                          popen=self.launch, run=self.claude_run, execute=lambda *a, **k: self.fake.execute(*a, **k),
                          codex_read=codex_read_from(self))
        return rc, None

    def test_no_token_or_path_reaches_the_card(self):
        self.signed_in(A)
        self.keep(B)
        self.people(3)
        seen = json.dumps(self.card())
        for secret in (SECRET_A, SECRET_B, SECRET_C, "access_token", "refresh_token", "id_token", "auth.json",
                       str(self.app), str(self.home), str(self.ws), "accounts/codex", "acct-a", "acct-b"):
            self.assertNotIn(secret, seen)


class Switch(Base):
    def setUp(self):
        super().setUp()
        self.signed_in(A)
        self.keep(B)
        self.post()
        self.tap("Use bob@work.io")
        argv = self.launch.calls[0][0]
        self.attempt = argv[argv.index("--attempt") + 1]
        self.key = key_of("acct-b")

    def switch(self, attempt=None):
        return self.run_(["switch", "--room", DM, "--key", self.key, "--attempt", attempt or self.attempt])

    def test_switched_sign_in_verified_and_restart_requested(self):
        rc, out = self.switch()
        self.assertEqual((rc, out["outcome"]), (0, "done"))
        self.assertEqual(self.restarts, [B], "the saved sign-in is in place before the restart")
        self.assertEqual(self.live(), B)
        self.assertEqual(stat.S_IMODE((self.home / "auth.json").stat().st_mode), 0o600)
        self.assertEqual(acc.codex_signins.auth_of(self.ws, key_of("acct-a")), A, "the previous account stays saved")
        self.assertEqual(out["say"], "I asked the core to restart with bob@work.io's sign-in, and its heartbeat "
                                     "came back after the request. Saved sign-in verified: Codex confirms it is "
                                     "bob@work.io. The running core's own account isn't confirmed.")
        self.assertEqual((out["verified"], out["restart"], out["core_identity"]),
                         ("saved-sign-in", "requested", "unconfirmed"))
        last = self.fake.cards()[-1]
        self.assertEqual((last["id"], last["state"]), (acc.NOTE_ID, "done"))
        self.assertFalse(self.ws.joinpath(*acc.RUNNING).exists())

    def test_a_saved_login_another_codex_here_holds_is_never_copied(self):
        """2026-11-25: a switch to a saved account read "Codex isn't signed in anymore" within two minutes: a local
        Codex agent held the same login, and its refresh ended the core's copy."""
        agent = self.home.parent / "agent-home"
        agent.mkdir()
        (agent / "auth.json").write_text(B)
        self.agent_homes = [agent]
        rc, out = self.switch()
        self.assertEqual((rc, out["outcome"]), (1, "error"))
        self.assertEqual(out["say"], "Couldn't switch to bob@work.io: another Codex on this computer is signed in "
                                     "with that account, and two copies of one sign-in end each other when either "
                                     "refreshes. Sign in to it here with \"Add account\" instead. Nothing changed.")
        self.assertEqual((self.live(), self.restarts), (A, []), "nothing written, no restart")

    def test_an_agent_sharing_the_cores_own_login_file_is_not_another_holder(self):
        agent = self.home.parent / "agent-home"
        agent.mkdir()
        os.symlink(self.home / "auth.json", agent / "auth.json")     # the desktop's default: the agent links the core's
        other = self.home.parent / "other-home"
        other.mkdir()
        (other / "auth.json").write_text(C)
        self.agent_homes = [agent, other, self.home.parent / "gone"]
        rc, out = self.switch()
        self.assertEqual((rc, out["outcome"]), (0, "done"))
        self.assertEqual(self.live(), B)

    def test_a_restart_that_did_not_happen_puts_the_previous_sign_in_back(self):
        self.restart_rc = 4
        rc, out = self.switch()
        self.assertEqual((rc, out["outcome"]), (1, "error"))
        self.assertEqual(self.live(), A)
        self.assertIn("I'm still signed in as alice@example.com", out["say"])
        self.assertIn("put off", out["say"])

    def test_a_sign_in_overwritten_during_the_restart_is_reported(self):
        self.restart_writes = A
        rc, out = self.switch()
        self.assertEqual(out["outcome"], "error")
        self.assertIn("But its saved sign-in is alice@example.com, not bob@work.io", out["say"])

    def reset_attempt(self):
        rec = {"attempt": self.attempt, "key": self.key, "room": DM, "ts": 1e12}
        self.ws.joinpath(*acc.RUNNING).write_text(json.dumps(rec))

    def test_an_unreadable_previous_sign_in_is_never_replaced(self):
        (self.home / "auth.json").unlink()
        (self.home / "auth.json").mkdir()
        rc, out = self.switch()
        self.assertEqual((rc, out["outcome"]), (1, "error"))
        self.assertIn("could not be read", out["say"])
        self.assertEqual(self.restarts, [])
        self.assertTrue((self.home / "auth.json").is_dir())

    def test_a_previous_sign_in_that_cannot_be_saved_is_never_replaced(self):
        for text in ("{not json", json.dumps({"OPENAI_API_KEY": "sk-SECRET"})):
            with self.subTest(text=text[:8]):
                self.signed_in(text)
                self.restarts.clear()
                rc, out = self.switch()
                self.assertEqual(out["outcome"], "error")
                self.assertIn("left it in place", out["say"])
                self.assertEqual((self.restarts, self.live()), ([], text))
                self.assertNotIn("sk-SECRET", json.dumps(out))
                self.reset_attempt()

    def test_a_definite_restart_failure_restores_an_absent_sign_in(self):
        (self.home / "auth.json").unlink()
        for rc_ in acc.NOT_RESTARTED:
            with self.subTest(rc=rc_):
                self.restart_rc = rc_
                rc, out = self.switch()
                self.assertEqual(out["outcome"], "error")
                self.assertFalse((self.home / "auth.json").exists(), "absence is put back too")
                self.reset_attempt()

    def test_an_uncertain_restart_failure_keeps_the_new_sign_in_and_says_so(self):
        self.restart_rc = 1
        rc, out = self.switch()
        self.assertEqual(out["outcome"], "error")
        self.assertEqual(self.live(), B, "the core may already run on it, so it is not swapped back")
        self.assertIn("can't tell which account", out["say"])

    def test_no_fresh_heartbeat_is_said_and_the_sign_in_still_verified(self):
        self.ready_ok = False
        rc, out = self.switch()
        self.assertEqual(out["outcome"], "info")
        self.assertIn("I haven't seen a heartbeat from the core session since", out["say"])
        self.assertIn("Saved sign-in verified", out["say"])
        self.assertEqual(len(self.ready_since), 1)

    def test_an_early_refusal_requests_no_restart(self):
        (self.home / "auth.json").write_text("{not json")
        rc, out = self.switch()
        self.assertEqual((out["outcome"], out["restart"]), ("error", "not-requested"))
        self.assertEqual(self.restarts, [])

    def test_a_restart_that_was_put_off_was_still_requested(self):
        self.restart_rc = 4
        rc, out = self.switch()
        self.assertEqual((out["outcome"], out["restart"]), ("error", "requested"))

    def test_codex_not_confirming_the_saved_sign_in_is_an_error(self):
        self.live_answer = {}
        rc, out = self.switch()
        self.assertEqual(out["outcome"], "error")
        self.assertIn("did not confirm", out["say"])

    def test_codex_naming_another_account_is_an_error(self):
        self.live_answer = {"kind": "chatgpt", "email": "alice@example.com"}
        rc, out = self.switch()
        self.assertEqual(out["outcome"], "error")
        self.assertIn("not bob@work.io", out["say"])

    def assertNoRestartClaim(self, ready, answer):
        self.ready_ok, self.live_answer = ready, answer
        rc, out = self.switch()
        self.assertNotIn("restarted", out["say"])
        self.assertNotIn("Switched", out["say"])
        self.assertIn("I asked the core to restart", out["say"])

    def test_a_fresh_beat_and_the_wanted_account_claims_no_restart(self):
        self.assertNoRestartClaim(True, None)

    def test_no_beat_and_the_wanted_account_claims_no_restart(self):
        self.assertNoRestartClaim(False, None)

    def test_a_fresh_beat_and_no_confirmation_claims_no_restart(self):
        self.assertNoRestartClaim(True, {})

    def test_a_fresh_beat_and_another_account_claims_no_restart(self):
        self.assertNoRestartClaim(True, {"kind": "chatgpt", "email": "alice@example.com"})

    def test_settlement_is_bound_to_the_whole_recorded_attempt(self):
        rec = json.loads(self.ws.joinpath(*acc.RUNNING).read_text())
        for field, value in (("key", key_of("acct-c")), ("room", ROOM)):
            with self.subTest(field=field):
                self.ws.joinpath(*acc.RUNNING).write_text(json.dumps({**rec, field: value}))
                rc, out = self.switch()
                self.assertEqual(rc, 2)
                self.assertEqual(self.restarts, [])
                self.assertTrue(self.ws.joinpath(*acc.RUNNING).exists(), "another attempt's record stays")

    def test_a_newer_attempt_recorded_mid_switch_is_not_cleared(self):
        newer = {"attempt": "9-cafebabe", "key": self.key, "room": DM, "ts": 2e12}

        def restart():
            self.ws.joinpath(*acc.RUNNING).write_text(json.dumps(newer))
            return 0
        self.restart = restart
        self.switch()
        self.assertEqual(json.loads(self.ws.joinpath(*acc.RUNNING).read_text()), newer)

    def test_a_switch_already_executing_refuses_a_second_and_blocks_admission(self):
        from file_lock import try_lock_fd, unlock_fd
        fd = os.open(str(self.ws.joinpath(*acc.EXEC_LOCK)), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            self.assertTrue(try_lock_fd(fd))
            self.assertTrue(acc.executing(self.ws))
            rc, out = self.switch()
            self.assertEqual((rc, out["why"]), (2, "another switch is running"))
            self.assertEqual(self.restarts, [])
            self.ws.joinpath(*acc.RUNNING).unlink()
            self.assertFalse(acc.admit(self.ws, {"attempt": "x", "ts": 1.0}, 1.0))
            unlock_fd(fd)
        finally:
            os.close(fd)
        self.assertFalse(acc.executing(self.ws))
        self.assertTrue(acc.admit(self.ws, {"attempt": "x", "ts": 1.0}, 1.0))
        self.assertFalse(acc.admit(self.ws, {"attempt": "y", "ts": 2.0}, 2.0), "one attempt at a time")

    def test_another_attempt_or_a_bad_key_is_refused(self):
        rc, out = self.switch("0-deadbeef")
        self.assertEqual(rc, 2)
        self.assertEqual(self.restarts, [])
        rc, out = self.run_(["switch", "--room", DM, "--key", "../../x", "--attempt", self.attempt])
        self.assertEqual(rc, 2)
        self.assertEqual(self.live(), A)

    def test_restart_runs_the_graceful_restart_outside_the_in_session_guard(self):
        seen = {}

        def run(argv, **kw):
            seen.update(argv=argv, env=kw["env"])
            return mock.Mock(returncode=0)
        self.assertEqual(acc.restart_core(run), 0)
        self.assertEqual(seen["argv"], ["bash", str(acc.RESTART)])
        self.assertEqual(seen["env"]["SUTANDO_ALLOW_INSESSION_RESTART"], "1")
        self.assertTrue(acc.RESTART.is_file())


class Edges(Base):
    """The failure branches: each says what it could not do and changes nothing it should not."""

    def test_a_use_tap_on_a_claude_core_keeps_no_saved_accounts(self):
        self.signed_in(A)
        self.keep(B)
        self.post()
        self.RUNTIME = "claude"
        rc, out = self.tap("Use bob@work.io")
        self.assertEqual((rc, out["say"]), (2, acc.GONE))
        self.assertEqual(self.launch.calls, [])

    def test_a_key_no_longer_saved_and_a_restore_that_fails_after_a_failed_write(self):
        self.signed_in(A)
        state, words = acc.do_switch(self.ws, "0" * 16)
        self.assertEqual((state, words), ("error", "Couldn't switch: that account is no longer saved here. Nothing changed."))
        self.keep(B)
        with mock.patch.object(acc, "save_current", side_effect=OSError("ro")), \
                mock.patch.object(acc, "_restore", side_effect=OSError("ro")):
            state, words = acc.do_switch(self.ws, key_of("acct-b"), restart=lambda: 0)
        self.assertIn("could not be written (OSError)", words)
        self.assertEqual(self.live(), A)

    def test_an_attempt_replaced_while_it_waited_for_the_lock_does_nothing(self):
        self.signed_in(A)
        self.keep(B)
        self.post()
        self.tap("Use bob@work.io")
        argv = self.launch.calls[0][0]
        attempt = argv[argv.index("--attempt") + 1]
        with mock.patch.object(acc, "is_recorded", side_effect=[True, False]):
            rc, out = self.run_(["switch", "--room", DM, "--key", key_of("acct-b"), "--attempt", attempt])
        self.assertEqual((rc, out["why"]), (2, "that attempt is not the one under way"))
        self.assertEqual(self.restarts, [])

    def test_runtime_codex_home_and_store_resolve_from_config(self):
        import sutando_config
        import codex_account
        for value, want in (("codex", "codex"), ("claude", "claude")):
            with mock.patch.object(sutando_config, "resolve_core_runtime", return_value=value):
                self.assertEqual(_real_runtime(), want)
        with mock.patch.object(sutando_config, "resolve_core_runtime", side_effect=RuntimeError("x")):
            self.assertEqual(_real_runtime(), "claude")
        with mock.patch.object(codex_account, "home", return_value=self.home):
            self.assertEqual(_real_codex_home(), self.home)

    def test_saved_skips_what_it_cannot_read(self):
        self.keep(B)
        self.store.mkdir(parents=True)
        (self.store / "notakey.json").write_text("{}")
        (self.store / ("0" * 16 + ".json")).write_text("{")
        (self.store / ("1" * 16 + ".json")).write_text(json.dumps({"label": 3}))
        acc.import_desktop_codex(self.ws)
        self.assertEqual([x["key"] for x in acc.saved(self.ws)], [key_of("acct-b")])
        self.assertIsNone(acc._live_auth(self.ws / "nowhere"))

    def test_claude_status_unreadable_answers(self):
        import sutando_config
        with mock.patch.object(sutando_config, "resolve_claude_sutando_config_dir", side_effect=RuntimeError("x")):
            for run in (mock.Mock(side_effect=OSError("no claude")), mock.Mock(return_value=mock.Mock(stdout="nope")),
                        mock.Mock(return_value=mock.Mock(stdout="[]"))):
                self.assertEqual(acc.claude_status(run)["signed_in"], None)

    def test_current_without_a_usable_home_or_with_an_api_key(self):
        import codex_account
        with mock.patch.object(acc, "codex_home", side_effect=codex_account.NoHome("refused")), \
                mock.patch.dict(os.environ, {"CODEX_HOME": ""}):
            self.assertEqual(acc.current("codex")["signed_in"], None)
            rc, out = self.post()
            sent = json.dumps(self.fake.calls)
            self.assertNotIn("could not read", sent)
            self.assertNotIn("signed in as", sent)
        # Refused from here, but the seat's own CODEX_HOME holds the sign-in: that is the account named.
        (self.home / "auth.json").write_text("{}")
        with mock.patch.object(acc, "codex_home", side_effect=codex_account.NoHome("refused")), \
                mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)}), \
                mock.patch.object(codex_account, "read", return_value={"kind": "chatgpt", "email": "a@example.com", "verified": True}):
            cur = acc.current("codex")
            self.assertEqual((cur["signed_in"], cur["shown"]), (True, "a@example.com"))
        with mock.patch.object(acc, "codex_home", side_effect=codex_account.NoHome("refused")), \
                mock.patch.dict(os.environ, {"CODEX_HOME": "relative/home"}):
            self.assertIsNone(acc.current("codex")["signed_in"])
        self.signed_in(json.dumps({"OPENAI_API_KEY": "sk-SECRET"}))
        with mock.patch.object(codex_account, "read", return_value={"kind": "apiKey"}):
            self.assertEqual(acc.current("codex")["shown"], "an OpenAI API key")
        (self.home / "auth.json").unlink()
        self.assertFalse(acc.current("codex", codex_read=lambda h: {})["signed_in"])

    def test_the_core_lane_helpers_ask_pool_provision(self):
        pp = mock.Mock()
        pp.core_lane.return_value = CORE
        pp.core_actions.return_value = (mock.Mock(execute="EXEC"),)
        with mock.patch.dict(sys.modules, {"pool_provision": pp}):
            self.assertEqual(acc._core(self.ws), CORE)
            self.assertEqual(acc._execute(self.ws, "s_dspace"), "EXEC")
        with mock.patch.object(connections, "owner_dm", return_value=DM):
            self.assertEqual(_real_owner_dm(self.ws, CORE), DM)

    def test_post_failures_are_named(self):
        body, card = acc.notice_card("info", "x", "words")
        self.assertEqual(acc._post(self.ws, ROOM, body, card, "op", core=CORE, execute=self.fake.execute)["status"],
                         "failed")
        self.assertIn("RuntimeError", acc._post(self.ws, DM, body, card, "op", core=CORE,
                                                 execute=mock.Mock(side_effect=RuntimeError("down")))["why"])
        with mock.patch.object(acc.issued_cards, "record", side_effect=OSError("ro")):
            out = acc._post(self.ws, DM, body, card, "op", core=CORE, execute=self.fake.execute)
        self.assertEqual(out["status"], "posted")
        self.assertIn("will not act", out["why"])

    def test_cmd_post_degrades_and_prints(self):
        self.signed_in(A)
        with mock.patch.object(acc, "save_current", side_effect=OSError("ro")), \
                mock.patch.object(acc, "remember_keys", side_effect=OSError("ro")):
            rc, out = self.post()
        self.assertEqual(out["status"], "posted")
        self.assertIn("will not act", out["why"])
        with mock.patch.object(acc, "menu_card", side_effect=acc.ac.CardError("too long")):
            rc, out = self.post()
        self.assertEqual((rc, out["status"]), (1, "failed"))
        rc, out = self.run_(["post", "--room", DM, "--print"])
        self.assertEqual(out["handler"], acc.HANDLER)

    def test_reply_failures_change_nothing(self):
        rc, out = self.run_(["reply", "--task-file", str(self.ws / "gone.txt")])
        self.assertEqual((rc, out["status"]), (2, "refused"))
        self.signed_in(A)
        self.keep(B)
        self.post()
        use = "Use bob@work.io"
        with mock.patch.object(acc, "admit", side_effect=OSError("ro")):
            rc, out = self.tap(use)
        self.assertEqual((rc, out["status"]), (1, "failed"))
        self.launch = mock.Mock(side_effect=OSError("no fork"))
        rc, out = self.tap(use)
        self.assertEqual((rc, out["status"]), (1, "failed"))
        self.assertFalse(self.ws.joinpath(*acc.RUNNING).exists(), "a failed start clears its own record")
        self.launch = Launch()
        rc, out = self.tap(use)
        self.assertEqual(out["status"], "started", "a start that changed nothing leaves the tap free to act")

    def test_reply_without_a_core_row_and_to_another_target(self):
        self.signed_in(A)
        self.post()
        path = self.ws / f"task-{next(TASKS)}.txt"
        path.write_text(task("Use x", reply_to_event="$card1",
                             card_click=json.dumps({"card_id": acc.CARD_ID, "action": "Use x"})))
        verdict = mock.Mock(command=mock.Mock(target="worker", verb="add"))
        with mock.patch.object(acc.ac, "click_verdict", return_value=verdict), \
                mock.patch.object(acc.ac, "click_answer", return_value=None), \
                mock.patch.object(acc, "_core", side_effect=RuntimeError("no row")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = acc.main(["--workspace", str(self.ws), "reply", "--task-file", str(path)])
        self.assertEqual((rc, json.loads(out.getvalue())["say"]), (2, acc.GONE))

    def test_restart_core_timeout_and_missing_bash(self):
        self.assertEqual(acc.restart_core(mock.Mock(side_effect=acc.subprocess.TimeoutExpired("bash", 1))), 124)
        self.assertEqual(acc.restart_core(mock.Mock(side_effect=OSError("no bash"))), 127)

    def beat(self, at, session="sutando-core", socket="/tmp/sutando-tmux.sock"):
        cores = self.ws / "state" / "cores"
        cores.mkdir(parents=True, exist_ok=True)
        (cores / "h.alive").write_text(json.dumps({"pid": 1, "heartbeat_pid": 2, "session": session,
                                                    "socket": socket, "last_beat_at": at}))

    def fresh(self, since):
        import util_paths
        with mock.patch.object(util_paths, "_host_label", return_value="h"):
            return acc.fresh_beat(self.ws, since)

    def test_a_beat_after_the_request_from_the_core_session_is_fresh(self):
        self.beat(1001.0)
        self.assertTrue(self.fresh(1000.0))

    def test_a_beat_before_the_request_is_not_fresh(self):
        self.beat(999.0)
        self.assertFalse(self.fresh(1000.0))

    def test_a_beat_from_another_session_is_not_the_cores(self):
        self.beat(1001.0, session="sutando-core-watcher")
        self.assertFalse(self.fresh(1000.0))

    def test_a_beat_on_another_socket_is_not_the_cores(self):
        self.beat(1001.0, socket="/tmp/other.sock")
        self.assertFalse(self.fresh(1000.0))

    def test_the_core_session_and_socket_follow_the_launch_env(self):
        env = {"SUTANDO_TMUX_SESSION": "core-b", "SUTANDO_TMUX_SOCKET": "/tmp/b.sock"}
        with mock.patch.dict(os.environ, env):
            self.beat(1001.0)
            self.assertFalse(self.fresh(1000.0))
            self.beat(1001.0, session="core-b", socket="/tmp/b.sock")
            self.assertTrue(self.fresh(1000.0))

    def test_unreadable_heartbeats_are_not_fresh(self):
        self.assertFalse(self.fresh(0.0))
        cores = self.ws / "state" / "cores"
        cores.mkdir(parents=True, exist_ok=True)
        for name, text in (("list", "[]"), ("broken", "{"), ("bad-time", json.dumps(
                {"session": "sutando-core", "socket": "/tmp/sutando-tmux.sock", "last_beat_at": "x"}))):
            with self.subTest(case=name):
                (cores / "h.alive").write_text(text)
                self.assertFalse(self.fresh(0.0))
        import util_paths
        with mock.patch.object(util_paths, "_host_label", side_effect=RuntimeError("x")):
            self.assertFalse(acc.fresh_beat(self.ws, 0.0))

    def test_core_ready_waits_for_a_fresh_beat_within_the_limit(self):
        import util_paths
        t = [1000.0]
        polls = []

        def sleep(_):
            t[0] += acc.READY_POLL_S
            polls.append(1)
            if len(polls) == 2:
                self.beat(1500.0)
        with mock.patch.object(util_paths, "_host_label", return_value="h"):
            self.assertTrue(acc.core_ready(self.ws, 1200.0, sleep=sleep, clock=lambda: t[0]))
            self.assertFalse(acc.core_ready(self.ws, 2000.0, sleep=sleep, clock=lambda: t[0]))

    def test_live_account_asks_codex_and_email_reads_only_the_claim(self):
        import codex_account
        with mock.patch.object(codex_account, "from_app_server", return_value=None):
            self.assertEqual(acc.live_account(self.home), {})
        self.assertEqual(acc._email(B), "bob@work.io")
        for bad in ("{", "[]", json.dumps({"tokens": {"id_token": {"raw_jwt": jwt({"email": "p@q.r"})}}})):
            self.assertIn(acc._email(bad), ("", "p@q.r"))

    def test_do_switch_refusals_before_anything_is_written(self):
        import codex_account
        with mock.patch.object(acc, "codex_home", side_effect=codex_account.NoHome("refused")):
            state, words = acc.do_switch(self.ws, key_of("acct-b"))
        self.assertIn("not usable", words)
        self.signed_in(A)
        with mock.patch.object(acc, "_saved_auth", return_value=None):
            self.assertIn("no longer saved here", acc.do_switch(self.ws, key_of("acct-b"))[1])
        self.keep(B)
        with mock.patch.object(acc, "save_current", return_value=False), \
                mock.patch.object(acc, "_saved_auth", side_effect=lambda st, k: B if k == key_of("acct-b") else None):
            state, words = acc.do_switch(self.ws, key_of("acct-b"), restart=lambda: 0)
        self.assertIn("could not be written", words)
        self.assertEqual(self.live(), A)

    def test_a_restore_that_fails_says_which_sign_in_the_core_will_use(self):
        self.signed_in(A)
        self.keep(B)
        with mock.patch.object(acc, "_restore", side_effect=OSError("ro")):
            state, words = acc.do_switch(self.ws, key_of("acct-b"), restart=lambda: 4)
        self.assertIn("could not be put back", words)

    def test_the_outcome_is_posted_again_until_it_lands(self):
        self.signed_in(A)
        self.keep(B)
        self.post()
        self.tap("Use bob@work.io")
        argv = self.launch.calls[0][0]
        attempt = argv[argv.index("--attempt") + 1]
        posts = iter([{"status": "failed"}, {"status": "posted", "event_id": "$x"}])
        slept = []
        with mock.patch.object(acc, "_post", side_effect=lambda *a, **k: next(posts)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                acc.main(["--workspace", str(self.ws), "switch", "--room", DM, "--key", key_of("acct-b"),
                          "--attempt", attempt], restart=lambda: 0, sleep=slept.append, ready=self.ready,
                         live=self.live_account)
        self.assertEqual(slept, [acc.SETTLE_PAUSE_S])

    def test_main_resolves_the_workspace(self):
        import workspace_default
        with mock.patch.object(workspace_default, "resolve_workspace", return_value=self.ws):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                acc.main(["status"], codex_read=codex_read_from(self))
        self.assertIn("words", json.loads(out.getvalue()))


_real_runtime, _real_codex_home, _real_owner_dm = acc.runtime, acc.codex_home, acc._owner_dm


ACCT_A = {"accountUuid": "11111111-aaaa-4aaa-8aaa-111111111111", "emailAddress": "alice@example.com",
          "organizationUuid": "22222222-bbbb-4bbb-8bbb-222222222222", "organizationName": "Acme",
          "organizationRole": "admin"}
ACCT_B = {"accountUuid": "33333333-cccc-4ccc-8ccc-333333333333", "emailAddress": "bob@work.io",
          "organizationUuid": "44444444-dddd-4ddd-8ddd-444444444444",
          "organizationName": "bob@work.io's Organization"}  # personal: email alone
FAR = 4102444800000  # 2100: a saved sign-in no switch needs to check
OAUTH_A = {"accessToken": SECRET_A, "refreshToken": SECRET_A + "-r", "expiresAt": FAR, "scopes": ["user:inference"]}
OAUTH_B = {"accessToken": SECRET_B, "refreshToken": SECRET_B + "-r", "expiresAt": FAR + 1, "scopes": ["user:inference"]}
MCP = {"mcpOAuth": {"server": {"accessToken": SECRET_C}}}


class SelfRunBase(Base):
    """A Claude core no desktop switches, signed in to A, with a fake Keychain."""
    RUNTIME = "claude"

    def setUp(self):
        super().setUp()
        self.service = "Claude Code-credentials-" + hashlib.sha256(str(self.cdir).encode()).hexdigest()[:8]
        self.token_posts = []
        net = mock.patch.object(acc.signins, "_token_post", side_effect=self.no_network)
        net.start()
        self.addCleanup(net.stop)
        self.profile, self.profile_asks = None, []
        who = mock.patch.object(acc.signins, "_profile_get", side_effect=self.profile_answer)
        who.start()
        self.addCleanup(who.stop)
        self.sign_in(ACCT_A, OAUTH_A)

    def tap(self, label, *, confirm=True, **kw):
        """A tap; the question a switch asks first is answered "Switch" unless `confirm` is False."""
        rc, out = super().tap(label, **kw)
        if not confirm or out.get("status") != "asked":
            return rc, out
        return super().tap(acc.SWITCH_WORDS, event=out["event_id"], card_id=acc.CORE_CONFIRM_ID,
                           source_message_id=f"$confirm{len(self.fake.calls)}")

    def no_network(self, body):
        raise AssertionError("an unexpired saved sign-in was checked over the network")

    def profile_answer(self, access):
        """The profile endpoint: unreachable unless a test sets `self.profile` (access token -> (status, body))."""
        self.profile_asks.append(access)
        if self.profile is None:
            raise OSError("unreachable")
        return self.profile(access)

    def items(self):
        return json.loads(self.keychain.read_text()) if self.keychain.exists() else []

    def item(self, service, account=None):
        hit = [i for i in self.items() if i["s"] == service and (account is None or i["a"] == account)]
        return hit[0]["p"] if hit else None

    def sign_in(self, acct, oauth, other=None):
        """The folder signed in as Claude Code leaves it: the identity in .claude.json, the token in its item."""
        cfg = self.cdir / ".claude.json"
        data = json.loads(cfg.read_text()) if cfg.exists() else {"numStartups": 7, "projects": {}}
        data["oauthAccount"] = acct
        cfg.write_text(json.dumps(data))
        blob = json.dumps({"claudeAiOauth": oauth, **(other if other is not None else MCP)})
        items = [i for i in self.items() if i["s"] != self.service] + [{"s": self.service, "a": "me", "p": blob}]
        self.keychain.write_text(json.dumps(items))
        self.claude_json = {"loggedIn": True, "email": acct["emailAddress"]}

    def claude_run(self, argv, **kw):
        """`claude auth status` reads the folder: the account its config names once a switch wrote it."""
        if self.auth_follows_folder:
            self.claude_json = {"loggedIn": True, "email": self.identity()["emailAddress"]}
        return super().claude_run(argv, **kw)

    auth_follows_folder = False

    def put_raw(self, blob):
        """The folder's Claude Code item holding `blob` as it is."""
        items = [i for i in self.items() if i["s"] != self.service] + [{"s": self.service, "a": "me", "p": blob}]
        self.keychain.write_text(json.dumps(items))

    def live_oauth(self):
        return json.loads(self.item(self.service))["claudeAiOauth"]

    def identity(self):
        return json.loads((self.cdir / ".claude.json").read_text())["oauthAccount"]

    def both_saved(self):
        """A saved by a card, then the owner signs in to B in the folder and a card saves B and offers A."""
        self.post()
        self.sign_in(ACCT_B, OAUTH_B)
        self.post()
        return self.fake.cards()[-1]

    def tearDown(self):
        # Nothing secret in any file but the fake keychain, nor on any argv `security` was given.
        for path in [*self.ws.rglob("*"), *self.cdir.rglob("*")]:
            if path.is_file():
                text = path.read_text(errors="replace")
                self.assertFalse([t for t in (SECRET_A, SECRET_B, SECRET_C) if t in text], path)
        argv = self.security_log.read_text() if self.security_log.exists() else ""
        self.assertFalse([t for t in (SECRET_A, SECRET_B, SECRET_C, SECRET_A.encode().hex()[:24]) if t in argv])
        super().tearDown()



class SelfRunClaude(SelfRunBase):
    """Its sign-ins saved in the (fake) Keychain, switched with no restart."""

    def test_post_saves_the_sign_in_only_in_the_keychain_and_a_private_index(self):
        rc, _ = self.post()
        self.assertEqual(rc, 0)
        key = hashlib.sha256("\0".join([ACCT_A["accountUuid"], ACCT_A["organizationUuid"],
                                        ACCT_A["emailAddress"]]).encode()).hexdigest()[:16]
        self.assertEqual(json.loads(self.item(acc.signins.SAVED_SERVICE, key)), OAUTH_A)  # the token only, no MCP
        index = self.ws / "state" / "claude-signins.json"
        self.assertEqual(stat.S_IMODE(index.stat().st_mode), 0o600)
        entry = json.loads(index.read_text())["accounts"][key]
        self.assertEqual((entry["label"], entry["account"]), ("alice@example.com · Acme", ACCT_A))
        self.assertFalse(any("-w" in json.loads(line) and json.loads(line)[0] == "add-generic-password"
                             for line in self.security_log.read_text().splitlines()))

    def test_the_menu_lists_saved_accounts_with_use_forget_and_add_and_no_ids(self):
        card = self.both_saved()
        self.assertIsNone(ac.problem(card))
        rows = card["groups"][0]["rows"]
        menu = account_menu(card)
        self.assertEqual([(i["label"], i.get("disabled", False)) for i in menu],
                         [("bob@work.io (current)", True), ("alice@example.com · Acme", False), ("Add account…", False),
                          ("Add API key…", False)])
        self.assertEqual(menu[1]["reply"], "Use alice@example.com · Acme")
        forget = rows[2]["actions"][0]["items"]
        self.assertEqual(rows[2]["title"], "Saved")
        self.assertEqual([(i["label"], bool(i.get("confirm"))) for i in forget], [("Forget alice@example.com · Acme", True)])
        self.assertEqual(card["text"], "I'm using bob@work.io.")
        self.assertEqual(card["note"], "Never send sign-in codes or tokens here.")
        shown = json.dumps([card["text"], [i["label"] for i in menu + forget], [r.get("subtitle") for r in rows]])
        for ident in ("11111111", "22222222", "33333333", "44444444", "org "):
            self.assertNotIn(ident, shown)

    def test_use_switches_the_folders_item_and_identity_with_no_restart(self):
        self.both_saved()
        self.auth_follows_folder = True
        rc, out = self.tap("Use alice@example.com · Acme", event="$card2")
        self.assertEqual((rc, out["status"]), (0, "done"))
        self.assertEqual(out["say"], "Switched to alice@example.com · Acme. Sessions follow on their next request.")
        self.assertNotIn("restart", out["say"].lower())
        self.assertEqual(self.live_oauth(), OAUTH_A)
        self.assertEqual(json.loads(self.item(self.service))["mcpOAuth"], MCP["mcpOAuth"])  # the rest kept
        self.assertEqual([i["a"] for i in self.items() if i["s"] == self.service], ["me"])  # updated in place
        self.assertEqual(self.identity(), ACCT_A)
        self.assertEqual(json.loads((self.cdir / ".claude.json").read_text())["numStartups"], 7)
        self.assertEqual((self.launch.calls, self.restarts), ([], []))
        # One fresh card tells the outcome and names the account now in use, offering the way back.
        card = self.fake.cards()[-1]
        self.assertEqual(len(self.fake.calls), 4)  # two cards, the question, the outcome
        self.assertEqual((card["id"], self.fake.calls[-1][1]["reply_to"]), (acc.CARD_ID, "$card3"))
        # The outcome is the card's one line; its Account row names the account now in use.
        self.assertEqual((card["text"], card["groups"][0]["rows"][0]["subtitle"]), (out["say"], "alice@example.com · Acme"))
        self.assertEqual([(i["label"], i.get("disabled", False)) for i in account_menu(card)[:2]],
                         [("alice@example.com · Acme (current)", True), ("bob@work.io", False)])

    def session_account(self, *extra, rc=0):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, seat_env(self.cdir, self.ws)), contextlib.redirect_stdout(buf):
            self.assertEqual(acc.main(["--workspace", str(self.ws), "session-account", *extra]), rc)
        return json.loads(buf.getvalue())

    def test_a_session_account_pair_is_asked_until_the_owner_keeps_it(self):
        self.both_saved()
        self.tap("Use alice@example.com · Acme", event="$card2")
        pair = ["--start", "bob@work.io", "--dest", "alice@example.com", "--org", "Acme"]
        other = ["--start", "carol@example.net", "--dest", "alice@example.com", "--org", "Acme"]
        self.assertFalse(self.session_account(*other)["approved"], "a session started elsewhere is asked")
        self.assertEqual(self.session_account(*other, "--approve"), {"status": "approved"})
        self.assertTrue(self.session_account(*other)["approved"])
        self.assertTrue(self.session_account(*pair)["approved"], "the switch the owner tapped approved its own pair")
        self.assertFalse(self.session_account(*pair[:-1], "Other")["approved"], "another organisation")
        self.assertNotIn("approved", self.session_account(), "no pair asked about, none answered")
        self.assertEqual(self.session_account("--approve", rc=1), {"status": "not-approved"})

    def test_a_switch_keeps_which_account_it_moved_the_folder_to_and_a_session_reads_it(self):
        self.both_saved()
        self.assertEqual(self.session_account(), {"status": "none", "why": "no-record"})
        self.tap("Use alice@example.com · Acme", event="$card2")
        moves = json.loads((self.ws / "state" / "claude-signin-moves.json").read_text())
        entry = moves["folders"][acc.signins.signin_moves.folder_key(self.cdir)]
        self.assertEqual((entry["to"], entry["by"]), (acc.signins.current_key(self.cdir), "tap"))
        self.assertNotIn("@", json.dumps(moves["folders"]), "identifiers only: no address in a move record")
        got = self.session_account()
        self.assertEqual((got["status"], got["email"], got["label"], got["by"]),
                         ("expected", "alice@example.com", "alice@example.com · Acme", "tap"))
        self.sign_in(ACCT_B, OAUTH_B)  # signed in elsewhere since: the record no longer holds
        self.assertEqual(self.session_account(), {"status": "none", "why": "moved"})

    PAIR = ("bob@work.io", "alice@example.com", "Acme")
    USE = "Use alice@example.com · Acme"

    def approved(self, *pair):
        return acc.signins.signin_moves.approved(self.ws, *(pair or self.PAIR))

    def ask(self):
        """The question a "Use" posts: (its card, its event)."""
        self.post()
        rc, out = self.tap(self.USE, confirm=False, event=f"$card{len(self.fake.calls)}",
                           source_message_id=f"$ask{len(self.fake.calls)}")
        self.assertEqual((rc, out["status"]), (0, "asked"), out)
        return self.fake.cards()[-1], out["event_id"]

    def answer(self, words, event, tap="$yes", **kw):
        return self.tap(words, confirm=False, event=event, card_id=acc.CORE_CONFIRM_ID, source_message_id=tap, **kw)

    def test_the_owner_reads_what_a_switch_shares_before_the_tap_that_approves_it(self):
        self.both_saved()
        card, event = self.ask()
        self.assertEqual((self.identity()["emailAddress"], self.approved()), ("bob@work.io", False), "nothing yet")
        self.assertEqual(card["text"], (
            "Switch to alice@example.com · Acme? Your open sessions here, workers included, will continue on "
            "alice@example.com · Acme. That copies their history and the files they read to that account, and its "
            "organization's admins may be able to read it. This can't be undone. It also applies each time this "
            "computer switches from bob@work.io to alice@example.com · Acme, automatic switches included. Nothing has "
            "changed yet. Tap \"Switch\" within 5 minutes, or keep the account in use."))
        self.assertEqual([b["label"] for b in card["buttons"]], [acc.SWITCH_WORDS, acc.KEEP_WORDS])
        rc, out = self.answer(acc.SWITCH_WORDS, event)
        self.assertEqual((rc, out["status"], self.identity()["emailAddress"]), (0, "done", "alice@example.com"))
        pairs = acc.signins.signin_moves.pairs(self.ws)
        self.assertEqual([(p["start"], p["dest"], p["org"]) for p in pairs], [self.PAIR], "exactly the pair it named")
        self.assertEqual(self.answer(acc.SWITCH_WORDS, event, "$again")[1]["say"], acc.WORKER_NOT_OPEN, "good once")

    def test_an_approved_switch_is_not_asked_again_and_an_account_with_no_organisation_names_no_admins(self):
        self.both_saved()
        _, event = self.ask()
        self.answer(acc.SWITCH_WORDS, event)
        self.post()
        rc, out = self.tap("Use bob@work.io", confirm=False, event=f"$card{len(self.fake.calls)}", source_message_id="$b")
        self.assertEqual(out["status"], "asked", "the way back is another pair")
        self.assertNotIn("admins", self.fake.cards()[-1]["text"])
        self.answer(acc.SWITCH_WORDS, out["event_id"], "$b2")
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")
        self.post()
        rc, out = self.tap(self.USE, confirm=False, event=f"$card{len(self.fake.calls)}", source_message_id="$c")
        self.assertEqual((out["status"], self.identity()["emailAddress"]), ("done", "alice@example.com"))

    def test_a_switch_from_or_to_an_account_whose_organisation_is_not_known_is_confirmed_every_time(self):
        with mock.patch.dict(ACCT_B):
            del ACCT_B["organizationName"]
            self.both_saved()
            for n, use in enumerate((self.USE, "Use bob@work.io", self.USE, "Use bob@work.io")):
                self.post()
                rc, out = self.tap(use, confirm=False, event=f"$card{len(self.fake.calls)}", source_message_id=f"$u{n}")
                self.assertEqual(out["status"], "asked", (n, out))
                self.assertEqual(self.answer(acc.SWITCH_WORDS, out["event_id"], f"$y{n}")[1]["status"], "done")
                self.assertEqual(acc.signins.signin_moves.pairs(self.ws), [], "the yes was for this switch only")

    def test_a_kept_approval_is_not_used_once_an_organisation_is_no_longer_on_record(self):
        def left_unknown():
            self.put_identity_name("")

        def to_unknown():
            self.rename("bob@work.io", "")
        back = ("alice@example.com (Acme)", "bob@work.io", "")
        for name, there, use, pair, forget in (
                ("the account left", ACCT_B, self.USE, self.PAIR, left_unknown),
                ("the account moved to", ACCT_A, "Use bob@work.io", back, to_unknown)):
            with self.subTest(name):
                self.both_saved()
                self.sign_in(there, OAUTH_B if there is ACCT_B else OAUTH_A)
                self.assertTrue(acc.signins.signin_moves.approve_pair(self.ws, *pair))
                forget()
                self.assertTrue(self.approved(*pair), "the approval itself is still kept")
                self.post()
                rc, out = self.tap(use, confirm=False, event=f"$card{len(self.fake.calls)}", source_message_id=f"$g{name}")
                self.assertEqual((rc, out["status"]), (0, "asked"), out)
                self.assertEqual(self.identity()["emailAddress"], there["emailAddress"], "nothing switched yet")

    def own_menu(self):
        """A menu card of its own: two posted within one second would otherwise be one send, answered once."""
        return self.run_(["post", "--room", DM, "--reply-to", f"$menu{next(TASKS)}"])[1]["event_id"]

    def two_under_one_address(self, left_org, to_org):
        """The folder on one account of alice's address and another one saved: (its key, the other's, the menu's event)."""
        there, other = ({k: v for k, v in dict(ACCT_A, accountUuid=f"uuid-{n}", organizationUuid=f"org-{n}",
                                               organizationName=org).items() if v is not None}
                        for n, org in (("there", left_org), ("other", to_org)))
        self.sign_in(other, OAUTH_A)
        self.own_menu()
        self.sign_in(there, OAUTH_B)
        return acc.signins.account_digest(there), acc.signins.account_digest(other), self.own_menu()

    def asked_every_time(self, left_org, to_org, why):
        """Two accounts under alice's address that no pair tells apart: each "Use" asks, and its yes approves nothing."""
        sg, moves = acc.signins, acc.signins.signin_moves
        for again in range(2):
            was, key, event = self.two_under_one_address(left_org, to_org)
            self.assertEqual(sg.pairs_drawn(self.ws, self.cdir, key), [], "no pair tells them apart")
            names = {k: v["label"] for k, v in sg._index(self.ws).items()}
            rc, out = self.tap(f"Use {names[key]}", confirm=False, event=event, source_message_id=f"$k{again}")
            self.assertEqual((rc, out["status"]), (0, "asked"), out)
            self.assertEqual(sg.current_key(self.cdir), was, "nothing switched yet")
            text = self.fake.cards()[-1]["text"]
            self.assertIn(why, text)
            self.assertNotEqual(names[was], names[key])
            self.assertIn(f"in use now, {names[was]}, and the one you picked, {names[key]},", text)
            self.assertNotIn("automatic switches included", text, "no approval is kept, so none is promised")
            self.assertEqual("admins" in text, to_org == "Acme")
            self.assertEqual(self.answer(acc.SWITCH_WORDS, out["event_id"], f"$l{again}")[1]["status"], "done")
            self.assertEqual(sg.current_key(self.cdir), key)
            self.assertEqual(moves.pairs(self.ws), [], "the yes was for this switch only")
            self.assertNotIn("confirmed", moves.read(self.ws)[moves.folder_key(self.cdir)],
                             "a session's own question is not answered by it")

    OWN = "alice@example.com's Organization"

    def test_two_accounts_with_no_organisation_on_record_are_asked_every_time(self):
        self.asked_every_time(None, None, "neither has an organization on record")

    def test_two_accounts_with_a_blank_organisation_are_asked_every_time(self):
        self.asked_every_time("", "", "neither has an organization on record")

    def test_from_no_organisation_on_record_to_the_personal_account_is_asked_every_time(self):
        self.asked_every_time(None, self.OWN, "the one in use now has no organization on record")

    def test_from_the_personal_account_to_no_organisation_on_record_is_asked_every_time(self):
        self.asked_every_time(self.OWN, None, "the one you picked has no organization on record")

    def test_two_organisations_of_the_same_name_are_asked_every_time(self):
        self.asked_every_time("Acme", "Acme", "their organizations have the same name")

    def asked_as_before(self, left_org, to_org):
        _, key, event = self.two_under_one_address(left_org, to_org)
        rc, out = self.tap(f"Use {acc.signins._index(self.ws)[key]['label']}", confirm=False, event=event,
                           source_message_id="$m")
        self.assertEqual((rc, out["status"]), (0, "asked"), out)
        self.assertIn("will continue on", self.fake.cards()[-1]["text"])

    def test_to_a_team_from_no_organisation_on_record_keeps_its_question(self):
        self.asked_as_before(None, "Acme")

    def test_from_a_team_to_no_organisation_on_record_keeps_its_question(self):
        self.asked_as_before("Acme", None)

    def test_from_the_personal_account_to_a_team_keeps_its_question(self):
        self.asked_as_before(self.OWN, "Acme")

    def test_from_one_team_to_another_keeps_its_question(self):
        self.asked_as_before("Beta", "Acme")

    def test_keeping_the_account_switches_nothing_and_approves_nothing(self):
        self.both_saved()
        _, event = self.ask()
        rc, out = self.answer(acc.KEEP_WORDS, event)
        self.assertEqual((rc, out["say"]), (0, acc.CORE_KEPT))
        self.assertEqual((self.identity()["emailAddress"], self.approved()), ("bob@work.io", False))
        self.assertNotEqual(self.answer(acc.SWITCH_WORDS, event, "$late")[1]["status"], "done")

    def test_a_question_that_could_not_be_shown_still_switches_and_approves_nothing(self):
        self.both_saved()
        real = acc._post
        post = lambda ws, room, body, card, *a, **k: (  # noqa: E731
            {"status": "failed", "why": "not shown"} if card["id"] == acc.CORE_CONFIRM_ID else real(ws, room, body, card, *a, **k))
        with mock.patch.object(acc, "_post", post):
            rc, out = self.tap(self.USE, confirm=False, event="$card2")
        self.assertEqual((rc, out["status"], self.identity()["emailAddress"]), (0, "done", "alice@example.com"))
        self.assertEqual((self.approved(), acc.signins.signin_moves.pairs(self.ws)), (False, []))

    def worker_on(self, acct, oauth, wid="1" * 32):
        """A worker's own folder, signed in to `acct`."""
        folder = Path(f"{self.cdir}-workers") / wid
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ".claude.json").write_text(json.dumps({"oauthAccount": acct}))
        service = acc.signins.keychain_service(str(folder))
        items = [i for i in self.items() if i["s"] != service]
        self.keychain.write_text(json.dumps([*items, {"s": service, "a": "me", "p": json.dumps({"claudeAiOauth": oauth})}]))

    LEAVES = "Worker 11111111 is on bob@work.io too. If I leave it, I can't go back while that worker is on it."
    STAYS = "Worker 11111111 is still on bob@work.io, so I can't go back to it until that worker leaves it."

    def test_leaving_an_account_a_worker_is_on_is_said_first_also_for_an_approved_switch(self):
        self.both_saved()
        self.worker_on(ACCT_B, OAUTH_B)
        card, event = self.ask()
        self.assertTrue(card["text"].startswith(f"Switch to alice@example.com · Acme? {self.LEAVES} Your open sessions "),
                        card["text"])
        self.assertEqual(self.answer(acc.KEEP_WORDS, event)[1]["say"], acc.CORE_KEPT)
        self.assertEqual((self.identity()["emailAddress"], self.approved()), ("bob@work.io", False))
        acc.signins.signin_moves.approve_pair(self.ws, *self.PAIR, now=time.time())
        card, event = self.ask()
        self.assertEqual(card["text"], (
            f"Switch to alice@example.com · Acme? {self.LEAVES} Nothing has changed yet. Tap \"Switch\" within 5 "
            "minutes, or keep the account in use."), "only the way back is new")
        pairs = acc.signins.signin_moves.pairs(self.ws)
        rc, out = self.answer(acc.SWITCH_WORDS, event, "$yes2")
        self.assertEqual((rc, out["status"], self.identity()["emailAddress"]), (0, "done", "alice@example.com"), out)
        self.assertNotIn("Worker", out["say"], "said before; not twice")
        self.assertEqual(acc.signins.signin_moves.pairs(self.ws), pairs, "and it approved nothing more")
        ok, words = acc.signins.switch(self.ws, self.cdir, acc.signins.account_digest(ACCT_B))
        self.assertIs(ok, False, "what the line says is so")
        self.assertIn("in use by worker 11111111", words)

    def test_a_worker_on_another_account_or_on_the_one_picked_adds_no_line(self):
        self.both_saved()
        for acct, oauth in ((dict(ACCT_B, accountUuid="uuid-c", emailAddress="carol@example.net"),
                             dict(OAUTH_B, accessToken=SECRET_C, refreshToken=SECRET_C + "-r")), (ACCT_A, OAUTH_A)):
            self.worker_on(acct, oauth)
            self.assertNotIn("Worker", self.ask()[0]["text"])

    def test_the_line_is_in_the_outcome_when_the_question_could_not_be_shown(self):
        self.both_saved()
        self.worker_on(ACCT_B, OAUTH_B)
        with mock.patch.object(acc, "ask_confirm", return_value={"why": "not shown"}):
            rc, out = self.tap(self.USE, confirm=False, event="$card2")
        self.assertEqual((rc, out["status"], self.identity()["emailAddress"]), (0, "done", "alice@example.com"))
        self.assertIn(self.STAYS, out["say"])

    def test_an_account_left_meanwhile_is_not_switched_away_from_on_the_old_answer(self):
        self.both_saved()
        self.worker_on(ACCT_B, OAUTH_B)
        acc.signins.signin_moves.approve_pair(self.ws, *self.PAIR, now=time.time())
        _, event = self.ask()
        self.sign_in(dict(ACCT_B, accountUuid="uuid-c", emailAddress="carol@example.net"),
                     dict(OAUTH_B, accessToken=SECRET_C, refreshToken=SECRET_C + "-r"))
        rc, out = self.answer(acc.SWITCH_WORDS, event)
        self.assertEqual((rc, out["status"], self.identity()["emailAddress"]), (0, "asked", "carol@example.net"), out)
        self.assertNotIn("Worker", self.fake.cards()[-1]["text"], "asked again with what is so now")

    def rename(self, email, org):
        """The saved sign-in of `email` now names the organisation `org` ("" for none)."""
        sg = acc.signins
        accounts = sg._index(self.ws)
        key = next(k for k, v in accounts.items() if v["account"]["emailAddress"] == email)
        account = dict(accounts[key]["account"], organizationName=org)
        sg._write_index(self.ws, {**accounts, key: dict(accounts[key], account=account, label=sg.label_of(account))})

    def test_only_what_the_words_said_is_approved_and_a_name_learned_since_is_asked_again(self):
        carol = dict(ACCT_B, accountUuid="uuid-c", emailAddress="carol@example.net",
                     organizationName="carol@example.net's Organization")
        carols = dict(OAUTH_B, accessToken=SECRET_C, refreshToken=SECRET_C + "-r")
        new_org = functools.partial(self.rename, "alice@example.com", "Acme")
        old_org = functools.partial(self.sign_in, dict(ACCT_B, organizationName="Beta"), OAUTH_B)
        other_start = functools.partial(self.sign_in, carol, carols)
        for name, before, change, says, pairs in (
                ("the new account's organisation", lambda: self.rename("alice@example.com", ""), new_org,
                 "its organization's admins may be able to read it", [self.PAIR]),
                ("the organisation of the account left", None, old_org, "switches from",
                 [("bob@work.io (Beta)", "alice@example.com", "Acme")]),
                ("the account left", None, other_start, "from carol@example.net",
                 [("carol@example.net", "alice@example.com", "Acme")])):
            with self.subTest(name):
                self.setUp()
                self.both_saved()
                if before:
                    before()
                use = "Use " + acc.saved_names(self.ws)[next(k for k, v in acc.signins._index(self.ws).items()
                                                             if v["account"]["emailAddress"] == "alice@example.com")]
                self.post()
                out = self.tap(use, confirm=False, event=f"$card{len(self.fake.calls)}", source_message_id="$u")[1]
                first = self.fake.cards()[-1]["text"]
                if before:
                    self.assertNotIn("admins", first)
                change()
                was = self.identity()
                rc, out = self.answer(acc.SWITCH_WORDS, out["event_id"])
                self.assertEqual((rc, out["status"]), (0, "asked"), out)
                self.assertEqual((self.identity(), acc.signins.signin_moves.pairs(self.ws)), (was, []),
                                 "nothing switched, nothing approved")
                again = self.fake.cards()[-1]
                self.assertEqual(again["id"], acc.CORE_CONFIRM_ID)
                self.assertTrue(again["text"].startswith("What I know about these accounts changed since I asked, so I "
                                                         "didn't switch to alice@example.com"), again["text"])
                self.assertIn(says, again["text"])
                rc, out = self.answer(acc.SWITCH_WORDS, out["event_id"], "$yes2")
                self.assertEqual((out["status"], self.identity()["emailAddress"]), ("done", "alice@example.com"))
                self.assertEqual([(p["start"], p["dest"], p["org"]) for p in acc.signins.signin_moves.pairs(self.ws)], pairs)

    def test_words_that_changed_and_cannot_be_asked_again_switch_nothing(self):
        self.both_saved()
        _, event = self.ask()
        self.sign_in(dict(ACCT_B, organizationName="Beta"), OAUTH_B)
        with mock.patch.object(acc, "ask_confirm", return_value={"why": "no connection"}):
            rc, out = self.answer(acc.SWITCH_WORDS, event)
        self.assertEqual((rc, out["status"]), (2, "refused"))
        self.assertIn("Ask me for the account card again.", out["say"])
        self.assertEqual((self.identity()["emailAddress"], acc.signins.signin_moves.pairs(self.ws)), ("bob@work.io", []))

    def test_a_name_that_changes_while_the_switch_is_made_approves_nothing(self):
        self.both_saved()
        moves, sg = acc.signins.signin_moves, acc.signins
        alice = next(k for k, v in sg._index(self.ws).items() if v["account"]["emailAddress"] == "alice@example.com")
        read, real = sg.pairs_drawn(self.ws, self.cdir, alice), sg._write

        def renamed_meanwhile(*a, **kw):
            real(*a, **kw)
            self.put_identity_name("Beta")
        with mock.patch.object(sg, "_write", renamed_meanwhile):
            self.assertTrue(sg.switch(self.ws, self.cdir, alice, approve=read)[0])
        self.assertEqual(moves.pairs(self.ws), [])

    def put_identity_name(self, org):
        cfg = self.cdir / ".claude.json"
        data = json.loads(cfg.read_text())
        data["oauthAccount"]["organizationName"] = org
        cfg.write_text(json.dumps(data))

    def test_only_the_confirmed_switch_approves_never_an_automatic_one_or_a_caller_that_showed_no_words(self):
        self.both_saved()
        moves, sg = acc.signins.signin_moves, acc.signins
        alice = next(k for k, v in sg._index(self.ws).items() if v["account"]["emailAddress"] == "alice@example.com")
        for kw in ({"by": moves.AUTO, "approve": [self.PAIR]}, {"by": moves.AUTO}, {}):
            self.sign_in(ACCT_B, OAUTH_B)
            self.assertTrue(sg.switch(self.ws, self.cdir, alice, **kw)[0], kw)
            self.assertEqual(moves.pairs(self.ws), [], kw)
        # An automatic switch uses a pair the owner approved before.
        self.assertTrue(moves.approve_pair(self.ws, *self.PAIR))
        got = self.session_account("--start", self.PAIR[0], "--dest", self.PAIR[1], "--org", self.PAIR[2])
        self.assertEqual((got["status"], got["approved"]), ("expected", True))
        for start, dest, org in (("bob@work.io", "alice@example.com", ""), ("bob@work.io", "alice@example.com", "Other"),
                                 ("someone@example.net", "alice@example.com", "Acme"),
                                 ("bob@work.io", "carol@example.net", "Acme")):
            self.assertFalse(self.approved(start, dest, org), (start, dest, org))

    def test_a_tapped_switchs_approval_covers_a_worker_on_the_cores_folder_and_no_other_folder(self):
        import core_limit_hold as clh
        self.both_saved()
        self.tap("Use alice@example.com · Acme", event="$card2")
        clh.record_launch_account(self.ws, "k", seat="sutando-worker-a", config_dir=str(self.cdir))
        clh.record_launch_account(self.ws, "k", seat="sutando-worker-b", config_dir=str(self.ws / "own-folder"))
        pair = ["--start", "bob@work.io", "--dest", "alice@example.com", "--org", "Acme"]
        core = self.session_account(*pair)
        self.assertEqual((core["status"], core["approved"]), ("expected", True))
        self.assertEqual(self.session_account("--seat", "sutando-worker-a", *pair), core, "one approval, one switch")
        self.assertEqual(self.session_account("--seat", "sutando-worker-b", *pair)["status"], "none",
                         "a worker with a folder of its own was not moved, so its screen goes to the owner")

    def test_a_record_that_cannot_be_written_never_fails_the_switch(self):
        self.both_saved()
        (self.ws / "state" / "claude-signin-moves.json").mkdir(parents=True)  # unwritable as a file
        rc, out = self.tap("Use alice@example.com · Acme", event="$card2")
        self.assertEqual((rc, out["status"], self.identity()), (0, "done", ACCT_A))
        self.assertEqual(self.session_account(), {"status": "none", "why": "no-record"})

    def test_a_switch_can_always_be_undone(self):
        self.both_saved()
        self.tap("Use alice@example.com · Acme", event="$card2", source_message_id="$t1")
        self.post()
        rc, out = self.tap("Use bob@work.io", event=f"$card{len(self.fake.calls)}", source_message_id="$t2")
        self.assertEqual((rc, out["status"]), (0, "done"))
        self.assertEqual((self.live_oauth(), self.identity()), (OAUTH_B, ACCT_B))

    def test_a_tap_on_the_card_as_it_read_after_a_switch_acts_even_once_a_repost_replaced_it(self):
        # Switched to A; "switch account" then posted the card twice, the second replacing the first.
        self.auth_follows_folder = True
        self.both_saved()
        self.tap("Use alice@example.com · Acme", event="$card2", source_message_id="$t1")
        self.post()
        self.post()
        tapped, newer = f"$card{len(self.fake.calls) - 1}", f"$card{len(self.fake.calls)}"
        self.assertIsNone(acc.issued_cards.live(self.ws, tapped), "the repost retired the card the owner sees")
        self.assertIn("I'm using alice@example.com · Acme.", self.fake.cards()[-2]["text"])
        rc, out = self.tap("Use bob@work.io", event=tapped, source_message_id="$t2")
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertEqual((self.live_oauth(), self.identity()), (OAUTH_B, ACCT_B))
        card = self.fake.cards()[-1]
        self.assertEqual((card["text"], card["groups"][0]["rows"][0]["subtitle"]),
                         ("Switched to bob@work.io. Sessions follow on their next request.", "bob@work.io"))
        # A second "Use B", on either earlier card: B is in use, so it is told so and nothing changes.
        for event, tap in ((tapped, "$t3"), (newer, "$t4")):
            calls, item = len(self.fake.calls), self.item(self.service)
            rc, out = self.tap("Use bob@work.io", event=event, source_message_id=tap)
            self.assertEqual((rc, out), (0, {"status": "say", "say": "You're already on bob@work.io."}), event)
            self.assertEqual((len(self.fake.calls), self.item(self.service)), (calls, item), "nothing changed")

    def test_a_tap_on_a_finished_card_gets_a_plain_line_and_the_current_card(self):
        self.auth_follows_folder = True
        self.both_saved()
        acc.issued_cards.settle(self.ws, "$card2")
        rc, out = self.tap("Use alice@example.com · Acme", event="$card2", source_message_id="$t1")
        self.assertEqual((rc, out["status"], out["say"]), (0, "say", acc.STALE_LEAD), out)
        self.assertNotIn("couldn't match", out["say"])
        self.assertEqual((self.live_oauth(), self.identity()), (OAUTH_B, ACCT_B), "nothing switched")
        card = self.fake.cards()[-1]
        self.assertEqual((card["id"], self.fake.calls[-1][1]["reply_to"]), (acc.CARD_ID, "$card2"))
        self.assertEqual((card["text"], card["groups"][0]["rows"][0]["subtitle"]), (acc.STALE_LEAD, "bob@work.io"))
        # The fresh card's own "Use" acts.
        rc, out = self.tap("Use alice@example.com · Acme", event=f"$card{len(self.fake.calls)}", source_message_id="$t2")
        self.assertEqual((rc, out["status"]), (0, "done"))

    def test_only_the_owner_in_the_dm_can_use_a_replaced_card(self):
        self.both_saved()
        self.post()  # replaces $card2, offering the same
        for kw in ({"user_id": "@member:s.space"}, {"access_tier": "team"}, {"room": ROOM}, {"kind": "room"}):
            rc, out = self.tap("Use alice@example.com · Acme", event="$card2", source_message_id="$t", **kw)
            self.assertEqual((rc, out["status"]), (1, "forged_or_stale_click"), kw)
            self.assertNotEqual(out["say"], acc.STALE_LEAD, kw)
        rc, out = self.tap("Use mallory@evil.io", event="$card2", source_message_id="$t")
        self.assertEqual((rc, out["status"], out["say"]), (1, "forged_or_stale_click", ac.UNMATCHED_CLICK))
        self.assertEqual((self.live_oauth(), self.identity()), (OAUTH_B, ACCT_B))

    def test_the_previous_sign_in_is_saved_before_it_is_replaced(self):
        self.both_saved()
        self.sign_in(ACCT_B, dict(OAUTH_B, accessToken=SECRET_B + "-refreshed"))  # refreshed since the card
        self.tap("Use alice@example.com · Acme", event="$card2")
        kb = acc.signins.account_digest(ACCT_B)
        self.assertEqual(json.loads(self.item(acc.signins.SAVED_SERVICE, kb))["accessToken"], SECRET_B + "-refreshed")

    def test_a_plain_text_sign_in_file_refuses_the_switch_and_is_never_touched(self):
        self.both_saved()
        creds = self.cdir / ".credentials.json"
        creds.write_text("{}")
        before = (self.item(self.service), (self.cdir / ".claude.json").read_text())
        rc, out = self.tap("Use alice@example.com · Acme", event="$card2")
        self.assertEqual((rc, out["say"]), (1, acc.signins.CREDENTIALS_BLOCK))
        self.assertEqual((self.item(self.service), (self.cdir / ".claude.json").read_text()), before)
        self.assertEqual(creds.read_text(), "{}")
        self.post()
        self.assertIn(acc.signins.CREDENTIALS_BLOCK, self.fake.cards()[-1]["text"])

    def test_forget_removes_the_item_and_entry_and_never_the_account_in_use(self):
        self.both_saved()
        ka, kb = acc.signins.account_digest(ACCT_A), acc.signins.account_digest(ACCT_B)
        rc, out = self.tap("Forget alice@example.com · Acme", event="$card2")
        self.assertEqual((rc, out["say"]), (0, "Forgot alice@example.com · Acme. It is no longer saved on this computer."))
        self.assertIsNone(self.item(acc.signins.SAVED_SERVICE, ka))
        self.assertEqual([s["key"] for s in acc.signins.saved(self.ws, self.cdir)], [kb])
        ok, words = acc.signins.forget(self.ws, self.cdir, kb)
        self.assertEqual((ok, words), (False, "bob@work.io is the account in use, so I kept it."))
        self.assertIsNotNone(self.item(acc.signins.SAVED_SERVICE, kb))

    def test_a_full_size_sign_in_switches(self):
        # V49: a Claude Code sign-in with its MCP sign-ins is about 3 KB. As hex it took twice that,
        # past one `security -i` line, so every switch to a saved account was refused as too large.
        self.both_saved()
        mcp = {f"server-{n}|{n:04x}": {"serverName": f"server {n}", "accessToken": "t" * 380,
                                        "refreshToken": "r" * 120} for n in range(5)}
        self.sign_in(ACCT_B, OAUTH_B, other={"mcpOAuth": mcp})
        record = json.loads(self.item(self.service))
        self.assertGreater(len(json.dumps(record, separators=(",", ":"))) * 2, acc.signins.LINE_MAX)
        rc, out = self.tap("Use alice@example.com · Acme", event="$card2")
        self.assertEqual(rc, 0, out)
        live = json.loads(self.item(self.service))
        self.assertEqual((live["claudeAiOauth"], live["mcpOAuth"]), (OAUTH_A, mcp), "the MCP sign-ins are kept")
        self.assertEqual(self.identity(), ACCT_A)
        # The secret went on `security -i`'s stdin, never on an argv.
        self.assertFalse(any(json.loads(line)[0] == "add-generic-password"
                             for line in self.security_log.read_text().splitlines()))

    def test_a_sign_in_too_large_to_write_safely_changes_nothing(self):
        self.both_saved()
        big = {"mcpOAuth": {"s": "x" * 4500}}   # the merged record would not fit one `security -i` line
        self.sign_in(ACCT_B, OAUTH_B, other=big)
        before = self.item(self.service)
        calls = len(self.security_log.read_text().splitlines())
        rc, out = self.tap("Use alice@example.com · Acme", event="$card2")
        self.assertRegex(out["say"], r"^Couldn't switch to alice@example\.com · Acme: the sign-in is too large to "
                                     r"write safely \(it is 4\.\d KB; about 3\.\d KB fits\)\. Nothing changed\.$")
        self.assertEqual(rc, 1)
        self.assertNotIn('["-i"]', self.security_log.read_text().splitlines()[calls:])
        self.assertEqual((self.item(self.service), self.identity()), (before, ACCT_B))

    def test_a_write_that_does_not_read_back_is_reported_and_changes_nothing(self):
        self.both_saved()
        before = self.item(self.service)
        Path(str(self.keychain) + ".frozen").write_text(self.service + "\n")
        rc, out = self.tap("Use alice@example.com · Acme", event="$card2")
        self.assertEqual(rc, 1)
        self.assertEqual(out["say"], "Couldn't switch to alice@example.com · Acme: the sign-in could not be written "
                                     "(it did not read back). Nothing changed.")
        self.assertEqual((self.item(self.service), self.identity()), (before, ACCT_B))

    def test_a_key_forgotten_since_the_card_changes_nothing(self):
        self.both_saved()
        before = self.item(self.service)
        # An offered key forgotten since: gone, nothing written.
        acc.signins.forget(self.ws, self.cdir, acc.signins.account_digest(ACCT_A))
        rc, out = self.tap("Use alice@example.com · Acme", event="$card2")
        self.assertEqual((rc, out["say"]), (2, acc.GONE))
        self.assertEqual(self.item(self.service), before)

    def test_labels_never_show_an_id(self):
        self.assertEqual(acc.signins.label_of(ACCT_B), "bob@work.io")
        self.assertEqual(acc.signins.label_of({"accountUuid": "u", "organizationUuid": "o"}), "Claude account")

    def test_a_personal_organisation_is_not_named_twice(self):
        personal = dict(ACCT_B, organizationName="bob@work.io's Organization")
        self.assertEqual(acc.signins.label_of(personal), "bob@work.io")
        # An entry saved before reads the same: the label comes from the identity kept.
        self.both_saved()
        index = self.ws / "state" / "claude-signins.json"
        data = json.loads(index.read_text())
        for entry in data["accounts"].values():
            if entry["account"]["emailAddress"] == "bob@work.io":
                entry.update(account=personal, label="bob@work.io · bob@work.io's Organization")
        index.write_text(json.dumps(data))
        self.assertEqual(sorted(s["label"] for s in acc.signins.saved(self.ws, self.cdir)),
                         ["alice@example.com · Acme", "bob@work.io"])

    def test_the_in_use_line_and_row_name_the_organisation(self):
        self.post()
        card = self.fake.cards()[-1]
        self.assertIn("I'm using alice@example.com · Acme.", card["text"])
        self.assertEqual(card["groups"][0]["rows"][0]["subtitle"], "alice@example.com · Acme")

    def test_the_organisation_is_named_only_when_the_clis_org_id_matches_the_config(self):
        new_org = "55555555-eeee-4eee-8eee-555555555555"
        for org_id, config_org, want in ((ACCT_A["organizationUuid"], ACCT_A["organizationUuid"], "alice@example.com · Acme"),
                                         (new_org, ACCT_A["organizationUuid"], "alice@example.com"),
                                         (new_org, None, "alice@example.com")):
            with self.subTest(org_id=org_id, config_org=config_org):
                acct = {k: v for k, v in ACCT_A.items() if k != "organizationUuid" or config_org}
                (self.cdir / ".claude.json").write_text(json.dumps({"oauthAccount": acct}))
                self.claude_json = {"loggedIn": True, "email": "alice@example.com", "orgId": org_id}
                cur = acc.current("claude", run=self.claude_run)
                self.assertEqual(cur["shown"], want)
                self.assertNotIn("55555555", cur["shown"])

    def test_an_unknown_organisation_shows_the_email_alone_and_never_its_id(self):
        self.sign_in(ACCT_B, OAUTH_B)
        self.post()
        card = self.fake.cards()[-1]
        self.assertIn("I'm using bob@work.io.", card["text"])
        self.assertEqual(card["groups"][0]["rows"][0]["subtitle"], "bob@work.io")
        self.assertNotIn("44444444", json.dumps(card))
        self.assertNotIn("org ", json.dumps(card))

    def test_one_email_in_two_organisations_shows_two_distinct_accounts(self):
        self.post()
        self.sign_in(dict(ACCT_A, organizationUuid="55555555-eeee-4eee-8eee-555555555555", organizationName="Globex"),
                     OAUTH_B)
        self.post()
        card = self.fake.cards()[-1]
        self.assertIn("I'm using alice@example.com · Globex.", card["text"])
        menu = account_menu(card)
        self.assertEqual([i["label"] for i in menu[:2]],
                         ["alice@example.com · Globex (current)", "alice@example.com · Acme"])
        self.assertEqual(menu[1]["reply"], "Use alice@example.com · Acme")
        forget = card["groups"][0]["rows"][2]["actions"][0]["items"]
        self.assertEqual([i["label"] for i in forget], ["Forget alice@example.com · Acme"])

    def test_a_long_organisation_name_is_cut_and_the_email_kept_whole(self):
        long_a, long_b = "alice@example.com · Acme " + "x" * 80, "alice@example.com · Globex " + "x" * 80
        cut_a, cut_b = (acc._fit(n, "", acc.CURRENT_TAG) for n in (long_a, long_b))
        self.assertTrue(len(cut_a) <= ac.LIMITS["label"] and len(cut_b) <= ac.LIMITS["label"])
        self.assertTrue(cut_a.startswith("alice@example.com · Acme") and cut_a.endswith("…" + acc.CURRENT_TAG))
        self.assertNotEqual(cut_a, cut_b)
        self.assertEqual(acc._fit("Forget " + "y" * 90 + "@example.com", ""), ("Forget " + "y" * 90)[:80])


class SelfRunClaudeEdges(SelfRunBase):
    """Each refusal of the Keychain path says what it could not do and leaves the core's sign-in as it was."""

    def setUp(self):
        super().setUp()
        self.sg = acc.signins

    def rc(self, code, out=""):
        import subprocess as sp
        return sp.CompletedProcess([], code, stdout=out, stderr="")

    def test_security_failures_are_keychain_errors_naming_no_secret(self):
        import subprocess as sp
        with mock.patch.object(self.sg.subprocess, "run", side_effect=OSError("no security")):
            with self.assertRaises(self.sg.KeychainError):
                self.sg._read("s")
        with mock.patch.object(self.sg.subprocess, "run", side_effect=sp.TimeoutExpired("security", 1)):
            with self.assertRaises(self.sg.KeychainError):
                self.sg._read("s")
        with mock.patch.object(self.sg, "_security", return_value=self.rc(51)):
            with self.assertRaisesRegex(self.sg.KeychainError, "exited 51"):
                self.sg._read("s")
            with self.assertRaisesRegex(self.sg.KeychainError, "exited 51"):
                self.sg._delete("s", "a")
        with self.assertRaises(self.sg.Unwritable):
            self.sg._write('bad"name', "a", "x")
        self.assertIsNone(self.sg._identity(None))
        self.assertIsNone(self.sg._parsed("{not json"))
        with mock.patch.object(self.sg, "_read", side_effect=self.sg.KeychainError("x")):
            self.assertEqual(self.sg.save_current(self.ws, self.cdir)["note"], "")
        self.assertEqual(self.sg.save_current(self.ws, None), {"current": "", "note": "", "replace": "", "seen": ""})

    def test_switch_refusals_change_nothing(self):
        self.both_saved()
        ka = self.sg.account_digest(ACCT_A)
        before = (self.item(self.service), self.identity())
        self.assertEqual(self.sg.switch(self.ws, self.cdir, "0" * 16),
                         (False, "That account is no longer saved here. Nothing changed."))
        real = self.sg._read

        def unreadable_saved(service, account=""):
            if service == self.sg.SAVED_SERVICE:
                raise self.sg.KeychainError("x")
            return real(service, account)
        with mock.patch.object(self.sg, "_read", unreadable_saved):
            ok, words = self.sg.switch(self.ws, self.cdir, ka)
        self.assertIn("its saved sign-in could not be read. Nothing changed.", words)

        def unreadable_live(service, account=""):
            if service == self.service:
                raise self.sg.KeychainError("security exited 51")
            return real(service, account)
        with mock.patch.object(self.sg, "_read", unreadable_live):
            ok, words = self.sg.switch(self.ws, self.cdir, ka)
        self.assertIn("the current sign-in could not be kept (security exited 51). Nothing changed.", words)
        with mock.patch.object(self.sg, "_locked", side_effect=PermissionError("lock")):
            self.assertEqual(self.sg.switch(self.ws, self.cdir, ka),
                             (False, "Couldn't switch: PermissionError. Nothing changed."))
        self.put_raw("[]")                                 # a record that is not an object
        ok, words = self.sg.switch(self.ws, self.cdir, ka)
        self.assertEqual((ok, words), (False, "Couldn't switch to alice@example.com · Acme: the folder's current "
                                              "sign-in record is not one I can read, so I left it in place. "
                                              "Nothing changed."))
        self.sign_in(ACCT_B, OAUTH_B)
        self.assertEqual((self.item(self.service), self.identity()), before)

    def test_unwritable_settings_put_the_previous_sign_in_back(self):
        self.both_saved()
        ka = self.sg.account_digest(ACCT_A)
        before = self.item(self.service)
        with mock.patch.object(self.sg, "_put_identity", side_effect=PermissionError("ro")):
            ok, words = self.sg.switch(self.ws, self.cdir, ka)
        self.assertEqual((ok, words), (False, "Couldn't switch to alice@example.com · Acme: the folder's settings "
                                              "could not be updated (PermissionError). Nothing changed."))
        (self.cdir / ".claude.json").write_text("[]")
        with self.assertRaises(ValueError):
            self.sg._put_identity(self.cdir, ACCT_A)
        self.assertEqual(self.item(self.service), before)
        wrote = json.dumps({"claudeAiOauth": OAUTH_A})
        self.put_raw(wrote)
        with mock.patch.object(self.sg, "_write", side_effect=self.sg.KeychainError("x")):
            self.assertIn("could not be put back", self.sg._undo(self.service, "me", before, "W.", wrote))

    def test_a_folder_with_no_claude_code_item_is_refused_and_none_is_created(self):
        self.both_saved()
        ka = self.sg.account_digest(ACCT_A)
        self.keychain.write_text(json.dumps([i for i in self.items() if i["s"] != self.service]))
        cfg = (self.cdir / ".claude.json").read_text()
        ok, words = self.sg.switch(self.ws, self.cdir, ka)
        self.assertEqual((ok, words), (False, "Couldn't switch to alice@example.com · Acme: this core's folder has no "
                                              "Claude Code sign-in in the Keychain for me to replace, so its sessions "
                                              "may not read one there. Nothing changed. Sign out in the app, then pick "
                                              "the account."))
        self.assertIsNone(self.item(self.service))
        self.assertEqual((self.cdir / ".claude.json").read_text(), cfg)

    def test_a_switch_is_made_even_when_its_saved_time_cannot_be_kept(self):
        self.both_saved()
        ka = self.sg.account_digest(ACCT_A)
        real = self.sg._write_index

        def last_write_fails(ws, accounts):
            if self.item(self.service) and self.live_oauth() == OAUTH_A:
                raise OSError("disk")
            return real(ws, accounts)
        with mock.patch.object(self.sg, "_write_index", last_write_fails):
            ok, words = self.sg.switch(self.ws, self.cdir, ka)
        self.assertTrue(ok, words)
        self.assertEqual((self.live_oauth(), self.identity()), (OAUTH_A, ACCT_A))

    def test_the_size_limit_is_checked_before_security_is_asked(self):
        with self.assertRaisesRegex(self.sg.Unwritable, "too large to write safely"):
            self.sg._write(self.service, "me", "x" * 3950)
        with self.assertRaisesRegex(self.sg.Unwritable, "too large to write safely"):
            self.sg._write(self.service, "me", "é" * 1000)   # not printable ASCII: hex, twice the room
        log = self.security_log.read_text() if self.security_log.exists() else ""
        self.assertNotIn('"-i"', log)
        self.sg._write(self.service, "me", "x" * 3900)   # printable ASCII just under the line: written whole
        self.assertEqual(self.item(self.service, "me"), "x" * 3900)
        with self.assertRaises(self.sg.Unwritable) as raised:
            self.sg._write(self.service, "me", "x" * 4600)
        # Sizes only: the refusal says how big and how much fits, never any of the secret.
        self.assertEqual(str(raised.exception), "too large to write safely (it is 4.6 KB; about 3.9 KB fits)")
        # Escape-heavy: each quote and backslash takes two bytes on the line, so what fits is only an
        # estimate, never more than the record, and still names no part of it.
        with self.assertRaises(self.sg.Unwritable) as heavy:
            self.sg._write(self.service, "me", '"\\' * 1500)
        self.assertRegex(str(heavy.exception), r"^too large to write safely \(it is 3\.0 KB; about \d\.\d KB fits\)$")
        self.assertNotIn('"', str(heavy.exception).split("(")[1])
        self.assertNotIn("xxx", str(raised.exception))
        quoted = 'q"\\ \\" $HOME `x` ;|&\''
        self.sg._write(self.service, "me", quoted)        # quotes and backslashes survive the quoting
        self.assertEqual(self.item(self.service, "me"), quoted)
        self.sg._write(self.service, "me", "é" * 900)    # under the line as hex: written whole
        self.assertEqual(self.item(self.service, "me"), "é" * 900)

    def test_forget_refusals(self):
        self.both_saved()
        ka = self.sg.account_digest(ACCT_A)
        self.assertEqual(self.sg.forget(self.ws, self.cdir, "0" * 16), (False, "That account is no longer saved here."))
        with mock.patch.object(self.sg, "_delete", side_effect=self.sg.KeychainError("x")):
            self.assertEqual(self.sg.forget(self.ws, self.cdir, ka),
                             (False, "Couldn't forget that account (KeychainError). It is still saved."))
        self.assertIsNotNone(self.item(self.sg.SAVED_SERVICE, ka))

    def test_a_tap_on_the_account_in_use_or_twice_or_unrecordable_changes_nothing(self):
        self.both_saved()
        kb, ka = self.sg.account_digest(ACCT_B), self.sg.account_digest(ACCT_A)
        headers = {"channel_id": DM, "reply_to_event": "$card2", "source_message_id": "$t1"}

        def pick(verb, **kw):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = acc.local_pick(self.ws, {**headers, **kw}, verb, self.cdir, 100.0, core=CORE,
                                    execute=self.fake.execute)
            return rc, json.loads(out.getvalue())
        self.assertEqual(pick(kb), (0, {"status": "say", "say": "You're already on bob@work.io."}))
        acc.take_tap(self.ws, "$t1", 1.0)
        self.assertEqual(pick(ka)[1]["say"], acc.ACTED)
        with mock.patch.object(acc, "take_tap", side_effect=OSError("disk")):
            rc, out = pick(ka, source_message_id="$t2")
        self.assertEqual((rc, out["say"]), (1, "I couldn't act on that tap. Nothing changed."))
        self.assertEqual(self.identity(), ACCT_B)

    def test_more_saved_accounts_than_the_menu_holds_are_counted(self):
        cur = {"runtime": "claude", "signed_in": True, "shown": "bob@work.io", "key": "f" * 16, "local": True}
        others = [{"key": f"{i:016x}", "label": f"u{i}@example.com", "current": False} for i in range(8)]
        body, card = acc.menu_card(cur, others)
        self.assertIn("3 more saved accounts are not listed here.", card["text"], "two add items take two places")


class SelfRunClaudeProof(SelfRunBase):
    """Whose token is in the folder is told by its fingerprint: an unknown token never overwrites a saved
    copy, the owner may replace one by an explicit tap, and switching away is never stranded."""

    def setUp(self):
        super().setUp()
        self.sg = acc.signins
        self.both_saved()
        self.ka, self.kb = self.sg.account_digest(ACCT_A), self.sg.account_digest(ACCT_B)

    def saved_token(self, key):
        return json.loads(self.item(self.sg.SAVED_SERVICE, key))["accessToken"]

    def put_token(self, oauth):
        """Claude Code writing the folder's item alone, its `.claude.json` left as it is."""
        self.put_raw(json.dumps({"claudeAiOauth": oauth, **MCP}))

    def put_identity(self, acct):
        """Claude Code rewriting `.claude.json` from its own copy, the item left as it is."""
        cfg = json.loads((self.cdir / ".claude.json").read_text())
        (self.cdir / ".claude.json").write_text(json.dumps(dict(cfg, oauthAccount=acct)))

    def card(self):
        self.post()
        return self.fake.cards()[-1]

    def use(self, label, tap):
        return self.tap(label, event=f"$card{len(self.fake.calls)}", source_message_id=tap)

    def test_a_late_write_back_of_the_previous_account_never_overwrites_the_new_ones_saved_copy(self):
        self.tap("Use alice@example.com · Acme", event="$card2")           # B -> A; B's session still running
        late = dict(OAUTH_B, accessToken=SECRET_B + "-late", refreshToken=SECRET_B + "-late-r")
        self.put_token(late)
        for days in (0, 1):                                                # however long it stays
            with mock.patch.object(self.sg.time, "time", return_value=time.time() + 601 + days * 86400):
                card = self.card()
            self.assertIn("This sign-in isn't saved yet", card["text"])
            self.assertEqual(self.saved_token(self.ka), SECRET_A)
        self.assertIn(acc.REPLACE_WORDS, [b["label"] for b in card["buttons"]])
        rc, out = self.use("Use bob@work.io", "$t2")                       # switching away is never refused
        self.assertEqual((rc, out["status"]), (0, "done"))
        self.assertIn("The sign-in you left wasn't saved, so going back to alice@example.com · Acme may need a new "
                      "sign-in.", out["say"])
        self.assertEqual((self.saved_token(self.ka), self.saved_token(self.kb)), (SECRET_A, SECRET_B))
        self.assertEqual(self.live_oauth(), OAUTH_B)

    def test_settings_naming_another_account_than_the_token_can_always_switch(self):
        self.tap("Use alice@example.com · Acme", event="$card2")           # token A, identity A
        self.put_identity(ACCT_B)                                          # identity back to B, token still A
        card = self.card()
        self.assertEqual(account_menu(card)[0]["label"], "alice@example.com · Acme (current)")  # the token tells
        self.assertEqual(self.identity(), ACCT_A)
        self.assertEqual(self.saved_token(self.kb), SECRET_B)
        self.put_identity(ACCT_B)
        with mock.patch.object(self.sg, "_put_identity", side_effect=PermissionError("ro")):
            self.assertEqual(self.sg.save_current(self.ws, self.cdir)["current"], self.ka)  # still told by the token
        with mock.patch.object(self.sg.time, "time", return_value=time.time() + 86400):
            rc, out = self.use("Use bob@work.io", "$t2")
        self.assertEqual((rc, out["status"]), (0, "done"))
        self.assertEqual((self.live_oauth(), self.identity()), (OAUTH_B, ACCT_B))
        self.assertNotIn("wasn't saved", out["say"])

    def test_a_switch_cut_off_between_the_item_and_the_settings_can_be_finished_by_its_own_tap(self):
        self.put_token(OAUTH_A)                                            # item written, identity still B
        card = self.card()
        self.assertNotIn("isn't saved", card["text"])
        self.assertEqual((self.saved_token(self.kb), self.saved_token(self.ka)), (SECRET_B, SECRET_A))
        rc, out = self.use("Use bob@work.io", "$t2")                       # the tap that repairs it
        self.assertEqual((rc, out["status"]), (0, "done"))
        self.assertEqual((self.live_oauth(), self.identity()), (OAUTH_B, ACCT_B))
        self.put_token(OAUTH_A)                                            # cut off again: the card puts the
        self.post()                                                        # settings back to the proven token
        self.assertEqual(self.identity(), ACCT_A)

    def test_a_fresh_sign_in_to_a_saved_account_is_kept_only_by_the_owners_replace(self):
        fresh = dict(OAUTH_B, accessToken=SECRET_B + "-new", refreshToken=SECRET_B + "-new-r")
        self.put_token(fresh)                                              # /login again as B
        card = self.card()
        self.assertIn("This sign-in isn't saved yet. Tap \"Replace saved sign-in\" to keep it", card["text"])
        self.assertEqual(self.saved_token(self.kb), SECRET_B)              # never automatic
        replace = next(b for b in card["buttons"] if b["label"] == acc.REPLACE_WORDS)
        self.assertIn("choose this only if you signed in to bob@work.io again or it was refreshed", replace["confirm"])
        rc, out = self.use(acc.REPLACE_WORDS, "$t2")
        self.assertEqual((rc, out["say"]), (0, "Saved the sign-in in use as bob@work.io's."))
        self.assertEqual(self.saved_token(self.kb), SECRET_B + "-new")
        self.assertNotIn("isn't saved", self.card()["text"])
        rc, out = self.use("Use alice@example.com · Acme", "$t3")          # and switching is as before
        self.assertEqual((rc, out["status"]), (0, "done"))
        self.assertNotIn("wasn't saved", out["say"])

    def test_replace_refuses_a_token_that_is_another_accounts_or_settings_that_moved_on(self):
        self.put_token(dict(OAUTH_B, refreshToken=SECRET_B + "-new-r"))
        seen = self.sg.save_current(self.ws, self.cdir)["seen"]
        self.post()
        self.put_token(OAUTH_A)                                            # now A's known token
        self.assertEqual(self.sg.replace(self.ws, self.cdir, self.kb, seen),
                         (False, "The sign-in in use is not one I can save as that account's, so I changed nothing."))
        self.put_identity(ACCT_A)
        self.assertEqual(self.sg.replace(self.ws, self.cdir, self.kb, seen),
                         (False, "The sign-in in use is no longer that account's, so I changed nothing."))
        with mock.patch.object(self.sg, "_locked", side_effect=PermissionError("lock")):
            self.assertEqual(self.sg.replace(self.ws, self.cdir, self.kb, seen),
                             (False, "Couldn't save it (PermissionError). The saved copy is as it was."))
        self.assertEqual(self.saved_token(self.kb), SECRET_B)

    def test_a_refresh_that_keeps_the_refresh_token_updates_its_owners_copy(self):
        self.put_token(dict(OAUTH_B, accessToken=SECRET_B + "-2"))
        self.assertEqual(self.sg.save_current(self.ws, self.cdir),
                         {"current": self.kb, "note": "", "replace": "", "seen": ""})
        self.assertEqual(self.saved_token(self.kb), SECRET_B + "-2")
        self.assertNotIn(SECRET_B, (self.ws / "state" / "claude-signins.json").read_text())

    def test_a_new_account_signed_in_is_saved_and_a_switch_starts_the_pools_move(self):
        acct_c = {"accountUuid": "55555555-eeee", "emailAddress": "carol@example.org",
                  "organizationUuid": "66666666-ffff", "organizationName": "Co"}
        self.sign_in(acct_c, {"accessToken": SECRET_C, "refreshToken": SECRET_C + "-r"}, other={})
        self.post()
        self.assertEqual(self.saved_token(self.sg.account_digest(acct_c)), SECRET_C)
        move = self.ws / "pool_account_move.py"
        move.write_text("import x\n\ndef adopts(folder):\n    return True\n")
        with mock.patch.object(acc, "MOVE_SCRIPT", move):
            rc, out = self.use("Use bob@work.io", "$t5")
        self.assertEqual(out["say"], "Switched to bob@work.io. Sessions follow on their next request. Workers on "
                                     "this sign-in follow too.")
        self.assertEqual([c[0][-1] for c in self.launch.calls], ["follow"])


def profile_of(acct, **changed) -> bytes:
    """The profile endpoint's answer for `acct`, as Claude Code reads it."""
    who = dict({"uuid": acct["accountUuid"], "email": acct["emailAddress"], "display_name": "X"}, **changed)
    return json.dumps({"account": {k: v for k, v in who.items() if k != "org"},
                       "organization": {"uuid": changed.get("org", acct["organizationUuid"]),
                                        "organization_type": "claude_max"}}).encode()


_REAL_PROFILE_GET = acc.signins._profile_get
MOVED_WORDS = ("The sign-in in use changed while I was checking, so I didn't switch to alice@example.com · Acme. "
               "Nothing changed. Tap it again.")


class SelfRunClaudeRotation(SelfRunBase):
    """A sign-in whose refresh token Claude Code rotated while in use is saved over its account's stale
    copy only when the profile proves the token is that account's; anything less saves nothing."""

    def setUp(self):
        super().setUp()
        self.sg = acc.signins
        self.both_saved()                                                 # on B, A saved
        self.ka, self.kb = self.sg.account_digest(ACCT_A), self.sg.account_digest(ACCT_B)
        self.rotated = dict(OAUTH_B, accessToken=SECRET_B + "-2", refreshToken=SECRET_B + "-2-r")
        self.put_raw(json.dumps({"claudeAiOauth": self.rotated, **MCP}))  # Claude Code refreshed B in use
        self.whose = {SECRET_B + "-2": ACCT_B, SECRET_A: ACCT_A, SECRET_B: ACCT_B}
        self.profile_asks.clear()

    def saved_oauth(self, key):
        return json.loads(self.item(self.sg.SAVED_SERVICE, key))

    def fps(self, key):
        return json.loads((self.ws / "state" / "claude-signins.json").read_text())["accounts"][key]["fps"]

    def proves(self, access):
        return 200, profile_of(self.whose[access])

    def use(self, label, tap):
        return self.tap(label, event=f"$card{len(self.fake.calls)}", source_message_id=tap)

    def spend_the_saved_copies(self):
        """The endpoint as it is after a rotation: the old refresh token is refused, the new one works."""
        def post(raw):
            asked = json.loads(raw)["refresh_token"]
            self.token_posts.append(asked)
            if asked != self.rotated["refreshToken"]:
                return 400, b'{"error":"invalid_grant"}'
            return 200, json.dumps({"access_token": SECRET_B + "-3", "refresh_token": SECRET_B + "-3-r",
                                    "expires_in": 3600}).encode()
        return mock.patch.object(self.sg, "_token_post", side_effect=post)

    def test_a_rotated_sign_in_is_saved_on_the_switch_away_and_switched_back_to_with_no_new_sign_in(self):
        self.profile = self.proves
        rc, out = self.use("Use alice@example.com · Acme", "$t1")          # B (rotated) -> A
        self.assertEqual((rc, out["say"]), (0, "Switched to alice@example.com · Acme. Sessions follow on their next "
                                               "request."))
        self.assertEqual(self.profile_asks, [SECRET_B + "-2"])
        self.assertEqual(self.saved_oauth(self.kb), self.rotated)
        self.assertEqual(self.fps(self.kb)[-1], self.sg._fp(self.rotated))
        self.assertEqual((self.live_oauth(), self.identity()), (OAUTH_A, ACCT_A))
        items = self.items()
        for i in items:                                                    # later: B's saved copy has run out
            if i["s"] == self.sg.SAVED_SERVICE and i["a"] == self.kb:
                i["p"] = json.dumps(dict(json.loads(i["p"]), expiresAt=1000), separators=(",", ":"), sort_keys=True)
        self.keychain.write_text(json.dumps(items))
        with self.spend_the_saved_copies():
            rc, out = self.use("Use bob@work.io", "$t2")                   # A -> B, by the rotated refresh token
        self.assertEqual((rc, out["say"]), (0, "Switched to bob@work.io. Sessions follow on their next request."))
        self.assertEqual(self.token_posts, [SECRET_B + "-2-r"])
        self.assertEqual((self.live_oauth()["accessToken"], self.identity()), (SECRET_B + "-3", ACCT_B))

    def test_without_the_proof_the_stale_copy_is_what_a_switch_back_finds(self):
        rc, out = self.use("Use alice@example.com · Acme", "$t0")          # the profile is unreachable
        self.assertEqual((rc, out["status"], self.live_oauth()), (0, "asked", self.rotated))
        self.profile_asks.clear()
        rc, out = self.use("Use alice@example.com · Acme", "$t1")          # picked again on the card that asks
        self.assertEqual(rc, 0)
        self.assertIn("The sign-in you left wasn't saved, so going back to bob@work.io may need a new sign-in.",
                      out["say"])
        self.assertEqual(self.profile_asks, [SECRET_B + "-2"])
        self.assertEqual(self.saved_oauth(self.kb), OAUTH_B)
        self.assertNotIn(self.sg._fp(self.rotated), self.fps(self.kb))

    def test_the_card_saves_a_proven_rotated_sign_in_and_asks_only_once(self):
        self.profile = self.proves
        self.post()
        card = self.fake.cards()[-1]
        self.assertNotIn("isn't saved", card["text"])
        self.assertNotIn(acc.REPLACE_WORDS, [b["label"] for b in card["buttons"]])
        self.assertEqual(self.saved_oauth(self.kb), self.rotated)
        self.post()                                                        # known by its fingerprint now
        self.assertEqual(self.profile_asks, [SECRET_B + "-2"])

    def refreshed_during_the_ask(self):
        """The profile answers for the rotated token, but Claude Code rotates it again before the answer is in."""
        newer = dict(OAUTH_B, accessToken=SECRET_B + "-4", refreshToken=SECRET_B + "-4-r")

        def answer(access):
            self.put_raw(json.dumps({"claudeAiOauth": newer, **MCP}))
            return 200, profile_of(ACCT_B)
        self.profile = answer
        return newer

    def test_a_token_refreshed_during_the_ask_is_not_saved_and_the_newer_one_stays_in_place(self):
        newer = self.refreshed_during_the_ask()
        got = self.sg.save_current(self.ws, self.cdir)
        self.assertEqual((got["current"], got["replace"]), (self.kb, self.kb))
        self.assertEqual(self.saved_oauth(self.kb), OAUTH_B, "the spent token was saved as the account's")
        self.assertNotIn(self.sg._fp(self.rotated), self.fps(self.kb))
        self.assertEqual(self.live_oauth(), newer)
        self.whose[SECRET_B + "-4"] = ACCT_B
        self.profile = self.proves                                         # the next card proves the newer one
        self.post()
        self.assertEqual(self.saved_oauth(self.kb), newer)

    def test_a_switch_is_not_made_over_a_sign_in_refreshed_during_the_ask(self):
        newer = self.refreshed_during_the_ask()
        ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertEqual((ok, words), (False, MOVED_WORDS))
        self.assertEqual((self.live_oauth(), self.identity()), (newer, ACCT_B))
        self.assertEqual(self.saved_oauth(self.kb), OAUTH_B)
        self.whose[SECRET_B + "-4"] = ACCT_B
        self.profile = self.proves
        ok, words = self.sg.switch(self.ws, self.cdir, self.ka)            # the next tap leaves the newer one saved
        self.assertTrue(ok, words)
        self.assertNotIn("wasn't saved", words)
        self.assertEqual(self.saved_oauth(self.kb), newer)

    def test_a_switch_is_not_made_over_a_sign_in_refreshed_while_no_proof_came(self):
        newer = dict(OAUTH_B, accessToken=SECRET_B + "-4", refreshToken=SECRET_B + "-4-r")
        for name, end in (("no answer", OSError("timed out")), ("refused", (401, b"")),
                          ("another account", (200, profile_of(ACCT_A)))):
            with self.subTest(name):
                self.put_raw(json.dumps({"claudeAiOauth": self.rotated, **MCP}))

                def answer(access, end=end):
                    self.put_raw(json.dumps({"claudeAiOauth": newer, **MCP}))
                    if isinstance(end, Exception):
                        raise end
                    return end
                self.profile = answer
                self.assertEqual(self.sg.switch(self.ws, self.cdir, self.ka), (False, MOVED_WORDS))
                self.assertEqual((self.live_oauth(), self.identity()), (newer, ACCT_B))
                self.assertEqual((self.saved_oauth(self.kb), self.saved_oauth(self.ka)), (OAUTH_B, OAUTH_A))

    def test_a_switch_is_not_made_over_a_sign_in_refreshed_while_the_saved_one_was_checked(self):
        self.put_raw(json.dumps({"claudeAiOauth": OAUTH_B, **MCP}))        # B's known token: no profile ask
        items = self.items()
        for i in items:                                                    # A's saved copy needs a refresh first
            if i["s"] == self.sg.SAVED_SERVICE and i["a"] == self.ka:
                i["p"] = json.dumps(dict(json.loads(i["p"]), expiresAt=1000), separators=(",", ":"), sort_keys=True)
        self.keychain.write_text(json.dumps(items))

        def post(raw):
            self.put_raw(json.dumps({"claudeAiOauth": self.rotated, **MCP}))   # Claude Code refreshes B meanwhile
            return 200, json.dumps({"access_token": SECRET_A + "-5", "refresh_token": SECRET_A + "-5-r",
                                    "expires_in": 3600}).encode()
        with mock.patch.object(self.sg, "_token_post", side_effect=post):
            self.assertEqual(self.sg.switch(self.ws, self.cdir, self.ka), (False, MOVED_WORDS))
        self.assertEqual((self.live_oauth(), self.identity()), (self.rotated, ACCT_B))
        self.assertEqual(self.saved_oauth(self.ka)["accessToken"], SECRET_A + "-5")   # A's renewed copy is kept
        self.assertEqual(self.profile_asks, [])

    def test_a_live_item_that_cannot_be_read_again_is_not_replaced(self):
        self.profile = self.proves
        real, reads = self.sg._live_blob, []

        def read(cdir):
            reads.append(1)
            if len(reads) > 1:
                raise self.sg.KeychainError("security exited 1")
            return real(cdir)
        write, written = self.sg._write, []

        def only_saved(service, account, secret):
            written.append(service)
            write(service, account, secret)
        with mock.patch.object(self.sg, "_live_blob", read), mock.patch.object(self.sg, "_write", only_saved):
            self.assertEqual(self.sg.switch(self.ws, self.cdir, self.ka), (False, MOVED_WORDS))
        self.assertEqual(written, [self.sg.SAVED_SERVICE], "the folder's item was written, or put back")
        self.assertEqual((self.live_oauth(), self.identity()), (self.rotated, ACCT_B))

    def test_a_token_proven_to_be_another_accounts_is_never_saved_under_the_named_one(self):
        self.whose[SECRET_B + "-2"] = ACCT_A                               # the settings name B; the token is A's
        self.profile = self.proves
        got = self.sg.save_current(self.ws, self.cdir)
        self.assertEqual((got["current"], got["replace"], got["seen"]), (self.kb, self.kb, self.sg._fp(self.rotated)))
        self.assertIn("This sign-in isn't saved yet", got["note"])
        self.assertEqual(self.use("Use alice@example.com · Acme", "$t0")[1]["status"], "asked")
        rc, out = self.use("Use alice@example.com · Acme", "$t1")
        self.assertIn("The sign-in you left wasn't saved", out["say"])
        self.assertEqual((self.saved_oauth(self.kb), self.saved_oauth(self.ka)), (OAUTH_B, OAUTH_A))
        for key in (self.ka, self.kb):
            self.assertNotIn(self.sg._fp(self.rotated), self.fps(key))

    def test_an_answer_that_does_not_name_the_whole_account_proves_nothing(self):
        other = "99999999-9999-4999-8999-999999999999"
        answers = [(200, profile_of(ACCT_B, uuid=other)), (200, profile_of(ACCT_B, org=other)),
                   (200, profile_of(ACCT_B, email="bob@elsewhere.io")), (200, profile_of(ACCT_B, uuid="")),
                   (200, profile_of(ACCT_B, org="")), (200, profile_of(ACCT_B, email=None)),
                   (200, json.dumps({"account": {"uuid": ACCT_B["accountUuid"], "email": ACCT_B["emailAddress"]}}).encode()),
                   (200, b"[]"), (200, b"not json"), (200, b""), (401, profile_of(ACCT_B)), (403, profile_of(ACCT_B)),
                   (302, profile_of(ACCT_B)), (500, profile_of(ACCT_B)), (204, profile_of(ACCT_B))]
        for status, body in answers:
            with self.subTest(status=status, body=body[:60]):
                self.profile = lambda access: (status, body)
                got = self.sg.save_current(self.ws, self.cdir)
                self.assertEqual((got["replace"], got["seen"]), (self.kb, self.sg._fp(self.rotated)))
                self.assertEqual(self.saved_oauth(self.kb), OAUTH_B)
        self.assertEqual(len(self.profile_asks), len(answers))

    def test_an_account_saved_without_an_organisation_id_is_never_proven_by_an_answer_without_one(self):
        bare = {"accountUuid": "77777777-aaaa-4aaa-8aaa-777777777777", "emailAddress": "dana@example.net"}
        self.sign_in(bare, {"accessToken": SECRET_C, "refreshToken": SECRET_C + "-r"}, other={})
        self.post()
        key = self.sg.account_digest(bare)
        self.put_raw(json.dumps({"claudeAiOauth": {"accessToken": SECRET_C + "-2", "refreshToken": SECRET_C + "-2-r"}}))
        self.profile = lambda access: (200, json.dumps({"account": {"uuid": bare["accountUuid"], "email":
                                                                    bare["emailAddress"]}, "organization": {}}).encode())
        self.assertEqual(self.sg.save_current(self.ws, self.cdir)["replace"], key)
        self.assertEqual(self.saved_oauth(key)["accessToken"], SECRET_C)

    def test_a_known_token_and_a_first_save_ask_nothing(self):
        self.put_raw(json.dumps({"claudeAiOauth": OAUTH_B, **MCP}))        # B's saved token: told by fingerprint
        self.post()
        acct_c = {"accountUuid": "55555555-eeee", "emailAddress": "carol@example.org",
                  "organizationUuid": "66666666-ffff", "organizationName": "Co"}
        self.sign_in(acct_c, {"accessToken": SECRET_C, "refreshToken": SECRET_C + "-r"}, other={})
        self.post()                                                        # a new account: saved as before
        self.assertEqual(self.saved_oauth(self.sg.account_digest(acct_c))["accessToken"], SECRET_C)
        self.assertEqual(self.profile_asks, [])

    def test_the_profile_request_carries_the_token_only_to_its_own_host_and_follows_no_redirect(self):
        import http.server
        import threading
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization"), self.headers.get("User-Agent")))
                status = {"/profile": 200, "/moved": 302, "/refused": 401}.get(self.path, 404)
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/profile")
                body = b'{"ok":1}' if status == 200 else b'{"secret":"echo"}'
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"}):
            for path, want in (("/profile", (200, b'{"ok":1}')), ("/moved", (302, b"")), ("/refused", (401, b""))):
                with mock.patch.object(self.sg, "PROFILE_URL", base + path):
                    self.assertEqual(_REAL_PROFILE_GET("made-up-token"), want)
            server.shutdown()
            with mock.patch.object(self.sg, "PROFILE_URL", base + "/profile"), self.assertRaises(OSError):
                _REAL_PROFILE_GET("made-up-token")                         # no answer raises: never a verdict
        self.assertEqual(seen, [(p, "Bearer made-up-token", self.sg.PROFILE_AGENT)
                                for p in ("/profile", "/moved", "/refused")])
        self.assertTrue(self.sg.PROFILE_URL.startswith("https://api.anthropic.com/"))
        self.assertNotIn("urllib", self.sg.PROFILE_AGENT.lower())


class SelfRunClaudeHolds(SelfRunBase):
    """Every write whose outcome is in doubt is read back and told as it is; nothing restarts a worker."""

    def setUp(self):
        super().setUp()
        self.sg = acc.signins
        self.both_saved()
        self.ka, self.kb = self.sg.account_digest(ACCT_A), self.sg.account_digest(ACCT_B)

    def saved_token(self, key):
        return json.loads(self.item(self.sg.SAVED_SERVICE, key))["accessToken"]

    def put_token(self, oauth):
        self.put_raw(json.dumps({"claudeAiOauth": oauth, **MCP}))

    def test_replace_acts_only_on_the_sign_in_the_card_showed(self):
        self.put_token(dict(OAUTH_B, accessToken=SECRET_B + "-new", refreshToken=SECRET_B + "-new-r"))
        self.post()                                                         # Replace offered for this one
        event = f"$card{len(self.fake.calls)}"
        self.assertNotIn(SECRET_B, (self.ws.joinpath(*acc.ISSUED)).read_text())
        self.put_token(dict(OAUTH_B, accessToken=SECRET_B + "-other", refreshToken=SECRET_B + "-other-r"))
        rc, out = self.tap(acc.REPLACE_WORDS, event=event, source_message_id="$t2")
        self.assertEqual((rc, out["say"]), (1, "The sign-in in use changed since that card, so I changed nothing. "
                                               "Ask me for the account card again."))
        self.assertEqual(self.saved_token(self.kb), SECRET_B)
        self.assertEqual(self.sg.replace(self.ws, self.cdir, self.kb, "")[0], False)

    def test_a_settings_write_that_fails_after_its_rename_is_told_as_the_switch_it_made(self):
        import local_record
        real = local_record.write_text_whole

        def renamed_then_failed(path, text):
            real(path, text)
            if Path(path).name == ".claude.json":
                raise OSError("directory sync failed")
        with mock.patch.object(local_record, "write_text_whole", renamed_then_failed):
            ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertEqual((ok, words), (True, "Switched to alice@example.com · Acme. Sessions follow on their next "
                                             "request."))
        self.assertEqual((self.live_oauth(), self.identity()), (OAUTH_A, ACCT_A))  # both stores agree

    def test_a_settings_write_that_left_something_else_is_put_back_and_said(self):
        import local_record
        real = local_record.write_text_whole

        first = []

        def wrote_other(path, text):
            if Path(path).name != ".claude.json" or first:
                return real(path, text)
            first.append(path)
            real(path, json.dumps({"oauthAccount": {"emailAddress": "x@y.z"}}))
            raise OSError("disk")
        with mock.patch.object(local_record, "write_text_whole", wrote_other):
            ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertEqual((ok, words), (False, "Couldn't switch to alice@example.com · Acme: the folder's settings could "
                                              "not be updated (OSError). Nothing changed."))
        self.assertEqual((self.live_oauth(), self.identity()), (OAUTH_B, ACCT_B))
        calls = []

        def never_writes(path, text):
            if Path(path).name != ".claude.json":
                return real(path, text)
            calls.append(path)
            if len(calls) == 1:
                real(path, json.dumps({"oauthAccount": {"emailAddress": "x@y.z"}}))
            raise OSError("disk")
        with mock.patch.object(local_record, "write_text_whole", never_writes):
            ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertFalse(ok)
        self.assertNotIn("Nothing changed", words)
        self.assertIn("The folder's settings may name another account now; ask me for the account card to check.", words)

    def test_a_forget_whose_list_could_not_be_updated_says_so_and_can_be_finished(self):
        with mock.patch.object(self.sg, "_write_index", side_effect=OSError("disk")):
            ok, words = self.sg.forget(self.ws, self.cdir, self.ka)
        self.assertEqual((ok, words), (False, "I removed alice@example.com · Acme's saved sign-in, but couldn't update "
                                              "my list (OSError), so the card may still show it. Tap Forget again to "
                                              "tidy it."))
        self.assertIsNone(self.item(self.sg.SAVED_SERVICE, self.ka))
        self.assertEqual(self.sg.forget(self.ws, self.cdir, self.ka)[0], True)
        self.assertNotIn(self.ka, [s["key"] for s in self.sg.saved(self.ws, self.cdir)])

    def test_a_pool_that_would_restart_workers_holds_the_switch(self):
        move = self.ws / "pool_account_move.py"
        move.write_text("def follow():\n    pass\n")                      # this base's pool: restarts to move
        before = (self.item(self.service), self.identity())
        with mock.patch.object(acc, "MOVE_SCRIPT", move):
            self.post()
            self.assertIn(acc.POOL_RESTARTS, self.fake.cards()[-1]["text"])
            rc, out = self.tap("Use alice@example.com · Acme", event=f"$card{len(self.fake.calls)}",
                               source_message_id="$t2")
        self.assertEqual((rc, out["say"]), (1, acc.POOL_RESTARTS))
        self.assertEqual((self.item(self.service), self.identity()), before)
        self.assertEqual(self.launch.calls, [])
        move.write_bytes(b"\xff")
        with mock.patch.object(acc, "MOVE_SCRIPT", move):
            self.assertFalse(acc.pool_adopts())


ACCT_A_OWN = dict(ACCT_A, organizationUuid="77777777-eeee-4eee-8eee-777777777777",
                  organizationName="alice@example.com's Organization", organizationRole="admin")
OAUTH_A_OWN = {"accessToken": SECRET_C, "refreshToken": SECRET_C + "-r", "expiresAt": FAR + 2, "scopes": ["user:inference"]}


class SelfRunClaudeRows(SelfRunBase):
    """Every saved sign-in is a row the owner can tell from the others, one known not to refresh leads to a
    new sign-in instead of a switch, and leaving an unsaved sign-in asks first."""

    def setUp(self):
        super().setUp()
        self.sg = acc.signins
        self.both_saved()                                                 # on B, A saved
        self.ka, self.kb, self.kown = (self.sg.account_digest(a) for a in (ACCT_A, ACCT_B, ACCT_A_OWN))

    def card(self):
        self.post()
        return self.fake.cards()[-1]

    def use(self, label, tap):
        return self.tap(label, event=f"$card{len(self.fake.calls)}", source_message_id=tap)

    def expire(self, key):
        items = self.items()
        for i in items:
            if i["s"] == self.sg.SAVED_SERVICE and i["a"] == key:
                i["p"] = json.dumps(dict(json.loads(i["p"]), expiresAt=1000), separators=(",", ":"), sort_keys=True)
        self.keychain.write_text(json.dumps(items))

    def answer(self, status=None, body=None, error=None):
        def post(raw):
            if error is not None:
                raise error
            return status, json.dumps(body).encode() if body is not None else b""
        return mock.patch.object(self.sg, "_token_post", side_effect=post)

    def test_two_sign_ins_under_one_email_are_two_rows_named_by_their_organisations(self):
        self.sign_in(ACCT_A_OWN, OAUTH_A_OWN)                              # the same person, their own organisation
        self.post()
        self.sign_in(ACCT_B, OAUTH_B)
        card = self.card()
        own = "alice@example.com · alice@example.com's Organization"
        self.assertEqual([i["label"] for i in account_menu(card)],
                         ["bob@work.io (current)", "alice@example.com · Acme", own, "Add account…", "Add API key…"])
        commands = {i["label"]: i["command"] for i in picks(card)}
        self.assertEqual((commands["alice@example.com · Acme"], commands[own]),
                         (f"card:account:core:{self.ka}", f"card:account:core:{self.kown}"))
        saved = {k: json.loads(self.item(self.sg.SAVED_SERVICE, k))["accessToken"] for k in (self.ka, self.kown)}
        self.assertEqual(saved, {self.ka: SECRET_A, self.kown: SECRET_C}, "one account's copy took the other's place")
        rc, out = self.use("Use " + own, "$t1")
        self.assertEqual((rc, out["say"]), (0, f"Switched to {own}. Sessions follow on their next request."))
        self.assertEqual((self.live_oauth(), self.identity()), (OAUTH_A_OWN, ACCT_A_OWN))
        self.auth_follows_folder = True
        card = self.card()
        self.assertEqual(account_menu(card)[0]["label"], own + " (current)")
        self.assertIn(f"I'm using {own}.", card["text"])
        self.assertEqual(card["groups"][0]["rows"][0]["subtitle"], own)

    def test_a_personal_organisation_is_named_only_when_the_email_is_shared(self):
        self.sign_in(ACCT_A_OWN, OAUTH_A_OWN)
        self.post()
        ok, words = self.sg.forget(self.ws, self.cdir, self.ka)           # the Acme sign-in is gone
        self.assertTrue(ok, words)
        self.assertEqual([s["label"] for s in self.sg.saved(self.ws, self.cdir)], ["alice@example.com", "bob@work.io"])

    def test_two_sign_ins_no_name_tells_apart_are_numbered(self):
        other = dict(ACCT_B, organizationUuid="88888888-ffff-4fff-8fff-888888888888")
        self.sign_in(other, OAUTH_A_OWN)
        self.post()
        self.sign_in(ACCT_A, OAUTH_A)
        labels = [i["label"] for i in picks(self.card())]
        self.assertEqual(labels[:2], ["bob@work.io · bob@work.io's Organization #1",
                                      "bob@work.io · bob@work.io's Organization #2"])

    def test_a_sign_in_the_endpoint_refused_is_offered_as_a_new_sign_in_not_a_switch(self):
        self.expire(self.ka)
        with self.answer(400, {"error": "invalid_grant"}):
            rc, out = self.use("Use alice@example.com · Acme", "$t1")
        self.assertEqual(rc, 1)
        self.assertIn("saved sign-in has expired", out["say"])
        card = self.card()
        item = next(i for i in account_menu(card) if i["label"].startswith("alice@"))
        self.assertEqual((item["label"], item["reply"], item["command"]),
                         ("alice@example.com · Acme (sign in again)",
                          "Add account, to sign in to alice@example.com · Acme again", "card:account:core:add"))
        self.assertNotIn(f"card:account:core:{self.ka}", [i.get("command") for i in account_menu(card)])
        self.assertIn("alice@example.com · Acme can't be switched to: its saved sign-in no longer works. Pick it in "
                      "the menu to add an account, and sign in to that same account and organisation: the sign-in is "
                      "saved for whichever one you choose on the sign-in page.", card["text"])
        self.assertEqual(json.loads(self.item(self.sg.SAVED_SERVICE, self.ka))["accessToken"], SECRET_A)  # still kept

    def test_a_refusal_that_cannot_be_noted_is_still_answered_as_expired(self):
        self.expire(self.ka)
        real = self.sg._write_index

        def write(ws, accounts):
            if any(v.get("dead") for v in accounts.values()):
                raise PermissionError("ro")
            real(ws, accounts)
        with self.answer(400, {"error": "invalid_grant"}), mock.patch.object(self.sg, "_write_index", write):
            ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertEqual((ok, "saved sign-in has expired" in words), (False, True))
        self.assertFalse(self.sg.saved(self.ws, self.cdir)[0]["dead"])     # offered as before; refused again

    def test_a_check_that_could_not_be_made_never_marks_a_sign_in(self):
        self.expire(self.ka)
        for kw in ({"status": 403, "body": {"error": {"code": 1010}}}, {"status": 403}, {"status": 500},
                   {"status": 400, "body": {"error": "invalid_request"}}, {"error": OSError("down")},
                   {"status": 200, "body": {"access_token": ""}}):
            with self.subTest(kw=str(kw)), self.answer(**kw):
                ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
                self.assertEqual((ok, words[:16]), (False, "I couldn't check"))
                self.assertEqual(self.sg.saved(self.ws, self.cdir)[0],
                                 {"key": self.ka, "label": "alice@example.com · Acme", "current": False, "dead": False})
        self.assertIn(f"card:account:core:{self.ka}", [i.get("command") for i in account_menu(self.card())])

    def test_a_new_save_of_a_refused_sign_in_makes_it_a_switch_again(self):
        self.expire(self.ka)
        with self.answer(400, {"error": "invalid_grant"}):
            self.use("Use alice@example.com · Acme", "$t1")
        self.assertTrue(self.sg.saved(self.ws, self.cdir)[0]["dead"])
        again = dict(OAUTH_A, accessToken=SECRET_A + "-again", refreshToken=SECRET_A + "-again-r")
        self.sg._keep(self.ws, self.sg._index(self.ws), self.ka, ACCT_A, again)   # as a new sign-in from the card does
        self.assertFalse(self.sg.saved(self.ws, self.cdir)[0]["dead"])
        self.assertIn(f"card:account:core:{self.ka}", [i.get("command") for i in account_menu(self.card())])
        rc, out = self.use("Use alice@example.com · Acme", "$t2")
        self.assertEqual((rc, out["status"]), (0, "done"))
        self.assertEqual(self.live_oauth()["accessToken"], SECRET_A + "-again")

    def test_leaving_a_sign_in_that_is_not_saved_asks_first_and_only_then(self):
        self.assertFalse([i for i in account_menu(self.card()) if i.get("confirm")])
        self.put_raw(json.dumps({"claudeAiOauth": dict(OAUTH_B, refreshToken=SECRET_B + "-new-r"), **MCP}))
        card = self.card()
        asked = {i["label"]: i.get("confirm") for i in account_menu(card)}
        self.assertEqual(asked, {"bob@work.io (current)": None, "alice@example.com · Acme": acc.UNSAVED_CONFIRM,
                                 "Add account…": None, "Add API key…": None})
        self.assertIn("isn't saved", acc.UNSAVED_CONFIRM)
        self.assertLessEqual(len(acc.UNSAVED_CONFIRM), ac.LIMITS["confirm"])
        rc, out = self.use("Use alice@example.com · Acme", "$t1")          # confirmed in the client: still allowed
        self.assertEqual((rc, out["status"]), (0, "done"))
        self.assertIn("The sign-in you left wasn't saved, so going back to bob@work.io may need a new sign-in.",
                      out["say"])

    def test_a_sign_in_that_stopped_being_saved_after_the_card_was_posted_is_asked_about_on_a_fresh_one(self):
        self.card()
        asked_nothing = f"$card{len(self.fake.calls)}"
        later = dict(OAUTH_B, refreshToken=SECRET_B + "-new-r")
        self.put_raw(json.dumps({"claudeAiOauth": later, **MCP}))
        rc, out = self.tap("Use alice@example.com · Acme", event=asked_nothing, source_message_id="$t1")
        self.assertEqual((rc, out["status"]), (0, "asked"), out)
        self.assertIn("I didn't switch", out["say"])
        self.assertEqual((self.live_oauth(), self.identity()), (later, ACCT_B))
        fresh = self.fake.cards()[-1]
        self.assertIn(acc.REPLACE_WORDS, [b["label"] for b in fresh["buttons"]])
        self.assertIn(acc.UNSAVED_CONFIRM, [i.get("confirm") for i in account_menu(fresh)])
        rc, out = self.use("Use alice@example.com · Acme", "$t2")          # asked there, so this one goes through
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertEqual(self.live_oauth(), OAUTH_A)


WID, WDM = "w1", "!worker-dm:s.space"
WROW = {"instance": "s-space-aaaaaaaa", "worker": WID, "owner_mxid": OWNER, "agent_mxid": "@w.agent:s.space"}
WID2, WDM2 = "w2", "!other-worker-dm:s.space"
WROW2 = {"instance": "s-space-bbbbbbbb", "worker": WID2, "owner_mxid": OWNER, "agent_mxid": "@w2.agent:s.space"}
WROWS = {WID: WROW, WID2: WROW2}


REAL_WORKER_SHARES = acc.worker_shares


class WorkerBase(SelfRunBase):
    """Two pool workers that share the core's folder, each with its own DM to the owner; the core is on B, A saved."""

    def setUp(self):
        super().setUp()
        self.both_saved()                                                  # on B, A saved (the core's own cards)
        self.shares = True
        dms = lambda row, ws=None: {WID: WDM, WID2: WDM2}.get(row.get("worker"), DM)  # noqa: E731
        for target, name, value in ((connections, "read_rows", lambda ws=None: [CORE, WROW, WROW2]),
                                    (connections, "owner_dm", dms),
                                    (connections, "worker_identities",
                                     lambda w, ws=None: [WROWS[w]] if w in WROWS else []),
                                    (acc, "_owner_dm", lambda ws, core: dms(core)),
                                    (acc, "worker_shares", lambda ws: self.shares)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(setattr, acc, "WORKER", "")

    def run_w(self, argv):
        acc.WORKER = ""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = acc.main(["--workspace", str(self.ws)] + argv, core=None, popen=self.launch, run=self.claude_run,
                          execute=lambda *a, **k: self.fake.execute(*a, **k), codex_read=codex_read_from(self))
        self.outputs.append(out.getvalue())
        return rc, json.loads(out.getvalue())

    def card(self, room=WDM):
        rc, out = self.run_w(["post", "--room", room])
        self.assertEqual((rc, out["status"]), (0, "posted"), out)
        return self.fake.cards()[-1], out["event_id"]

    def tap(self, label, event, card_id=acc.WORKER_CARD_ID, **kw):
        kw.setdefault("room", WDM)
        kw.setdefault("reply_to_event", event)
        kw.setdefault("card_click", json.dumps({"card_id": card_id, "action": label}))
        self.taps = getattr(self, "taps", 0) + 1
        kw.setdefault("source_message_id", f"$tap{self.taps}")
        path = self.ws / f"wtask-{next(TASKS)}.txt"
        path.write_text(task(label, **kw))
        return self.run_w(["reply", "--task-file", str(path)])

    def ask(self, room=WDM):
        """A "Use" tap on a fresh card in `room`: (the confirmation card it posted, that card's event, its nonce)."""
        _, eid = self.card(room)
        rc, out = self.tap(self.USE, eid, room=room)
        self.assertEqual((rc, out["status"]), (0, "asked"), out)
        card = self.fake.cards()[-1]
        nonce = acc.WORKER_VERB_RE.fullmatch(ac.parse_reply(card["buttons"][0]["command"]).verb).group(2)
        return card, out["event_id"], nonce

    def answer(self, words, event, **kw):
        return self.tap(words, event, card_id=acc.WORKER_CONFIRM_ID, **kw)

    def on(self):
        return self.identity()["emailAddress"]

    def open_asks(self):
        return json.loads(self.ws.joinpath(*acc.ISSUED).read_text()).get("confirms") or {}

    def rewrite_ask(self, worker, **changed):
        path = self.ws.joinpath(*acc.ISSUED)
        data = json.loads(path.read_text())
        data["confirms"][worker].update(changed)
        path.write_text(json.dumps(data))

    USE = "Use alice@example.com · Acme"


class WorkerAccountCard(WorkerBase):
    """A pool worker's own account card, in the owner's DM with it: the core's saved sign-ins when it shares
    the core's folder; honoured only there, only for the owner's click, and a "Use" only asks."""

    def test_the_card_is_the_workers_own_in_its_dm_and_every_pick_asks_first(self):
        card, _ = self.card()
        self.assertEqual((card["id"], self.fake.calls[-1][3]), (acc.WORKER_CARD_ID, WDM))
        self.assertIn(acc.WORKER_SHARED, card["text"])
        self.assertIn(acc.WORKER_ADD, card["text"])
        self.assertEqual(card[acc.CONTROLS], {"runtime": "claude"})
        items = card["groups"][0]["rows"][0]["actions"][0]["items"]
        picks = [i for i in items if i.get("command")]
        self.assertEqual([(i["reply"], i["command"]) for i in picks],
                         [(self.USE, ac.reply(acc.KIND, acc.TARGET, "switch-ask." + acc.signins.account_digest(ACCT_A)))])
        self.assertNotIn("confirm", picks[0], "the one question is the engine's confirmation card")
        self.assertNotIn(acc.ADD_WORDS, json.dumps(card))
        self.assertFalse(card.get("buttons"))

    def test_nothing_but_the_owners_click_on_this_card_in_this_dm_acts(self):
        _, eid = self.card()
        core_card = json.dumps({"card_id": acc.CARD_ID, "action": self.USE})
        for name, kw in (("another sender", {"user": "@mallory:s.space"}),
                         ("a guest", {"user": "@guest:s.space", "tier": "guest"}),
                         ("a room", {"kind": "group", "room": ROOM}),
                         ("the core's DM", {"room": DM}),
                         ("another card's id", {"card_click": core_card}),
                         ("the words typed", {"card_click": ""}),
                         ("another event", {"reply_to_event": "$nothing"})):
            with self.subTest(name):
                rc, out = self.tap(self.USE, eid, **kw)
                self.assertNotIn(out["status"], ("done", "say"), out)
                self.assertEqual(self.identity()["emailAddress"], "bob@work.io", name)

    def test_a_tap_on_a_card_a_newer_one_replaced_is_refused_as_stale(self):
        _, first = self.card()
        self.sign_in(ACCT_A, OAUTH_A)
        self.card()                                                        # on A now: this card offers B, not A
        rc, out = self.tap(self.USE, first)
        self.assertNotEqual(out["status"], "done")
        self.assertEqual(self.identity()["emailAddress"], "alice@example.com")

    def test_nothing_but_its_own_ask_acts_from_a_workers_card_not_even_a_bare_saved_sign_in(self):
        _, eid = self.card()
        entry = acc.issued_cards.live(self.ws, eid)
        for verb in (acc.ADD, acc.KEY_ADD, acc.FORGET + acc.signins.account_digest(ACCT_A),
                     acc.signins.account_digest(ACCT_A)):
            entry["offers"]["X"] = ac.reply(acc.KIND, acc.TARGET, verb)
            with mock.patch.object(acc.issued_cards, "live", lambda ws, event, now=None: entry if event == eid else None):
                rc, out = self.tap("X", eid)
            self.assertEqual((rc, out), (2, {"status": "refused", "say": acc.GONE}), verb)
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")

    def test_a_worker_on_a_folder_of_its_own_or_an_unknown_one_offers_nothing(self):
        for shares, words in ((False, acc.WORKER_OWN), (None, acc.WORKER_ELSEWHERE)):
            with self.subTest(shares=shares):
                self.shares = shares
                card, eid = self.card()
                self.assertIn(words, card["text"])
                self.assertFalse(card.get("groups") or card.get("buttons"))
                self.assertNotIn(acc.CONTROLS, card)
        self.shares = True
        _, eid = self.card()
        self.shares = None                                                 # no longer known to share: the tap is refused
        rc, out = self.tap(self.USE, eid)
        self.assertEqual((rc, out), (2, {"status": "refused", "say": acc.GONE}))
        self.assertEqual(self.identity()["emailAddress"], "bob@work.io")

    def test_a_workers_card_carries_no_inbox_item_even_when_asked_as_a_limit_card(self):
        self.card()
        rc, out = self.run_w(["post", "--room", WDM, "--retry", "--lead", "limit"])
        self.assertEqual(rc, 0, out)
        for call in self.fake.calls:
            self.assertEqual(set(call[1]["extra_content"]), {ac.CARD_KEY})
        from hitl.manager import HitlStore, default_store
        self.assertEqual(HitlStore(default_store(self.ws)).all(), [])

    def test_whether_a_worker_shares_the_folder_is_the_pools_answer_and_unknown_when_it_has_none(self):
        import pool_account_move
        acc.WORKER = WID
        for answer, want in ((True, True), (False, False)):
            with mock.patch.object(pool_account_move, "shares_folder", lambda ws, wid, session: answer):
                self.assertIs(REAL_WORKER_SHARES(self.ws), want)
        with mock.patch.object(pool_account_move, "shares_folder", side_effect=RuntimeError("no record")):
            self.assertIsNone(REAL_WORKER_SHARES(self.ws))

    def test_a_worker_with_no_single_connection_posts_nothing(self):
        with mock.patch.object(connections, "worker_identities", lambda w, ws=None: []):
            rc, out = self.run_w(["post", "--room", WDM])
        self.assertEqual((rc, out["status"]), (1, "failed"), out)
        with mock.patch.object(connections, "read_rows", side_effect=RuntimeError("unread")):
            self.assertIsNone(acc.worker_of_room(self.ws, WDM), "unread is not 'no worker'")
        self.assertEqual(acc.worker_of_room(self.ws, DM), "")

    def test_a_workers_card_is_sent_through_the_workers_own_actions(self):
        import pool_room_handoff
        acc.WORKER = WID
        seen = []
        with mock.patch.object(pool_room_handoff, "worker_actions",
                               lambda row: seen.append(row) or mock.Mock(execute="the worker's")):
            self.assertEqual(acc._execute(self.ws, WROW["instance"]), "the worker's")
        self.assertEqual(seen, [WROW])

    def test_the_closing_edit_is_sent_with_the_cores_own_gateway_sign_in(self):
        import pool_provision as pp
        asked = []

        def request(method, url, **kw):
            asked.append((method, url, kw))
            return 200, {}, {"ok": True, "event_id": "$e"}
        acts = pp.Actions("https://gw.example/", "secret", request, [])
        with mock.patch.object(pp, "core_actions", lambda ws, lane: (acts, CORE)):
            room, _, room_op = acc._editor(self.ws, CORE)
            self.assertEqual(acc._edit_over((room, None, room_op), "$c", "b", {"x": 1}), (acc.DONE, ""))
        (method, url, kw), = asked
        self.assertEqual((method, url, kw["bearer"]), ("POST", "https://gw.example/v1/room", "secret"))
        self.assertEqual((kw["payload"]["op"], kw["payload"]["room_id"], kw["payload"]["event_id"]), ("edit", room, "$c"))

    def test_the_cores_own_card_is_unchanged(self):
        rc, out = self.run_(["post", "--room", DM])
        self.assertEqual(self.fake.cards()[-1]["id"], acc.CARD_ID)
        self.assertEqual(acc.WORKER, "")


class WorkerSwitchConfirmation(WorkerBase):
    """A "Use" on a worker's card switches nothing: it posts one confirmation whose nonce this engine keeps.
    Only the owner's tap on that card's confirm button, in that DM, in time and once, switches."""

    def test_a_use_tap_changes_nothing_and_posts_exactly_one_confirmation(self):
        _, eid = self.card()
        before = len(self.fake.calls)
        rc, out = self.tap(self.USE, eid)
        self.assertEqual((rc, out["status"]), (0, "asked"), out)
        self.assertEqual(self.on(), "bob@work.io")
        self.assertEqual(len(self.fake.calls), before + 1)
        card = self.fake.cards()[-1]
        self.assertEqual((card["id"], card["state"], self.fake.calls[-1][3]), (acc.WORKER_CONFIRM_ID, "pending", WDM))
        for part in ("the core and every worker", "alice@example.com · Acme", "Nothing has changed yet",
                     "That copies their history and the files they read to that account", "This can't be undone"):
            self.assertIn(part, card["text"])
        asked = self.open_asks()[WID]
        self.assertEqual([(b["reply"], b["command"]) for b in card["buttons"]],
                         [(acc.CONFIRM_WORDS, ac.reply(acc.KIND, acc.TARGET, "switch-confirm." + asked["nonce"])),
                          (acc.KEEP_WORDS, ac.reply(acc.KIND, acc.TARGET, "switch-cancel." + asked["nonce"]))])
        self.assertFalse([b for b in card["buttons"] if b.get("confirm")], "no question is left to the client")
        self.assertLessEqual(card["expires_at"] / 1000 - asked["ts"], acc.CONFIRM_TTL_S)
        self.assertEqual({k: asked[k] for k in ("worker", "room", "owner", "key", "card", "event")},
                         {"worker": WID, "room": WDM, "owner": OWNER, "key": acc.signins.account_digest(ACCT_A),
                          "card": eid, "event": out["event_id"]})

    def test_a_use_tap_the_client_marked_confirmed_still_only_asks(self):
        _, eid = self.card()
        entry = acc.issued_cards.live(self.ws, eid)
        entry["offers"][self.USE] += ":" + ac.CONFIRMED
        with mock.patch.object(acc.issued_cards, "live", lambda ws, event, now=None: entry if event == eid else None):
            rc, out = self.tap(self.USE, eid)
        self.assertEqual((out["status"], self.on()), ("asked", "bob@work.io"))

    def test_a_use_tap_delivered_twice_asks_once(self):
        _, eid = self.card()
        self.tap(self.USE, eid, source_message_id="$same")
        before = len(self.fake.calls)
        rc, out = self.tap(self.USE, eid, source_message_id="$same")
        self.assertEqual((out["say"], len(self.fake.calls), self.on()), (acc.WORKER_ASKED, before, "bob@work.io"))

    def test_the_confirm_tap_switches_once_and_a_second_tap_on_it_does_nothing(self):
        _, event, _ = self.ask()
        rc, out = self.answer(acc.CONFIRM_WORDS, event)
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertEqual(self.on(), "alice@example.com")
        self.assertTrue(acc.signins.signin_moves.approved(self.ws, "bob@work.io", "alice@example.com", "Acme"),
                        "the words were on the card he confirmed")
        self.assertEqual(self.fake.calls[-1][3], WDM, "its outcome is told in the worker's DM")
        self.assertEqual(self.fake.cards()[-1]["id"], acc.WORKER_CARD_ID)
        self.assertEqual(self.open_asks(), {})
        self.sign_in(ACCT_B, OAUTH_B)                                      # back on B: a replay would switch again
        rc, out = self.answer(acc.CONFIRM_WORDS, event)
        self.assertEqual((rc, out), (2, {"status": "refused", "say": acc.WORKER_NOT_OPEN}))
        self.assertEqual(self.on(), "bob@work.io")

    def test_cancel_changes_nothing_and_closes_the_confirmation(self):
        _, event, _ = self.ask()
        rc, out = self.answer(acc.KEEP_WORDS, event)
        self.assertEqual((rc, out["say"]), (0, acc.WORKER_KEPT), out)
        self.assertEqual((self.on(), self.open_asks()), ("bob@work.io", {}))
        self.assertEqual((self.fake.cards()[-1]["id"], self.fake.cards()[-1]["state"]), (acc.WORKER_CONFIRM_ID, "expired"))
        rc, out = self.answer(acc.CONFIRM_WORDS, event)
        self.assertNotEqual(out["status"], "done", out)
        self.assertEqual(self.on(), "bob@work.io")

    def test_a_confirmation_older_than_its_time_is_refused(self):
        _, event, _ = self.ask()
        self.rewrite_ask(WID, ts=self.open_asks()[WID]["ts"] - acc.CONFIRM_TTL_S - 1)
        rc, out = self.answer(acc.CONFIRM_WORDS, event)
        self.assertEqual((rc, out), (2, {"status": "refused", "say": acc.WORKER_NOT_OPEN}))
        self.assertEqual((self.on(), self.open_asks()), ("bob@work.io", {}))
        want = {"nonce": "ab" * 8, "worker": WID, "room": WDM, "owner": OWNER, "event": "$e"}
        for age, key in ((acc.CONFIRM_TTL_S - 1, "k"), (acc.CONFIRM_TTL_S, ""), (-1, "")):
            acc.stage_confirm(self.ws, dict(want, key="k", ts=1000.0))
            self.assertEqual(acc.take_confirm(self.ws, want, 1000.0 + age), (key, {}), age)

    def test_a_nonce_issued_in_another_workers_dm_is_refused(self):
        _, event, nonce = self.ask()
        _, event2, _ = self.ask(WDM2)
        rc, out = self.answer(acc.CONFIRM_WORDS, event, room=WDM2)
        self.assertNotIn(out["status"], ("done", "say"), out)
        entry = acc.issued_cards.live(self.ws, event2)                     # worker 2's card made to carry worker 1's nonce
        entry["offers"][acc.CONFIRM_WORDS] = ac.reply(acc.KIND, acc.TARGET, "switch-confirm." + nonce)
        with mock.patch.object(acc.issued_cards, "live", lambda ws, e, now=None: entry if e == event2 else None):
            rc, out = self.answer(acc.CONFIRM_WORDS, event2, room=WDM2)
        self.assertEqual((rc, out), (2, {"status": "refused", "say": acc.WORKER_NOT_OPEN}))
        self.assertEqual(self.on(), "bob@work.io")
        self.assertEqual(sorted(self.open_asks()), [WID, WID2], "neither confirmation was taken by it")

    def test_a_nonce_is_good_only_for_the_room_owner_and_card_it_was_issued_for(self):
        for field, other in (("room", WDM2), ("owner", "@mallory:s.space"), ("event", "$another")):
            with self.subTest(field):
                _, event, nonce = self.ask()
                rec = self.open_asks()[WID]
                want = {k: rec[k] for k in ("nonce", "worker", "room", "owner", "event")}
                self.assertEqual(acc.take_confirm(self.ws, dict(want, **{field: other}), rec["ts"]), ("", {}))
                rc, out = self.answer(acc.CONFIRM_WORDS, event)            # a nonce presented wrongly is closed
                self.assertEqual((out["status"], self.on()), ("refused", "bob@work.io"))

    def test_a_nonce_issued_for_another_account_is_refused(self):
        _, event, _ = self.ask()
        self.rewrite_ask(WID, key=acc.signins.account_digest(ACCT_B))
        rc, out = self.answer(acc.CONFIRM_WORDS, event)
        self.assertEqual((rc, out), (2, {"status": "refused", "say": acc.WORKER_NOT_OPEN}))
        self.assertEqual(self.on(), "bob@work.io")

    def test_nothing_but_the_owners_click_on_the_confirmation_in_this_dm_switches(self):
        _, event, nonce = self.ask()
        command = ac.reply(acc.KIND, acc.TARGET, "switch-confirm." + nonce)
        menu_click = json.dumps({"card_id": acc.WORKER_CARD_ID, "action": acc.CONFIRM_WORDS})
        for name, words, kw in (("a room", acc.CONFIRM_WORDS, {"kind": "group", "room": ROOM}),
                                ("another sender", acc.CONFIRM_WORDS, {"user": "@mallory:s.space"}),
                                ("a guest", acc.CONFIRM_WORDS, {"user": "@guest:s.space", "tier": "guest"}),
                                ("the core's DM", acc.CONFIRM_WORDS, {"room": DM}),
                                ("the button's words typed", acc.CONFIRM_WORDS, {"card_click": ""}),
                                ("the command typed", command, {"card_click": ""}),
                                ("the command typed outside the card", command, {"card_click": "", "reply_to_event": ""}),
                                ("another card's click", acc.CONFIRM_WORDS, {"card_click": menu_click}),
                                ("another event", acc.CONFIRM_WORDS, {"reply_to_event": "$nothing"})):
            with self.subTest(name):
                rc, out = self.answer(words, event, **kw)
                self.assertNotIn(out["status"], ("done", "say", "asked"), out)
                self.assertEqual(self.on(), "bob@work.io", name)
        rc, out = self.answer(acc.CONFIRM_WORDS, event)                    # none of them closed it: the owner's tap acts
        self.assertEqual((out["status"], self.on()), ("done", "alice@example.com"))

    def test_a_newer_card_closes_an_open_confirmation(self):
        _, event, _ = self.ask()
        self.card()                                                        # the account card asked for again
        self.assertEqual(self.open_asks(), {})
        rc, out = self.answer(acc.CONFIRM_WORDS, event)
        self.assertEqual((rc, out), (2, {"status": "refused", "say": acc.WORKER_NOT_OPEN}))
        self.assertEqual(self.on(), "bob@work.io")

    def test_a_second_ask_replaces_the_first_confirmation(self):
        _, eid = self.card()
        first = self.tap(self.USE, eid)[1]["event_id"]
        second = self.tap(self.USE, eid)[1]["event_id"]
        self.assertNotEqual(first, second)
        rc, out = self.answer(acc.CONFIRM_WORDS, first)
        self.assertNotEqual(out["status"], "done", out)
        self.assertEqual(self.on(), "bob@work.io")

    def test_a_confirmation_that_could_not_be_shown_is_not_left_open(self):
        _, eid = self.card()
        with mock.patch.object(acc, "_post", lambda *a, **k: {"status": "failed", "why": "no connection"}):
            rc, out = self.tap(self.USE, eid)
        self.assertEqual((rc, out["status"], out["say"]), (1, "failed", acc.WORKER_NOT_ASKED))
        self.assertEqual((self.open_asks(), self.on()), ({}, "bob@work.io"))

    def test_a_use_of_a_sign_in_the_tapped_card_did_not_offer_asks_nothing(self):
        _, eid = self.card()
        with mock.patch.object(acc, "offered_keys", lambda ws, event: []):
            rc, out = self.tap(self.USE, eid)
        self.assertEqual((rc, out, self.open_asks()), (2, {"status": "refused", "say": acc.GONE}, {}))

    def test_a_confirmation_whose_record_cannot_be_kept_is_never_open(self):
        _, eid = self.card()
        with mock.patch.object(acc, "stage_confirm", side_effect=OSError("read-only")), \
                mock.patch.object(acc, "void_confirm", side_effect=OSError("read-only")):
            rc, out = self.tap(self.USE, eid)
        self.assertEqual((rc, out["status"], out["say"]), (1, "failed", acc.WORKER_NOT_ASKED))
        self.assertEqual((self.open_asks(), self.on()), ({}, "bob@work.io"))
        self.assertFalse(acc.bind_confirm(self.ws, WID, "ab" * 8, "$e"), "no open confirmation to bind a card to")

    def test_a_card_is_not_posted_when_an_open_confirmation_cannot_be_closed(self):
        _, event, _ = self.ask()
        before = len(self.fake.calls)
        with mock.patch.object(acc, "void_confirm", side_effect=OSError("read-only")):
            rc, out = self.run_w(["post", "--room", WDM])
        self.assertEqual((rc, out["status"], len(self.fake.calls)), (1, "failed", before), out)

    def test_a_confirmation_is_refused_once_the_worker_no_longer_shares_the_folder(self):
        for shares in (None, False):
            with self.subTest(shares=shares):
                self.shares = True
                _, event, _ = self.ask()
                self.shares, before = shares, len(self.fake.calls)
                rc, out = self.answer(acc.CONFIRM_WORDS, event)
                self.assertEqual((rc, out), (2, {"status": "refused", "say": acc.GONE}))
                self.assertEqual((self.on(), len(self.fake.calls)), ("bob@work.io", before))


class WorkerUnresolved(WorkerBase):
    """A tap on a worker's card whose worker cannot be told is refused in plain words: it never switches and
    is never answered by the core's path or with the core's card."""

    UNKNOWN = (2, {"status": "refused", "say": acc.WORKER_UNKNOWN})

    def refused(self, patches, want):
        """A "Use" tap, then a confirm tap, each under `patches`: both refused as `want`, nothing posted or switched."""
        _, eid = self.card()
        _, event, _ = self.ask()
        before = len(self.fake.calls)
        for name, tap in (("use", lambda: self.tap(self.USE, eid)),
                          ("confirm", lambda: self.answer(acc.CONFIRM_WORDS, event))):
            with self.subTest(name), contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                self.assertEqual(tap(), want)
            self.assertEqual((self.on(), len(self.fake.calls)), ("bob@work.io", before), name)
        return event

    def test_a_lookup_that_fails_refuses_the_tap(self):
        self.refused([mock.patch.object(connections, "read_rows", side_effect=RuntimeError("unread"))], self.UNKNOWN)

    def test_a_lookup_that_finds_no_worker_refuses_the_tap(self):
        self.refused([mock.patch.object(connections, "read_rows", lambda ws=None: [CORE])], self.UNKNOWN)

    def test_a_dm_two_workers_claim_refuses_the_tap(self):
        self.refused([mock.patch.object(connections, "owner_dm", lambda row, ws=None: WDM if row.get("worker") else DM)],
                     self.UNKNOWN)

    def test_a_worker_with_no_connection_of_its_own_refuses_the_tap(self):
        self.refused([mock.patch.object(connections, "worker_identities", lambda w, ws=None: [])], self.UNKNOWN)

    def test_a_card_posted_on_another_connection_refuses_the_tap(self):
        moved = dict(WROW, instance="s-space-cccccccc")
        self.refused([mock.patch.object(connections, "worker_identities", lambda w, ws=None: [moved])], self.UNKNOWN)

    def test_the_cores_own_row_never_answers_a_workers_card(self):
        _, event, _ = self.ask()
        path = self.ws / f"wtask-{next(TASKS)}.txt"
        click = json.dumps({"card_id": acc.WORKER_CONFIRM_ID, "action": acc.CONFIRM_WORDS})
        path.write_text(task(acc.CONFIRM_WORDS, room=WDM, reply_to_event=event, card_click=click))
        before, out = len(self.fake.calls), io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = acc.main(["--workspace", str(self.ws), "reply", "--task-file", str(path)], core=CORE,
                          popen=self.launch, run=self.claude_run, execute=lambda *a, **k: self.fake.execute(*a, **k))
        self.outputs.append(out.getvalue())
        self.assertEqual((rc, json.loads(out.getvalue())), self.UNKNOWN)
        self.assertEqual((self.on(), len(self.fake.calls)), ("bob@work.io", before))

    def test_an_unreadable_ledger_refuses_the_tap_and_is_never_read_as_nothing_open(self):
        path = self.ws.joinpath(*acc.ISSUED)

        class Unreadable:
            def __enter__(inner):
                inner.kept = path.read_text()
                path.write_text("{ not json")

            def __exit__(inner, *exc):
                path.write_text(inner.kept)

        event = self.refused([Unreadable()], (2, {"status": "refused", "say": acc.WORKER_UNREAD}))
        self.assertIn(WID, self.open_asks(), "the open confirmation was not dropped by the unreadable read")
        path.write_text(json.dumps({"cards": {}, "confirms": []}))
        with self.assertRaises(OSError):
            acc.take_confirm(self.ws, {"nonce": "ab" * 8, "worker": WID, "room": WDM, "owner": OWNER, "event": event}, 0)
        before = len(self.fake.calls)
        rc, out = self.run_w(["post", "--room", WDM])
        self.assertEqual((rc, out["status"], len(self.fake.calls)), (1, "failed", before), out)

    def test_no_card_is_posted_when_whose_dm_it_is_cannot_be_told(self):
        before = len(self.fake.calls)
        with mock.patch.object(connections, "read_rows", side_effect=RuntimeError("unread")):
            rc, out = self.run_w(["post", "--room", WDM])
        self.assertEqual((rc, out, len(self.fake.calls)),
                         (1, {"status": "failed", "why": "whose DM that room is cannot be told"}, before))

    def test_a_workers_tap_never_reaches_the_cores_own_handlers(self):
        _, event, _ = self.ask()
        before = len(self.fake.calls)
        for verb in (acc.ADD, acc.KEY_ADD):
            with self.subTest(verb), mock.patch.object(acc, "worker_tap", lambda *a, **k: (None, verb, {})), \
                    mock.patch.object(acc, "add_reply", side_effect=AssertionError("the core's add ran")), \
                    mock.patch.object(acc, "key_reply", side_effect=AssertionError("the core's key box ran")):
                self.assertEqual(self.answer(acc.CONFIRM_WORDS, event), (2, {"status": "refused", "say": acc.GONE}))
        self.assertEqual((self.on(), len(self.fake.calls)), ("bob@work.io", before))

    def test_a_stale_tap_gets_no_card_of_the_cores_when_the_worker_cannot_be_told(self):
        _, first = self.card()
        self.sign_in(ACCT_A, OAUTH_A)
        self.card()
        before = len(self.fake.calls)
        with mock.patch.object(connections, "read_rows", lambda ws=None: [CORE]):
            self.assertEqual(self.tap(self.USE, first), self.UNKNOWN)
        self.assertEqual(len(self.fake.calls), before)


class SelfRunClaudeRefresh(SelfRunBase):
    """A token new to a saved account (a rotated refresh, a write-back, a sign-in elsewhere) is never kept
    without the owner's Replace, and recovery says success only when both stores read back."""

    def setUp(self):
        super().setUp()
        self.sg = acc.signins
        self.both_saved()
        self.ka, self.kb = self.sg.account_digest(ACCT_A), self.sg.account_digest(ACCT_B)

    def saved_token(self, key):
        return json.loads(self.item(self.sg.SAVED_SERVICE, key))["accessToken"]

    def put_token(self, oauth):
        self.put_raw(json.dumps({"claudeAiOauth": oauth, **MCP}))

    def rotated(self, oauth, secret, expires):
        return dict(oauth, accessToken=secret, refreshToken=secret + "-r", expiresAt=expires)

    def test_a_rotated_refresh_is_never_kept_without_the_owners_replace(self):
        self.put_token(self.rotated(OAUTH_B, SECRET_B + "-2", 50))       # later expiry, no switch since
        self.post()
        card = self.fake.cards()[-1]
        self.assertIn("isn't saved", card["text"])
        self.assertEqual(self.saved_token(self.kb), SECRET_B)
        rc, out = self.tap(acc.REPLACE_WORDS, event=f"$card{len(self.fake.calls)}", source_message_id="$t2")
        self.assertEqual((rc, out["say"]), (0, "Saved the sign-in in use as bob@work.io's."))
        self.assertEqual(self.saved_token(self.kb), SECRET_B + "-2")

    def test_a_write_back_after_the_switch_into_the_account_is_never_taken_for_its_refresh(self):
        self.tap("Use alice@example.com · Acme", event="$card2")         # B -> A
        self.put_token(self.rotated(OAUTH_B, SECRET_B + "-late", 99))     # B's session writes back, later expiry
        with mock.patch.object(self.sg.time, "time", return_value=time.time() + 601):
            self.post()
        self.assertIn("This sign-in isn't saved yet", self.fake.cards()[-1]["text"])
        self.assertEqual(self.saved_token(self.ka), SECRET_A)
        self.put_token(OAUTH_A)                                           # A's own copy back in place
        self.post()
        self.put_token(self.rotated(OAUTH_A, SECRET_A + "-2", 99))       # A rotated: still a switch after its copy
        self.assertIn("isn't saved", self.sg.save_current(self.ws, self.cdir)["note"])
        self.assertEqual(self.saved_token(self.ka), SECRET_A)

    def test_a_settings_write_in_place_is_success_only_when_the_keychain_holds_the_new_sign_in(self):
        import local_record
        real = local_record.write_text_whole

        def renamed_then_failed_and_item_moved(path, text):
            real(path, text)
            if Path(path).name == ".claude.json":
                self.put_token(dict(OAUTH_B, accessToken=SECRET_B + "-wb", refreshToken=SECRET_B + "-wb-r"))
                raise OSError("directory sync failed")
        with mock.patch.object(local_record, "write_text_whole", renamed_then_failed_and_item_moved):
            ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertFalse(ok)
        self.assertEqual(words, "Couldn't switch to alice@example.com · Acme: the folder's settings could not be "
                                "updated (OSError). The folder's settings name alice@example.com · Acme, but I couldn't "
                                "confirm its sign-in in the Keychain; ask me for the account card to check.")

    def test_a_restore_not_read_back_is_not_called_nothing_changed(self):
        with mock.patch.object(self.sg, "_put_identity", side_effect=OSError("disk")), \
                mock.patch.object(self.sg, "_holds", return_value=False):
            ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertFalse(ok)
        self.assertNotIn("Nothing changed", words)
        self.assertIn("I couldn't confirm the previous sign-in is back in the Keychain", words)
        self.assertTrue(self.sg._holds(self.service, OAUTH_B))
        self.assertFalse(self.sg._holds(self.service, None))
        with mock.patch.object(self.sg, "_read", side_effect=self.sg.KeychainError("x")):
            self.assertFalse(self.sg._holds(self.service, OAUTH_B))

    def test_the_replace_confirm_covers_a_refresh_and_warns_after_a_switch(self):
        self.put_token(dict(OAUTH_B, accessToken=SECRET_B + "-n", refreshToken=SECRET_B + "-n-r"))
        self.post()
        replace = next(b for b in self.fake.cards()[-1]["buttons"] if b["label"] == acc.REPLACE_WORDS)
        self.assertEqual(replace["confirm"], "Keep this as the saved sign-in for bob@work.io? I can't tell whose it is: "
                                             "choose this only if you signed in to bob@work.io again or it was "
                                             "refreshed, not if you just switched away from another account.")


_REAL_TOKEN_POST = acc.signins._token_post


class SelfRunClaudeHealth(SelfRunBase):
    """A saved sign-in goes into the folder only once it is known to work: an expired one is refreshed
    first, and one refused or not answered for is never switched to."""

    def setUp(self):
        super().setUp()
        self.sg = acc.signins
        self.both_saved()                                                 # on B, A saved
        self.ka, self.kb = self.sg.account_digest(ACCT_A), self.sg.account_digest(ACCT_B)
        items = self.items()
        for i in items:                                                   # A's saved copy has expired
            if i["s"] == self.sg.SAVED_SERVICE and i["a"] == self.ka:
                i["p"] = json.dumps(dict(json.loads(i["p"]), expiresAt=1000), separators=(",", ":"), sort_keys=True)
        self.keychain.write_text(json.dumps(items))
        self.before = (self.item(self.service), self.identity())

    def answer(self, status=None, body=None, error=None):
        def post(raw):
            self.token_posts.append(json.loads(raw))
            if error is not None:
                raise error
            return status, json.dumps(body).encode() if body is not None else b""
        return mock.patch.object(self.sg, "_token_post", side_effect=post)

    def unchanged(self):
        self.assertEqual((self.item(self.service), self.identity()), self.before, "the live sign-in was touched")

    def test_an_expired_sign_in_whose_refresh_is_refused_is_not_switched_to(self):
        with self.answer(400, {"error": "invalid_grant"}):
            ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertFalse(ok)
        self.assertEqual(words, "alice@example.com · Acme's saved sign-in has expired, so I kept the account in use. "
                                "Tap \"Add account\" to sign alice@example.com · Acme in again.")
        self.assertEqual([p["refresh_token"] for p in self.token_posts], [SECRET_A + "-r"])
        self.unchanged()

    def test_a_refusal_that_is_not_the_endpoints_verdict_on_the_token_is_not_called_expired(self):
        for name, kw in (("waf 403", {"status": 403}), ("bare 400", {"status": 400}),
                         ("other error", {"status": 401, "body": {"error": "invalid_client"}})):
            with self.subTest(case=name), self.answer(**kw):
                ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
                self.assertFalse(ok)
                self.assertTrue(words.startswith("I couldn't check that alice@example.com · Acme's saved sign-in "
                                                 "still works (HTTP "), words)
                self.unchanged()

    def owner_logged_in_again_as_a(self):
        """The owner signs the folder in to A from the terminal: a token no saved copy knows."""
        self.sign_in(ACCT_A, dict(OAUTH_A, accessToken=SECRET_A + "-new", refreshToken=SECRET_A + "-new-r"))
        self.before = (self.item(self.service), self.identity())

    def test_use_of_the_account_the_folder_is_already_on_is_not_refused_for_a_dead_saved_copy(self):
        self.owner_logged_in_again_as_a()
        with self.answer(400, {"error": "invalid_grant"}):
            ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertIsNone(ok)
        self.assertEqual(words, "You're already on alice@example.com · Acme. The sign-in in use isn't saved yet: "
                                "tap \"Replace saved sign-in\" to keep it as alice@example.com · Acme's.")
        self.unchanged()

    def test_use_of_the_account_already_on_never_writes_a_still_valid_saved_copy_over_the_one_in_use(self):
        self.owner_logged_in_again_as_a()
        saved = self.item(self.sg.SAVED_SERVICE, self.ka)
        for name, kw in (("saved copy works", {"status": 200, "body": {"access_token": SECRET_A + "-fresh",
                                                                     "refresh_token": SECRET_A + "-fresh-r",
                                                                     "expires_in": 28800}}),
                         ("no answer", {"status": 503})):
            with self.subTest(case=name), self.answer(**kw):
                ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
                self.assertIsNone(ok)
                self.assertTrue(words.startswith("You're already on alice@example.com · Acme. The sign-in in use "
                                                 "isn't saved yet"), words)
                self.unchanged()
                self.assertEqual(json.loads(self.item(self.service))["claudeAiOauth"]["accessToken"], SECRET_A + "-new")
                self.assertEqual(self.item(self.sg.SAVED_SERVICE, self.ka), saved)   # only Replace saves it
                self.assertEqual(self.token_posts, [])

    def saved_copy_shapes(self):
        """(name, a patch making A's saved copy that shape): gone, not a sign-in, or not readable at all."""
        real = self.sg._read

        def shaped(value):
            def read(service, account=""):
                if (service, account) != (self.sg.SAVED_SERVICE, self.ka):
                    return real(service, account)
                if isinstance(value, Exception):
                    raise value
                return value
            return mock.patch.object(self.sg, "_read", read)
        return (("missing", shaped(None)), ("malformed", shaped("{not json")),
                ("unreadable", shaped(self.sg.KeychainError("security exited 51"))))

    def test_use_of_the_account_already_on_needs_no_readable_saved_copy_when_its_sign_in_is_unsaved(self):
        self.owner_logged_in_again_as_a()
        for name, patch in self.saved_copy_shapes():
            with self.subTest(case=name), patch:
                ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
                self.assertIsNone(ok, words)
                self.assertEqual(words, self.sg.IN_USE_UNSAVED.format(label="alice@example.com · Acme"))
                self.unchanged()
                self.assertEqual(self.token_posts, [])

    def test_use_of_the_account_already_on_needs_no_readable_saved_copy_when_the_index_knows_its_sign_in(self):
        self.sign_in(ACCT_A, OAUTH_A)                                      # on A, by the sign-in A was saved with
        self.before = (self.item(self.service), self.identity())
        for name, patch in self.saved_copy_shapes():
            with self.subTest(case=name), patch, mock.patch.object(self.sg, "_write") as write:
                if name == "missing":
                    write.side_effect = self.sg.KeychainError("it did not read back")
                ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
                self.assertEqual((ok, words), (None, "Already using alice@example.com · Acme — nothing to change."))
                self.unchanged()
                self.assertEqual(write.call_count, 0 if name == "unreadable" else 1)   # saved again when it can be

    def test_a_dead_saved_copy_still_fails_use_of_another_account_or_an_unreadable_sign_in_in_use(self):
        real = self.sg._read
        for name, patch in self.saved_copy_shapes():                       # on B: A's copy is needed
            with self.subTest(case=name), patch:
                ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
                self.assertEqual((ok, words), (False, "Couldn't switch to alice@example.com · Acme: its saved "
                                                      "sign-in could not be read. Nothing changed."))
                self.unchanged()
        self.sign_in(ACCT_A, OAUTH_A)

        def nothing_readable(service, account=""):
            if service == self.sg.SAVED_SERVICE or service == self.service:
                raise self.sg.KeychainError("x")
            return real(service, account)
        with mock.patch.object(self.sg, "_read", nothing_readable):
            self.assertIs(self.sg.switch(self.ws, self.cdir, self.ka)[0], False)

    def refused_for_every_saved_copy_shape(self):
        self.before = (self.item(self.service), self.identity())
        for name, patch in self.saved_copy_shapes():
            with self.subTest(case=name), patch, mock.patch.object(self.sg, "_write") as write:
                ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
                self.assertEqual((ok, words), (False, "Couldn't switch to alice@example.com · Acme: its saved "
                                                      "sign-in could not be read. Nothing changed."))
                self.unchanged()
                self.assertEqual(write.call_count, 0)

    def test_a_dead_saved_copy_still_fails_use_from_another_account_whose_sign_in_is_unsaved(self):
        self.sign_in(ACCT_B, dict(OAUTH_B, accessToken=SECRET_B + "-new", refreshToken=SECRET_B + "-new-r"))
        self.refused_for_every_saved_copy_shape()

    def test_a_dead_saved_copy_still_fails_use_when_the_sign_in_in_use_is_saved_as_another_accounts(self):
        self.sign_in(ACCT_A, OAUTH_B)                                      # the record says A, the sign-in is B's
        self.refused_for_every_saved_copy_shape()

    def test_a_folder_record_without_a_sign_in_still_answers_expired_for_a_refused_saved_copy(self):
        self.sign_in(ACCT_A, OAUTH_A)                                      # on A by its settings...
        items = [dict(i, p=json.dumps(MCP)) if i["s"] == self.service else i for i in self.items()]
        self.keychain.write_text(json.dumps(items))                        # ...its record holding no sign-in
        self.before = (self.item(self.service), self.identity())
        with self.answer(400, {"error": "invalid_grant"}):
            ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertFalse(ok)
        self.assertEqual(words, self.sg.EXPIRED.format(label="alice@example.com · Acme"))
        self.unchanged()

    def test_a_use_tap_whose_fresh_card_cannot_be_posted_does_not_point_at_a_replace_button(self):
        self.owner_logged_in_again_as_a()
        with mock.patch.object(acc, "fresh_card", return_value={"why": "send_failed"}):
            rc, out = self.tap("Use alice@example.com · Acme", event="$card2", source_message_id="$t9")
        self.assertEqual((rc, out), (0, {"status": "say", "card_why": "send_failed", "say":
                                         "You're already on alice@example.com · Acme. Nothing changed. Open the "
                                         "account card again to see what you can do with its sign-in."}))
        self.assertNotIn("Replace saved sign-in", out["say"])
        self.unchanged()

    def test_a_tap_on_use_after_a_terminal_login_offers_replace_instead_of_looping_to_add(self):
        self.owner_logged_in_again_as_a()
        with self.answer(400, {"error": "invalid_grant"}):
            rc, out = self.tap("Use alice@example.com · Acme", event="$card2", source_message_id="$t9")
        self.assertEqual((rc, out["status"]), (0, "say"), out)
        self.assertTrue(out["say"].startswith("You're already on alice@example.com · Acme."), out)
        self.assertNotIn("Add account", out["say"])
        card = self.fake.cards()[-1]
        self.assertEqual(card["text"].split(" ")[:4], ["You're", "already", "on", "alice@example.com"])
        self.assertIn(acc.REPLACE_WORDS, [b.get("label") for b in card.get("buttons", [])])
        self.unchanged()
        rc, out = self.tap(acc.REPLACE_WORDS, event=f"$card{len(self.fake.calls)}", source_message_id="$t10")
        self.assertEqual(out["status"], "done", out)
        self.assertEqual(json.loads(self.item(self.sg.SAVED_SERVICE, self.ka))["accessToken"], SECRET_A + "-new")

    def test_an_expired_sign_in_that_refreshes_is_switched_to_and_its_saved_copy_renewed(self):
        fresh = {"access_token": SECRET_A + "-fresh", "refresh_token": SECRET_A + "-fresh-r", "expires_in": 28800}
        with self.answer(200, fresh):
            ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertTrue(ok, words)
        self.assertEqual(self.token_posts[0]["grant_type"], "refresh_token")
        saved = json.loads(self.item(self.sg.SAVED_SERVICE, self.ka))
        self.assertEqual((saved["accessToken"], saved["refreshToken"]), (SECRET_A + "-fresh", SECRET_A + "-fresh-r"))
        self.assertGreater(saved["expiresAt"], time.time() * 1000)
        self.assertEqual(saved["scopes"], OAUTH_A["scopes"])
        self.assertEqual(self.live_oauth(), saved)
        self.assertEqual(self.identity(), ACCT_A)
        self.assertEqual(self.sg.save_current(self.ws, self.cdir)["current"], self.ka, "the renewed token is known")

    def test_no_answer_or_an_unclear_one_is_not_taken_as_working(self):
        import urllib.error
        for name, kw in (("network", {"error": urllib.error.URLError("offline")}),
                         ("timeout", {"error": TimeoutError()}),
                         ("server", {"status": 503}),
                         ("garbled", {"status": 200, "body": {"token_type": "bearer"}})):
            with self.subTest(case=name), self.answer(**kw):
                ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
                self.assertFalse(ok)
                self.assertTrue(words.startswith("I couldn't check that alice@example.com · Acme's saved sign-in "
                                                 "still works ("), words)
                self.unchanged()
                self.assertEqual(json.loads(self.item(self.sg.SAVED_SERVICE, self.ka))["accessToken"], SECRET_A)

    def test_the_unsaved_note_names_the_account_being_left_not_the_one_switched_to(self):
        with self.answer(200, {"access_token": SECRET_A + "-fresh", "expires_in": 28800}):
            self.assertTrue(self.sg.switch(self.ws, self.cdir, self.ka)[0])       # B -> A
        late = {"claudeAiOauth": dict(OAUTH_B, accessToken=SECRET_B + "-wb", refreshToken=SECRET_B + "-wb-r"), **MCP}
        items = [dict(i, p=json.dumps(late)) if i["s"] == self.service else i for i in self.items()]
        self.keychain.write_text(json.dumps(items))                                # a B session wrote its token back
        ok, words = self.sg.switch(self.ws, self.cdir, self.kb)                    # the folder still names A; -> B
        self.assertTrue(ok, words)
        self.assertIn("going back to alice@example.com · Acme may need a new sign-in", words)
        self.assertNotIn("going back to bob@work.io", words)

    def test_a_renewal_without_a_future_expiry_is_not_taken_as_working(self):
        for name, extra in (("missing", {}), ("zero", {"expires_in": 0}), ("negative", {"expires_in": -5}),
                            ("not a number", {"expires_in": "28800"}), ("infinite", {"expires_in": float("inf")}),
                            ("under a millisecond", {"expires_in": 0.0004}), ("five minutes", {"expires_in": 300})):
            with self.subTest(case=name), self.answer(200, {"access_token": SECRET_A + "-fresh", **extra}):
                ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
                self.assertFalse(ok)
                self.assertIn("(an answer with no expiry)", words)
                self.unchanged()

    def test_the_renewed_sign_in_stays_known_after_the_switch(self):
        fresh = {"access_token": SECRET_A + "-fresh", "refresh_token": SECRET_A + "-fresh-r", "expires_in": 28800}
        with self.answer(200, fresh):
            self.assertTrue(self.sg.switch(self.ws, self.cdir, self.ka)[0])
        fps = self.sg._index(self.ws)[self.ka]["fps"]
        self.assertIn(self.sg._fp(self.live_oauth()), fps, "the final index write dropped the renewed fingerprint")
        got = self.sg.save_current(self.ws, self.cdir)
        self.assertEqual((got["current"], got["replace"], got["note"]), (self.ka, "", ""))

    def test_a_renewed_sign_in_that_cannot_be_saved_back_is_still_switched_to(self):
        real = self.sg._keep

        def keep(ws, accounts, key, acct, oauth, **kw):
            if oauth["accessToken"] == SECRET_A + "-fresh":
                raise self.sg.KeychainError("x")
            return real(ws, accounts, key, acct, oauth, **kw)
        with self.answer(200, {"access_token": SECRET_A + "-fresh", "expires_in": 28800}), \
                mock.patch.object(self.sg, "_keep", side_effect=keep):
            ok, words = self.sg.switch(self.ws, self.cdir, self.ka)
        self.assertTrue(ok, words)
        self.assertEqual(self.live_oauth()["accessToken"], SECRET_A + "-fresh")

    def test_the_token_request_posts_to_the_endpoint_and_returns_a_refusals_status(self):
        import urllib.error
        import urllib.request
        sent = []

        class Answer:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                return b'{"ok":1}'

        def opened(req, timeout):
            sent.append((req.full_url, req.get_method(), req.data, timeout, req.get_header("User-agent")))
            return Answer()
        with mock.patch.object(urllib.request, "urlopen", opened):
            self.assertEqual(_REAL_TOKEN_POST(b"{}"), (200, b'{"ok":1}'))
        self.assertEqual(sent, [(self.sg.TOKEN_URL, "POST", b"{}", self.sg.REFRESH_TIMEOUT_S, self.sg.USER_AGENT)])
        self.assertNotIn("urllib", self.sg.USER_AGENT.lower(), "the endpoint's edge refuses urllib's agent")
        refused = urllib.error.HTTPError(self.sg.TOKEN_URL, 400, "Bad Request", {}, None)
        with mock.patch.object(urllib.request, "urlopen", side_effect=refused):
            self.assertEqual(_REAL_TOKEN_POST(b"{}"), (400, b""))
        grant = urllib.error.HTTPError(self.sg.TOKEN_URL, 400, "Bad Request", {}, io.BytesIO(b'{"error":"invalid_grant"}'))
        with mock.patch.object(urllib.request, "urlopen", side_effect=grant):
            self.assertEqual(_REAL_TOKEN_POST(b"{}"), (400, b'{"error":"invalid_grant"}'))
        unreadable = urllib.error.HTTPError(self.sg.TOKEN_URL, 403, "Forbidden", {}, None)
        with mock.patch.object(urllib.request, "urlopen", side_effect=unreadable), \
                mock.patch.object(unreadable, "read", side_effect=OSError("reset")):
            self.assertEqual(_REAL_TOKEN_POST(b"{}"), (403, b""))


class Identity(unittest.TestCase):
    def test_key_and_label_follow_the_desktop_rule(self):
        self.assertEqual(acc.identity(A), (key_of("acct-a"), "alice@example.com"))
        no_id = json.dumps({"tokens": {"id_token": jwt({"sub": "user-1", "email": "x@y.z"})}})
        self.assertEqual(acc.identity(no_id), (key_of("x@y.z"), "x@y.z"))
        no_email = json.dumps({"tokens": {"account_id": "ws-1", "id_token": jwt({"sub": "user-1"})}})
        self.assertEqual(acc.identity(no_email)[0], key_of("ws-1|user-1"))
        # Two people in one ChatGPT workspace are two accounts: keyed by the workspace alone one copy replaced the other.
        same_ws = [auth(e, "team", "ws-shared", "s") for e in ("p@x.io", "q@x.io")]
        self.assertNotEqual(acc.identity(same_ws[0])[0], acc.identity(same_ws[1])[0])
        self.assertEqual(acc.identity(same_ws[0])[0], key_of("ws-shared|p@x.io"))
        for bad in ("", "{", json.dumps({"OPENAI_API_KEY": "sk"}), json.dumps({"tokens": {}})):
            self.assertIsNone(acc.identity(bad))

    def test_local_codex_homes_are_read_from_each_agents_conf(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".config" / "ag2-sparrow"
            for name, conf in (("a", "AGENT_ID=@a:s\nCODEX_HOME='/x/a home'\n"), ("b", "CODEX_HOME=\n"),
                               ("c", "MODEL=x\n"), ("d", "CODEX_HOME=relative\n")):
                (root / "agents" / name).mkdir(parents=True)
                (root / "agents" / name / "codex-local.conf").write_text(conf)
            (root / "codex-local.conf").write_text('CODEX_HOME="/x/top"\n')
            self.assertEqual(acc.local_codex_homes(Path(tmp)), [Path("/x/top"), Path("/x/a home")])
            self.assertEqual(acc.local_codex_homes(Path(tmp) / "none"), [])

    def test_masking(self):
        self.assertEqual(acc.masked_label("alice@example.com"), "alice@example.com")
        self.assertEqual(acc.masked_label("alice@example.com (plus)"), "alice@example.com")
        self.assertEqual(acc.masked_label("ChatGPT account (pro)"), "ChatGPT account (pro)")


_LOCK_TRY = "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_CREAT | os.O_WRONLY); fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)"


def _can_lock(path) -> bool:
    """Whether another process can take the desktop's move lock now, without waiting."""
    return subprocess.run([sys.executable, "-c", _LOCK_TRY, str(path)], stderr=subprocess.DEVNULL).returncode == 0


@contextlib.contextmanager
def _held_lock(home):
    """Another process holding the desktop's move lock, as a desktop launch moving the folder does."""
    path = Path(home) / "Library" / "Application Support" / ".space.ag2.desktop.lock"
    code = _LOCK_TRY + "; print('held', flush=True); sys.stdin.read()"
    child = subprocess.Popen([sys.executable, "-c", code, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        yield path
    finally:
        child.stdin.close()
        child.wait()


class SelfRunCoreStore(unittest.TestCase):
    """A core run from the user's own checkout (no SUTANDO_APP_SUPPORT, not under <app>/engine)
    finds the store the desktop keeps for it: accounts/codex-external/<16 hex of its real path>."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.checkout = self.tmp / "my-sutando"
        self.checkout.mkdir()
        self.data = self.tmp / "app-data"
        key = hashlib.sha256(os.path.realpath(str(self.checkout)).encode()).hexdigest()[:16]
        self.store = self.data / "accounts" / "codex-external" / key

    def test_the_self_run_cores_store_is_found_by_its_checkout(self):
        self.assertIsNone(acc.external_store_dir(self.checkout, self.data), "none until the desktop made it")
        self.store.mkdir(parents=True)
        self.assertEqual(acc.external_store_dir(self.checkout, self.data), self.store)

    def test_a_path_through_a_link_names_the_same_store(self):
        self.store.mkdir(parents=True)
        link = self.tmp / "link-to-checkout"
        link.symlink_to(self.checkout)
        self.assertEqual(acc.external_store_dir(link, self.data), self.store)

    def test_another_checkout_never_sees_this_ones_store(self):
        self.store.mkdir(parents=True)
        other = self.tmp / "other"
        other.mkdir()
        self.assertIsNone(acc.external_store_dir(other, self.data))

    def _engine_checkout(self):
        checkout = self.tmp / "engine" / "sutando"
        checkout.mkdir(parents=True)
        key = hashlib.sha256(os.path.realpath(str(checkout)).encode()).hexdigest()[:16]
        own = self.data / "accounts" / "codex-external" / key
        own.mkdir(parents=True)
        (self.tmp / "accounts" / "codex").mkdir(parents=True)
        return checkout, own

    def _folders(self, *, old=False, new=False, marker=False, copied=False):
        """A home with the desktop's data folders as asked; (home, renamed, older, rule for this home on macOS)."""
        import functools
        from ag2_sparrow.desktop_accounts import settled_app_data_dir
        home = self.tmp / "home"
        base = home / "Library" / "Application Support"
        renamed, older = base / "space.ag2.desktop", base / "space.ag2.app"
        base.mkdir(parents=True, exist_ok=True)
        for want, folder in ((new, renamed), (old, older)):
            if want:
                folder.mkdir(exist_ok=True)
        if marker:
            (base / ".space.ag2.desktop.ready").write_text("")
        if copied:
            (renamed / ".copied-from-space.ag2.app").write_text("x")
        return home, renamed, older, functools.partial(settled_app_data_dir, home=home, environ={}, platform="darwin")

    def _store_in(self, folder):
        key = hashlib.sha256(os.path.realpath(str(self.checkout)).encode()).hexdigest()[:16]
        store = folder / "accounts" / "codex-external" / key
        store.mkdir(parents=True)
        return store

    def test_the_desktop_folder_rule(self):
        cases = [  # (old, new, marker, copied) -> which folder the desktop uses
            ((True, False, False, False), "older"), ((False, True, False, False), "renamed"),
            ((False, False, False, False), "renamed"), ((True, True, False, False), "older"),
            ((True, True, True, False), "renamed"), ((True, True, False, True), "renamed")]
        for (old, new, marker, copied), want in cases:
            with self.subTest(old=old, new=new, marker=marker, copied=copied):
                import shutil
                shutil.rmtree(self.tmp / "home", ignore_errors=True)
                _, renamed, older, rule = self._folders(old=old, new=new, marker=marker, copied=copied)
                self.assertEqual(rule(), renamed if want == "renamed" else older)

    def test_both_folders_with_a_store_and_no_marker_use_the_older_one(self):
        _, renamed, older, rule = self._folders(old=True, new=True)
        self._store_in(renamed)
        mine = self._store_in(older)
        with mock.patch.object(acc, "settled_app_data_dir", side_effect=rule):
            self.assertEqual(acc.external_store_dir(self.checkout), mine, "the desktop is still on the older folder")

    def test_a_moved_desktop_never_offers_the_older_folders_store(self):
        _, renamed, older, rule = self._folders(old=True, new=True, marker=True)
        self._store_in(older)
        with mock.patch.object(acc, "settled_app_data_dir", side_effect=rule):
            self.assertIsNone(acc.external_store_dir(self.checkout), "the renamed folder has none")
            mine = self._store_in(renamed)
            self.assertEqual(acc.external_store_dir(self.checkout), mine)

    def test_a_leftover_staging_folder_alone_is_not_a_move(self):
        home, renamed, older, rule = self._folders(old=True, new=True, marker=True)
        mine = self._store_in(renamed)
        (home / "Library" / "Application Support" / ".space.ag2.desktop.migrating").mkdir()
        with mock.patch.dict(os.environ, {"SUTANDO_APP_SUPPORT": ""}), \
                mock.patch.object(acc, "settled_app_data_dir", side_effect=rule):
            self.assertEqual(acc.external_store_dir(self.checkout), mine)

    def test_the_desktops_move_lock_held_elsewhere_is_not_guessed(self):
        from ag2_sparrow.desktop_accounts import DataDirUnsettled
        home, renamed, older, rule = self._folders(old=True, new=True)
        self._store_in(older)
        with _held_lock(home) as path:
            with self.assertRaises(DataDirUnsettled):
                rule()
            with mock.patch.dict(os.environ, {"SUTANDO_APP_SUPPORT": ""}), \
                    mock.patch.object(acc, "settled_app_data_dir", side_effect=rule):
                with self.assertRaises(DataDirUnsettled):
                    acc.external_store_dir(self.checkout)
        self.assertTrue(_can_lock(path), "the holder let go")
        self.assertEqual(rule(), older)

    def test_the_lock_is_not_inherited_by_a_child(self):
        from ag2_sparrow.desktop_accounts import move_lock
        home, renamed, older, rule = self._folders(new=True)
        path = home / "Library" / "Application Support" / ".space.ag2.desktop.lock"
        opened, real_open = [], os.open

        def spy(file, *a, **kw):
            fd = real_open(file, *a, **kw)
            if str(file) == str(path):
                opened.append(fd)
            return fd
        with mock.patch("os.open", side_effect=spy), move_lock(home, "darwin"):
            self.assertEqual(len(opened), 1)
            self.assertFalse(os.get_inheritable(opened[0]), "a restarted core never gets the lock's fd")
            self.assertFalse(_can_lock(path), "held while inside")
            with move_lock(home, "darwin"):
                pass  # re-entrant in one process
            self.assertFalse(_can_lock(path), "an inner exit does not let go")
            child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                     stdin=subprocess.PIPE, close_fds=False)
        try:
            self.assertTrue(_can_lock(path), "the child started inside does not keep the lock")
        finally:
            child.stdin.close()
            child.wait()

    def test_other_platforms_use_the_one_folder_tauri_names(self):
        from ag2_sparrow.desktop_accounts import active_app_data_dir
        home = self.tmp / "home"
        self.assertEqual(active_app_data_dir(home=home, environ={}, platform="linux"),
                         home / ".local" / "share" / "space.ag2.app")
        self.assertEqual(active_app_data_dir(home=home, environ={"XDG_DATA_HOME": "/x"}, platform="linux"),
                         Path("/x") / "space.ag2.app")
        self.assertEqual(active_app_data_dir(home=home, environ={"APPDATA": "/a"}, platform="win32"),
                         Path("/a") / "space.ag2.app")
        self.assertIsNone(active_app_data_dir(home=home, environ={}, platform="win32"))

    def test_no_checkout_means_no_store(self):
        import sutando_config
        with mock.patch.object(sutando_config, "_find_repo_root", return_value=None):
            self.assertIsNone(acc.external_store_dir(None, self.data))
        with mock.patch.object(sutando_config, "_find_repo_root", side_effect=RuntimeError("no config")):
            self.assertIsNone(acc.external_store_dir(None, self.data))


HITL = "space.ag2.hitl"


class LimitOver(Base):
    """A limit or signed-out card is one message carrying the card and its inbox item (`space.ag2.hitl`), which
    every client lists while pending. Over: the item's next revision edits that message to resolved."""
    RUNTIME = "claude"

    def manager(self):
        from hitl.manager import HitlManager, HitlStore, default_store
        return HitlManager(HitlStore(default_store(self.ws)))

    def project(self):
        """One pass of the bridge's projector over the store, with what it sent."""
        from hitl import projector
        sent = []

        def send(payload):
            sent.append(payload)
            return {"ok": True, "event_id": payload.get("event_id") or "$new"}
        projector.project_pass(self.manager(), send, DM)
        return sent

    def limit(self):
        rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", "Sutando has reached its usage limit"])
        self.assertEqual((rc, out["status"]), (0, "posted"))
        return out["event_id"]

    def test_a_limit_posts_one_message_with_the_card_and_its_item(self):
        event = self.limit()
        self.assertEqual([c[0] for c in self.fake.calls], ["room.message.send"])
        arguments = self.fake.calls[0][1]
        card, item = arguments["extra_content"][ac.CARD_KEY], arguments["extra_content"][HITL]
        self.assertEqual((card["state"], card[acc.CONTROLS].get("limit")), ("pending", True))
        self.assertEqual({k: item.get(k) for k in ("kind", "runtime", "status", "revision", "scope")},
                         {"kind": "billing", "runtime": "claude", "status": "pending", "revision": 1, "scope": None})
        self.assertRegex(item["id"], r"^hitl_[0-9a-f]{12}$")
        self.assertIsInstance(item["guard"], str)
        self.assertNotIn("actions", item)
        # A client draws the item only when the message's words hold its message.
        self.assertIn(item["message"], " ".join(arguments["body"].split()))
        self.assertIn("usage limit", item["message"])
        self.assertEqual(self.project(), [])        # shown already: nothing is posted a second time
        self.assertEqual([r.id for r in self.manager().active()], [item["id"]])
        self.assertEqual(self.manager().projection_target(item["id"]), event)

    def test_over_edits_that_message_to_resolved(self):
        event = self.limit()
        item = self.fake.calls[0][1]["extra_content"][HITL]
        rc, done = self.run_(["settle", "--event", event])
        self.assertEqual((rc, done), (0, {"status": "posted", "event_id": event, "resolved": item["id"]}))
        self.assertEqual(len(self.fake.calls), 1)            # the edit is the projector's, with the item in it
        self.assertEqual(self.manager().active(), [])
        (edit,) = self.project()
        self.assertEqual((edit["op"], edit["event_id"], edit["room_id"]), ("edit", event, DM))
        after = edit["extra_content"][HITL]
        self.assertEqual((after["id"], after["status"], after["revision"]), (item["id"], "resolved", 2))
        self.assertTrue(edit["body"].endswith("✓ Resolved — Sutando has continued its work."))
        self.assertIsNone(acc.issued_cards.live(self.ws, event))
        self.assertEqual(self.project(), [])
        rc, again = self.run_(["settle", "--event", event])  # a repeat finds no open item and no card that acts
        self.assertEqual(len(self.project()), 0)

    def test_a_signed_out_card_carries_an_auth_item_and_closes_as_signed_in(self):
        rc, out = self.run_(["post", "--owner-dm", "--signed-out"])
        item = self.fake.calls[0][1]["extra_content"][HITL]
        self.assertEqual((self.fake.cards()[0]["state"], item["kind"], item["status"]), ("pending", "auth", "pending"))
        rc, done = self.run_(["settle", "--event", out["event_id"], "--signed-out"])
        self.assertEqual(rc, 0)
        (edit,) = self.project()
        self.assertEqual(edit["extra_content"][HITL]["status"], "resolved")
        self.assertTrue(edit["body"].endswith("✓ Signed in — Sutando has continued its work."))

    def test_a_limit_that_returns_is_a_new_message_with_a_new_pending_item(self):
        first = self.limit()
        self.run_(["settle", "--event", first])
        self.project()
        second = self.limit()
        items = [c[1]["extra_content"][HITL] for c in self.fake.calls]
        self.assertNotEqual(first, second)
        self.assertNotEqual(items[0]["id"], items[1]["id"])
        self.assertEqual((items[1]["status"], items[1]["revision"]), ("pending", 1))
        self.assertEqual([r.id for r in self.manager().active()], [items[1]["id"]])

    def test_a_card_that_asks_nothing_carries_no_item(self):
        self.run_(["post", "--room", DM])
        self.assertEqual(set(self.fake.calls[0][1]["extra_content"]), {ac.CARD_KEY})
        self.assertEqual(self.manager().active(), [])

    def test_a_card_posted_without_its_item_is_closed_with_words(self):
        rc, out = self.run_(["post", "--room", DM])
        rc, done = self.run_(["settle", "--event", out["event_id"]])
        self.assertEqual((rc, done), (0, {"status": "posted", "event_id": out["event_id"], "edited": True}))
        action, arguments, operation, room = self.fake.calls[-1]
        self.assertEqual((action, room, arguments),
                         ("room.message.edit", DM, {"event_id": out["event_id"], "body": f"Account: {acc.LIMIT_OVER}",
                                                    "extra_content": {ac.CARD_KEY: acc.over_card(False)[1]}}))
        self.assertIsNone(acc.issued_cards.live(self.ws, out["event_id"]))
        rc, done = self.run_(["settle", "--event", out["event_id"], "--signed-out"])
        self.assertEqual(self.fake.calls[-1][1]["body"], f"Account: {acc.SIGNED_IN_AGAIN}")

    def assert_done_panel(self, panel, words):
        self.assertEqual((panel["id"], panel["state"], panel["text"]), (acc.CARD_ID, "done", words))
        self.assertFalse({"buttons", "groups", acc.CONTROLS} & set(panel), "nothing on it acts")

    def test_every_closing_edit_shows_the_panel_done(self):
        for signed_out, words in ((False, acc.LIMIT_OVER), (True, acc.SIGNED_IN_AGAIN)):
            for item in (True, False):
                with self.subTest(signed_out=signed_out, item=item):
                    self.setUp()
                    out = self.run_(["post", "--owner-dm", *(["--signed-out"] if signed_out else ["--retry", "--lead", "x"]),
                                     "--stop", "stop_a", *([] if item else ["--no-item"])])[1]
                    rc, _ = self.run_(["settle", "--stop", "stop_a", "--event", out["event_id"]]
                                      + (["--signed-out"] if signed_out else []))
                    self.assertEqual(rc, 0)
                    edits = self.project()
                    if item:
                        (edit,) = edits                 # both keys in one edit: the request resolved, the panel done
                        self.assertEqual(edit["extra_content"][HITL]["status"], "resolved")
                        self.assertNotIn("closing_panel", json.dumps(edit["extra_content"][HITL]))
                    else:
                        self.assertEqual(edits, [])
                        edit = self.fake.calls[-1][1]
                        self.assertEqual((set(edit["extra_content"]), edit["event_id"]), ({ac.CARD_KEY}, out["event_id"]))
                    self.assert_done_panel(edit["extra_content"][ac.CARD_KEY], words)

    def test_a_server_whose_edit_takes_words_only_gets_the_words(self):
        rc, out = self.run_(["post", "--room", DM])
        real, asked = self.fake.execute, []

        def execute(action, arguments, **kw):
            asked.append(kw["operation_id"])
            if "extra_content" in arguments:
                return {"is_error": True, "code": "INVALID_INPUT"}
            return real(action, arguments, **kw)
        self.fake.execute = execute
        rc, done = self.run_(["settle", "--event", out["event_id"]])
        self.assertEqual(self.fake.calls[-1][1], {"event_id": out["event_id"], "body": f"Account: {acc.LIMIT_OVER}"})
        self.assertEqual((rc, done["status"]), (3, "unknown"))      # the apps still list it: not closed yet
        self.assertIsNotNone(acc.issued_cards.live(self.ws, out["event_id"]))
        self.assertEqual(len(set(asked)), 2)            # each its own send

    def test_an_edit_the_platform_refuses_changes_nothing_and_says_so(self):
        rc, out = self.run_(["post", "--room", DM])
        self.fake.execute = lambda *a, **k: {"is_error": True, "code": "FORBIDDEN"}
        rc, done = self.run_(["settle", "--event", out["event_id"]])
        self.assertEqual((rc, done["status"]), (1, "failed"))
        self.assertIn("FORBIDDEN", done["why"])
        self.assertIsNotNone(acc.issued_cards.live(self.ws, out["event_id"]))

    def test_a_card_whose_dm_or_core_cannot_be_read_is_left_as_it_was(self):
        rc, out = self.run_(["post", "--room", DM])
        for broken in (mock.patch.object(acc, "_owner_dm", return_value=""),
                       mock.patch.object(acc, "_owner_dm", side_effect=OSError("unread"))):
            with broken:
                rc, done = self.run_(["settle", "--event", out["event_id"]])
            self.assertEqual((rc, done["status"]), (1, "failed"))
            self.assertEqual(len(self.fake.calls), 1)
            self.assertIsNotNone(acc.issued_cards.live(self.ws, out["event_id"]))

    def test_a_closed_card_is_reported_closed_though_its_ledger_could_not_be_written(self):
        rc, plain = self.run_(["post", "--room", DM])
        with mock.patch.object(acc.issued_cards, "settle", side_effect=OSError("full")):
            rc, done = self.run_(["settle", "--event", plain["event_id"]])
            self.assertEqual((rc, done["status"], done["edited"]), (0, "posted", True))
            rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", "limit"])
            rc, done = self.run_(["settle", "--event", out["event_id"]])
        self.assertEqual((rc, done["resolved"]), (0, out["item"]["id"]))
        self.assertEqual(self.manager().active(), [])

    def test_an_item_that_cannot_be_named_or_made_again_is_unknown_and_nothing_is_edited(self):
        rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", "limit"])
        rc, done = self.run_(["settle", "--event", out["event_id"], "--item", json.dumps(dict(out["item"], id="../x"))])
        self.assertEqual((rc, done["status"]), (3, "unknown"))
        self.assertEqual(len(self.manager().active()), 1)
        self.record(out["item"]["id"]).unlink()
        with mock.patch.object(acc, "_owner_dm", return_value=""):
            rc, done = self.run_(["settle", "--event", out["event_id"], "--item", json.dumps(out["item"])])
        self.assertEqual((rc, done["status"]), (3, "unknown"))
        self.assertEqual([c[0] for c in self.fake.calls], ["room.message.send"])

    def test_a_second_message_of_the_item_that_is_not_edited_is_asked_again(self):
        rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", "limit"])
        item = self.manager().store.load(out["item"]["id"])
        acc._keep_item(self.ws, item, "$twin", DM)
        real = self.fake.execute
        self.fake.execute = lambda *a, **k: {"is_error": True, "code": "FORBIDDEN"}
        rc, done = self.run_(["settle", "--event", out["event_id"]])
        self.assertEqual((rc, done["status"]), (3, "unknown"))
        self.fake.execute = real
        rc, done = self.run_(["settle", "--event", out["event_id"]])
        self.assertEqual((rc, self.fake.calls[-1][:1], self.fake.calls[-1][1]["event_id"]),
                         (0, ("room.message.edit",), "$twin"))

    # -- the item must close on every client: the edit always carries it ------------------------------

    def record(self, item_id):
        from hitl.manager import default_store
        return default_store(self.ws) / f"{item_id}.json"

    def closed(self, event, item_id):
        """The projector's one edit of `event`, checked: the same item, a later revision, resolved."""
        (edit,) = self.project()
        after = edit["extra_content"][HITL]
        self.assertEqual((edit["op"], edit["event_id"]), ("edit", event))
        self.assertEqual((after["id"], after["status"]), (item_id, "resolved"))
        self.assertGreater(after["revision"], 1)
        self.assertNotIn("room.message.edit", [c[0] for c in self.fake.calls])      # never words alone

    def test_post_prints_the_item_its_message_carries(self):
        rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", "Sutando has reached its usage limit"])
        wire = self.fake.calls[0][1]["extra_content"][HITL]
        self.assertEqual(out["item"], {k: wire[k] for k in ("id", "kind", "runtime", "guard", "message")})
        rc, plain = self.run_(["post", "--room", DM])
        self.assertNotIn("item", plain)

    def test_an_item_whose_record_could_not_be_kept_is_still_closed_by_its_id(self):
        with mock.patch.object(acc, "_keep_item", side_effect=OSError("full")):
            rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", "limit"])
        self.assertFalse(self.record(out["item"]["id"]).exists())
        rc, done = self.run_(["settle", "--event", out["event_id"], "--item", json.dumps(out["item"])])
        self.assertEqual((rc, done.get("resolved")), (0, out["item"]["id"]))
        self.closed(out["event_id"], out["item"]["id"])

    def test_a_record_missing_when_it_is_over_is_made_again_from_what_was_posted(self):
        rc, out = self.run_(["post", "--owner-dm", "--signed-out"])
        self.record(out["item"]["id"]).unlink()
        rc, done = self.run_(["settle", "--event", out["event_id"], "--signed-out", "--item", json.dumps(out["item"])])
        self.assertEqual(rc, 0, done)
        self.closed(out["event_id"], out["item"]["id"])

    def test_a_record_that_cannot_be_read_is_unknown_never_words_and_closes_on_the_next_try(self):
        event = self.limit()
        item = self.fake.calls[0][1]["extra_content"][HITL]
        path, carried = self.record(item["id"]), json.dumps({k: item[k] for k in acc.ITEM_FIELDS})
        whole = path.read_text()
        for argv in (["--item", carried], []):              # with what was posted, and by the message alone
            path.write_text(whole[:40])
            rc, done = self.run_(["settle", "--event", event] + argv)
            self.assertEqual((rc, done["status"]), (3, "unknown"), done)
            self.assertEqual([c[0] for c in self.fake.calls], ["room.message.send"])
            path.write_text(whole)
            self.assertEqual(self.project(), [])
        rc, done = self.run_(["settle", "--event", event, "--item", carried])
        self.assertEqual(rc, 0)
        self.closed(event, item["id"])

    def test_an_item_already_closed_and_put_away_is_done_not_made_again(self):
        event = self.limit()
        item = self.fake.calls[0][1]["extra_content"][HITL]
        self.run_(["settle", "--event", event])
        self.project()
        self.manager().store.archive(item["id"])
        for argv in (["--item", json.dumps({k: item[k] for k in acc.ITEM_FIELDS})], []):
            rc, done = self.run_(["settle", "--event", event] + argv)
            self.assertEqual((rc, done.get("resolved")), (0, item["id"]))
        self.assertEqual(self.project(), [])
        self.assertNotIn("room.message.edit", [c[0] for c in self.fake.calls])

    def test_an_item_that_is_not_one_is_refused(self):
        rc, done = self.run_(["settle", "--event", "$e", "--item", "{}"])
        self.assertEqual((rc, done["status"]), (2, "refused"))

    def test_the_edit_goes_out_after_the_monitor_restarts_between_the_failure_and_the_retry(self):
        import core_quota_notice as cqn
        clock = [1_000_000.0]

        def run(cmd, **kw):         # the account card command, as the monitor's sender runs it
            rc, out = self.run_(cmd[cmd.index("--workspace") + 2:])
            return mock.Mock(stdout=json.dumps(out) + "\n", returncode=rc)

        def monitor():              # a fresh one holds nothing in memory
            return cqn.QuotaNotice(self.ws, "Claude Code", cqn.card_sender(["py", "card.py"], self.ws, lambda *a: None, run=run),
                                   log=lambda *a: None, now=lambda: clock[0], signin=lambda: "a" * 16, model=lambda: "opus")
        (self.ws / "state").mkdir(exist_ok=True)
        self.assertEqual(monitor().hit(), "quota-card")
        item = self.fake.calls[0][1]["extra_content"][HITL]
        event, path = self.manager().projection_target(item["id"]), self.record(item["id"])
        whole = path.read_text()
        path.write_text(whole[:40])                                     # the store cannot be read when it is over
        self.assertEqual(monitor().cleared(), "quota-cleared")
        self.assertEqual(len(self.fake.calls), 1)                       # nothing was edited to words
        path.write_text(whole)
        self.assertEqual(self.project(), [])                            # and the item is still pending
        clock[0] += 3600
        monitor().cleared()                                             # after a restart: the list on disk is asked
        self.closed(event, item["id"])
        owed = json.loads((self.ws / "state" / "core-quota-card-owed.json").read_text())
        self.assertEqual(owed, {"owed": []})


class Room:
    """The owner's DM as a client holds it: each posted message with its newest edit applied, and the two
    list rules as the clients have them (web: per message; phone: per item id)."""

    def __init__(self, calls, edits, given=None):
        """`given`: the event the platform answered each operation with, where it answers a repeat with the first."""
        self.messages = {}
        for n, (action, arguments, op, _room) in enumerate(calls, 1):
            if action == "room.message.send":
                self.messages.setdefault((given or {}).get(op) or f"$card{n}",
                                         {"body": arguments["body"], **arguments["extra_content"]})
        for n, (action, arguments, _op, _room) in enumerate(calls, 1):
            if action == "room.message.edit" and arguments["event_id"] in self.messages:
                self.messages[arguments["event_id"]] = {"body": arguments["body"], **arguments.get("extra_content", {})}
        for e in edits:
            if e.get("op") == "edit" and e["event_id"] in self.messages:
                self.messages[e["event_id"]] = {"body": e["body"], **e.get("extra_content", {})}

    def web(self):
        """A requirement is read before a panel; pending panels of one matter fold into one row."""
        rows, matters = 0, set()
        for content in self.messages.values():
            item, card = content.get(HITL), content.get(ac.CARD_KEY)
            if isinstance(item, dict):
                rows += item.get("status") == "pending"
            elif isinstance(card, dict) and card.get("state") in ("pending", "error"):
                marker = card.get(acc.CONTROLS) or {}
                matter = "limit" if marker.get("limit") else "signed_out" if marker.get("signed_out") else None
                if matter and matter not in matters:
                    matters.add(matter)
                    rows += 1
        return rows

    def phone(self):
        """One item per id: it waits unless a copy with a higher revision, or no longer pending, says otherwise."""
        best = {}
        for content in self.messages.values():
            item = content.get(HITL)
            if isinstance(item, dict):
                rank = (item.get("revision", 0), item.get("status") != "pending")
                if item["id"] not in best or rank > best[item["id"]][0]:
                    best[item["id"]] = (rank, item.get("status"))
        return sum(1 for _, status in best.values() if status == "pending")

    def ids(self):
        return sorted({c[HITL]["id"] for c in self.messages.values() if isinstance(c.get(HITL), dict)})

    def rows(self):
        return (self.web(), self.phone())


class OneStop(LimitOver):
    """One limit or sign-out is one outstanding item on every client, from its first card until it is over:
    the real notice, card command and projector, over the stand-in transport."""

    def setUp(self):
        super().setUp()
        (self.ws / "state").mkdir(exist_ok=True)
        self.clock, self.edits, self.unknown_settles, self.lost_replies = [1_000_000.0], [], 0, 0

    def run_card(self, cmd, **kw):
        argv = cmd[cmd.index("--workspace") + 2:]
        if argv[0] == "settle" and self.unknown_settles:
            self.unknown_settles -= 1
            return mock.Mock(stdout=json.dumps({"status": "unknown", "why": "unread"}) + "\n", returncode=3)
        rc, out = self.run_(argv)
        if argv[0] == "post" and self.lost_replies:
            self.lost_replies -= 1
            raise subprocess.TimeoutExpired(cmd, 1)
        return mock.Mock(stdout=json.dumps(out) + "\n", returncode=rc)

    def monitor(self):
        """A fresh one each time: nothing is held in memory between two passes."""
        import core_quota_notice as cqn
        return cqn.QuotaNotice(self.ws, "Claude Code", cqn.card_sender(["py", "card.py"], self.ws, lambda *a: None,
                                                                         run=self.run_card),
                               log=lambda *a: None, now=lambda: self.clock[0], runtime="claude", signin=lambda: "a" * 16, model=lambda: "opus")

    def room(self):
        from hitl import projector

        def send(payload):
            self.edits.append(payload)
            return {"ok": True, "event_id": payload.get("event_id") or "$new"}
        projector.project_pass(self.manager(), send, DM)
        bridged = list(self.bridge.applied.values()) if getattr(self, "bridge", None) else []
        return Room(self.fake.calls, self.edits + bridged, getattr(self.fake, "given", None))

    def stop(self, signed_out, cards):
        import core_quota_notice as cqn
        kw = {"why": cqn.SIGNED_OUT} if signed_out else {}
        self.assertEqual(self.monitor().hit(**kw), "quota-card")
        for n in range(1, cards):
            self.clock[0] += 5
            self.assertEqual(self.monitor().hit(tasks=[f"task-{i}" for i in range(1, n + 1)], **kw), "quota-card-again")
        return kw

    def test_a_stop_is_one_item_however_many_cards_and_all_of_it_closes(self):
        for signed_out in (False, True):
            for cards in (1, 2, 20, 21, 22, 30):
                with self.subTest(signed_out=signed_out, cards=cards):
                    self.setUp()
                    self.stop(signed_out, cards)
                    room = self.room()
                    self.assertEqual((len(room.messages), len(room.ids()), room.rows()), (cards, 1, (1, 1)))
                    self.assertEqual(self.monitor().cleared(), "quota-cleared")
                    self.assertEqual(self.room().rows(), (0, 0))

    def test_a_close_first_answered_unknown_is_asked_again_by_a_new_monitor_until_nothing_waits(self):
        for signed_out in (False, True):
            for cards in (20, 21, 22):
                with self.subTest(signed_out=signed_out, cards=cards):
                    self.setUp()
                    self.stop(signed_out, cards)
                    self.unknown_settles = 1
                    self.monitor().cleared()
                    self.assertEqual(self.room().rows(), (1, 1))
                    for _ in range(5):
                        self.clock[0] += 600
                        self.monitor().cleared()
                        room = self.room()
                    self.assertEqual(room.rows(), (0, 0))

    def test_working_again_before_the_reset_closes_the_item_once_and_the_clock_alone_never(self):
        reset = self.clock[0] + 4 * 3600
        self.monitor().hit("3pm", reset)
        self.clock[0] = reset + 3600                    # the reset time passes and nothing is read
        self.monitor().settle_owed()
        self.assertEqual(self.room().rows(), (1, 1))
        self.setUp()
        reset = self.clock[0] + 4 * 3600
        self.monitor().hit("3pm", reset)
        self.monitor().cleared(by_screen=True)
        self.assertEqual(self.room().rows(), (1, 1))    # one reading
        self.clock[0] += 60
        self.monitor().cleared(by_screen=True)
        self.assertEqual(self.room().rows(), (0, 0))    # confirmed, hours before the reset
        self.clock[0] = reset + 1
        self.monitor().cleared(by_screen=True)
        self.assertEqual(len(self.edits), 1)

    def test_the_same_cause_two_minutes_after_a_confirmed_recovery_is_a_new_row_no_late_close_reaches(self):
        import issued_cards
        reset = self.clock[0] + 4 * 3600
        self.monitor().hit("3pm", reset)
        first, stop_a = self.room().ids(), self.monitor().load()["stop"]
        self.monitor().cleared(by_screen=True)          # one reading, then the limit again: not a recovery
        self.clock[0] += 30
        self.monitor().hit("3pm", reset)
        self.assertEqual((self.room().ids(), self.room().rows()), (first, (1, 1)))
        self.monitor().cleared(by_screen=True)
        self.clock[0] += 60
        self.monitor().cleared(by_screen=True)          # confirmed: nothing waits
        self.assertEqual(self.room().rows(), (0, 0))
        self.clock[0] += 120
        self.assertEqual(self.monitor().hit("3pm", reset), "quota-card")
        both = self.room().ids()
        self.assertEqual((len(both), self.room().rows()), (2, (1, 1)))
        self.assertNotEqual(self.monitor().load()["stop"], stop_a)
        for _ in range(2):                              # the first stop's close arrives late, and again
            self.monitor().send.settle("$card1", stop=stop_a)
            self.assertEqual((self.room().ids(), self.room().rows()), (both, (1, 1)))
        self.assertIsNotNone(issued_cards.live(self.ws, "$card2"), "the new stop's card still acts")

    def test_a_stop_closed_and_back_within_one_second_is_a_new_row_the_old_close_never_reaches(self):
        self.clock[0] = 1000.1
        self.monitor().hit()
        stop_a = self.monitor().load()["stop"]
        self.clock[0] = 1000.5
        self.monitor().cleared()                        # a turn was answered: over
        self.assertEqual(self.room().rows(), (0, 0))
        self.clock[0] = 1000.9
        self.assertEqual(self.monitor().hit(), "quota-card")
        room = self.room()
        self.assertEqual((len(room.messages), len(room.ids()), room.rows()), (2, 2, (1, 1)))
        for _ in range(2):                              # the first stop's close arrives late, and again
            self.monitor().send.settle("$card1", stop=stop_a)
            self.monitor().send.settle("", stop=stop_a)
            self.assertEqual(self.room().rows(), (1, 1))

    def test_the_limit_back_right_after_a_reading_of_working_stays_one_row_and_one_id(self):
        reset = self.clock[0] + 4 * 3600
        self.monitor().hit("3pm", reset)
        ids = self.room().ids()
        for _ in range(5):
            self.monitor().cleared(by_screen=True)
            self.assertEqual(self.room().rows(), (1, 1))
            self.clock[0] += 20
            self.monitor().hit("3pm", reset)
            room = self.room()
            self.assertEqual((room.ids(), room.rows(), len(room.messages)), (ids, (1, 1), 1))
            self.clock[0] += 20
        self.assertEqual(self.edits, [])

    def test_a_further_card_carries_no_item_and_asks_nothing(self):
        rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", "limit", "--stop", "stop_a", "--follow"])
        self.assertEqual((rc, out.get("item")), (0, None))
        sent = self.fake.calls[0][1]["extra_content"]
        self.assertEqual((set(sent), sent[ac.CARD_KEY]["state"]), ({ac.CARD_KEY}, "info"))
        self.assertTrue(sent[ac.CARD_KEY][acc.CONTROLS].get("limit"))       # the controls are drawn as before

    def test_the_item_names_its_stop_and_its_id_comes_from_it(self):
        rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", "limit", "--stop", "stop_a"])
        item = self.fake.calls[0][1]["extra_content"][HITL]
        self.assertEqual((item["id"], item["subject"]["stop_id"], out["item"]["stop_id"]),
                         (acc.item_id_of("stop_a"), "stop_a", "stop_a"))
        rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", "limit", "--stop", "stop_b",
                             "--stop-account", "sacc_7d20c4e91b5f", "--stop-model", "fable"])
        marks = {"stop_id": "stop_b", "stop_account": "sacc_7d20c4e91b5f", "stop_model": "fable"}
        self.assertEqual(self.fake.calls[-1][1]["extra_content"][HITL]["subject"], marks)
        self.assertEqual({k: out["item"][k] for k in marks}, marks, "and so does the item kept to close it by")
        again = acc._item_again(self.ws, {**out["item"], "id": acc.item_id_of("stop_c")}, "$again", "!dm:x")
        self.assertEqual({k: again.subject[k] for k in marks}, marks)
        rc, out = self.run_(["post", "--owner-dm", "--retry", "--lead", "limit", "--stop", "stop_d",
                             "--stop-account", "someone@example.com", "--stop-model", "gpt"])
        self.assertEqual(self.fake.calls[-1][1]["extra_content"][HITL]["subject"], {"stop_id": "stop_d"})
        rc, bad = self.run_(["post", "--owner-dm", "--retry", "--stop", "not a stop"])
        self.assertEqual((rc, bad["status"]), (2, "refused"))
        rc, bad = self.run_(["settle"])
        self.assertEqual((rc, bad["status"]), (2, "refused"))

    def test_a_post_whose_answer_was_lost_is_sent_again_as_the_same_operation(self):
        self.fake.replay = True                         # the platform answers a repeated operation with its first post
        self.lost_replies = 1
        self.assertEqual(self.monitor().hit(), "quota-not-posted")
        self.assertEqual(self.room().rows(), (1, 1))    # it is in the room all the same
        self.clock[0] += 120
        self.assertEqual(self.monitor().hit(), "quota-card")
        first, second = self.fake.calls
        self.assertEqual((first[2], first[1]["extra_content"][HITL]["id"]), (second[2], second[1]["extra_content"][HITL]["id"]))
        self.monitor().cleared()
        room = self.room()
        (edit,) = self.edits
        self.assertEqual((edit["extra_content"][HITL]["status"], len(room.messages), room.rows()), ("resolved", 1, (0, 0)))

    def test_a_lost_answer_and_the_limit_over_before_the_next_try_still_closes_the_item(self):
        self.lost_replies = 1
        self.monitor().hit()
        self.clock[0] += 5
        self.monitor().cleared()                        # the notice never learned the card's event
        self.assertEqual(self.room().rows(), (0, 0))

    def test_a_platform_that_posts_the_repeat_as_a_second_message_still_has_one_id_and_both_close(self):
        self.lost_replies = 1
        self.monitor().hit()
        self.clock[0] += 120
        self.monitor().hit()
        room = self.room()
        self.assertEqual((len(room.messages), len(room.ids()), room.phone()), (2, 1, 1))
        self.monitor().cleared()
        self.assertEqual(self.room().rows(), (0, 0))

    def test_a_monitor_restarted_in_the_middle_of_a_stop_mints_nothing_new(self):
        self.monitor().hit()
        self.clock[0] += 5
        self.assertEqual(self.monitor().hit(), "")      # a health pass of a new monitor: nothing is sent
        self.clock[0] += 5
        self.monitor().hit(tasks=["task-1"])
        self.clock[0] += 3600
        self.monitor().hit(tasks=["task-1", "task-2"])
        room = self.room()
        self.assertEqual((len(room.messages), len(room.ids()), room.rows()), (3, 1, (1, 1)))

    def test_an_item_whose_record_could_not_be_kept_closes_by_its_stop(self):
        with mock.patch.object(acc, "_keep_item", side_effect=OSError("full")):
            self.monitor().hit()
        self.assertEqual(self.manager().store.all(), [])
        self.monitor().cleared()
        self.assertEqual(self.room().rows(), (0, 0))
        self.assertNotIn("room.message.edit", [c[0] for c in self.fake.calls])

    def test_a_late_close_of_an_earlier_stop_cannot_close_a_newer_one_of_the_same_kind(self):
        self.monitor().hit()
        old = self.room().ids()
        self.unknown_settles = 1
        self.assertEqual(self.monitor().cleared(), "quota-cleared")     # over, its close not yet known to be done
        self.clock[0] += 30
        self.assertEqual(self.monitor().hit(), "quota-card")            # the same cause again: a new stop
        room = self.room()
        new = [i for i in room.ids() if i not in old]
        self.assertEqual((len(new), room.phone()), (1, 2))
        self.clock[0] += 3600
        self.monitor().hit()                                            # the old close is asked again, and done
        room = self.room()
        state = {c[HITL]["id"]: c[HITL]["status"] for c in room.messages.values() if HITL in c}
        self.assertEqual(state, {old[0]: "resolved", new[0]: "pending"})
        self.assertEqual(room.rows(), (1, 1))
        for _ in range(3):                                              # and asking again changes nothing
            self.clock[0] += 3600
            self.monitor().hit()
        self.assertEqual(self.room().rows(), (1, 1))

    # -- cards posted before stops had ids -------------------------------------------------------------

    def one_clock(self):
        """Every time the cards keep is this test's clock."""
        for f in (acc.post_menu, acc.cmd_post):
            kept = mock.patch.dict(f.__kwdefaults__, {"now": lambda: self.clock[0]})
            kept.start()
            self.addCleanup(kept.stop)
        clock = mock.patch.object(time, "time", lambda: self.clock[0])
        clock.start()
        self.addCleanup(clock.stop)

    def old_version(self, signed_out, cards=1, over=False):
        """What the version before leaves: cards with no item and no stop, and a record with neither its
        stop nor its events (`over`: it saw the limit end, and forgot the record)."""
        with mock.patch.object(acc, "waiting_item", lambda *a, **k: None):
            for n in range(cards):
                self.run_(["post", "--owner-dm", *(["--signed-out"] if signed_out else ["--retry", "--lead", "limit"])])
                self.clock[0] += 61
        why = {"why": "signed-out"} if signed_out else {"why": "quota"}
        import core_quota_notice as cqn
        rec = {} if over else {"since": self.clock[0] - 61 * cards, "name": "Claude Code", "told": True, "via": "card",
                               "tried": self.clock[0] - 61 * cards, "carded": [],
                               "why": cqn.SIGNED_OUT if signed_out else why["why"]}
        self.monitor().save(rec)
        return [f"$card{n + 1}" for n in range(len(self.fake.calls) - cards, len(self.fake.calls))]

    def working(self, times=2):
        for _ in range(times):
            self.monitor().cleared(by_screen=True)
            self.clock[0] += 61

    def waiting(self, events):
        """Those of `events` whose card is not shown as done."""
        room = self.room()
        return [e for e in events if room.messages[e].get(ac.CARD_KEY, {}).get("state", "done") != "done"]

    def each_kind(self):
        for signed_out in (False, True):
            with self.subTest(signed_out=signed_out):
                self.setUp()
                self.one_clock()
                yield signed_out

    def test_an_old_card_closes_on_confirmed_working_whenever_its_limit_ended(self):
        for signed_out in self.each_kind():
            for cards, over in ((1, True), (1, False), (3, True), (3, False)):
                old = self.old_version(signed_out, cards, over)
                self.working(1)
                self.assertEqual(self.waiting(old), old)        # one reading is not proof
                self.working(3)
                self.assertEqual(self.waiting(old), [], (cards, over))
            words = {c[1]["body"] for c in self.fake.calls if c[0] == "room.message.edit"}
            self.assertEqual(words, {f"Account: {acc.SIGNED_IN_AGAIN if signed_out else acc.LIMIT_OVER}"})
            edits = len(self.fake.calls)
            self.working(5)
            self.assertEqual(len(self.fake.calls), edits)       # once

    def test_an_answered_turn_is_proof_for_an_old_card_too(self):
        for signed_out in self.each_kind():
            old = self.old_version(signed_out, over=True)
            self.monitor().cleared()
            self.assertEqual(self.waiting(old), [])

    def test_an_old_card_whose_limit_is_still_on_stays_and_its_stop_gets_one_id(self):
        import core_quota_notice as cqn
        for signed_out in self.each_kind():
            kw = {"why": cqn.SIGNED_OUT} if signed_out else {}
            old = self.old_version(signed_out)
            self.monitor().hit(**kw)
            stop = cqn.open_stop(self.ws)
            self.assertRegex(stop, r"^stop_[0-9a-f]{16}$")
            self.clock[0] += 3 * 3600
            self.monitor().hit(**kw)
            self.monitor().settle_owed()
            self.assertEqual((self.waiting(old), cqn.open_stop(self.ws)), (old, stop))
            self.working(1)
            self.monitor().hit(**kw)                            # back before it was known over
            self.clock[0] += 61
            self.working(1)
            self.assertEqual(self.waiting(old), old)

    def test_an_old_card_that_could_not_be_closed_is_asked_again_after_a_restart(self):
        for signed_out in self.each_kind():
            old, real = self.old_version(signed_out, over=True), self.fake.execute
            self.fake.execute = lambda *a, **k: {"is_error": True, "code": "UNAVAILABLE"}
            self.working(8)                                     # refused for longer than a plain card is asked
            self.assertEqual(self.waiting(old), old)
            self.fake.execute = real
            self.clock[0] += 3600
            self.working(1)
            self.assertEqual(self.waiting(old), [])

    def test_a_late_close_of_old_cards_never_reaches_a_later_stop(self):
        import core_quota_notice as cqn
        for signed_out in self.each_kind():
            kw = {"why": cqn.SIGNED_OUT} if signed_out else {}
            old, real = self.old_version(signed_out, over=True), self.fake.execute
            self.fake.execute = lambda *a, **k: {"is_error": True, "code": "UNAVAILABLE"}
            self.working(2)
            self.fake.execute = real
            self.assertEqual(self.monitor().hit(**kw), "quota-card")
            new = f"$card{len(self.fake.calls)}"
            for _ in range(3):
                self.clock[0] += 3600
                self.monitor().hit(**kw)
            self.assertEqual((self.waiting(old), self.waiting([new])), ([], [new]))
            self.assertEqual(self.room().phone(), 1)

    def test_the_menu_the_owner_asked_for_is_not_an_old_card(self):
        for signed_out in self.each_kind():
            self.run_(["post", "--room", DM, "--reply-to", "$asked"])
            self.working(4)
            self.assertEqual(self.waiting(["$card1"]), ["$card1"])
            self.assertEqual(self.monitor().load(), {})

    def test_an_old_card_that_reads_as_the_owners_menu_is_left_open(self):
        """An old Codex limit card offers no Retry: nothing tells it from the menu, so neither is closed."""
        self.one_clock()
        with mock.patch.object(self, "RUNTIME", "codex"):
            old = self.old_version(False)
            self.working(4)
        self.assertEqual(self.waiting(old), old)

    def test_the_owners_menu_beside_an_old_card_is_never_closed_with_it(self):
        for local in (True, False):                     # with Sign in again, and told by its send's name alone
            for signed_out in self.each_kind():
                for after in (0.5, 30, 60, 89, 90, 91, -30, -0.5):
                    with self.subTest(after=after, local=local), mock.patch.object(
                            acc, "signin_here", side_effect=lambda cur, over: bool(over and local)):
                        self.setUp()
                        first = "old" if after > 0 else "menu"
                        for what in ("old", "menu") if after > 0 else ("menu", "old"):
                            if what != first:
                                self.clock[0] += abs(after)
                            at = self.clock[0]
                            if what == "menu":
                                self.run_(["post", "--room", DM, "--reply-to", "$asked"])
                            else:
                                (old,) = self.old_version(signed_out)
                                self.clock[0] = at
                        menu = "$card2" if after > 0 else "$card1"
                        self.clock[0] += 61
                        self.working(4)
                        self.assertEqual(self.waiting([old, menu]), [menu])

    def test_with_no_reading_of_the_core_working_nothing_old_is_closed(self):
        for signed_out in self.each_kind():
            old = self.old_version(signed_out, over=True)
            self.clock[0] += 2 * 86400
            self.monitor().settle_owed()
            self.assertEqual(self.waiting(old), old)

    def test_every_card_of_a_stop_shows_it_is_over_the_further_ones_too(self):
        for signed_out in self.each_kind():
            for cards in (1, 3, 22):
                self.setUp()
                self.stop(signed_out, cards)
                sent = [f"$card{n + 1}" for n in range(cards)]
                self.assertEqual(self.waiting(sent), sent)
                self.monitor().cleared()
                room = self.room()
                for event in sent:
                    self.assert_done_panel(room.messages[event][ac.CARD_KEY],
                                           acc.SIGNED_IN_AGAIN if signed_out else acc.LIMIT_OVER)
                edited = [c[1]["event_id"] for c in self.fake.calls if c[0] == "room.message.edit"]
                self.assertEqual(sorted(edited), sorted(sent[1:]))      # the first one's edit is the item's own
                self.assertEqual((room.rows(), len(self.edits)), ((0, 0), 1))

    def bridged(self, signed_out, cards=3, answers=()):
        """A stop's cards, on a computer whose bridge edits: the events the bridge is asked to close."""
        self.bridge = Bridge()
        self.addCleanup(self.__dict__.pop, "bridge", None)
        self.stop(signed_out, cards)
        self.bridge.answers = list(answers)
        return [f"$card{n + 1}" for n in range(cards)]

    def actions(self):
        return [c[1] for c in self.fake.calls if c[0] == "room.message.edit"]

    def again(self, times=6):
        for _ in range(times):
            self.clock[0] += 3600
            self.monitor().cleared()

    def test_a_closing_edit_goes_through_the_bridge_with_its_panel(self):
        for signed_out in self.each_kind():
            sent = self.bridged(signed_out)
            self.monitor().cleared()
            self.assertEqual((self.waiting(sent), self.actions()), ([], []))
            self.assertEqual([p["event_id"] for p in self.bridge.asked], sent[1:])      # the first is the item's own
            for p in self.bridge.asked:
                self.assertEqual((p["op"], p["room_id"], set(p["extra_content"])), ("edit", DM, {ac.CARD_KEY}))
                self.assert_done_panel(p["extra_content"][ac.CARD_KEY], acc.SIGNED_IN_AGAIN if signed_out else acc.LIMIT_OVER)
            self.again()
            self.assertEqual(len(self.bridge.asked), 2)

    def test_where_the_bridge_refuses_the_action_edits_once(self):
        for signed_out in self.each_kind():
            for refusal in ((400, {"error": "unsupported op"}), (404, {}), (401, {}), (200, {"ok": False, "error": "no"})):
                self.setUp()
                sent = self.bridged(signed_out, answers=[refusal, refusal])
                self.monitor().cleared()
                self.assertEqual(self.waiting(sent), [])
                self.assertEqual([a["event_id"] for a in self.actions()], sent[1:])
                self.again()
                self.assertEqual((len(self.bridge.asked), len(self.actions())), (2, 2))

    def test_an_edit_whose_answer_was_lost_is_asked_again_and_edits_once(self):
        for signed_out in self.each_kind():
            for way in ("lost", OSError("reset"), (502, {"error": "edit failed (HTTP 502)"}), (504, {}), (429, {}),
                        (200, {}), (200, {"error": "edit failed (HTTP 503)"}), (409, {"error": "outcome unknown: x"})):
                self.setUp()
                sent = self.bridged(signed_out, answers=[way])
                self.monitor().cleared()
                self.assertEqual(self.actions(), [], "no second way while the first may have been done")
                self.again()
                self.assertEqual((self.waiting(sent), self.actions()), ([], []))
                self.assertEqual(sorted(p["event_id"] for p in self.bridge.applied.values()), sent[1:])
                self.assertEqual(len(self.bridge.asked), 3)

    def test_a_card_whose_words_alone_changed_is_asked_again_until_its_panel_is_done(self):
        for signed_out in self.each_kind():
            no = (404, {"error": "unknown op"})
            sent = self.bridged(signed_out, answers=[no] * 4)
            real = self.fake.execute
            self.fake.execute = lambda action, arguments, **kw: {"is_error": True, "code": "INVALID_INPUT"} \
                if action == "room.message.edit" and "extra_content" in arguments else real(action, arguments, **kw)
            self.fake.replay = True
            self.monitor().cleared()
            self.assertEqual([a["event_id"] for a in self.actions()], sent[1:], "the words show meanwhile, on each")
            self.assertTrue(self.monitor()._owed(), "not closed")
            self.again(1)
            self.assertEqual(self.bridge.applied, {})
            self.assertEqual(len({c[2] for c in self.fake.calls if c[0] == "room.message.edit"}), 2)   # the same sends
            self.again()                                # the bridge takes it now
            self.assertEqual(sorted(p["event_id"] for p in self.bridge.applied.values()), sent[1:])
            self.assertFalse(self.monitor()._owed())

    def test_further_cards_that_could_not_be_closed_are_asked_again_after_a_restart(self):
        for signed_out in self.each_kind():
            self.stop(signed_out, 3)
            real, tries = self.fake.execute, []

            def execute(action, arguments, **kw):
                tries.append(arguments["event_id"])
                return {"is_error": True, "code": "UNAVAILABLE"} if len(tries) <= 2 else real(action, arguments, **kw)
            self.fake.execute = execute
            self.monitor().cleared()
            self.assertEqual(self.waiting(["$card1", "$card2", "$card3"]), ["$card2", "$card3"])
            for _ in range(3):
                self.clock[0] += 3600
                self.monitor().cleared()
            self.assertEqual(self.waiting(["$card1", "$card2", "$card3"]), [])
            self.assertEqual(len(tries), 4)             # two refused, then each once

    def days_later(self, days):
        """`days` pass, with another card posted each day: every record drops what the ledger forgets."""
        for n in range(days):
            self.clock[0] += 86400
            acc.issued_cards.record(self.ws, f"$other{self.clock[0]:.0f}", {"id": "other", "buttons": [
                {"kind": "reply", "reply": "ok"}]}, room=DM, now=self.clock[0])

    def test_a_weekly_limits_cards_close_after_seven_days(self):
        for signed_out in self.each_kind():
            self.stop(signed_out, 3)
            sent = ["$card1", "$card2", "$card3"]
            self.days_later(7)
            for event in sent:
                self.assertIsNone(acc.issued_cards.live(self.ws, event), "kept to be closed, not to act")
            self.assertEqual(self.waiting(sent), sent)
            self.working(3)
            self.assertEqual(self.waiting(sent), [])
            self.days_later(4)                          # closed: forgotten like any other card
            doc = json.loads(acc.issued_cards.ledger_path(self.ws).read_text())
            self.assertFalse(set(sent) & {*doc["cards"], *doc["retired"]})

    def test_an_old_version_s_cards_of_a_weekly_limit_close_after_seven_days(self):
        for signed_out in self.each_kind():
            old = self.old_version(signed_out, 3)
            self.days_later(7)
            self.working(3)
            self.assertEqual(self.waiting(old), [])

    # -- the card alone, its request left to the server --------------------------------------------------

    def without_item(self):
        """A fresh monitor whose cards carry no item."""
        import core_quota_notice as cqn
        return cqn.QuotaNotice(self.ws, "Claude Code", cqn.card_sender(["py", "card.py"], self.ws, lambda *a: None,
                                                                         run=self.run_card, item=False),
                               log=lambda *a: None, now=lambda: self.clock[0], runtime="claude", signin=lambda: "a" * 16, model=lambda: "opus")

    def test_cards_sent_without_the_item_keep_their_stop_here_and_all_close(self):
        import core_quota_notice as cqn
        for signed_out in self.each_kind():
            for cards in (1, 3, 22):
                with mock.patch.object(self, "monitor", self.without_item):
                    first = len(self.fake.calls)
                    self.stop(signed_out, cards)
                    sent = [f"$card{n + 1}" for n in range(first, len(self.fake.calls))]
                    stop = cqn.open_stop(self.ws)
                    for _, arguments, _, _ in self.fake.calls[first:]:
                        self.assertEqual(set(arguments["extra_content"]), {ac.CARD_KEY})
                        self.assertNotIn(stop, json.dumps(arguments))
                    self.assertEqual(self.waiting(sent), sent)
                    self.monitor().cleared()
                    self.assertEqual(self.waiting(sent), [], cards)
                    self.assertEqual(self.manager().store.all(), [])

    def test_a_close_without_the_item_that_stops_half_way_goes_on_where_it_stopped(self):
        for signed_out in self.each_kind():
            with mock.patch.object(self, "monitor", self.without_item):
                self.stop(signed_out, 3)
                real, edits = self.fake.execute, []

                def execute(action, arguments, **kw):
                    edits.append(arguments["event_id"])
                    return {"is_error": True, "code": "UNAVAILABLE"} if len(edits) == 2 else real(action, arguments, **kw)
                self.fake.execute = execute
                self.monitor().cleared()
                self.assertEqual(len(self.waiting(["$card1", "$card2", "$card3"])), 1)     # the others do not wait for it
                self.clock[0] += 3600
                self.monitor().cleared()
                self.assertEqual(self.waiting(["$card1", "$card2", "$card3"]), [])
                self.assertEqual((len(edits), len(set(edits))), (4, 3))         # no card edited twice

    def test_an_unreadable_ledger_is_unknown_not_closed(self):
        with mock.patch.object(self, "monitor", self.without_item):
            self.one_clock()
            self.stop(False, 1)
            path = acc.issued_cards.ledger_path(self.ws)
            whole = path.read_text()
            path.write_text(whole[:30])
            self.monitor().cleared()
            self.assertEqual(self.waiting(["$card1"]), ["$card1"])
            path.write_text(whole)
            self.clock[0] += 3600
            self.monitor().cleared()
            self.assertEqual(self.waiting(["$card1"]), [])


if __name__ == "__main__":
    unittest.main()
