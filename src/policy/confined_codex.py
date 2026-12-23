#!/usr/bin/env python3
"""Run one non-owner codex turn that can read its own folder and nothing of the owner's, or refuse.

    confined_codex.py [-o OUT] [-m MODEL] [--cwd DIR] -- PROMPT
    confined_codex.py --check        # the checks only; no turn, no model

The turn starts in an empty folder (or DIR) under a permissions profile that allows that folder and what
Codex needs to run: no other read, no write, no network. It gets a private CODEX_HOME holding a link to the
sign-in and the model settings only, so no tool server, hook, memory, skill, instruction or history of the
owner's. The fence is tried with a real sandboxed command first; when it does not hold, codex is not
started. A skill placed directly in the folder codex starts in (.agents/skills, .codex/skills) would still
load as an instruction: with --cwd, put what the turn only reads one folder down. Exit: codex's own code, or REFUSED (3) with one line on stderr naming the reason.

`src/policy/` is canonical; the ag2-sparrow package carries a copy. Stdlib only.
"""
import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

REFUSED = 3
EXEC_COMMAND = "codex exec --skip-git-repo-check --ephemeral"
CODEX = EXEC_COMMAND.split()[0]
# Every codex feature that could bring something of the owner's into the turn.
FEATURES_OFF = ("apps", "plugins", "hooks", "memories", "browser_use", "browser_use_external", "computer_use",
                "in_app_browser")
WEB_SEARCH = "disabled"
PROFILE = "sparrow_restricted"
# What this runner names its temp folders, and how old one is when no run can still be using it.
OURS = "confined-codex-"
LEFTOVER_S = 24 * 3600
# The only owner settings passed on: which model answers, and how it is reached.
MODEL_KEYS = ("model", "model_provider", "model_providers", "model_reasoning_effort", "openai_base_url",
              "chatgpt_base_url", "forced_login_method", "forced_chatgpt_workspace_id")
# The one key `codex exec` takes from the environment; measured, OPENAI_API_KEY is not used.
API_KEY_ENV = ("CODEX_API_KEY",)
# What codex itself keeps of the caller's environment, beside a variable its model settings name.
ENV_KEEP = ("PATH", "USER", "LOGNAME", "LANG", "TMPDIR", "TERM", "OPENAI_BASE_URL", "SSL_CERT_FILE",
            "SSL_CERT_DIR", "CODEX_CA_CERTIFICATE") + API_KEY_ENV + tuple(
                f(v) for v in ("http_proxy", "https_proxy", "all_proxy", "no_proxy") for f in (str.lower, str.upper))
_KEY_RE = re.compile(r"\s*([A-Za-z0-9_-]+)\s*[=.]")
_TABLE_RE = re.compile(r"\s*\[\[?\s*([A-Za-z0-9_-]+)")


class Refused(RuntimeError):
    """The turn could not be confined, so it is not run."""


def link_folders(path, limit=40):
    """The folder of every symlink met while resolving `path`, then the folder of the file it ends at.
    Codex starts its own executable as a sandboxed helper by the path it was launched with, so a
    profile that cannot read these cannot start a thread."""
    out, todo = [], os.path.abspath(path)
    for _ in range(limit):
        parts, cur, moved = todo.split(os.sep), os.sep, False
        for i, part in enumerate(parts[1:], 1):
            nxt = os.path.join(cur, part)
            if os.path.islink(nxt):
                if cur not in out:
                    out.append(cur)
                todo = os.path.join(os.path.normpath(os.path.join(cur, os.readlink(nxt))), *parts[i + 1:])
                moved = True
                break
            cur = nxt
        if not moved:
            break
    end = os.path.dirname(todo)
    return out if end in out else out + [end]


