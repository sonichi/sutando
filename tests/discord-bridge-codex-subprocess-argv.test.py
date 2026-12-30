#!/usr/bin/env python3
"""The moderation judge starts codex through the confined runner, with no stdin to wait on.

Run: python3 tests/discord-bridge-codex-subprocess-argv.test.py  (exit 0/1)
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import asyncio
import contextlib
import importlib.util
import io
import os
import sys
import types
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
os.environ.setdefault("DISCORD_BOT_TOKEN", "faketoken")
os.environ["CLAUDE_CONFIG_DIR"] = "/tmp/dc-codex-argv-ccd"

try:
    import discord  # noqa: F401
except ImportError:
    for _c in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
        if os.path.exists(_c) and os.path.realpath(_c) != os.path.realpath(sys.executable):
            import subprocess
            if subprocess.run([_c, "-c", "import discord"], capture_output=True).returncode == 0:
                os.execv(_c, [_c, os.path.abspath(__file__), *sys.argv[1:]])
    print("SKIP — discord.py not importable")
    sys.exit(0)

spec = importlib.util.spec_from_file_location("dbridge_argv", REPO / "src" / "discord-bridge.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

failures: list[str] = []
captured: dict = {}


def check(name, cond, detail=""):
    print(("  ok  " if cond else "  FAIL ") + name + ((" — " + detail) if detail and not cond else ""))
    if not cond:
        failures.append(name)


class _FakeProc:
    returncode = 0

    async def communicate(self):
        return (b"", b"")


class _Refused(_FakeProc):
    returncode = 3

    async def communicate(self):
        return (b"", b"WARNING: x\nnon-owner codex refused: update it\n")


class _Hangs:
    returncode = None

    def __init__(self):
        self.ended = []

    async def communicate(self):
        await asyncio.sleep(30)

    async def wait(self):
        return 143

    def terminate(self):
        self.ended.append("terminate")

    def kill(self):
        self.ended.append("kill")


async def _fake_exec(*argv, **kwargs):
    captured["argv"] = list(argv)
    captured["kwargs"] = kwargs
    return _FakeProc()


async def _run():
    mod.asyncio.create_subprocess_exec = _fake_exec  # patch the spawn
    # model=None path
    await mod._run_codex_subprocess("hello prompt", None, 5)
    argv1 = captured["argv"]
    check("argv starts with the confined runner",
          tuple(argv1[:len(mod.CONFINED_CODEX_ARGV)]) == mod.CONFINED_CODEX_ARGV, str(argv1))
    check("stdin is closed", captured["kwargs"].get("stdin") == asyncio.subprocess.DEVNULL)
    check("no -m when model is None", "-m" not in argv1)
    # model set path
    await mod._run_codex_subprocess("hello", "gpt-x", 5)
    argv2 = captured["argv"]
    check("argv appends -m <model> when model given", "-m" in argv2 and "gpt-x" in argv2, str(argv2))
    # A run that gives nothing says why in the log: a refusal, and a timeout that ends the runner.
    for proc, said in ((_Refused(), "exit 3: non-owner codex refused: update it"), (_Hangs(), "no answer in 0.05s")):
        async def spawn(*argv, _proc=proc, **kwargs):
            return _proc
        mod.asyncio.create_subprocess_exec = spawn
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            answer = await mod._run_codex_subprocess("hello", None, 0.05)
        check(f"no answer, and the log says {said!r}", answer == "" and said in out.getvalue(), out.getvalue())
    check("a timeout ends the runner with TERM", proc.ended == ["terminate"], str(proc.ended))


asyncio.run(_run())

print()
if failures:
    print(f"FAIL — {len(failures)}: {failures}")
    sys.exit(1)
print("PASS — moderation judge subprocess")
