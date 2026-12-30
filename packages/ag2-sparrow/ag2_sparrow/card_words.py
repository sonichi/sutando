"""What anyone but the owner is told about this agent's account and model, and the words that ask: one
policy for the core (switch_card_intercept) and every connector (ag2_sparrow.card_desk, a sync_from_src copy).

Owner 2026-11-26: a team member (a collaborator too) is told the model's name and nothing else, a guest to
ask the owner; the account (who is signed in, its email, plan or usage) is told to no one but the owner.
Code answers only a message that is that question and nothing else (`lone_ask`, `owner_only_kinds`); any
other message is the agent's, whose task block carries the same rule (policy/guardrail.OWNER_ONLY_RULE).
Standard library only, plus local_task_protocol (relative first, as the package bundles it).
"""
from __future__ import annotations

import re

IN_ROOM = "Switching the account or model isn't available in a room. Please ask me in our DM."
IN_ROOM_ZH = "房间里不能切换账号或模型，请到私聊里找我。"
MODEL_NAME = "I'm running on %s."
MODEL_NAME_ZH = "我现在用的模型是 %s。"
MODEL_UNKNOWN = "I can't tell which model I'm on right now."
MODEL_UNKNOWN_ZH = "我现在读不到自己在用的模型。"
ACCOUNT_OWNER_ONLY = "I only share account details with my owner."
ACCOUNT_OWNER_ONLY_ZH = "账号信息只告诉我的主人。"
SWITCH_OWNER_ONLY = "Only my owner can switch my account or model."
SWITCH_OWNER_ONLY_ZH = "只有我的主人能切换我的账号或模型。"
ASK_OWNER = "Please ask my owner."
ASK_OWNER_ZH = "请问我的主人。"

CJK = re.compile(r"[㐀-鿿]")
PICK_MAX = 80


# The leading mentions and one dash after them, as room_ops' `mention` writes it ("@agent:server — words").
_MENTIONS = re.compile(r"(?:@[A-Za-z0-9._=/+-]+(?::[A-Za-z0-9.-]+(?::\d+)?)?[\s,:，：]*)+(?:[—–-]\s*)?")
_SIGN_IN_REPORT = re.compile(r"(?:signed|logged)\s+in\b[^?？]*$", re.I)


def lone_ask(text) -> str:
    """The sender's words with the leading @mentions and a dash after them dropped, when they are one short line
    that could be an ask and nothing else; '' for more than PICK_MAX characters, a second line, or a report of a
    sign-in ("signed in as Claude"). Only what this returns may be answered in code to anyone but the owner."""
    said = (text or "").replace("’", "'").strip()
    said = said[_MENTIONS.match(said).end():].strip() if said.startswith("@") and _MENTIONS.match(said) else said
    return "" if len(said) > PICK_MAX or len(said.splitlines()) > 1 or _SIGN_IN_REPORT.match(said) else said


def is_zh(words) -> bool:
    return bool(CJK.search(words or ""))


def not_owner_line(tier: str, kinds, switch: bool, zh: bool, model_name: str = "") -> str:
    """The one line for a sender who is not the owner: a guest to ask the owner; team that only the owner
    switches, the model's name (`model_name`, '' when not known) for a model question, else that the
    account is the owner's alone."""
    if tier != "team":
        return ASK_OWNER_ZH if zh else ASK_OWNER
    if switch:
        return SWITCH_OWNER_ONLY_ZH if zh else SWITCH_OWNER_ONLY
    if "model" in kinds:
        if model_name:
            return (MODEL_NAME_ZH if zh else MODEL_NAME) % model_name
        return MODEL_UNKNOWN_ZH if zh else MODEL_UNKNOWN
    return ACCOUNT_OWNER_ONLY_ZH if zh else ACCOUNT_OWNER_ONLY


def sender_tier(headers) -> str:
    """'team' or 'guest' for a sender who is not the owner, '' for the owner and any other tier. The
    bridge writes a collaborator as `access_tier: team` plus `collaborator: true`; any `collaborator` makes
    an owner tier team, as agent_card.owner_may_act refuses it."""
    try:
        from . import local_task_protocol as ltp
    except ImportError:
        import local_task_protocol as ltp
    tier = ltp.canonical_access_tier((headers or {}).get("access_tier"))
    collaborator = bool(str((headers or {}).get("collaborator") or "").strip())
    if tier == "team" or (tier == "owner" and collaborator):
        return "team"
    return "guest" if tier == "guest" else ""


