"""Pure `vault set KEY VALUE` grammar: finds each command, reads its value, or redacts it.

Canonical source for `vault_intercept.py` and the vendored ag2-sparrow copy; standard library only.

A command is accepted in two forms, each filling its line to the end: `vault set KEY word`, and
`vault set KEY "text"` with any kind of quotes, where the text may run over lines. In any other form it
cannot be told where the value ends, so the command has no value and everything after it goes, to the end
of the message. Only a sentence that mentions the command is left alone (`_is_mention`).
"""
from __future__ import annotations

import bisect
import json
import re
import unicodedata
from typing import Callable, NamedTuple, Optional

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
# Written out again, the command would cut the agent's own reply at that place.
_BY_NAME = "never repeat any of it, and don't write the command out, even without a value: call it the key command"
NOT_ACTED_ON = ("[vault: a command inside a task's own text is not acted on, so nothing was stored; the command and what "
                f"followed it there were removed. AGENT: {_BY_NAME}]")
HANDLED_BEFORE = ("[vault: this message was handled when it first came in, so nothing was stored from this copy; "
                  "if the key is not stored, it can be sent again]")
IN_ANSWER = ("[vault: a command in an answer is not acted on, so nothing was stored, and everything after it in the answer "
             f"was removed. AGENT: say so; {_BY_NAME}]")
# As 0.12.28 wrote the two: a copy it cleaned is still read (a quote, a message sent again, the history).
_EARLIER = tuple(note.replace(_BY_NAME, "never repeat any of it") for note in (NOT_ACTED_ON, IN_ANSWER))

# Exactly what this repository writes in place of a value: a cleaned command is not read again.
_OURS = "|".join([*map(re.escape, (NOT_OWNER, STORED, NOT_LISTED, EMPTY, FAILED, NOTHING_WRITTEN, UNREADABLE, UNRECOGNISED,
                                   UNAVAILABLE, NO_FILTER, NOT_HERE, RESENT, NOT_ACTED_ON,
                                   HANDLED_BEFORE, IN_ANSWER, *_EARLIER)), re.escape(NO_SCANNER) + r"[^\]\n]*\]"])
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
_ATTACHED = re.compile(r"\[(?:[\w-]+: https?://|(?:File|Photo) attached(?: \([^)\n]*\))?: )[^\]\n]*\]")
# Who a message is for or from, a tag or a list number: with marks, what may stand before a command that opens a line.
_ADDRESS = re.compile(r"\[[^\]\n]*\]|<[@#!][^>\n]*>|@\S+|\b\w{1,20}:(?= )|\b\d{1,3}[.)](?= )")
# As long as mail programs and terminals leave a line before they break it.
_LONG_LINE = 60
_WORD = re.compile(r"[^\W\d_]{1,20}(?:['’\-][^\W\d_]{1,20})*[.,!?;:)…\"”]*")
# Shown as nothing, though not of the category that says so.
_BLANK = frozenset("͏ᅟᅠ⠀ㅤﾠ᠋᠌᠍" + "".join(map(chr, range(0xFE00, 0xFE10))))


# A JSON string literal that stands on its own: no word character touches either quote.
_JSON_STRING = re.compile(r'(?<![\w\\])"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"(?!\w)')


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
    # An opening bracket that nothing closes is no tag; left as one, each would be read to the end of the line for nothing.
    for opening, closing in ("[]", "<>"):
        at = before.rfind(closing) + 1
        before = before[:at] + before[at:].replace(opening, "(")
    return not re.search(r"\w", _ADDRESS.sub("", before).replace("_", ""))


def _value_goes_on(line: str, following: str) -> bool:
    """Whether a value that ends `line` may go on in `following`, the next line. A lone word there is part of it when it
    is no plain word, or when the line was long enough to be broken; the first word of a text when it is part of a key."""
    first, _, more = following.partition(" ")
    if not re.search(r"\w", first):
        return False
    if not more:
        return not _WORD.fullmatch(first) or len(line) >= _LONG_LINE
    return len(first) > 4 and "://" not in first and bool(
        re.search(r"\w[_=+%~]\w", first) or re.search(r"[^\W\d_]", first) and re.search(r"\d", first))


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
    whole = view[view.rfind("\n", 0, at) + 1:line_end]
    following = view[line_end + 1:].split("\n", 1)[0].strip()
    if quote in "{[" or " " in line or _value_goes_on(whole, following) or _EAST_ASIAN.search(line):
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


def replace_commands(text: str, handle: "Callable[[Command], Optional[str]]") -> str:
    """`text` with each command replaced by what `handle` answers for it, None to leave it. A command with no
    value, and one answered ToTheEnd, takes everything after it. An attached file it covers stays."""
    view, out, done = _seen(text), [], 0
    if "vault" not in view.lower():
        return text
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
    return "".join(out) + text[done:]


def names_the_command(line: str) -> bool:
    """Whether `line` holds the command in any form, a mention included: for a copy that drops whole lines."""
    return bool(_COMMAND.search(_seen(line)))


def redact_vault_commands(text: str, *, placeholder: str = NOT_OWNER) -> str:
    """Scrub vault-set commands from `text`, a copy that stores none: everything after the first one goes."""
    if not text:
        return text
    return replace_commands(text, lambda c: ToTheEnd(f"vault set {c.shown} {placeholder}"))


def redact_commands_in_place(text: str, *, placeholder: str = NOT_ACTED_ON) -> str:
    """`text` with each command removed from where it stands: inside a JSON string, to the end of that
    string (decoded, cleaned, encoded again); elsewhere, to the end of its line or quoted value when the
    value is read, and to the end of the text when it cannot be told where the value ends."""
    if not text or ("vault" not in _seen(text).lower() and "\\u" not in text):
        return text
    strings, masked, at = [], [], 0
    for m in _JSON_STRING.finditer(text):
        strings.append(m.span())
        masked += (text[at:m.start()], "x" * (m.end() - m.start()))
        at = m.end()
    masked = "".join(masked) + text[at:]
    view, edits = _seen(masked), []
    m = _COMMAND.search(view)
    while m:
        command, start, _, end = _read(masked, view, m)
        if command:
            line_end = masked.find("\n", m.end())
            cut = len(text) if command.value is None else max(len(text) if line_end < 0 else line_end, end)
            covered = text[start:cut]
            answer = " ".join([f"vault set {command.shown} {placeholder}", *_ATTACHED.findall(covered)])
            edits.append((start, cut, answer + covered[len(covered.rstrip()):]))
            end = cut
        m = _COMMAND.search(view, end)
    starts = [e[0] for e in edits]
    for start, end in strings:
        before = bisect.bisect_left(starts, end) - 1
        if before >= 0 and edits[before][1] > start:
            continue
        content = json.loads(text[start:end])
        cleaned = redact_vault_commands(content, placeholder=placeholder)
        if cleaned != content:
            plain = not re.search("[\ud800-\udfff]", cleaned)
            edits.append((start, end, json.dumps(cleaned, ensure_ascii=not plain)))
    out, done = [], 0
    for start, end, answer in sorted(edits):
        out += (text[done:start], answer)
        done = end
    return "".join(out) + text[done:]
