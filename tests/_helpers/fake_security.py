"""A stand-in for macOS `security`: generic-password items as files in a folder, never a real Keychain.

In process, `run(items)` replaces `subprocess.run` over a dict. As a program, `install(bindir, store)`
writes a `security` for PATH. Both read the `security -i` line as the real one does and refuse one longer
than its 4096-byte buffer. As a program, a file in the store switches a fault on: `hang-add`, `hang-find`,
`hang-find-key` (the fingerprint key only), `fail-add`; with `commits` a hanging add lands first. Every argv
is appended to `argv.log`.
"""
from __future__ import annotations

import contextlib
import functools
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

NOT_FOUND = 44


def split_line(line: str) -> list:
    """One `security -i` line as its words: double or single quotes, `\\` taking the next character."""
    words, word, quote, i = [], None, "", 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            word, i = (word or "") + line[i + 1], i + 1
        elif quote:
            word, quote = (word, "") if c == quote else (word + c, quote)
        elif c in "\"'":
            word, quote = word or "", c
        elif c.isspace():
            words, word = (words + [word], None) if word is not None else (words, None)
        else:
            word = (word or "") + c
        i += 1
    return words + ([word] if word is not None else [])


def command(argv: list, stdin) -> list:
    """The command `security` runs, without the program name: argv's own, or the one line `-i` reads."""
    if list(argv[1:]) != ["-i"]:
        return list(argv[1:])
    data = stdin.encode("utf-8") if isinstance(stdin, str) else (stdin or b"")
    assert data.endswith(b"\n") and data.count(b"\n") == 1 and len(data) < 4096, "not one whole line"
    return split_line(data.decode("utf-8"))


def opt(words: list, flag: str):
    return words[words.index(flag) + 1] if flag in words and words.index(flag) + 1 < len(words) else None


def secret_of(words: list) -> bytes:
    hexed = opt(words, "-X")
    return bytes.fromhex(hexed) if hexed is not None else (opt(words, "-w") or "").encode("utf-8")


def printed(secret: bytes) -> bytes:
    """What `find-generic-password -w` prints: the secret, as hex when it is not all printable ASCII."""
    return (secret if all(0x20 <= c <= 0x7E for c in secret) else secret.hex().encode()) + b"\n"


def run(items: dict, calls=None):
    """A `subprocess.run` over `items` ({service: value as text}); each command is appended to `calls`."""
    def _run(argv, input=None, **kw):
        words = command(argv, input)
        if calls is not None:
            calls.append(words)
        key = opt(words, "-s")
        if words[0] == "add-generic-password":
            items[key] = secret_of(words).decode("utf-8")
        elif key not in items:
            return subprocess.CompletedProcess(argv, NOT_FOUND, b"", b"not found")
        elif words[0] == "delete-generic-password":
            del items[key]
        elif "-w" in words:
            return subprocess.CompletedProcess(argv, 0, printed(items[key].encode("utf-8")), b"")
        return subprocess.CompletedProcess(argv, 0, b"", b"")
    return _run


def install(bindir, store) -> None:
    Path(bindir).mkdir(parents=True, exist_ok=True)
    Path(store).mkdir(parents=True, exist_ok=True)
    program = Path(bindir) / "security"
    program.write_text(f"#!{sys.executable} -IS\nimport sys\nsys.path.insert(0, {str(Path(__file__).parent)!r})\n"
                       f"import fake_security\nsys.exit(fake_security.main(sys.argv, {str(store)!r}))\n")
    program.chmod(0o755)


def asked(store) -> list:
    """What the installed stand-in was asked, one argv each: a test whose assertion rests on its answer checks that too."""
    log = Path(store) / "argv.log"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


@contextlib.contextmanager
def keychain(**items: str):
    """A Keychain of the test's own, first on PATH, that holds `items` ({name: value}). For a test whose assertion rests on
    a key being there, missing or refused: it yields a function that says which names were asked for, so that an answer
    nobody asked for doesn't pass for the one meant."""
    with tempfile.TemporaryDirectory(prefix="keychain-") as d:
        store = Path(d) / "store"
        install(Path(d) / "bin", store)
        for name, value in items.items():
            item(store, "sutando", name).write_text(value, encoding="utf-8")
        before = os.environ.get("PATH", os.defpath)
        os.environ["PATH"] = f"{d}/bin{os.pathsep}{before}"
        try:
            yield lambda: [opt(argv, "-s") for argv in asked(store) if argv[0].startswith("find-")]
        finally:
            os.environ["PATH"] = before


def rests_on_a_missing_key(name: str):
    """For a whole test method: it runs with an empty `keychain()` of its own, and must have led to a look for `name`."""
    def wrap(test):
        @functools.wraps(test)
        def run_it(self, *args):
            with keychain() as names:
                test(self, *args)
                self.assertIn(name, names(), "nobody asked the Keychain for it")
        return run_it
    return wrap


def item(store, account: str, service: str) -> Path:
    return Path(store) / f"item.{account}.{service}"


def main(argv: list, store: str) -> int:
    box = Path(store)
    fault = {p.name for p in box.iterdir()}
    with open(box / "argv.log", "a", encoding="utf-8") as log:
        log.write(json.dumps(argv[1:]) + "\n")
    words = command(argv, sys.stdin.buffer.read() if argv[1:] == ["-i"] else None)
    path = item(store, opt(words, "-a"), opt(words, "-s"))
    if words[0] == "add-generic-password":
        if "fail-add" in fault:
            sys.stderr.write("add-generic-password: returned 51\n")
            return 1
        if "hang-add" not in fault or "commits" in fault:
            part = path.with_name(f"part.{os.getpid()}")
            part.write_bytes(secret_of(words))
            os.replace(part, path)
        if "hang-add" in fault:
            time.sleep(60)
        return 0
    if "hang-find" in fault or ("hang-find-key" in fault and "fingerprint" in path.name):
        time.sleep(60)
    if not path.exists():
        return NOT_FOUND
    if words[0] == "delete-generic-password":
        path.unlink()
    elif "-w" in words:
        sys.stdout.buffer.write(printed(path.read_bytes()))
    return 0
