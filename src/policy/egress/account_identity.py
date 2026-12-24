#!/usr/bin/env python3
"""Whether an outgoing text tells someone other than the owner which account this install is signed in to.

The values are exact ones this install knows, read when asked: the email address of the signed-in and the
saved accounts (Claude, Codex, Antigravity), the part before its @ when long enough to name a person, and an
organisation's name when it is not one ordinary word. They are never logged, stored or put into a reason.

An address alone is not a hit: the owner's address is also his public contact and may sign his commits. It
is one when the text beside it names an account, login, plan or usage, when the sender asked for an address
or an account, or when the message is little more than the address. A plan name or a usage number is not
checked. Attached text files are read too; images, PDFs, office files and archives are not.

Who is not the owner is the caller's to say from the task's headers and the room (`reader_is_owner`), never
from the message. Standard library only, plus the account readers present in this copy.
"""
from __future__ import annotations

import html
import importlib.util
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import NamedTuple

try:
    from .result_markers import parse_markers
except ImportError:
    from result_markers import parse_markers

ACCOUNT_DETAIL = "account detail"
FIXED_LINE = "I can't share account details here."
REFUSAL = ("this message tells someone other than your owner which account you are signed in to (its email, "
           "name or organisation), in the text or an attached file. Nobody else's permission changes that. "
           "Answer without it; what your owner asked for themselves goes to their own DM")
FILE_MAX = 1 << 20
# "chi", "alex", "maria": five letters and fewer are ordinary first names; six on, a local part tells a person.
LOCAL_MIN = 6
_MAILBOX = frozenset("accounts admin billing contact developer hello noreply office support".split())
_ADDRESS = re.compile(r"[^@\s,;<>()]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+")
_ACCOUNT = re.compile(r"\baccounts?\b|\bsign(?:ed|s)?[ -]?in\b|\blog(?:ged|s)?[ -]?in\b|\bsubscriptions?\b|\bplan\b"
                      r"|\busage\b|\bquota\b|账号|账户|帐号|帐户|登录|登陆|套餐|订阅|额度|用量", re.I)
_ASKED = re.compile(_ACCOUNT.pattern + r"|\be-?mails?\b|\baddress\b|邮箱|地址", re.I)
# A commit's author is public with the commit.
_GIT = re.compile(r"\bcommit(?:s|ted|ter)?\b|\bauthor(?:ed)?\b|-by\s*:|\bgit\b", re.I)
NEAR, NAME_NEAR, BARE_MAX = 120, 60, 40
# One character, or a spelling of @ or "." with what stands around it.
_OPEN, _CLOSE = r"\s*[(\[{<_-]\s*", r"\s*[)\]}>_-]\s*"
_PIECE = re.compile(r"(?P<at>%40|{o}at{c}|(?<=\w)\s+at\s+(?=\w))|(?P<dot>%2e|{o}dot{c}|(?<=\w)\s+dot\s+(?=\w))|."
                    .format(o=_OPEN, c=_CLOSE), re.I | re.S)


class Known(NamedTuple):
    addresses: tuple = ()
    names: tuple = ()


# Cyrillic and Greek letters that look like Latin ones.
_LOOKALIKE = str.maketrans("аеорсухіјѕԁһкмтνοαρικτ", "aeopcyxijsdhkmtvoapikt")


def _plain(text: str) -> str:
    """`text` with entities, look-alike letters and case folded and the characters nobody sees removed."""
    folded = unicodedata.normalize("NFKC", html.unescape(text)).casefold().translate(_LOOKALIKE)
    return "".join(c for c in folded if unicodedata.category(c) != "Cf")


def _squeezed(plain: str) -> "tuple[str, list]":
    """(`plain` without spaces and markdown marks, "at" and "dot" as @ and ".", where each character stood)."""
    out, at = [], []
    for m in _PIECE.finditer(plain):
        c = "@" if m.group("at") else "." if m.group("dot") else m.group()
        if not c.isspace() and c not in "*`\\":
            out.append(c)
            at.append((m.start(), m.end()))
    return "".join(out), at


def values(labels) -> Known:
    """What to look for, from account names as the account card shows them: "email" or "email · organisation"."""
    addresses, names = set(), set()
    for label in labels:
        for part in re.sub(r" #\d+$", "", _plain(str(label or ""))).split("·"):
            found = _ADDRESS.search(part)
            if found:
                local, domain = found.group().split("@")
                local = local.split("+")[0] or local
                addresses.add(f"{local}@{domain}")
                if len(local) >= LOCAL_MIN and local not in _MAILBOX:
                    names.add(local)
            elif len(part.split()) > 1:
                names.add(" ".join(part.split()))
    return Known(tuple(sorted(addresses)), tuple(sorted(names)))


# ── what this install knows ──

def _quota_record(ws):
    import claude_account
    import quota_record
    rec = quota_record.read(quota_record.quota_path(ws))
    kept = rec.get("accounts") if isinstance(rec.get("accounts"), dict) else {}
    return [(claude_account.stored_identity(r) or {}).get("label") for r in [rec, *kept.values()]]


def _claude(ws):
    import claude_account
    dirs = {claude_account.core_config_dir(), os.environ.get("CLAUDE_CONFIG_DIR")}
    return [(claude_account.account_identity(claude_account.oauth_account(d)) or {}).get("label") for d in dirs]


def _codex(ws):
    import codex_account
    return [(codex_account.from_auth_file(codex_account.home()) or {}).get("email")]


