"""Cleans the turns of a call, in which a `vault set` may come in parts: the command, its name and its value.

Each turn is cleaned on its own by the one grammar. After a user's turn that names the command and holds no
value, the user's next turns are withheld up to one that could hold it, for WAIT_TURNS of them at most. Only a
turn that cannot hold a part of it stays (_only_talk). When it is unclear, a turn is withheld.
"""
from __future__ import annotations

import re
from typing import Optional

import vault_set_grammar as grammar
from task_body_guard import clean_vault

WITHHELD = "[vault: this turn may hold a part of the vault command given before it, so it was removed]"
# What is waited for: a name and a value; a value; the rest of a value broken off by a pause; or, once a turn
# may have held it, a value said after all or corrected, looked for in the user's next LATER_TURNS turns.
NAME, VALUE, REST, LATER = "name", "value", "rest", "later"
LATER_TURNS = 4
# A wait for a name or a value ends after this many withheld turns, or twice as many of the user's turns in all.
WAIT_TURNS = 4

_FILLERS = frozenset("""ok okay yes yeah yep sure right so well um uh hmm please now here there it it's its that's that this is the
    value with to as and for hold on hang wait one a an moment second sec minute just let me i i'll i'm get find look looking check
    got tell you give of be will would like""".split())
# A sentence about the command goes on with one of these; anything else may be a name.
_ABOUT = frozenset("""command commands docs documentation feature grammar page tool works work is isn't was does doesn't do did has can
    can't will should stores takes keeps means fails failed breaks and or""".split())
_ASKED_ABOUT = re.compile(r"\b(?:what|how|why|who|when)(?:['’]s| is| are| was)?(?: the| a| an)?\s*[\"“'‘`]*$", re.IGNORECASE)
_QUESTION = re.compile(r"\s*(?:what|which|why|how|who|when|where)\b(?!.*[,;:]|.*\b(?:about|if|its|it['’]s|like|say)\b).*[?？]\s*", re.IGNORECASE)
_SIGNS = ("underscore", "dash", "hyphen", "dot", "slash")
_QUOTED = re.compile(rf"[^\s=:]+[\s=:]+[{grammar._DOUBLE}{grammar._SINGLE}`]")
# Digits said in Chinese or Japanese, four or more in a row, as a number read out is; fewer stand in ordinary words.
_DIGITS_READ_OUT = re.compile("[零〇幺一二两兩三四五六七八九]{4,}")
_NUMERALS = "零〇幺一二两兩三四五六七八九十百千"
_DIGITS = re.compile(r"\d+(?:[-.,/]\d+)*")
# A number of three digits with its unit, as in 100元. Speech recognition drops commas, so a word that only begins
# like a unit (元気, 本来, 分开, 원래) is none, and any other word after a number may follow a value.
_WITH_UNIT = re.compile(r"\d{3}(?=[块塊円圆圓枚册冊頁页箱杯瓶盒張张]|元(?![気气氣来來旦素々])|人(?![家们們間间生])|[个個](?![人别別性])"
                        r"|本(?![来來人身当當日物])|分(?![か开開别別享成为為给給])|名(?![字前])|美元|美金|[欧歐]元"
                        r"|원(?![래하인])|명(?![령함])|장(?![소난])|개(?![인발]))")
# A turn that speaks of a code, of a part of one or of noting it down: no number in it is taken for an ordinary one.
_OF_A_CODE = re.compile(r"[码碼位桁段密]|数字|數字|(?<!\d)[号號]|[验驗][证證]|認[証證]|认证|暗[証号號]|授[权權]|コード|ナンバー|ピン(?![クチト])"
                        r"|번호|자리|숫자|코드|비번|비밀|인증|핀(?!란드)|(?<![a-z])(?:pin|code|cvv|cvc|otp)(?![a-z])"
                        r"|[前后後背反正]面|裏|뒷면|앞면|刚才|剛才|さっき|방금|再[说說]|もう一度|다시|剩下|[最末][后後尾]|结尾|結尾|[开開][头頭]|接下[来來]|[记記](?:一下|下|住|录|錄)"
                        r"|最初|残り|続き|次[はに]|つぎは|メモ|覚え|나머지|마지막|다음은|앞은|뒤는|메모|기억|적어", re.IGNORECASE)
