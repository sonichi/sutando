#!/usr/bin/env python3
"""Per-account setup tokens: which launch is issued a client secret, how it reaches the session (a
one-time 0600 file, never an argv), that a relaunch retires the old one, enrolment, the shared route
rule, and that a secret reaches no file, relaunch or other session. Fake `security`, `tmux` and
`claude` stand in; every value is fake and no real Keychain item is read."""
from __future__ import annotations

import atexit
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import claude_setup_token as cst  # noqa: E402

fails = 0


def check(cond: bool, name: str, detail: str = "") -> None:
    global fails
    print(f"  {'ok  ' if cond else 'FAIL'} {name}{'' if cond else ' — ' + detail}")
    if not cond:
        fails += 1


tmp = Path(tempfile.mkdtemp(prefix="claude-setup-token-"))
atexit.register(shutil.rmtree, tmp, True)
cst.vault_intercept._manifest_path = lambda: str(tmp / "vault" / "keys.json")
cst.vault_intercept._LEGACY_MANIFEST_PATH = str(tmp / "vault-user" / "keys.json")
CORE = tmp / "core-ccd"
WORKER = tmp / "worker-ccd"
for d in (CORE, WORKER):
    d.mkdir()
(CORE / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": "u", "organizationUuid": "o",
                                                                 "emailAddress": "a@example.test"}}))
KEY = cst.claude_account.account_fingerprint(str(CORE))
PROXY = {"ANTHROPIC_BASE_URL": "http://localhost:7846"}
INDEX = {KEY: {"label": "a@example.test"}}

# 1. Which launch is eligible, and the one route rule preflight shares.
el = cst.eligible
check(el(str(CORE), PROXY, INDEX, str(CORE), "darwin"), "1 core folder + local proxy + a token: eligible")
check(not el(str(WORKER), PROXY, INDEX, str(CORE), "darwin"), "1 a worker on its own folder: not eligible")
check(not el(str(CORE), {"ANTHROPIC_BASE_URL": "https://gateway.example.test"}, INDEX, str(CORE), "darwin"),
      "1 another provider route: not eligible")
check(not el(str(CORE), {}, INDEX, str(CORE), "darwin"), "1 no proxy route at launch: not eligible")
check(not el(str(CORE), PROXY, {}, str(CORE), "darwin"), "1 nothing enrolled: not eligible (as before)")
check(not el(str(CORE), PROXY, INDEX, str(CORE), "linux"), "1 not macOS: not eligible")
rr = cst.route_allows_setup_token
check(not rr({}, True, True) and not rr(PROXY, True, False), "1 route rule: direct mode never")
check(rr({}, False, True) and not rr({}, None, False), "1 route rule: unset base URL only before routing")
check(not rr({"ANTHROPIC_BASE_URL": "https://gateway.example.test"}, False, True), "1 route rule: other base URL never")
check(all(cst.is_local_proxy(u) for u in ("http://127.0.0.1:7846", "http://[::1]:7846/"))
      and not cst.is_local_proxy("http://localhost:7846.evil.test"), "1 local-proxy predicate is exact")

# 2. Keying and stripping an inherited secret.
seen = []
check(cst.has_token(KEY, exists=lambda s: seen.append(s) or True) and seen == [f"CLAUDE_CODE_OAUTH_TOKEN_{KEY}"],
      "2 a token is looked up under the account's key", repr(seen))
check(not cst.has_token("not-a-key", exists=lambda s: True) and not cst.has_token(None, exists=lambda s: True),
      "2 no key, no lookup")
fake_secret = cst.CLIENT_PREFIX + "0" * 64
check(cst.strip_client_secret({"CLAUDE_CODE_OAUTH_TOKEN": fake_secret, "A": "1"}) == {"A": "1"}, "2 a client secret is stripped")
check(cst.strip_client_secret({"CLAUDE_CODE_OAUTH_TOKEN": "explicit-fake"}) == {"CLAUDE_CODE_OAUTH_TOKEN": "explicit-fake"},
      "2 an explicit token is kept")

