"""`ag2-sparrow-hatch install|uninstall|verify|sparrow|reply|no-reply|keepalive|wake-context|set-token`: set up, check and answer through the Hatch hook.

install writes the hook script to ~/hooks/scripts/ (a registered hook's script is never
rewritten: a changed one goes beside it), stages the hook definition for the agent's hooks
tool (~/hooks/definitions/ is the tool's own), writes the config the script reads, where systemd runs a user
manager the ag2-sparrow user service that restarts Sparrow, and the keepalive's
install record, then leaves Sparrow running and connected; verify checks that setup;
sparrow checks only that Sparrow is running (the hook's heartbeat runs it); reply
writes a worker's answer to its result_file and waits until Sparrow has sent it; no-reply
ends an item with nothing posted and waits until Sparrow has settled it;
keepalive runs the scheduled task, prints Sparrow's health row, and reports on its log;
wake-context prints the text a woken worker follows (served by the backend, else built in);
set-token saves the relay token piped on stdin into Sparrow's relay.env."""
from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
from importlib import resources
from pathlib import Path

from ... import (_dirs, agent_identity, bounded_file_read, delivery_destination, diagnostics,
                 gateway_credential_io, gateway_credential_sources,
                 gateway_credentials, gateway_instance, outbox, result_labels, result_ready,
                 task_attempts,
                 task_hold, workspace_lock)
from ...persisted_number import bounded_number
from ...delivery_core import WITHDRAWN
from ...proactive_routing import about_task_filename
from ...result_markers import parse_markers
from ...service_manager import _systemctl, _systemd_run, systemd_user_available  # noqa: F401
from ...watched_tasks import REFUSED as ONLY_READ
from . import owner_ask
from .task_fields import item_id, task_fields, valid_mxid

HOOK_ID = "ag2-sparrow-hatch"
# Same expression as remote_gateway_bridge.AUTH_RECHECK_INTERVAL (a test compares them); the bridge is too heavy to import.
AUTH_RECHECK_SECONDS = int(os.environ.get("REMOTE_AUTH_RECHECK_INTERVAL") or "30")
SCRIPT_NAME = f"{HOOK_ID}.sh"
# The hook script rewrites this every run: "<epoch seconds> <sha256 of the script>".
HOOK_RUN_FILE = "hatch-hook-last-run"
HOOK_VERIFY_MAX_AGE_S = 120
# Hatch lists a definition missing any of these as invalid and never runs it.
HOOK_REQUIRED_KEYS = ("id", "version", "poll_interval_secs", "prompt", "script_path",
                      "script_timeout_secs")
HEARTBEAT_INTERVAL_S = 300
# Sparrow rewrites its status file every poll round (long poll or backoff, each
# at most about a minute), so an older file means it is not running.
SPARROW_STATUS_MAX_AGE_S = 180
# sha256 of hook scripts shipped before install recorded what it wrote (0.5.0).
RELEASED_SCRIPT_SHA256 = frozenset({
    "c68a6fce020a5aaea9f5c593021daccb95aeaf15ba6962d0303e42933ee23fb7",
})
INSTANCE_RE = gateway_instance.INSTANCE_RE
# `sparrow` exit codes, read by the hook; 1 stays a crash, 2 a usage error.
SPARROW_OK, SPARROW_DOWN, SPARROW_NOT_CONNECTED = 0, 10, 11
# The one command the hook prompt and worker_note tell a worker to run.
REPLY_COMMAND = "ag2-sparrow-hatch"
# install writes the absolute path here, so the worker's own PATH never decides it.
REPLY_PLACEHOLDER = "<REPLY_COMMAND>"
# `reply` exit codes: posted, not posted, usage, sent to Sparrow but not yet confirmed.
REPLY_POSTED, REPLY_NOT_POSTED, REPLY_UNCONFIRMED = 0, 1, 3
HOLD_NOTICE = "I've asked my owner."
HOLD_UNCONFIRMED = ("I tried to ask my owner, but I can't confirm that the question arrived. "
                    "Please ask them directly too.")
HOLD_LATER = "I can't put this to my owner right now. I'll ask as soon as I can."
REPLY_WAIT_S, REPLY_WAIT_MAX_S, REPLY_MAX_BYTES = 30.0, 300.0, 64 * 1024
NO_REPLY_REASON_MAX = 200
SPARROW_COMMAND = "ag2-sparrow"
SERVICE_NAME = "ag2-sparrow.service"
# First line of every unit install writes: a unit without it is the owner's and is kept.
SERVICE_MARKER = "# Written by ag2-sparrow-hatch install; re-run install to update it."


def _shipped(name: str) -> str:
    return resources.files(__package__).joinpath(name).read_text(encoding="utf-8")


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def scripts_dir() -> Path:
    return _home() / "hooks" / "scripts"


def definitions_dir() -> Path:
    return _home() / "hooks" / "definitions"


def config_path() -> Path:
    env = os.environ.get("SPARROW_HATCH_CONFIG")
    return Path(env) if env else _home() / ".config" / hook_id() / "config"


# The install this process acts on (--instance); '' is the primary, with the unsuffixed names.
_INSTANCE = {"name": ""}


def set_instance(name: str) -> None:
    _INSTANCE["name"] = name


def instance() -> str:
    return _INSTANCE["name"]


def hook_id() -> str:
    return f"{HOOK_ID}{gateway_instance.suffix(instance())}"


def script_name() -> str:
    return f"{hook_id()}.sh"


def service_name() -> str:
    return SERVICE_NAME.replace(".service", f"{gateway_instance.suffix(instance())}.service")


def command_line(command: str, *args: str) -> str:
    """`command` run for this install: a named instance's commands carry --instance."""
    named = ["--instance", instance()] if instance() else []
    return shlex.join([command, *named, *args]) if named or args else command


# Lines of the shipped hook script a named instance's copy replaces; each occurs exactly once.
_SCRIPT_CONFIG = 'CONFIG_FILE="${SPARROW_HATCH_CONFIG:-$HOME/.config/ag2-sparrow-hatch/config}"'
_SCRIPT_REPLY = 'REPLY="${REPLY_COMMAND:-ag2-sparrow-hatch}"'
_SCRIPT_HOOK_ID = 'HOOK_ID="${HATCH_HOOK_ID:-ag2-sparrow-hatch}"'


def hook_script() -> str:
    """The hook script for this install: the shipped one for the primary, else the shipped one
    reading only the instance's config, its own lock, and replying with --instance."""
    text = _shipped(SCRIPT_NAME)
    name = instance()
    if not name:
        return text
    for old, new in ((_SCRIPT_CONFIG, f'CONFIG_FILE="$HOME/.config/{hook_id()}/config"'),
                     (_SCRIPT_REPLY, f'REPLY="${{REPLY_COMMAND:-ag2-sparrow-hatch}} --instance {name}"'),
                     (_SCRIPT_HOOK_ID, f'HOOK_ID="${{HATCH_HOOK_ID:-{hook_id()}}}"')):
        if text.count(old) != 1:
            raise RuntimeError(f"the shipped hook script no longer has {old!r} once")
        text = text.replace(old, new)
    return text


# A named install's name: a GATEWAY_INSTANCE that is also a unit-name, path and shell word.
NAMED_INSTANCE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


def instance_problem(name: str) -> str:
    """Why `name` cannot name an install; '' when it can ('' itself is the primary)."""
    if name and not NAMED_INSTANCE_RE.fullmatch(name):
        return (f"instance {name!r} must be 1 to 32 lowercase letters, digits, '_' or '-', "
                "starting with a letter or digit")
    return ""


def config_override_problem() -> str:
    """SPARROW_HATCH_CONFIG names one file; a named install refuses one that is not its own."""
    env = os.environ.get("SPARROW_HATCH_CONFIG")
    own = _home() / ".config" / hook_id() / "config"
    if not instance() or not env or Path(env).expanduser().resolve() == own.resolve():
        return ""
    return (f"SPARROW_HATCH_CONFIG={env} is not instance {instance()}'s config ({own}); unset it "
            "to act on that instance")


def resolve_instance(name: str) -> str:
    """The install `name` names. The primary may carry a GATEWAY_INSTANCE (--gateway-instance):
    while no install has that name of its own, the name is the primary's."""
    if not name or os.environ.get("SPARROW_HATCH_CONFIG"):
        return name
    own = _home() / ".config" / f"{HOOK_ID}.{name}" / "config"
    primary = _home() / ".config" / HOOK_ID / "config"
    try:
        legacy = not own.exists() and read_config(primary).get("GATEWAY_INSTANCE") == name
    except OSError:
        legacy = False
    return "" if legacy else name


def installed_marker_path() -> Path:
    """sha256 of each hook script install wrote, one per line, so an upgrade can tell its
    own earlier copy from a local edit; its mtime is when install last wrote a script."""
    return config_path().with_name("installed-script.sha256")


def staged_definition_path() -> Path:
    """Where install puts a changed hook definition for the agent's hooks tool."""
    return config_path().with_name("hook-definition.json")


def hook_run_path(state_dir: Path) -> Path:
    return state_dir / HOOK_RUN_FILE


def hook_last_run(state_dir: Path) -> "tuple[float, str] | None":
    """(when, script sha256) of the hook's last run, or None when it has not written one."""
    try:
        parts = hook_run_path(state_dir).read_text(encoding="utf-8").split()
        return float(parts[0]), (parts[1] if len(parts) > 1 else "")
    except (OSError, ValueError, IndexError):
        return None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ours() -> frozenset:
    try:
        recorded = installed_marker_path().read_text(encoding="utf-8").split()
    except OSError:
        recorded = []
    return RELEASED_SCRIPT_SHA256 | set(recorded)


def _record_script(sha: str) -> None:
    try:
        recorded = installed_marker_path().read_text(encoding="utf-8").split()
    except OSError:
        recorded = []
    _write(installed_marker_path(), "".join(f"{s}\n" for s in
                                            [r for r in recorded if r != sha] + [sha]), 0o644)


# One install's masking registry, seeded on its first diff so each credential source is read once.
_INSTALL_MASK: dict = {}


def _masking_registry() -> "gateway_credentials.SecretRegistry":
    """A registry holding every credential candidate the environment Sparrow gets leads to: this
    one with AG2_DEVICE_ENV as the unit and a detached Sparrow receive it (masking only)."""
    registry = _INSTALL_MASK.get("registry")
    if registry is None:
        registry = gateway_credentials.SecretRegistry()
        gateway_credential_io.register_candidates(
            dict(os.environ, AG2_DEVICE_ENV=str(device_env_path())), registry)
        if _INSTALL_MASK.get("open"):
            _INSTALL_MASK["registry"] = registry
    return registry


def _diff(old: str, new: str, path: Path) -> str:
    """The diff of an installed file against ours, as gateway_credentials.mask_env_assignments
    shows it: no environment line's content, no credential shape, and no value registered from
    either text or from any credential candidate (masking only; the bridge decides)."""
    registry = _masking_registry()
    gateway_credentials.register_assignments(registry, old, new)
    old, new = (gateway_credentials.mask_env_assignments(t, registry) for t in (old, new))
    lines = gateway_credentials.physical_lines
    return "".join(difflib.unified_diff(lines(old), lines(new), f"{path} (installed)", f"{path} (ag2-sparrow)"))


def _write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _install_file(path: Path, text: str, mode: int, *, refuse_drift: bool, force: bool,
                  ours: frozenset = frozenset()) -> bool:
    """Write `text` to `path`; print a diff for a differing copy that is not one of
    `ours` (sha256 of copies ag2-sparrow wrote). False = refused."""
    if path.exists():
        old = path.read_text(encoding="utf-8", errors="replace")
        if old == text:
            # Not even a chmod when the mode is right: Hatch stops a hook whose files change.
            if stat.S_IMODE(path.stat().st_mode) != mode:
                os.chmod(path, mode)
            print(f"unchanged: {path}")
            return True
        if _sha256(old) in ours:
            _write(path, text, mode)
            print(f"upgraded: {path}")
            return True
        print(f"DIFF: {path} differs from the ag2-sparrow copy:")
        print(_diff(old, text, path), end="")
        if refuse_drift and not force:
            print(f"REFUSED: {path} was modified locally; keep it, or re-run with --force "
                  "to replace it with the copy above", file=sys.stderr)
            return False
    _write(path, text, mode)
    print(f"installed: {path}")
    return True


def definition_path() -> Path:
    return definitions_dir() / f"{hook_id()}.json"


def render_definition(mxid: str, reply_command: str, script_path: str) -> str:
    d = json.loads(_shipped("hook-definition.json").replace("<AGENT_MXID>", mxid)
                   .replace(REPLY_PLACEHOLDER, reply_command))
    d["id"], d["script_path"] = hook_id(), script_path
    return json.dumps(d, indent=2, ensure_ascii=False) + "\n"


