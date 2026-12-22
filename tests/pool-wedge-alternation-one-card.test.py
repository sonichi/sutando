#!/usr/bin/env python3
"""A seat that moves between an idle prompt and background work still gets one card per episode.

A seat owing work that listed a shell for ten minutes, then read idle for ten, over and over, was
never carded: each switch between the two kinds started its episode again. Driven here through the
real tick (state saved and loaded every tick), the remedy that raises the card, and the sweep step
that closes stale cards:
- alternating, the seat is carded once, UNDELIVERED_AFTER_S after the episode began, and that card
  stays up across every later switch; no second card of either kind is raised beside it;
- a turn that runs ends the episode and closes the card; a later stall gets a card of its own.
And a whole-million token count ("2m tokens") is a count, not a clock: its change is movement.
"""
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "worker-pool" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO / "src"))


def _load(name):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


rem = _load("pool_remedy")
sup, ps, wi, wc, pd = rem.sup, rem.ps, rem.wi, rem.wc, rem.pd
pb = sup.pb
from hitl.manager import HitlManager, HitlStore, default_store  # noqa: E402

fails = []


def check(name, got, want):
    ok = got == want
    print(f"  {'ok ' if ok else 'BAD'} {name}: {got!r}")
    if not ok:
        fails.append(f"{name}: got {got!r}, want {want!r}")


# The fixture spells ESC as the text \x1b: `gh pr diff` refuses raw escape bytes.
FIX = (REPO / "tests" / "fixtures" / "pane-claude-worker-compacting-background.txt"
       ).read_text(encoding="utf-8").replace("\\x1b", "\x1b")
STATUS = "Sutando: compacting"
SHELL = "\x1b[38;5;246m · \x1b[38;5;44m1 shell"


def with_state(text, state):
    return text.replace(STATUS, f"Sutando: {state}".ljust(len(STATUS)), 1)


def no_agents(text):
    return "\n".join(ln for ln in text.splitlines() if "◯" not in ln) + "\n"


SHELL_ONLY = with_state(no_agents(FIX), "idle")
IDLE = with_state(no_agents(FIX).replace(SHELL, ""), "idle")
WORKING = with_state(no_agents(FIX).replace(SHELL, ""), "thinking")
_ws = Path(tempfile.mkdtemp(prefix="pool-alternation-classify-"))
for name, text, want in (("a shell beside an empty prompt", SHELL_ONLY, ps.PANE_BACKGROUND),
                         ("an empty prompt", IDLE, ps.PANE_IDLE), ("a running turn", WORKING, ps.PANE_WORKING)):
    check(f"control: {name} reads {want}", sup.classify_pane_text(text, "claude", workspace=_ws), want)