# 3. One prefix across Python, shell and the proxy.
sh = (REPO / "src" / "claude_setup_token.sh").read_text()
ts = (REPO / "skills" / "quota-tracker" / "scripts" / "credential-proxy.ts").read_text()
check(sh.startswith("#!/usr/bin/env bash\n"), "3 the shell helper has a shebang (shellcheck SC2148)")
check(f'SUTANDO_SETUP_TOKEN_CLIENT_PREFIX="{cst.CLIENT_PREFIX}"' in sh, "3 shell prefix matches")
check(f"CLIENT_PREFIX = '{cst.CLIENT_PREFIX}'" in ts and f"SETUP_TOKEN_SERVICE_PREFIX = '{cst.SERVICE_PREFIX}'" in ts,
      "3 proxy constants match")

# 4. Issuing secrets: random, per session, a relaunch retires the old one, private files.
cdir = tmp / "clients"
f1 = cst.issue_client(cdir, "core-x")
s1, g1 = f1.read_text().split()
fw = cst.issue_client(cdir, "worker-y")
f2 = cst.issue_client(cdir, "core-x")
s2, g2 = f2.read_text().split()
reg = dict(cst.read_registry(cdir))
check(s1 != s2 and s1.startswith(cst.CLIENT_PREFIX) and len(s1) == len(cst.CLIENT_PREFIX) + 64, "4 each launch gets a fresh 32-byte secret")
check(reg == {"core-x": s2, "worker-y": fw.read_text().split()[0]}, "4 a relaunch replaces that session's secret; others keep theirs", repr(reg))
mode = lambda p: stat.S_IMODE(p.stat().st_mode)  # noqa: E731
check(mode(cdir) == 0o700 and mode(cdir / cst.REGISTRY) == 0o600 and mode(f2) == 0o600, "4 directory 0700, files 0600")
lines_now = [sess for sess, _ in cst.read_registry(cdir)]
check(lines_now.count("core-x") == 1 and s1 not in (cdir / cst.REGISTRY).read_text(),
      "4 one registry line per session: the old secret is gone after the new launch", repr(lines_now))
check(g1 != g2 and dict((s, g) for s, _, g in cst.registry_entries(cdir))["core-x"] == g2,
      "4 each launch gets its own generation, in its launch file and its registry line", repr((g1, g2)))
# Eight processes released at the same instant contend for the lock; each prints the last file it was issued.
conc = tmp / "concurrent-clients"
go = time.time() + 2.0
racer = ("import sys, time; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import claude_setup_token as c;"
         " d = Path(sys.argv[2]); time.sleep(max(0.0, float(sys.argv[4]) - time.time()));"
         " last = [c.issue_client(d, sys.argv[3]) for _ in range(40)][-1]; print(last.read_text().strip())")
procs = [subprocess.Popen([sys.executable, "-c", racer, str(REPO / "src"), str(conc), f"sess-{i}", repr(go)],
                          stdout=subprocess.PIPE, text=True) for i in range(8)]
issued = {f"sess-{i}": tuple(pr.communicate(timeout=120)[0].split()) for i, pr in enumerate(procs)}
raw = (conc / cst.REGISTRY).read_text().splitlines()
entries = cst.registry_entries(conc)
check(len(raw) == len(entries) == 8, "4 racing launches: every registry line is whole (none torn or dropped)", repr(raw))
check({s: (v, g) for s, v, g in entries} == issued,
      "4 racing launches: each session's line is the last secret and generation it was issued (no lost update)",
      repr(entries))
try:
    cst.issue_client(cdir, "")
    check(False, "4 no session, no secret")
except ValueError:
    check(True, "4 no session, no secret")

# 5. Enrolment: the Keychain prompts for the token; the index keeps the label only.
index = tmp / "state" / "claude-setup-tokens.json"
runs = []
rc = cst.enroll(str(CORE), index, run=lambda argv, **k: runs.append(argv), exists=lambda s: True, now=lambda: 7)
check(rc == 0 and runs and runs[0][-1] == "-w" and runs[0][runs[0].index("-s") + 1] == f"CLAUDE_CODE_OAUTH_TOKEN_{KEY}",
      "5 enroll prompts via `security ... -w` for the account's service", repr(runs))
