"""Pure `vault set KEY VALUE` grammar: finds each command, reads its value, or redacts it.

Canonical source for `vault_intercept.py` and the vendored ag2-sparrow copy; standard library only.

A command is accepted in two forms, each filling its line to the end: `vault set KEY word`, and
`vault set KEY "text"` with any kind of quotes, where the text may run over lines. In any other form it
cannot be told where the value ends, so the command has no value and everything after it goes, to the end
of the message. Only a sentence that mentions the command is left alone (`_is_mention`). An address or a
file name that holds the command encoded (`%20`, `+`) is left out whole, and never stored from.
"""
from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from typing import Callable, Iterator, NamedTuple, Optional, Sequence

COMPUTER = "`python3 skills/secret-vault/secret-vault.py set KEY`"
NOT_OWNER = "[vault: non-owner tier — ignored, with everything after it]"
STORED = "[STORED-IN-KEYCHAIN]"
NOT_LISTED = ("[vault: it is stored, but the list of names could not be written, so it is not listed. "
              "AGENT: tell the owner both]")
EMPTY = ("[VAULT-EMPTY-VALUE] [vault: no value was given, so nothing was stored, and everything after the command was "
         "removed. AGENT: tell the owner both]")
FAILED = "[VAULT-STORE-FAILED]"
NOTHING_WRITTEN = "[vault: nothing was written. AGENT: tell the owner so]"
UNREADABLE = ("[VAULT-NOT-STORED] [vault: nothing was stored, and everything after the command was removed, because it "
              "is not a name and then one word or one quoted text, alone on its line. AGENT: ask the owner to send it "
              "again with a name and the value in quotes. For a value over several lines, such as a JSON key file, name "
              f"{COMPUTER} at the computer, which reads the value from its input. Never repeat any of it]")
UNRECOGNISED = ("[vault: value not recognized as a secret, so it was NOT STORED **and the value has been discarded** — "
                "nothing of it was kept anywhere, so the owner will need it again. Everything after the command was removed "
                "too: say so. Resend the command with the value "
                "QUOTED — quoting skips this classifier and ATTEMPTS storage; it is stored only if the reply says so]")
NO_SCANNER = ("[vault: REFUSED — detect-secrets not installed, can't validate an unquoted value. Everything after the "
              "command was removed. AGENT: tell the owner that too. ")
UNAVAILABLE = "[VAULT-SET-REDACTED: interceptor unavailable]"
NO_FILTER = "[VAULT-SET-REDACTED: filter unavailable]"
NOT_HERE = ("[vault: not stored here, and removed with everything after it. AGENT: say so, and that a secret is stored at "
            f"the computer, with {COMPUTER} in the Sutando folder; never repeat any of it]")
RESENT = ("[vault: not stored from this re-sent copy, and everything after the command was removed; send it again if the "
          "key is not stored]")
LEFT_OUT = "[left out: it names the vault command, and nothing was stored]"
LEFT_OUT_TO_THE_END = "[left out, with everything after it: it names the vault command, and nothing was stored]"

# Exactly what this repository writes in place of a value: a cleaned command is not read again.
_OURS = "|".join([*map(re.escape, (NOT_OWNER, STORED, NOT_LISTED, EMPTY, FAILED, NOTHING_WRITTEN, UNREADABLE, UNRECOGNISED,
                                   UNAVAILABLE, NO_FILTER, NOT_HERE, RESENT)), re.escape(NO_SCANNER) + r"[^\]\n]*\]"])
_CLEANED = re.compile(rf"(?:{_OURS})(?: (?:{_OURS}))*")
_CLEANED_COMMAND = re.compile(rf"vault set [^ \n]+ (?:{_OURS})")