def registered_definition() -> "dict | None":
    try:
        d = json.loads(definition_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def definition_matches(registered: dict, want: dict) -> bool:
    """Whether every field install sets has its value; the hooks tool may add others."""
    return all(registered.get(k) == v for k, v in want.items())


def _script_path(path: Path) -> str:
    return f"~/hooks/scripts/{path.name}"


def _stage_definition(want: str) -> Path:
    staged = staged_definition_path()
    try:
        same = staged.read_text(encoding="utf-8") == want
    except OSError:
        same = False
    if not same:
        _write(staged, want, 0o644)
    print(f"{'unchanged' if same else 'staged'}: {staged}")
    return staged


_MUTE_REQUIRED = {"on": False}


def required(line: str, body: str = "") -> None:
    """install's REQUIRED lines; setup mutes them and prints the same facts in its own words."""
    if _MUTE_REQUIRED["on"]:
        return
    print(line)
    if body:
        print(body, end="")


def install_hook(mxid: str, reply_command: str, force: bool) -> bool:
    """Stage the hook definition for the agent's hooks tool (REQUIRED hook:); never write
    ~/hooks/definitions, which the hooks tool owns. False = refused."""
    shipped = hook_script()
    sha = _sha256(shipped)
    canonical, def_path = scripts_dir() / script_name(), definition_path()
    registered = registered_definition()
    if registered is None:
        fresh = not (canonical.is_file()
                     and canonical.read_text(encoding="utf-8", errors="replace") == shipped)
        if not _install_file(canonical, shipped, 0o755, refuse_drift=True, force=force,
                             ours=_ours()):
            return False
        if fresh:
            _record_script(sha)
        want = render_definition(mxid, reply_command, _script_path(canonical))
        staged = _stage_definition(want)
        required(f"REQUIRED hook: {staged} (register it through your hooks tool)", want)
        return True
    script_path = str(registered.get("script_path") or _script_path(canonical))
    current = Path(os.path.expanduser(script_path))
    try:
        old = current.read_text(encoding="utf-8", errors="replace")
    except OSError:
        old = None
    if old != shipped:
        if old is not None and _sha256(old) not in _ours():
            print(f"DIFF: {current} differs from the ag2-sparrow copy:")
            print(_diff(old, shipped, current), end="")
            if not force:
                print(f"REFUSED: {current} was modified locally; keep it, or re-run with "
                      "--force to stage the copy above for your hooks tool", file=sys.stderr)
                return False
        # A new file beside the running hook's script, which stays as it is.
        target = scripts_dir() / f"{hook_id()}.{sha[:12]}.sh"
        if target.is_file() and target.read_text(encoding="utf-8", errors="replace") == shipped:
            print(f"unchanged: {target}")
        else:
            _write(target, shipped, 0o755)
            print(f"installed: {target} (the running hook's {current} was left as it is)")
            _record_script(sha)
        script_path = _script_path(target)
    want = render_definition(mxid, reply_command, script_path)
    if definition_matches(registered, json.loads(want)):
        print(f"unchanged: hook {hook_id()} ({current} and {def_path}; install did not touch them)")
        return True
    staged = _stage_definition(want)
    required(f"REQUIRED hook: {staged} (update hook {hook_id()} to it through your hooks tool)", want)
    return True


def render_config(mxid: str, task_dir: Path, result_dir: Path, activity_file: Path,
                  python: str, state_dir: Path, gateway_instance: str = "",
                  reply_command: str = "", cron_dir: str = "", keepalive_log: str = "",
                  auto_upgrade: str = "", hook_fetch: str = "", wheel: str = "",
                  wheel_sha256: str = "") -> str:
    rows = (("AGENT_MXID", mxid), ("TASK_DIR", str(task_dir)), ("RESULT_DIR", str(result_dir)),
            ("ACTIVITY_FILE", str(activity_file)), ("SPARROW_PYTHON", python),
            ("STATE_DIR", str(state_dir)), ("GATEWAY_INSTANCE", gateway_instance),
            ("REPLY_COMMAND", reply_command), ("CRON_DIR", cron_dir),
            ("KEEPALIVE_LOG", keepalive_log))
    # Written only when set, so an owner's AUTO_UPGRADE=0 survives a re-install.
    rows += (("AUTO_UPGRADE", auto_upgrade),) if auto_upgrade else ()
    rows += (("HOOK_FETCH", hook_fetch),) if hook_fetch else ()
    rows += (("KEEPAWAKE_WHEEL", wheel), ("KEEPAWAKE_WHEEL_SHA256", wheel_sha256)) if wheel else ()
    return "".join(f"{k}={shlex.quote(v)}\n" for k, v in rows)


def read_config(path: Path) -> dict:
    return parse_config(path.read_text(encoding="utf-8"))


def parse_config(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        try:
            parts = shlex.split(raw)
        except ValueError:
            parts = [raw]
        out[key.strip()] = parts[0] if parts else ""
    return out


def _script_dirs() -> list:
    """Where pip put this interpreter's console scripts (venv, system, then --user)."""
    dirs = []
    for scheme in (None, f"{os.name}_user", "osx_framework_user"):
        try:
            d = sysconfig.get_path("scripts", *(() if scheme is None else (scheme,)))
        except KeyError:
            continue
        if d and d not in dirs:
            dirs.append(d)
    return dirs


def _runnable(path: "str | Path") -> bool:
    return Path(path).is_file() and os.access(path, os.X_OK)


def _find_console_script(name: str) -> str:
    """Absolute path of console script `name` beside this interpreter, else on PATH; '' if none."""
    for d in _script_dirs():
        if _runnable(Path(d) / name):
            return str(Path(d) / name)
    found = shutil.which(name)
    return os.path.abspath(found) if found else ""


def find_reply_command() -> str:
    return _find_console_script(REPLY_COMMAND)


def reply_command_problem(path: str) -> str:
    """Why a worker could not run `path` as the reply command; empty when it can."""
    if not path:
        return (f"{REPLY_COMMAND} was not found beside {sys.executable} or on PATH, so a woken "
                "worker could not post a reply; reinstall ag2-sparrow[hatch] for this Python")
    if not _runnable(path):
        return f"{path} is not an executable file"
    if path != shlex.quote(path):
        return f"{path} needs shell quoting; install ag2-sparrow under a path without spaces"
    return ""


def service_path() -> Path:
    return _home() / ".config" / "systemd" / "user" / service_name()


def device_env_path() -> Path:
    """The .env file holding REMOTE_TASK_TOKEN that Sparrow reads at startup (the shared owner's);
    a named instance's own, relay.<instance>.env beside it, unless AG2_DEVICE_ENV names one."""
    path = _dirs.device_env_path()
    if instance() and not os.environ.get("AG2_DEVICE_ENV"):
        path = path.with_name(f"relay.{instance()}.env")
    return path


def device_env_problem() -> str:
    """A named install refuses an AG2_DEVICE_ENV that is not its own token file, which would hand
    its Sparrow another listener's token."""
    env = os.environ.get("AG2_DEVICE_ENV")
    own = _home() / ".config" / "ag2-sparrow" / f"relay.{instance()}.env"
    if not instance() or not env or Path(env).expanduser().resolve() == own.resolve():
        return ""
    return (f"AG2_DEVICE_ENV={env} is not instance {instance()}'s token file ({own}); unset it, or "
            "put that instance's relay token there")


def _ok(r) -> bool:
    return r is not None and r.returncode == 0


def _why(r) -> str:
    if r is None:
        return "could not run"
    lines = (r.stderr or r.stdout or "").strip().splitlines()
    return lines[-1] if lines else f"exit {r.returncode}"


def render_service(exec_start: str, env: dict, unset: "tuple[str, ...]" = ()) -> str:
    """`unset` names variables the user manager may pass that the unit must not: UnsetEnvironment=
    is applied last, after Environment=, so a name set here is never also in `unset`."""
    rows = "".join(f'Environment="{k}={v}"\n' if " " in v else f"Environment={k}={v}\n"
                   for k, v in env.items())
    if unset:
        rows += f"UnsetEnvironment={' '.join(unset)}\n"
    named = f" {instance()}" if instance() else ""
    return (f"{SERVICE_MARKER}\n[Unit]\nDescription=ag2-sparrow{named} (s.space listener)\n"
            "# A Sparrow that dies 5 times in 5 minutes (e.g. a rejected token) is left failed.\n"
            "StartLimitIntervalSec=300\nStartLimitBurst=5\n\n"
            f"[Service]\n{rows}ExecStart={exec_start}\nRestart=always\nRestartSec=10\n"
            "# 75: another Sparrow already polls this workspace; do not relaunch over it.\n"
            "RestartPreventExitStatus=75\n\n[Install]\nWantedBy=default.target\n")


# Characters an unquoted Environment=/ExecStart= value cannot carry as themselves.
_UNIT_UNSAFE = re.compile(r"[\s\"'\\$;]|[\x00-\x1f\x7f]")


def _unit_value(value: str) -> str:
    """`value` as an unquoted unit value ('%' escaped); ValueError names what cannot be."""
    bad = _UNIT_UNSAFE.search(value)
    if bad:
        raise ValueError(f"{value!r} contains {bad.group()!r} (whitespace, a quote, a "
                         "backslash, $ or ;), which a systemd unit cannot carry unquoted; "
                         "use a path without it")
    return value.replace("%", "%%")


# Every ActiveState systemd documents; anything else is an unknown state.
UNIT_STATES = frozenset(("active", "reloading", "inactive", "failed", "activating", "deactivating",
                         "maintenance", "refreshing"))
_UNIT_PROPS = ("ActiveState", "MainPID", "ExecMainStartTimestampMonotonic")
_ASCII_DIGITS = re.compile(r"[0-9]+")
# (most digits, largest value): no pid exceeds Linux PID_MAX_LIMIT, a timestamp is a u64 of microseconds.
_UNIT_NUMBERS = {"MainPID": (10, 4194304), "ExecMainStartTimestampMonotonic": (20, 2 ** 64 - 1)}


def _unit_props() -> "dict | None":
    """ActiveState (a documented state), MainPID and ExecMainStartTimestampMonotonic (ints in
    _UNIT_NUMBERS bounds), each exactly once and fully parsed here. Anything else is None."""
    r = _systemctl(("--user", "show", "--property=ActiveState", "--property=MainPID",
                    "--property=ExecMainStartTimestampMonotonic"), unit=service_name())
    try:
        return _parse_unit_props(r.stdout) if _ok(r) else None
    except Exception:  # noqa: BLE001 - any surprise in the answer is an unknown state
        return None


def _parse_unit_props(stdout: str) -> "dict | None":
    if not isinstance(stdout, str):
        return None
    props = {}
    for line in stdout.split("\n"):
        if not line:
            continue
        key, eq, value = line.partition("=")
        if not eq or key in props or key not in _UNIT_PROPS:
            return None
        props[key] = value
    if set(props) != set(_UNIT_PROPS) or props["ActiveState"] not in UNIT_STATES:
        return None
    for name, (digits, largest) in _UNIT_NUMBERS.items():
        text = props[name]
        if len(text) > digits or not _ASCII_DIGITS.fullmatch(text) or int(text) > largest:
            return None
        props[name] = int(text)
    return props


_LOCK_MAX_BYTES = 4096


def _lock_role(instance: str) -> str:
    return f"gateway-bridge{gateway_instance.suffix(instance)}"


def _lock_file(state_dir: Path, instance: str) -> Path:
    return state_dir.parent / "state" / "locks" / f"{_lock_role(instance)}.lock"


def _lock_record(state_dir: Path, instance: str) -> "dict | None":
    """This host's Sparrow single-instance lock record, or None when there is none to read. It
    is read without following a symlink and never blocks: a FIFO, a non-regular or an oversized
    file is refused."""
    lock = _lock_file(state_dir, instance)
    text = bounded_file_read.read_regular(str(lock), _LOCK_MAX_BYTES, follow=False)[0]
    try:
        holder = json.loads(text) if text is not None else None
    except ValueError:
        return None
    ok = isinstance(holder, dict) and holder.get("host") == workspace_lock._host_label()
    return holder if ok else None


def _file_id(path: Path) -> "tuple[int, int] | None":
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


def lock_snapshot(state_dir: Path, instance: str) -> "tuple[dict | None, tuple[int, int] | None]":
    """(_lock_record, the lock file's (device, inode)), the id None unless the same file was in
    place before and after the read, so the record is that file's content."""
    path = _lock_file(state_dir, instance)
    before = _file_id(path)
    record = _lock_record(state_dir, instance)
    return record, (before if before is not None and _file_id(path) == before else None)


def canonical_lock(lock: "dict | None", state_dir: Path, instance: str) -> bool:
    """`lock` is this workspace's own Sparrow lock as workspace_lock writes it: its role, this
    workspace, its schema, a valid pid, and times that are finite, not ahead of now, with the
    lock taken no later than its last heartbeat. Only such a record may authorize a signal."""
    if not isinstance(lock, dict):
        return False
    try:
        same = os.path.realpath(lock.get("workspace")) == os.path.realpath(Path(state_dir).parent)
    except (TypeError, ValueError):
        return False
    now = time.time()
    acquired = bounded_number(lock.get("acquired_at"), 1, now)
    beat = bounded_number(lock.get("heartbeat_at"), 1, now)
    return (same and lock.get("role") == _lock_role(instance)
            and lock.get("schema_version") == workspace_lock.SCHEMA_VERSION
            and outbox.valid_pid(lock.get("pid")) is not None
            and acquired is not None and beat is not None and acquired <= beat)


def _proc_stat(pid: int) -> bytes:
    try:
        return Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return b""


def _pid_answers(pid: int) -> "bool | None":
    """True while `pid` answers signal 0, False once no process has it, None when that cannot be told."""
    if os.name == "nt":
        return outbox.pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return None
    return True


def process_gone(pid: int) -> bool:
    """Whether `pid` has exited, a zombie or one its parent is reaping included; False when that
    cannot be told. A pid outside `outbox.valid_pid` is gone: no process can own it."""
    if outbox.valid_pid(pid) is None:
        return True
    answers = _pid_answers(pid)
    if os.name == "nt" or answers is not True:
        return answers is False
    stat = _proc_stat(pid)
    if not stat:
        # A zombie reaped between the probe and the read leaves no stat; a host without /proc does too.
        return _pid_answers(pid) is False
    # X: mid-reap, the pid still answers kill(0) until the parent's wait releases it.
    return stat[stat.rfind(b")") + 1:].split()[:1] in ([b"Z"], [b"X"], [b"x"])


def live_lock_holder(holder: "dict | None") -> "int | None":
    """The pid of a live Sparrow holding `holder` with a fresh heartbeat, else None."""
    pid = (holder or {}).get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if process_gone(pid):
        return None  # its holder crashed; the fresh status file is a corpse
    return pid if workspace_lock._is_fresh(holder, workspace_lock.DEFAULT_STALE_SECONDS) else None


def _outside_sparrow(state_dir: Path, instance: str, main_pid: int, ran: bool) -> bool:
    """Whether a Sparrow this service does not own polls the workspace now."""
    holder = _lock_record(state_dir, instance)
    if holder is not None:
        pid = live_lock_holder(holder)
        return pid is not None and pid != main_pid
    # No lock to read: a fresh status file is another Sparrow's only if this unit never ran.
    code, _ = check_sparrow(state_dir, instance=instance)
    return code != SPARROW_DOWN and not ran


def keepawake_note(reply_command: str, keepalive_on: bool = True) -> str:
    """Who keeps Sparrow running when no user service does."""
    if not keepalive_on:
        return "with no keepalive task, nothing restarts Sparrow after a crash or reboot"
    cmd = command_line(reply_command or REPLY_COMMAND, "keepalive", "keepawake")
    return f"the agent keeps Sparrow running with {cmd} from its scheduler"


NO_SAVED_MXID = ("NOTE sparrow: the install config holds no AGENT_MXID, so this Sparrow runs with no "
                 "agent identity and cannot resolve the owner's DM; run ag2-sparrow-hatch install "
                 "--mxid <mxid>")


def saved_mxid(value) -> str:
    """The AGENT_MXID install saved, '' when absent or not an MXID: Sparrow gets no default."""
    mxid = (value or "").strip() if isinstance(value, str) else ""
    return mxid if valid_mxid(mxid) else ""


def install_service(task_dir: Path, result_dir: Path, state_dir: Path, instance: str,
                    force: bool, health_command: str = "", reply_command: str = "",
                    mxid: str = "", may_start: bool = True) -> bool:
    """Write, enable and (unless not `may_start`) start the ag2-sparrow user service. Each
    problem prints a NOTE saying what was not done and how to finish by hand; True only when this
    install stopped the service and left it stopped, which fails the install."""
    def note(text: str) -> None:
        print(f"NOTE service: {text}")

    if not systemd_user_available():
        note("systemctl --user is not available here, so no service was set up; "
             + keepawake_note(reply_command, bool(health_command)))
        return False
    exec_start = _find_console_script(SPARROW_COMMAND)
    if not exec_start:
        note(f"{SPARROW_COMMAND} was not found beside {sys.executable} or on PATH; no service "
             "was set up. Reinstall ag2-sparrow for this Python and run install again")
        return False
    device_env = device_env_path()
    try:
        st = device_env.stat()
    except OSError:
        st = None
    if st is not None and st.st_mode & 0o077:
        note(f"{device_env} holds your relay token but is mode {oct(st.st_mode & 0o777)[2:]}; "
             f"run: chmod 600 {shlex.quote(str(device_env))}")
    if st is not None and hasattr(os, "getuid") and st.st_uid != os.getuid():
        note(f"{device_env} is not owned by you (uid {st.st_uid}); another user can change "
             "the token Sparrow uses")
    env = {"AG2_DEVICE_ENV": str(device_env), "AGENT_CONNECT_TASK_DIR": str(task_dir),
           "AGENT_CONNECT_RESULT_DIR": str(result_dir), "AGENT_CONNECT_STATE_DIR": str(state_dir)}
    # The unit pins the identity to the saved MXID or none; the manager's identity keys are unset.
    env.update(agent_identity.pinned_environ(saved_mxid(mxid)))
    if not saved_mxid(mxid):
        print(NO_SAVED_MXID, file=sys.stderr)
    unset = tuple(k for k in agent_identity.ENV_KEYS if k not in env)
    if instance:
        env["GATEWAY_INSTANCE"] = instance
    try:
        exec_start = _unit_value(exec_start)
        env = {k: _unit_value(v) for k, v in env.items()}
        if health_command:
            env["REMOTE_HEALTH_COMMAND"] = " ".join(map(_unit_value, shlex.split(health_command)))
    except ValueError as e:
        note(f"{e}; no service was set up")
        return False
    unit, text = service_path(), render_service(exec_start, env, unset)
    changed = True
    if unit.exists():
        old = unit.read_text(encoding="utf-8", errors="replace")
        if old == text:
            changed = False
            print(f"unchanged: {unit}")
        elif not old.startswith(SERVICE_MARKER) and not force:
            print(f"DIFF: {unit} differs from the ag2-sparrow unit:")
            print(_diff(old, text, unit), end="")
            note(f"{unit} was not written by install, so it was kept; re-run with --force to "
                 "replace it with the unit above")
            return False
    stopped = False
    before = _unit_props() if changed else {}
    if before is None:
        note(f"systemctl --user show {service_name()} did not give a well-formed state, so nothing was "
             "stopped, written, reloaded or enabled; run ag2-sparrow-hatch install again once the "
             "user manager answers")
        return False
    if before.get("ActiveState") in ("active", "reloading"):
        r = _systemctl(("--user", "stop"), unit=service_name())
        stopped = _ok(r)
        print(f"stopped: {service_name()} before installing" if stopped else
              f"NOTE service: stop failed ({_why(r)}); "
              + ("it is restarted after the install instead" if may_start else
                 "it keeps running the old unit (--no-start)"))
    if changed:
        _write(unit, text, 0o644)
        print(f"installed: {unit}")
        r = _systemctl(("--user", "daemon-reload"))
        if not _ok(r):
            note(f"systemctl --user daemon-reload failed ({_why(r)}); run it, then "
                 f"systemctl --user enable --now {service_name()}")
            return False
    props = _unit_props()
    if props is None and stopped:
        print(f"error: service: this install stopped {service_name()} and did not start it again, because "
              f"systemctl --user show {service_name()} then did not give a well-formed state; it stays "
              f"stopped until you run: systemctl --user start {service_name()}", file=sys.stderr)
        return True
    if props is None:
        note(f"systemctl --user show {service_name()} did not give a well-formed state, so whether it runs "
             "is unknown; it was neither enabled, started nor restarted; run ag2-sparrow-hatch install "
             "again once the user manager answers")
        return False
    state = props["ActiveState"]
    active = state in ("active", "reloading")
    main_pid = props["MainPID"]
    ran = props["ExecMainStartTimestampMonotonic"] != 0
    # failed/activating/deactivating: the unit's own Sparrow crashed or is restarting.
    outside = not stopped and state == "inactive" and _outside_sparrow(state_dir, instance, main_pid, ran)
    has_token = device_env.is_file()
    start = may_start and has_token and not outside
    if start and state == "failed":
        _systemctl(("--user", "reset-failed"), unit=service_name())
    r = _systemctl(("--user", "enable", "--now"), unit=service_name()) if start else \
        _systemctl(("--user", "enable"), unit=service_name())
    if not _ok(r):
        note(f"systemctl --user enable {service_name()} failed ({_why(r)}); fix that and run "
             f"systemctl --user enable --now {service_name()}")
        return False
    if active and changed and not may_start:
        note(f"the unit changed but was not restarted (--no-start); run systemctl --user "
             f"restart {service_name()} to run it")
    elif active and changed:
        r = _systemctl(("--user", "restart"), unit=service_name())
        print(f"restarted: {service_name()} with the new unit" if _ok(r) else
              f"NOTE service: restart failed ({_why(r)}); run systemctl --user restart "
              f"{service_name()}")
    print(f"enabled: {service_name()}" + (" (running)" if start or active else " (not started)"))
    if outside:
        note("Sparrow is already running outside systemd, so the service was enabled but not "
             "started yet; install replaces that Sparrow with the service below")
    elif not has_token:
        note(f"{device_env} is missing, so the service was not started. Put your relay token "
             f"in it as one line REMOTE_TASK_TOKEN=<token>, chmod 600 it, then run: "
             f"systemctl --user start {service_name()}")
    elif not may_start and not active:
        note(f"not started (--no-start); run systemctl --user start {service_name()}")
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print("linger: skipped (running as root)")
        return False
    r = _systemd_run(["loginctl", "show-user", user, "--property=Linger", "--value"]) \
        if user else None
    if _ok(r) and r.stdout.strip() == "yes":
        print(f"linger: already on for {user}")
        return False
    r = _systemd_run(["loginctl", "enable-linger", user]) if user else None
    if _ok(r):
        print(f"linger: enabled for {user}, so Sparrow runs while you are logged out")
    else:
        note(f"loginctl enable-linger {user or '$USER'} failed ({_why(r)}), so Sparrow stops "
             "when you log out and starts again at your next login. Ask an administrator to "
             f"run: loginctl enable-linger {user or '$USER'}")
    return False


def service_status(reply_command: str = "") -> "tuple[bool | None, str]":
    """(True, detail) installed and enabled; (False, detail) installed but not enabled;
    (None, detail) when there is nothing to judge (no systemd, or no unit)."""
    unit = service_path()
    if not systemd_user_available():
        return None, f"systemctl --user is not available; {keepawake_note(reply_command)}"
    if not unit.is_file():
        return None, (f"{unit} not installed; {keepawake_note(reply_command)}. Run "
                      "ag2-sparrow-hatch install to set the service up")
    enabled = _systemctl(("--user", "is-enabled"), unit=service_name())
    if not _ok(enabled):
        return False, (f"{unit} installed but not enabled; run systemctl --user enable --now "
                       f"{service_name()}")
    active = _ok(_systemctl(("--user", "is-active", "--quiet"), unit=service_name()))
    return True, f"{unit} installed and enabled ({'active' if active else 'not active'})"


def install(args) -> int:
    _INSTALL_MASK.clear()
    _INSTALL_MASK["open"] = True
    try:
        return _install(args)
    finally:
        _INSTALL_MASK.clear()


def instance_root(name: str) -> Path:
    """Where a named instance's task, result and state dirs go by default."""
    return _home() / ".ag2-sparrow" / "instances" / name


def _install_dirs(args) -> "tuple[Path, Path, Path]":
    """The flags', else the primary's as ag2-sparrow resolves them, else the instance's own."""
    if instance():
        root = instance_root(instance())
        defaults = (root / "task_dir", root / "result_dir", root / "state")
    else:
        defaults = (_dirs.task_dir(), _dirs.result_dir(), _dirs.state_dir())
    return tuple(Path(flag) if flag else d for flag, d in
                 zip((args.task_dir, args.result_dir, args.state_dir), defaults))


def _other_configs() -> "list[Path]":
    """Every other install's config on this host (the primary's and each named instance's)."""
    own = config_path().resolve()
    found = sorted((_home() / ".config").glob(f"{HOOK_ID}*/config"))
    return [c for c in found if c.parent.name == HOOK_ID or c.parent.name.startswith(f"{HOOK_ID}.")
            if c.resolve() != own]


def _shared_dirs(task_dir: Path, result_dir: Path, state_dir: Path) -> str:
    """Which dir of this install another install on the host already uses; '' when none."""
    ours = {"TASK_DIR": task_dir, "RESULT_DIR": result_dir, "STATE_DIR": state_dir}
    for other in _other_configs():
        try:
            cfg = read_config(other)
        except OSError:
            continue
        for key, mine in ours.items():
            if cfg.get(key) and Path(cfg[key]).resolve() == mine.resolve():
                return f"{key} {mine} is already the one {other} uses"
    return ""


def _install(args) -> int:
    from . import keepalive
    reply_command = find_reply_command()
    problem = reply_command_problem(reply_command)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 1
    if not valid_mxid(args.mxid):
        print("error: --mxid is not an MXID like @my-agent:ag2.space", file=sys.stderr)
        return 2
    # The bridge's GATEWAY_INSTANCE: the install's own name, or one an older install kept.
    instance = _INSTANCE.get("gateway", "")
    if instance and not INSTANCE_RE.fullmatch(instance):
        print(f"error: GATEWAY_INSTANCE {instance!r} must match {INSTANCE_RE.pattern}",
              file=sys.stderr)
        return 2
    if device_env_problem():
        print(f"error: {device_env_problem()}", file=sys.stderr)
        return 2
    task_dir, result_dir, state_dir = _install_dirs(args)
    clash = _shared_dirs(task_dir, result_dir, state_dir)
    if clash:
        print(f"error: {clash}; give each instance its own --task-dir, --result-dir and "
              "--state-dir (a named instance defaults to its own)", file=sys.stderr)
        return 2
    activity = Path(args.activity_file) if args.activity_file else _home() / ".muse" / "last_active"
    # An earlier install's pinned wheel is kept; a new one is recorded only while its sha256 holds.
    wheel = _installed_config().get("KEEPAWAKE_WHEEL", "")
    wheel_sha256 = _installed_config().get("KEEPAWAKE_WHEEL_SHA256", "")
    named = [v if isinstance(v, str) else "" for v in (getattr(args, "wheel", ""),
                                                        getattr(args, "wheel_sha256", ""))]
    if any(named):
        problem = keepalive.wheel_problem(*named)
        if problem:
            print(f"error: {problem}", file=sys.stderr)
            return 2
        wheel, wheel_sha256 = str(Path(named[0]).expanduser().resolve()), named[1]
        problem = keepalive.build_wheelhouse(wheel, wheel_sha256)
        if problem:
            print(f"error: {problem}; nothing was installed", file=sys.stderr)
            return 2
    if instance and not _INSTANCE["name"]:
        print(f"NOTE instance: GATEWAY_INSTANCE {instance} is kept under the unsuffixed names an "
              "earlier install used for it")
    if not install_hook(args.mxid, command_line(reply_command), args.force):
        return 1
    # Empty = resolved under the home directory when the keepalive runs.
    cron = str(Path(args.cron_dir).expanduser().resolve()) if args.cron_dir else ""
    keepalive_log = (str(Path(args.keepalive_log).expanduser().resolve())
                     if args.keepalive_log else "")
    config = render_config(args.mxid, task_dir.resolve(), result_dir.resolve(),
                           activity, sys.executable, state_dir.resolve(), instance,
                           reply_command, cron, keepalive_log,
                           _installed_config().get("AUTO_UPGRADE", ""),
                           _hook_fetch_value(args), wheel, wheel_sha256)
    _install_file(config_path(), config, 0o600, refuse_drift=False, force=True)
    activity.parent.mkdir(parents=True, exist_ok=True)
    # The hook reads it from its first poll on, which may come before Sparrow files the first task.
    task_dir.mkdir(parents=True, exist_ok=True)
    owner = keepalive._unit_owner() if args.no_service else None
    left_stopped, held = False, None
    if not args.no_start:
        from . import self_upgrade
        held = self_upgrade.release_hold(state_dir.resolve())
        if held:
            print(f"error: Sparrow is not started: {held}", file=sys.stderr)
    if owner == keepalive.UNIT_UNREACHABLE:
        print(f"skipped: the ag2-sparrow user service (--no-service); {service_path()} is "
              "installed but systemctl --user did not answer, so whether that service runs Sparrow "
              "is unknown; no Sparrow is stopped and no detached one is started beside it")
    elif owner is not None:
        print(f"skipped: the ag2-sparrow user service (--no-service); {service_path()} "
              "is already installed, so that service runs Sparrow and its environment is the live "
              "identity; no detached Sparrow is started beside it")
    elif args.no_service:
        print("skipped: the ag2-sparrow user service (--no-service); "
              + keepawake_note(reply_command, not args.no_keepalive))
    else:
        left_stopped = install_service(task_dir.resolve(), result_dir.resolve(), state_dir.resolve(), instance,
                                       args.force,
                                       "" if args.no_keepalive else keepalive.health_command(reply_command),
                                       reply_command, mxid=args.mxid,
                                       may_start=not (args.no_start or held))
    if args.no_keepalive:
        keepalive.disable_repair()
        print("skipped: the keepalive task (--no-keepalive)")
    else:
        keepalive.install_tasks(read_config(config_path()), args.force)
    if held:
        rc = 1
        print("skipped: starting and checking Sparrow (a failed self-upgrade holds it stopped)")
    elif left_stopped:
        rc = 1
        print("skipped: starting and checking Sparrow (the service was left stopped above)")
    elif args.no_start:
        rc = 0
        print("skipped: starting and checking Sparrow (--no-start)")
    else:
        rc = keepalive.ensure_sparrow(read_config(config_path()), not args.no_keepalive)
    return rc


def _hook_fetch_value(args) -> str:
    """HOOK_FETCH as install writes it: the flag when given, else what the config already says."""
    flag = getattr(args, "hook_fetch", None)
    if flag is None:
        return _installed_config().get("HOOK_FETCH", "")
    return "1" if flag else "0"


def _check(results: list, ok: bool, name: str, detail: str) -> None:
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}")


def restart_hint() -> str:
    """keepawake restarts Sparrow with REMOTE_HEALTH_COMMAND; a bare ag2-sparrow lacks it."""
    command = _installed_config().get("REPLY_COMMAND") or find_reply_command() or REPLY_COMMAND
    return f"restart it: run {command_line(command, 'keepalive', 'keepawake')}"


def sparrow_status_path(state_dir: Path, instance: str | None = None) -> Path:
    """`instance` None reads GATEWAY_INSTANCE from the environment, as Sparrow does."""
    instance = (os.environ.get("GATEWAY_INSTANCE") if instance is None else instance) or ""
    instance = instance.strip()
    return state_dir / f"gateway-status{'.' + instance if instance else ''}.json"


_STATUS_TS_MAX = 1e11  # a wall-clock second no status file will carry
# A status dated further ahead than this is not Sparrow's current one, so it reads as down.
SPARROW_STATUS_FUTURE_SKEW_S = 5


def check_sparrow(state_dir: Path, now: float | None = None,
                  instance: str | None = None) -> tuple[int, str]:
    """SPARROW_OK, SPARROW_DOWN or SPARROW_NOT_CONNECTED, with a detail, judged by the
    status file Sparrow rewrites each poll."""
    path = sparrow_status_path(state_dir, instance)
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
        ts = bounded_number(status["ts"], 0, _STATUS_TS_MAX)
        if ts is None:
            raise ValueError("ts is not a bounded number")
    except (OSError, ValueError, KeyError, TypeError) as e:
        return SPARROW_DOWN, (f"{path} unreadable ({type(e).__name__}); Sparrow has not run with "
                       f"this state dir; {restart_hint()}")
    delta = (time.time() if now is None else now) - ts
    if delta < -SPARROW_STATUS_FUTURE_SKEW_S:
        return SPARROW_DOWN, (f"{path} is dated {-delta:.1f}s in the future, so it is not Sparrow's "
                              f"current status; {restart_hint()}")
    age = int(delta)
    if age > SPARROW_STATUS_MAX_AGE_S:
        return SPARROW_DOWN, (f"{path} last written {age}s ago; Sparrow is not running, so no task "
                       f"reaches the hook; {restart_hint()}")
    if not status.get("connected"):
        return SPARROW_NOT_CONNECTED, (
            f"Sparrow is running but not connected: {status.get('error') or 'no error given'}; "
            "if the token was rejected, a restart does not help: put a valid relay token from "
            "the s.space Agent Portal in REMOTE_TASK_TOKEN (the .env file AG2_DEVICE_ENV "
            "names), then restart Sparrow")
    cut = status.get("cut_polls")
    if isinstance(cut, dict) and bounded_number(cut.get("count"), 1, _STATUS_TS_MAX) is not None:
        # Not SPARROW_NOT_CONNECTED: short answers do get through, and a restart would change nothing.
        return SPARROW_OK, (f"running, but only short answers get through: {int(cut['count'])} task answers did not arrive "
                            "whole, so a long message may not reach this agent. A proxy between this computer and "
                            f"the relay may cut them ({path} written {max(age, 0)}s ago)")
    quick = status.get("quick_polls")
    if isinstance(quick, dict) and bounded_number(quick.get("count"), 1, _STATUS_TS_MAX) is not None:
        return SPARROW_OK, (f"running and connected, but the relay answers at once with nothing new, {int(quick['count'])} "
                            "times in a row, where it should wait for a message. Sparrow asks more rarely meanwhile, so a "
                            f"message can come up to half a minute late ({path} written {max(age, 0)}s ago)")
    again = status.get("repeats")
    if isinstance(again, dict):
        tasks, copies = (int(bounded_number(again.get(k), 0, _STATUS_TS_MAX) or 0) for k in ("tasks", "copies"))
        if tasks or copies:
            return SPARROW_OK, (f"running and connected, but the relay keeps sending what is already handled: {tasks} finished "
                                f"task(s) over and over, {copies} copies of a message as new tasks. Sparrow runs none of them "
                                f"again ({path} written {max(age, 0)}s ago)")
    return SPARROW_OK, f"running and connected ({path} written {max(age, 0)}s ago)"


def sparrow(args) -> int:
    code, detail = check_sparrow(Path(args.state_dir) if args.state_dir else _dirs.state_dir(),
                                 instance=args.gateway_instance)
    print(detail)
    return code


WAIT_POLL_S = 5
VERIFY_WAIT_MAX_S = 600
WAIT_CLOCK, WAIT_SLEEP = time.monotonic, time.sleep
# The checks an unregistered hook fails; nothing else is worth waiting for.
HOOK_CHECKS = ("hook definition", "hook run", "reply command", "heartbeat")


def verify(args) -> int:
    """The checks once; with --wait N, again every WAIT_POLL_S while only the hook's are failing,
    up to N seconds, then one line saying ready or what is missing."""
    wait = getattr(args, "wait", 0) or 0
    if not (math.isfinite(wait) and 0 <= wait <= VERIFY_WAIT_MAX_S):
        print(f"error: --wait must be 0 to {VERIFY_WAIT_MAX_S} seconds", file=sys.stderr)
        return 2
    if wait == 0:
        return _verify_checks()
    deadline = WAIT_CLOCK() + wait
    while True:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = _verify_checks()
        failed = [line.split(":", 1)[0][5:] for line in buf.getvalue().splitlines()
                  if line.startswith("FAIL ")]
        left = deadline - WAIT_CLOCK()
        if rc == 0 or left <= 0 or any(name not in HOOK_CHECKS for name in failed):
            break
        WAIT_SLEEP(min(WAIT_POLL_S, left))
    print(buf.getvalue(), end="")
    if rc == 0:
        print("ready: every check passed")
    else:
        print(f"not ready after waiting up to {wait:g} s: missing: {', '.join(failed)}")
    return rc


def _verify_checks() -> int:
    results: list = []
    registered = registered_definition() or {}
    script = Path(os.path.expanduser(str(registered.get("script_path") or
                                         _script_path(scripts_dir() / script_name()))))
    staged = staged_definition_path()
    pending = (f"; update the hook through your hooks tool to the definition in {staged}, as "
               "install's REQUIRED hook: line says" if staged.is_file() else "")
    if not script.is_file():
        _check(results, False, "hook script", f"{script} missing; run ag2-sparrow-hatch install")
    elif not os.access(script, os.X_OK):
        _check(results, False, "hook script", f"{script} is not executable")
    elif script.read_text(encoding="utf-8", errors="replace") != hook_script():
        _check(results, False, "hook script",
               f"{script} differs from this ag2-sparrow's copy{pending}")
    else:
        _check(results, True, "hook script", str(script))

    def_path = definition_path()
    definition: dict = {}
    try:
        definition = json.loads(def_path.read_text(encoding="utf-8"))
        bad = any(p in json.dumps(definition) for p in ("<AGENT_MXID>", REPLY_PLACEHOLDER)) or \
            not re.fullmatch(rf"{re.escape(hook_id())}(\.[0-9a-f]{{12}})?\.sh", script.name) or \
            script.parent != scripts_dir()
        detail = (f"{def_path} has a placeholder or a script_path that is not an installed "
                  "hook script" if bad else str(def_path))
        missing = [k for k in HOOK_REQUIRED_KEYS if k not in definition]
        if missing:
            bad, detail = True, (f"{def_path} lacks {', '.join(missing)}: Hatch marks this hook "
                                 "invalid and never runs it; re-add it through your hooks tool "
                                 "with every field of the definition install prints")
        if not bad and staged.is_file():
            want = json.loads(staged.read_text(encoding="utf-8"))
            if not definition_matches(definition, want):
                bad, detail = True, f"{def_path} is not the definition install staged{pending}"
        _check(results, not bad, "hook definition", detail)
    except FileNotFoundError:
        _check(results, False, "hook definition", f"{def_path} missing: the hook is not "
               "registered; add it through your hooks tool as install's REQUIRED hook: line says")
    except (OSError, ValueError, AttributeError) as e:
        _check(results, False, "hook definition", f"{def_path}: {e}")

    cfg_path = config_path()
    cfg: dict = {}
    try:
        cfg = read_config(cfg_path)
        problems = []
        if not valid_mxid(cfg.get("AGENT_MXID", "")):
            problems.append("AGENT_MXID is not an MXID")
        for key in ("TASK_DIR", "RESULT_DIR", "STATE_DIR", "ACTIVITY_FILE", "SPARROW_PYTHON"):
            if not cfg.get(key):
                problems.append(f"{key} missing")
        if cfg.get("SPARROW_PYTHON"):
            probe = subprocess.run([cfg["SPARROW_PYTHON"], "-c",
                                    "import ag2_sparrow.adapters.hatch.task_fields"],
                                   capture_output=True, text=True, timeout=30)
            if probe.returncode != 0:
                problems.append(f"{cfg['SPARROW_PYTHON']} cannot import ag2_sparrow")
        _check(results, not problems, "config",
               "; ".join(problems) if problems else f"{cfg_path} ({cfg['AGENT_MXID']})")
    except (OSError, subprocess.SubprocessError) as e:
        _check(results, False, "config", f"{cfg_path}: {e}")

    task_dir = Path(cfg.get("TASK_DIR") or _dirs.task_dir())
    readable = task_dir.is_dir() and os.access(task_dir, os.R_OK | os.X_OK)
    _check(results, readable, "task_dir",
           str(task_dir) if readable else f"{task_dir} is not a readable directory; start "
           "ag2-sparrow with the same AGENT_CONNECT_TASK_DIR")

    state_dir = Path(cfg.get("STATE_DIR") or _dirs.state_dir())
    code, detail = check_sparrow(state_dir, instance=cfg.get("GATEWAY_INSTANCE"))
    _check(results, code == SPARROW_OK, "sparrow", detail)
    wrong = live_identity_mismatch(cfg, (cfg.get("GATEWAY_INSTANCE") or "").strip())
    if wrong is not None:
        _check(results, False, "identity",
               f"the running Sparrow (pid {wrong[0]}) serves {wrong[1]}, not {cfg.get('AGENT_MXID')} "
               "as the config says; run ag2-sparrow-hatch install again to replace it")

    run = hook_last_run(state_dir)
    if run is None:
        ok, detail = False, (f"hook not running: it has never run ({hook_run_path(state_dir)} "
                             "missing); register and enable it through your hooks tool as "
                             "install's REQUIRED hook: line says")
    elif not 0 <= time.time() - run[0] <= HOOK_VERIFY_MAX_AGE_S:
        ok, detail = False, (f"hook not running: last run "
                             f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(run[0]))} "
                             f"({int(time.time() - run[0])}s ago); check that your hooks tool "
                             "lists it enabled, and its hooks.logs")
    elif run[1] != _sha256(hook_script()):
        ok, detail = False, f"the hook runs an older script{pending or '; run install again'}"
    else:
        ok, detail = True, f"last run {int(time.time() - run[0])}s ago, this ag2-sparrow's script"
    _check(results, ok, "hook run", detail)

    ok, detail = service_status(cfg.get("REPLY_COMMAND", ""))
    if ok is None:
        print(f"NOTE service: {detail}")
    else:
        _check(results, ok, "service", detail)

    reply_command = cfg.get("REPLY_COMMAND", "")
    problem = reply_command_problem(reply_command) if reply_command else \
        "REPLY_COMMAND missing from the config; run ag2-sparrow-hatch install again"
    if not problem and command_line(reply_command) not in definition.get("prompt", ""):
        problem = f"the hook prompt does not name {command_line(reply_command)}; run install again"
    _check(results, not problem, "reply command",
           problem or f"{reply_command} (by absolute path, so the worker's PATH does not matter)")

    missing = [tool for tool in ("jq", "flock", "timeout") if shutil.which(tool) is None]
    _check(results, not missing, "tools",
           "jq, flock, timeout on PATH" if not missing else f"missing on PATH: {', '.join(missing)}")

    activity = Path(cfg.get("ACTIVITY_FILE") or _home() / ".muse" / "last_active")
    interval = definition.get("poll_interval_secs")
    problems = []
    if not isinstance(interval, int) or not 0 < interval < HEARTBEAT_INTERVAL_S:
        problems.append(f"poll_interval_secs {interval!r} must be under {HEARTBEAT_INTERVAL_S}")
    if not (activity.parent.is_dir() and os.access(activity.parent, os.W_OK)):
        problems.append(f"{activity.parent} (activity marker dir) is not writable")
    _check(results, not problems, "heartbeat",
           "; ".join(problems) if problems else
           f"armed: a wake after {HEARTBEAT_INTERVAL_S}s quiet unless {activity} is fresher")

    from . import keepalive
    line, row = keepalive.status_line(cfg)
    never = keepalive.last_keepawake(keepalive.log_path(cfg)) is None
    task, step = keepalive.task_name(), keepalive.register_step(cfg)
    if row is None:
        print(f"NOTE keepalive: {line} (no {task} task is installed)")
    elif row["condition"] == "abnormal" and row["reason"] != keepalive.NOT_RUNNING:
        _check(results, False, "keepalive", f"{line}; {keepalive.REASON_HINTS[row['reason']]}")
    elif row["condition"] == "abnormal":
        _check(results, False, "keepalive", f"{line}; " + (
            f"{task} has never run: {step}" if never else
            f"{task} has not run in the last {keepalive.STALE_S // 60} minutes; check that "
            f"your scheduler still lists it, else {step}"))
    elif row["condition"] == "unknown":
        print(f"NOTE keepalive: {line} ({task} has not run yet; unless you already did, {step})")
    else:
        print(f"NOTE keepalive: {line}")
    if row is not None and keepalive.listener_up(cfg, time.time()):
        pid, problem = keepalive.unmanaged_health_problem(cfg)
        if problem == keepalive.NO_HEALTH_COMMAND:
            _check(results, False, "sparrow health", f"sparrow runs without the health command "
                   f"(pid {pid}): its heartbeats carry no health row; run install")
        elif problem == keepalive.UNKNOWN_ENV:
            print("NOTE sparrow health: the running Sparrow's environment cannot be read, so "
                  "whether its heartbeats carry the health row is unknown")

    mxid = cfg.get("AGENT_MXID") or "@your-agent:ag2.space"
    print(f"\nManual test: from another account, mention {mxid} in an s.space room. Within a "
          "few polls a task file appears in the task_dir, the hook wakes the worker, and the "
          "reply lands in that message's thread tagging you. hooks.logs shows the wake.")
    return 0 if all(results) else 1