data = json.loads(index.read_text())
check(data == {KEY: {"label": "a@example.test · org o", "enrolled_at": 7}} and mode(index) == 0o600,
      "5 the index holds the label, owner-only", repr(data))
check(cst.enroll(str(WORKER), index, run=lambda *a, **k: None, exists=lambda s: True) == 1,
      "5 a folder with no signed-in account cannot enroll")
from _helpers import fake_security  # noqa: E402

fake_security.install(tmp / "sec-bin", tmp / "sec-store")
token = fake_security.item(tmp / "sec-store", "sutando", f"CLAUDE_CODE_OAUTH_TOKEN_{KEY}")
outer_path, enrolled = os.environ["PATH"], index.read_text()
os.environ["PATH"] = f"{tmp / 'sec-bin'}{os.pathsep}{outer_path}"


def removing(*faults):
    """(exit, what it said, how long it took, is the token there, is the entry there) of one remove."""
    import contextlib
    import io
    token.write_text("made-up")
    index.write_text(enrolled)
    for name in faults:
        (tmp / "sec-store" / name).write_text("")
    said, began = io.StringIO(), time.monotonic()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        code = cst.remove(str(CORE), index)
    took = time.monotonic() - began
    for name in faults:
        (tmp / "sec-store" / name).unlink()
    return code, said.getvalue(), took, token.exists(), KEY in json.loads(index.read_text())


vi = cst.vault_intercept
waits = vi._KEYCHAIN_WRITE_TIMEOUT_S, vi._KEYCHAIN_READ_TIMEOUT_S, vi._WRITER_LOCK_WAIT_S
check(waits[0] == 15, "5 a delete gives up after 15 seconds")
vi._KEYCHAIN_WRITE_TIMEOUT_S, vi._KEYCHAIN_READ_TIMEOUT_S, vi._WRITER_LOCK_WAIT_S = 1, 1, 0.3
code, said, took, there, listed = removing("hang-delete")
with vi.writer_lock(0):
    pass
check(code == 1 and took < 20 and there and listed and said.startswith("Not removed"),
      "5 a delete that hangs is given up, the lock is free and the entry stays", repr((code, said, took, there, listed)))
code, said, took, there, listed = removing("fail-delete")
check(code == 1 and there and listed and said.startswith("Not removed:") and "Removed." not in said,
      "5 a delete that failed is not told as removed and the entry stays", repr((code, said, there, listed)))
code, said, took, there, listed = removing("hang-find")
check(code == 1 and listed and said.startswith("Not removed for certain"), "5 a delete nobody could read back keeps the entry", repr(said))
held = subprocess.Popen([sys.executable, "-c", "import sys, time; sys.path.insert(0, sys.argv[1])\n"
                         "from file_lock import locked_file\nwith locked_file(sys.argv[2]):\n"
                         "    print('held', flush=True); time.sleep(60)",
                         str(REPO / "src"), vi.user_writer_lock_path()], stdout=subprocess.PIPE, text=True)
held.stdout.readline()
code, said, took, there, listed = removing()
held.kill()
held.wait()
check(code == 1 and there and listed and "another secret is being saved" in said,
      "5 remove changes nothing while another writer holds the vault's lock", repr((code, said, there, listed)))
lock = Path(vi.user_writer_lock_path())
lock.chmod(0)
code, said, took, there, listed = removing()
lock.chmod(0o600)
check(code == 1 and there and listed and "lock file could not be opened" in said, "5 remove names a lock file it cannot open", repr(said))
code, said, took, there, listed = removing()
check(code == 0 and not there and not listed and "Removed." in said, "5 remove deletes the item and the index entry", repr((code, said)))
vi._KEYCHAIN_WRITE_TIMEOUT_S, vi._KEYCHAIN_READ_TIMEOUT_S, vi._WRITER_LOCK_WAIT_S = waits
os.environ["PATH"] = outer_path