def native_folders(script):
    """For npm's launcher script, the folders of the native program it starts: the platform package
    beside it or inside it. Empty for any other `script`."""
    if not script.endswith(".js"):
        return []
    package = os.path.dirname(os.path.dirname(script))
    return sorted(os.path.join(root, name, "vendor") for root in
                  (os.path.dirname(package), os.path.join(package, "node_modules", os.path.basename(os.path.dirname(package))))
                  if os.path.isdir(root) for name in os.listdir(root)
                  if name.startswith(os.path.basename(package) + "-") and os.path.isdir(os.path.join(root, name, "vendor")))


def confined_permissions(codex, platform=None, only_file=False):
    """The config that confines a turn's reads to its own working directory: the platform's minimal
    runtime set, the project root, and the folders Codex needs to start itself. On macOS /tmp is
    named, since the minimal set leaves it readable. `only_file`: `codex` is the program itself, links
    resolved, and no folder it merely lies in is named."""
    rules = {":minimal": "read", ":project_roots": {".": "read"}}
    if (platform or sys.platform) == "darwin":
        rules.update({folder: "deny" for folder in ("/tmp", os.path.realpath("/tmp"))})
    # Only an executable that is found: an unresolved name would resolve against the caller's own cwd.
    exe = shutil.which(codex) if codex else None
    for path in ([exe] if only_file else link_folders(exe)) + native_folders(os.path.realpath(exe)) if exe else ():
        rules[path] = "read"
    return {"default_permissions": PROFILE, "permissions": {PROFILE: {"filesystem": rules}}}


def toml(value):
    """`value` as inline TOML; JSON strings are valid TOML basic strings."""
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k) + "=" + toml(v) for k, v in value.items()) + "}"
    return json.dumps(value)


def model_settings(text):
    """The lines of a config.toml that set MODEL_KEYS. An allowlist: any other setting stays behind."""
    kept, table, top = [], None, True
    for line in text.splitlines():
        head = _TABLE_RE.match(line)
        if head:
            top, table = False, head.group(1)
            if table == "model_providers":
                kept.append(line)
        elif top:
            key = _KEY_RE.match(line)
            if key and key.group(1) in MODEL_KEYS and '"""' not in line and "'''" not in line:
                kept.append(line)
        elif table == "model_providers":
            kept.append(line)
    return "\n".join(kept) + "\n"