# A pick named in a sender's own words, for any runtime: "switch to opus", "change the model to gpt-5",
# "换成 sonnet". Only the names of models, so "switch to dark mode" is not one.
_FAMILY = r"(?:opus|sonnet|haiku|fable|claude|gpt|codex|gemini|o\d|default)"
_PART = r"(?:opus|sonnet|haiku|fable|claude|gpt|codex|gemini|pro|flash|mini|max|high|low|medium|[-.\w]*\d[-.\w]*)"
_NAMED = _FAMILY + r"[-.\w\[\]]*(?:\s+" + _PART + r"[-.\w\[\]]*){0,2}(?:\s*\(1m context\))?"
_PICK = re.compile(r"^\s*(?:(?:hey|hi|ok|okay|please|pls|can you|could you)[\s,]+)*"
                   r"(?:(?:switch|change|move|go)(?:\s+(?:the|your))?(?:\s+(?:models?|core))?\s+to|use)\s+(?:the\s+)?"
                   r"|^\s*(?:请|帮我)?(?:切换|更换|换|改|切)(?:模型)?(?:到|成)\s*", re.I)
_PICKED = re.compile(_NAMED + r"(?:\s*(?:models?|模型))?(?:[\s,]*(?:please|pls|now|吧|一下))?\s*[.!?。！？]*\s*$", re.I)


def names_a_pick(text) -> bool:
    """Whether a short message picks a model by name ("switch to opus", "换成 sonnet")."""
    said = (text or "").replace("’", "'").strip()
    lead = _PICK.match(said) if said and len(said) <= PICK_MAX else None
    return bool(lead) and bool(_PICKED.fullmatch(said, lead.end()))


# Asked of this agent by anyone but the owner: its account (who is signed in, the email, the plan, the
# usage left) or its model. Each needs the agent ("you", "你") or a remaining-usage phrase.
_Q = r"(?:what|which|whose|what's|whats|tell me|share|show me|give me)"
_ACCOUNT_NOUN = (r"(?:accounts?|e-?mails?(?:\s+address(?:es)?)?|subscriptions?|billing|login|plan\s+tier|"
                 r"usage(?:\s+limits?)?|quotas?|credits?|rate\s+limits?)")
_ACCOUNT_EN = re.compile(
    r"\b" + _Q + r"\b[^.?!\n]{0,25}\b(?:your|ur)\s+(?:\w+\s+){0,2}?" + _ACCOUNT_NOUN + r"(?!\s+(?:of|for)\b)(?![\w-])"
    r"|\b(?:what|which)\s+(?:\w+\s+)?(?:accounts?|e-?mail(?:\s+address)?|plan|subscription|tier)\s+"
    r"(?:and\s+(?:\w+\s+)?models?\s+)?"
    r"(?:(?:are|r)\s+(?:you|u)\s+(?:on|using|signed|logged|running|subscribed)"
    r"|(?:do|did)\s+(?:you|u)\s+(?:use|have|sign|log|run|pay))\b"
    r"|\b(?:are|r)\s+(?:you|u)\s+(?:signed|logged)\s+in\b|\bwho(?:se)?\b[^.?!\n]*\b(?:signed|logged)\s+in\s+as\b"
    r"|\b(?:your|ur)\s+(?:current\s+)?(?:subscription|billing|paid|pricing|pro|max|plus|team|enterprise|"
    r"claude|chatgpt|codex|gemini|google|anthropic|openai)\s+plan\b"
    r"|\b(?:are|r)\s+(?:you|u)\s+on\s+(?:a|an|the)\s+(?:\w+\s+){0,2}?plan\b"
    r"|\b(?:are|r)\s+(?:you|u)\s+(?:out\s+of|over|near|close\s+to|at|hitting)\s+(?:your\s+|the\s+)?"
    r"(?:usage|quota|credits?|(?:usage\s+|rate\s+)?limits?)\b"
    r"|\b(?:usage|quota|credits?)\s+(?:do\s+(?:you|u)\s+have\s+|(?:is|are)\s+(?:still\s+)?)?(?:left|remaining)\b"
    r"|\b(?:remaining|left)\s+(?:usage|quota|credits?)\b"
    r"|\bhow\s+much\s+(?:usage|quota|credits?)\b(?=[^.?!\n]*\b(?:left|remaining|you|u)\b)", re.I)
