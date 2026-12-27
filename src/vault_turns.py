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
# like a unit (元気, 本来, 分开, 원래) is none; the list of those words cannot be complete.
_WITH_UNIT = re.compile(r"\d{3}(?=[块塊円圆圓枚册冊頁页箱杯瓶盒]"
                        r"|[張张](?!先生|小姐|女士|老[师師]|医生|さん|[总總貼贴口开力])|元(?![气気氣來来旦素々])"
                        r"|人(?![家们們間间生気气事民类類力員员])|[個个](?![人别別性])"
                        r"|本(?![来來人身当當日物周週月年社店校部次场場地案])|分(?![か开開别別享成为為给給])"
                        r"|名(?![字前单單义義称稱片古刺札])|美元|美金|[欧歐]元"
                        r"|원(?![래하인본장])|명(?![령함의단절])|장(?![소난부님기미])|개(?![인발]))")
# A turn that speaks of a code, of a part of one or of noting it down: no number in it is taken for an ordinary one.
_OF_A_CODE = re.compile(r"[码碼位桁段密]|数字|數字|(?<!\d)[号號]|[验驗][证證]|認[証證]|认证|暗[証号號]|授[权權]|コード|ナンバー|ピン(?![クチト])"
                        r"|번호|자리|숫자|코드|비번|비밀|인증|핀(?!란드)|(?<![a-z])(?:pin|code|cvv|cvc|otp)(?![a-z])"
                        r"|[前后後背反正]面|裏|뒷면|앞면|刚才|剛才|さっき|방금|再[说說]|もう一度|다시|剩下|[最末][后後尾]|结尾|結尾|[开開][头頭]|接下[来來]|[记記](?:一下|下|住|录|錄)"
                        r"|最初|残り|続き|次[はに]|つぎは|メモ|覚え|나머지|마지막|다음은|앞은|뒤는|메모|기억|적어", re.IGNORECASE)
# What stands before a number that may be an answer: "is" or what marks a topic, or fewer than four letters since the
# last comma or full stop. A request has said more by then.
_ANSWERS = re.compile(r"(?:(?:^|[^\w\s])\s*(?:\w\s*){0,3}|[是为為成叫はがも]|から|[은는이가건게요고도])\s*$")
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
    """A turn that is little but one odd word; Chinese or Japanese words beside it don't count."""
    said = [t for t in tokens if t.lower() not in _FILLERS]
    return sum(not grammar._EAST_ASIAN.search(t) for t in said) <= 2 and any(_odd(t, turn) for t in said)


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


def clean_turns(turns: "list[tuple[str, str]]") -> "tuple[list[str], list[bool], bool]":
    """(each turn cleaned, which of them were withheld whole, whether the command must still be known: a name or
    a value may follow, or one just given may be corrected). `turns` are (role, text); only a `user` turn can
    hold the command's parts."""
    return _clean(turns)[:3]


def _clean(turns: "list[tuple[str, str]]") -> "tuple[list[str], list[bool], bool, bool]":
    """clean_turns, and whether any later turn may still be withheld, after the end of a wait too."""
    cleaned, withheld, waiting, waited, passed, left, ran_out, spelled = [], [], None, 0, 0, 0, False, False
    for role, text in turns:
        clean, then = _read(text) if grammar.names_the_command(text) else (text, None)
        hide = False
        if role != "user":
            waiting = LATER if waiting == REST else waiting  # a pause inside a value has no answer in it
        elif waiting in (REST, LATER):
            seen = grammar._seen(text)
            tokens = _tokens(seen)
            broken_off = tokens and not any(_ordinary(t, seen) for t in tokens)
            in_pieces = _spelled(tokens) and (spelled or len(tokens) > 2)
            hide = bool(waiting == REST and broken_off or _on_its_own(tokens, seen) or in_pieces)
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
        cleaned.append(WITHHELD if hide else clean)
        withheld.append(hide)
    return cleaned, withheld, waiting is not None and not ran_out, waiting is not None


if __name__ == "__main__":  # a JSON list of [role, text] in; what _clean answers out
    import json
    import sys
    done, hidden, more, watch = _clean([(role, text) for role, text in json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))])
    print(json.dumps({"texts": done, "withheld": hidden, "open": more, "waiting": watch}))