# 6. The launcher: a secret only for the core's folder, delivered by file, nothing inherited anywhere.
bin_dir = tmp / "bin"
bin_dir.mkdir()
tmux_log = tmp / "tmux.txt"
record = tmp / "claude-env.txt"
(bin_dir / "claude").write_text(f'#!/bin/sh\nprintf "%s" "${{CLAUDE_CODE_OAUTH_TOKEN:-}}" > {json.dumps(str(record))}\n')
(bin_dir / "tmux").write_text(f"""#!/bin/sh
case "$3" in show-environment) [ -n "${{FAKE_TMUX_GLOBAL:-}}" ] && echo "$FAKE_TMUX_GLOBAL" && exit 0; exit 1 ;; esac
printf '%s\\n' "$@" >> {json.dumps(str(tmux_log))}
""")
for f in ("claude", "tmux"):
    (bin_dir / f).chmod(0o755)
idx_file = tmp / "launch-index.json"
idx_file.write_text(json.dumps(INDEX))
launch_dir = tmp / "launch-clients"
shim = tmp / "py"
shim.write_text(f"""#!/bin/sh
exec python3 -c '
import sys
from pathlib import Path
sys.platform = "darwin"
sys.path.insert(0, {json.dumps(str(REPO / "src"))})
import claude_account, claude_setup_token as c
claude_account.core_config_dir = lambda: {json.dumps(str(CORE))}
c.index_path = lambda w=None: Path({json.dumps(str(idx_file))})
c.client_dir = lambda w=None: Path({json.dumps(str(launch_dir))})
sys.exit(c.main(sys.argv[2:]))
' "$@"
""")
shim.chmod(0o755)
LAUNCH = f"""
set -u
REPO={json.dumps(str(REPO))}; PY={json.dumps(str(shim))}; TMUX_SOCKET={json.dumps(str(tmp / 's'))}; SESSION=core-x; BOOT_PROMPT=boot
. "$REPO/src/agent/claude/cli/session-launch.sh"
claude_named_session_running() {{ return 0; }}
launch_claude_session
printf 'SHELL_TOKEN=%s\\n' "${{CLAUDE_CODE_OAUTH_TOKEN:-}}"
"""


def launch(ccd: Path, **extra: str):
    tmux_log.unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDE_CODE_OAUTH_TOKEN", "SUTANDO_TEST_MODE", "ANTHROPIC_BASE_URL", "FAKE_TMUX_GLOBAL")}
    env.update(PATH=f"{bin_dir}:{env.get('PATH', '')}", CLAUDE_CONFIG_DIR=str(ccd), **extra)
    r = subprocess.run(["bash", "-c", LAUNCH], env=env, capture_output=True, text=True, timeout=60)
    argv = tmux_log.read_text().splitlines() if tmux_log.exists() else []
    return r, argv


def pane_command(argv: list) -> list:
    """The command tmux was asked to run: everything from the first non-option after the -e pairs."""
    i = argv.index("new-session") + 1
    while i < len(argv) and argv[i].startswith("-"):
        i += 2 if argv[i] in ("-s", "-e", "-c") else 1
    return argv[i:]


WRAPPER = str(REPO / "src" / "agent" / "claude" / "cli" / "setup-token" / "claude")
r, argv = launch(CORE, ANTHROPIC_BASE_URL="http://localhost:7846")
cmd = pane_command(argv) if argv else []
secret_now = dict(cst.read_registry(launch_dir)).get("core-x", "")
check(r.returncode == 0 and cmd[:1] == [WRAPPER] and cmd[2:4] == ["core-x", "claude"],
      "6 core folder via the proxy: claude starts through the setup-token wrapper", repr(cmd) + r.stderr)
check(bool(secret_now) and all(secret_now not in a for a in argv), "6 the secret is on no argv (only its file's path)")
check(not any(a == "-e" and b.startswith("CLAUDE_CODE_OAUTH_TOKEN") for a, b in zip(argv, argv[1:]))
      and "set-environment" not in argv,
      "6 tmux's session and global environments never get it (no -e, no set-environment)", repr(argv))
