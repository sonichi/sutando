#!/usr/bin/env python3
"""A self-run Claude core's "Add account…" (skills/account-switch/scripts/claude_add.py, through the shared
src/claude_signin_handoff.py): a new claude.ai sign-in made from the owner's phone and saved, never used.

- The tap starts `claude auth login --claudeai` in a new owner-only folder of its own (no browser, no inherited
  login, token or proxy variable) and shows its link and a code box sealed to a key made for that sign-in.
- The sealed code reaches only that sign-in; on success its Keychain item becomes the account's saved
  sign-in (replacing a saved copy of the same account), the folder's item and the folder are deleted,
  the code card says "Added …" in place and a fresh account card follows. Nothing switches.
- A refused code, a value that is missing or not sealed, Cancel and the 600 s wait each end the sign-in by its
  recorded process, delete its key, item and folder, and say nothing changed in the core; a crash's leftovers
  go on the next card. One add at a time, none while a switch holds the saved sign-ins' lock.
- The core's folder, its Keychain item, `.claude.json` and `.credentials.json` are never written, and no
  code or token reaches an output, a card, a log or a file.
- The claude-local adapter's sign-in is the same shared handoff (its suite runs in the package tests).

Fakes: `claude` and `security` on PATH, the Action call, the core's row; a real detached supervisor.

Run: python3 tests/account-card-add.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import signal
import stat
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("account_card_suite", ROOT / "tests" / "account-card.test.py")
suite = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(suite)
acc, ac = suite.acc, suite.ac
claude_add, signins = acc.claude_add, acc.signins
handoff = claude_add.handoff

from ag2_sparrow import card_input, card_seal
from ag2_sparrow import claude_signin_handoff as vendored
from ag2_sparrow.adapters.claude_code import account as sparrow_account

GOOD, WRONG = "good-code#state-12345678", "wrong-code#state-12345678"
ACCT_C = {"accountUuid": "55555555-eeee-4eee-8eee-555555555555", "emailAddress": "carol@example.org",
          "organizationUuid": "66666666-ffff-4fff-8fff-666666666666", "organizationName": "Carol Co"}
OAUTH_C = {"accessToken": suite.SECRET_C, "refreshToken": suite.SECRET_C + "-r", "expiresAt": 3,
           "scopes": ["user:inference"]}
LEAKY = {"CLAUDECODE": "1", "CLAUDE_CODE_CHILD_SESSION": "1", "CLAUDE_CODE_OAUTH_TOKEN": "tok-SECRET-env",
         "CLAUDE_CODE_OAUTH_REFRESH_TOKEN": "tok-SECRET-env-r", "CLAUDE_CODE_OAUTH_SCOPES": "user:inference",
         "ANTHROPIC_BASE_URL": "http://localhost:7846"}

# Claude Code's `auth` as the add uses it. login prints its link, reads the code from stdin, and on the right one
# signs its folder in as carol: identity in .claude.json, token in that folder's own (fake) Keychain item.
FAKE_CLAUDE = r'''#!/usr/bin/env python3
import hashlib, json, os, sys
KEYCHAIN, LOG, MODE, ACCT, OAUTH, GOOD = %r, %r, %r, %r, %r, %r
d = os.environ.get("CLAUDE_CONFIG_DIR", "")
with open(LOG, "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "dir": d, "cwd": os.getcwd(), "browser": os.environ.get("BROWSER"),
                        "inherited": sorted(k for k in %r if k in os.environ)}) + "\n")
mode = open(MODE).read().strip() if os.path.exists(MODE) else "ok"
if sys.argv[1:3] == ["auth", "status"]:
    if mode == "badstatus":
        print("not json")
        sys.exit(0)
    try:
        acct = json.load(open(os.path.join(d, ".claude.json")))["oauthAccount"]
    except (OSError, ValueError, KeyError):
        print(json.dumps({"loggedIn": False, "authMethod": "none"}))
        sys.exit(0)
    method = "console" if mode == "console" else "claude.ai"
    print(json.dumps({"loggedIn": True, "authMethod": method, "email": acct["emailAddress"]}))
    sys.exit(0)
if sys.argv[1:3] == ["auth", "login"]:
    if mode == "nolink":
        sys.exit(4)
    print("Opening browser to sign in\nIf the browser did not open, visit:\n"
          "\033[1mhttps://claude.ai/oauth/authorize?code=true&state=state-12345678\033[0m\nPaste code here > ", flush=True)
    if mode == "quit":
        sys.exit(3)
    line = sys.stdin.readline().strip()
    if mode == "noise":
        print("Error: tok-SECRET-noise at https://claude.ai/x?state=s <b>boom</b>")
        sys.exit(2)
    if line != GOOD:
        print("Couldn't log in: That code wasn't accepted. tok-SECRET-leak <b>x</b>")
        sys.exit(1)
    who = json.load(open(os.path.join(os.path.dirname(MODE), "claude-as"))) if os.path.exists(
        os.path.join(os.path.dirname(MODE), "claude-as")) else ACCT
    json.dump({"oauthAccount": who, "numStartups": 1}, open(os.path.join(d, ".claude.json"), "w"))
    if mode == "nokeychain":
        sys.exit(0)
    service = "Claude Code-credentials-" + hashlib.sha256(d.encode()).hexdigest()[:8]
    items = json.load(open(KEYCHAIN)) if os.path.exists(KEYCHAIN) else []
    items.append({"s": service, "a": "me", "p": json.dumps({"claudeAiOauth": OAUTH})})
    json.dump(items, open(KEYCHAIN, "w"))
    print("Login successful.")
    sys.exit(0)
sys.exit(9)
'''


class AddBase(suite.SelfRunBase):
    """A self-run Claude core on A, a fake `claude` that adds carol, and inherited variables that must not leak."""

    def setUp(self):
        super().setUp()
        bin_ = self.keychain.parent / "bin"
        self.claude_log, self.mode = self.keychain.parent / "claude.log", self.keychain.parent / "claude-mode"
        fake = bin_ / "claude"
        fake.write_text(FAKE_CLAUDE % (str(self.keychain), str(self.claude_log), str(self.mode), ACCT_C, OAUTH_C, GOOD,
                                       tuple(LEAKY)))
        fake.chmod(0o700)
        env = mock.patch.dict(os.environ, LEAKY)
        env.start()
        self.addCleanup(env.stop)
        self.signin_dir, self.staging = claude_add.paths(self.ws)
        self.addCleanup(handoff.cancel, self.signin_dir)
        self.post()

    def add(self, **kw):
        kw.setdefault("source_message_id", "$add")
        menus = [i for i, c in enumerate(self.fake.cards()) if c["id"] == acc.CARD_ID]
        return self.tap("Add account", event=f"$card{menus[-1] + 1}", **kw)

    def code_card(self):
        calls = [i for i, c in enumerate(self.fake.calls) if c[1]["extra_content"][ac.CARD_KEY]["id"] == acc.ADD_CARD_ID]
        return self.fake.cards()[calls[-1]], f"$card{calls[-1] + 1}"

    def submit(self, code=GOOD, *, sealed=True, kept=True, event=None, binding=None):
        card, eid = self.code_card()
        click = {"card_id": acc.ADD_CARD_ID, "action": acc.SUBMIT_WORDS}
        if kept:
            value = card_seal.seal(card["input"]["seal"]["key"], code,
                                   binding or card_seal.binding(acc.ADD_CARD_ID, acc.SUBMIT_WORDS)) if sealed else code
            click["input_ref"] = card_input.put(self.ws / "state", {"code": value}, click)
        # The line both s.space clients send for a tap that hands over a sealed value.
        return self.tap(acc.SUBMIT_WORDS + ": hidden", event=event or eid, card_id=acc.ADD_CARD_ID,
                        card_click=json.dumps(click), source_message_id="$submit")

    def logins(self):
        lines = self.claude_log.read_text().splitlines() if self.claude_log.exists() else []
        return [json.loads(x) for x in lines]

    def pids(self):
        return json.loads((self.signin_dir / "pids.json").read_text())

    def gone(self, entry):
        for _ in range(100):
            if not handoff.born(entry[0]):
                return True
            time.sleep(0.05)
        return False

    def left_nothing(self):
        self.assertFalse(self.signin_dir.exists(), "the sign-in's folder, its key and FIFO are gone")
        self.assertFalse(self.staging.exists(), "the new folder is gone")
        self.assertFalse([i for i in self.items() if i["s"] == signins.staging_service(self.staging, self.cdir)])

    def tearDown(self):
        seen = "".join(self.outputs) + json.dumps([c[1] for c in self.fake.calls])
        for path in self.ws.rglob("*"):
            if path.is_file() and path.name != "code":
                seen += path.read_text(errors="replace")
        self.assertFalse([s for s in (GOOD, WRONG, "tok-SECRET-env") if s in seen], "a code reached an output or file")
        super().tearDown()


class Add(AddBase):
    def test_the_tap_starts_an_isolated_sign_in_and_shows_its_page_and_a_sealed_box(self):
        rc, out = self.add()
        self.assertEqual((rc, out["status"]), (0, "started"))
        card, _ = self.code_card()
        self.assertIsNone(ac.problem(card))
        self.assertEqual(card["input"]["seal"]["alg"], card_seal.ALG)
        self.assertEqual([b["label"] for b in card["buttons"]], ["Open sign-in page", "Submit code", "Cancel"])
        self.assertEqual(card["buttons"][0]["url"], "https://claude.ai/oauth/authorize?code=true&state=state-12345678")
        self.assertNotIn("Settings", json.dumps(card))
        login = self.logins()[0]
        self.assertEqual(login["argv"], ["auth", "login", "--claudeai"])
        self.assertEqual((login["dir"], login["browser"], login["inherited"]), (str(self.staging), "/usr/bin/true", []))
        self.assertEqual(os.path.realpath(login["cwd"]), os.path.realpath(self.signin_dir), "never a repo dir")
        for d in (self.staging, self.staging.parent, self.signin_dir):
            self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700, d)
        argv = self.launch.calls[-1][0]
        self.assertEqual(argv[argv.index("--nonce") + 1], card["buttons"][1]["command"].rsplit(".", 1)[1])
        self.assertTrue(self.launch.calls[-1][1]["start_new_session"])

    def test_the_right_code_saves_the_account_and_switches_nothing(self):
        before = (self.item(self.service), (self.cdir / ".claude.json").read_text())
        self.add()
        code_event = self.code_card()[1]
        rc, out = self.submit()
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertEqual(out["say"], "Added carol@example.org · Carol Co. It's saved and not in use yet.")
        key = signins.account_digest(ACCT_C)
        self.assertEqual(json.loads(self.item(signins.SAVED_SERVICE, key)), OAUTH_C)
        self.assertEqual(json.loads((self.ws / "state" / "claude-signins.json").read_text())["accounts"][key]["label"],
                         "carol@example.org · Carol Co")
        self.assertEqual((self.item(self.service), (self.cdir / ".claude.json").read_text()), before, "not switched")
        self.left_nothing()
        done, menu = self.fake.cards()[-2:]
        self.assertEqual((done["id"], done["state"], done["text"]), (acc.ADD_CARD_ID, "done", out["say"]))
        self.assertEqual(menu["id"], acc.CARD_ID)
        self.assertIn("carol@example.org · Carol Co", [i["label"] for i in suite.account_menu(menu)])
        self.assertEqual(self.fake.calls[-2][1]["reply_to"], code_event, "the outcome takes the code card's place")

    def test_an_existing_saved_copy_of_the_same_account_is_replaced(self):
        key = signins.account_digest(ACCT_C)
        old = dict(OAUTH_C, accessToken="tok-old", refreshToken="tok-old-r")
        signins._keep(self.ws, signins._index(self.ws), key, signins._identity(ACCT_C), old)
        self.add()
        rc, out = self.submit()
        self.assertEqual(rc, 0, out)
        self.assertIn("It replaces the sign-in saved for it before.", out["say"])
        self.assertEqual(json.loads(self.item(signins.SAVED_SERVICE, key)), OAUTH_C)

    def test_a_refused_code_ends_the_sign_in_and_saves_nothing(self):
        self.add()
        claude = self.pids()["claude"]
        rc, out = self.submit(WRONG)
        self.assertEqual((rc, out["status"]), (1, "refused"))
        self.assertIn(claude_add.REASONS[handoff.REFUSED_CODE], out["say"])
        self.assertIn("Nothing changed in the core.", out["say"])
        self.assertTrue(self.gone(claude))
        self.assertIsNone(self.item(signins.SAVED_SERVICE, signins.account_digest(ACCT_C)))
        self.left_nothing()
        self.assertEqual(self.fake.cards()[-1]["state"], "error")

    def test_a_real_length_sealed_code_is_opened_and_a_dummy_is_refused_cleanly(self):
        dummy = "d" * 56 + "#" + "s" * 64            # a sign-in code's length: sealed, about 291 characters
        self.add()
        card, _ = self.code_card()
        sealed = card_seal.seal(card["input"]["seal"]["key"], dummy,
                                card_seal.binding(acc.ADD_CARD_ID, acc.SUBMIT_WORDS))
        self.assertEqual(len(sealed), 291)
        claude = self.pids()["claude"]
        rc, out = self.submit(dummy)
        self.assertEqual((rc, out["status"]), (1, "refused"))
        self.assertIn(claude_add.REASONS[handoff.REFUSED_CODE], out["say"], "opened and handed to the sign-in")
        self.assertTrue(self.gone(claude))
        self.assertIsNone(self.item(signins.SAVED_SERVICE, signins.account_digest(ACCT_C)))
        self.left_nothing()
        seen = "".join(self.outputs) + json.dumps([c[1] for c in self.fake.calls])
        seen += "".join(p.read_text(errors="replace") for p in self.ws.rglob("*") if p.is_file() and p.name != "code")
        self.assertNotIn(dummy, seen, "the code reached no output, card or file")

    def test_a_missing_or_unsealed_value_is_dropped_unread_and_ends_the_sign_in(self):
        self.assertIn("can't send the sign-in code securely yet", claude_add.NO_VALUE)
        self.assertIn("Finish on the computer that runs the core", claude_add.NO_VALUE)
        self.assertNotIn("web app", claude_add.NO_VALUE)
        for name, kw, words in (("no value", {"kept": False}, claude_add.NO_VALUE),
                                ("plain text", {"sealed": False}, claude_add.UNSEALED),
                                ("another card's binding", {"binding": card_seal.binding("x", "y")}, claude_add.UNSEALED)):
            with self.subTest(name):
                self.add(source_message_id=f"$add-{name}")
                claude = self.pids()["claude"]
                rc, out = self.submit(**kw)
                self.assertEqual((rc, out["say"]), (1, words))
                self.assertNotIn("message", out["say"])
                self.assertTrue(self.gone(claude))
                self.left_nothing()
                self.assertEqual([x["argv"][:2] for x in self.logins()].count(["auth", "status"]), 0)

    def test_what_the_cli_prints_never_reaches_the_card(self):
        for mode, code, reason in (("ok", WRONG, handoff.REFUSED_CODE), ("noise", GOOD, handoff.ENDED)):
            with self.subTest(mode):
                self.mode.write_text(mode)
                self.add(source_message_id=f"$add-{mode}")
                rc, out = self.submit(code)
                self.assertEqual((rc, out["say"]), (1, claude_add.FAILED % claude_add.REASONS[reason]))
                shown = json.dumps([c[1] for c in self.fake.calls]) + "".join(self.outputs)
                for printed in ("tok-SECRET", "<b>", "boom", "Couldn't log in", "Error:"):
                    self.assertNotIn(printed, shown)

    def test_a_code_without_its_state_is_refused_before_it_reaches_the_cli(self):
        # It fits the handoff's CODE_RE; only the code#state shape check keeps it from the CLI.
        self.add()
        claude = self.pids()["claude"]
        rc, out = self.submit("good-code-without-its-state")
        self.assertEqual((rc, out["say"]), (1, claude_add.BAD))
        self.assertTrue(handoff.CODE_RE.fullmatch("good-code-without-its-state"))
        self.assertTrue(self.gone(claude))
        self.left_nothing()

    def test_cancel_ends_the_sign_in_and_says_nothing_changed(self):
        self.add()
        pids = self.pids()
        card, eid = self.code_card()
        rc, out = self.tap(acc.CANCEL_WORDS, event=eid, card_id=acc.ADD_CARD_ID, source_message_id="$cancel")
        self.assertEqual((rc, out["say"]), (0, claude_add.CANCELLED))
        self.assertTrue(self.gone(pids["claude"]) and self.gone(pids["supervisor"]))
        self.left_nothing()
        self.assertEqual((self.fake.cards()[-1]["id"], self.fake.cards()[-1]["state"]), (acc.ADD_CARD_ID, "expired"))

    def test_the_wait_ends_unfinished_and_the_watch_tells_the_owner(self):
        self.add()
        pids = self.pids()
        nonce = self.code_card()[0]["buttons"][1]["command"].rsplit(".", 1)[1]
        clock = iter(range(0, 10 ** 6, 400)).__next__
        out = self.watch(nonce, clock)
        self.assertEqual((out["status"], out["say"]), ("expired", claude_add.EXPIRED))
        self.assertTrue(self.gone(pids["claude"]))
        self.left_nothing()
        self.assertEqual((self.fake.cards()[-1]["id"], self.fake.cards()[-1]["state"]), (acc.ADD_CARD_ID, "expired"))
        # A watch whose sign-in a tap already handled says nothing.
        self.add(source_message_id="$add2")
        nonce = self.code_card()[0]["buttons"][1]["command"].rsplit(".", 1)[1]
        self.submit()
        calls = len(self.fake.calls)
        self.assertEqual(self.watch(nonce, clock)["status"], "gone")
        self.assertEqual(len(self.fake.calls), calls)

    def watch(self, nonce, clock):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            acc.main(["--workspace", str(self.ws), "add-watch", "--room", suite.DM, "--nonce", nonce, "--event", "$x"],
                     core=suite.CORE, execute=lambda *a, **k: self.fake.execute(*a, **k), sleep=lambda s: None,
                     clock=clock)
        self.outputs.append(buf.getvalue())
        return json.loads(buf.getvalue())

    def test_a_crashed_adds_leftovers_go_with_the_next_card(self):
        self.add()
        pids = self.pids()
        for entry in (pids["supervisor"], pids["claude"]):
            os.kill(entry[0], signal.SIGKILL)
        self.assertTrue(self.gone(pids["claude"]))
        service = signins.staging_service(self.staging, self.cdir)
        self.keychain.write_text(json.dumps(self.items() + [{"s": service, "a": "me", "p": "{}"}]))
        self.post()
        self.left_nothing()

    def nonce(self):
        return self.code_card()[0]["buttons"][1]["command"].rsplit(".", 1)[1]

    def test_a_second_add_replaces_the_one_still_waiting(self):
        self.add()
        first, old_nonce, old_event = self.pids(), self.nonce(), self.code_card()[1]
        rc, out = self.add(source_message_id="$again")
        self.assertEqual((rc, out["status"]), (0, "started"), out)
        self.assertTrue(self.gone(first["claude"]) and self.gone(first["supervisor"]), "the old sign-in is ended")
        self.assertNotEqual(self.nonce(), old_nonce)
        self.assertTrue(handoff.waiting(self.signin_dir))
        # The old card, updated in place: no box and no buttons, saying it was replaced.
        shown = [(c, call[1]["reply_to"]) for c, call in zip(self.fake.cards(), self.fake.calls)
                 if c["id"] == acc.ADD_CARD_ID and call[1]["reply_to"] == old_event]
        self.assertEqual(len(shown), 1, shown)
        old_card = shown[0][0]
        self.assertEqual((old_card["state"], old_card["header"]["status"]["label"], old_card["text"]),
                         ("expired", "Replaced", claude_add.REPLACED))
        self.assertFalse(old_card.get("buttons") or old_card.get("input"), "nothing on it to tap or type in")
        self.assertIsNone(ac.problem(old_card))
        logins = len(self.logins())
        rc, out = self.submit(event=old_event)
        self.assertNotIn(out.get("status"), ("done", "started"), "the old card takes nothing")
        self.assertEqual(len(self.logins()), logins)
        self.assertTrue(handoff.waiting(self.signin_dir), "and leaves the new sign-in waiting")
        rc, out = self.submit()
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.left_nothing()

    def test_a_replaced_card_that_cannot_be_updated_is_logged_and_the_new_add_goes_on(self):
        self.add()
        old_event, real = self.code_card()[1], acc._post

        def post(*a, **k):
            return {"status": "failed", "why": "no lane"} if k.get("reply_to") == old_event else real(*a, **k)
        with mock.patch.object(acc, "_post", post):
            rc, out = self.add(source_message_id="$again")
        self.assertEqual((rc, out["status"]), (0, "started"), out)
        self.assertIn("the replaced card was not updated (no lane)",
                      (self.ws / "logs" / "account-card.log").read_text())

    def test_a_replacement_whose_card_cannot_be_shown_points_at_no_card(self):
        self.add()
        old_event, real = self.code_card()[1], acc._post

        def post(ws, room, body, card, *a, **k):
            return {"status": "failed", "why": "no lane"} if card.get("input") else real(ws, room, body, card, *a, **k)
        with mock.patch.object(acc, "_post", post):
            rc, out = self.add(source_message_id="$again")
        self.assertEqual((rc, out["status"], out["say"]), (1, "failed", acc.NOT_SHOWN_AGAIN), out)
        self.assertIn("Tap Add account… to start again", out["say"])
        notice = [c for c, call in zip(self.fake.cards(), self.fake.calls)
                  if call[1].get("reply_to") == old_event]
        self.assertEqual([c["text"] for c in notice], [claude_add.REPLACED])
        self.assertNotIn("newer one", notice[0]["text"], "no newer card exists to point at")
        self.left_nothing()

    def test_a_card_is_noted_only_for_the_sign_in_still_waiting(self):
        self.add()
        self.assertFalse(claude_add.remember_card(self.ws, "0" * 16, "$other"), "not the one waiting")
        self.assertFalse(claude_add.remember_card(self.ws, "", "$other"))
        with mock.patch.object(handoff.detached_login, "write_private", side_effect=OSError):
            self.assertFalse(claude_add.remember_card(self.ws, self.nonce(), "$x"))
        self.assertTrue(claude_add.remember_card(self.ws, self.nonce(), self.code_card()[1]))

    def test_an_add_after_a_cancel_or_an_expiry_starts_again(self):
        self.add()
        self.tap(acc.CANCEL_WORDS, event=self.code_card()[1], card_id=acc.ADD_CARD_ID, source_message_id="$cancel")
        self.left_nothing()
        rc, out = self.add(source_message_id="$after-cancel")
        self.assertEqual((rc, out["status"]), (0, "started"), out)
        clock = iter(range(0, 10 ** 6, 400)).__next__
        self.assertEqual(self.watch(self.nonce(), clock)["status"], "expired")
        self.left_nothing()
        rc, out = self.add(source_message_id="$after-expiry")
        self.assertEqual((rc, out["status"]), (0, "started"), out)
        rc, out = self.submit()
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.left_nothing()

    def test_an_add_during_a_switch_is_refused(self):
        from file_lock import locked_file
        with locked_file(self.ws.joinpath(*signins.LOCK), create_mode=0o600):
            rc, out = self.add(source_message_id="$during")
        self.assertEqual((rc, out["say"]), (1, claude_add.SWITCHING))
        self.assertFalse(self.signin_dir.exists() or self.staging.exists())

    def test_a_console_account_is_not_added(self):
        self.mode.write_text("console")
        self.add()
        rc, out = self.submit()
        self.assertEqual((rc, out["say"]), (1, claude_add.NOT_SUBSCRIPTION))
        self.assertIsNone(self.item(signins.SAVED_SERVICE, signins.account_digest(ACCT_C)))
        self.left_nothing()


class BoxKind(AddBase):
    """The box's buttons carry their own command kind, and a box posted with the earlier kind still works."""

    def commands(self):
        return {b["label"]: ac.parse_reply(b["command"]) for b in self.code_card()[0]["buttons"] if b.get("command")}

    def routed(self, said=acc.SUBMIT_WORDS + ": hidden", **kw):
        """What `agent_card.py click` answers for the Submit tap as the task watcher reads it."""
        eid = self.code_card()[1]
        click = {"card_id": acc.ADD_CARD_ID, "action": acc.SUBMIT_WORDS}
        path = self.ws / "routed.txt"
        fields = dict(reply_to_event=eid, card_click=json.dumps(click), source_message_id="$routed")
        path.write_text(suite.task(said, **{**fields, **kw}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(ac, "lane_owner", lambda ws, default="": lambda lane: suite.OWNER):
            ac.main(["click", "--task-file", str(path), "--workspace", str(self.ws)])
        return json.loads(out.getvalue())

    def saved(self):
        return self.item(signins.SAVED_SERVICE, signins.account_digest(ACCT_C))

    def test_the_boxs_buttons_are_not_account_commands_and_the_tap_reaches_this_script_with_the_code(self):
        self.add()
        got = self.commands()
        self.assertEqual({c.kind for c in got.values()}, {acc.INPUT_KIND})
        self.assertNotEqual(acc.INPUT_KIND, acc.KIND)
        self.assertRegex(got[acc.SUBMIT_WORDS].verb, r"code\.[0-9a-f]{16}")
        self.assertRegex(got[acc.CANCEL_WORDS].verb, r"cancel\.[0-9a-f]{16}")
        self.assertEqual(self.routed(), {"status": "command", "card": acc.INPUT_KIND, "run": acc.HANDLER})
        rc, out = self.submit()
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertEqual(json.loads(self.saved()), OAUTH_C)

    def test_both_api_key_boxes_carry_the_same_kind(self):
        seal = {"alg": ac.SEAL_ALG, "key": "B" + "k" * 86}
        for provider in (None, acc.codex_keys.KIND):
            card = acc.key_card("0123456789abcdef", seal, 2e9, provider)[1]
            self.assertEqual({ac.parse_reply(b["command"]).kind for b in card["buttons"]}, {"account-input"})

    def test_a_box_posted_with_the_earlier_kind_still_takes_its_code_and_its_cancel(self):
        for name, finish in (("code", lambda: self.submit()),
                             ("cancel", lambda: self.tap(acc.CANCEL_WORDS, event=self.code_card()[1],
                                                         card_id=acc.ADD_CARD_ID, source_message_id="$cancel"))):
            with self.subTest(name), mock.patch.object(acc, "INPUT_KIND", acc.KIND):
                self.add(source_message_id=f"$add-{name}")
                self.assertEqual({c.kind for c in self.commands().values()}, {acc.KIND})
            with self.subTest(name):
                self.assertEqual(self.routed(), {"status": "command", "card": acc.KIND, "run": acc.HANDLER})
                rc, out = finish()
                self.assertEqual(rc, 0, out)
                self.assertEqual(out["say"], claude_add.CANCELLED if name == "cancel" else
                                 "Added carol@example.org · Carol Co. It's saved and not in use yet.")

    def test_a_tap_that_is_not_the_owners_click_on_this_box_is_refused_and_saves_nothing(self):
        self.add()
        card, eid = self.code_card()
        other = json.dumps({"card_id": acc.CARD_ID, "action": acc.SUBMIT_WORDS})
        for name, kw in (("another sender", {"user": "@mallory:example.org"}),
                         ("another card's id", {"card_click": other}),
                         ("the button's text typed, no click", {"card_click": "", "said": acc.SUBMIT_WORDS}),
                         ("the command typed, no click", {"card_click": "", "said": card["buttons"][1]["command"]}),
                         ("another event", {"reply_to_event": "$nothing"})):
            with self.subTest(name):
                self.assertEqual(self.routed(**kw)["status"], ac.FORGED)
        rc, out = self.tap(acc.SUBMIT_WORDS + ": hidden", event=eid, card_id=acc.ADD_CARD_ID, user="@mallory:example.org",
                           source_message_id="$forged")
        self.assertEqual(out["status"], ac.FORGED)
        self.assertTrue(handoff.waiting(self.signin_dir), "the sign-in still waits for its owner")
        self.assertIsNone(self.saved())

    def test_a_tap_on_a_box_a_newer_one_replaced_is_refused_as_stale(self):
        self.add()
        first = self.code_card()[1]
        self.post()
        self.add(source_message_id="$add2")
        self.assertNotEqual(self.code_card()[1], first)
        rc, out = self.submit(event=first)
        self.assertIn("out of date, so I didn't act on that tap", out["say"])
        self.assertEqual(self.fake.cards()[-1]["id"], acc.CARD_ID, "the current account card, not a second box")
        self.assertIsNone(self.saved())


class AddEdges(AddBase):
    """Each other end of an add says what happened, and leaves nothing behind."""

    def test_where_no_sign_in_can_wait_nothing_is_touched(self):
        with mock.patch.object(handoff, "available", return_value=False), \
                mock.patch.object(claude_add, "_forget_card", side_effect=AssertionError), \
                mock.patch.object(handoff, "end", side_effect=AssertionError):
            for _ in range(2):  # the second try says the same
                with self.assertRaisesRegex(claude_add.Refused, "not available on Windows"):
                    claude_add.begin(self.ws, self.cdir)
        self.assertFalse(self.staging.exists())
        self.assertFalse(self.signin_dir.exists())

    def reply(self, verb, cdir=None, **headers):
        import contextlib
        import io
        buf = io.StringIO()
        heads = {"channel_id": suite.DM, "reply_to_event": "$x", "source_message_id": "$m", **headers}
        with contextlib.redirect_stdout(buf):
            rc = acc.add_reply(self.ws, heads, verb, cdir or self.cdir, core=suite.CORE,
                               execute=lambda *a, **k: self.fake.execute(*a, **k), popen=self.launch)
        self.outputs.append(buf.getvalue())
        return rc, json.loads(buf.getvalue())

    def test_an_add_of_the_account_in_use_adds_nothing_and_switches_nothing(self):
        (self.mode.parent / "claude-as").write_text(json.dumps(suite.ACCT_A))
        before = (self.item(self.service), self.item(signins.SAVED_SERVICE, signins.account_digest(suite.ACCT_A)))
        self.add()
        rc, out = self.submit()
        self.assertEqual((rc, out["say"]), (1, claude_add.IN_USE))
        self.assertEqual((self.item(self.service), self.item(signins.SAVED_SERVICE, signins.account_digest(suite.ACCT_A))),
                         before)
        self.left_nothing()

    def test_a_sign_in_that_leaves_no_keychain_item_or_no_answer_is_not_added(self):
        for mode, words in (("nokeychain", "the new sign-in is not in the Keychain"),
                            ("badstatus", claude_add.NOT_SUBSCRIPTION)):
            with self.subTest(mode):
                self.mode.write_text(mode)
                self.add(source_message_id=f"$add-{mode}")
                rc, out = self.submit()
                self.assertEqual(rc, 1)
                self.assertIn(words, out["say"])
                self.left_nothing()

    def test_a_sign_in_that_gives_no_link_or_cannot_seal_starts_nothing(self):
        self.mode.write_text("nolink")
        rc, out = self.add()
        self.assertEqual(rc, 1)
        self.assertIn("gave no link", out["say"])
        self.left_nothing()
        self.mode.write_text("ok")
        with mock.patch.object(card_seal, "new_key", side_effect=ImportError("no cryptography")):
            rc, out = self.add(source_message_id="$add-noseal")
        self.assertEqual((rc, out["say"]), (1, claude_add.NO_SEAL))
        self.left_nothing()

    def test_a_folder_that_would_be_the_cores_own_is_refused(self):
        rc, out = self.reply(acc.ADD, cdir=self.staging)
        self.assertEqual(rc, 1)
        self.assertIn("NotAdded", out["say"])
        self.assertFalse(self.signin_dir.exists())

    def test_a_card_that_cannot_be_shown_ends_the_sign_in(self):
        self.fake.execute = lambda *a, **k: {"is_error": True, "code": "M_FORBIDDEN"}
        rc, out = self.reply(acc.ADD)
        self.assertEqual((rc, out["say"]), (1, acc.NOT_SHOWN))
        self.left_nothing()

    def test_no_watch_still_shows_the_card_and_the_next_card_cleans_up(self):
        def no_launch(*a, **k):
            raise OSError("no nohup")
        self.launch = no_launch
        rc, out = self.reply(acc.ADD)
        self.assertEqual((rc, out["status"]), (0, "started"))
        self.assertIn("no watch on the sign-in (OSError)", (self.ws / "logs" / "account-card.log").read_text())

    def test_a_late_cancel_or_code_for_another_sign_in_changes_nothing(self):
        rc, out = self.reply("cancel.0123456789abcdef")
        self.assertEqual((rc, out["say"]), (0, acc.ALREADY_ENDED))
        self.add()
        rc, out = self.reply("code.0123456789abcdef")
        self.assertEqual((rc, out["say"]), (1, claude_add.STALE))
        self.assertTrue(handoff.waiting(self.signin_dir), "the sign-in waiting now is untouched")

    def test_a_sign_in_the_cli_quit_is_told_and_cleaned_up(self):
        self.mode.write_text("quit")
        try:
            got = claude_add.begin(self.ws, self.cdir)
        except claude_add.Refused:
            self.skipTest("the CLI quit before its link was read")
        out = claude_add.watch(self.ws, self.cdir, got["nonce"], sleep=lambda s: time.sleep(0.05))
        self.assertEqual(out, {"outcome": "ended", "words": claude_add.ENDED})
        self.left_nothing()

    def test_a_cleanup_that_fails_is_logged_and_the_next_sweep_finishes_it(self):
        self.add()
        nonce = self.code_card()[0]["buttons"][1]["command"].rsplit(".", 1)[1]
        with mock.patch.object(signins, "drop_staging", side_effect=signins.KeychainError("security exited 1")):
            self.assertTrue(claude_add.end(self.ws, self.cdir, nonce, acc._log(self.ws)))
        self.assertIn("was not cleaned (KeychainError)", (self.ws / "logs" / "account-card.log").read_text())
        self.assertTrue(self.staging.exists())
        from file_lock import locked_file
        with locked_file(self.ws.joinpath(*claude_add.LOCK), create_mode=0o600):
            self.assertFalse(claude_add.sweep(self.ws, self.cdir), "a sweep never waits on another add step")
        self.assertTrue(claude_add.sweep(self.ws, self.cdir))
        self.left_nothing()

    def test_a_watch_for_a_nonce_that_is_not_one_is_refused(self):
        rc, out = self.run_(["add-watch", "--room", suite.DM, "--nonce", "../x", "--event", "$x"])
        self.assertEqual(rc, 2)

    def test_adopt_refuses_what_it_cannot_prove(self):
        staging = self.keychain.parent / "staging"
        staging.mkdir()
        with self.assertRaises(signins.NotAdded):
            signins.adopt(self.ws, staging, self.cdir)          # names no account
        (staging / ".claude.json").write_text(json.dumps({"oauthAccount": ACCT_C}))
        with self.assertRaises(signins.NotAdded):
            signins.adopt(self.ws, staging, self.cdir)          # no item in the Keychain
        service = signins.staging_service(staging, self.cdir)
        self.keychain.write_text(json.dumps(self.items() + [{"s": service, "a": "me", "p": json.dumps(
            {"claudeAiOauth": suite.OAUTH_A})}]))
        with self.assertRaises(signins.NotAdded):
            signins.adopt(self.ws, staging, self.cdir)          # A's own token: saved for another account
        with mock.patch.object(signins, "_security", return_value=mock.Mock(returncode=1)):
            with self.assertRaises(signins.KeychainError):
                signins.drop_staging(staging, self.cdir)
        signins.drop_staging(staging, self.cdir)
        self.assertFalse(staging.exists())


class PartialSave(AddBase):
    """The saved item is written but the list of saved accounts is not: put back, or listed on the next card."""

    def failing_index(self):
        real = signins._write_index

        def write(ws, accounts):
            if signins.account_digest(ACCT_C) in accounts:
                raise OSError("read-only")
            return real(ws, accounts)
        return mock.patch.object(signins, "_write_index", write)

    def key(self):
        return signins.account_digest(ACCT_C)

    def test_a_new_account_whose_list_write_fails_is_taken_back_out(self):
        self.add()
        with self.failing_index():
            rc, out = self.submit()
        self.assertEqual((rc, out["say"]), (1, signins.NOT_LISTED))
        self.assertIsNone(self.item(signins.SAVED_SERVICE, self.key()))
        self.assertNotIn(self.key(), signins._index(self.ws))
        self.left_nothing()

    def test_a_replaced_copy_is_put_back_when_the_list_write_fails(self):
        old = dict(OAUTH_C, accessToken="tok-old", refreshToken="tok-old-r")
        signins._keep(self.ws, signins._index(self.ws), self.key(), signins._identity(ACCT_C), old)
        self.add()
        with self.failing_index():
            rc, out = self.submit()
        self.assertEqual((rc, out["say"]), (1, signins.NOT_LISTED))
        self.assertEqual(json.loads(self.item(signins.SAVED_SERVICE, self.key())), old)

    def test_an_item_that_cannot_be_put_back_is_listed_by_the_next_card(self):
        self.add()
        with self.failing_index(), mock.patch.object(signins, "_put_back", return_value=False):
            rc, out = self.submit()
        self.assertEqual((rc, out["say"]), (1, signins.LISTED_LATER.format(label="carol@example.org · Carol Co")))
        self.assertTrue(self.ws.joinpath(*signins.PENDING).exists())
        self.post()
        self.assertEqual(signins._index(self.ws)[self.key()]["label"], "carol@example.org · Carol Co")
        self.assertFalse(self.ws.joinpath(*signins.PENDING).exists())
        self.assertIn("carol@example.org · Carol Co", [i["label"] for i in suite.account_menu(self.fake.cards()[-1])])

    def test_an_add_whose_intent_cannot_be_recorded_writes_nothing(self):
        self.add()
        with mock.patch.object(signins, "_intend", side_effect=OSError("read-only")):
            rc, out = self.submit()
        self.assertEqual(rc, 1)
        self.assertIn("my list of saved accounts can't be written", out["say"])
        self.assertIsNone(self.item(signins.SAVED_SERVICE, self.key()))
        self.left_nothing()

    def test_a_crash_between_the_keychain_and_the_list_is_finished_by_the_next_card(self):
        self.add()
        with mock.patch.object(signins, "_write_index", side_effect=KeyboardInterrupt("killed")):
            with self.assertRaises(KeyboardInterrupt):
                self.submit()
        self.assertEqual(json.loads(self.item(signins.SAVED_SERVICE, self.key())), OAUTH_C, "the item was written")
        self.assertNotIn(self.key(), signins._index(self.ws))
        intent = json.loads(self.ws.joinpath(*signins.PENDING).read_text())[self.key()]
        self.assertEqual(sorted(intent), ["account", "fp"])
        self.post()                     # a fresh card after the crash
        self.assertEqual(signins._index(self.ws)[self.key()]["label"], "carol@example.org · Carol Co")
        self.assertFalse(self.ws.joinpath(*signins.PENDING).exists())
        card = self.fake.cards()[-1]
        self.assertIn(signins.FINISHED.format(labels="carol@example.org · Carol Co"), card["text"])
        self.assertIn("carol@example.org · Carol Co", [i["label"] for i in suite.account_menu(card)])
        self.post()
        self.assertNotIn("cut off", self.fake.cards()[-1]["text"], "told once")

    def test_an_intent_left_before_the_keychain_write_lists_nothing(self):
        signins._intend(self.ws, self.key(), {"account": signins._identity(ACCT_C), "fp": "0" * 16})
        self.post()
        self.assertNotIn(self.key(), signins._index(self.ws))
        self.assertFalse(self.ws.joinpath(*signins.PENDING).exists())
        self.assertNotIn("cut off", self.fake.cards()[-1]["text"])

    def test_a_keychain_write_that_fails_is_told_as_such(self):
        self.add()
        with mock.patch.object(signins, "_write", side_effect=signins.KeychainError("it did not read back")):
            rc, out = self.submit()
        self.assertEqual((rc, out["say"]), (1, signins.NOT_KEPT))
        self.assertIsNone(self.item(signins.SAVED_SERVICE, self.key()))
        self.assertFalse(self.ws.joinpath(*signins.PENDING).exists())

    def test_a_keychain_write_and_rollback_that_cannot_be_confirmed_is_told_unconfirmed(self):
        self.add()
        with mock.patch.object(signins, "_write", side_effect=signins.KeychainError("it did not read back")), \
                mock.patch.object(signins, "_put_back", return_value=False):
            rc, out = self.submit()
        self.assertEqual((rc, out["say"]), (1, signins.UNCONFIRMED.format(label="carol@example.org · Carol Co")))
        self.assertIn("couldn't confirm the new sign-in for carol@example.org · Carol Co", out["say"])
        self.assertNotIn("is saved", out["say"])
        self.assertTrue(self.ws.joinpath(*signins.PENDING).exists(), "the next card checks the Keychain")
        self.post()
        self.assertNotIn(self.key(), signins._index(self.ws), "nothing was written, so nothing is listed")
        self.assertNotIn("cut off", self.fake.cards()[-1]["text"])

    def test_a_list_write_whose_rollback_cannot_be_verified_says_saved_only_when_a_fresh_read_shows_it(self):
        label = "carol@example.org · Carol Co"
        removed = lambda key, previous: signins._delete(signins.SAVED_SERVICE, key) or False   # noqa: E731
        for name, put_back, words in (("rollback removed it", removed, signins.UNCONFIRMED),
                                      ("still there", lambda key, previous: False, signins.LISTED_LATER)):
            with self.subTest(name):
                self.add(source_message_id=f"$add-{name}")
                with self.failing_index(), mock.patch.object(signins, "_put_back", put_back):
                    rc, out = self.submit()
                self.assertEqual((rc, out["say"]), (1, words.format(label=label)))
                self.post()
                listed = self.key() in signins._index(self.ws)
                self.assertEqual(listed, words is signins.LISTED_LATER)
                if listed:
                    signins.forget(self.ws, self.ws / "no-sign-in", self.key())
        with mock.patch.object(signins, "_read", side_effect=signins.KeychainError("locked")):
            self.assertFalse(signins._holds_saved(self.key(), "0" * 16), "an unreadable Keychain is never 'saved'")

    def test_a_replace_whose_rollback_left_the_previous_copy_is_not_told_saved(self):
        label = "carol@example.org · Carol Co"
        old = dict(OAUTH_C, accessToken="tok-old", refreshToken="tok-old-r")
        signins._keep(self.ws, signins._index(self.ws), self.key(), signins._identity(ACCT_C), old)
        restored = lambda key, previous: signins._write(signins.SAVED_SERVICE, key, previous) or False  # noqa: E731
        self.add()
        with self.failing_index(), mock.patch.object(signins, "_put_back", restored):
            rc, out = self.submit()
        self.assertEqual(json.loads(self.item(signins.SAVED_SERVICE, self.key())), old, "the previous copy is back")
        self.assertEqual((rc, out["say"]), (1, signins.UNCONFIRMED.format(label=label)))
        self.post()
        self.assertEqual(signins._index(self.ws)[self.key()]["fps"], [signins._fp(old)], "the new one is not listed")
        self.assertNotIn("cut off", self.fake.cards()[-1]["text"])

    def test_a_replace_cut_off_before_the_keychain_write_lists_nothing_new(self):
        old = dict(OAUTH_C, accessToken="tok-old", refreshToken="tok-old-r")
        signins._keep(self.ws, signins._index(self.ws), self.key(), signins._identity(ACCT_C), old)
        real = signins._write

        def write(service, account, secret):
            if service == signins.SAVED_SERVICE:
                raise KeyboardInterrupt("killed")
            return real(service, account, secret)
        self.add()
        with mock.patch.object(signins, "_write", write), self.assertRaises(KeyboardInterrupt):
            self.submit()
        self.assertEqual(json.loads(self.item(signins.SAVED_SERVICE, self.key())), old, "never written")
        self.assertTrue(self.ws.joinpath(*signins.PENDING).exists())
        self.post()
        self.assertEqual(signins._index(self.ws)[self.key()]["fps"], [signins._fp(old)])
        self.assertFalse(self.ws.joinpath(*signins.PENDING).exists())
        self.assertNotIn("cut off", self.fake.cards()[-1]["text"], "no add was finished")

    def test_a_clean_add_clears_its_intent_itself(self):
        # Read before any card, since the next card's reconcile would clear it anyway.
        staging = self.keychain.parent / "staging"
        staging.mkdir()
        (staging / ".claude.json").write_text(json.dumps({"oauthAccount": ACCT_C}))
        service = signins.staging_service(staging, self.cdir)
        self.keychain.write_text(json.dumps(self.items() + [{"s": service, "a": "me", "p": json.dumps(
            {"claudeAiOauth": OAUTH_C})}]))
        self.assertEqual(signins.adopt(self.ws, staging, self.cdir)["key"], self.key())
        self.assertIn(self.key(), signins._index(self.ws))
        self.assertFalse(self.ws.joinpath(*signins.PENDING).exists(), "a clean add leaves no intent")
        signins.drop_staging(staging, self.cdir)

    def intend_and_store(self, account, secret):
        oauth = dict(OAUTH_C, refreshToken="tok-SECRET-charlie-r")
        signins._intend(self.ws, self.key(), {"account": signins._identity(account), "fp": signins._fp(oauth)})
        self.keychain.write_text(json.dumps(self.items() + [{"s": signins.SAVED_SERVICE, "a": self.key(), "p": secret}]))
        return oauth

    def test_an_intent_whose_account_is_not_its_key_lists_nothing(self):
        oauth = self.intend_and_store(suite.ACCT_B, "")
        items = [i for i in self.items() if not (i["s"] == signins.SAVED_SERVICE and i["a"] == self.key())]
        self.keychain.write_text(json.dumps(items + [{"s": signins.SAVED_SERVICE, "a": self.key(),
                                                       "p": json.dumps(oauth)}]))
        self.post()
        self.assertNotIn(self.key(), signins._index(self.ws))
        self.assertNotIn("bob@work.io", json.dumps(signins._index(self.ws)))

    def test_an_intent_whose_item_is_not_a_usable_sign_in_lists_nothing(self):
        self.intend_and_store(ACCT_C, json.dumps({"accessToken": "a"}))
        self.post()
        self.assertNotIn(self.key(), signins._index(self.ws))
        self.assertFalse(self.ws.joinpath(*signins.PENDING).exists())

    def test_put_back_is_true_only_when_the_item_reads_back_as_it_was(self):
        signins._keep(self.ws, signins._index(self.ws), self.key(), signins._identity(ACCT_C), OAUTH_C)
        with mock.patch.object(signins, "_delete", lambda service, account: None):     # says gone, keeps it
            self.assertFalse(signins._put_back(self.key(), None))
        self.assertTrue(signins._put_back(self.key(), None))

    def test_put_back_reports_a_keychain_that_will_not_answer(self):
        with mock.patch.object(signins, "_security", return_value=mock.Mock(returncode=1, stdout="")):
            self.assertFalse(signins._put_back(self.key(), None))
        signins._keep(self.ws, signins._index(self.ws), self.key(), signins._identity(ACCT_C), OAUTH_C)
        self.assertTrue(signins._put_back(self.key(), json.dumps({"accessToken": "a", "refreshToken": "b"})))


class CoreUntouched(AddBase):
    """With a plain sign-in file in the core's folder (so no card reads the core's item either)."""

    def setUp(self):
        super().setUp()
        (self.cdir / ".credentials.json").write_text('{"sentinel": true}')
        self.before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.cdir.iterdir()}
        self.item_before = self.item(self.service)
        self.calls = len(self.security_log.read_text().splitlines()) if self.security_log.exists() else 0

    def test_an_add_never_reads_or_writes_the_cores_folder_or_item(self):
        self.add()
        self.assertEqual(self.submit()[0], 0)
        self.assertEqual({p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.cdir.iterdir()}, self.before)
        self.assertEqual(self.item(self.service), self.item_before)
        named = [x for x in self.security_log.read_text().splitlines()[self.calls:] if self.service in x]
        self.assertEqual(named, [], "the core's Keychain item is never asked for during an add")
        self.assertFalse([x for x in self.logins() if os.path.realpath(x["dir"]) == os.path.realpath(self.cdir)])


class SharedHandoff(unittest.TestCase):
    """One implementation: the adapter's sign-in is the shared module's, and the package copy is src's."""

    def test_the_adapter_delegates_to_the_shared_handoff(self):
        for name in ("give_code", "give_checked", "cancel", "sweep", "waiting", "Refused", "END", "CODE_RE"):
            self.assertIs(getattr(sparrow_account, name), getattr(vendored, name), name)
        seen = []
        with mock.patch.object(vendored, "start", side_effect=lambda *a, **k: seen.append(a) or "link"):
            cfg = {"CLAUDE": "claude", "CLAUDE_CONFIG_DIR": "/tmp/agent-dir"}
            self.assertEqual(sparrow_account.start(cfg, {}, "/tmp/w", console=True), "link")
            sparrow_account.start(cfg, {}, "/tmp/w")
        self.assertEqual([a[2:4] for a in seen], [("claude", ["--console"]), ("claude", [])])
        self.assertEqual((ROOT / "src" / "claude_signin_handoff.py").read_text(), Path(vendored.__file__).read_text())

    def test_an_isolated_sign_in_inherits_no_login_and_opens_no_browser(self):
        env = handoff.isolated_env(dict(LEAKY, PATH="/bin", HOME="/h", BROWSER="open"), "/tmp/new")
        self.assertEqual(env, {"PATH": "/bin", "HOME": "/h", "CLAUDE_CONFIG_DIR": "/tmp/new", "BROWSER": "/usr/bin/true"})


if __name__ == "__main__":
    unittest.main()