_MARK = "*_~`|"  # chat formatting that may stand around the command, or around a part of it
_DOUBLE, _SINGLE = "\"“”„‟«»＂「」『』", "'‘’‚‛‹›＇"
_STRAIGHT = "\"'`"
_ALIKE = {q: kind for kind in (_DOUBLE, _SINGLE, "`") for q in kind}
# Only A to Z and digits belong to the two words: Chinese or Japanese is written without a space beside them.
# Between them stands a space, a line end or a colon, or a hyphen, unless that names a file (`vault-set-x`).
_BETWEEN = rf"(?:[{_MARK}]*[ \n][ \n{_MARK}]*|[{_MARK}]* *(?::|-(?! *set[-._]\w)) *[{_MARK}]*)"
# Any sign that is no letter or digit ends "set", but a quote goes with it only when it closes there: any
# other opens what follows.
_COMMAND = re.compile(rf"(?<![A-Z0-9])vault{_BETWEEN}(?P<set>set)(?![A-Z0-9])"
                      rf"(?:[^\w \n{_DOUBLE}{_SINGLE}]|_|[」』]|[{_DOUBLE}{_SINGLE}](?=[ \n.,;:!?]|$))*[ {_MARK}:]*",
                      re.IGNORECASE)
_NAME = re.compile(r"([^ =\n]+)(?: *= *| +|$)")
# A name that is safe to say back; anything else may be the value itself, a code in capitals and digits too.
_PLAIN_NAME = re.compile(r"[A-Z]{1,12}|(?=[^_]+_)[A-Z][A-Z0-9_]*")
_SECRET_WORDS = frozenset(
    "password passwd pwd passphrase passcode pass pin secret token key code credential credentials".split())
_SECRET_EAST_ASIAN = re.compile("密码|密碼|口令|密钥|密鑰|秘密|令牌|パスワード|暗証番号|비밀번호|암호|패스워드")
# Written without spaces, so beside a word in A to Z it does not tell where that word ends.
_EAST_ASIAN = re.compile("[\u3001-\u30ff\u3400-\u9fff\uac00-\ud7a3]")

# A sign after "set" that no sentence puts there: it hands over what follows (an equals sign, a bracket, a slash).
_HANDS_OVER = re.compile(rf"[^\w \n{_DOUBLE}{_SINGLE}{_MARK}.,;:!?)。、]")
# A line that is a name and a value, without the command.
_NAME_AND_VALUE = re.compile(rf"\W*(?:[A-Z][A-Z0-9]*_[A-Z0-9_]* +(?:[^ ]+|[{_DOUBLE}{_SINGLE}`].*) *|\w+\W* *=.*)")
# A file a bridge names on the message's line; it is no part of a value, and stays.
_ATTACHED = re.compile(r"\[(?:[\w-]+: https?://|(?:File|Photo) attached(?: \([^)\n]*\))?: )[^\]\n]{0,4096}\]")
# Who a message is for or from, a tag or a list number: with marks, what may stand before a command that opens a line.
_ADDRESS = re.compile(r"\[[^\]\n]*\]|<[@#!][^>\n]*>|@\S+|\b\w{1,20}:(?= )|\b\d{1,3}[.)](?= )")
_WORD = re.compile(r"[^\W\d_]{1,20}(?:['’\-][^\W\d_]{1,20})*[.,!?;:)…\"”]*")
# Shown as nothing, though not of the category that says so.
_BLANK = frozenset("͏ᅟᅠ⠀ㅤﾠ᠋᠌᠍" + "".join(map(chr, range(0xFE00, 0xFE10))))


class Command(NamedTuple):
    key: str              # the name as typed; "" when none could be read
    value: Optional[str]  # None when the command is in neither accepted form
    quoted: bool

    @property
    def shown(self) -> str:
        """The name, unless it may be the value typed in its place."""
        return self.key if _PLAIN_NAME.fullmatch(self.key) else "[name]"


class ToTheEnd(str):
    """An answer to a command whose value was not taken: everything after the command goes with it."""


