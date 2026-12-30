#!/usr/bin/env python3
"""Whether an outgoing text tells someone other than the owner which account this install is signed in to.

The values are exact ones this install knows, read when asked: the email address of the signed-in and the
saved accounts (Claude, Codex, Antigravity), the part before its @ when long enough to name a person, and an
organisation's name when it is not one ordinary word. They are never logged, stored or put into a reason.

When anyone but the owner asked, or nobody known did, the address alone is a hit unless their own request has
it. For what the owner asked, read by others, it is not: his address is also his public contact and may sign
his commits. Then, and for an address the request has, it is one when the text beside it names an account, a
login or this agent's subscription, when the sender asked for an address or an account, or when the message is
little more than the address. A plan name or a usage number without the address is not checked. An attached file's name counts too, and a text file is read; images, PDFs, office files and archives are not.

Who is not the owner is the caller's to say from the task's headers and the room (`reader_is_owner`), never
from the message. Where the headers cannot tell, it is not the owner. Standard library only, plus the account readers present in this copy.
"""
from __future__ import annotations

import functools
import html
import importlib.util
import os
import re
import sys
import unicodedata
import urllib.parse
from pathlib import Path
from typing import NamedTuple

try:
    from .result_markers import parse_markers
except ImportError:
    from result_markers import parse_markers

ACCOUNT_DETAIL = "account detail"
FIXED_LINE = "I can't share account details here."
REFUSAL = ("this message gives someone other than your owner the email address, name or organisation of an "
           "account you are signed in to, in the text or an attached file. Nobody else's permission changes that. "
           "Write it again without that; what your owner asked for themselves goes to their own DM")
FILE_MAX = 1 << 20
FILES_MAX = 50          # how many different files of one message are read
# "chi", "alex", "maria": five letters and fewer are ordinary first names; six on, a local part tells a person.
LOCAL_MIN = 6
_MAILBOX = frozenset("accounts admin billing contact developer hello noreply office support".split())
_ADDRESS = re.compile(r"[^@\s,;<>()]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+")
_ACCOUNT = re.compile(r"\baccounts?\b|\bsign(?:ed|s)?[ -]?in\b|\blog(?:ged|s)?[ -]?in\b|\bsubscriptions?\b"
                      r"|\bquota\b|\b(?:address|e-?mail) (?:i|we) use\b|\bset up (?:[a-z]+ ){0,3}under\b"
                      r"|账号|账户|帐号|帐户|登录|登陆|订阅", re.I)
# Beside a name these tell too; beside an address they are everyday work ("contact … for the event plan").
_NAMED = re.compile(_ACCOUNT.pattern + r"|\bplan\b|\busage\b|套餐|额度|用量", re.I)
_ASKED = re.compile(_NAMED.pattern + r"|\be-?mails?\b|\bmailbox(?:es)?\b|\baddress\b|邮箱|地址", re.I)
# The subscription this agent runs on, as told apart from any other plan: its name, or a share of it.
_SUBSCRIPTION = re.compile(
    r"\b(?:max|pro|plus|claude|chatgpt|codex|gemini)\s+(?:plan|tier)\b|\bon (?:the|a|an|your|our) (?:team|enterprise|free|paid) plan\b"
    r"|\b(?:claude|chatgpt|codex|gemini)\s+(?:max|pro|plus|team|enterprise|free)\b"
    r"|\d\s?%\s*(?:of [^.\n]{0,40})?\b(?:left|remaining|used)\b|\b(?:usage|weekly|session|5-hour|five-hour) limits?\b"
    r"|\busage (?:left|remaining)\b|套餐|额度|用量", re.I)
# A plain ask for the login: then no git word near the address excuses it. One about a commit's author is not.
_LOGIN = r"(?:accounts?|log-?in|sign-?in|e-?mail|mailbox|address|(?:signed|logged)[ -]?in)"
_ASKS_LOGIN = re.compile(r"\b(?:what|which|who|whose|share|tell|give|send|post|show|say|name)\b[^.?!\n]{0,60}?\b%s\b"
                         r"|(?:哪|什么|谁|告诉|发|给|分享|说)[^。？！\n]{0,20}(?:账号|账户|帐号|帐户|登录|登陆|邮箱|地址)"
                         r"|(?:账号|账户|帐号|帐户|登录|登陆|邮箱|地址)[^。？！\n]{0,10}(?:哪|什么|谁|多少)" % _LOGIN, re.I)
