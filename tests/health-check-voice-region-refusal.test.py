#!/usr/bin/env python3
"""A Gemini Live voice failure is reported as voice, by the classifier's category.

Issue #6368: Google closes the Gemini Live socket with code=1007 "User location
is not supported for the API use" when the network leaves from a region it
refuses. The voice agent's classifier names that `location_unsupported` and logs
it once per process, on the first refusal, which comes from the startup dial and
so lands BEFORE the startup banner. Health-check used to read the next refusal as
"unrecovered transport close: code=1007 reason=User location is not supported
for the API use" (no "Gemini Live", no category), which reads as any API's
error rather than the voice agent's own connection to Gemini Live.

Fixtures follow what bodhi 0.4.9 logs: a refused session parks in UPSTREAM_LOST
and a client attach redials through RECONNECTING.

Covers:
  a) region refusal (classified before the banner, refused again after it)
                                        -> names Gemini Live voice and location_unsupported;
                                           nothing to fix locally; status stays fail
  b) classified after the banner        -> same naming
  c) an unclassified close              -> named Gemini Live voice, "unclassified"  (control)
  d) region refusal, then another close -> the LATER close decides       (adjacent input)
  e) region refusal, then setup complete-> recovered, ok                 (adjacent input)
  f) another terminal category (quota)  -> named by its own category     (adjacent input)
  g) the stuck-CONNECTING restart path  -> unchanged, now names Gemini Live voice
  h) a 1006 network drop                -> named Gemini Live voice, both DNS outcomes

Run: python3 tests/health-check-voice-region-refusal.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="ccd-voice-region-")

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("hc_voice_region", REPO / "src/health-check.py")
hc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hc)

BANNER = "Sutando — Voice Interface"
REGION_REASON = "User location is not supported for the API use."


def close(state: str, code: int, reason: str = "") -> str:
    tail = f' reason="{reason}"' if reason else ""
    return f"10:00:01.000 [VoiceSession] Transport closed (state={state} code={code}{tail})"


# The line voice-agent.ts writes from its classifier (voice-error-classifier.ts).
REGION_CLASSIFIED = (
    "10:00:01.001 [VoiceFailure] location_unsupported: Voice is offline — Gemini Live isn't "
    "available from your network's region (Google refused the connection: user location not "
    "supported). Text chat still works. If you use a VPN or proxy, route "
    "generativelanguage.googleapis.com through a supported region (e.g. US, Japan, Singapore, "
    f'Taiwan) and try again. (raw="{REGION_REASON}")'
)
STARTUP_REFUSED = [
    close("CONNECTING", 1007, REGION_REASON),
    REGION_CLASSIFIED,
    "10:00:11.000 [Startup] session.start() failed: Gemini connect timed out after 10000ms",
    "10:00:11.001 [Startup] session parked (state=UPSTREAM_LOST) — bodhi's upstream recovery redials it when a client is attached",
]
REDIAL_REFUSED = [
    "10:03:00.000 [VoiceFailure] client attached: region refusal cleared, its dial asks again",
    close("RECONNECTING", 1007, REGION_REASON),
]
PARKED = "[Health] state=UPSTREAM_LOST client=false"
QUOTA_REASON = "You exceeded your current quota, please check your plan and billing details."
QUOTA_CLASSIFIED = ("10:00:01.001 [VoiceFailure] quota_exceeded: Voice is offline — Gemini quota "
                    f'exceeded. Enable billing on the linked GCP project to restore voice. (raw="{QUOTA_REASON}")')
OTHER_REASON = "Internal error encountered."
SETUP_OK = "10:06:00.000 [VoiceSession] Gemini setup complete (clientConnected=true)"


def _check(lines: list[str]) -> dict:
    """Drive the production check; only the log path and process probe are fabricated."""
    d = Path(tempfile.mkdtemp(prefix="voicelog-"))
    log = d / "voice-agent.log"
    log.write_text("\n".join(lines) + "\n")
    o_ws, o_log, o_probe = hc.WORKSPACE_DIR, hc._voice_log_path, hc._proc_lstarts
    ws = Path(tempfile.mkdtemp(prefix="ws-voice-region-"))
    (ws / "state").mkdir()
    hc.WORKSPACE_DIR = ws
    hc._voice_log_path = lambda: log
    hc._proc_lstarts = lambda _pat: ([time.time() - 3600], {})
    try:
        return hc.check_voice_transport({"name": "voice-agent", "status": "ok", "detail": ""})
    finally:
        hc.WORKSPACE_DIR, hc._voice_log_path, hc._proc_lstarts = o_ws, o_log, o_probe


fails: list[str] = []


def expect(cond: bool, label: str, got) -> None:
    if not cond:
        fails.append(f"{label}: {got!r}")


# a) the shape a region-refused agent leaves: classified before the banner, refused after it.
a = _check(STARTUP_REFUSED + [BANNER] + [PARKED] * 5 + REDIAL_REFUSED + [PARKED] * 5)
expect("Gemini Live voice" in a["detail"], "a) region refusal: detail names Gemini Live voice", a)
expect("location_unsupported" in a["detail"], "a) region refusal: detail names the classifier's category", a)
expect("nothing to fix locally" in a["detail"], "a) region refusal: detail says nothing is fixable locally", a)
expect(a["status"] == "fail", "a) voice is still down: status stays fail", a)
expect(a.get("_stuck_connecting") is not True, "a) no restart flag", a)

# b) classified after the banner (the first refusal after a recovery).
b = _check([BANNER, close("RECONNECTING", 1007, REGION_REASON), REGION_CLASSIFIED] + [PARKED] * 3)
expect("Gemini Live voice" in b["detail"] and "location_unsupported" in b["detail"],
       "b) region refusal classified after the banner is named the same way", b)

# c) CONTROL: a close the classifier did not name is still Gemini Live voice, unclassified.
c = _check([BANNER, close("RECONNECTING", 1011, OTHER_REASON)] + [PARKED] * 3)
expect("Gemini Live voice" in c["detail"] and "unclassified" in c["detail"],
       "c) an unclassified close is named Gemini Live voice, unclassified", c)
expect("location_unsupported" not in c["detail"] and "nothing to fix locally" not in c["detail"],
       "c) an unclassified close is not called a region refusal", c)

# d) the region refusal is followed by a different close: the later one decides.
d = _check(STARTUP_REFUSED + [BANNER] + REDIAL_REFUSED + [close("RECONNECTING", 1011, OTHER_REASON)])
expect("location_unsupported" not in d["detail"], "d) a later, different close is not named as region", d)

# e) the refusal cleared (route changed) and setup completed: recovered.
e = _check(STARTUP_REFUSED + [BANNER] + REDIAL_REFUSED + [SETUP_OK])
expect(e["status"] == "ok", "e) recovered after a region refusal", e)

# f) another terminal category is named by its own category.
f = _check([BANNER, close("RECONNECTING", 1011, QUOTA_REASON), QUOTA_CLASSIFIED])
expect("Gemini Live voice" in f["detail"] and "quota_exceeded" in f["detail"],
       "f) a quota close is named as Gemini Live voice + quota_exceeded", f)
expect("location_unsupported" not in f["detail"], "f) quota is not named as region", f)

# g) the stuck-CONNECTING restart path is unchanged; its line now names the source.
g = _check([BANNER, close("CONNECTING", 1011, OTHER_REASON)] + ["[Health] state=CONNECTING client=false"] * 25)
expect(g.get("_stuck_connecting") is True and "needs kickstart" in g["detail"],
       "g) the stuck-CONNECTING restart still fires for an unclassified close", g)
expect("Gemini Live voice" in g["detail"], "g) the stuck line names Gemini Live voice", g)

# h) the 1006 network-drop lines name the source too, whether DNS resolves or not.
o_resolve = hc.socket.getaddrinfo
try:
    hc.socket.getaddrinfo = lambda *_a, **_k: []
    h_ok = _check([BANNER, close("RECONNECTING", 1006)] + [PARKED] * 3)

    def _no_dns(*_a, **_k):
        raise OSError("dns down")
    hc.socket.getaddrinfo = _no_dns
    h_down = _check([BANNER, close("RECONNECTING", 1006)] + [PARKED] * 3)
finally:
    hc.socket.getaddrinfo = o_resolve
expect(h_ok["status"] == "warn" and "Gemini Live voice" in h_ok["detail"],
       "h) a 1006 drop with DNS ok is a Gemini Live voice warn", h_ok)
expect(h_down["status"] == "fail" and "Gemini Live voice" in h_down["detail"],
       "h) a 1006 drop with DNS down is a Gemini Live voice fail", h_down)

if fails:
    print("FAIL:")
    for line in fails:
        print("  -", line)
    sys.exit(1)
print("PASS: Gemini Live voice failures are named as such, by the classifier's category; controls hold")
