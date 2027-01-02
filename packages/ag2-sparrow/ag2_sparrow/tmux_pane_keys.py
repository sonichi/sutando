"""Shared tmux pane-key argv and crash-safe send guard. Owns the socket mutex,
pending ticket record, revocation, uncertainty fence and explicit recovery.
Stdlib only; vendored byte-identical into ag2-sparrow beside its shell script."""
from pathlib import Path
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

SCRIPT = Path(__file__).resolve().parent / "tmux-pane-keys.sh"
# One bounded operation (5 s + 1 s TERM grace), the guard's start-up and polling, with margin.
TIMEOUT_S = 22
# Windows, as the script: its server starts a shell and an interpreter for each claim, slow on first use.
WINDOWS_SEND_S = 15
BUSY = 75
UNCERTAIN = 125
# Exit of a fenced action: 0 sent, 1 predicate false (the ticket ends .orphaned, nothing sent),
# UNCERTAIN for a ticket neither sent nor orphaned, BUSY for another sender.
WITHHELD = 1
# Windows, a fenced action only: the pane's screen could not be read, so nothing was sent. A key send says WITHHELD.
UNREADABLE = 76
# The script's own orphan command, substituted by the script for the ticket it claimed.
ORPHAN = "$ORPHAN"
NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
SESSION_ID_RE = re.compile(r"^\$\d+$")
TITLE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

try:  # the package's layout, then src/ (or this file run as a script)
    from .pane_composer import box_text, unstyled
    from .pane_key_policy import ACCOUNT_SCREEN_SHOWN, ACCOUNT_SCREEN_TITLES, action_needs_guard, refused_option, send_needs_guard
    from .tmux_probe import tty_unread
except ImportError:
    from pane_composer import box_text, unstyled
    from pane_key_policy import ACCOUNT_SCREEN_SHOWN, ACCOUNT_SCREEN_TITLES, action_needs_guard, refused_option, send_needs_guard  # noqa: F401
    from tmux_probe import tty_unread
ACCOUNT_ANSWER = "--account-answer"
SCREEN_ENV = "TMUX_PANE_KEYS_SCREEN_GUARD"
REQUIRE_ENV = "TMUX_PANE_KEYS_SCREEN_REQUIRED"
WINDOWS = sys.platform == "win32"
# One question to the server; on Windows the program's first start alone can take longer than 2 s.
ASK_S = 5 if WINDOWS else 2
TIMEOUT_S = WINDOWS_SEND_S + 12 if WINDOWS else TIMEOUT_S
# Windows only: "<pid> <creation time>" of the guard, which the script cannot read from ps there.
GUARD_ENV = "SUTANDO_PANE_KEYS_GUARD"


def _entry(socket):
    """How a guarded send starts: the script, or on Windows this module run directly, since a
    native command line does not carry every key (a quote after a backslash) intact to Git Bash."""
    if WINDOWS:
        return [sys.executable, str(Path(__file__).resolve()), "run", str(socket)]
    return ["bash", str(SCRIPT)]


def _bash():
    if sys.platform != "win32":
        return "bash"
    try:
        from .host_bash import bash_exe    # the vendored package layout
    except ImportError:
        from host_bash import bash_exe     # the repo's src/ on sys.path
    return bash_exe()


def argv(socket, target, *keys, tmux="tmux", expected_pid=None):
    """The guarded send; the script takes this interpreter explicitly, never a repo helper."""
    expected = [] if expected_pid is None else ["--expected-pid", str(int(expected_pid))]
    return [*_entry(socket), "--tmux", str(tmux), "--python", sys.executable, "-S", str(socket),
            "-t", target, *expected, "--", *keys]


def fence_argv(socket, target_pane, predicate_format, action_cmd, tmux="tmux"):
    """The guarded fenced action: the script builds fenced(target_pane, predicate_format, action_cmd)
    with its own ORPHAN and runs it through the ticket claim, so a false predicate sends nothing."""
    return [*_entry(socket), "--tmux", str(tmux), "--python", sys.executable, "-S", str(socket),
            "-t", target_pane, "--fence", predicate_format, action_cmd]


def fence_keys_argv(socket, target_pane, predicate_format, *keys, tmux="tmux", account_answer=False):
    """The guarded fenced send: the script sends `keys` to target_pane only while predicate_format
    holds for it, in one server command; a false predicate sends nothing. `account_answer`: this is
    the verified answer to the account screen, whose own predicate requires that screen drawn."""
    flag = [ACCOUNT_ANSWER] if account_answer else []
    return [*_entry(socket), "--tmux", str(tmux), "--python", sys.executable, "-S", str(socket),
            "-t", target_pane, *flag, "--fence-keys", predicate_format, "--", *keys]


def screen_guard(args):
    """(condition the send must fail on, condition it must meet) for the sender: the account screen drawn,
    for a send that could confirm or cancel (pane_key_policy) or a fenced action that may type; for the
    account answer, that screen required. None for an account answer that is not exactly one fenced
    Enter: refused."""
    args = list(args)
    head = args[:args.index("--")] if "--" in args else args
    keys = args[args.index("--") + 1:] if "--" in args else []
    if ACCOUNT_ANSWER in head:
        return ("", ACCOUNT_SCREEN_SHOWN) if "--fence-keys" in head[:-1] and keys == ["Enter"] else None
    if "--fence" in head[:-2]:
        return (ACCOUNT_SCREEN_SHOWN if action_needs_guard(head[head.index("--fence") + 2]) else ""), ""
    return (ACCOUNT_SCREEN_SHOWN if send_needs_guard(keys) else ""), ""