_TO_ME = re.compile(r"\b(?:you|your|u|ur)\b|你|您", re.I)
# A commit's author is public with the commit: an address right after "author" tells only when its sentence or
# the next one says that the account is this agent's.
_GIT = re.compile(r"\bcommit(?:s|ted|ter)?\b|\bauthor(?:ed)?\b|-by\s*:|\bgit\b", re.I)
_AUTHOR = re.compile(r"(?:\bauthor(?:ed)?|\bcommitt(?:er|ed by)|-by)\b[^\n@]{0,60}$", re.I)
_OURS = re.compile(r"\b(?:my|i'm|i am|i use|(?:this|the|your) (?:agent|session|core)|agent (?:runs|uses)|runs? on|(?:signed|logged)[ -]?in(?:to)?)\b"
                   r"|\b(?:claude|codex|chatgpt) (?:account|login)\b", re.I)
_SENTENCE_END = re.compile(r"[.?!](?=\s)|[。？！\n]")
_IN_CODE = re.compile(r"[=:(,\[]\s*[\"']$")      # OWNER = '…'
NEAR, NAME_NEAR, BARE_MAX = 120, 60, 16
LOGIN = 2
# What may stand between two letters of an address without changing it, and other spellings of @ and ".".
# Neighbours in these patterns never share a character: a long run of any one is then read once, not squared.
_JUNK = r"[\s*`\\]*"
_SPELLED = r"%s|[(\[{{<_-]{j}{w}{j}[)\]}}>_-]|(?<=\s){w}(?=\s)"
_AT = "(?:%s)" % (_SPELLED % "@|%40").format(j=_JUNK, w="at")
_DOT = "(?:%s)" % (_SPELLED % r"\.|%2e").format(j=_JUNK, w="dot")
# html.unescape reads a reference's digits as one number, which Python refuses or squares when it is this long.
_LONG_REFERENCE = re.compile(r"&#\d{4000,}")
ESCAPED_MAX = 5         # how often one text may be escaped inside itself


class Known(NamedTuple):
    addresses: tuple = ()
    names: tuple = ()


# Cyrillic, Greek, Armenian and phonetic letters that look like Latin ones, and the ideographic full stop.
_LOOKALIKE = str.maketrans("аеорсухіјѕԁһкмтνοαρικτօսɑɡıȷ。", "aeopcyxijsdhkmtvoapiktouagij.")
_LOOKALIKE[ord("。")] = ".\u200a"      # it also ends a sentence, so the thin space keeps it apart from "."


def _same_letters(char: str) -> str:
    """`char` as the letter a reader takes it for, "" for one nobody sees. For addresses, not credentials: a
    secret is matched by gateway_credentials' case fold, which must not turn one letter into another."""
    folded = unicodedata.normalize("NFKD", char).casefold().translate(_LOOKALIKE)
    return "".join(c for c in folded if unicodedata.category(c) not in ("Cf", "Mn"))


def _plain(text: str) -> str:
    """`text` with entities, percent escapes, look-alike letters and case folded and the characters nobody sees removed."""
    for _ in range(ESCAPED_MAX):
        was, text = text, urllib.parse.unquote(html.unescape(_LONG_REFERENCE.sub(" ", text)))
        if text == was:
            break
    # Each different character once: normalising a whole text squares on a long run of combining marks.
    return text.lower() if text.isascii() else text.translate({ord(c): _same_letters(c) for c in set(text)})


@functools.lru_cache(maxsize=64)
def _pattern(address: str):
    """`address` as it may be written: spaced, marked up, with "at" and "dot" spelled out or with a plus tag."""
    local, domain = (_JUNK.join(_DOT if c == "." else re.escape(c) for c in part) for part in address.split("@"))
    tag = r"(?:%s\+(?:%s[\w.-]){0,64})?" % (_JUNK, _JUNK)
    # A chat client may make a link of the domain alone: "name@[mail.example](http://mail.example)".
    return re.compile(local + tag + _JUNK + _AT + _JUNK + r"(?:\[" + _JUNK + ")?" + domain)