def _seen(text: str) -> str:
    """`text`, position for position, with every character that shows as nothing made a plain space, and a
    full-width letter or sign made the one it stands for."""
    return "".join(c if c == "\n" or c.isascii() and c.isprintable() else
                   _plain(c) if c.isprintable() and c not in _BLANK and unicodedata.category(c) != "Cf" else " "
                   for c in text)


def _plain(c: str) -> str:
    plain = unicodedata.normalize("NFKC", c)
    return plain if len(plain) == 1 else c


def _opens(before: str) -> bool:
    return not re.search(r"\w", _ADDRESS.sub("", before).replace("_", ""))


def _is_mention(before: str, said: str, name: str, rest: str, after: str) -> bool:
    """The command stands inside a sentence: other words stand before it, its name is a plain lowercase word,
    and only plain words follow, none that names a secret and no second command. With no word after the name,
    the next line counts; when the sentence ends there, only one that is a name and a value does."""
    if _opens(before) or _HANDS_OVER.search(said) or _COMMAND.search(rest):
        return False
    following = next((line for line in after.split("\n") if line.strip()), "")
    if not name and not rest and said.rstrip()[-1:] in tuple(".?!。"):
        return not _NAME_AND_VALUE.fullmatch(following)
    bare = name.rstrip(".,!?;:)。、")
    if _SECRET_EAST_ASIAN.search(f"{name} {rest or following}"):
        return False
    if not rest and not after.strip() and (not bare or _PLAIN_NAME.fullmatch(bare) or re.fullmatch(r"[^\W\d_a-zA-Z]+", bare)):
        return True
    words = (rest or following).split()
    if not name and len(words) == 1 and after.strip() != following.strip():
        return False  # a name on one line may have its value on the next
    if not re.fullmatch(r"[a-z]*", bare) or _SECRET_WORDS & {bare, *(w.strip(".,!?;:)").lower() for w in words)}:
        return False
    return all(_WORD.fullmatch(w) and (w[1:] == w[1:].lower() or w == w.upper()) for w in words)


def _value(view: str, at: int, line_end: int) -> "tuple[int, int, bool, int] | None":
    """(start, end, quoted, where the command ends) of the value at `at`; None in neither accepted form."""
    quote = view[at]
    if quote in _ALIKE:
        alike = _ALIKE[quote]
        m = re.compile(f"[{quote if quote in _STRAIGHT else alike}]").search(view, at + 1)
        if not m or _COMMAND.search(view, line_end, max(m.start(), line_end)):
            return None
        end = view.find("\n", m.start())
        end = len(view) if end < 0 else end
        tail = _ATTACHED.sub("", view[m.end():end])
        # One more of its kind further on, with no partner, says that this one did not close the text.
        following = _COMMAND.search(view, end)
        later = re.sub(r"\w['’]\w", "", view[end:following.start() if following else len(view)])
        alone = re.fullmatch(r"[.,!?;]? *", tail) and sum(c in alike for c in later) % 2 == 0
        return (at + 1, m.start(), True, end) if alone else None
    line = _ATTACHED.sub("", view[at:line_end]).rstrip()
    # A next line of one word that is no plain word, no command and no closing mark may be the value going on.
    following = view[line_end + 1:].split("\n", 1)[0].strip()
    goes_on = " " not in following and re.search(r"\w", following) and not _WORD.fullmatch(following)
    if quote in "{[" or " " in line or goes_on or _EAST_ASIAN.search(line):
        return None
    return at, at + len(line) - (len(line) > 1 and line[-1] in ".,!?;"), False, line_end