run_env = dict(os.environ, PATH=f"{bin_dir}:{os.environ.get('PATH', '')}")
run_env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
if len(cmd) > 3:
    subprocess.run(cmd[:3] + ["claude"], env=run_env, timeout=30)
    check(record.read_text() == secret_now, "6 the pane's claude gets exactly the registered secret")
    check(not Path(cmd[1]).exists(), "6 the one-time file is deleted once read")
    gen_now = dict((s, g) for s, _, g in cst.registry_entries(launch_dir)).get("core-x", "")
    pid_line = (launch_dir / cst.record_name("core-x", gen_now)).read_text().split()
    check(len(pid_line) > 2 and pid_line[0].isdigit() and pid_line[1] == gen_now,
          "6 the launch records its pid, its registry line's generation and its start time", repr(pid_line))
record.unlink(missing_ok=True)
r2 = subprocess.run([WRAPPER, str(tmp / "no-such-file"), "core-x", "claude"], env=run_env, capture_output=True, text=True, timeout=30)
check(r2.returncode == 78 and not record.exists() and "not starting Claude" in r2.stderr,
      "6 a failed handoff read fails closed: claude is not started, nothing exported", r2.stderr)
empty = tmp / "empty-secret"
empty.write_text("")
r2 = subprocess.run([WRAPPER, str(empty), "core-x", "claude"], env=run_env, capture_output=True, text=True, timeout=30)
check(r2.returncode == 78 and not record.exists(), "6 an empty secret file fails closed too")
nogen = tmp / "secret-without-generation"
nogen.write_text(secret_now)
r2 = subprocess.run([WRAPPER, str(nogen), "core-x", "claude"], env=run_env, capture_output=True, text=True, timeout=30)
check(r2.returncode == 78 and not record.exists(), "6 a one-time file without its generation fails closed")
first = secret_now
r, argv = launch(CORE, ANTHROPIC_BASE_URL="http://localhost:7846")
check(dict(cst.read_registry(launch_dir)).get("core-x") not in ("", first), "6 a relaunch issues a new secret and retires the old")
check(not list(launch_dir.glob("pid-core-x.*")), "6 a relaunch sweeps the old launch's record; none until the new one starts")
# The superseded launch's pane starts late: it publishes under its own generation, never over the current one.
older = Path(pane_command(argv)[1])
older_line = older.read_text()
r, argv = launch(CORE, ANTHROPIC_BASE_URL="http://localhost:7846")
cur_secret, cur_gen = dict((s, (v, g)) for s, v, g in cst.registry_entries(launch_dir))["core-x"]
subprocess.run(pane_command(argv)[:3] + ["claude"], env=run_env, timeout=30)
cur_record = (launch_dir / cst.record_name("core-x", cur_gen)).read_text()
late = tmp / "late-launch-file"
late.write_text(older_line)
subprocess.run([WRAPPER, str(late), "core-x", "claude"], env=run_env, timeout=30)
check((launch_dir / cst.record_name("core-x", cur_gen)).read_text() == cur_record
      and cst.registry_entries(launch_dir)[-1][1:] == (cur_secret, cur_gen),
      "6 an older launch publishing late leaves the current launch's record and line untouched")
cst.issue_client(launch_dir, "other-session")
check(not (launch_dir / cst.record_name("core-x", older_line.split()[1])).exists()
      and (launch_dir / cst.record_name("core-x", cur_gen)).exists(),
      "6 the next issue sweeps the late record of no current line, and keeps the current one")
r, argv = launch(WORKER, ANTHROPIC_BASE_URL="http://localhost:7846")
check(r.returncode == 0 and argv and pane_command(argv)[:1] == ["claude"], "6 a worker on its own folder: no secret", repr(argv))
r, argv = launch(CORE, ANTHROPIC_BASE_URL="https://gateway.example.test")
check(argv and pane_command(argv)[:1] == ["claude"], "6 an untrusted route: no secret")
r, argv = launch(CORE)
check(argv and pane_command(argv)[:1] == ["claude"], "6 no proxy route: no secret")
r, argv = launch(WORKER, ANTHROPIC_BASE_URL="http://localhost:7846", CLAUDE_CODE_OAUTH_TOKEN=fake_secret)
check("SHELL_TOKEN=\n" in r.stdout and all(fake_secret not in a for a in argv),
      "6 a secret inherited from the core is dropped, not passed on", r.stdout)