# Whether a match is the address itself or a part of another one, told by what touches it. A dot makes a longer
# address only with a label right behind it: "name@mail.example. Thanks" ends a sentence.
_MARKS = r"[*`\\]{0,9}"
_DOTTED = r"(?:\.|%2e|[(\[{<_-]\s{0,9}(?:\.|dot)\s{0,9}[)\]}>_-]|\s{1,9}dot\s{1,9})"
_LINK_END = _MARKS + r"(?:\]\([^()\s]{0,2000}\))?" + _MARKS
_LONGER_BEFORE = re.compile(r"(?<!%[0-9a-f])[a-z0-9]$|[a-z0-9](?:[-+_]|%2[bd]|" + _DOTTED + ")$")
_LONGER_AFTER = re.compile(r"(?:-|%2d)?[a-z0-9]|" + _LINK_END + _DOTTED + _MARKS + "[a-z0-9]")
# Not told apart by the characters: a full stop "。" before a Latin word, "." before a letter of another script,
# or letters set apart when the address itself is written that way.
_UNSURE_BEFORE = re.compile(r"[a-z0-9]['&!#$^|~]$")
_UNSURE_AFTER = re.compile(_LINK_END + r"(?:\. [a-z0-9]|\.[^\W_])")
_APART_BEFORE = re.compile(r"(?:^|\s)[a-z0-9]\s{1,9}$|[a-z0-9]\s{0,9}" + _DOTTED + r"\s{0,9}$")
_APART_AFTER = re.compile(r"\s{1,9}[a-z0-9](?:\s|$)|\s{0,9}" + _DOTTED + r"\s{0,9}[a-z0-9]")


def _stands_in(plain: str, address: str, surely: bool = False) -> bool:
    """Whether `plain` has `address` itself, however it is written, and not only as a part of another one. A
    case the characters do not tell apart counts, unless `surely`."""
    local, domain = address.split("@")
    for m in _pattern(address).finditer(plain):
        before, end = plain[max(0, m.start() - 40):m.start()], m.end()
        if _LONGER_BEFORE.search(before) or _LONGER_AFTER.match(plain, end):
            continue
        if not surely or not (
                _UNSURE_BEFORE.search(before) or _UNSURE_AFTER.match(plain, end)
                or (not m.group().startswith(local) and _APART_BEFORE.search(before))
                or (not m.group().endswith(domain) and _APART_AFTER.match(plain, end))):
            return True
    return False


# In a file's name "-", "_" and "." join words, so only a letter, or a longer domain with one of these endings, makes
# another address of it: "report-name@mail.example.final.txt" has the address, "name@mail.example.public.org.txt" not.
_DOMAIN_ENDS = frozenset("com org net edu gov mil io ai co info biz eu uk de fr nl se ch es it cn jp kr tw hk sg in au ca us br "
                         "invalid example test localhost".split())
EXTENSIONS_MAX = 8
_NAME_BEFORE = re.compile(r"(?<!%[0-9a-f])[a-z0-9]$")
_NAME_AFTER = re.compile(r"[a-z0-9]|" + _DOTTED + "[a-z0-9]")


def _names_it(name: str, address: str) -> bool:
    """Whether a file's folded `name` has `address`, whatever extensions follow it."""
    for _ in range(EXTENSIONS_MAX):
        for m in _pattern(address).finditer(name):
            if not _NAME_BEFORE.search(name[max(0, m.start() - 3):m.start()]) and not _NAME_AFTER.match(name, m.end()):
                return True
        stem, dot, end = name.rpartition(".")
        if not dot or end.strip() in _DOMAIN_ENDS:
            break
        name = stem
    return False