WID = "5d6e7f8091a2b3c4d5e6f708192a3b4c"
STEP = ps.SAMPLE_PERIOD_S
TICKS_IN = {10: int(600 // STEP), 5: int(300 // STEP)}


class Done:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


class Pane:
    """tmux as the tick and the card read it: the session answers, the capture is this tick's frame."""

    def __init__(self):
        self.text = IDLE

    def __call__(self, argv, **kw):
        return Done(0, self.text if "capture-pane" in argv else "")


def pool():
    ws = Path(tempfile.mkdtemp(prefix="pool-alternation-"))
    (ws / "state").mkdir()
    (ws / "state" / "roster.json").write_text(json.dumps({"workers": {WID: {"state": "live", "label": "rev"}}}))
    wi.record_session(ws, WID, "s1", runtime="claude", relation=wi.RELATION_NEW)
    wi.start_incarnation(ws, WID, "s1", tmux_socket=str(ws / "tmux.sock"), tmux_session=wi.tmux_session_name(WID))
    pd.deliveries_dir(ws, WID).mkdir(parents=True)
    pd.results_dir(ws).mkdir(parents=True)
    (pd.deliveries_dir(ws, WID) / "task-owed1.txt").write_bytes(b"")
    (ws / "tasks").mkdir()
    (ws / "tasks" / "task-owed1.txt").write_text("id: task-owed1\ntask: x\n")
    return ws


def drive(frames, start=10_000.0):
    """One sweep per frame, as the remedy runs it: tick (state saved and loaded), raise what it asks,
    then close the cards it no longer asks for. Per tick: (decision, card raised, open cards' kinds)."""
    ws, pane = pool(), Pane()
    store = HitlManager(HitlStore(default_store(ws)))
    beat = pb.beat_path(ws, "watcher", WID)
    out, now = [], start
    for frame in frames:
        pane.text = frame
        pb.touch(beat)
        os.utime(beat, (now, now))
        tick = sup.tick(ws, now, runner=pane)
        acted = rem.apply(ws, REPO, tick["decisions"], runner=pane,
                          spawn=lambda *a, **k: fails.append("a wedge must never respawn"))
        # pool_remedy._sweep's close step, from the same tick report.
        clear = {w for w, o in tick["observations"].items()
                 if o.get("session_alive") is True and w not in tick.get("wedged", [])}
        asks = {w: ps.WEDGE_CARDS.get(k) for w, k in tick.get("wedge_kinds", {}).items()}
        wc.resolve_cleared(ws, clear, wedges=asks, observations=tick["observations"], recovered=set(),
                           runner=pane)
        raised = (acted["cards"].get(WID) or {}).get("outcome") == "carded"
        open_cards = sorted((r.subject or {}).get("wedge") for r in store.active()
                            if (r.subject or {}).get("worker_id") == WID)
        out.append((tick["decisions"][WID], raised, open_cards))
        now += STEP
    return out


def alternate(first, second, minutes, hours=3):
    per = TICKS_IN[minutes]
    cycle = [first] * per + [second] * per
    return (cycle * (int(hours * 3600 // STEP) // len(cycle) + 1))[:int(hours * 3600 // STEP)]


undelivered_ticks = int(ps.UNDELIVERED_AFTER_S // STEP)
bg_ticks = int(ps.BACKGROUND_UNDELIVERED_AFTER_S // STEP)

# --- a shell for ten minutes, idle for ten, for three hours ----------------------------------------
got = drive(alternate(SHELL_ONLY, IDLE, 10))
raised = [i for i, (_, r, _) in enumerate(got) if r]
check("alternating shell and idle every ten minutes for three hours: exactly one card", len(raised), 1)
check("raised UNDELIVERED_AFTER_S after the episode began, on an idle tick",
      (raised[:1], got[raised[0]][0] if raised else None), ([undelivered_ticks], ps.CARD_UNDELIVERED))
check("that card is still up at the end of the three hours", got[-1][2], [ps.CARD_UNDELIVERED])
check("it stays up across every switch after it was raised",
      all(o == [ps.CARD_UNDELIVERED] for _, _, o in got[undelivered_ticks:]), True)
check("no tick has two cards up", max(len(o) for _, _, o in got) <= 1, True)

got = drive(alternate(IDLE, SHELL_ONLY, 10))
raised = [i for i, (_, r, _) in enumerate(got) if r]
check("starting idle, then a shell, every ten minutes: exactly one card", len(raised), 1)
check("and it is up at the end", got[-1][2], [ps.CARD_UNDELIVERED])
got = drive(alternate(SHELL_ONLY, IDLE, 5))
check("a shell and idle swapping every five minutes: exactly one card", sum(r for _, r, _ in got), 1)

# --- one switch: a shell that never moves, then it ends -------------------------------------------
got = drive([SHELL_ONLY] * (bg_ticks + 1) + [IDLE] * (undelivered_ticks + 3))
check("a shell unmoved for the hour is carded once, in background words",
      [i for i, (_, r, _) in enumerate(got) if r], [bg_ticks])
check("when the shell ends the same card stays up, and no second card follows",
      [o for _, _, o in got[bg_ticks:]], [[ps.CARD_BACKGROUND]] * (len(got) - bg_ticks))

# --- progress ends the episode --------------------------------------------------------------------
stall = alternate(SHELL_ONLY, IDLE, 10, hours=1)
got = drive(stall + [WORKING] + stall)
raised = [i for i, (_, r, _) in enumerate(got) if r]
check("a turn that runs closes the card", got[len(stall)][2], [])
check("and the next stall gets one card of its own, no sooner than UNDELIVERED_AFTER_S into that stall",
      (len(raised), raised[-1] - len(stall) - 1 >= undelivered_ticks if raised else None, got[-1][2]),
      (2, True, [ps.CARD_UNDELIVERED]))
check("never two cards up at once", max(len(o) for _, _, o in got) <= 1, True)

# --- background rows that change only across idle ticks are progress -----------------------------
def agents_at(k):
    """The fixture's two agents and its shell, the first agent's token count at k thousand."""
    return with_state(FIX.replace("360.3k tokens", f"{k}.0k tokens", 1), "idle")


check("control: agents beside an empty prompt read background",
      sup.classify_pane_text(agents_at(361), "claude", workspace=_ws), ps.PANE_BACKGROUND)
check("control: a different token count is a different background frame",
      sup.frame_id(agents_at(361), ps.PANE_BACKGROUND) == sup.frame_id(agents_at(362), ps.PANE_BACKGROUND), False)
moving = [agents_at(361 + i // 2) if i % 2 == 0 else IDLE for i in range(int(3600 // STEP))]
got = drive(moving)
check("rows that change each time they reappear between idle ticks: no card in an hour",
      [i for i, (_, r, _) in enumerate(got) if r], [])
check("and none open at the end", got[-1][2], [])
got = drive(stall + moving)
check("a card raised in a stall closes once the rows reappear changed",
      (got[len(stall) - 1][2], got[len(stall)][2]), ([ps.CARD_UNDELIVERED], []))
check("and no card follows while they keep changing", [i for i, (_, r, _) in enumerate(got) if r and i >= len(stall)], [])
same = [agents_at(361) if i % 2 == 0 else IDLE for i in range(int(3600 // STEP))]
check("control: the same rows reappearing between idle ticks still get one card",
      sum(r for _, r, _ in drive(same)), 1)

# --- a whole-million token count is not a clock ---------------------------------------------------
AGENT = f"{'─' * 40}\n❯ \n{'─' * 40}\n  ⏵⏵ bypass permissions on · ← 1 agent\n"


def fid(tokens, clock="37m 31s", word=" tokens"):
    row = f"  ◯ general-purpose  Checking the retire path   {clock} · ↓ {tokens}{word}\n"
    return sup.frame_id(AGENT + row, ps.PANE_BACKGROUND)


check("'2m tokens' to '3m tokens' is movement, not a two-minute clock", fid("2m") == fid("3m"), False)
check("'↓ 2m' to '↓ 3m' with no 'tokens' word is movement too", fid("2m", word="") == fid("3m", word=""), False)
check("control: '1.3m tokens' to '1.4m tokens' is movement", fid("1.3m") == fid("1.4m"), False)
check("control: the same token count is not movement", fid("2m") == fid("2m"), True)
for before, after in (("37m 31s", "38m 2s"), ("1h 2m 3s", "1h 7m 3s"), ("40m1s", "45m1s"), ("52m38s", "57m38s")):
    check(f"control: a clock moving from '{before}' to '{after}' beside '2m tokens' is not movement",
          fid("2m", before) == fid("2m", after), True)

print(f"\n{'ALL PASS' if not fails else str(len(fails)) + ' FAILURE(S)'} — one card per episode, idle or beside background work")
for f in fails:
    print("   ", f)
sys.exit(1 if fails else 0)