def tmux_quote(value):
    """A tmux single-quoted word, the script's rule: literal; an embedded ' closes, is double-quoted, reopens."""
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def predicate(nonce, pane_pid, session_id, session_created, title_token=None):
    """The fence condition the server evaluates against the pane `-t` selects: the exact pane pid,
    session id and creation time, the generation nonce matched by glob against the pane's own start
    command (`hold --generation=<hex> --`, never a path in the format), and the pane title when a
    token is given. No pane_id term: the target already names the pane."""
    if not NONCE_RE.match(str(nonce)):
        raise ValueError("the generation nonce is 32 hex characters")
    if not SESSION_ID_RE.match(str(session_id)):
        raise ValueError("a tmux session id is $<n>")
    terms = ["#{==:#{pane_pid},%d}" % int(pane_pid), "#{==:#{session_id},%s}" % session_id,
             "#{==:#{session_created},%d}" % int(session_created),
             "#{m:*--generation=%s --*,#{pane_start_command}}" % nonce]
    if title_token is not None:
        if not TITLE_TOKEN_RE.match(str(title_token)):
            raise ValueError("a title token is 1-64 of [A-Za-z0-9_-]")
        terms.append("#{==:#{pane_title},%s}" % title_token)
    out = terms[-1]
    for term in reversed(terms[:-1]):
        out = "#{&&:%s,%s}" % (term, out)
    return out


def fenced(target_pane, predicate_format, action_cmd, orphan=ORPHAN):
    """The one server command of a fenced action, exactly as the script builds it: the action runs
    only while the predicate holds; otherwise the ticket is orphaned, which the script exits 1 on."""
    false_branch = tmux_quote("run-shell " + tmux_quote(orphan))
    return "if-shell -F -t %s %s %s %s" % (tmux_quote(target_pane), tmux_quote(predicate_format),
                                            tmux_quote(action_cmd), false_branch)


def guard_path(socket):
    return Path(str(socket) + ".pane-keys-lock")


def prepare_guard(socket):
    guard = guard_path(socket)
    if not guard.exists():
        prepared = Path(tempfile.mkdtemp(prefix=guard.name + ".", dir=guard.absolute().parent))
        (prepared / "mutex").touch()
        try:
            if WINDOWS:
                # A symlink needs a privilege there; a rename never replaces an existing directory.
                os.rename(prepared, guard)
            else:
                guard.symlink_to(prepared)
        except FileExistsError:
            shutil.rmtree(prepared)
    if not (guard / "mutex").is_file():
        raise ValueError("legacy fence requires explicit recovery")
    refresh_guard(socket)
    return guard / "mutex"


def refresh_guard(socket):
    """Touch the guard's regular files so macOS's nightly tmp_cleaner (files untouched for 3
    days) never removes them: a lost mutex blocks every send, a lost `uncertain` lifts a fence.
    Never creates, clears or replaces anything; returns how many files were touched."""
    try:
        entries = [p for p in guard_path(socket).iterdir() if p.is_file() and not p.is_symlink()]
    except OSError:
        return 0
    touched = 0
    for p in entries:
        try:
            os.utime(p)
            touched += 1
        except OSError:
            pass
    return touched


def _pending_ticket(guard):
    pending = guard / "pending.json"
    if not pending.exists():
        return None
    if pending.stat().st_size > 4096:
        raise ValueError("oversized pending record")
    ticket = Path(json.loads(pending.read_text())["ticket"])
    if not ticket.is_absolute() or ticket.name != "ticket" or not ticket.parent.name.startswith("tmux-pane-keys."):
        raise ValueError("invalid pending ticket")
    return ticket


def finish_guard(socket, completed=False, sweep=False):
    guard = guard_path(socket)
    if completed:
        (guard / "pending.json").unlink(missing_ok=True)
        (guard / "uncertain").unlink(missing_ok=True)
        return 0
    ticket = _pending_ticket(guard)
    if ticket is not None:
        try:
            ticket.unlink()
        except FileNotFoundError:
            if not ticket.with_name("ticket.orphaned").exists():
                (guard / "uncertain").touch()
                return UNCERTAIN
            # An orphaned claim is terminal proof that this generation sent nothing.
            (guard / "uncertain").unlink(missing_ok=True)
        if sweep:
            shutil.rmtree(ticket.parent, ignore_errors=True)
    if (guard / "uncertain").exists():
        return UNCERTAIN
    (guard / "pending.json").unlink(missing_ok=True)
    return 0


def _file_lock_fd():
    try:
        from .file_lock import lock_fd    # the vendored package layout
    except ImportError:
        from file_lock import lock_fd     # the repo's src/ on sys.path
    return lock_fd


def _lock_fd(fd):
    try:
        from .file_lock import try_lock_fd
    except ImportError:
        from file_lock import try_lock_fd
    return 0 if try_lock_fd(fd) else BUSY


def lock_mutex(fd):
    """The socket's mutex alone: BUSY while an automated send runs. A fence left behind is not a reason to refuse."""
    return _lock_fd(fd)


