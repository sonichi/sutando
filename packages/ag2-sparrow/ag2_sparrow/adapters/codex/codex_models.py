"""local Codex's model card: it offers what Codex's own `model/list` names, with no list of its own to go
stale, and takes a model named in the owner's words ("change model to 6.3 astra")."""
from __future__ import annotations

import re

from ... import card_words, model_switch

WORDS_MAX = 60
LISTED_FOR = "listed_for"     # the fingerprint of the account the saved list was read for
_TAIL = re.compile(r"(?:[\s,]*(?:models?|模型|please|pls|now|吧|一下))*[\s.!?。！？]*$", re.I)
_VERSION = re.compile(r"\d+(?:\.\d+)*")


def _parts(text) -> list:
    """A model's id or name as its words: "GPT-6.3-Astra" and "gpt 6.3 astra" are the same three."""
    return re.findall(r"\d+(?:\.\d+)*|[a-z]+", str(text or "").lower())


def read_for(state: dict, account) -> bool:
    """Whether the saved list is the one `account` (a sign-in's fingerprint; None: unreadable) was offered."""
    return account is not None and state.get(LISTED_FOR) == account


class CodexModels(model_switch.ModelSwitch):
    """`account` names the sign-in the server runs on: a saved list counts only for the one it was read for."""

    def __init__(self, *args, account, **kwargs):
        super().__init__(*args, **kwargs)
        self.account = account

    def current_list(self) -> bool:
        return read_for(self.state(), self.account())

    def drop_other_list(self) -> None:
        """Another account's list is not shown on the settings page either."""
        if self.state().get("available") and not self.current_list():
            self.save(available=[])

    def seen(self, offered, current):
        if not self.current_list():
            self.save(**{"available": [], LISTED_FOR: self.account()})
        super().seen(offered, current)

    def _listed(self) -> list:
        return [str(m["id"]) for m in self.offered(self.state())] if self.current_list() else []

    def wanted(self) -> "str | None":
        """The pick, only while Codex lists it: a saved id it does not offer is never put on a turn."""
        wanted = super().wanted()
        return wanted if wanted in self._listed() else None

    def confirmed(self) -> "str | None":
        """The last pick that took, under the same rule."""
        kept = str(self.state().get("confirmed") or "")
        return kept if kept and kept in self._listed() else None

    def named_in(self, words: str) -> str:
        """The id the owner's words name. A model Codex did not list comes back spelled as an id, so the pick
        checks it against a fresh list and says when it cannot be used. '' when the words name no one model."""
        lead = card_words._PICK.match(words) if words and len(words) <= WORDS_MAX else None
        if not lead:
            return ""
        said = _TAIL.sub("", words[lead.end():]).strip()
        parts = _parts(said)
        if not parts or re.sub(r"[\s_.-]+", "", said.lower()) != "".join(parts).replace(".", ""):
            return ""
        core = [p for p in parts if p != "gpt"]
        models = {mid: set(_parts(mid)) for mid in self._listed()}
        families = {p for ps in models.values() for p in ps if p.isalpha()} - {"gpt"}
        # A name is a version with "gpt" or a family ("6.3 astra"), or "gpt" and a family: "use 5" is not one.
        version = any(_VERSION.fullmatch(p) for p in core)
        family = any(p in families for p in core)
        if not core or (version + family + ("gpt" in parts)) < 2:
            return ""
        exact = [mid for mid, ps in models.items() if ps - {"gpt"} == set(core)]
        near = [mid for mid, ps in models.items() if set(core) <= ps]
        if len(exact) == 1 or len(near) == 1:
            return (exact or near)[0]
        # Longer words Codex does not list are a request ("use gpt-6 to write a poem"), left to the model.
        return "" if near or len(core) > 2 else "-".join(["gpt"] + core)