@functools.lru_cache(maxsize=64)
def _name_pattern(name: str):
    """`name` with any punctuation beside it, but not inside a longer word, a compound ("non-Acme Labs") or, when
    it is one word, a handle, a path or a domain."""
    words = name.split()
    before, after = r"(?<![^\W_])(?<!@)(?<!\w[-_])", r"(?![^\W_]|@|[-_]\w)"
    if len(words) == 1:
        before, after = before + r"(?<!/)(?<!\w\.)", after + r"(?![/.:]\w)"
    return re.compile(before + r"\s+".join(map(re.escape, words)) + after)


def _letters(text: str) -> int:
    """How much `text` says: its length without spaces and markdown marks, @ and "." one letter however spelled."""
    text = re.sub(_DOT, ".", re.sub(_AT, "@", text))
    return len("".join(text.split()).translate({ord(c): None for c in "*`\\"}))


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

def _from_owner(headers) -> bool:
    """Whether the sender is the owner by the trusted tier; a missing one is the owner's, as everywhere."""
    try:
        from .local_task_protocol import canonical_access_tier
    except ImportError:
        from local_task_protocol import canonical_access_tier
    tier, collaborator = ((headers or {}).get(k) for k in ("access_tier", "collaborator"))
    return canonical_access_tier(tier or "owner") == "owner" and not str(collaborator or "").strip()


def reader_is_owner(headers, owner_dm=lambda room: False) -> bool:
    """Whether a task's answer is read by the owner alone, by its trusted headers: he sent it, and from a DM as
    its bridge says it, else from the room `owner_dm` knows as his. A source with no room is answered on this
    computer; anything that says none of this is read by others."""
    if not _from_owner(headers):
        return False
    head = {k: str(v or "").strip() for k, v in (headers or {}).items()}
    source, room = head.get("source"), head.get("channel_id") or head.get("chat_id") or ""
    if head.get("channel_kind"):
        return head["channel_kind"] == "dm" and head.get("room_member_count", "") in ("", "2")
    if source == "discord":
        return head.get("guild_name") == "DM"
    if source == "slack":
        return room.startswith("D")
    if source == "telegram":
        return room.isdigit()       # a group's id is negative
    return bool(source and not room) or room.startswith("local-") or bool(owner_dm(room))


def owner_only(text, headers, owner_dm=lambda room: False) -> bool:
    """Whether `text`, a task's result, reaches the owner alone or nobody: by its markers, then by the headers."""
    actions = parse_markers(text or "").actions
    if any(a.kind == "skip" for a in actions):
        return True
    if any(a.kind == "dm-only" for a in actions) and (headers or {}).get("source") == "voice":
        return _from_owner(headers)
    room = next((a.value for a in actions if a.kind == "redirect"), None)
    return bool(owner_dm(room)) if room is not None else reader_is_owner(headers, owner_dm)


def sender_asked(task_text: str) -> "tuple[dict, str | None]":
    """(a task's trusted headers, its sender's own words without the message they quote; None for the owner's,
    who may ask for his own address to be given out)."""
    try:
        from . import local_task_protocol as ltp
    except ImportError:
        import local_task_protocol as ltp
    parsed = ltp.parse_task_headers(task_text)
    # Headers below the message count only in the layout whose writer puts the message on one line.
    if (parsed.headers.get("task_layout") or "").strip() == "mid":
        parsed = ltp.parse_task_headers_trusted(task_text)
    headers = dict(parsed.headers)
    return headers, None if _from_owner(headers) else ltp.split_reply_context(ltp.sender_words(parsed))[1]


def file_text(path) -> str:
    """The first FILE_MAX bytes of a text file; "" for one that is not text or cannot be read."""
    path = os.path.expanduser(str(path))
    try:
        if not os.path.isfile(path):
            return ""       # a pipe or a device would hold the message until someone writes to it
        with open(path, "rb") as f:
            raw = f.read(FILE_MAX)
    except (OSError, ValueError):
        return ""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    return "" if b"\0" in raw[:8192] else raw.decode("utf-8", "replace")


def _asked_for(words: str) -> int:
    """LOGIN when the sender plainly asks for the login, 1 when they only mention an account or an address. A
    sentence about a commit asks for it only when it is put to this agent ("what do you sign in with")."""
    for sentence in re.split(r"[.?!](?=\s)|[。？！\n]", words):
        if _ASKS_LOGIN.search(sentence) and (_TO_ME.search(sentence) or not _GIT.search(sentence)):
            return LOGIN
    return int(_ASKED.search(words) is not None)