def line_lock_path(socket, session):
    """One lock per session, beside the socket: held from the first byte of an automated line until its
    Enter, and while a person takes the keyboard (pane_typist), so neither starts inside the other."""
    return Path("%s.line-%s.lock" % (socket, str(session).removeprefix("=").replace("/", "_")))


def wait_line(fd, wait_s=None):
    """Take the lock on an open line lock file: True once held, False after `wait_s` (None waits)."""
    give_up = None if wait_s is None else time.monotonic() + wait_s
    while _lock_fd(fd) == BUSY:
        if give_up is not None and time.monotonic() >= give_up:
            return False
        time.sleep(0.05)
    return True


def acquire_guard(socket, fd):
    rc = _lock_fd(fd)
    if rc:
        return rc
    return finish_guard(socket, sweep=True)


def begin_guard(socket, ticket):
    guard = guard_path(socket)
    ticket = Path(ticket).absolute()
    ticket.touch()
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=guard)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump({"ticket": str(ticket)}, stream)
        os.replace(name, guard / "pending.json")
    finally:
        Path(name).unlink(missing_ok=True)


def fence_status(socket):
    guard = guard_path(socket)
    if not guard.exists() and not guard.is_symlink():
        return "clear"
    try:
        with (guard / "mutex").open("rb") as stream:
            if _lock_fd(stream.fileno()) == BUSY:
                return "busy"
            ticket = _pending_ticket(guard)
            if ticket is not None and ticket.with_name("ticket.orphaned").exists():
                return "clear"  # the next sender reconciles it
            if (guard / "uncertain").exists() or (ticket is not None and not ticket.exists()):
                return "uncertain"
            return "clear"
    except (OSError, ValueError, KeyError, TypeError):
        return "uncertain"


def replace_unreadable_guard(socket):
    """Recovery only: a guard with no lockable mutex file has no live holder, so its shape is replaced."""
    guard = guard_path(socket)
    mutex = guard / "mutex"
    if mutex.is_file():
        return
    if mutex.is_dir() and not mutex.is_symlink():
        shutil.rmtree(mutex)
    elif mutex.is_symlink() or mutex.exists():
        mutex.unlink()
    if guard.is_dir():
        mutex.touch()
    elif guard.is_symlink() or guard.exists():
        guard.unlink()


# Names a hold file: while it exists, or its lock is another's, no key leaves this sender.
HOLD_ENV = "SUTANDO_CORE_INPUT_HOLD"


def hold_held(hold):
    return bool(hold) and os.path.exists(hold)


@contextlib.contextmanager
def hold_lock(hold, wait=False):
    """Yield True holding the exclusive lock on `<hold>.lock`, False when it cannot be had:
    another holds it (wait=False) or it cannot be opened. Not re-entrant; never raises."""
    path = f"{hold}.lock"
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        print(f"hold lock unavailable ({path}): {exc}", file=sys.stderr, flush=True)
        yield False
        return
    try:
        try:
            _file_lock_fd()(fd, blocking=wait)
        except OSError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


@contextlib.contextmanager
def hold_gate(hold=None):
    """True when a key may be sent now. With a hold named (HOLD_ENV by default) the lock is
    held for the block and the hold read inside it, so a launcher's `set` waits the send out."""
    hold = hold if hold is not None else os.environ.get(HOLD_ENV)
    if not hold:
        yield True
        return
    with hold_lock(hold) as mine:
        yield bool(mine) and not hold_held(hold)


# A pane option, `<token>:<expiry epoch>[:<pane pid>]`: a person is typing there (pane_typist), so automated keys wait.
# Past its expiry it marks a turn that ended and may have left text on the input line (settle_left).
TYPIST_OPTION = "@sutando_typist"
TYPIST_RE = re.compile(r"^%\d+ (\d+) [0-9a-f]{32}:(\d{1,12})(?::(\d+))?$")
TYPIST_MAX_S = 120
# A person's turn is never longer, so a pane that stays leased past it is not held by a person.
TYPIST_TURN_S = 1800
# Text a finished turn left unsent holds automated keys back until it has not changed for this long.
LEFT_S = 120
# How long an input line must read empty after a turn, over two looks, before keys go.
SETTLE_S = 3
# Failed tries to cut that text, or to read an input box, before health-check reports the pane.
STUCK_TRIES = 3
UNREAD = object()


def _value_after(args, flag, default=""):
    return args[args.index(flag) + 1] if flag in args[:-1] else default


def _typist(socket, args, now=None):
    """(pane id, a live lease is on it, a lease that ended is) for this send's pane; None when tmux did not answer in time.
    Malformed, expired or implausibly far ahead is no lease, and one taken on a program since replaced is nothing:
    a stale one must never stop automated sends for good."""
    head = args[:args.index("--")] if "--" in args else args
    try:
        r = subprocess.run([_value_after(head, "--tmux", "tmux"), "-u", "-S", str(socket), "display-message", "-p",
                            "-t", _value_after(head, "-t"), "#{pane_id} #{pane_pid} #{%s}" % TYPIST_OPTION],
                           capture_output=True, text=True, timeout=ASK_S)
    except subprocess.TimeoutExpired:
        return None
    except (OSError, subprocess.SubprocessError):
        # Git Bash can start a path Python cannot, so there the question counts as unanswered.
        return None if WINDOWS else ("", False, "")
    shown = (r.stdout or "").strip() if r.returncode == 0 else ""
    if WINDOWS and not re.match(r"%\d+ \d+(?: |$)", shown):
        return None     # psmux gives up on a slow server by itself, with an exit code or with nothing
    lease = TYPIST_RE.match(shown)
    if lease and lease.group(3) not in (None, lease.group(1)):
        lease = None
    left = int(lease.group(2)) - (time.time() if now is None else now) if lease else 0
    held = 0 < left <= TYPIST_MAX_S
    return shown.partition(" ")[0], held, shown.rpartition(" ")[2] if lease and not held else ""