def uninstall(args) -> int:
    """Remove the ag2-sparrow user service and/or the keepalive tasks install wrote."""
    if not (args.service or args.keepalive):
        print("error: name what to remove: uninstall --service and/or --keepalive",
              file=sys.stderr)
        return 2
    rc = 0
    if args.keepalive:
        from . import keepalive, self_upgrade
        cfg = _installed_config()
        rc = keepalive.uninstall_tasks(cfg)
        # Its keepawake no longer settles this install's upgrade, so it holds no other install.
        failed, note = self_upgrade.release_inflight(keepalive._state_dir(cfg))
        if note:
            print(f"error: {note}" if failed else note, file=sys.stderr if failed else sys.stdout)
        rc = max(rc, failed)
    return max(rc, uninstall_service(not args.keepalive)) if args.service else rc


def uninstall_service(keepalive_on: bool = True) -> int:
    """Stop, disable and remove the ag2-sparrow user service install wrote."""
    unit = service_path()
    if not unit.is_file():
        print(f"nothing to remove: {unit} is not installed")
        return 0
    if not unit.read_text(encoding="utf-8", errors="replace").startswith(SERVICE_MARKER):
        print(f"error: {unit} was not written by install; remove it yourself", file=sys.stderr)
        return 1
    if systemd_user_available():
        r = _systemctl(("--user", "disable", "--now"), unit=service_name())
        if not _ok(r):
            print(f"error: systemctl --user disable --now {service_name()} failed ({_why(r)}); "
                  f"{unit} was kept", file=sys.stderr)
            return 1
        print(f"stopped and disabled: {service_name()}")
    unit.unlink()
    print(f"removed: {unit}")
    if systemd_user_available():
        _systemctl(("--user", "daemon-reload"))
    print("Linger was left as it is (other user services may need it); "
          + keepawake_note(_installed_config().get("REPLY_COMMAND", ""), keepalive_on) + ".")
    return 0