r, argv = launch(WORKER, FAKE_TMUX_GLOBAL=f"CLAUDE_CODE_OAUTH_TOKEN={fake_secret}")
check("set-environment" in argv and "-u" in argv, "6 a tmux server holding a secret globally has it removed", repr(argv))
r, argv = launch(CORE, ANTHROPIC_BASE_URL="http://localhost:7846", SUTANDO_TEST_MODE="1")
check(argv and pane_command(argv)[:1] == ["claude"], "6 a test harness (SUTANDO_TEST_MODE=1) keeps its launch unchanged")

# 6b. A runtime switch (Claude to Codex) still finds the wrapped Claude pane to replace it.
spaced = tmp / "App Support" / "src" / "agent" / "claude" / "cli" / "setup-token"
spaced.mkdir(parents=True)
(spaced / "claude").write_text("#!/bin/sh\n")
rows = (f'@0 0 "{spaced / "claude"}" "{tmp / "App Support"}/launch-1" sutando-core claude --name sutando-core\n'
        f'@1 0 {WRAPPER.replace(" ", "")} /f core-x claude\n@2 0 "python3 gateway.py"')
probe_tmux = tmp / "bin-rows"
probe_tmux.mkdir()
(probe_tmux / "tmux").write_text('#!/bin/sh\nprintf "%s\\n" "$TMUX_ROWS"\n')
(probe_tmux / "tmux").chmod(0o755)
found = subprocess.run(["bash", "-c", f'. {json.dumps(str(REPO / "src" / "agent" / "core-window.sh"))}; '
                        'sutando_core_window_ids /sock sess all codex claude | tr "\\n" " "'],
                       env=dict(os.environ, PATH=f"{probe_tmux}:{os.environ['PATH']}", TMUX_ROWS=rows),
                       capture_output=True, text=True, timeout=30).stdout
check(found.split() == ["@0", "@1"], "6b the wrapped pane (spaced or not) is a Claude core window", repr(found))

# 7. startup.sh's env-token persist never writes a client secret.
src = (REPO / "src" / "startup.sh").read_text()
drop_at = src.find("claude_drop_setup_token_client")
persist_at = src.find("# Env-token persist")
check(0 < drop_at < persist_at, "7 startup.sh drops the secret before the persist block")
check("claude_drop_setup_token_client" in (REPO / "src" / "restart.sh").read_text(), "7 restart.sh drops it too")
lines = src.splitlines()
start = next(i for i, ln in enumerate(lines) if 'if [ ! -f "$_ccd/.credentials.json" ] && [ "${SUTANDO_NO_PERSIST_TOKEN' in ln)
indent = lines[start][:len(lines[start]) - len(lines[start].lstrip())]
end = next(i for i in range(start + 1, len(lines)) if lines[i] == indent + "fi")
block = "\n".join(lines[start:end + 1])


def persist(token: str, drop: bool) -> bool:
    ccd = Path(tempfile.mkdtemp(dir=tmp))
    script = (f'. {json.dumps(str(REPO / "src" / "claude_setup_token.sh"))}\n'
              + ("claude_drop_setup_token_client\n" if drop else "")
              + f'_ccd={json.dumps(str(ccd))}; PY=python3\n' + block + "\n")
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_AUTH_TOKEN", "SUTANDO_NO_PERSIST_TOKEN")}
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    return (ccd / ".credentials.json").exists()


check(persist(fake_secret, drop=False), "7 control: the block as extracted does write when given a value")
check(not persist(fake_secret, drop=True), "7 after startup's drop, a client secret is never written to disk")
check(persist("explicit-fake-token", drop=True), "7 an explicit token still persists as before")

# 8. The cold-start gate: a setup token counts only where the launcher will use it.
import auth_preflight  # noqa: E402