def _read(text: str, view: str, m: "re.Match") -> "tuple[Optional[Command], int, int, int]":
    """(the command, None when there is nothing to take; where it starts; where its value ends; where it ends)."""
    line_start = view.rfind("\n", 0, m.start()) + 1
    line_end = view.find("\n", m.end())
    line_end = len(view) if line_end < 0 else line_end
    second = _COMMAND.search(view, m.end(), line_end)
    if second and _CLEANED_COMMAND.match(text, second.start()):
        line_end = second.start()  # what stands there is an answer already, no part of this line
    before = view[line_start:m.start()]
    marks = before[len(before.rstrip(_MARK)):]
    start = m.start() - len(marks)
    if marks:
        line = view[m.end():line_end].rstrip()
        if line.endswith(marks[::-1]):  # opened before the command, closed after the value: no part of it
            closing = m.end() + len(line) - len(marks)
            view = view[:closing] + " " * len(marks) + view[closing + len(marks):]
    named = _NAME.match(view, m.end(), line_end)
    key = named.group(1).strip("*~`|") if named else ""
    at = named.end() if named else m.end()
    cleaned = _CLEANED.match(text, at)
    if cleaned and not re.search(r"\w", _ATTACHED.sub("", view[cleaned.end():line_end])):
        return None, start, cleaned.end(), cleaned.end()
    rest, after = _ATTACHED.sub(" ", view[at:line_end]).strip(), view[line_end:]
    said = view[m.end("set"):m.end()] + (view[named.end(1):at] if named else "")
    nothing = not (key or rest or after.strip() or _HANDS_OVER.search(said))
    if not cleaned and (nothing or _is_mention(before, said, key, rest, after)):
        return None, start, m.end("set"), m.end("set")
    key = "" if any(c in _ALIKE for c in key) else key
    found = _value(view, at, line_end) if key and rest and not cleaned else None
    if not found:
        return Command(key, None, False), start, m.end(), len(text)
    first, last, quoted, end = found
    return Command(key, text[first:last], quoted), start, last, end


# An address or a file name, as far as an encoder leaves it in one piece.
_PIECE = re.compile(r"[^\s\"<>]+")
_SCHEME = re.compile(r"(?<![A-Za-z0-9.-])[A-Za-z][A-Za-z0-9.-]*://")
_CODES = re.compile(r"(?:%[0-9A-Fa-f]{2})+|(?<=\S)\+|\+(?=\S)")


# What shows that a piece is an address or encoded, also with a code cut in two at its end.
_ADDRESS_LIKE = re.compile(r"://|%[0-9A-Fa-f]{2}|%[0-9A-Fa-f]?$|\S\+\S")
# As long as mail programs and terminals leave a line before they break it.
_WRAPPED = 60
_LINE_END = re.compile(r"\r?\n(?P<quote>(?:> ?)*)")  # with the marks of a quoted mail
_LAST_PIECE = re.compile(r"(?<![^\s\"<>])[^\s\"<>]+$")


def _looks_like_more(piece: str) -> bool:
    """Whether `piece` may go on with an address: a sign of one in it, or letters and digits. A lone word or number doesn't."""
    return bool(re.search(r"\w[%=&+/?#_~-]|[%=&+/?#_~-]\w", piece) or re.search(r"[^\W\d_]", piece) and re.search(r"\d", piece))


def _unbroken(text: str) -> "tuple[str, Sequence[int]]":
    """`text` without the line ends that broke an address, where the next line goes on with it; and for each character the
    place in `text` it came from. A line end counts when the line is long, when it cuts a code, or when what follows
    looks like part of an address."""
    if "\n" not in text:
        return text, range(len(text))
    out, came, at, inside, quoted = [], [], 0, False, False
    for m in [*_LINE_END.finditer(text), None]:
        line, end = text[at:m.start() if m else len(text)], m.end() if m else len(text)
        out.append(line)
        came += range(at, at + len(line))
        last = _LAST_PIECE.search(line)
        inside = bool(last) and (bool(_ADDRESS_LIKE.search(last[0])) or inside and last[0] == line)
        if m:
            quoted = bool(m["quote"]) and (quoted or line.startswith(">"))
            end = end if quoted else m.start("quote")
            following = _PIECE.match(text, end)
            inside = inside and bool(following) and not _SCHEME.match(following[0]) and (
                len(line) >= _WRAPPED or bool(re.search(r"%[0-9A-Fa-f]?$", last[0])) or _looks_like_more(following[0]))
            if not inside:
                out.append(text[m.start():end])
                came += range(m.start(), end)
        at = end
    return "".join(out), came