def _installed_config() -> dict:
    try:
        return read_config(config_path())
    except OSError:
        return {}


def _read_body(args) -> "tuple[str | None, str]":
    """The reply text and, when it cannot be sent as a plain reply, why."""
    if args.no_send:
        return "[no-send]\n", ""
    body = args.body if args.body is not None else sys.stdin.read(REPLY_MAX_BYTES + 1)
    if not body.strip():
        return None, "empty reply; pass the text on stdin, or use --no-send"
    if len(body.encode("utf-8")) > REPLY_MAX_BYTES:
        return None, f"reply over {REPLY_MAX_BYTES} bytes"
    # Parsed exactly as the bridge's delivery path parses it (skip_after_channel=True).
    actions = parse_markers(body, skip_after_channel=True).actions
    if actions:
        kinds = ", ".join(sorted({a.kind for a in actions}))
        return None, (f"the reply carries a delivery marker ({kinds}) such as [REPLIED], "
                      "[channel:], [thread] or [file:]; a reply is plain text to the asker's "
                      "message only. Use --no-send to post nothing")
    return body, ""


def _claims_dir(result_dir: Path) -> Path:
    return result_dir / ".hatch-reply-claims"


def _prune_claims(result_dir: Path, task_dir: Path) -> None:
    """Drop the claims of tasks Sparrow has archived; reply refuses those tasks anyway."""
    try:
        claims = list(_claims_dir(result_dir).iterdir())
    except OSError:
        return
    for claim in claims:
        if not (task_dir / f"{claim.name}.txt").exists():
            claim.unlink(missing_ok=True)