# What stands before a number that may be an answer: "is" or what marks a topic, or fewer than four letters since the
# last comma or full stop. A request has said more by then.
_ANSWERS = re.compile(r"(?:(?:^|[^\w\s])\s*(?:\w\s*){0,3}|[是为為成叫はがも]|から|[은는이가건게요고도])\s*$")
_DIGIT_OF = {**dict(zip("zero one two three four five six seven eight nine".split(), "0123456789")),
             **dict(zip("零一二三四五六七八九", "0123456789")), "〇": "0", "幺": "1", "两": "2", "兩": "2"}
_LETTERS = re.compile(r"[^\W\d_]{1,20}(?:['’\-][^\W\d_]{1,20})*")


def _tokens(view: str) -> "list[str]":
    return [t for t in (w.strip(".,!?;:…。、\"“”„«»'‘’`*~|()[]{}<>「」『』=") for w in view.split()) if t]


def _plain(token: str) -> bool:
    return bool(re.fullmatch(r"\d{1,2}", token)
                or _LETTERS.fullmatch(token) and (token[1:] == token[1:].lower() or token == token.upper()))


def _only_talk(text: str, tokens: "list[str]") -> bool:
    """A turn with no room for a name or a value: nothing but fillers, or a plain question that starts as one."""
    return (all(t.lower() in _FILLERS for t in tokens) and any(t.lower() not in ("one", "a", "i") for t in tokens)
            or bool(_QUESTION.fullmatch(text)) and all(map(_plain, tokens)))


def _too_long_a_number(word: str, turn: str) -> bool:
    """A number of three digits or more in `word`: no year, and not one such as 100元 when the whole turn is a long
    sentence with no other such number that speaks of no secret and no code, and the number is no answer."""
    word, text = (re.sub(r"\d{4}[年년]", "年", t) for t in (word, turn))
    if not re.search(r"\d{3}", word):
        return False
    numbers = [n for n in _DIGITS.finditer(text) if re.search(r"\d{3}", n[0])]
    letters = sum(c.isalpha() and c not in _NUMERALS for c in grammar._EAST_ASIAN.findall(text))
    return not (len(numbers) == 1 and _WITH_UNIT.match(text, numbers[0].start())
                and letters >= 10 and not _ANSWERS.search(text[:numbers[0].start()]) and not grammar._SECRET_EAST_ASIAN.search(text) and not _OF_A_CODE.search(text))


def _odd(word: str, said: str = "") -> bool:
    """A word no sentence has: letters with digits or signs in it, no time of day. Chinese and Japanese have no spaces,
    so there what stands between their letters counts, a longer number too. `said`: the whole turn, if it is more."""
    if not grammar._EAST_ASIAN.search(word):
        return bool(re.search(r"[^\W\d_]", word) and not _LETTERS.fullmatch(word)
                    and not re.fullmatch(r"\d{1,2}(?::?\d\d)?[ap]m", word, re.IGNORECASE))
    between = [t for part in grammar._EAST_ASIAN.split(word) for t in _tokens(part)]
    return bool(_DIGITS_READ_OUT.search(word) or _too_long_a_number(word, said or word) or any(map(_odd, between)))


def _ordinary(word: str, said: str = "") -> bool:
    """A word of a sentence: not one letter, not a number. `said` as for _odd."""
    if grammar._EAST_ASIAN.search(word):
        return not _odd(word, said) and not re.fullmatch(f"[{_NUMERALS}]+", word)
    return bool(_LETTERS.fullmatch(word)) and _plain(word) and len(word) > 1


def _on_its_own(tokens: "list[str]", turn: str) -> bool:
    """A turn that is little but one odd word, no name behind another word; Chinese or Japanese words don't count."""
    said = [t for t in tokens if t.lower() not in _FILLERS]
    return sum(not grammar._EAST_ASIAN.search(t) for t in said) <= 2 and any(_odd(t, turn) and not (n and _a_name(t)) for n, t in enumerate(said))


def _spelled(tokens: "list[str]") -> bool:
    """Letters said one by one, or digits, one by one or in groups, with a sign in between or not."""
    return bool(tokens) and all(_DIGITS.fullmatch(t) or t.lower() in _SIGNS or len(t) == 1 and not _ordinary(t) for t in tokens)


def _a_name(token: str) -> bool:
    return len(token) > 1 and bool(grammar._PLAIN_NAME.fullmatch(token))


def _only_a_name(tokens: "list[str]") -> bool:
    """One name as it is typed, or one spelled out."""
    return len(tokens) == 1 and _a_name(tokens[0]) or all(
        len(t) == 1 and t.isalnum() or _a_name(t) and "_" not in t or t.lower() in _SIGNS for t in tokens)