def _saved(ws):
    """Every installed skill's `known_accounts` (skills/MANIFEST.md): the sign-ins it keeps, by name."""
    import skill_roots
    out = []
    for _, script in skill_roots.declared_scripts("known_accounts", skill_roots.skill_roots(ws), (".py",)):
        spec = importlib.util.spec_from_file_location("known_accounts", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        out += mod.labels(ws)
    return out


def _connector(ws):
    from . import signin_watch
    home = os.path.expanduser("~")
    own = os.environ.get("CLAUDE_CONFIG_DIR") or ""
    return [found[1] for found in (
        signin_watch.codex_identity(signin_watch.codex_home()),
        signin_watch.claude_identity(os.path.join(own or home, ".claude.json"),
                                     signin_watch.claude_config_dir(own))) if found]


def _desktop(ws):
    from . import desktop_accounts
    return desktop_accounts.every_saved()


READERS = (_quota_record, _claude, _codex, _saved, _connector, _desktop)


def known(workspace=None) -> Known:
    """This install's accounts now. A reader that fails says so in one line, naming no value, and the
    others still count; one whose modules this copy does not carry is skipped."""
    labels, ws = [], Path(workspace) if workspace else _workspace()
    for reader in READERS:
        try:
            labels += reader(ws)
        except ImportError:
            continue
        except Exception as exc:  # noqa: BLE001 - a reply never waits on an account reader
            print(f"account check: {reader.__name__[1:]} not read ({type(exc).__name__})", file=sys.stderr, flush=True)
    return values(labels)


def _workspace() -> "Path | None":
    """The engine's workspace; None in a connector's copy, whose readers need none."""
    try:
        import workspace_default
    except ImportError:
        return None
    return Path(workspace_default.resolve_workspace(migrate=False))


# ── the check ──

def reader_is_owner(headers) -> bool:
    """Whether a task's answer is read by the owner alone, by its trusted headers: an owner-tier sender who is
    no collaborator, writing in a DM. Each bridge says that its own way; one that says nothing has no room."""
    try:
        from .local_task_protocol import canonical_access_tier
    except ImportError:
        from local_task_protocol import canonical_access_tier
    head = {k: str(v or "").strip() for k, v in (headers or {}).items()}
    if canonical_access_tier(head.get("access_tier") or "owner") != "owner" or head.get("collaborator"):
        return False
    source = head.get("source")
    if source == "discord":
        return head.get("guild_name", "DM") == "DM"
    if source == "slack":
        return head.get("channel_id", "D").startswith("D")
    if source == "telegram":
        return not head.get("chat_id", "").startswith("-")
    return head.get("channel_kind", "") in ("", "dm")


def owner_only(text, headers, owner_dm=lambda room: False) -> bool:
    """Whether `text`, a task's result, reaches the owner alone or nobody: by its markers, then by the headers."""
    actions = parse_markers(text or "").actions
    if any(a.kind == "skip" for a in actions):
        return True
    if any(a.kind == "dm-only" for a in actions) and (headers or {}).get("source") == "voice":
        return reader_is_owner(dict(headers, channel_kind="dm"))
    room = next((a.value for a in actions if a.kind == "redirect"), None)
    return owner_dm(room) if room is not None else reader_is_owner(headers)


def sender_asked(task_text: str) -> "tuple[dict, str]":
    """(a task's trusted headers, its sender's own words without the message they quote; "" for the owner's,
    who may ask for his own address to be given out)."""
    try:
        from . import local_task_protocol as ltp
    except ImportError:
        import local_task_protocol as ltp
    parsed = ltp.parse_task_headers_trusted(task_text)
    headers = dict(parsed.headers)
    if reader_is_owner({k: headers.get(k) for k in ("access_tier", "collaborator")}):
        return headers, ""
    return headers, ltp.split_reply_context(ltp.sender_words(parsed))[1]


def file_text(path) -> str:
    """The first FILE_MAX bytes of a text file; "" for one that is not text or cannot be read."""
    try:
        with open(os.path.expanduser(str(path)), "rb") as f:
            raw = f.read(FILE_MAX)
    except (OSError, ValueError):
        return ""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    return "" if b"\0" in raw[:8192] else raw.decode("utf-8", "replace")


def _tells(text: str, asked: bool, who: Known) -> bool:
    plain = _plain(text)
    squeezed, at = _squeezed(plain)
    for address in who.addresses:
        local, domain = map(re.escape, address.split("@"))
        for m in re.finditer(local + r"(?:\+[\w.-]{0,64})?@" + domain, squeezed):
            start, end = at[m.start()][0], at[m.end() - 1][1]
            beside = plain[max(0, start - NEAR):start] + " | " + plain[end:end + NEAR]
            if _ACCOUNT.search(beside) or (not _GIT.search(beside)
                                           and (asked or len(squeezed) - len(m.group()) <= BARE_MAX)):
                return True
    for name in who.names:
        # A handle, a path or a longer word that only contains the name is not the name.
        for m in re.finditer(r"(?<![\w@/.:-])%s(?![\w@/:-])" % re.escape(name).replace(r"\ ", r"\s+"), plain):
            if _ACCOUNT.search(plain[max(0, m.start() - NAME_NEAR):m.start()] + " | " + plain[m.end():m.end() + NAME_NEAR]):
                return True
    return False


def discloses(text, asked: str = "", files=(), who: "Known | None" = None, workspace=None) -> bool:
    """Whether `text`, the files its markers attach or `files` tell which account this install is on.
    `asked` is the sender's own words; they can only make the check stricter."""
    text = text or ""
    who = known(workspace) if who is None else who
    if not who.addresses and not who.names:
        return False
    attached = [a.value for a in parse_markers(text).actions if a.kind == "attach"]
    wanted = bool(_ASKED.search(asked or ""))
    return any(_tells(t, wanted, who) for t in (text, *(file_text(p) for p in (*attached, *files))) if t)
