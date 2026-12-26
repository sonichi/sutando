#!/usr/bin/env python3
"""secret-vault — manage secrets stored in macOS Keychain via Sutando's secret vault.

Subcommands:
  list                    Show all stored key names (no values)
  get KEY                 Print the value for KEY
  set KEY                 Store a value for KEY, read from stdin (not argv —
                          keeps the secret out of `ps`/shell history)
  delete KEY              Remove KEY (Keychain item + manifest entry). Idempotent:
                          deleting an absent key is success (exit 0)
  current [KEY]           The version of the request contract, and with KEY the id
                          of what is stored there now, or none
  set | remove | check KEY --save-id ID --expect ID|none
                          Save (value on stdin) or remove only while KEY still is
                          what --expect says; say how that request came out
  env KEY [KEY...] -- CMD Run CMD with vault keys injected as environment variables

Examples:
  secret-vault.py list
  secret-vault.py get OPENAI_API_KEY
  printf '%s' "$OPENAI_API_KEY" | secret-vault.py set OPENAI_API_KEY
  secret-vault.py delete OPENAI_API_KEY
  secret-vault.py env OPENAI_API_KEY STRIPE_KEY -- python3 my_script.py
"""

import os
import sys

# Allow running from any directory by adding src/ to path
_SRC = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from quiet_args import unsaid, why
import vault_saves
from vault_intercept import OVERTOOK_NOTE, delete_vault_key, get_vault_key, list_vault_keys, set_vault_key


def cmd_list() -> None:
    keys = list_vault_keys()
    if not keys:
        print("(no keys stored)")
        return
    for k in keys:
        print(k)


def cmd_get(key: str) -> None:
    try:
        print(get_vault_key(key))
    except KeyError as e:
        print(unsaid(e, key), file=sys.stderr)
        sys.exit(1)


def cmd_set(key: str) -> None:
    # Value arrives on stdin, never argv: `secret-vault.py set KEY <value` would
    # leak through `ps` and shell history the way an argv value does. A single
    # trailing newline is stripped (the `printf '%s' | ...` form adds none; an
    # `echo | ...` form adds exactly one) — inner whitespace is preserved.
    value = sys.stdin.read()
    if value.endswith("\n"):
        value = value[:-1]
    try:
        saved = set_vault_key(key, value)
    except (ValueError, RuntimeError) as e:
        print(unsaid(e, key), file=sys.stderr)
        sys.exit(1)
    print(f"stored '{key}'")
    if getattr(saved, "overtook", False) is True:
        print(f"note: {OVERTOOK_NOTE}", file=sys.stderr)


def cmd_delete(key: str) -> None:
    # Reverse of cmd_set: Keychain item AND manifest entry. Idempotent — an
    # already-gone key is not an error; only an invalid name raises, as in cmd_set.
    try:
        delete_vault_key(key)
    except (ValueError, RuntimeError) as e:
        print(unsaid(e, key), file=sys.stderr)
        sys.exit(1)
    print(f"deleted '{key}'")


def _options(args: list[str]) -> "tuple[str, str] | None":
    """(save id, expect) of `--save-id ID --expect EXPECT` in either order; None for anything else."""
    given = dict(zip(args[::2], args[1::2]))
    return (given["--save-id"], given["--expect"]) if len(args) == 4 and set(given) == {"--save-id", "--expect"} else None


def _say(answer, *before: str) -> None:
    """The contract's words on stdout and nothing else there; the reason, which names no secret, on stderr."""
    if answer.word:
        print(*before, answer.word)
    if answer.reason:
        print(f"vault: {answer.reason}", file=sys.stderr)
    sys.exit(answer.code)


def cmd_current(args: list[str]) -> None:
    if not args:
        print(vault_saves.CONTRACT)
        return
    if len(args) > 1:
        _say(vault_saves.Answer(vault_saves.MISUSE, "", "current takes one KEY"))
    _say(vault_saves.current(args[0]), vault_saves.CONTRACT)


