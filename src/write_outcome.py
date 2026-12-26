"""What became of a write sent over HTTP: done, not_sent, refused or unknown. The one place that decides.

unknown is every answer that doesn't say (a redirect, a 5xx, a timeout, a cut answer, a web page). It is never
reported or recorded as done, and only a write with a key the server recognises is sent again, soon.
"""
from __future__ import annotations

import http.client
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field, replace
from typing import Callable, Optional

import same_host_open

DONE, NOT_SENT, REFUSED, UNKNOWN = "done", "not_sent", "refused", "unknown"
# One call, with its repeats: well below the 60 seconds its callers wait. A repeat starts only with this much left.
TOTAL_S, REPEAT_NEEDS_S, PAUSES_S = 30.0, 10.0, (1.0, 3.0)
BODY_MAX = 1 << 20
WAIT_S = 60.0       # after a 429 that names no time
NOT_CERTAIN = "it is not certain whether it arrived"


@dataclass(frozen=True)
class Outcome:
    state: str
    why: str = ""                       # the server's own words, or what broke
    answer: dict = field(default_factory=dict)
    status: int = 0
    wait_s: float = 0.0                 # not_sent after a 429: when to try again

    @property
    def done(self) -> bool:
        return self.state == DONE

    def words(self, look: str = "") -> str:
        """What the caller is told; `look` says how to see whether an unknown write arrived."""
        if self.state != UNKNOWN:
            return self.why
        why = self.why if NOT_CERTAIN in self.why else f"{self.why}; {NOT_CERTAIN}"
        return f"{why}. {look}" if look else why


def new_key(what: str) -> str:
    """A key for one call. Never made from the text: the same words may be meant twice."""
    return f"{what}:{uuid.uuid4().hex}"


def knows_keys(url: str) -> bool:
    """Whether the server at `url` is known to recognise a repeat by its key."""
    try:
        import dotspace
        return dotspace.is_dotspace(urllib.parse.urlsplit(url).hostname or "", fetch=dotspace.NO_FETCH)
    except Exception:  # noqa: BLE001 - a server nobody can place is one that may not know
        return False


def _json_object(raw: bytes) -> "dict | None":
    try:
        got = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return got if isinstance(got, dict) else None


def _said(answer: dict) -> str:
    return next((str(answer[k]) for k in ("error", "message", "detail", "reason", "errcode") if answer.get(k)), "")[:300]


def of_error(e: Exception) -> Outcome:
    """The outcome of a request that ended in `e`."""
    if not isinstance(e, urllib.error.HTTPError):
        reason = e.reason if isinstance(e, urllib.error.URLError) else e
        if isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
            return Outcome(NOT_SENT, f"the server could not be reached ({type(reason).__name__})")
        return Outcome(UNKNOWN, f"no whole answer came ({type(reason).__name__})")
    try:
        answer = _json_object(e.read(BODY_MAX) or b"")
    except Exception:  # noqa: BLE001 - an error body cut on its way says nothing
        answer = None
    code, said = e.code, _said(answer or {})
    why = f"HTTP {code}: {said}" if said else f"HTTP {code}"
    if answer is None or not said or answer.get("cloudflare_error") or not 400 <= code < 500:
        return Outcome(UNKNOWN, why, answer or {}, code)
    if answer.get("posted") is False:
        return Outcome(REFUSED, why, answer, code)
    if code == 429:
        try:
            wait = min(max(float(e.headers.get("Retry-After")), 1.0), 3600.0)
        except (TypeError, ValueError):
            wait = WAIT_S
        return Outcome(NOT_SENT, why, answer, code, wait)
    # A 403 that only says "not in this room" may answer the server's own repeat of a send that was posted.
    unclear = (code in (408, 425) or answer.get("posted") == "unknown" or answer.get("reason") == "outcome_unknown"
               or code == 403 and "not in this room" in said)
    return Outcome(UNKNOWN if unclear else REFUSED, why, answer, code)


def of_answer(status: int, raw: bytes, proof: "Callable[[dict], object]") -> Outcome:
    """The outcome of a 2xx: done when it carries `proof`, or says ok itself."""
    answer = _json_object(raw)
    if answer is None:
        return Outcome(UNKNOWN, "the answer was empty or no JSON", {}, status)
    if answer.get("ok") is False or answer.get("error") or answer.get("errcode"):
        state = REFUSED if answer.get("posted") is False else UNKNOWN
        return Outcome(state, _said(answer) or "the server declined it", answer, status)
    if proof(answer) or answer.get("ok") is True:
        return Outcome(DONE, "", answer, status)
    return Outcome(UNKNOWN, "the answer doesn't say that it was taken", answer, status)


def post_message(url: str, payload: dict, headers: dict, *, key: str = "", timeout: float = 15.0, **kw) -> Outcome:
    """Post one room message (`op: message`, an edit or an event) to `<url>/v1/room`. It carries `key`, or one made
    for this call, and is sent again only where the server knows keys."""
    body = {**payload, "dedupe_key": key or payload.get("dedupe_key") or new_key("client")}
    req = urllib.request.Request(f"{url.rstrip('/')}/v1/room", data=json.dumps(body).encode(), method="POST",
                                 headers={**headers, "Content-Type": "application/json"})
    return send(req, proof=lambda got: got.get("event_id"), timeout=timeout, repeat=knows_keys(url), **kw)


def create_room(url: str, payload: dict, headers: dict, **kw) -> Outcome:
    """Make a room (`op: create`), asked once: the server takes no key for it, and a repeat is a second room."""
    req = urllib.request.Request(f"{url.rstrip('/')}/v1/room", data=json.dumps(payload).encode(), method="POST",
                                 headers={**headers, "Content-Type": "application/json"})
    got = send(req, proof=lambda answer: answer.get("room_id"), **kw)
    return got if not got.done or got.answer.get("room_id") else replace(
        got, state=UNKNOWN, why="the answer names no room")


def send(req: urllib.request.Request, *, proof: "Callable[[dict], object]", timeout: float = 15.0,
         repeat: bool = False, total_s: float = TOTAL_S, opener: Optional[Callable] = None,
         sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> Outcome:
    """Send `req` and say what became of it; never raises. `repeat` only for a body that carries a key the server
    recognises (`knows_keys`): an unknown outcome is then sent again as it is, within `total_s`."""
    end, got = clock() + total_s, Outcome(NOT_SENT, "nothing was tried")
    for pause in (0.0, *PAUSES_S):
        if pause:
            if not repeat or got.state != UNKNOWN or end - clock() - pause < REPEAT_NEEDS_S:
                break
            sleep(pause)
        try:
            with (opener or same_host_open.urlopen)(req, timeout=min(timeout, max(1.0, end - clock()))) as resp:
                got = of_answer(getattr(resp, "status", 200), resp.read(), proof)
        except (Exception, http.client.HTTPException) as e:  # noqa: BLE001 - whatever broke, the request had started
            got = of_error(e)
    return got