def _after(waiting: str, tokens: "list[str]") -> str:
    """What is still waited for once these words were said while `waiting`."""
    said = [t for t in tokens if t.lower() not in _FILLERS]
    if not said:
        return waiting
    if waiting == REST:
        return REST
    if _only_a_name(said):
        return VALUE
    named = _a_name(said[0])
    of_a_name = waiting == NAME and (not named or _names_a_secret(said[1:]))  # "API key", "the OpenAI key"
    if not all(_plain(t) or of_a_name and _LETTERS.fullmatch(t) for t in (said[1:] if named else said)):
        return REST
    if of_a_name and named:
        return VALUE
    if waiting == NAME:
        return REST if named or len(said) > 6 else VALUE
    return VALUE if _names_a_secret(said) else REST


def _names_a_secret(tokens: "list[str]") -> bool:
    return bool(grammar._SECRET_WORDS & {t.lower() for t in tokens} or grammar._SECRET_EAST_ASIAN.search(" ".join(tokens)))


def _read(text: str) -> "tuple[str, Optional[str]]":
    """(`text` cleaned, what is waited for after it). A command without a value is always removed here, a
    mention of it at the end of the turn too, so that later turns read as turns of their own."""
    cleaned = clean_vault(text)
    view = grammar._seen(text)
    commands = list(grammar._COMMAND.finditer(view))
    if not commands:
        return cleaned, None
    last = commands[-1]
    tokens = _tokens(view[last.end():])
    if grammar._CLEANED_COMMAND.match(text, last.start()) or tokens and tokens[0].lower() in _ABOUT and cleaned == text:
        return cleaned, None
    if not tokens and _ASKED_ABOUT.search(view[:last.start()]):
        return cleaned, None
    complete = _a_name(tokens[0]) and _QUOTED.match(view, last.end()) if tokens else None
    waiting = REST if complete else _after(NAME, tokens)
    if waiting != REST and cleaned == text:
        named = tokens[0] if tokens and _a_name(tokens[0]) else "[name]"
        cleaned = f"{text[:last.start()]}vault set {named} {grammar.NOT_HERE}"
    return cleaned, waiting


_SAID_AS_NOTHING = (*_SIGNS, "minus", "capital")


def _names_a_key(tokens: "list[str]") -> bool:
    return _names_a_secret(tokens) or any("_" in t and _a_name(t) for t in tokens)


_GIVING = ("is", "to", "as", "be", "it's", "it’s")


def _given(tokens: "list[str]") -> "dict[int, bool]":
    """Which odd words a sentence that names a key gives it ("the password is ..."), and whether the key stands right
    before that "is": else the word may belong to something else. A name is no value."""
    if not _names_a_key(tokens):
        return {}
    turn, out = " ".join(tokens), {}
    for n in range(1, len(tokens)):
        if _odd(tokens[n], turn) and not _a_name(tokens[n]):
            if grammar._SECRET_EAST_ASIAN.search(tokens[n - 1]):
                out[n] = True
            elif tokens[n - 1].lower() in _GIVING:
                out[n] = n > 1 and _names_a_key(tokens[n - 2:n - 1])
    return out


def _read_out(token: str) -> bool:
    return token.lower() in _DIGIT_OF or token.lower() in _SAID_AS_NOTHING


def _talk(tokens: "list[str]", turn: str) -> bool:
    """A word of a sentence stands in it; a digit or a sign said as a word is none."""
    return any(_ordinary(t, turn) and not _read_out(t) for t in tokens)


def _worth(tokens: "list[str]", formed: bool) -> "Optional[bool]":
    """Whether these words, once removed, are looked for in later turns: None, no: too short or too ordinary to tell
    from talk; True, in everyone's; False, in all but the user's, who may only be asking again. `formed`: the
    command itself said that this is its value."""
    said = "".join(_DIGIT_OF.get(t.lower()) or "".join(_DIGIT_OF.get(c, c) for c in t if c.isalnum())
                   for t in tokens if len(tokens) == 1 or t.lower() not in _SAID_AS_NOTHING)
    turn = " ".join(tokens)
    if said.isdigit():
        return None if len(said) < 4 or re.fullmatch(r"(?:19|20)\d\d", said) else formed or len(said) > 5
    if not _talk(tokens, turn) and (formed or any(_odd(t, turn) or t.isdigit() or _read_out(t) for t in tokens)):
        return True if len(said) > 4 else None
    # Mostly digits and signs read out, three or more of them, and nothing longer than a piece of a value: "ab eight one dash cd".
    apart = sum(_read_out(t) or _odd(t, turn) for t in tokens)
    if len(said) > 4 and apart > 2 and 2 * apart >= len(tokens) and all(len(t) < 4 or _read_out(t) or _odd(t, turn) for t in tokens):
        return False
    return formed if len(said) >= (6 if grammar._EAST_ASIAN.search(said) else 12) else None