def _claim(result_dir: Path, tid: str) -> bool:
    """One reply per task while it is open: the first caller's O_EXCL claim wins."""
    claims = _claims_dir(result_dir)
    claims.mkdir(mode=0o700, exist_ok=True)
    try:
        os.close(os.open(claims / tid, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return False
    return True


def _publish_once(result_file: Path, body: str) -> bool:
    """Write `body` at `result_file` unless something already holds that name."""
    fd, tmp = tempfile.mkstemp(dir=str(result_file.parent), prefix=f".{result_file.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(tmp, 0o600)
        os.link(tmp, result_file)
        return True
    except FileExistsError:
        return False
    finally:
        # After a successful link a failed cleanup must not read as an uncommitted answer.
        with contextlib.suppress(OSError):
            Path(tmp).unlink(missing_ok=True)


def _wake_item(cfg: dict, result_file: Path) -> "tuple | None":
    """(result_dir, task_dir, tid, item, instance) for an open wake item's result_file,
    else None after printing why."""
    result_dir = Path(cfg.get("RESULT_DIR") or _dirs.result_dir())
    task_dir = Path(cfg.get("TASK_DIR") or _dirs.task_dir())
    tid = result_file.stem
    # The instance the bridge runs as, read as install recorded it (else as the bridge reads it).
    instance = (cfg["GATEWAY_INSTANCE"] if "GATEWAY_INSTANCE" in cfg
                else os.environ.get("GATEWAY_INSTANCE") or "").strip()
    item = item_id(tid, instance)
    if not (result_file.suffix == ".txt" and item is not None
            and result_file.parent.resolve() == result_dir.resolve()):
        print(f"error: {result_file} is not a result_file from the wake payload "
              f"(task-<id>.txt in {result_dir})", file=sys.stderr)
        return None
    if not (task_dir / f"{tid}.txt").is_file():
        print(f"error: no open task {tid} in {task_dir}", file=sys.stderr)
        return None
    return result_dir, task_dir, tid, item, instance


def _delivered_item(cfg: dict, tid: str, instance: str, item: str) -> "str | None":
    """The outbox item the running drain delivers `tid` under: under lifecycle 2 a run of its own (a
    wake or a newer generation) has the item its ledger names, else the task's own `item`. None,
    after printing why, when that cannot be told."""
    state_dir = Path(cfg.get("STATE_DIR") or _dirs.state_dir())
    lane = _live_lane_record(cfg, instance)
    if lane is not None and lane.get("lifecycle") != 2:
        return item                             # the running drain keeps no ledger: its own item
    run = task_attempts.TaskAttempts(state_dir, suffix=gateway_instance.suffix(instance)).run_item(tid)
    if lane is None:
        if run is None or run is task_attempts.UNKNOWN:
            return item
        print(f"error: Sparrow is not running, and its ledger names {tid} a run of its own, whose item "
              "depends on how Sparrow starts; nothing written, start Sparrow and run it again",
              file=sys.stderr)
        return None
    if run is task_attempts.UNKNOWN:
        print(f"error: Sparrow's attempt ledger in {state_dir} cannot be read, so {tid}'s outbox item is "
              "unknown; nothing written, run it again", file=sys.stderr)
        return None
    return run or item


def _hold_notice(result_dir: Path, tid: str) -> Path:
    """The task's current hold line, spelt as a message about it named with its notice generation
    (0 when none can be read): the outbox withdraws it at its send unless a hold armed it."""
    try:
        record = task_hold.notice_record(result_dir, tid)
    except (OSError, ValueError):
        record = None
    return result_dir / about_task_filename(tid, (record or {}).get("gen") or 0)


def task_settled(result_dir: Path, tid: str) -> bool:
    """The task has a result, or its instance's outbox already has a record of one."""
    instance = tid[len("task-"):].split("~", 1)[0] if "~" in tid else ""
    item = item_id(tid, instance)
    root = gateway_instance.outbox_root(result_dir, instance)
    return ((result_dir / f"{tid}.txt").exists()
            or (item is not None and outbox.item_status(root, item) is not None))


# Bounded rescans for a line the drain moves mid-check (claim, hand-back, delivery).
_LINE_SCANS = 3


def _line_state(result_dir: Path, tid: str, body: str) -> str:
    """'queued' while `body` itself waits ready to send or is being sent, 'delivered' on the
    drain's receipt, 'new' when no line was ever queued, else 'unknown' (no proof)."""
    notice = _hold_notice(result_dir, tid)
    for _ in range(_LINE_SCANS):
        state = _scan_line(result_dir, notice, tid, body.strip())
        if state is not None:
            return state
    return "unknown"


def _line_items(result_dir: Path, notice: Path) -> "list[dict] | None":
    """The proactive outbox's items for the line; None when they cannot be read (no proof)."""
    try:
        return delivery_destination.lane_items(result_dir, notice.stem)
    except Exception:  # noqa: BLE001 — an unreadable outbox proves nothing
        return None


def hold_line_outcome(result_dir: Path, tid: str) -> str:
    """Where `tid`'s hold line stands, by the proactive outbox: 'delivered'; 'withdrawn' (the
    outbox withdrew it at its send, its task answered); 'undelivered' (queued, claimed, due a
    retry after a definite refusal, or parked never sent); else 'unconfirmed' (a send that left
    with no confirmed outcome, or gone with no record)."""
    notice = _hold_notice(result_dir, tid)
    items = _line_items(result_dir, notice)
    if items is None:
        return "unconfirmed"
    if any(i.get("status") == "DELIVERED" for i in items):
        return "delivered"
    if any(outbox.dispatch_unsettled(i) or i.get("reason") == "outcome-unknown"
           or i.get("prior_outcome_unknown") for i in items):
        return "unconfirmed"
    if notice.exists() or _line_claimed(result_dir, notice) or any(
            i.get("status") in ("QUEUED", "READY") for i in items):
        return "undelivered"
    parked = [str(i.get("reason") or "") for i in items if i.get("status") == "PARKED"]
    if parked and all(r.startswith(f"{WITHDRAWN}:") for r in parked):
        return "withdrawn"
    return "undelivered" if parked else "unconfirmed"


def _line_claimed(result_dir: Path, notice: Path) -> bool:
    return any(delivery_destination.claim_base(p.name) == notice.stem
               for p in result_dir.glob(f"{notice.stem}.sending.*"))


def _scan_line(result_dir: Path, notice: Path, tid: str, want: str) -> "str | None":
    """One pass in the order the drain moves a line (queued, claimed, delivered); None when
    a file vanished under it and nothing later explains where it went."""
    moved = seen = False

    def matches(path: Path) -> bool:
        nonlocal moved, seen
        # The drain's own readiness predicate: an empty or partial file is not a line.
        text = result_ready.read_ready_result(path)
        if text is None and not path.exists():
            moved = True
        else:
            seen = True
        return text == want

    if notice.exists() and matches(notice):
        return "queued"
    claims = sorted(p for p in result_dir.glob(f"{notice.stem}.sending.*")
                    if delivery_destination.claim_base(p.name) == notice.stem)
    if any(matches(p) for p in claims):
        return "queued"
    if seen and not moved:
        return "unknown"  # some other or unready file holds the line's name
    items = _line_items(result_dir, notice)
    if items is None:
        return "unknown"
    if items:
        return "delivered" if any(i.get("status") == "DELIVERED" for i in items) else "unknown"
    if moved:
        return None
    return "unknown" if task_hold.notice_marked(result_dir, tid) else "new"


def _lane_snapshot(cfg: dict, instance: str) -> "tuple[int, str, bool] | None":
    """One read of the live drain's lane: (pid, homeserver, declares the send-lock protocol hold
    and reply rely on), or None when there is no such drain: no fresh record, its publisher gone,
    the lock names another live process, or the record is not that process's own (another one
    wrote it under a reused pid). A drain from an older package lacks the protocol, and
    keepawake replaces it."""
    rec = _live_lane_record(cfg, instance)
    if rec is None:
        return None
    return (rec["pid"], delivery_destination.homeserver_of(rec["agent_id"]),
            rec.get("send_lock") == delivery_destination.SEND_LOCK_PROTOCOL)


def _live_lane_record(cfg: dict, instance: str) -> "dict | None":
    """The live drain's own fresh lane record, under the conditions _lane_snapshot names; else None."""
    state = Path(cfg.get("STATE_DIR") or _dirs.state_dir())
    rec = agent_identity.published_lane_record(state, instance)
    if rec is None or process_gone(rec["pid"]):
        return None
    holder = _lock_record(state, instance)
    if holder is not None and live_lock_holder(holder) != rec["pid"]:
        return None  # a lock names the live drain, and it is not the publisher
    if not agent_identity.owned_by(rec, rec["pid"], (holder or {}).get("acquired_at")):
        return None
    return rec


def live_identity_mismatch(cfg: dict, instance: str) -> "tuple[int, str] | None":
    """(pid, agent_id) of the live drain when the id it serves is not the AGENT_MXID install saved;
    None when they match, or when there is no saved MXID or no live drain record to compare."""
    want = saved_mxid(cfg.get("AGENT_MXID"))
    rec = _live_lane_record(cfg, instance) if want else None
    if rec is None or rec["agent_id"].lower() == want.lower():
        return None
    return rec["pid"], rec["agent_id"]


def _lane_homeserver(cfg: dict, instance: str) -> str:
    """The homeserver the live drain of `instance` published; "" when there is none, it is another
    instance's, or its publisher is not that live drain, which `hold` refuses rather than guess."""
    snap = _lane_snapshot(cfg, instance)
    return snap[1] if snap else ""


def _nothing_goes_out(cfg: dict, tid: str, outcome: str) -> bool:
    """Whether no line and no card may go out for `tid`, after printing why. A message that cannot be read may have
    been addressed to the agent, so nobody is told to close it."""
    known = owner_ask.read_only(cfg, tid)
    if known:
        print(f"{outcome}: {ONLY_READ}. Write [no-send] to {tid}.txt", file=sys.stderr)
    elif known is None:
        print(f"{outcome}: it isn't certain whether this message was addressed to you, because its task file {tid}.txt, or "
              "the earlier message it answers, can't be read now. It stays open. Read the message again, and answer it with "
              "reply if it was addressed to you", file=sys.stderr)
    return known is not False


def wait(args) -> int:
    """Say once in the item's room that it needs a step outside this run. It stays open. Exit 0 only when the room
    was told, by this call or before."""
    cfg = _installed_config()
    found = _wake_item(cfg, Path(args.result_file).expanduser())
    if found is None:
        return 2
    result_dir, task_dir, tid, _item, instance = found
    if _nothing_goes_out(cfg, tid, "nothing posted"):
        return REPLY_NOT_POSTED
    try:
        return _wait(result_dir, task_dir, tid, instance)
    except task_hold.HoldsUnavailable:  # an OSError too, but running it again can't help
        print("nothing posted: " + _without_holds(result_dir, tid, f"what was said before about {tid} can't be read on "
              "this system. Don't run wait again; it stays open, answer it with reply"), file=sys.stderr)
        return REPLY_NOT_POSTED


def _without_holds(result_dir: Path, tid: str, otherwise: str) -> str:
    """What is known of `tid` where holds can't be read; `otherwise` when nothing says it is answered or may be held."""
    try:
        settled = task_settled(result_dir, tid)
    except OSError:  # a result file that can't be read
        settled = False
    if settled:
        return f"{tid}.txt already has a reply or result"
    if task_hold.maybe_held(result_dir, tid):
        return (f"{tid} may already wait for your owner's OK, which can't be read on this system. Don't run this again, and "
                "answer it with reply only once you know what your owner said")
    return otherwise


def _wait(result_dir: Path, task_dir: Path, tid: str, instance: str) -> int:
    from . import still_open
    fields = task_fields(task_dir / f"{tid}.txt", result_dir, instance) or {}
    if not fields.get("room_id") or not still_open.is_message(fields):
        print(f"nothing posted: {tid} is no message from a room, so nobody there waits for a line; it stays open",
              file=sys.stderr)
        return REPLY_NOT_POSTED
    if still_open.is_a_line(task_dir / f"{tid}.txt", result_dir):
        answer_now(result_dir, task_dir, tid, instance, "[no-send]\n")
        print(f"nothing posted: {tid} is only another agent's line about its own work, so nobody waits for a line. The "
              "item is closed; it needs no HANDOFF. If you still need what you asked them for, write to them again",
              file=sys.stderr)
        return REPLY_NOT_POSTED
    try:
        came = still_open.say(result_dir, tid, fields, still_open.WAIT_LINE, task_hold.WAIT_TS)
    except task_hold.HoldsUnavailable:
        raise                             # an OSError too, but running it again can't help
    except (OSError, ValueError, delivery_destination.SendLockUnavailable) as e:
        print(f"NOT confirmed: the line was not queued ({diagnostics.describe(e)}); run it again", file=sys.stderr)
        return REPLY_UNCONFIRMED
    if came == still_open.CLOSED:
        print(f"nothing posted: {tid} is answered or already waits for your owner", file=sys.stderr)
        return REPLY_NOT_POSTED
    if came == still_open.REPEATED:
        print(f"nothing posted: {tid} says again, word for word, what its sender had a line back for before. It stays "
              "open; answer it with reply", file=sys.stderr)
        return REPLY_NOT_POSTED
    print(f"{'queued one line in the room' if came == still_open.QUEUED else 'its room was told before'}: {tid} stays open; answer it with "
          "reply when the work is done")
    return REPLY_POSTED


def _held_line(cfg: dict, instance: str) -> str:
    """The served held line when the setup cache wake-context reads has a usable one, else
    HOLD_NOTICE."""
    from . import runtime_text
    _register_device_secrets()
    state = Path(cfg.get("STATE_DIR") or _dirs.state_dir())
    return runtime_text.held_line(runtime_text.current_cache(state, instance)) or HOLD_NOTICE


def hold(args) -> int:
    """Park one wake item for the owner's go: queue its held line once, then mark it held."""
    cfg = _installed_config()
    found = _wake_item(cfg, Path(args.result_file).expanduser())
    if found is None:
        return 2
    result_dir, task_dir, tid, _item, instance = found
    if _nothing_goes_out(cfg, tid, "NOT held"):
        return REPLY_NOT_POSTED
    if not task_hold.available():
        print("NOT held: " + _without_holds(result_dir, tid, "holds aren't available on this system yet, and your owner was "
              "not asked. Don't run hold again; answer the item with reply and say there that it needs your owner's OK"),
              file=sys.stderr)
        return REPLY_NOT_POSTED
    proposal = sys.stdin.read(owner_ask.ASK_TEXT_MAX + 2).strip() if args.ask else ""
    if len(proposal) > owner_ask.ASK_TEXT_MAX or (args.ask and not proposal):
        print(f"error: --ask reads your recommendation and the exact proposal on stdin, 1 to "
              f"{owner_ask.ASK_TEXT_MAX} characters. For a longer one, first post it whole in your owner's DM, "
              "then give a summary and a link to that message", file=sys.stderr)
        return 2
    try:
        task_hold.prune(result_dir, task_dir)
        task_hold.settle_clock(result_dir)
        held = task_hold.read(result_dir, tid)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if task_settled(result_dir, tid):
        print(f"NOT held: {tid}.txt already has a reply or result", file=sys.stderr)
        return REPLY_NOT_POSTED
    if held is not None:
        print(f"held: {tid} was already held; nothing posted again")
        return REPLY_POSTED
    fields = task_fields(task_dir / f"{tid}.txt", result_dir, instance) or {}
    room, sender = fields.get("room_id") or "", fields.get("sender") or ""
    lines = [f"[channel: {room}]"]
    if fields.get("thread_root"):
        lines.append(f"[thread: {fields['thread_root']}]")
    prefix = "\n".join(lines) + "\n" + (f"{sender} " if valid_mxid(sender) else "")
    body = prefix + _held_line(cfg, instance) + "\n"
    snap = _lane_snapshot(cfg, instance)
    lane = snap[1] if snap else ""
    if not lane:
        print(f"NOT confirmed: can't confirm the room is deliverable yet, as no live Sparrow drain "
              f"has published its lane identity; no hold recorded and {tid} still reads "
              "task-not-picked-up", file=sys.stderr)
        return REPLY_UNCONFIRMED
    if not room or delivery_destination.drain_room(body, lane) != room:
        print(f"error: task {tid} names no s.space room Sparrow would deliver to",
              file=sys.stderr)
        return 2
    if not snap[2]:
        print(f"NOT confirmed: the running Sparrow predates the hold-line send lock, so a hold line "
              f"could not be withdrawn once answered; no hold recorded and {tid} still reads "
              f"task-not-picked-up. {restart_hint()}", file=sys.stderr)
        return REPLY_UNCONFIRMED
    refused = _ask_owner(cfg, result_dir, task_dir, tid, instance, fields, proposal)
    if refused is not None:
        return refused
    asked = task_hold.read_ask(result_dir, tid) or {}
    if asked.get("state") in owner_ask.UNCONFIRMED:
        body = prefix + (HOLD_UNCONFIRMED if owner_ask.may_stand(asked) else HOLD_LATER) + "\n"
    try:
        with delivery_destination.send_lock(result_dir):
            code = _hold_under_lock(result_dir, tid, body,
                                    lambda: _lane_snapshot(cfg, instance) == snap)
    except delivery_destination.SendLockUnavailable as e:
        print(f"NOT confirmed: the hold-line send lock was not taken ({diagnostics.describe(e)}); "
              f"no hold recorded and {tid} still reads task-not-picked-up. Run hold again",
              file=sys.stderr)
        return REPLY_UNCONFIRMED
    if code == REPLY_POSTED:
        owner_ask.read_repeated(cfg, result_dir, task_dir, tid, instance)
    return code


def _ask_owner(cfg: dict, result_dir: Path, task_dir: Path, tid: str, instance: str, fields: dict,
               proposal: str) -> "int | None":
    """None once the owner's card was sent, confirmed or not (its record says which), else hold's exit code: the
    item is never held with nobody asked."""
    from . import runtime_text
    from ...agent_actions import ActionError
    state = Path(cfg.get("STATE_DIR") or _dirs.state_dir())
    dm = runtime_text.owner_dm_room(state, instance, cfg.get("AGENT_MXID") or "")
    try:
        record = owner_ask.ensure(cfg, result_dir, tid, fields, dm, proposal)
    except owner_ask.NotAsked as e:
        sender = fields.get("sender") or ""
        answer_now(result_dir, task_dir, tid, instance, owner_ask.not_asked_line(sender, e))
        print(f"NOT held: your owner could not be asked ({e}); the asker was told and the item is closed. "
              "Do nothing more for it", file=sys.stderr)
        return REPLY_NOT_POSTED
    except (ActionError, OSError, ValueError) as e:
        if not isinstance(e, ActionError) or task_hold.read_ask(result_dir, tid) is None:
            print(f"NOT confirmed: your owner was not asked yet ({diagnostics.describe(e)}); no hold recorded. Run "
                  "hold again", file=sys.stderr)
            return REPLY_UNCONFIRMED
        if e.code == owner_ask.NO_PLACE:
            print("NOTE: no card was sent yet: your owner has as many unanswered cards from you as the server allows. "
                  "The room hears only that you can't ask right now; don't say why there. Sparrow sends this card once "
                  "there is room", file=sys.stderr)
            return None
        print(f"NOTE: whether your owner got the card is unknown ({diagnostics.describe(e)}). The room is told so, and "
              "Sparrow sends the same card again, never a second one", file=sys.stderr)
        return None
    if record["state"] == "unknown":
        print(f"NOTE: a card may stand under {record['operation_id']} that could not be matched to this proposal. "
              "The room is told so and no other card is sent; your owner is told in their DM", file=sys.stderr)
    return None


def approved(args) -> int:
    """Spend the owner's approval of an item, read once more: 0 for the one caller that may act on it now."""
    from ...agent_actions import ActionError
    cfg = _installed_config()
    found = _wake_item(cfg, Path(args.result_file).expanduser())
    if found is None:
        return 2
    result_dir, task_dir, tid, _item, instance = found
    try:
        record = owner_ask.use(cfg, result_dir, task_dir, tid, instance)
    except (ActionError, owner_ask.NotAsked, OSError, ValueError) as e:
        print(f"NOT confirmed: the approval could not be read ({diagnostics.describe(e)}); do nothing, run it "
              "again later", file=sys.stderr)
        return REPLY_UNCONFIRMED
    if not record.get("spent"):
        print(f"NOT approved: {tid} is {record['state']}; do nothing for it"
              + (" again" if record["state"] == "used" else ""), file=sys.stderr)
        return REPLY_NOT_POSTED
    print(f"approved: do exactly this now, once, and nothing else:\n{record['prompt']}")
    return REPLY_POSTED


def answer_now(result_dir: Path, task_dir: Path, tid: str, instance: str, body: str) -> bool:
    """End an open item with `body` through reply's own commit; False when it already has an answer."""
    item = item_id(tid, instance)
    if item is None or not (task_dir / f"{tid}.txt").exists():
        return False
    root = gateway_instance.outbox_root(result_dir, instance)
    item = outbox.effective_item_id(root, item, body.startswith("[no-send]"))
    with delivery_destination.send_lock(result_dir):
        committed, _where = _commit_answer_locked(result_dir, task_dir, tid, root, item,
                                                  result_dir / f"{tid}.txt", body)
    _release_quietly(result_dir, tid)
    return committed


def _hold_under_lock(result_dir: Path, tid: str, body: str, lane_unchanged) -> int:
    """hold's commit, run under the send lock that reply's commit and the drain's send also take:
    no answer can land between its settled check and the line's publication, and no drain sends
    the line before the commit ends. `lane_unchanged()` re-reads the drain the checks before the
    lock were made against, and a commit needs it still true. The drain sends only the generation
    a hold armed, so a refused commit leaves a line no drain sends; the next hold queues a new one."""
    try:
        if task_settled(result_dir, tid):
            print(f"NOT held: {tid}.txt already has a reply or result", file=sys.stderr)
            return REPLY_NOT_POSTED
        if task_hold.read(result_dir, tid) is not None:
            print(f"held: {tid} was already held; nothing posted again")
            return REPLY_POSTED
        record = task_hold.notice_record(result_dir, tid)
        if record is not None and record["gen"] is not None and record["armed"] \
                and hold_line_outcome(result_dir, tid) == "withdrawn":
            # Armed by a hold whose marker never landed, and withdrawn for it: the next line replaces it.
            task_hold.disarm_notice(result_dir, tid, record["token"])
            record = {**record, "armed": False}
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    unarmed = record is not None and record["gen"] is not None and not record["armed"]
    try:
        line = "new" if unarmed else _line_state(result_dir, tid, body)
        if line == "unknown":
            print(f"NOT confirmed: the hold line for {tid} was queued before and nothing proves "
                  "it was delivered; it is not queued again and the task still reads "
                  "task-not-picked-up", file=sys.stderr)
            return REPLY_UNCONFIRMED
        if not lane_unchanged():
            return _drain_changed(tid)
        owner = None
        if unarmed:
            owner = task_hold.advance_notice(result_dir, tid, record["token"])[0]
        elif line == "new":
            owner = task_hold.mark_notice(result_dir, tid)
        if owner is not None:
            _publish_once(_hold_notice(result_dir, tid), body)
        # A hold stands only on a line proven queued or delivered, whoever queued it.
        if _line_state(result_dir, tid, body) not in ("queued", "delivered"):
            print(f"NOT confirmed: the hold line for {tid} is not proven queued; the task "
                  "still reads task-not-picked-up", file=sys.stderr)
            return REPLY_UNCONFIRMED
        if not lane_unchanged():
            return _drain_changed(tid, "; its line is never sent, since no hold armed it")
        if owner is not None:
            task_hold.arm_notice(result_dir, tid, owner)
        token = task_hold.place(result_dir, tid, task_hold.OWNER_GO)
    except (OSError, ValueError) as e:
        print(f"NOT confirmed: the hold was not recorded ({e}); the task still reads "
              "task-not-picked-up. Run hold again; its line is sent only once a hold stands",
              file=sys.stderr)
        return REPLY_UNCONFIRMED
    if token is None:
        if task_hold.read(result_dir, tid) is not None:
            print(f"held: {tid} was already held; nothing posted again")
            return REPLY_POSTED
        print(f"NOT confirmed: an unreadable hold marker for {tid} is in the way; the task "
              "still reads task-not-picked-up", file=sys.stderr)
        return REPLY_UNCONFIRMED
    if task_settled(result_dir, tid):
        _note_withdrawal(tid, _line_report(result_dir, tid))
        _release_quietly(result_dir, tid, token)
        print(f"NOT held: {tid} was answered meanwhile", file=sys.stderr)
        return REPLY_NOT_POSTED
    print(f"held: {tid} waits for your owner, who was asked with one card in their DM; Sparrow posts the one "
          "notice. Send no card yourself: the owner's checked answer comes back as owner_approved")
    return REPLY_POSTED


def _drain_changed(tid: str, line_note: str = "") -> int:
    print(f"NOT confirmed: the Sparrow drain changed while hold ran{line_note}; no hold recorded "
          f"and {tid} still reads task-not-picked-up. Run hold again", file=sys.stderr)
    return REPLY_UNCONFIRMED


# What reply reports of the hold line once its answer is queued; "none" says nothing.
WITHDRAW_NOTES = {
    "withdrawn": "the hold line of {tid} will not post: the drain withdraws it now that the task "
                 "is answered",
    "posted": "the hold line of {tid} was already posted before this answer",
    "unsent": "the hold line of {tid} was parked unsent; it will not post",
    "unconfirmed": "the hold line of {tid} left the queue before this answer with an unconfirmed "
                   "outcome (the room may already show it); it will not be sent again",
}


def _line_report(result_dir: Path, tid: str) -> str:
    """Where `tid`'s hold line stands for reply's report, read under the send lock once the answer
    is queued: no send of it can start or be under way, so the outbox's state is its outcome."""
    if not task_hold.notice_marked(result_dir, tid):
        return "none"
    outcome = hold_line_outcome(result_dir, tid)
    if outcome == "delivered":
        return "posted"
    if outcome == "unconfirmed":
        return "unconfirmed"
    notice = _hold_notice(result_dir, tid)
    pending = notice.exists() or _line_claimed(result_dir, notice) or any(
        i.get("status") in ("QUEUED", "READY") for i in _line_items(result_dir, notice) or [])
    return "withdrawn" if outcome == "withdrawn" or pending else "unsent"


def _commit_answer_locked(result_dir: Path, task_dir: Path, tid: str, root: Path, item: str,
                          result_file: Path, body: str,
                          labels: "dict | None" = None) -> "tuple[bool, str]":
    """reply's commit under the send lock: claim the task and queue the answer, which withdraws
    its hold line at the outbox's dispatch-time recheck. A failed publication releases the claim
    and raises OSError, so a retry finds the task, and its line, as they were."""
    _prune_claims(result_dir, task_dir)
    if not _claim(result_dir, tid):
        return False, "none"
    if outbox.item_status(root, item) is not None:
        return False, "none"
    if result_file.exists():
        return False, _line_report(result_dir, tid)
    try:
        # Before the result: the drain that reads the result finds its labels with it.
        result_labels.write(result_file, labels or {}, body)
        committed = _publish_once(result_file, body)
    except BaseException:
        with contextlib.suppress(OSError):
            (_claims_dir(result_dir) / tid).unlink(missing_ok=True)
        raise
    # False: another result holds the name, so the task is answered either way.
    return committed, _line_report(result_dir, tid)


def _note_withdrawal(tid: str, where: str) -> None:
    if where in WITHDRAW_NOTES:
        print("note: " + WITHDRAW_NOTES[where].format(tid=tid), file=sys.stderr)


def _release_quietly(result_dir: Path, tid: str, token: "str | None" = None) -> None:
    """Release a hold once the task is answered, never failing the command over it."""
    try:
        task_hold.release(result_dir, tid, token)
    except (OSError, ValueError) as e:
        # A hold left behind is harmless: health ignores holds on answered tasks.
        print(f"note: could not release the hold on {tid} ({e}); it reads as answered",
              file=sys.stderr)


def reply(args) -> int:
    return _answer(args, _read_body, silent=False)


def _no_reply_body(args) -> "tuple[str | None, str]":
    reason = " ".join((args.reason or "").split())
    if len(reason) > NO_REPLY_REASON_MAX:
        return None, f"reason over {NO_REPLY_REASON_MAX} characters"
    return "[no-send]" + (f" {reason}" if reason else "") + "\n", ""


def no_reply(args) -> int:
    return _answer(args, _no_reply_body, silent=True)


def _answer_labels(args, silent: bool) -> dict:
    """The Activity title, outcome and parent, each cut to fit or dropped with a warning; a
    no-reply's outcome defaults to its reason."""
    outcome = getattr(args, "outcome", None)
    if silent and not result_labels.clean(outcome):
        outcome = result_labels.fit(getattr(args, "reason", None), result_labels.OUTCOME_MAX)
    labels, notes = result_labels.check(getattr(args, "title", None), outcome,
                                        getattr(args, "parent", None))
    for note in notes:
        print(f"warning: {note}", file=sys.stderr)
    return labels


def _answer(args, read_body, silent: bool) -> int:
    cfg = _installed_config()
    result_file = Path(args.result_file).expanduser()
    found = _wake_item(cfg, result_file)
    if found is None:
        return 2
    result_dir, task_dir, tid, item, instance = found
    if not (math.isfinite(args.wait) and 0 <= args.wait <= REPLY_WAIT_MAX_S):
        print(f"error: --wait must be 0 to {REPLY_WAIT_MAX_S:g} seconds", file=sys.stderr)
        return 2
    body, why = read_body(args)
    if body is None:
        print(f"error: {why}", file=sys.stderr)
        return 2
    if not silent:
        body, waits = owner_ask.request(cfg, result_dir, task_dir, tid, instance, body)
        if waits:
            print(f"held: {tid} waits for your owner's card; the asker was told. Do nothing more for it")
            return REPLY_POSTED
    labels = _answer_labels(args, silent)
    item = _delivered_item(cfg, tid, instance, item)
    if item is None:
        return 2
    done = "settled" if silent else "posted"
    root = gateway_instance.outbox_root(result_dir, instance)
    item = outbox.effective_item_id(root, item, silent or bool(getattr(args, "no_send", False)))
    # One transaction with hold's commit and the drain's send: the answer is queued under the send
    # lock, so the hold line is sent before it or withdrawn at its send, never after it.
    try:
        with delivery_destination.send_lock(result_dir):
            committed, where = _commit_answer_locked(result_dir, task_dir, tid, root, item,
                                                     result_file, body, labels)
    except OSError as e:  # SendLockUnavailable included: every step taken was undone
        print(f"error: the answer was not committed ({diagnostics.describe(e)}); nothing "
              f"written and its hold line left as it was, run {'no-reply' if silent else 'reply'} "
              "again", file=sys.stderr)
        return 2
    _note_withdrawal(tid, where)
    if not committed:
        print(f"NOT {done}: {result_file.name} already has a reply or result; nothing written",
              file=sys.stderr)
        return REPLY_NOT_POSTED
    _release_quietly(result_dir, tid)  # the answer ends any hold
    if getattr(args, "no_send", False):
        print(f"closed: {result_file.name}, nothing posted")
        return REPLY_POSTED
    deadline = time.monotonic() + args.wait
    while True:
        record = outbox.read_item(root, item) or {}
        status = record.get("status")
        if status == "DELIVERED":
            print(f"settled: {result_file.name}, nothing posted (closed with the s.space gateway)"
                  if silent else f"posted: {result_file.name} (accepted by the s.space gateway)")
            return REPLY_POSTED
        if status == "PARKED":
            print(f"NOT {done}: Sparrow gave up on {result_file.name}: "
                  f"{record.get('reason') or 'no reason given'}", file=sys.stderr)
            return REPLY_NOT_POSTED
        if not result_file.exists() and outbox.item_status(root, item) != "DELIVERED":
            print(f"NOT {done}: Sparrow withheld {result_file.name} (held for review or "
                  f"quarantined in {result_dir / 'undelivered'})", file=sys.stderr)
            return REPLY_NOT_POSTED
        if time.monotonic() >= deadline:
            _, detail = check_sparrow(Path(cfg.get("STATE_DIR") or _dirs.state_dir()),
                                      instance=cfg.get("GATEWAY_INSTANCE"))
            print(f"NOT confirmed after {args.wait:g}s: {result_file.name} is queued and Sparrow "
                  f"will keep trying; do not report it as {done}. "
                  f"Sparrow: {detail}",
                  file=sys.stderr)
            return REPLY_UNCONFIRMED
        time.sleep(0.25)


def _register_device_secrets() -> None:
    """Withhold every credential candidate this host could hand Sparrow (the process env and the
    device file, each on its own): whichever one precedence picks, the others stay withheld."""
    gateway_credential_io.register_candidates(
        dict(os.environ, AG2_DEVICE_ENV=str(device_env_path())), diagnostics.REGISTRY)


SET_TOKEN_REFUSED = 2


def shown_agent(value: str) -> str:
    """An agent id read from a file or an option, for a message: the id when it is one, else only
    what it is, since a token pasted into that line would otherwise be printed."""
    return value if valid_mxid(value) else "something that is not an agent id"


def _named_agents(device_env: Path, env_text: str) -> "tuple[list[tuple[str, str]], str]":
    """(where, agent id) for each agent the install config or relay.env text names, and a refusal
    reason when the install config exists but cannot be read: it may be all that names the listener."""
    cfg = config_path()
    text, why = bounded_file_read.read_regular(str(cfg))
    if why:
        return [], f"cannot read {cfg} ({why}) to check which agent it names"
    named = []
    mxid = parse_config(text or "").get("AGENT_MXID", "").strip()
    if mxid:
        named.append((str(cfg), mxid))
    pairs = gateway_credential_sources.parse_env_pairs(env_text)
    named += [(str(device_env), v.strip()) for k, v in pairs if k in agent_identity.ENV_KEYS and v.strip()]
    return named, ""


def _set_token_target(device_env: Path, agent: str, replace: bool) -> "tuple[str, list, str]":
    """relay.env's current text, the other agents named and a refusal message ('' when it may be written)."""
    if device_env.is_symlink() or (device_env.exists() and not device_env.is_file()):
        return "", [], f"{device_env} is not a regular file; nothing was written"
    old, why = gateway_credential_io.read_file(str(device_env))
    if why:
        return "", [], f"cannot read {device_env} ({why}); nothing was written"
    if not agent:
        return old or "", [], ""
    named, why = _named_agents(device_env, old or "")
    if why:
        return "", [], f"{why}; nothing was written"
    other = [(where, a) for where, a in named if a.lower() != agent.lower()]
    if other and not replace:
        return "", other, (f"{other[0][0]} names {shown_agent(other[0][1])}, not {shown_agent(agent)}; nothing was written. A listener "
                           "for that agent may use this token file: pass --replace to give it to this agent")
    return old or "", other, ""


def set_token(args) -> int:
    """Save the relay token piped on stdin (asked for without echo on a terminal) as relay.env's
    REMOTE_TASK_TOKEN: 0600, through a temp file and a rename, other lines kept; the value is never printed."""
    from ... import connect_common
    device_env = device_env_path()
    agent = (args.agent or "").strip()
    if agent and not valid_mxid(agent):
        print("error: --agent is not an MXID (@name:server)", file=sys.stderr)
        return SET_TOKEN_REFUSED
    _old, _other, why = _set_token_target(device_env, agent, args.replace)
    if why:
        print(f"error: {why}", file=sys.stderr)
        return SET_TOKEN_REFUSED
    token, problem = connect_common.read_token(sys.stdin)
    if problem:
        print(f"error: {problem}; nothing was written", file=sys.stderr)
        return SET_TOKEN_REFUSED
    # The file or the config may have changed while stdin was read: check both again at the write.
    old, other, why = _set_token_target(device_env, agent, args.replace)
    if why:
        print(f"error: {why}", file=sys.stderr)
        return SET_TOKEN_REFUSED
    device_env.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        gateway_credential_sources.write_relay_token(
            str(device_env), old, relay_url=token["relay_url"], bearer=token["bearer"])
    except OSError as e:
        print(f"error: the relay token was not saved in {device_env} ({type(e).__name__}); the file is as it was",
              file=sys.stderr)
        return SET_TOKEN_REFUSED
    print(f"saved: the relay token in {device_env} (mode 600). A running Sparrow takes it over by itself, "
          f"within about {AUTH_RECHECK_SECONDS} seconds after the server refuses the old one, unless the new token names another gateway "
          f"address (then restart it). If none is running: "
          f"{command_line(HOOK_ID, 'keepalive', 'keepawake')}")
    for where, a in other:
        print(f"NOTE: {where} still names {shown_agent(a)}; run {HOOK_ID} install --mxid {agent} "
              "to move the listener")
    return 0


def _token_file_problem(mxid: str) -> str:
    """Why the token file cannot serve `mxid`, from its mode and its key names only; '' when it can."""
    path = device_env_path()
    try:
        st = path.lstat()
    except OSError:
        return f"{path} does not exist"
    if not stat.S_ISREG(st.st_mode):
        return f"{path} is not a regular file"
    if st.st_mode & 0o077:
        return f"{path} is not mode 600"
    text, why = gateway_credential_io.read_file(str(path))
    if why:
        return f"{path} cannot be read ({why})"
    pairs = gateway_credential_sources.parse_env_pairs(text or "")
    if not gateway_credential_sources.token_file_token(text or "").strip():
        return f"{path} holds no relay token"
    other = [v.strip() for k, v in pairs if k in agent_identity.ENV_KEYS and v.strip()
             and v.strip().lower() != mxid.lower()]
    return f"{path} names {shown_agent(other[0])}, not {shown_agent(mxid)}" if other else ""


def _hook_facts(registered: "dict | None", staged_text: str) -> None:
    if registered is not None and definition_matches(registered, json.loads(staged_text or "{}")):
        print(f"hook {hook_id()}: already registered, with this definition ({definition_path()})")
        return
    print(f"hook {hook_id()}: not registered with this definition yet. The host runs the script "
          f"every {json.loads(staged_text)['poll_interval_secs']} seconds. The script reads the task "
          "folder the listener fills, makes no network call, and prints the messages not yet woken "
          "for; the host then starts the agent with the prompt in the definition. The definition, "
          "as the hooks tool takes it:")
    print(staged_text, end="")


def _keepalive_facts(cfg: dict) -> None:
    from . import keepalive
    last = keepalive.last_keepawake(keepalive.log_path(cfg))
    if last is not None:
        print(f"scheduled task {keepalive.task_name()}: has run (last {keepalive._utc(last)})")
        return
    print(f"scheduled task {keepalive.task_name()}: no run is logged yet. It is a command every "
          f"{keepalive.INTERVAL_MIN} minutes that restarts the listener only if it is down and adds "
          "one line to a log; it posts nothing. Name, interval, the exact command and the run's instruction:")
    print(f"  name: {keepalive.task_name()}\n  every: {keepalive.INTERVAL_MIN} minutes\n"
          f"  command: {keepalive.scheduled_command(cfg)}\n  instruction: {keepalive.TASK_RULE}")


def setup(args) -> int:
    """Everything a shell can do for a first setup, safe to repeat: the token file is checked (not
    read out), the result dir made, install run, the listener started. Facts follow, with the hook
    and scheduled-task definitions in full; only the agent's own tools can register those."""
    if not valid_mxid(args.mxid):
        print("error: --mxid is not an MXID like @my-agent:ag2.space", file=sys.stderr)
        return 2
    problem = _token_file_problem(args.mxid)
    if problem:
        print(f"error: {problem}; nothing was changed. set-token saves the relay token, read from "
              f"stdin: {command_line(HOOK_ID, 'set-token', '--agent', args.mxid)}", file=sys.stderr)
        return 2
    _task, result_dir, state_dir = _install_dirs(args)
    print(f"setup for {args.mxid}" + (f" (instance {instance()})" if instance() else ""))
    print(f"token file: {device_env_path()} (mode 600, holds a relay token; not shown)")
    result_dir.mkdir(parents=True, exist_ok=True)
    print(f"result folder: {result_dir}")
    _MUTE_REQUIRED["on"] = True
    try:
        rc = install(args)
    finally:
        _MUTE_REQUIRED["on"] = False
    try:
        cfg = read_config(config_path())
    except OSError:
        print(f"setup: install did not finish (exit {rc}); the install config is not there")
        return rc or 1
    code, detail = check_sparrow(state_dir, instance=cfg.get("GATEWAY_INSTANCE"))
    print(f"listener: {detail}" if code == SPARROW_OK else
          "listener: not running, or not connected yet; verify says which")
    from . import hook_fetch
    print("hook fetch: " + ("on (HOOK_FETCH=1): each hook run polls the relay once itself when no "
                            "listener is serving" if hook_fetch.enabled(cfg) else "off"))
    staged = staged_definition_path()
    try:
        _hook_facts(registered_definition(), staged.read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError):
        print(f"hook {hook_id()}: no definition was staged (install exit {rc})")
    _keepalive_facts(cfg)
    verify_cmd = command_line(cfg.get("REPLY_COMMAND") or HOOK_ID, "verify", "--wait", "60")
    print(f"{verify_cmd} waits up to 60 seconds for the hook's first run, then says ready or "
          "names what is missing.")
    print(f"If the owner later asks to check the wake-up, that is {verify_cmd}. To finish the setup, "
          "it is registering again what the host declined, from the definitions above (running "
          f"setup again prints them), then {verify_cmd}.")
    return rc


def wake_context(_args) -> int:
    from . import runtime_text
    _register_device_secrets()
    cfg = _installed_config()
    values = {"<AGENT_MXID>": cfg.get("AGENT_MXID") or "<AGENT_MXID>",
              "<REPLY_COMMAND>": command_line(cfg.get("REPLY_COMMAND") or find_reply_command()
                                              or REPLY_COMMAND),
              "<ACTIVITY_FILE>": cfg.get("ACTIVITY_FILE")
              or str(_home() / ".muse" / "last_active")}
    state = Path(cfg.get("STATE_DIR") or _dirs.state_dir())
    instance = (cfg["GATEWAY_INSTANCE"] if "GATEWAY_INSTANCE" in cfg
                else os.environ.get("GATEWAY_INSTANCE") or "").strip()
    text, source = runtime_text.wake_context(
        runtime_text.current_cache(state, instance), values,
        runtime_text.owner_dm_room(state, instance, cfg.get("AGENT_MXID") or ""))
    print(text, end="")
    print(f"wake-context: {source}", file=sys.stderr)
    return 0


def _keepalive(args) -> int:
    from . import keepalive
    return keepalive.main(args)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ag2-sparrow-hatch",
                                 description="Meta Hatch adapter for ag2-sparrow.")
    instance_help = ("the named install to act on, for a second listener on this host (default: the "
                     "primary install; install alone reads GATEWAY_INSTANCE from the environment)")
    ap.add_argument("--instance", help=instance_help)
    named = argparse.ArgumentParser(add_help=False)
    # SUPPRESS: a subcommand without --instance keeps the one given before it.
    named.add_argument("--instance", default=argparse.SUPPRESS, help=instance_help)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, **kw) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[named], **kw)

    p = argparse.ArgumentParser(add_help=False)  # the options install and setup share
    p.add_argument("--task-dir", help="Sparrow's task dir (default: as ag2-sparrow resolves it; "
                   "a named instance's is ~/.ag2-sparrow/instances/<name>/task_dir)")
    p.add_argument("--result-dir", help="Sparrow's result dir (default: as ag2-sparrow resolves it; "
                   "a named instance's is ~/.ag2-sparrow/instances/<name>/result_dir)")
    p.add_argument("--state-dir", help="Sparrow's state dir (default: as ag2-sparrow resolves it; "
                   "a named instance's is ~/.ag2-sparrow/instances/<name>/state)")
    p.add_argument("--activity-file", help="activity marker (default: ~/.muse/last_active)")
    p.add_argument("--gateway-instance", help="the primary install's GATEWAY_INSTANCE; with "
                   "--instance it must equal it (default: from the environment, as ag2-sparrow reads it)")
    p.add_argument("--force", action="store_true", help="replace a locally modified hook script, "
                   "ag2-sparrow.service, or keepalive tasks install did not write")
    p.add_argument("--no-service", action="store_true", help="do not set up the ag2-sparrow "
                   "systemd user service; the agent's keepawake task still restarts Sparrow")
    p.add_argument("--no-keepalive", action="store_true", help="do not schedule the keepalive "
                   "task")
    p.add_argument("--no-start", action="store_true", help="do not start, replace or check "
                   "Sparrow now; the agent's keepawake task starts it on its next run")
    p.add_argument("--cron-dir", help="where Hatch reads scheduled tasks (default: "
                   "~/workspace/cron.d/minutely)")
    p.add_argument("--keepalive-log", help="the keepalive log (default: "
                   "~/keepalive-probe.log)")
    p.add_argument("--wheel", help="the ag2-sparrow wheel this install came from, kept under the "
                   "home directory; with --wheel-sha256 the scheduled keepalive reinstalls it "
                   "when the listener's command is gone")
    p.add_argument("--wheel-sha256", help="the released sha256 of --wheel; install refuses a "
                   "wheel that does not match, and so does the keepalive's reinstall")
    p.add_argument("--hook-fetch", action=argparse.BooleanOptionalAction, default=None,
                   help="prototype: the hook itself fetches tasks from the relay when no Sparrow "
                   "is running (default: as the config already says, else off)")
    for name, func, text in (
            ("install", install, "install the Hatch hook script, definition and config"),
            ("setup", setup, "a first setup in one command: check the token file, make the result "
             "folder, install, start the listener; prints what the agent's own tools still register")):
        q = sub.add_parser(name, parents=[named, p], help=text)
        q.add_argument("--mxid", required=True, help="the agent's s.space MXID")
        q.set_defaults(func=func)
    u = add("uninstall", help="remove what install set up")
    u.add_argument("--service", action="store_true", help="stop, disable and remove the "
                   "ag2-sparrow user service")
    u.add_argument("--keepalive", action="store_true", help="remove the keepalive tasks install "
                   "wrote (the keepalive log is kept)")
    u.set_defaults(func=uninstall)
    k = add("keepalive", help="what the keepalive task and Sparrow run")
    k.add_argument("action", choices=("keepawake", "health", "status", "report"),
                   help="keepawake: restart Sparrow if it is down and append a line to the log; "
                   "health: print Sparrow's health row (JSON); status: print the state, writing "
                   "nothing; report: list the log's gaps and restarts")
    k.add_argument("--log", help="the keepalive log (default: as install recorded it, else "
                   "~/keepalive-probe.log)")
    from . import keepalive
    k.add_argument("--gap-minutes", type=float, default=keepalive.GAP_MINUTES,
                   help=f"report: a gap longer than this is a stop (default "
                   f"{keepalive.GAP_MINUTES})")
    k.set_defaults(func=_keepalive)
    v = add("verify", help="check the installed hook")
    v.add_argument("--wait", type=float, default=0, help="wait up to this many seconds for the hook's "
                   f"first run (checked every {WAIT_POLL_S} s), then say ready or what is missing")
    v.set_defaults(func=verify)
    s = add("sparrow", help=f"check that Sparrow is running (exit {SPARROW_DOWN}) "
                       f"and connected (exit {SPARROW_NOT_CONNECTED})")
    s.add_argument("--state-dir", help="Sparrow's state dir (default: as ag2-sparrow resolves it)")
    s.add_argument("--gateway-instance", help="Sparrow's GATEWAY_INSTANCE (default: from the "
                   "environment)")
    s.set_defaults(func=sparrow)
    r = add("reply", help=f"answer one wake item: write its result_file and wait until "
                       f"Sparrow posted it (exit {REPLY_POSTED} posted, {REPLY_NOT_POSTED} not "
                       f"posted, {REPLY_UNCONFIRMED} queued but not confirmed)")
    r.add_argument("result_file", help="the item's result_file from the wake payload")
    # Accepted and ignored, so a worker still on an older prompt is not refused.
    r.add_argument("--answering", help=argparse.SUPPRESS)
    r.add_argument("--body", help="the reply text (default: read from stdin)")
    r.add_argument("--no-send", action="store_true", help="close the item without posting")
    r.add_argument("--title", help=f"the Activity title: what the task is, imperative, one line, at most "
                   f"{result_labels.TITLE_MAX} characters (longer is cut to fit, with a warning)")
    r.add_argument("--outcome", help=f"the Activity outcome: what came of it, past tense, one "
                   f"line, at most {result_labels.OUTCOME_ASK} characters, visible to the owner only")
    r.add_argument("--parent", help="the task_id of one of your recent_tasks this request continues "
                   "(same piece of work, outside a thread), so Activity groups them; leave it out if unsure")
    r.add_argument("--wait", type=float, default=REPLY_WAIT_S,
                   help=f"seconds to wait for Sparrow to confirm (default {REPLY_WAIT_S:g})")
    r.set_defaults(func=reply)
    n = add("no-reply", help=f"end one wake item with nothing posted and wait until "
                       f"Sparrow settled it (exit {REPLY_POSTED} settled, {REPLY_NOT_POSTED} not "
                       f"settled, {REPLY_UNCONFIRMED} queued but not confirmed)")
    n.add_argument("result_file", help="the item's result_file from the wake payload")
    n.add_argument("--reason", help="why nothing is posted, kept with the result (one line); with "
                   "no --outcome, the reason becomes the Activity outcome, visible to the owner only")
    n.add_argument("--title", help=f"the Activity title: what the task is, imperative, one line, at most "
                   f"{result_labels.TITLE_MAX} characters (longer is cut to fit, with a warning)")
    n.add_argument("--outcome", help=f"the Activity outcome, past tense, one line, at most "
                   f"{result_labels.OUTCOME_ASK} characters, visible to the owner only (default: --reason)")
    n.add_argument("--parent", help="the task_id of one of your recent_tasks this request continues "
                   "(same piece of work, outside a thread), so Activity groups them; leave it out if unsure")
    n.add_argument("--wait", type=float, default=REPLY_WAIT_S,
                   help=f"seconds to wait for Sparrow to confirm (default {REPLY_WAIT_S:g})")
    n.set_defaults(func=no_reply)
    h = add("hold", help="park one wake item for your owner's go: ask your owner with one question card in "
                       "their DM, mark the item held and post one line saying so in its room, once")
    h.add_argument("result_file", help="the item's result_file from the wake payload")
    h.add_argument("--ask", action="store_true", help="read the card's words on stdin: your recommendation, then "
                   f"exactly what you would do or post (at most {owner_ask.ASK_TEXT_MAX} characters)")
    h.set_defaults(func=hold)
    w = add("wait", help="before handing an item to your main session: say once in its room that it needs another "
                         "step; the item stays open and your owner is not asked")
    w.add_argument("result_file", help="the item's result_file from the wake payload")
    w.set_defaults(func=wait)
    ok = add("approved", help=f"right before acting on an item with owner_approved: read the owner's answer once "
                              f"more and use it up (exit {REPLY_POSTED} go, {REPLY_NOT_POSTED} no go, "
                              f"{REPLY_UNCONFIRMED} could not be read)")
    ok.add_argument("result_file", help="the result_file owner_approved names")
    ok.set_defaults(func=approved)
    w = add("wake-context", help="print the prompt and worker note a woken worker "
                       "follows (the backend's served copy when valid, else the built-in one)")
    w.set_defaults(func=wake_context)
    t = sub.add_parser("set-token", help="save the agent's relay token, read from stdin (asked for without "
                       "echo on a terminal), as REMOTE_TASK_TOKEN in Sparrow's relay.env (mode 600); the "
                       "file's other lines are kept and the token is never printed")
    t.add_argument("--agent", help="the agent's MXID: refuse when the install config or relay.env names "
                   "another agent")
    t.add_argument("--replace", action="store_true", help="with --agent: write even when another agent is named")
    t.set_defaults(func=set_token)
    args = ap.parse_args(argv)
    gateway = getattr(args, "gateway_instance", None) if args.cmd in ("install", "setup") else None
    gateway = gateway.strip() if gateway is not None else None
    if args.instance is not None:
        name = args.instance.strip()
        if gateway is not None and gateway != name:
            print(f"error: --instance {name!r} and --gateway-instance {gateway!r} differ; a named "
                  "install's GATEWAY_INSTANCE is its name", file=sys.stderr)
            return 2
    elif gateway is not None:
        name = ""  # --gateway-instance alone sets the primary install's, as it always has
    elif args.cmd in ("install", "setup"):
        # Only install and setup reads the environment; every command it writes passes --instance.
        name = (os.environ.get("GATEWAY_INSTANCE") or "").strip()
    else:
        name = ""
    gateway = name if gateway is None else gateway
    if name and not INSTANCE_RE.fullmatch(name):
        print(f"error: {instance_problem(name)}", file=sys.stderr)
        return 2
    # A primary already carrying this GATEWAY_INSTANCE keeps it under the bridge's rule alone.
    resolved = resolve_instance(name)
    if instance_problem(resolved):
        print(f"error: {instance_problem(resolved)}", file=sys.stderr)
        return 2
    set_instance(resolved)
    _INSTANCE["gateway"] = gateway
    if config_override_problem():
        print(f"error: {config_override_problem()}", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
