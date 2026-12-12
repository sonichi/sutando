#!/usr/bin/env python3
"""skills/ag2-space-mcp/scripts/register.py: a thin wrapper over ag2-sparrow-mcp.

Discovery, the redirect refusal, the relay and mint_url rules and the token helper are
ag2_sparrow.mcp_auth's and are tested in packages/ag2-sparrow/tests/test_mcp_headers.py.
Here: the core's credential is what the entry points at, CLAUDE_CONFIG_DIR is never invented,
the secret never leaves the env file, and the real mcp_auth refuses a plaintext relay.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "skills" / "ag2-space-mcp" / "scripts"))

import register  # noqa: E402

FAILS = []
SECRET = "s3cr3t-bearer-value"
MCP_URL = "https://mcp.example/mcp"


def check(name, fn):
    try:
        fn()
        print(f"  ok  {name}")
    except Exception as e:  # noqa: BLE001
        FAILS.append(f"{name}: {type(e).__name__}: {e}")
        print(f"  FAIL {name}: {e}")


def env_file(text, mode=0o600):
    p = Path(tempfile.mkdtemp()) / "relay-client.env"
    p.write_text(text)
    os.chmod(p, mode)
    return p


class FakeMcpAuth:
    """mcp_auth's surface register.py uses, recording what it was asked."""
    SERVER_NAME = "ag2-space"

    class McpAuthError(Exception):
        pass

    def __init__(self, fail=None):
        self.fail, self.seen, self.keys, self.token_keys = fail, [], [], []

    def resolve_gateway(self):
        return ("https://relay.example", SECRET, os.environ.get("AG2_DEVICE_ENV", ""))

    def gateway_from_env_key(self, env_file, key):
        self.keys.append(key)
        return ("https://dev-relay.example", SECRET, env_file)

    def setup_entry(self, gateway, source_root="", token_key=""):
        self.seen.append((gateway, source_root))
        self.token_keys.append(token_key)
        if self.fail:
            raise self.McpAuthError(self.fail)
        tail = f" --token-key {token_key}" if token_key else ""
        return {"type": "http", "url": MCP_URL,
                "headersHelper": f"AG2_DEVICE_ENV={gateway[2]} python -I -c '...{source_root}...'{tail}"}


