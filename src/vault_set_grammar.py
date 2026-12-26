"""Pure `vault set KEY VALUE` grammar: finds each command, reads its value, or redacts it.

Canonical source for `vault_intercept.py` and the vendored ag2-sparrow copy; standard library only.

A command is accepted in two forms, each filling its line to the end: `vault set KEY word`, and
`vault set KEY "text"` with any kind of quotes, where the text may run over lines. In any other form it
cannot be told where the value ends, so the command has no value and everything after it goes, to the end
of the message. Only a sentence that mentions the command is left alone (`_is_mention`).
"""
from __future__ import annotations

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
_ATTACHED = re.compile(r"\[(?:[\w-]+: https?://|(?:File|Photo) attached(?: \([^)\n]*\))?: )[^\]\n]*\]")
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


# A question about the command, up to it: "what does", "how will the".
_ASKED = re.compile(r"\b(?:what|how|why|when|where|which)\b[^.?!\n]*\b(?:does|do|is|did|was|would|will|should|can|could) (?:the |a |this |that )?[*_~`|\"“]*$", re.IGNORECASE)
# The command written as code, closed after it, after a name in capitals, or after a name and the word VALUE.
_AS_CODE = re.compile(r" *(?:[A-Z]{2,12}(?:_[A-Z]{1,12})*(?: +(?:VALUE|<value>|\.\.\.|…))?)? *`")
# How a sentence goes on after such code: with what it does, or with where or when; never with a word, such as
# "with" or "is", that may hand a value over.
_DOES = frozenset("""command commands works work worked leaves left stays stay stores store removes remove needs goes fails failed breaks
    broke means shows returns""".split())
_GOES_ON = re.compile(r" (?:(?:in|on|at|inside|when|before|after) (?:the|a|this|that|it|you|your|our)\b|([a-z]+)\b)")
_ORDINARY = frozenset("""the a an is are was were be been it its this that these those i you we they he she my your our their to of in on at
    for with from by and or but not no if so as than then there here please can could will would should do does did has have had what how why
    when where who which one thanks thank ok okay yes hello hi""".split())
# What a bridge or the task writer puts before a quoted message or a turn.
_LABEL = re.compile(r"^ *(?:\[Replying to @\S+?: |\[Replying to [^\n]*?\([^()\n]*\) \([\d: -]+\): |\[Slack identities — [^\]\n]*\]|\[Slack \w+ context — [^\n]*"
                    r"|@\S+ \(\w+\): |(?:user|assistant): )", re.MULTILINE)
# Something that can only be code: a path, a file or a call. One plain word written as code may be a value.
_CODE = re.compile(r"`(?:[A-Za-z_\-]+\(\)|[A-Za-z_./\-]*[A-Za-z_\-](?:/[A-Za-z_\-]+|\.(?:py|ts|js|sh|md|json|txt|swift|yml|log)))`")


def _only_talk(text: str, goes_on: bool = False) -> bool:
    """`text`, after a mention, is ordinary sentences in which nothing can be a value: no word with digits or
    signs in it, no secret named, nothing in quotes, and no words that make no sentence. `goes_on`: it starts inside the mention's own."""
    following = _COMMAND.search(text)
    text = re.sub(rf"vault set [^ \n]+ (?:{_OURS})|(?:{_OURS})", "", text[:following.start()] if following else text)
    text = _LABEL.sub("", _ATTACHED.sub("", text))
    for number, sentence in enumerate(re.split(r"(?<=[.!?。])[)\]]*(?:\s|$)|\n|(?<=:)\s*\n", text)):
        plain = _CODE.sub(" ", sentence)
        words = [w.strip(".,!?;:()[]…*_~|") for w in plain.split()]
        words = [w for w in words if w and not re.fullmatch(r"[-–—•>]+|#?\d{1,3}(?:[.:,]\d{1,3})*%?|#\d{4,5}", w)]
        lower = [w.lower() for w in words]
        if re.search(r"[\"“”„«»「」『』=]|(?<!\w)['‘`]", plain) or _SECRET_EAST_ASIAN.search(sentence):
            return False
        for n, word in enumerate(words):
            if not _WORD.fullmatch(word) or word[1:] != word[1:].lower() and not (word.isupper() and len(word) <= 3):
                return False
            if lower[n] in _SECRET_WORDS and not (n and lower[n - 1] in ("a", "an", "any", "every", "no") and (n + 1 == len(words) or lower[n + 1] in _ORDINARY)):
                return False
        if words and not (_ORDINARY & set(lower) if len(words) > 3 or goes_on and not number else set(lower) <= _ORDINARY):
            return False
    return True


def _is_about(before: str, view: str, at: int, line_end: int) -> bool:
    """A question about the command, or the command written as code inside a sentence, and only ordinary text
    after it (_only_talk)."""
    if _opens(before):
        return False
    line, after = view[at:line_end], view[line_end:]
    code = _AS_CODE.match(line) if before.rstrip(" *_~|").endswith("`") and before.count("`") % 2 else None
    rest = line[code.end():] if code else line
    if _ASKED.search(before) and (asked := re.match(r"[ *_~|\"”]*([a-z]+(?: [a-z]+)*)[\"”)]*\?", rest)):
        words = set(asked[1].split())
        return words <= _DOES | _ORDINARY | {"do", "mean"} and _only_talk(rest[asked.end():] + after)
    if code:
        ended = re.match(r"[)*_~]*[.?!](?=\s|$)", rest)
        goes_on = _GOES_ON.match(rest)
        return bool(ended or goes_on and (goes_on[1] is None or goes_on[1] in _DOES)) and _only_talk(rest + after, goes_on=not ended)
    return False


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
    before, whole = view[line_start:m.start()], view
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
    if not cleaned and (nothing or _is_mention(before, said, key, rest, after) or _is_about(before, whole, m.end("set"), line_end)):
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