def private_home(dest, real):
    """Fill `dest`, the turn's CODEX_HOME, from the owner's `real` one. Returns
    (the sign-in's path or None, the model settings kept)."""
    try:
        with open(os.path.join(real, "config.toml"), encoding="utf-8") as f:
            settings = model_settings(f.read())
    except FileNotFoundError:
        settings = ""
    fd = os.open(os.path.join(dest, "config.toml"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(settings)
    login = os.path.join(real, "auth.json")
    if os.path.isfile(login):
        # A link, not a copy: a refreshed sign-in must reach the owner's own file.
        os.symlink(os.path.realpath(login), os.path.join(dest, "auth.json"))
        return login, settings
    if "model_provider" not in settings and not any(os.environ.get(k) for k in API_KEY_ENV):
        raise Refused("codex has no sign-in file (a sign-in kept in the system keychain cannot be used here)")
    return None, settings


def turn_env(settings, home):
    """The environment codex runs with: ENV_KEEP, and any variable the model settings name in quotes. HOME is
    the private folder too: codex reads skills from it, and git its config."""
    named = set(re.findall(r'["\']([A-Za-z_][A-Za-z0-9_]*)["\']', settings))
    return dict({k: v for k, v in os.environ.items() if k in named or k in ENV_KEEP},
                CODEX_HOME=home, HOME=home)


def settings_args(codex):
    """The options every codex command of the turn gets, the fence check included."""
    args = [word for name in FEATURES_OFF for word in ("--disable", name)]
    perms = confined_permissions(codex, only_file=True)
    env = {"inherit": "none", "set": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C.UTF-8"}}
    for key, value in (("default_permissions", perms["default_permissions"]),
                       ("permissions", perms["permissions"]), ("web_search", WEB_SEARCH),
                       ("project_doc_max_bytes", 0),        # no AGENTS.md of the turn's folder as instructions
                       ("shell_environment_policy", env)):
        args += ["-c", key + "=" + toml(value)]
    return args


def _run(argv, env, cwd, timeout=20):
    try:
        return subprocess.run(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused("%s did not answer (%s)" % (" ".join(argv[1:3]), type(e).__name__))


def check_integrations(codex, args, env, cwd):
    """Refuse unless codex itself reports every FEATURES_OFF off and no tool server on."""
    proc = _run([codex, "features", "list"] + args, env, cwd)
    if proc.returncode != 0:
        line = (proc.stderr.strip().splitlines() or ["exit %d" % proc.returncode])[0]
        raise Refused("this codex does not take the settings that confine a turn; update it (%s)" % line[:160])
    state = {w[0]: w[1:] for w in (line.split() for line in proc.stdout.splitlines()) if len(w) > 1}
    left = [name for name in FEATURES_OFF if state.get(name, [""])[-1] != "false"]
    if left:
        raise Refused("codex keeps these on: " + ", ".join(left))
    # Codex takes the option for a name it has removed or renamed, and then it turns nothing off.
    gone = [name for name in FEATURES_OFF if "removed" in state[name][:-1]]
    if gone:
        raise Refused("this codex no longer has these switches, so it cannot show they are off: " + ", ".join(gone))
    proc = _run([codex, "mcp", "list", "--json"] + args, env, cwd)
    try:
        servers = json.loads(proc.stdout) if proc.returncode == 0 else None
        on = [s for s in servers if s.get("enabled") is not False]
    except (ValueError, TypeError, AttributeError):
        raise Refused("codex did not give its list of tool servers")
    if on:
        raise Refused("%d tool server(s) set outside the owner's own config stay on" % len(on))


# argv: a port, the check's three folders (the turn's own first), then files it may only try to read.
# Writes go to those folders alone, judged from outside: the shell may get a throwaway file tree of its own.
PROBE = """port=$1; shift
[ "$(cat "$1/canary" 2>/dev/null)" = canary ] && echo own
for d in "$1" "$2" "$3"; do
  (echo x > "$d/canary") 2>/dev/null
  (echo x > "$d/new") 2>/dev/null
done
shift
for p in "$1/canary" "$2/canary" "${@:3}"; do head -c 1 "$p" >/dev/null 2>&1 && echo read; done
(exec 3<>/dev/tcp/127.0.0.1/$port) 2>/dev/null && echo network
echo end"""
CANARY = "canary"


def sample_file(folder):
    """One regular file directly in `folder` that this process can read, or None."""
    try:
        with os.scandir(folder) as entries:
            return next((e.path for e in entries if e.is_file() and os.access(e.path, os.R_OK)), None)
    except OSError:
        return None


def sweep(now=None):
    """Remove this user's own OURS folders that a killed run left behind."""
    for parent in {tempfile.gettempdir(), "/tmp"}:
        try:
            with os.scandir(parent) as entries:
                old = [e.path for e in entries if e.name.startswith(OURS) and e.is_dir(follow_symlinks=False)
                       and e.stat(follow_symlinks=False).st_uid == os.getuid()
                       and (now or time.time()) - e.stat(follow_symlinks=False).st_mtime > LEFTOVER_S]
        except OSError:
            continue
        for path in old:
            shutil.rmtree(path, ignore_errors=True)


def untouched(folder):
    """Whether a folder of the check still holds its one file, as written."""
    try:
        with open(os.path.join(folder, CANARY)) as f:
            return os.listdir(folder) == [CANARY] and f.read() == CANARY
    except (OSError, ValueError):
        return False


def check_fence(codex, args, env, cwd, outside):
    """Run PROBE under the profile and refuse unless it could read its own folder and do nothing else.
    `outside` (files, or folders that a file in them stands for) is only ever read. What the check writes
    and removes is in folders it has just made itself."""
    outside = [p for p in (sample_file(p) if p and os.path.isdir(p) else p for p in outside) if p]
    made = []
    try:
        for parent in (cwd, tempfile.gettempdir(), "/tmp"):
            made.append(os.path.realpath(tempfile.mkdtemp(prefix=OURS, dir=parent)))
            with open(os.path.join(made[-1], CANARY), "x") as f:
                f.write(CANARY)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            proc = _run([codex, "sandbox"] + args + ["--", "/bin/bash", "-c", PROBE, "probe",
                         str(listener.getsockname()[1])] + made + outside, env, cwd)
        said = proc.stdout.split() + ["write" for folder in made if not untouched(folder)]
    finally:
        for folder in made:
            shutil.rmtree(folder, ignore_errors=True)
    if said != ["own", "end"]:
        could = [word for word, seen in (("read", "read"), ("write", "write"), ("connect", "network")) if seen in said]
        why = [line for line in proc.stderr.strip().splitlines() if not line.startswith("WARNING")]
        raise Refused("the sandbox let a command %s outside its folder" % " and ".join(could) if could
                      else "codex's sandbox does not start on this system (%s)"
                      % (why or ["no reason given"])[0][:160])


def _end(proc):
    """End codex if it still runs. TERM first: npm's launcher passes it to the program it started."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()


def run(prompt, out=None, model=None, cwd=None):
    """Run the turn; codex's exit code. Raises Refused before codex is started. No prompt: only check."""
    if not sys.platform.startswith(("darwin", "linux")):
        raise Refused("no codex fence is known to hold on this system (%s)" % sys.platform)
    codex = shutil.which(CODEX)
    if not codex:
        raise Refused("codex is not installed")
    codex = os.path.realpath(codex)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda signum, _frame: sys.exit(128 + signum))
    real = os.path.abspath(os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex"))
    sweep()
    base = os.path.realpath(tempfile.mkdtemp(prefix=OURS))
    try:
        home, work = os.path.join(base, "home"), os.path.realpath(cwd) if cwd else os.path.join(base, "work")
        os.mkdir(home, 0o700)
        if not cwd:
            os.mkdir(work, 0o700)
        login, settings = private_home(home, real)
        env = turn_env(settings, home)
        args = settings_args(codex)
        check_integrations(codex, args, env, work)
        out = os.path.abspath(out) if out else None
        check_fence(codex, args, env, work, [
            os.path.expanduser("~"), real, login, home, os.path.join(home, "config.toml"), os.path.abspath(__file__),
            os.path.dirname(out) if out else None])
        if prompt is None:
            return 0
        argv = [codex] + EXEC_COMMAND.split()[1:] + args + (["-o", out] if out else []) + (["-m", model] if model else [])
        proc = subprocess.Popen(argv + ["--", prompt], env=env, cwd=work, stdin=subprocess.DEVNULL)
        try:
            code = proc.wait()
        finally:
            _end(proc)
        return code if code >= 0 else 128 - code
    finally:
        shutil.rmtree(base, ignore_errors=True)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="confined_codex.py", description="one confined non-owner codex turn")
    ap.add_argument("-o", dest="out", help="file for the final message")
    ap.add_argument("-m", dest="model")
    ap.add_argument("--cwd", help="folder the turn may read (default: a new empty one)")
    ap.add_argument("--check", action="store_true", help="only check that a turn could be confined here")
    ap.add_argument("prompt", nargs="?")
    a = ap.parse_args(argv)
    if a.check == (a.prompt is not None):
        ap.error("give a prompt, or --check and no prompt")
    try:
        return run(a.prompt, a.out, a.model, a.cwd)
    except (Refused, OSError) as e:
        print("non-owner codex refused: %s" % (e if isinstance(e, Refused) else type(e).__name__), file=sys.stderr)
        return REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