def run_main(argv, fake=None, **patches):
    fake = fake or FakeMcpAuth()
    saved = {k: getattr(register, k) for k in patches}
    out, err = io.StringIO(), io.StringIO()
    try:
        for k, v in patches.items():
            setattr(register, k, v)

        def load(path):
            os.environ["AG2_DEVICE_ENV"] = str(path)
            return fake
        # patch.dict puts back what load() changes, so no run leaks into the next.
        with mock.patch.dict(os.environ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = register.main(argv, load=load)
    finally:
        for k, v in saved.items():
            setattr(register, k, v)
    return rc, out.getvalue(), err.getvalue(), fake


def which(found):
    return lambda name: f"/usr/bin/{name}" if name in found else None


class FakeClaude:
    """Stands in for subprocess.run: `claude mcp get` finds `existing` (name -> stdout); nothing really runs."""

    def __init__(self, existing=None, rc=0, remove_rc=0):
        self.existing, self.rc, self.remove_rc, self.calls = existing or {}, rc, remove_rc, []

    def __call__(self, cmd, env=None, cwd=None, **kw):
        self.calls.append({"cmd": cmd, "env": env, "cwd": cwd})
        if cmd[:3] == ["claude", "mcp", "get"]:
            hit = self.existing.get(cmd[3])
            return types.SimpleNamespace(returncode=0 if hit is not None else 1, stdout=hit or "")
        if cmd[:3] == ["claude", "mcp", "remove"]:
            return types.SimpleNamespace(returncode=self.remove_rc)
        return types.SimpleNamespace(returncode=self.rc)

    def adds(self):
        return [c for c in self.calls if c["cmd"][:3] == ["claude", "mcp", "add-json"]]

    def commands(self):
        return [c["cmd"][:3] for c in self.calls]


def cred(extra=""):
    return env_file(f"REMOTE_TASK_TOKEN='https://relay.example|{SECRET}'\n{extra}")


def the_entry_points_the_helper_at_the_cores_credential():
    p = env_file(f"REMOTE_TASK_TOKEN='https://relay.example|{SECRET}'\n")
    rc, out, err, fake = run_main(["--env-file", str(p)])
    assert rc == 0, (rc, err)
    gateway, root = fake.seen[0]
    assert gateway[2] == str(p), gateway
    assert root == str(register.SPARROW), root
    assert '"type": "http"' in out and MCP_URL in out and "not registered yet" in out, out
    assert SECRET not in out and SECRET not in err, "the secret was printed"


def apply_runs_claude_without_inventing_claude_config_dir():
    p = env_file(f"REMOTE_TASK_TOKEN='https://relay.example|{SECRET}'\n")
    seen = []
    os.environ.pop("CLAUDE_CONFIG_DIR", None)
    claude = FakeClaude()
    rc, out, err, _ = run_main(["--env-file", str(p), "--apply"], which=which({"claude"}), run=claude)
    assert rc == 0, (rc, err)
    cmd, env = claude.adds()[0]["cmd"], claude.adds()[0]["env"]
    assert cmd[:6] == ["claude", "mcp", "add-json", "--scope", "user", "ag2-space"], cmd
    assert "CLAUDE_CONFIG_DIR" not in env, env.get("CLAUDE_CONFIG_DIR")
    assert SECRET not in " ".join(cmd), "the secret is on the claude command line"
    assert "AG2_DEVICE_ENV" not in env, "claude got the narrowed resolution env instead of the caller's"


def apply_keeps_a_claude_config_dir_the_caller_set():
    p = env_file(f"REMOTE_TASK_TOKEN='https://relay.example|{SECRET}'\n")
    claude = FakeClaude()
    os.environ["CLAUDE_CONFIG_DIR"] = "/tmp/the-callers-config"
    try:
        run_main(["--env-file", str(p), "--apply"], which=which({"claude"}), run=claude)
    finally:
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
    for call in claude.calls:
        assert call["env"].get("CLAUDE_CONFIG_DIR") == "/tmp/the-callers-config", call


def a_failed_add_says_to_remove_an_existing_entry():
    p = env_file(f"REMOTE_TASK_TOKEN='https://relay.example|{SECRET}'\n")
    rc, _, err, _ = run_main(["--env-file", str(p), "--apply"], which=which({"claude"}), run=FakeClaude(rc=1))
    assert rc == 1 and "claude mcp remove --scope user ag2-space" in err, (rc, err)


def apply_without_claude_fails():
    p = env_file(f"REMOTE_TASK_TOKEN='https://relay.example|{SECRET}'\n")
    rc, _, err, _ = run_main(["--env-file", str(p), "--apply"], which=which(set()))
    assert rc == 1 and "claude is not on PATH" in err, (rc, err)


def without_a_credential_it_fails():
    rc, _, err, _ = run_main([], resolve_channel_env=lambda *a: None)
    assert rc == 1 and "no agent credential" in err, (rc, err)


def an_mcp_auth_refusal_is_a_register_line():
    p = env_file(f"REMOTE_TASK_TOKEN='https://relay.example|{SECRET}'\n")
    rc, _, err, _ = run_main(["--env-file", str(p)], fake=FakeMcpAuth(fail="mint_url is not on the relay's origin"))
    assert rc == 1 and err.startswith("register: mint_url is not on the relay's origin"), (rc, err)


def a_loose_env_file_gets_a_chmod_warning():
    p = env_file(f"REMOTE_TASK_TOKEN='https://relay.example|{SECRET}'\n", mode=0o644)
    _, _, err, _ = run_main(["--env-file", str(p)])
    assert "chmod 600" in err, err


def no_options_produce_the_same_add_json_command_as_before():
    p = cred()
    claude = FakeClaude()
    rc, out, err, fake = run_main(["--env-file", str(p), "--apply"], which=which({"claude"}), run=claude)
    assert rc == 0, (rc, err)
    entry = FakeMcpAuth().setup_entry(("https://relay.example", SECRET, str(p)), str(register.SPARROW))
    assert claude.adds()[0]["cmd"] == ["claude", "mcp", "add-json", "--scope", "user", "ag2-space",
                                       json.dumps(entry)], claude.adds()[0]["cmd"]
    assert fake.keys == [] and fake.token_keys[0] == "", "the default path left the bridge's resolution"
    assert "--token-key" not in entry["headersHelper"]
    _, dry, _, _ = run_main(["--env-file", str(p)])
    assert "  claude mcp add-json --scope user ag2-space '<entry>'" in dry, dry


def name_token_key_and_local_scope_reach_the_command_and_the_helper():
    p = cred(f"DEV_SSPACE_TOKEN='https://dev-relay.example|{SECRET}'\n")
    folder = os.path.realpath(tempfile.mkdtemp())
    claude = FakeClaude()
    rc, out, err, fake = run_main(["--env-file", str(p), "--apply", "--name", "ag2-space-dev", "--token-key",
                                   "DEV_SSPACE_TOKEN", "--scope", "local", "--cwd", folder],
                                  which=which({"claude"}), run=claude)
    assert rc == 0, (rc, err)
    add = claude.adds()[0]
    assert add["cmd"][:6] == ["claude", "mcp", "add-json", "--scope", "local", "ag2-space-dev"], add["cmd"]
    assert all(c["cwd"] == folder for c in claude.calls), claude.calls
    assert fake.keys == ["DEV_SSPACE_TOKEN"] and fake.token_keys == ["DEV_SSPACE_TOKEN"]
    assert "--token-key DEV_SSPACE_TOKEN" in json.loads(add["cmd"][6])["headersHelper"]
    assert f"belongs to {folder}" in out, out
    for call in claude.calls:
        assert SECRET not in " ".join(call["cmd"]), call["cmd"]
    assert SECRET not in out + err


def project_scope_is_passed_through():
    claude = FakeClaude()
    rc, _, err, _ = run_main(["--env-file", str(cred()), "--apply", "--scope", "project"],
                             which=which({"claude"}), run=claude)
    assert rc == 0 and claude.adds()[0]["cmd"][3:5] == ["--scope", "project"], (rc, err, claude.calls)


def an_existing_name_is_refused_without_replace():
    claude = FakeClaude(existing={"ag2-space": "ag2-space:\n  Scope: User config\n"})
    rc, _, err, _ = run_main(["--env-file", str(cred()), "--apply"], which=which({"claude"}), run=claude)
    assert rc == 1 and "already registered (Scope: User config)" in err and "--replace" in err, (rc, err)
    assert claude.commands() == [["claude", "mcp", "get"]], claude.calls


def replace_removes_the_existing_entry_then_adds():
    claude = FakeClaude(existing={"ag2-space-dev": "Scope: Local config\n"})
    rc, _, err, _ = run_main(["--env-file", str(cred()), "--apply", "--name", "ag2-space-dev", "--scope", "local",
                              "--replace"], which=which({"claude"}), run=claude)
    assert rc == 0, (rc, err)
    assert claude.commands() == [["claude", "mcp", "get"], ["claude", "mcp", "remove"],
                                 ["claude", "mcp", "add-json"]], claude.calls
    assert claude.calls[1]["cmd"] == ["claude", "mcp", "remove", "--scope", "local", "ag2-space-dev"]


def another_name_is_not_refused_by_the_live_entry():
    claude = FakeClaude(existing={"ag2-space": "Scope: User config\n"})
    rc, _, err, _ = run_main(["--env-file", str(cred()), "--apply", "--name", "ag2-space-dev"],
                             which=which({"claude"}), run=claude)
    assert rc == 0 and len(claude.adds()) == 1, (rc, err)


def dry_run_never_runs_claude():
    claude = FakeClaude()
    rc, _, _, _ = run_main(["--env-file", str(cred()), "--name", "x-dev", "--scope", "local"], run=claude)
    assert rc == 0 and claude.calls == [], claude.calls


def bad_options_are_refused():
    folder = tempfile.mkdtemp()
    for argv, says in ((["--name", "ag2 space"], "--name"), (["--name", "a/b"], "--name"),
                       (["--token-key", "1BAD"], "--token-key"), (["--token-key", "A;rm"], "--token-key"),
                       (["--scope", "global"], "--scope"), (["--cwd", folder], "--cwd applies"),
                       (["--scope", "local", "--cwd", folder + "/missing"], "no such folder")):
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                register.main(["--env-file", str(cred())] + argv, load=lambda p: FakeMcpAuth())
            raise AssertionError(f"{argv} was accepted")
        except SystemExit as e:
            assert e.code == 2 and says in err.getvalue(), (argv, err.getvalue())


def the_real_mcp_auth_reads_only_the_chosen_key():
    p = cred()
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = register.main(["--env-file", str(p), "--token-key", "DEV_SSPACE_TOKEN"])
    assert rc == 1 and "has no DEV_SSPACE_TOKEN=" in err.getvalue(), (rc, err.getvalue())
    p = cred(f"DEV_SSPACE_TOKEN='http://dev-relay.example|{SECRET}'\n")
    with mock.patch.dict(os.environ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = register.main(["--env-file", str(p), "--token-key", "DEV_SSPACE_TOKEN"])
    assert rc == 1 and "the relay URL" in err.getvalue(), (rc, err.getvalue())
    assert SECRET not in out.getvalue() + err.getvalue()


def the_real_mcp_auth_refuses_a_plaintext_relay_with_nothing_sent():
    # End to end through the real ag2_sparrow.mcp_auth: http to a non-loopback host is refused
    # before any request, so the bearer never leaves this machine.
    p = env_file(f"REMOTE_TASK_TOKEN='http://relay.example|{SECRET}'\n")
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = register.main(["--env-file", str(p)])
    assert rc == 1 and "register:" in err.getvalue() and "the relay URL" in err.getvalue(), (rc, err.getvalue())
    assert SECRET not in out.getvalue() + err.getvalue()


for name, fn in list(globals().items()):
    helpers = ("check", "env_file", "run_main", "which", "cred")
    if callable(fn) and fn.__module__ == "__main__" and name not in helpers and not isinstance(fn, type):
        check(name, fn)

if FAILS:
    print("ag2-space-mcp register: FAIL")
    for f in FAILS:
        print("  " + f)
    sys.exit(1)
print("ag2-space-mcp register: ok")