def person_typing(socket, args, now=None):
    """True while a person holds the pane this send is for, or their finished turn there is not settled yet."""
    _, held, ended = _typist(socket, args, now) or ("", False, "")
    return held or bool(ended)


def _pane_run(socket, args):
    """run(*command) -> the server's output, None when it failed; for the server this send is for."""
    tmux = _value_after(args[:args.index("--")] if "--" in args else args, "--tmux", "tmux")

    def run(*command):
        try:
            r = subprocess.run([tmux, "-u", "-S", str(socket), *command], capture_output=True, encoding="utf-8",
                               errors="replace", timeout=ASK_S)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout if r.returncode == 0 else None
    return run


def _left(run, pane):
    """The text in the pane's input box; None when no box is on its screen, UNREAD when tmux did not show it."""
    shown = run("capture-pane", "-e", "-p", "-t", pane)
    return UNREAD if shown is None else box_text(shown)


def _left_since(socket, pane):
    return guard_path(socket) / ("typist-left-" + pane.lstrip("%"))


def _unread_input(run, pane):
    """True while keys sent to the pane wait for its program to read them: what it shows is out of date."""
    return tty_unread((run("display-message", "-p", "-t", pane, "#{pane_tty}") or "").strip())


def settle_left(socket, run, pane, ended, cut=True):
    """(0 when no text of a finished turn is in the way, else BUSY; what was done about it, or ""; seconds until
    another look can tell more). One look never proves an empty line, since the last keys may not be drawn yet:
    the same reading must hold for SETTLE_S. Text is left alone for LEFT_S, then cut. Where no box can be
    read nothing is sent, for as long as that lasts. Without `cut` this only looks: no key is sent. Call
    it with the socket's mutex held. The text itself is never logged or stored."""
    text, since = _left(run, pane), _left_since(socket, pane)
    if text is UNREAD:
        return BUSY, "", 0
    unread = _unread_input(run, pane)
    empty = text == "" and not unread
    mark = hashlib.sha256(f"{ended} {unread} {text!r}".encode()).hexdigest()
    began, tries = time.time(), 0

    def note(tried):
        since.write_text(f"{time.time()} {mark} {tried}")

    try:
        was_began, was, was_tries = since.read_text().split()
        if was == mark and float(was_began) <= began:
            began, tries = float(was_began), int(was_tries)
        else:
            note(0)
    except (OSError, ValueError):
        note(0)
    left = (SETTLE_S if empty else LEFT_S) - (time.time() - began)
    if left > 0:
        return BUSY, "", max(left, 0)
    if empty:
        _unmark(run, pane, ended)
        since.unlink(missing_ok=True)
        return 0, "", 0
    if not cut:
        return BUSY, "", 0
    if unread or text is None:
        note(tries + 1)
        why = "the program does not read its keyboard" if unread else "no input box can be read"
        return BUSY, f"{why}; a person's turn may have left text unsent there, nothing sent", LEFT_S
    # Cut, not erased, so the program's own Ctrl+Y brings the last line back; BSpace leaves shell mode.
    for _ in range(3):
        if not isinstance(_left(run, pane), str):
            break
        for keys in (["C-e"], ["-N", "30", "C-u"], ["-N", "30", "C-k"], ["BSpace"]):
            run("copy-mode", "-q", "-t", pane, ";", "send-keys", "-t", pane, *keys)
        for _ in range(10):
            time.sleep(0.1)
            if _left(run, pane) == "" and not _unread_input(run, pane):
                _unmark(run, pane, ended)
                since.unlink(missing_ok=True)
                return 0, (f"cut {len(text)} characters a person left unsent, unchanged for {LEFT_S}s;"
                           " Ctrl+Y there brings the last line back"), 0
    note(tries + 1)
    return BUSY, "text a person left unsent could not be cut from the input line; trying again later", LEFT_S


def look_left(socket, target, tmux="tmux"):
    """One look at a pane, sending it nothing: True once no finished turn holds it."""
    args = ["--tmux", tmux, "-t", target]
    try:
        pane, _, ended = _typist(socket, args) or ("", False, "unknown")
        if not ended:
            return True
        with prepare_guard(socket).open("ab") as mutex:
            return not _lock_fd(mutex.fileno()) and not settle_left(socket, _pane_run(socket, args), pane, ended, cut=False)[0]
    except (OSError, ValueError):
        return False


def _unmark(run, pane, ended):
    run("if-shell", "-F", "-t", pane, "#{==:#{%s},%s}" % (TYPIST_OPTION, ended),
        f"set-option -pu -t {pane} {TYPIST_OPTION}")


def stuck_panes(socket, tmux="tmux"):
    """Panes a finished turn still holds after STUCK_TRIES tries: its text could not be cut, or no box be read."""
    found = []
    for since in sorted(guard_path(socket).glob("typist-left-*")):
        try:
            tries = int(since.read_text().split()[2])
        except (OSError, ValueError, IndexError):
            continue
        # A pane that is gone, or that a person has taken back, holds nothing.
        pane = "%" + since.name.rpartition("-")[2]
        if tries >= STUCK_TRIES and (_typist(socket, ["--tmux", tmux, "-t", pane]) or ("", False, ""))[2]:
            found.append(pane)
    return found