gate = auth_preflight.check_auth_state
v = gate(str(CORE), keychain_check=lambda _cd: False, env={}, setup_token_check=lambda d: True, direct_check=lambda: False)
check(v["verdict"] == "ok", "8 setup token, proxy route: boot gate passes", repr(v))
v = gate(str(CORE), keychain_check=lambda _cd: False, env={}, setup_token_check=lambda d: True, direct_check=lambda: True)
check(v["verdict"] == "login_required" and "only the credential proxy can use it" in " ".join(v["reasons"]),
      "8 setup token only, direct mode: refused with a clear reason", repr(v))
v = gate(str(CORE), keychain_check=lambda _cd: False, env={"ANTHROPIC_BASE_URL": "https://gateway.example.test"},
         setup_token_check=lambda d: True, direct_check=lambda: False)
check(v["verdict"] == "login_required", "8 setup token only, another base URL: refused")
v = gate(str(CORE), keychain_check=lambda _cd: False, env={}, setup_token_check=lambda d: False, direct_check=lambda: False)
check(v["verdict"] == "login_required", "8 no setup token: login required, as before")
v = gate(str(WORKER), keychain_check=lambda _cd: False, env={}, setup_token_check=lambda d: True, direct_check=lambda: False)
check(v["verdict"] == "login_required", "8 no account in the folder: login required (a token binds to an account)")

# 9. The account card names the setup token and reads the account without a client secret.
sys.path.insert(0, str(REPO / "skills" / "account-switch" / "scripts"))
import account_card  # noqa: E402

cur = {"runtime": "claude", "signed_in": True, "shown": "a•••@example.test"}
check("setup token" in account_card.in_use_words(dict(cur, credential="setup_token")), "9 the card says the account runs on its setup token")
check("setup token" not in account_card.in_use_words(cur), "9 an account without one is named as before")
seen_env = {}


def fake_run(argv, **kw):
    seen_env.update(kw.get("env") or {})
    return subprocess.CompletedProcess(argv, 0, stdout='{"loggedIn": true, "email": "a@example.test"}', stderr="")


os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = fake_secret
try:
    account_card.claude_status(run=fake_run)
finally:
    del os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
check("CLAUDE_CODE_OAUTH_TOKEN" not in seen_env, "9 `claude auth status` runs without the client secret")
account_card.core_setup_token = lambda: True
check(account_card.current("claude", run=fake_run).get("credential") == "setup_token", "9 current() marks a setup-token account")
account_card.core_setup_token = lambda: False
check("setup_token" not in account_card.current("claude", run=fake_run), "9 current() is unchanged without one")
del account_card.core_setup_token
import importlib  # noqa: E402

account_card = importlib.reload(account_card)
orig_has, orig_core = cst.has_token, cst.claude_account.core_account
cst.has_token = lambda key, exists=None: key == KEY
cst.claude_account.core_account = lambda: KEY
check(account_card.core_setup_token() is True, "9 core_setup_token asks for the core account's key")
cst.claude_account.core_account = lambda: (_ for _ in ()).throw(RuntimeError("unreadable"))
check(account_card.core_setup_token() is False, "9 an unreadable account reads as no token")
cst.has_token, cst.claude_account.core_account = orig_has, orig_core

# 10. The CLI verbs in-process (the launcher test drives them through a subprocess).

import contextlib  # noqa: E402
import io  # noqa: E402

