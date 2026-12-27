#!/usr/bin/env python3
"""A model switch made for one account's limit sends no key once another account is signed in, on a real tmux server.

The sender may wait minutes for its lock after switch-model.sh compared the accounts, so the comparison is made again
under that lock, right before each key.

Run: python3 tests/switch-model-account-race.test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import tmux_pane_keys  # noqa: E402
from _helpers.launch_seat import seat_env  # noqa: E402
from file_lock import lock_fd  # noqa: E402

TMUX = shutil.which("tmux")
# A stand-in Claude Code: an input box; each byte it gets goes to `keys`. With `dialog` it asks before a model is set, and
# signs in to another account as it does; with `typed` it does that once /model stands in its box.
PANE = r'''
import os, sys, tty
d = sys.argv[1]; tty.setraw(0)
box, rows, asks = open(d + "/draft").read(), ["● done."], False
def draw():
    out = rows + (["   ❯ 1. Yes, switch to Haiku", "     2. No, go back"] if asks else ["─" * 60, "❯ " + box, "─" * 60, "  ⏵⏵ bypass permissions on"])
    sys.stdout.write("\x1b[H\x1b[2J" + "\r\n".join(out) + ("" if asks else "\x1b[%d;%dH" % (len(out) - 2, 3 + len(box)))); sys.stdout.flush()
draw(); open(d + "/up", "w").close()
while True:
    for ch in os.read(0, 1024).decode():
        open(d + "/keys", "a").write(repr(ch)[1:-1] + " ")
        if asks:
            rows += ["  ⎿  Set model to Haiku 4.5 and saved as your default"] if ch == "\r" else ["  ⎿  Kept the model"]
            asks = False
        elif ch == "\r":
            if os.path.exists(d + "/dialog"):
                os.replace(d + "/dialog", d + "/claude/.claude.json"); asks = True
            else: rows += ["❯ " + box, "  ⎿  Set model to Haiku 4.5 and saved as your default"]
            box = ""
        elif ch in "\x7f\x08": box = box[:-1]
        else:
            box += ch
            if box == "/model haiku" and os.path.exists(d + "/typed"): os.replace(d + "/typed", d + "/claude/.claude.json")
    draw()
'''
# tmux, except that the sender numbered in `stop` waits at its first question, which it asks before it takes its lock.
SHIM = '''#!/usr/bin/env bash
case " $* $(ps -o command= -p $PPID) " in *" has-session "*tmux-send-line.sh*)
  n=$(( $(cat "$RACE/senders" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$RACE/senders"
  if [ "$n" = "$(cat "$RACE/stop")" ]; then : > "$RACE/there"; while [ ! -e "$RACE/go" ]; do sleep 0.05; done; fi ;;
esac
exec "$REAL_TMUX" "$@"
'''


@unittest.skipUnless(TMUX, "tmux not installed")
class AccountRace(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="ar", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.d, True)
        for p in ("bin", "claude", "ws/state"):
            (self.d / p).mkdir(parents=True)
        self.sock = str(self.d / "s")
        shim = self.d / "bin" / "tmux"
        shim.write_text(SHIM)
        shim.chmod(0o755)
        (self.d / "pane.py").write_text(PANE)
        self.sign_in("a")
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith(("SUTANDO_", "CLAUDE", "MODEL_SWITCH_"))},
                    "PATH": f"{self.d}/bin:{os.environ['PATH']}", "RACE": str(self.d), "REAL_TMUX": TMUX,
                    "SUTANDO_CORE_RUNTIME": "claude", **seat_env(self.d / "claude", self.d / "ws")}

    def account(self, who):
        return json.dumps({"oauthAccount": {"accountUuid": f"u-{who}", "emailAddress": f"{who}@example.test", "organizationUuid": f"o-{who}"}})

    def sign_in(self, who):
        (self.d / "claude" / ".claude.json").write_text(self.account(who))

    def pane(self, draft="", stop=0):
        (self.d / "draft").write_text(draft)
        (self.d / "stop").write_text(str(stop))
        self.addCleanup(subprocess.run, [TMUX, "-S", self.sock, "kill-server"], capture_output=True)
        subprocess.run([TMUX, "-S", self.sock, "-f", "/dev/null", "new-session", "-d", "-s", "sutando-core", "-x", "100", "-y", "24",
                        f"exec '{sys.executable}' {self.d}/pane.py {self.d}"], check=True)
        self.until((self.d / "up").exists)

    def until(self, true):
        end = time.time() + 60
        while not true():
            self.assertLess(time.time(), end, "never got there")
            time.sleep(0.02)

    def switch(self, *more, account=True):
        got = subprocess.run([sys.executable, str(REPO / "src/core_limit_hold.py"), "signed-in", "--workspace", str(self.d / "ws")],
                             env=self.env, capture_output=True, text=True).stdout.strip()
        return subprocess.Popen(["bash", str(REPO / "scripts/switch-model.sh"), "haiku", "--session", "sutando-core", "--target", "core",
                                 "--socket", self.sock, "--state-dir", str(self.d / "ws/state"), "--brain", str(self.d / "claude"),
                                 "--accept-timeout", "10", "--tell-unsent", *(("--expect-account", got) if account else ()), *more],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def changed_while_the_sender_waits(self, proc, to="b"):
        """The line lock is another's as the sender comes to it; the sign-in changes on the same pane (`to` None: its file
        is gone, "a": it stays); then the lock is free."""
        self.until((self.d / "there").exists)
        with open(tmux_pane_keys.line_lock_path(self.sock, "sutando-core"), "a+") as line:
            lock_fd(line.fileno(), blocking=True)
            (self.d / "go").touch()
            time.sleep(0.5)
            self.assertEqual(self.keys(), "")
            self.sign_in(to) if to else (self.d / "claude" / ".claude.json").unlink()
        return proc.communicate(timeout=60)[0], proc.returncode

    def keys(self):
        p = self.d / "keys"
        return p.read_text() if p.exists() else ""

    def record(self):
        return (self.d / "ws/state/model-switch.json").exists()

    def test_no_key_goes_when_the_account_changed_while_the_sender_waited_for_its_lock(self):
        self.pane(stop=2)       # the first sender only looks
        said, code = self.changed_while_the_sender_waits(self.switch())
        self.assertEqual((code, self.keys(), self.record()), (18, "", False), said)
        self.assertIn("the account changed while its turn to type was awaited", said)

    def test_the_input_box_is_not_cleared_either(self):
        kept = self.d / "ws/state/core-account-continue.json"
        kept.write_text(json.dumps({"key": "k:1", "at": time.time() - 480, "state": "unknown"}))
        self.pane(draft="continue", stop=2)
        said, code = self.changed_while_the_sender_waits(self.switch())
        self.assertEqual((code, self.keys(), self.record()), (18, "", False), said)
        self.assertNotIn("removed", json.loads(kept.read_text()), "still known as ours")

    def ours_left(self):
        (self.d / "ws/state/core-account-continue.json").write_text(json.dumps({"key": "k:1", "at": time.time() - 480, "state": "unknown"}))

    def test_whenever_the_lock_was_anothers_and_whatever_became_of_the_account(self):
        """The first sender only looks, the second sends (or clears our word): the lock is held before the one or the other."""
        def one(case):
            held, to, draft = case
            run = type(self)(self._testMethodName)
            run.setUp()
            try:
                run.ours_left()
                run.pane(draft=draft, stop=held)
                said, code = run.changed_while_the_sender_waits(run.switch(), to)
                return case, code, run.keys().split(), run.record(), said
            finally:
                run.doCleanups()
        with ThreadPoolExecutor(3) as pool:
            done = list(pool.map(one, [(held, to, draft) for held in (1, 2) for to in ("b", None, "a") for draft in ("", "continue")]))
        for (held, to, draft), code, keys, record, said in done:
            with self.subTest(held=held, to=to, draft=draft):
                if to == "a":
                    self.assertEqual((code, record), (0, True), said)
                    self.assertEqual(keys, ["\\x7f"] * len(draft) + [*"/model", *"haiku", "\\r"], "the space is not shown")
                else:
                    self.assertEqual((code, record, keys), (18, False, []), said)

    def test_an_account_that_changes_once_model_stands_in_the_box_gets_no_enter(self):
        self.pane()
        (self.d / "typed").write_text(self.account("b"))
        said, _ = (proc := self.switch()).communicate(timeout=60)
        self.assertEqual((proc.returncode, self.record()), (18, False), said)
        self.assertEqual(self.keys().split()[-12:], ["\\x7f"] * 12, "our line is taken out again")
        self.assertNotIn("\\r", self.keys())

    def test_a_question_that_comes_with_another_account_is_closed_and_not_confirmed(self):
        self.pane()
        (self.d / "dialog").write_text(self.account("b"))
        proc = self.switch("--confirm")
        said = proc.communicate(timeout=60)[0]
        self.assertEqual((proc.returncode, self.record()), (18, False), said)
        self.assertEqual(self.keys().split()[-2:], ["\\r", "\\x1b"], "one Enter, for /model itself, then Escape")

    def observe(self, *flags, condition=""):
        r = subprocess.run(["bash", str(REPO / "skills/model-switch/scripts/pane-observe.sh"), "sutando-core", "--socket", self.sock, *flags,
                            *(("--only-while", condition) if condition else ())], env=self.env, capture_output=True, text=True, timeout=60)
        return r.returncode

    def asked(self):
        """Claude Code's question about Haiku stands on the screen."""
        self.pane()
        (self.d / "dialog").write_text(self.account("a"))
        subprocess.run([TMUX, "-S", self.sock, "send-keys", "-t", "sutando-core", "/model haiku", "Enter"], check=True)
        self.until(lambda: "Yes, switch" in self.screen())
        (self.d / "keys").unlink()

    def screen(self):
        return subprocess.run([TMUX, "-S", self.sock, "capture-pane", "-p", "-t", "sutando-core"], capture_output=True, text=True).stdout

    def goes_as_the_condition_runs(self):
        """A condition that holds, and in whose time somebody closes the question and types."""
        tmux = f"'{TMUX}' -S {self.sock}"
        return (f"[ -e {self.d}/once ] || {{ : > {self.d}/once; {tmux} send-keys -t sutando-core Escape; {tmux} send-keys -t sutando-core -l 'half typed'; "
                f"until {tmux} capture-pane -p -t sutando-core | grep -q 'half typed'; do sleep 0.05; done; }}")

    def test_the_question_that_went_as_the_condition_was_asked_gets_no_enter_and_no_escape(self):
        for flags in (("--model", "haiku", "--wait", "--answer-enter"), ("--model", "haiku", "--cancel")):
            with self.subTest(flags):
                self.setUp()
                self.asked()
                self.assertEqual(self.observe(*flags, condition=self.goes_as_the_condition_runs()), 17)
                self.assertEqual(self.keys().split(), ["\\x1b", *"half", *"typed"], "the person's own keys and none of ours")
                self.assertIn("❯ half typed", self.screen())

    def test_the_question_is_answered_or_closed_while_it_stands_there(self):
        for flags, key in ((("--model", "haiku", "--wait", "--answer-enter"), "\\r"), (("--model", "haiku", "--cancel"), "\\x1b")):
            with self.subTest(flags):
                self.setUp()
                self.asked()
                self.assertEqual(self.observe(*flags, condition="true"), 0)
                self.assertEqual(self.keys().split(), [key])
        self.setUp()
        self.asked()
        for flags in (("--wait", "--answer-enter"), ("--cancel",)):
            self.assertEqual(self.observe("--model", "opus", *flags), 17, "a question about another model is somebody else's")
        self.assertEqual(self.observe("--cancel"), 2, "nothing is closed without saying which")
        self.assertIn("Yes, switch to Haiku", self.screen())
        self.assertEqual(self.observe("--model", "haiku", "--wait", "--answer-enter", condition="false"), 14)
        self.assertEqual(self.keys(), "")

    def test_the_same_account_and_a_switch_by_hand_go_on_as_ever(self):
        for account in (True, False):
            with self.subTest(account=account):
                self.setUp()
                self.pane(stop=2)
                proc = self.switch(account=account)
                self.until((self.d / "there").exists)
                if not account:
                    self.sign_in("b")
                (self.d / "go").touch()
                said = proc.communicate(timeout=60)[0]
                self.assertEqual((proc.returncode, self.record()), (0, True), said)

    def send(self, condition, *more):
        r = subprocess.run(["bash", str(REPO / "scripts/tmux-send-line.sh"), "sutando-core", "hello", "--socket", self.sock,
                            "--only-while", condition, *more], env=self.env, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stderr

    def test_the_sender_takes_its_own_line_out_when_the_condition_ends_before_the_enter(self):
        self.pane()
        once = f"[ ! -e {self.d}/asked ] && : > {self.d}/asked"
        code, said = self.send(once)
        self.assertEqual(code, 12, said)
        self.assertIn("the caller's condition no longer holds", said)
        self.assertEqual(self.keys().split(), list("hello") + ["\\x7f"] * 5)
        self.assertEqual(self.send("true")[0], 0)
        self.assertEqual(self.keys().split()[-6:], [*"hello", "\\r"])
        self.assertEqual(self.send("false")[0], 12)
        self.assertEqual(len(self.keys().split()), 16, "and nothing went for that one")

    def test_a_condition_that_cannot_answer_counts_as_ended_soon_and_frees_the_line(self):
        self.pane()
        for condition in ("no-such-command", "sleep 47"):
            with self.subTest(condition):
                began = time.time()
                self.assertEqual(self.send(condition)[0], 12)
                self.assertLess(time.time() - began, 25)
                with open(tmux_pane_keys.line_lock_path(self.sock, "sutando-core"), "a+") as line:
                    lock_fd(line.fileno(), blocking=False)      # nothing it left behind still holds the line
        self.assertEqual(self.keys(), "")

    def test_the_condition_is_asked_before_the_clearing_and_all_of_its_keys_go_as_one(self):
        """Backspaces are one tmux command, so the condition cannot end between two of them."""
        self.pane(draft="hello")
        asked = self.d / "asked"
        self.assertEqual(self.send("false", "--clear-own")[0] in (5, 12), True)
        self.assertEqual(self.keys(), "", "the line stands there whole")
        self.assertEqual(self.send(f"echo x >> {asked}", "--clear-own")[0], 0)
        self.assertEqual((asked.read_text().split(), self.keys().split()), (["x"], ["\\x7f"] * 5))


if __name__ == "__main__":
    unittest.main()
