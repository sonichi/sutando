"""Resolve, check and create the Codex core's home once, for every launcher that uses it.

The configured home is the `core_config_dirs` entry of type `codex`. On a checkout that is
not desktop-hosted it is created as it always was, and the effective home is the one Codex
reads (`$CODEX_HOME`, else `~/.codex`). On a desktop host it must be named `CODEX_HOME`,
the only name Codex reads, and `codex_host_instructions.check` must answer `ok` or
`no-host` before it is created; anything else, including a check that fails, refuses it,
and then no later step may write there.

Shell adapters call `prepare <repo>`, which prints three lines: the env name, the configured
value, and the effective home (empty when refused). Exit 0 when the home may be used, 3
when it was refused, 1 when the configuration cannot be read.

`child <repo> <home> <name>` prints the directory `name` in a prepared home, creating it if
absent. On a desktop host a `name` that is a symlink or not a directory is refused (exit 3),
so a writer below it can never be led into another tree, the owner's included.
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_host_instructions  # noqa: E402

PERMITTED = ("ok", "no-host")


class Refused(Exception):
    """The configured home must not be created or written; the message says why."""


def configured(repo):
    """(env name, value) of the codex `core_config_dirs` entry, or ("", "")."""
    root = Path(repo)
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from src.sutando_config import find_core_config_dir
    entry = find_core_config_dir(type_="codex", repo_root=root)
    if not entry:
        return "", ""
    return str(entry.get("env_name") or ""), str(entry.get("value") or "")


def _check(value, repo, home):
    """The helper's mutation-free verdict; a failure is a verdict of its own, never a pass."""
    try:
        return codex_host_instructions.check(value, repo, home)
    except Exception as exc:  # noqa: BLE001 - any failure must refuse, not permit
        return f"error: {exc}"


def _plan(repo, home, environ):
    """(env, value, effective home, verdict) without creating anything; verdict is None off a desktop host."""
    env, value = configured(repo)
    if "\n" in env or "\n" in value:
        raise Refused("the configured Codex home holds a newline")
    if codex_host_instructions.host_instructions(repo) is None:
        current = value if env == "CODEX_HOME" and value else environ.get("CODEX_HOME", "")
        return env, value, current or os.path.join(os.fspath(home), ".codex"), None
    if env != "CODEX_HOME" or not value:
        raise Refused(f"the configured Codex home ({env or 'no env'}={value or 'unset'}) "
                      "is not a CODEX_HOME, the only name Codex reads")
    return env, value, value, _check(value, repo, home)


def _refuse(verdict, value):
    if verdict == "owner-home":
        raise Refused(f"CODEX_HOME={value} is, or leads into, the owner's own Codex home")
    if verdict == "invalid-home":
        raise Refused(f"CODEX_HOME={value} is relative, contains '..', or has a symlink or "
                      "non-directory component")
    if verdict not in PERMITTED:
        raise Refused(f"CODEX_HOME={value} could not be checked ({verdict or 'no answer'})")


def prepare(repo, home, environ=None):
    """Return (env, value, effective home); create the home only when permitted.

    Raises Refused when it must not be created or written.
    """
    environ = os.environ if environ is None else environ
    env, value, path, verdict = _plan(repo, home, environ)
    if verdict is None:
        if env and value:
            os.makedirs(value, exist_ok=True)
        return env, value, path
    if verdict in PERMITTED:
        try:
            verdict = codex_host_instructions.create_home(value, home)
        except Exception as exc:  # noqa: BLE001 - a failed create refuses, never falls back
            verdict = f"error: {exc}"
    _refuse(verdict, value)
    return env, value, value


def effective(repo, home, environ=None):
    """The home `prepare` would hand the launcher, checked the same way but never created or changed.

    Raises Refused where `prepare` would.
    """
    environ = os.environ if environ is None else environ
    _env, value, path, verdict = _plan(repo, home, environ)
    if verdict is not None:
        _refuse(verdict, value)
    # The launcher runs from the repo, so a relative home is the repo's; a desktop host refuses one.
    return os.path.normpath(os.path.join(os.fspath(repo), os.path.expanduser(path)))


def child(repo, path, name, home):
    """The directory `name` in the prepared Codex home `path`, created if absent.

    Raises Refused on a desktop host when it is a symlink or not a directory, or the home
    itself no longer passes the no-follow owner guard.
    """
    target = os.path.join(os.fspath(path), name)
    if codex_host_instructions.host_instructions(repo) is None:
        os.makedirs(target, exist_ok=True)
        return target
    try:
        verdict = codex_host_instructions.ensure_child_dir(path, name, home)
    except (OSError, ValueError) as exc:
        raise Refused(f"{target}: {exc}") from None
    if verdict != "ok":
        raise Refused(f"{target} is a symlink or not a directory; nothing is written through it")
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["prepare", "child"])
    parser.add_argument("repo", type=Path)
    parser.add_argument("home", nargs="?", help="child: the prepared Codex home")
    parser.add_argument("name", nargs="?", help="child: the directory in it")
    args = parser.parse_args(argv)
    if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
        # Windows would print CRLF in the ANSI code page; the shell adapter reads UTF-8 lines.
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    if args.command == "child":
        if not args.home or not args.name:
            parser.error("child needs <home> <name>")
        try:
            print(child(args.repo, args.home, args.name, Path.home()))
        except Refused as exc:
            print(f"codex home: {exc}", file=sys.stderr)
            return 3
        except Exception as exc:  # noqa: BLE001 - any other failure refuses too
            print(f"codex home: {exc}", file=sys.stderr)
            return 1
        return 0
    try:
        env, value, path = prepare(args.repo, Path.home())
    except Refused as exc:
        try:
            env, value = configured(args.repo)
        except Exception:  # noqa: BLE001
            env, value = "", ""
        print(f"{env}\n{value}\n")
        print(f"codex home: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001 - unreadable config or a failed mkdir
        print(f"codex home: {exc}", file=sys.stderr)
        return 1
    print(f"{env}\n{value}\n{path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
