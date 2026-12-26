"""A stand-in for macOS `security`: generic-password items as files in a folder, never a real Keychain.

In process, `run(items)` replaces `subprocess.run` over a dict. As a program, `install(bindir, store)`
writes a `security` for PATH. Both read the `security -i` line as the real one does and refuse one longer
than its 4096-byte buffer. As a program, a file in the store switches a fault on: `hang-add`, `hang-find`,
`hang-find-key` (the fingerprint key only), `fail-add`, `exit-0` (a failed add still exits 0), `hang-find-after-add`,
`hang-delete`, `fail-delete`, `slow-add` (it lands after 3 s), `lose-add` (the item is gone afterwards);
`another-writer` (an item of that name appears just before an add); with `commits` a hanging or failing add lands first. Every argv is appended to `argv.log`.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

NOT_FOUND, EXISTS = 44, 45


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
            if key in items and "-U" not in words:
                return subprocess.CompletedProcess(argv, EXISTS, b"", b"already exists")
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
        if "slow-add" in fault:
            (box / "slow-add").unlink()
            (box / "adding").write_text("")
            time.sleep(3)
        if "lose-add" in fault:
            path.unlink(missing_ok=True)
            return 0
        if "another-writer" in fault and not path.exists() and "fingerprint" not in path.name:
            path.write_text("theirs")
        if path.exists() and "-U" not in words:
            return EXISTS
        if "hang-find-after-add" in fault:
            (box / "hang-find").write_text("")
        if not fault & {"hang-add", "fail-add"} or "commits" in fault:
            part = path.with_name(f"part.{os.getpid()}")
            part.write_bytes(secret_of(words))
            os.replace(part, path)
        if "fail-add" in fault:
            sys.stderr.write("add-generic-password: returned 51\n")
            return 0 if "exit-0" in fault else 1
        if "hang-add" in fault:
            time.sleep(60)
        return 0
    finds = words[0] == "find-generic-password"
    if finds and "hang-find" in fault or ("hang-find-key" in fault and "fingerprint" in path.name):
        time.sleep(60)
    if not path.exists():
        return NOT_FOUND
    if words[0] == "delete-generic-password":
        if "hang-delete" in fault:
            time.sleep(60)
        if "fail-delete" in fault:
            return 1
        path.unlink()
    elif "-w" in words:
        sys.stdout.buffer.write(printed(path.read_bytes()))
    return 0