def _without_codes(text: str) -> "tuple[str, Sequence[int]]":
    """`text` with its `%` codes and joining `+` read, those of an address inside another address too; and for each
    character the place in `text` it came from, that of the first code for a row of them."""
    at: "Sequence[int]" = range(len(text))
    for _ in range(5):
        out, came, done = [], [], 0
        for m in _CODES.finditer(text):
            plain = " " if m[0] == "+" else bytes.fromhex(m[0].replace("%", "")).decode("utf-8", "replace")
            out += (text[done:m.start()], plain)
            came += [*at[done:m.start()], *[at[m.start()]] * len(plain)]
            done = m.end()
        if not done:
            break
        text, at = "".join(out) + text[done:], [*came, *at[done:]]
    return text, at


class _Read(NamedTuple):
    """A text read through: `base`, without the line ends that broke an address, `place`, where in the text each character
    of it came from; `view`, `base` without its codes, and `at`, where in `base` each character of that came from."""
    base: str
    place: "Sequence[int]"
    view: str
    at: "Sequence[int]"


def _read_through(text: str, joined: bool = True) -> _Read:
    base, place = _unbroken(text) if joined else (text, range(len(text)))
    return _Read(base, place, *_without_codes(base))


def _encoded_commands(text: str, r: _Read) -> "Iterator[re.Match]":
    """Every command in `r.view` that is not there in `text` as typed."""
    if r.view != text:
        for m in _COMMAND.finditer(_seen(r.view)):
            if r.view[m.start():m.end("set")] != text[r.place[r.at[m.start()]]:r.place[r.at[m.end("set") - 1]] + 1]:
                yield m


def _value_in(tail: str) -> Optional[bool]:
    """Whether a name and a value stand in `tail`, the rest of a piece behind the command; None when the value opens a
    quote that does not close there."""
    m = re.match(r"[^\s=&#]+[\s=]+(\S)", tail)
    if not m:
        return False
    alike = _ALIKE.get(m[1])
    return True if alike is None or any(c in alike for c in tail[m.end():]) else None


def _goes_on(tail: str, after: str) -> bool:
    """Whether a value may stand in `after`, the text behind an address whose command has only `tail` behind it."""
    if tail[:1] in tuple("/#&?"):
        return False
    lines = [line.split() for line in after.split("\n")]
    same = lines[0]
    following = same or next((line for line in lines[1:] if line), [])
    name = tail.strip(" :=")
    if not following:
        return False
    odd = not _WORD.fullmatch(following[0])
    if not name:
        return bool(same) and odd or len(following) > 1 and len(following[0]) > 2 and bool(_PLAIN_NAME.fullmatch(following[0])) or bool(_NAME_AND_VALUE.fullmatch(" ".join(following)))
    return bool(_PLAIN_NAME.fullmatch(name)) or (bool(same) or len(following) == 1) and odd


def _leave_out_encoded(text: str) -> str:
    """`text` with each address or file name that names the command in encoded form left out whole, and with all that
    follows it where the value may stand there. An attached file stays when at most one plain word follows the command in it."""
    if "%" not in text and "+" not in text and "://" not in text:
        return text
    # Read as it stands, too: a broken address read as one may only take more, never less.
    cut = _left_out(text, _read_through(text, joined=False))[1]
    kept = text[:cut[0]] if cut else text
    out, joined = _left_out(kept, _read_through(kept))
    out = _left_out(out, _read_through(out, joined=False))[0]  # joined, a letter may stand before the command and hide it
    cut = joined or cut
    return out + " ".join([LEFT_OUT_TO_THE_END, *_ATTACHED.findall(text[cut[1]:])]) if cut else out


