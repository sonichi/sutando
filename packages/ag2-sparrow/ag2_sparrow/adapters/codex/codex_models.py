"""local Codex's model card: it offers what Codex's own `model/list` names, with no list of its own to go
stale, and takes a model named in the owner's words ("change model to 6.3 astra")."""
from __future__ import annotations

import re
import time
import uuid

from ... import card_ask, card_words, model_switch

WORDS_MAX = 60
LISTED_FOR = "listed_for"     # the fingerprint of the account the saved list was read for
GONE = "gone"                 # the owner's pick while it cannot be used: {"id", "why", "told"}
EXPECTED = "Expected model: %s. The one in use is known after your next message."
NOT_SEEN = "The model in use is known after your next message."
UNLISTED, UNCHECKED = "not offered now", "not checked"
_TAIL = re.compile(r"(?:[\s,]*(?:models?|模型|please|pls|now|吧|一下))*[\s.!?。！？]*$", re.I)
_VERSION = re.compile(r"\d+(?:\.\d+)*")


def _parts(text) -> list:
    """A model's id or name as its words: "GPT-6.3-Astra" and "gpt 6.3 astra" are the same three."""
    return re.findall(r"\d+(?:\.\d+)*|[a-z]+", str(text or "").lower())


def read_for(state: dict, account) -> bool:
    """Whether the saved list is the one `account` (a sign-in's fingerprint; None: unreadable) was offered."""
    return account is not None and state.get(LISTED_FOR) == account


def in_force(state: dict) -> str:
    """The model the next turn asks for: the pick, else the last one that took, else the one a notice said is kept
    (`stay`) while it is listed; with none, the model in use unless Codex moved the turn to it."""
    stay, listed = state.get("stay"), state.get("available")
    kept = stay in [m.get("id") for m in listed if isinstance(m, dict)] if isinstance(listed, list) else False
    return str(state.get("wanted") or state.get("confirmed") or (stay if kept else "")
               or ("" if state.get("moved") else state.get("current")) or "")