def _tells(text: str, asked: int, who: Known, never=()) -> bool:
    if not text:
        return False
    plain = _plain(text)
    if any(_stands_in(plain, address) for address in never):
        return True
    about, ours = _NAMED.search(plain) is not None, _SUBSCRIPTION.search(plain) is not None
    length = None
    for address in who.addresses:
        for m in _pattern(address).finditer(plain):
            before = plain[max(0, m.start() - NEAR):m.start()]
            beside = before + " | " + plain[m.end():m.end() + NEAR]
            author = _AUTHOR.search(before)
            said = beside if not author else (_SENTENCE_END.split(before)[-1] + " | "
                                              + " ".join(_SENTENCE_END.split(plain[m.end():m.end() + NEAR])[:2]))
            if about and (_ACCOUNT.search(said) if not author else any(
                    _OURS.search(said[max(0, w.start() - 40):w.end() + 40]) for w in _ACCOUNT.finditer(said))):
                return True
            if asked == LOGIN or (ours and not author and _SUBSCRIPTION.search(beside)):
                return True
            if _GIT.search(beside):
                continue
            length = _letters(plain) if length is None else length
            if asked or (length - _letters(m.group()) <= BARE_MAX and not _IN_CODE.search(before)):
                return True
    for name in who.names if about else ():
        for m in _name_pattern(name).finditer(plain):
            # "@someone:jordan.example" is a chat id on a server of that name.
            if plain[m.start() - 1:m.start()] == ":" and re.search(r"[@!#]\S{0,255}$", plain[max(0, m.start() - 256):m.start()]):
                continue
            if _NAMED.search(plain[max(0, m.start() - NAME_NEAR):m.start()] + " | " + plain[m.end():m.end() + NAME_NEAR]):
                return True
    return False


def _file_name(path) -> str:
    """The name a file is sent under, on one line."""
    return " ".join(re.split(r"[/\\]", str(path or "").rstrip("/\\"))[-1].split())


def discloses(text, asked: "str | None" = "", files=(), who: "Known | None" = None, workspace=None, names=()) -> bool:
    """Whether `text`, the files its markers attach or `files`, by name or content, or the file `names` that go
    with it tell which account this install is on.
    `asked` is the own words of whoever asked, "" when that is not known: no known address may then be in it,
    whatever stands beside it, but one those words have. None: the owner asked, and the words beside it decide."""
    text = text or ""
    who = known(workspace) if who is None else who
    if not who.addresses and not who.names:
        return False
    # Nothing after the last "]" can be a marker, and the parser squares on many that are never closed.
    marked = parse_markers(text[:text.rfind("]") + 1]).actions
    attached = [a.value for a in marked if a.kind == "attach"]
    wanted, request = _asked_for(asked or ""), _plain(asked or "")
    never = () if asked is None else [a for a in who.addresses if not _stands_in(request, a, surely=True)]
    # The names of `files` are words of this message; a marker's are in `text` already.
    beside = [_file_name(n) for n in (*files, *names)]
    if _tells(text, wanted, who, never) or (beside and _tells("\n".join([text, *beside]), wanted, who)):
        return True
    named = list(dict.fromkeys(map(str, (*files, *attached))))
    seen = _plain("\n".join([*beside, *map(_file_name, attached), *(_file_name(os.path.realpath(p)) for p in named[:FILES_MAX]
                                                                    if "\0" not in p)]))
    for address in never:
        if _pattern(address).search(seen) and any(_names_it(n, address) and n not in request for n in set(seen.split("\n"))):
            return True
    # One file under several spellings is read once; past the limits a file is not read.
    named = named[:10 * FILES_MAX]
    paths = list(dict.fromkeys(os.path.realpath(os.path.expanduser(p)) for p in named if "\0" not in p))[:FILES_MAX]
    return any(_tells(file_text(p), wanted, who, never) for p in paths)