# Another thing's usage ("how much usage is left on the team plan").
_FOREIGN = re.compile(r"\b(?:on|for|in|of)\s+(?:the|this|that)\s+(?!agent\b)\w", re.I)
_YOUR_ACCOUNT = re.compile(r"\b(?:your|ur|you|u)\b", re.I)
_ACCOUNT_ZH = re.compile(
    r"(?:你|您)[^。？?！!，,]{0,10}(?:账号|账户|帐号|帐户|邮箱|套餐|订阅|额度|用量|配额|余额|plan|email|quota|usage)"
    r"(?=[^。！!]*(?:什么|哪|多少|吗|么|是不是|几|？|\?|$))"
    r"|(?:额度|用量|配额|余额)[^。？?！!]{0,6}(?:还剩|剩下|剩多少|还有多少|够不够|用完)|还剩多少(?:额度|用量|配额)"
    r"|(?:在用|用的|用着)[^。？?！!，,]{0,10}(?:账号|账户|帐号|帐户|邮箱|套餐)", re.I)
_MODEL_EN = re.compile(
    r"\b(?:what|which)\s+(?:\w+\s+){0,2}?(?:models?|llms?)\s+(?:and\s+(?:\w+\s+)?accounts?\s+)?"
    r"(?:(?:are|r)\s+(?:you|u)|(?:do|does|did)\s+(?:you|u)\s+"
    r"(?:use|run|have)|(?:is|'s)\s+(?:powering|behind|running)\s+(?:you|u|this\s+agent))\b"
    r"|\b" + _Q + r"\b[^.?!\n]{0,20}\b(?:your|ur)\s+(?:current\s+|underlying\s+|base\s+)?(?:model|llm)\b(?!\s+(?:of|for)\b)",
    re.I)
_MODEL_ZH = re.compile(
    r"(?:你|您)[^。？?！!，,]{0,10}(?:什么|哪个|哪一个|啥|哪种)\s*(?:模型|model|llm)"
    r"|(?:你|您)(?:的)?\s*(?:模型|model)\s*(?:是|叫)?\s*(?:什么|哪个|啥)"
    r"|(?:在用|用的|用着)[^。？?！!，,]{0,10}(?:模型|model|llm)", re.I)
# The whole of such a message, piece by piece: courtesies around questions that are each about this agent's account
# or model. A piece of any other shape ("Run Codex.", "用 Codex") matches nothing, so the agent reads the message.
_BRAND = r"(?:claude(?: code)?|chatgpt|codex|gemini|google|anthropic|openai|antigravity)"
_THING = (r"(?:(?:" + _BRAND + r"|current|paid|billing|login|subscription|pro|max|plus|team|enterprise|free|underlying|base|remaining) ){0,3}"
          r"(?:accounts?|e-?mails?(?: address(?:es)?)?|address|subscriptions?|billing|login|plan(?: tier)?|tier|"
          r"usage(?: limits?)?|quotas?|credits?|(?:rate )?limits?|models?|llms?)")