# Fillers that a request begins with, and a digit: they are no talk around a value. And what is, before one ("no, ...", "api key ...").
_ASKS = frozenset("one check find look looking get tell give".split())
_BEFORE_IT = (_FILLERS - _ASKS) | grammar._SECRET_WORDS | {"api", "no", "not", "actually", "sorry"}


def _core(tokens: "list[str]") -> "list[str]":
    """The words without the talk around them ("it is ...", "... please")."""
    while tokens and (tokens[0].lower() in _BEFORE_IT or len(tokens) > 1 and _a_name(tokens[0])):
        tokens = tokens[1:]
    while tokens and tokens[-1].lower() in _FILLERS - _ASKS:
        tokens = tokens[:-1]
    return tokens


class _Removed:
    """What was taken out of a call's turns and is worth looking for: (its words, as for _worth)."""

    def __init__(self) -> None:
        self.found: "list[tuple[str, bool]]" = []
        self._parts: "list[list[str]]" = []

    def _add(self, tokens: "list[str]", formed: bool = False, unsure: bool = False) -> None:
        worth = _worth(tokens, formed)
        if worth is not None:
            self.found.append((" ".join(tokens), worth and not unsure))

    def command(self, text: str) -> None:
        """The commands in `text`: as typed, else as an address holds them, each part of one on its own."""
        typed = grammar._COMMAND.search(grammar._seen(text))
        if typed:
            self._typed(text)
        held = False
        for word in re.finditer(r"\S+", text):
            if "%" not in word[0] and "+" not in word[0]:
                continue
            for part in re.split("[&#]", word[0]):  # before its codes are read: an encoded & belongs to a value
                part = grammar._without_codes(part)[0]
                if grammar._COMMAND.search(grammar._seen(part)):
                    held = True
                    self._typed(part)
                    self._behind(part, text[word.end():])
        if not typed and not held:
            self._typed(grammar._without_codes(text)[0])

    def _behind(self, part: str, after: str) -> None:
        """The value of a command that ends with `part`, or with its name, in the words `after` it."""
        view = grammar._seen(part)
        said = _tokens(view[[*grammar._COMMAND.finditer(view)][-1].end():])
        if len(said) > 1 or said and not _a_name(said[0]):
            return
        words = _tokens(grammar._seen(after))
        words = words[1:] if not said else words
        if words and (_odd(words[0]) or words[0].isdigit()):
            self._add(words[:1], formed=True)

    def _typed(self, text: str) -> None:
        self._parts = []
        formed: "list[str]" = []
        grammar.replace_commands(text, lambda c: formed.append(c.value) if c.value else None)
        for value in formed:
            tokens = _tokens(grammar._seen(value))
            self._add(tokens, formed=True)
            self._parts = [] if any(map(_ordinary, tokens)) else [tokens]
        if not formed:
            view = grammar._seen(text)
            typed = [*grammar._COMMAND.finditer(view)]  # none, when something else was taken out of the text
            self.turn(_tokens(view[typed[-1].end():]) if typed else [], begins=True)

    def turn(self, tokens: "list[str]", begins: bool = False, awaited: bool = True) -> None:
        """The words of a withheld turn, or those behind a command: `begins`, so the first may be the value. When none was
        `awaited` and no key is named, it may as well be an ordinary answer."""
        core, given = _core(tokens), _given(tokens)
        unsure = not awaited and not _names_a_key(tokens)
        for n, sure in given.items():
            self._add([tokens[n]], unsure=not (sure or awaited))
        if not core or _only_a_name(core) and not _spelled(core):
            return
        turn = " ".join(core)
        talk = _talk(core, turn) and not _spelled(core)
        if not (talk and _names_a_secret(core)):  # "my wifi password": a name, no value
            self._add(core, unsure=unsure)
        if len(core) > 1:
            for n, token in enumerate(core):
                if _odd(token, turn) and not _a_name(token) and token not in (tokens[g] for g in given):
                    self._add([token], unsure=unsure or talk and not (begins and n == 0))
        self._parts = [] if talk else [*self._parts[-3:], core]
        for n in range(2, len(self._parts) + 1):
            self._add([t for part in self._parts[-n:] for t in part], unsure=unsure)