def cmd_request(verb: str, args: list[str]) -> None:
    """`set`, `remove` or `check` of one request, by its id."""
    options = _options(args[1:])
    if options is None:
        _say(vault_saves.Answer(vault_saves.MISUSE, "", f"{verb} takes KEY --save-id ID --expect ID|none"))
    if verb != "set":
        _say(getattr(vault_saves, verb)(args[0], *options))
    try:
        value = sys.stdin.read()
    except UnicodeDecodeError:
        _say(vault_saves.Answer(vault_saves.MISUSE, "", "the value is not valid text"))
    _say(vault_saves.save(args[0], *options, value[:-1] if value.endswith("\n") else value))


def cmd_env(keys: list[str], cmd: list[str]) -> None:
    if not cmd:
        print("vault env: missing command after --", file=sys.stderr)
        sys.exit(1)
    env = os.environ.copy()
    for n, k in enumerate(keys, 1):
        try:
            env[k] = get_vault_key(k)
        except KeyError:
            print(f"vault env: key {n} of {len(keys)} not found — aborting", file=sys.stderr)
            sys.exit(1)
    # exec, don't fork-and-wait — `env`-style wrappers replace themselves.
    #
    # With subprocess.run() this process lingers as a parent for the whole life of
    # CMD, which costs three things for a long-running service:
    #   1. Two processes carry CMD's name in their argv, so any `ps`-based probe
    #      counts double. health-check's telegram-bridge probe reported "multiple
    #      processes (2 PIDs)" for a single bridge launched this way (2026-08-04).
    #   2. A signal sent to the wrapper (SIGTERM from a supervisor, launchd, or a
    #      stop script) is delivered to the WRAPPER, not to CMD, so the service it
    #      is meant to stop keeps running.
    #   3. If the wrapper dies, CMD is orphaned rather than exiting with it.
    # execvpe replaces this image with CMD, so CMD's pid, signals and exit status
    # are the wrapper's by construction — the same contract /usr/bin/env provides.
    # sys.exit(returncode) is no longer needed: after a successful exec there is
    # no code here to run, and CMD's own status is what the caller sees.
    try:
        os.execvpe(cmd[0], cmd, env)
    except OSError as e:
        # Reached only when exec itself fails (command not found, not executable).
        # subprocess.run() raised here too, so this stays a non-zero exit, not a bare traceback.
        print(f"vault env: cannot execute the command after -- ({why(e)})", file=sys.stderr)
        sys.exit(127)


def main() -> None:
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(0)

    sub = args[0]

    if sub == "list":
        cmd_list()

    elif sub == "get":
        if len(args) < 2:
            print("vault get: missing KEY", file=sys.stderr)
            sys.exit(1)
        cmd_get(args[1])

    elif sub == "set":
        if len(args) < 2:
            print("vault set: missing KEY (value is read from stdin)", file=sys.stderr)
            sys.exit(1)
        if "--save-id" in args[2:] or "--expect" in args[2:]:
            cmd_request("set", args[1:])
        if len(args) > 2:
            # A value on argv is exactly the leak this verb avoids — refuse
            # loudly rather than store something visible in ps/history.
            print("vault set: pass the value on stdin, not argv", file=sys.stderr)
            sys.exit(1)
        cmd_set(args[1])

    elif sub == "delete":
        if len(args) < 2:
            print("vault delete: missing KEY", file=sys.stderr)
            sys.exit(1)
        if len(args) > 2:
            print("vault delete: takes one KEY and nothing else; nothing was deleted", file=sys.stderr)
            sys.exit(1)
        cmd_delete(args[1])

    elif sub == "current":
        cmd_current(args[1:])

    elif sub in ("remove", "check"):
        cmd_request(sub, args[1:])

    elif sub == "env":
        rest = args[1:]
        try:
            sep = rest.index("--")
        except ValueError:
            print("vault env: missing -- separator before command", file=sys.stderr)
            sys.exit(1)
        cmd_env(rest[:sep], rest[sep + 1:])

    else:
        print("vault: unknown subcommand", file=sys.stderr)      # not the word: it may be the secret
        print("Usage: vault.py list | get KEY | set KEY | delete KEY | current [KEY] | remove KEY | check KEY | env KEY... -- CMD", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