def _held_since(socket, pane):
    return guard_path(socket) / ("typist-since-" + pane.lstrip("%"))


def typist_taken(socket, pane):
    """A person took the pane: automated sends count their wait for it afresh. Call it with the mutex held."""
    _held_since(socket, pane).unlink(missing_ok=True)
    _left_since(socket, pane).unlink(missing_ok=True)


def _wait_for_person(socket, args):
    """0 when automated keys may go now, else the exit code of a send that typed nothing."""
    seen = _typist(socket, args)
    if seen is None:
        print("tmux-pane-keys: tmux did not say whether a person is typing; nothing sent", file=sys.stderr)
        return 124
    pane, held, ended = seen
    if not pane:
        return 0
    since = _held_since(socket, pane)
    if not held:
        since.unlink(missing_ok=True)
        # Escape alone neither submits nor adds to what is there, and stopping an agent does not wait.
        if not ended or args[-2:] == ["--", "Escape"]:
            return 0
        rc, done, _ = settle_left(socket, _pane_run(socket, args), pane, ended)
        if done or rc:
            done = done or "a person's turn in this pane just ended or left text unsent; nothing sent"
            print(f"tmux-pane-keys: {done}", file=sys.stderr)
        return rc
    try:
        waited = time.time() - float(since.read_text())
    except (OSError, ValueError):
        waited = -1
    if waited < 0:
        since.write_text(str(time.time()))
    elif waited > TYPIST_TURN_S:
        print("tmux-pane-keys: this pane stayed leased for longer than a person's turn; sending", file=sys.stderr)
        return 0
    print("tmux-pane-keys: a person is typing in this pane; nothing sent", file=sys.stderr)
    return BUSY


def settle_line(socket, target):
    """Before an automated line, by the holder of its lock: settle_left for the pane it is for. It waits out
    SETTLE_S itself, so the usual line after a turn that left nothing only goes a little later."""
    args = ["-t", target]
    pane, _, ended = _typist(socket, args) or ("", False, "")
    if not ended:
        return 0, ""  # a live lease is the key send's to refuse
    give_up = time.monotonic() + SETTLE_S + 1
    while True:
        with hold_gate() as may, prepare_guard(socket).open("ab") as mutex:
            if not may:
                return 0, ""
            if not wait_line(mutex.fileno(), 5):
                return BUSY, ""
            if finish_guard(socket, sweep=True):  # not acquire_guard: Windows refuses a second lock on a held file
                return 0, ""  # a fenced socket gets no keys; the key send says so
            rc, done, left = settle_left(socket, _pane_run(socket, args), pane, ended)
        if not 0 < left <= SETTLE_S or time.monotonic() > give_up:
            return rc, done
        time.sleep(min(left + 0.05, 0.5))


def _sends_keys(args):
    """False for `--fence PREDICATE ACTION`: an action is its caller's, not a key into the pane."""
    head = args[:args.index("--")] if "--" in args else args
    return "--fence" not in head


def _types(args):
    """True when the send may put anything into the pane's program, a fenced action included."""
    return _sends_keys(args) or action_needs_guard(args[args.index("--fence") + 2])


def run_guarded(socket, args):
    """One guarded send; with a hold in force (hold_gate) nothing is sent and it is WITHHELD."""
    with hold_gate() if _sends_keys(list(args)) else contextlib.nullcontext(True) as may:
        if not may:
            print(f"tmux-pane-keys: input held ({os.environ.get(HOLD_ENV)}); nothing sent", file=sys.stderr)
            return WITHHELD
        return _run_guarded(socket, args)