cli_index = tmp / "cli-index.json"
cli_dir = tmp / "cli-clients"
saved = (cst.claude_account.core_config_dir, cst.index_path, cst.client_dir, cst.enroll, cst.remove, cst.has_token)
cst.claude_account.core_config_dir = lambda: str(CORE)
cst.index_path = lambda w=None: cli_index
cst.client_dir = lambda w=None: cli_dir
os.environ["ANTHROPIC_BASE_URL"] = "http://localhost:7846"
real_platform = sys.platform
try:
    sys.platform = "darwin"
    cli_index.write_text(json.dumps(INDEX))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = cst.main(["client", "--session", "core-x"])
    check(rc == 0 and Path(out.getvalue().strip()).parent == cli_dir, "10 `client` prints the one-time file", out.getvalue())
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cst.main(["client"])
    check(out.getvalue() == "", "10 `client` without a session issues nothing")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cst.main(["client", "--session", "w", "--config-dir", str(WORKER)])
    check(out.getvalue() == "", "10 `client` for another folder issues nothing")
    calls = []
    cst.enroll = lambda d, i: calls.append(("enroll", d)) or 0
    cst.remove = lambda d, i: calls.append(("remove", d)) or 0
    cst.main(["enroll"])
    cst.main(["remove"])
    check(calls == [("enroll", str(CORE)), ("remove", str(CORE))], "10 enroll/remove default to the core's folder", repr(calls))
    cst.has_token = lambda key, exists=None: True
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cst.main(["status"])
    check("runs on its setup token" in out.getvalue() and "sk-" not in out.getvalue(), "10 `status` says so, without a value")
finally:
    sys.platform = real_platform
    del os.environ["ANTHROPIC_BASE_URL"]
    (cst.claude_account.core_config_dir, cst.index_path, cst.client_dir, cst.enroll, cst.remove, cst.has_token) = saved

# 11. Edge handling: corrupt index and registry, stale one-time files swept, enrol refused when nothing stored.
bad = tmp / "bad.json"
bad.write_text("not json")
check(cst.read_index(bad) == {} and cst.read_index(tmp / "missing.json") == {}, "11 an unreadable index reads as empty")
bad.write_text(json.dumps({"zz": 1, KEY: {}}))
check(cst.read_index(bad) == {KEY: {}}, "11 non-key entries are dropped")
edge = tmp / "edge-clients"
cst.issue_client(edge, "a")
(edge / cst.REGISTRY).write_text((edge / cst.REGISTRY).read_text() + "junk line here\nb not-a-secret\n")
check([s for s, _ in cst.read_registry(edge)] == ["a"], "11 malformed registry lines are dropped")
stale = edge / "launch-stale"
stale.write_text("x")
os.utime(stale, (1, 1))
cst.issue_client(edge, "b")
check(not stale.exists(), "11 one-time files older than an hour are swept")
check(cst.enroll(str(CORE), tmp / "e.json", run=lambda *a, **k: None, exists=lambda s: False) == 1,
      "11 enroll reports when nothing was stored")
check(cst.index_path(tmp) == tmp / "state" / cst.INDEX_NAME and cst.client_dir(tmp) == tmp / "state" / cst.CLIENT_DIR,
      "11 index and client dir live under the workspace's state/")
check(not cst.is_local_proxy("http://localhost:7847") and not cst.is_local_proxy("http://localhost"),
      "11 the local proxy is that port only")

# 12. vault_key_exists reads attributes only: no `-w`, so the secret never leaves the Keychain.
vi = cst.vault_intercept
real_run = vi.subprocess.run
seen_argv = []


def fake_security(rc=None, exc=None):
    def run(argv, **kw):
        seen_argv.append(argv)
        if exc:
            raise exc
        return subprocess.CompletedProcess(argv, rc, stdout=None, stderr=None)
    return run


try:
    vi.subprocess.run = fake_security(rc=0)
    present = vi.vault_key_exists("CLAUDE_CODE_OAUTH_TOKEN_x")
    vi.subprocess.run = fake_security(rc=44)
    absent = vi.vault_key_exists("CLAUDE_CODE_OAUTH_TOKEN_x")
    vi.subprocess.run = fake_security(exc=subprocess.TimeoutExpired("security", 5))
    timed_out = vi.vault_key_exists("CLAUDE_CODE_OAUTH_TOKEN_x")
finally:
    vi.subprocess.run = real_run
check(present and not absent and not timed_out, "12 present / absent / a timeout reads as absent")
check(all("-w" not in a and a[:2] == ["security", "find-generic-password"] for a in seen_argv), "12 never asks for the secret")

print()
if fails:
    print(f"claude-setup-token: {fails} FAILED")
    sys.exit(1)
print("claude-setup-token: all checks pass")