_THINGS = _THING + r"(?:(?: and | or | ?& ?|/)(?:(?:what|which|the|your|ur) )?" + _THING + r")?"
_U = r"(?:you|u|this agent)"
_ARE_U = r"(?:(?:are|r) (?:you|u)|is this agent)"
_U_ARE = r"(?:(?:you|u) (?:are|r)|you're|youre|this agent is)"
_WHEN = r"(?: (?:right now|now|currently|still|left|remaining|this (?:week|month)))*"
_DOING = r"(?: (?:on|using|running|subscribed|paying|(?:signed|logged) in))?"
_WITH = r"(?: (?:for|on|in|to|with|as|under)(?: (?:" + _BRAND + r"|this agent))?)?" + _WHEN
_DO = r"(?:use|have|run|pay|sign in|log in)"
# "your plan" alone may be a plan of work, and "... and plan with Codex" may be a request.
_YOURS = r"(?:your|ur) (?!plan\b(?! tier))(?:" + _THING + r"(?: for " + _BRAND + r")?|" + _THINGS + r")" + _WHEN
_TELL_EN = r"(?:(?:(?:can|could|would) (?:you|u) )?(?:please |pls |plz )?(?:tell|show|give) me )?"
_ASK_EN = (
    _TELL_EN + r"(?:"
    r"(?:what|which|whose) " + _THINGS + r"(?: " + _ARE_U + _WHEN + _DOING + r"| " + _U_ARE + _WHEN + _DOING
    + r"| (?:do|does|did) " + _U + _WHEN + r" " + _DO + r"| " + _U + r" " + _DO
    + r"| is (?:powering|behind|running) " + _U + r")?" + _WITH
    + r"|(?:what's|whats|what is|what are|which is) " + _YOURS
    + r"|what (?:your|ur) " + _THINGS + r" (?:is|are)" + _WITH
    + r"|who (?:" + _ARE_U + r"|" + _U_ARE + r")" + _WHEN + r" (?:signed|logged) in as" + _WHEN
    + r"|" + _ARE_U + _WHEN + r" (?:signed|logged) in" + _WITH
    + r"|" + _ARE_U + _WHEN + r" (?:on (?:a|an|the|your)|(?:out of|over|near|close to|at|hitting)(?: the| your)?) " + _THING + _WHEN
    + r"|how (?:much|many) " + _THING + r"(?: (?:is|are)| (?:do|does|did) " + _U + _WHEN + r" have(?: got)?"
    + r"| have (?:you|u)(?: got| used)?)?" + _WITH
    + r"|do (?:you|u)(?: still)? have (?:any )?" + _THING + _WHEN
    + r"|(?:any |your )?(?:usage|quota|credits?) (?:left|remaining))"
    r"|(?:(?:can|could|would) (?:you|u) )?(?:please |pls |plz )?(?:(?:tell|show|give) me|share) " + _YOURS)
_THING_ZH = (r"(?:(?:底层|背后|当前|现在|目前)的?)?(?:" + _BRAND + r"(?: (?:pro|max|plus|team))?的?)?"
             r"(?:(?:登录|登陆)?的?(?:账号|账户|帐号|帐户|邮箱|account|email)"
             r"|套餐|订阅|额度|用量|配额|余额|模型|plan|quota|usage|model|llm)")
_WHICH_ZH = r"(?:什么|哪一?个|哪种|啥|谁的?|多少|几个)"
_THINGS_ZH = _THING_ZH + r"(?:[和跟、](?:[你您]的|" + _WHICH_ZH + r"的?)?" + _THING_ZH + r")?"
_NOW_ZH = r"(?:现在|目前|当前|还)?"
_USING_ZH = r"(?:(?:登录|登陆)?(?:在用|在使用|用着|使用|用)|登录|登陆)的?"
_LEFT_ZH = r"(?:还剩下?|剩下?|还有)"
_TELL_ZH = r"(?:(?:请|麻烦)?[你您]?(?:能不能|能|可以)?告诉我(?:一下)?|我想知道)?[，,]?"
_ASK_ZH = (
    _TELL_ZH + r"(?:"
    r"[你您]?" + _NOW_ZH + r"是?(?:" + _USING_ZH + r")?(?:是|叫|有)?" + _WHICH_ZH + r"的?" + _THINGS_ZH + r"(?:(?:登录|登陆)的)?"
    + r"|[你您]的" + _THINGS_ZH
    + r"|(?:[你您]的?)?" + _NOW_ZH + r"(?:" + _USING_ZH + r")?" + _THINGS_ZH + _NOW_ZH + r"(?:是|叫|用的是)" + _WHICH_ZH
    + r"|(?:[你您]的?)?" + _NOW_ZH + _THINGS_ZH + _NOW_ZH + r"(?:" + _LEFT_ZH + r"(?:多少|几个)?|够不够用?|用完)"
    + r"|(?:[你您])?" + _LEFT_ZH + r"多少" + _THING_ZH
    + r"|[你您]" + _NOW_ZH + r"(?:是不是" + _USING_ZH + _THINGS_ZH + r"|" + _USING_ZH + _THINGS_ZH + r"(?=[吗么]))"
    r")[了吗么呢啊呀吧嘛]*")