def _run_guarded(socket, args):
    guard = screen_guard(args)
    if guard is None:
        print("tmux-pane-keys: an account answer is one fenced Enter; nothing sent", file=sys.stderr)
        return 2
    # tmux refuses it only after the claim, where nothing tells a refused send from a lost one.
    bad = refused_option(args[args.index("--") + 1:]) if "--" in args else ""
    if bad:
        print(f"tmux-pane-keys: {bad!r} is no option of send-keys (text goes after `-l --`); nothing sent", file=sys.stderr)
        return 2
    if WINDOWS:
        args = windows_keys(args)
        if any(c in str(a) for a in args for c in "\r\n"):
            print("tmux-pane-keys: a line break would end the server's command; nothing sent", file=sys.stderr)
            return 2
    args, token = _look_again(list(args))
    with prepare_guard(socket).open("ab") as mutex:
        rc = acquire_guard(socket, mutex.fileno())
        if rc:
            return rc
        work = Path(tempfile.mkdtemp(prefix="tmux-pane-keys."))
        completed = False
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
        def interrupted(signum, _frame):
            raise SystemExit(128 + signum)
        signal.signal(signal.SIGTERM, interrupted)
        signal.signal(signal.SIGINT, interrupted)
        try:
            rc = _wait_for_person(socket, list(args)) if _types(list(args)) else 0
            if rc:
                return rc
            if WINDOWS:
                # The native server cannot search a pane, so the screen is read here and the script told nothing.
                allowed = windows_screen_check(socket, args, guard, token)
                if allowed is UNREAD:
                    print("tmux-pane-keys: the pane could not be read; nothing sent", file=sys.stderr)
                    return WITHHELD if _sends_keys(list(args)) else UNREADABLE
                if allowed is False:
                    print("tmux-pane-keys: what the pane shows rules this send out; nothing sent", file=sys.stderr)
                    return WITHHELD
                if allowed:
                    # Starting the server's claim takes most of a second there, so the claim looks once more.
                    (work / "look").write_text(json.dumps([str(socket), list(args), guard, token]), encoding="utf-8")
                    guard = ("", "")
            begin_guard(socket, work / "ticket")
            with (work / "stdout").open("wb") as out, (work / "stderr").open("wb") as err:
                env, guarded = {**os.environ, SCREEN_ENV: guard[0], REQUIRE_ENV: guard[1]}, list(args)
                result = None
                if WINDOWS:
                    started = _windows_started(os.getpid())
                    env[GUARD_ENV] = "%d %d" % (os.getpid(), started)
                    # By file, for the same reason _entry skips the shell: the script reads work/args.
                    (work / "args").write_bytes("".join(a + "\0" for a in guarded).encode("utf-8"))
                    # A plain key send goes to the multiplexer from here (windows_direct_send);
                    # anything else, and anything it declines, is the script's, as before.
                    result = windows_direct_send(work, guarded, os.getpid(), started, out, err)
                    guarded = []
                if result is None:
                    result = subprocess.run([_bash(), str(SCRIPT), "--guarded", str(work), *guarded],
                                            stdout=out, stderr=err, close_fds=True, env=env)
            rc = result.returncode
            if WINDOWS and rc == 0 and _psmux_failed((work / "stdout").read_bytes(), _sends_keys(list(args))):
                rc = 1
            claimed = (work / "ticket.claimed").exists() and not (work / "ticket.orphaned").exists()
            if rc == 0 and not claimed:
                rc = 1 if (work / "ticket").exists() or (work / "ticket.orphaned").exists() else UNCERTAIN
                print("tmux-pane-keys: tmux did not send the keys (ticket unclaimed, or pane held in a mode);"
                      " delivery not confirmed",
                      file=sys.stderr)
            if rc == 1 and (work / "unread").exists() and not _sends_keys(list(args)):
                rc = UNREADABLE
            # Only a clean claimed send is proven; any other claimed outcome keeps the fence.
            completed = rc == 0 and claimed
            finish_rc = finish_guard(socket, completed=completed)
            sys.stdout.buffer.write((work / "stdout").read_bytes())
            sys.stderr.buffer.write((work / "stderr").read_bytes())
            return finish_rc or rc
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            if finish_guard(socket, completed=completed) == 0:
                shutil.rmtree(work, ignore_errors=True)


RESHAPED_WORD_RE = re.compile(r"0[xX][0-9a-fA-F]+(\\?;)?|-[A-Za-z]=.+", re.S)
# A fence's "this row is drawn" term; psmux answers an absent row with nothing, which is not 0 either.
DRAWN_ROW_RE = re.compile(r"#\{!=:#\{C/r:((?:\\.|[^\\{}])*)\},0\}")


def _psmux_failed(said, keys):
    """psmux reports a failed command only as text. Keys that were sent print nothing; an action may."""
    return bool(said) if keys else any(line.startswith(b"ERROR") for line in said.splitlines())


def windows_keys(args):
    """The arguments with literal text such as 0x0d or -x=1 in two words: psmux turns a word of the first form into
    the character it numbers and drops the '=' of the second, even after -l. It types a send's words without a space."""
    args = list(args)
    at = args.index("--") + 1 if "--" in args else len(args)
    keys = args[at:]
    end, literal = 0, False
    while end < len(keys) and keys[end][:1] == "-" and keys[end] not in ("-", "--"):
        literal = literal or "l" in keys[end]
        end += 2 if keys[end][-1] == "N" else 1     # -N takes a count
    marked = keys[end:end + 1] == ["--"]
    text = keys[end + marked:]
    words = [w for k in text for w in ([k[0], k[1:]] if RESHAPED_WORD_RE.fullmatch(k) else [k])]
    return args if not literal or words == text else args[:at] + keys[:end] + ["--"] + words


def _look_again(args):
    """(args without --look-again, its token or None): the question of a caller's last look at the composer."""
    head = args.index("--") if "--" in args else len(args)
    if "--look-again" not in args[:head]:
        return args, None
    at = args.index("--look-again")
    return args[:at] + args[at + 2:], args[at + 1]