def clean_turns(turns: "list[tuple[str, str]]") -> "tuple[list[str], list[bool], bool]":
    """(each turn cleaned, which of them were withheld whole, whether the command must still be known: a name or
    a value may follow, or one just given may be corrected). `turns` are (role, text); only a `user` turn can
    hold the command's parts."""
    return _clean(turns)[:3]


def _clean(turns: "list[tuple[str, str]]") -> "tuple[list[str], list[bool], bool, bool]":
    """clean_turns, and whether any later turn may still be withheld, after the end of a wait too."""
    return _clean_and_collect(turns)[:4]


def _clean_and_collect(turns: "list[tuple[str, str]]") -> "tuple[list[str], list[bool], bool, bool, list[tuple[str, bool]]]":
    """_clean, and what was removed and is worth looking for in later turns, as _worth says."""
    removed = _Removed()
    cleaned, withheld, waiting, waited, passed, left, ran_out, spelled = [], [], None, 0, 0, 0, False, False
    for role, text in turns:
        clean, then = _read(text) if grammar.names_the_command(text) else (text, None)
        hide, waited_for = False, waiting
        if role != "user":
            waiting = LATER if waiting == REST else waiting  # a pause inside a value has no answer in it
        elif waiting in (REST, LATER):
            seen = grammar._seen(text)
            tokens = _tokens(seen)
            broken_off = tokens and not any(_ordinary(t, seen) for t in tokens)
            in_pieces = _spelled(tokens) and (spelled or len(tokens) > 2)
            hide = bool(waiting == REST and broken_off or _on_its_own(tokens, seen) or in_pieces or _given(tokens))
            left = LATER_TURNS if hide else left - 1  # each more turn of it looks like a value, so talk ends this
            waiting, spelled = (REST if hide else LATER) if left else None, hide and _spelled(tokens)
        elif waiting:
            tokens = _tokens(grammar._seen(text))
            hide = then is not None or not _only_talk(text, tokens)
            still = _after(waiting, tokens) if hide else waiting
            if hide and all(map(_plain, tokens)):  # talk, or a value of plain words; a question back is neither
                still = waiting if text.rstrip()[-1:] in tuple("?？") else LATER if still == REST else still
            waited, passed, spelled = waited + hide, passed + (not hide), hide and _spelled(tokens)
            ended = still in (NAME, VALUE) and (waited == WAIT_TURNS or waited + passed == 2 * WAIT_TURNS)
            waiting, left, ran_out = LATER if ended else still, LATER_TURNS, ended and not spelled
        if then and role == "user":
            waiting, waited, passed, left, ran_out = then, 0, 0, LATER_TURNS, False
            spelled = then == REST and _spelled(_tokens(grammar._seen(text))[-1:])
        if clean != text:
            by = removed if role == "user" else _Removed()  # a value in parts is the user's own
            by.command(text)
            removed.found += by.found if by is not removed else []
        elif hide:
            removed.turn(tokens, awaited=waited_for in (VALUE, REST))
        cleaned.append(WITHHELD if hide else clean)
        withheld.append(hide)
    return cleaned, withheld, waiting is not None and not ran_out, waiting is not None, removed.found


def clean_text(text: str) -> dict:
    """One text on its own, by the grammar, and what was removed from it as _clean_and_collect says."""
    cleaned, removed = clean_vault(text), _Removed()
    if cleaned != text:
        removed.command(text)
    return {"text": cleaned, "removed": removed.found}


if __name__ == "__main__":  # `text`: a text in, clean_text out. Else a JSON list of [role, text] in; what _clean_and_collect answers out
    import json
    import sys
    if sys.argv[1:] == ["text"]:
        print(json.dumps(clean_text(sys.stdin.buffer.read().decode("utf-8", "replace"))))
        sys.exit()
    done, hidden, more, watch, taken = _clean_and_collect([(role, text) for role, text in json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))])
    print(json.dumps({"texts": done, "withheld": hidden, "open": more, "waiting": watch, "removed": taken}))
