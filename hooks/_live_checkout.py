"""Would a Bash command's git call change the running service's own checkout?

The service's checkout is the configured repo root, on its main branch. `git merge`, `commit`, `rebase`,
`checkout`, `switch`, `cherry-pick`, `revert`, `am`, `reset --hard` and a `pull` that is not fast-forward only
move the files the running programs load, so an agent works in a worktree instead. `git pull --ff-only` and
every read stay allowed; `restore` and `clean` are left out.

The directory a call runs in follows the command's own `cd`s: after a `cd` joined by `&&` the call runs
only if the cd worked (a missing target runs nothing); after any other operator it may run where the cd
started, so both places count. A `cd` that is itself conditional (after `&&` or `||`, or inside `then`,
`do`, `else`) may be skipped, so the place before it counts too. A target that cannot be read (a variable, a substitution) counts as missing.
Never raises; an answer it cannot get is "no".
"""
import os
import re
import subprocess

BLOCKED = ("merge", "commit", "rebase", "checkout", "switch", "cherry-pick", "revert", "am")
MAIN = ("main", "master")
OPT_WITH_ARG = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix", "--config-env")
BRANCH_WORDS = ("then", "do", "else", "elif")
PREFIX = ("sudo", "command", "exec", "nohup", "time", "env", "builtin", "noglob", "nice")
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
UNREADABLE = re.compile(r"[$`*?\[]")
GIT_TIMEOUT_S = 5

MESSAGE = ("`git %s` here would change the running service's own checkout (%s, on its main branch), which the "
           "running programs load. Work in a worktree: `git -C %s worktree add <path> -b <branch> origin/main`, "
           "then `git -C <path> ...`. `git pull --ff-only` is allowed.")


def _git(args, cwd=None):
    try:
        done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def toplevel(directory):
    """The real path of the repository's top directory for `directory`, None when it is none or missing."""
    if not directory or not os.path.isdir(directory):
        return None
    top = _git(["-C", directory, "rev-parse", "--show-toplevel"])
    return os.path.realpath(top) if top else None


def on_main(top):
    return _git(["-C", top, "symbolic-ref", "--short", "-q", "HEAD"]) in MAIN


def parse_git(words):
    """(subcommand, args after it, [directory options in order], git_dir, work_tree, [-c values]) for a `git ...` word list."""
    dirs, git_dir, work_tree, confs, i = [], None, None, [], 1
    while i < len(words):
        w = words[i]
        if w in OPT_WITH_ARG and i + 1 < len(words):
            if w == "-C":
                dirs.append(words[i + 1])
            elif w == "-c":
                confs.append(words[i + 1])
            elif w == "--git-dir":
                git_dir = words[i + 1]
            elif w == "--work-tree":
                work_tree = words[i + 1]
            i += 2
            continue
        if w.startswith("--git-dir="):
            git_dir = w.split("=", 1)[1]
        elif w.startswith("--work-tree="):
            work_tree = w.split("=", 1)[1]
        elif not w.startswith("-"):
            return w, words[i + 1:], dirs, git_dir, work_tree, confs
        i += 1
    return None, [], dirs, git_dir, work_tree, confs


def changes_checkout(sub, rest, confs=(), top=None):
    """Whether this call changes the checkout. `git pull` does unless it can only fast-forward: `--ff-only`, a
    `-c pull.ff=only`, or the repository's own `pull.ff=only` (read here) with no flag that overrides it."""
    if sub == "pull":
        if any(a in ("--no-ff", "--ff", "--rebase", "-r", "--squash") or a.startswith("--rebase=") for a in rest):
            return True
        if "--ff-only" in rest or "pull.ff=only" in confs:
            return False
        return not top or _git(["-C", top, "config", "--get", "pull.ff"]) != "only"
    return sub in BLOCKED or (sub == "reset" and "--hard" in rest)


def _effective(base, dirs, git_dir, work_tree):
    d = base
    for p in dirs:
        d = os.path.normpath(os.path.join(d, os.path.expanduser(p)))
    if work_tree:
        d = os.path.normpath(os.path.join(d, os.path.expanduser(work_tree)))
    elif git_dir:
        g = os.path.normpath(os.path.join(d, os.path.expanduser(git_dir)))
        d = os.path.dirname(g) if os.path.basename(g) == ".git" else g
    return d


def _command(seg):
    i = 0
    while i < len(seg) and (ASSIGN.match(seg[i]) or seg[i] in PREFIX):
        i += 1
    return seg[i:]


def _segments(words):
    """[("seg", [text...]) | ("op", text)] from the scanner's words."""
    out, seg = [], []
    for w in words:
        if w.is_operator:
            if seg:
                out.append(("seg", seg))
                seg = []
            out.append(("op", w.text))
        else:
            seg.append(w.text)
    if seg:
        out.append(("seg", seg))
    return out


def _cd_target(args, here):
    """The directory a `cd` goes to from `here`, None when it is missing or cannot be read."""
    args = [a for a in args if not a.startswith("-") or a == "-"]
    target = args[0] if args else "~"
    if UNREADABLE.search(target) or target == "-":
        return None
    path = os.path.normpath(os.path.join(here, os.path.expanduser(target)))
    return path if os.path.isdir(path) else None


def git_calls(words, start):
    """[(git words, {directories it may run in})] for every `git` call in `words`.

    `strict` is where a call joined by `&&` runs (every earlier step worked), `loose` where one joined by
    any other operator may (an earlier `cd` may have failed and left the shell where it was)."""
    calls, strict, loose, stack, last_op = [], {start}, {start}, [], ""
    for kind, val in _segments(words):
        if kind == "op":
            last_op = val
            if val == "(":
                stack.append((strict, loose))
            elif val == ")" and stack:
                strict, loose = stack.pop()
            if val != "&&":
                strict = set(loose)
            continue
        cmd = _command(val)
        if not cmd:
            continue
        base = os.path.basename(cmd[0])
        if base in ("cd", "pushd"):
            target = lambda d: _cd_target(cmd[1:], d)  # noqa: E731
            conditional = last_op in ("&&", "||") or val[0] in BRANCH_WORDS
            strict = {t for t in (target(d) for d in strict) if t}
            loose = {target(d) or d for d in loose} | (loose if conditional else set())
        elif base == "git":
            calls.append((cmd, set(strict)))
    return calls


def refusal(words, start, repo):
    """The message when a git call in `words` (run from `start`) changes the checkout at `repo` on main, else None."""
    try:
        live = toplevel(repo)
        if not live or not on_main(live):
            return None
        for cmd, dirs in git_calls(words, start):
            sub, rest, opts, git_dir, work_tree, confs = parse_git(cmd)
            if sub not in BLOCKED + ("reset", "pull"):
                continue
            for d in dirs:
                top = toplevel(_effective(d, opts, git_dir, work_tree))
                if top == live and changes_checkout(sub, rest, confs, top):
                    return MESSAGE % (sub if sub != "reset" else "reset --hard", live, live)
    except Exception:  # noqa: BLE001 - a question that cannot be answered is not a refusal
        return None
    return None