def windows_screen_check(socket, args, guard, token=None):
    """screen_guard's two conditions and the rows a fence requires, decided from a capture of the target
    pane taken just before the send: psmux's #{C/r:} search cannot tell an absent row. True when the send
    may go, UNREAD when the pane could not be read, None when `--tmux` is not a native program (the script
    and that program then apply the conditions)."""
    args = list(args)
    head = args[:args.index("--")] if "--" in args else args
    fence = _value_after(head, "--fence-keys") or _value_after(head, "--fence")
    rows = DRAWN_ROW_RE.findall(fence.replace(ACCOUNT_SCREEN_SHOWN, ""))
    if not (guard[0] or guard[1] or rows or token):
        return True
    def option(name, default=""):
        return head[head.index(name) + 1] if name in head[:-1] else default
    tmux_bin = shutil.which(option("--tmux", "tmux"))
    if not tmux_bin or not tmux_bin.lower().endswith(".exe"):
        return UNREAD if token else None        # only this check can answer a token
    asks = ["capture-pane", "-p", "-t", option("-t")]
    if token:       # the styles tell a hint from typed text, and the cursor belongs to the same screen
        fields = "#{cursor_x} #{cursor_y}"
        if "#{pane_width}" in fence:
            fields += " #{pane_width}"
        asks = ["display-message", "-p", "-t", option("-t"), fields, ";", *asks, "-e"]
    try:
        shot = subprocess.run([tmux_bin, "-u", "-S", str(socket), *asks],
                              capture_output=True, encoding="utf-8", errors="replace", timeout=5,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return UNREAD
    if shot.returncode != 0 or not shot.stdout.strip():
        return UNREAD
    screen = shot.stdout
    if token:
        at, _, screen = screen.partition("\n")
        if not _still_may(token, screen, at, "#{pane_width}" in fence):
            return False
    drawn = [unstyled(row).rstrip() for row in screen.splitlines()]
    if not all(any(re.search(want, row) for row in drawn) for want in rows):
        return False
    shown = any(re.search(title, row) for row in drawn for title in ACCOUNT_SCREEN_TITLES)
    return shown if guard[1] else not (guard[0] and shown)


def _windows_started(pid):
    """Creation time (FILETIME ticks) of a running Windows process; 0 when it is gone or exited."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    handle = kernel.OpenProcess(0x1000 | 0x00100000, False, int(pid))
    if not handle:
        return 0
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(wintypes.HANDLE(handle), *[ctypes.byref(t) for t in times]):
            return 0
        # WAIT_TIMEOUT: still running. A handle held elsewhere keeps an exited pid openable.
        if kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) != 0x102:
            return 0
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


DIRECT_ENV = "SUTANDO_PANE_KEYS_DIRECT"


def _ps_quote(value):
    """A PowerShell single-quoted word, the script's rule: an embedded quote, curly ones too, is doubled."""
    return "'" + re.sub("(['\u2018-\u201b])", r"\1\1", str(value)) + "'"


def _native_spelling(path):
    """`cygpath -m` for a path that is already native: forward slashes. None for an MSYS-style
    path (/tmp/x), which only Git Bash can translate."""
    path = str(path)
    if not path or path.startswith("/"):
        return None
    return path.replace("\\", "/")


def windows_send_plan(work, args, guard_pid, started):
    """What the script's `--guarded` step would hand the multiplexer for a PLAIN key send on
    Windows, built without Git Bash: {"tmux", "argv", "send", "target", "timeout", "expected_pid"},
    where argv is the multiplexer's whole command line after the binary. None when this is not
    such a send (a fenced action, an argument the script would refuse, a socket or interpreter
    only Git Bash can spell, a `tmux` that is not a native program): the script then runs it.

    This mirrors src/tmux-pane-keys.sh line for line: the same option parsing, the same claim
    and orphan commands for the server's shell, the same quoting and the same fence around
    send-keys. tests/tmux-pane-keys-windows-direct.test.py holds the two to the same argv."""
    tmux_bin, sock, target, timeout, py, expected, keys = "tmux", "", "", str(WINDOWS_SEND_S), "", "", []
    it = iter(list(args))
    for arg in it:
        try:
            if arg == "--tmux":
                tmux_bin = next(it)
            elif arg == "--python":
                py = next(it)
            elif arg == "-S":
                sock = next(it)
            elif arg == "-t":
                target = next(it)
            elif arg == "--expected-pid":
                expected = next(it)
            elif arg == "--timeout":
                timeout = next(it)
            elif arg == "--":
                keys = list(it)
            else:
                return None            # --fence, --fence-keys, or an argument the script refuses
        except StopIteration:
            return None
    if not (tmux_bin and sock and target and keys and py):
        return None
    if not re.fullmatch(r"[0-9]*", expected) or not re.fullmatch(r"[0-9]+", timeout) or int(timeout) <= 0:
        return None
    if not started or any("\0" in a or "\n" in a or "\r" in a for a in (target, *keys)):
        return None
    resolved = shutil.which(tmux_bin)
    if not resolved or not resolved.lower().endswith(".exe"):
        return None
    here = _native_spelling(Path(__file__).resolve().parent)
    sock, work, py = _native_spelling(sock), _native_spelling(work), _native_spelling(py)
    if not (here and sock and work and py):
        return None
    # PowerShell leaves no exit code when it cannot start the program: that must not read as success.
    claimer = "$global:LASTEXITCODE = 1; & %s %s" % (_ps_quote(py), _ps_quote(here + "/tmux_pane_keys.py"))
    orphan = "%s orphan %s; exit $LASTEXITCODE" % (claimer, _ps_quote(work))
    claim = "%s claim %s %d %d; exit $LASTEXITCODE" % (claimer, _ps_quote(work), int(guard_pid), int(started))
    send_keys = "send-keys -t " + tmux_quote(target)
    for key in keys:
        if key.endswith("\\;"):
            key = key[:-2] + ";"
        elif key.endswith(";"):
            key = key[:-1]
        send_keys += " " + tmux_quote(key)
    run_orphan = tmux_quote("run-shell " + tmux_quote(orphan))
    if expected:
        safe = "#{&&:#{==:#{pane_pid},%s},#{==:#{pane_in_mode},0}}" % expected
        send = "copy-mode -q -t %s ; if-shell -F -t %s %s %s %s" % (
            tmux_quote(target), tmux_quote(target), tmux_quote(safe), tmux_quote(send_keys), run_orphan)
    else:
        send = "copy-mode -q -t %s ; if-shell -F -t %s '#{pane_in_mode}' %s %s" % (
            tmux_quote(target), tmux_quote(target), run_orphan, tmux_quote(send_keys))
    return {"tmux": resolved, "argv": ["-u", "-S", sock, "if-shell", "-t", target, claim, send],
            "send": send, "target": target, "timeout": int(timeout), "expected_pid": expected}


def windows_direct_send(work, args, guard_pid, started, out, err):
    """Run a plain key send's one multiplexer command from this process: what the script's
    `--guarded` step does, without starting Git Bash and its two dozen subshells (seconds per
    send on Windows). Returns a result with .returncode, or None when the script must run it
    (not Windows, switched off with SUTANDO_PANE_KEYS_DIRECT=0, or not a plain send).

    The guard is untouched: the same ticket, the same server-side claim that orphans the ticket
    when this process is gone, the same fence on the pane's pid and mode, the same time limit."""
    if not WINDOWS or os.environ.get(DIRECT_ENV, "1") == "0":
        return None
    try:
        plan = windows_send_plan(work, args, guard_pid, started)
    except (OSError, ValueError):
        plan = None
    if plan is None:
        return None
    work = Path(work)
    (work / "cmd").write_bytes((plan["send"] + "\n").encode("utf-8"))
    rc = 0
    with (work / "out").open("wb") as tmux_out, (work / "err").open("wb") as tmux_err:
        try:
            proc = subprocess.Popen([plan["tmux"], *plan["argv"]], stdin=subprocess.DEVNULL,
                                    stdout=tmux_out, stderr=tmux_err, close_fds=True)
        except OSError:
            return None                 # nothing was sent: the script gets the same send
        try:
            rc = proc.wait(timeout=plan["timeout"])
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            (work / "timed-out").touch()
            err.write(("tmux-pane-keys: if-shell to %s timed out after %ds\n"
                       % (plan["target"], plan["timeout"])).encode("utf-8"))
            rc = 124
    if plan["expected_pid"] and rc == 0 and (work / "ticket.orphaned").exists():
        rc = 1
    out.write((work / "out").read_bytes())
    err.write((work / "err").read_bytes())
    out.flush()
    err.flush()
    return subprocess.CompletedProcess([plan["tmux"], *plan["argv"]], rc)


def _still_may(token, screen, at, with_width=False):
    """The sender's own check of the composer, on this screen. Only the sender in this repo asks for it."""
    from delivery.pane_gate import asked_again
    try:
        if with_width:
            x, y, width = map(int, at.split())
            return asked_again(token, screen, (x, y), width)
        x, y = map(int, at.split())
        return asked_again(token, screen, (x, y))
    except (ValueError, KeyError, TypeError):
        return False


def _last_look(work):
    """The screen check again, in the step right before the key. True when none was asked for."""
    try:
        asked = (work / "look").read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        allowed = windows_screen_check(*json.loads(asked))
        if allowed is UNREAD:
            (work / "unread").touch()
        return allowed is True
    except (ValueError, TypeError, IndexError):
        return False


def windows_claim(work, pid, started):
    """The server-side claim where the server's shell is not POSIX: take the one-time ticket, then
    orphan it unless the screen still allows the send and the guard still runs as the same process. 0 only for a
    claim that may send."""
    work = Path(work)
    try:
        os.rename(work / "ticket", work / "ticket.claimed")
    except OSError:
        return 1
    if _last_look(work) and int(started) and _windows_started(pid) == int(started):
        return 0
    windows_orphan(work)
    return 1


def windows_orphan(work):
    work = Path(work)
    if not (work / "ticket.claimed").exists():
        return 1
    try:
        os.rename(work / "ticket.claimed", work / "ticket.orphaned")
    except OSError:
        (work / "ticket.orphaned").touch()      # held open by another program: still never read as sent
    return 0


def _main():
    action, socket, *args = sys.argv[1:]
    # Windows server-side steps: `socket` is the send's work directory here.
    if action == "claim":
        return windows_claim(socket, *args)
    if action == "orphan":
        return windows_orphan(socket)
    try:
        if action == "run":
            rc = run_guarded(socket, args)
        elif action == "line-lock":     # <fd> <seconds>, on the caller's own open file
            return 0 if wait_line(int(args[0]), float(args[1])) else BUSY
        elif action == "settle-line":   # <target>; stdout says what was done, if anything
            rc, done = settle_line(socket, args[0])
            print(done, end="")
            return rc
        elif action == "recover":
            replace_unreadable_guard(socket)
            with prepare_guard(socket).open("ab") as stream:
                rc = _lock_fd(stream.fileno())
                if rc != BUSY:
                    rc = finish_guard(socket, completed=True)
        else:
            return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"tmux-pane-keys: guard unreadable; recovery required: {exc}", file=sys.stderr)
        return UNCERTAIN
    if rc == BUSY:
        print("tmux-pane-keys: another sender is busy; retry later", file=sys.stderr)
    elif rc == UNCERTAIN:
        print(f"tmux-pane-keys: uncertain send; sends blocked by {guard_path(socket)} until recovery", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(_main())