class CodexModels(model_switch.ModelSwitch):
    """`account` names the sign-in the server runs on: a saved list counts only for the one it was read for.
    The saved `current` is the model the last completed turn ran on, pick or no pick, else ''; `default` is the
    list's own default, `expected` the model a turn with no pick should run on while none was seen ('': not known)."""

    def __init__(self, *args, account, **kwargs):
        super().__init__(*args, **kwargs)
        self.account = account

    def current_list(self) -> bool:
        return read_for(self.state(), self.account())

    def drop_other_list(self) -> None:
        """Another account's list is not shown on the settings page either."""
        if self.state().get("available") and not self.current_list():
            self.save(available=[])
        if str(self.state().get("current") or "") != self.observed():
            self.save(current="")

    def observed(self) -> str:
        """The saved model in use, if a turn was seen to run on it: an earlier version saved its guess there too."""
        state = self.state()
        current = str(state.get("current") or "")
        return current if current in (state.get("observed"), self._pick(state)) else ""

    def seen(self, offered, default=""):
        if not self.current_list():
            self.save(**{"available": [], LISTED_FOR: self.account()},
                      **({"turned_down": ""} if self.state().get("turned_down") else {}))     # another account's refusal
        super().seen(offered, self.observed())
        if str(self.state().get("default") or "") != str(default or ""):
            self.save(default=str(default or ""))
        self._back()
        if self._listed():
            self._mark(UNLISTED)
            if self.unverified():
                self.save(checked=self.pending(self.state()))

    def unverified(self) -> bool:
        """Whether the pending pick was made on the settings page, which has only the saved list to go by, and
        no list Codex gave since has been read: no turn runs on it, or settles it, until one has."""
        state = self.state()
        coming = self.pending(state)
        return bool(coming) and not state.get("asked_in") and state.get("checked") != coming

    def listed(self, result_file) -> "dict | None":
        """A card or a pick goes by the list Codex just gave for the account signed in, or is refused in words."""
        state = super().listed(result_file)
        if state is None or self._listed():
            return state
        self.answer(result_file, self.quoted(model_switch.UNLISTED) + "\n")
        return None

    def _listed(self) -> list:
        return [str(m["id"]) for m in self.offered(self.state())] if self.current_list() else []

    @staticmethod
    def _pick(state: dict) -> str:
        """The owner's last pick that took; it is kept while Codex does not list it."""
        wanted = str(state.get("wanted") or "")
        return wanted if wanted and state.get("told") == wanted else str(state.get("confirmed") or "")

    def missing(self) -> str:
        """That pick, while no list of this account's names it; '' when it can be used."""
        pick = self._pick(self.state())
        return pick if pick and pick not in self._listed() else ""

    def unchecked(self) -> bool:
        """Whether a saved pick waits for a list that says if this account has it."""
        state = self.state()
        return bool(self._pick(state) or self.pending(state)) and not self._listed()

    def failed(self, mid) -> bool:
        """Whether `mid` is the last pick that did not take, or the model this account refused last."""
        state = self.state()
        return bool(mid) and mid in (state.get("turned_down"), "" if state.get("wanted") else state.get("told"))

    def in_force(self, state: dict) -> str:
        return in_force(state)

    def steady(self, state: dict) -> str:
        """The last model a turn ran on without Codex moving it there."""
        return str(state.get("before") or "") if state.get("moved") else self.observed()

    def keeping(self, configured, option="", but="") -> str:
        """The model later turns run on if the pick `but` does not take, as the notice names it: the last pick that
        took, --model (`option`), the one an earlier notice named, the last one a turn ran on unmoved, else what a
        turn with no pick is given (`fallback`). '' while no turn was seen, or when that cannot be told."""
        state, listed = self.state(), self._listed()
        if not self.observed():
            return ""
        steady = self.steady(state)
        usable = [m for m in (state.get("confirmed"), option, state.get("stay"),
                              "" if steady == state.get("turned_down") else steady)
                  if m and m != but and (m == option or not listed or m in listed)]
        return str(usable[0]) if usable else self.fallback(configured, but) or ""

    def stays(self, state, ran) -> str:
        if ran and ran not in (state.get("confirmed"), self.steady(state), state.get("current")):
            return "My next messages use %s."
        return super().stays(state, ran)

    def staying(self) -> str:
        """The model the owner was told is kept after a pick that did not take, while Codex lists it."""
        stay = str(self.state().get("stay") or "")
        return stay if stay in self._listed() else ""

    def settling(self, wanted: str, ran: str) -> dict:
        if ran == wanted:
            return dict(super().settling(wanted, ran), observed=wanted, stay="", expected="")
        kept = self.state().get("confirmed")
        return {"wanted": "", "confirmed": "" if kept == wanted else kept, "stay": "" if ran == kept else ran}

    def moved(self, ran: str) -> None:
        """Nothing to add: `ran_on` records every completed turn."""

    def turn_down(self, refused: str) -> dict:
        """What is saved when the account refused `refused`: that model goes, any other pick stays."""
        state = self.state()
        kept = {k: "" if state.get(k) == refused else state.get(k) or "" for k in ("wanted", "confirmed", "stay")}
        return dict(kept, told=state.get("told") if kept["wanted"] else "", turned_down=refused)

    def stand_in(self, configured, on="") -> "str | None":
        """The model to name while the pick cannot be used, or when the thread is still `on` one that failed (it
        keeps the last one named, so naming none could run on that again): `configured()`, the owner's own in
        Codex's config, else the list's default, never one that failed. None when nothing listed fits or the config cannot
        be read: the owner's choice is not overridden unseen."""
        return self.fallback(configured) if self.missing() or self.failed(on) else None

    def fallback(self, configured, but="") -> "str | None":
        listed = self._listed()
        own = configured() if listed else None
        if own is None:
            return None
        default = str(self.state().get("default") or "")
        return next((mid for mid in (own, default) if mid in listed and mid != but and not self.failed(mid)), None)

    def expect(self, model) -> None:
        if str(self.state().get("expected") or "") != str(model or ""):
            self.save(expected=str(model or ""))

    def _mark(self, why: str) -> None:
        pick, gone = self.missing(), self.state().get(GONE) or {}
        if pick and (gone.get("id") != pick or (gone.get("why"), why) == (UNCHECKED, UNLISTED)):
            self.save(**{GONE: {"id": pick, "why": why, "told": False}})

    def _back(self) -> None:
        """A pick Codex lists again, after a turn ran without it, is pending again: the next turn runs on it and says
        so, as for any pick. With a newer pick pending it is only kept."""
        state = self.state()
        gone = state.get(GONE) or {}
        if not gone or gone.get("id") == self.missing():
            return
        again = {}
        if gone.get("id") == self._pick(state) and gone.get("ran", gone["id"]) != gone["id"] and not self.pending(state):
            again = {"confirmed": "", "card": "", "wanted": gone["id"], "told": ""}
        self.save(**{GONE: None}, **again)

    def ran_on(self, ran: str, moved: bool = False) -> None:
        """A turn completed on `ran` (`moved`: Codex put it there): the model in use, whatever is picked."""
        state = self.state()
        now = {"current": ran, "observed": ran, "moved": moved, "before": self.steady(state) if moved else "", "expected": "",
               "turned_down": "" if state.get("turned_down") == ran else state.get("turned_down") or ""}
        if {k: state.get(k) for k in now} != now:
            self.save(**now)

    def ran_without(self, ran: str, dm=None) -> None:
        """After a turn that ran on `ran` while the pick could not be used: one notice is owed (`tell` sends it).
        `dm`: this turn's room when it is the owner's DM."""
        if self.wanted() or not self.missing():       # `tell` says what came of a pick the turn ran with
            return
        self._mark(UNLISTED if self._listed() else UNCHECKED)
        state = self.state()
        if state[GONE].get("ran") != ran:
            self.save(**{GONE: dict(state[GONE], ran=ran)})
            state = self.state()
        gone, room = state[GONE], state.get("asked_in") or dm
        if not gone.get("told") and room:
            owed = [o for o in state.get("untold") or [] if isinstance(o, dict)] if isinstance(state.get("untold"), list) else []
            at = max([time.time_ns()] + [int(o.get("at") or 0) + 1 for o in owed])
            self.save(untold=owed + [{"picked": gone["id"], "ran": ran, "room": room, "why": gone["why"],
                                      "key": uuid.uuid4().hex, "at": at}], **{GONE: dict(gone, told=True)})

    def parts(self, state, picked, ran, same, why=""):
        now = self.observed()
        if same and now and now != picked:
            names = {m["id"]: m["name"] for m in self.offered(state)}
            name = self.display(names, picked)
            return "done", "Model: already %s" % name, "%s is already set. My last answer ran on %s. Nothing changed." % (
                name, self.display(names, now)), ""
        if why not in (UNLISTED, UNCHECKED):
            return super().parts(state, picked, ran, same, why)
        names = {m["id"]: m["name"] for m in self.offered(state)}
        name = self.display(names, picked)
        text = ("Codex doesn't offer %s on this account now." if why == UNLISTED else
                "I couldn't check whether this account has %s.") % name
        text += " I'm still using it." if ran == picked else " I'm using %s instead%s." % (
            self.display(names, ran, "the model Codex chooses"),
            ", which Codex doesn't list either" if ran and names and ran not in names else "")
        return "info", "Model: %s isn't available now" % name, text + " Your pick is kept. Send /model to choose another.", ""

    def in_use(self, state: dict, names: dict) -> str:
        pick, now, expected = self.missing(), self.observed(), str(state.get("expected") or "")
        said, asks = super().in_use(state, names) if now and now != pick else "", in_force(state)
        if said and asks not in ("", now) and not pick and not self.pending(state):
            said = "My last answer ran on %s. %s" % (self.display(names, now), (
                "Your pick is %s." if asks == self._pick(state) else "The next one asks for %s.") % self.display(names, asks))
        if not pick:
            return said or (EXPECTED % self.display(names, expected) if expected else NOT_SEEN)
        return (said and said + " ") + "Your pick, %s, isn't available now." % self.display(names, pick)

    def wanted(self) -> "str | None":
        """The pick, only while Codex lists it: a saved id it does not offer is never put on a turn."""
        wanted = super().wanted()
        return wanted if wanted in self._listed() and not self.unverified() else None

    def confirmed(self) -> "str | None":
        """The last pick that took, under the same rule."""
        kept = str(self.state().get("confirmed") or "")
        return kept if kept and kept in self._listed() else None

    def named_in(self, words: str) -> str:
        """The id the owner's words name. A model Codex did not list comes back spelled as an id, so the pick
        checks it against a fresh list and says when it cannot be used. '' when the words name no one model."""
        return self._named(words)[0]

    def asks(self, words: str) -> bool:
        """Words that fit only part of a model's name ("gpt 5" for gpt-5-mini) get the card, never a guess."""
        return card_ask.asks_for_model(words) or self._named(words)[1]

    def _named(self, words: str) -> "tuple[str, bool]":
        """(the id named or '', whether the words only come near one)."""
        lead = card_words._PICK.match(words) if words and len(words) <= WORDS_MAX else None
        if not lead:
            return "", False
        said = _TAIL.sub("", words[lead.end():]).strip()
        parts = _parts(said)
        if not parts or re.sub(r"[\s_.-]+", "", said.lower()) != "".join(parts).replace(".", ""):
            return "", False
        core = [p for p in parts if p != "gpt"]
        models = {mid: set(_parts(mid)) for mid in self._listed()}
        families = {p for ps in models.values() for p in ps if p.isalpha()} - {"gpt"}
        # A name is a version with "gpt" or a family ("6.3 astra"), or "gpt" and a family: "use 5" is not one.
        version = any(_VERSION.fullmatch(p) for p in core)
        family = any(p in families for p in core)
        if not core or (version + family + ("gpt" in parts)) < 2:
            return "", False
        exact = [mid for mid, ps in models.items() if ps - {"gpt"} == set(core)]
        near = [mid for mid, ps in models.items() if set(core) <= ps]
        # Only a version may be left unsaid ("gpt terra"): any other word left out is another model.
        meant = [mid for mid in near if all(_VERSION.fullmatch(p) for p in models[mid] - set(core) - {"gpt"})]
        if len(exact) == 1 or len(meant) == 1:
            return (exact or meant)[0], False
        # Longer words Codex does not list are a request ("use gpt-6 to write a poem"), left to the model.
        return ("", bool(near)) if near or len(core) > 2 else ("-".join(["gpt"] + core), False)