def _left_out(text: str, read: _Read) -> "tuple[str, Optional[tuple[int, int]]]":
    """`text` without those addresses, up to one with which all the rest goes; and where that one starts and ends."""
    found = list(_encoded_commands(text, read))
    if not found:
        return text, None
    whole, place, (text, _, view, at) = text, read.place, read

    def original(start: int, end: int) -> str:
        """What stood from `start` to `end` before the lines were joined."""
        return whole[place[start]:place[end] if end < len(text) else None] if start < end else ""

    pieces = [p.span() for p in _PIECE.finditer(text)]
    attached = [a.span() for a in _ATTACHED.finditer(text) if "\n" not in original(*a.span())]

    def piece(place: int) -> "tuple[int, int]":
        return pieces[bisect_right(pieces, (place, len(text))) - 1]

    out, done, begins = [], 0, -1
    for m, later in zip(found, [*found[1:], None]):
        if at[m.start()] < done:
            continue
        begins = at[m.start()] if begins < 0 else begins
        first, last = piece(begins), piece(at[m.end("set") - 1])
        if later and piece(at[later.start()]) == last:  # the last command of a piece says what follows it
            continue
        scheme = _SCHEME.search(text, first[0], begins)
        start, end = max(done, scheme.start() if scheme else first[0]), last[1]
        begins = -1
        file = next((b for a, b in attached if a <= start < b), None)
        end = file - 1 if file else end
        stop = bisect_left(at, end)
        value = _value_in(_seen(view[m.end():stop])) if file or first == last else None
        if file:
            word = re.sub(r"\.\w{1,5}$", "", _seen(view[m.end():stop]).strip())
            if value is False and (not word or _WORD.fullmatch(word)):
                continue
            rest = False
        elif first != last or value is False and "/" not in text[start:end]:  # broken, or typed by hand: judged as if typed
            near = max(0, m.start() - 2000)
            said = _seen(view[near:m.end() + 4000])
            rest = _read(said, said, _COMMAND.search(said, m.start() - near))[0] is not None
        else:
            rest = value is None or not value and _goes_on(_seen(view[m.end("set"):stop]), view[stop:stop + 4000])
        if rest:
            return "".join([*out, original(done, start)]), (place[start], place[end - 1] + 1)
        out += (original(done, start), LEFT_OUT)
        done = end
    return "".join(out) + original(done, len(text)), None


def replace_commands(text: str, handle: "Callable[[Command], Optional[str]]") -> str:
    """`text` with each command replaced by what `handle` answers for it, None to leave it. A command with no
    value, and one answered ToTheEnd, takes everything after it. An attached file it covers stays."""
    view, out, done = _seen(text), [], 0
    if "vault" not in view.lower():
        return _leave_out_encoded(text)
    m = _COMMAND.search(view)
    while m:
        command, start, value_end, end = _read(text, view, m)
        answer = handle(command) if command else None
        if answer is not None:
            end = len(text) if isinstance(answer, ToTheEnd) else end
            covered = text[start:end]
            out += (text[done:start], " ".join([answer, *_ATTACHED.findall(text[value_end:end])]),
                    covered[len(covered.rstrip()):])
            done = end
        m = _COMMAND.search(view, end)
    return _leave_out_encoded("".join(out) + text[done:])


def names_the_command(line: str) -> bool:
    """Whether `line` holds the command in any form, a mention included: for a copy that drops whole lines."""
    return bool(_COMMAND.search(_seen(line)) or any(_encoded_commands(line, _read_through(line))))


def redact_vault_commands(text: str, *, placeholder: str = NOT_OWNER) -> str:
    """Scrub vault-set commands from `text`, a copy that stores none: everything after the first one goes."""
    if not text:
        return text
    return replace_commands(text, lambda c: ToTheEnd(f"vault set {c.shown} {placeholder}"))