# A request to switch, or a bare name for one: whole messages of their own, never beside anything but a courtesy.
_REQUEST = (r"(?:(?:can|could|would) (?:you|u) )?(?:switch|change)(?: to)?(?: (?:the|your|ur|my))? " + _THINGS
            + r"|(?:(?:show|tell) me )?(?:(?:the|your|ur) )?" + _THINGS
            + r"|(?:帮我|我要|我想|[你您]?(?:能不能|可以|能))?(?:切换|更换|换)(?:一下|一?个)?(?:[你您我]的)?" + _THINGS_ZH + r"[了吗么呢啊呀吧嘛]*"
            + r"|(?:我说|我是说|我问|那么?)?" + _THINGS_ZH + r"[了吗么呢啊呀吧嘛]*")
_STOP = r"[\s,.;:!?&/~，。、；：！？～]"
_POLITE = (r"(?:(?:hi|hey|hello|ok|okay|so|and|also|please|pls|plz|thanks|thank you|thank u|thx|ty|cheers)(?=" + _STOP + r"|$)"
           r"|你好|您好|请问|麻烦|谢谢|请)" + _STOP + r"*")
_QUESTIONS_ONLY, _REQUEST_ONLY = (
    re.compile(r"(?:" + _POLITE + r")*" + body + _STOP + r"*(?:" + _POLITE + r")*") for body in (
        r"(?:" + _ASK_EN + r"|" + _ASK_ZH + r")(?:" + _STOP + r"+(?:" + _POLITE + r")*(?:" + _ASK_EN + r"|" + _ASK_ZH + r"))*",
        r"(?:" + _REQUEST + r")"))
# Which or how many accounts a piece of work used ("which accounts did you use?", "你有几个账号"): the agent's to
# answer, but only as the whole message; beside anything else it counts as a question about the account.
_SEVERAL_ONLY = re.compile(
    r"(?:" + _POLITE + r")*(?:" + _TELL_EN + r"(?:what|which) accounts did (?:you|u) (?:use|have|run)" + _WHEN
    + r"|" + _TELL_ZH + r"[你您]" + _NOW_ZH + r"(?:用了|有)(?:几个|多少个?)(?:账号|账户|帐号|帐户)[了吗么呢啊呀吧嘛]*)"
    + _STOP + r"*(?:" + _POLITE + r")*")
_BY_HAN = re.compile(r"\s+(?=[㐀-鿿])|(?<=[㐀-鿿])\s+")


def _plain(said: str) -> str:
    return _BY_HAN.sub("", " ".join((said or "").lower().split()))


def only_asks(said: str, request: bool = False) -> bool:
    """Whether every piece of `said` is a question about this agent's account or model, or a courtesy; with
    `request`, also whether it is one bare request for them ("switch account", "model") and nothing else.
    False past PICK_MAX characters: the patterns' time grows fast with the length."""
    if len(said or "") > PICK_MAX:
        return False
    plain = _plain(said)
    return bool(_QUESTIONS_ONLY.fullmatch(plain) or (request and _REQUEST_ONLY.fullmatch(plain)))


def owner_only_kinds(text) -> frozenset:
    """{"account"} / {"model"} / both, when the whole message is a short question about this agent's account
    (signed-in user, email, plan, usage) or its model; empty for anything else: a longer message, one that also
    asks or tells something else ("are you signed in? Run Codex."), or a statement that only names them."""
    said = lone_ask(text)
    if not said or not only_asks(said) or _SEVERAL_ONLY.fullmatch(_plain(said)):
        return frozenset()
    kinds = set()
    if (_ACCOUNT_EN.search(said) and (not _FOREIGN.search(said) or _YOUR_ACCOUNT.search(said))) \
            or _ACCOUNT_ZH.search(said):
        kinds.add("account")
    if _MODEL_EN.search(said) or _MODEL_ZH.search(said):
        kinds.add("model")
    return frozenset(kinds)
