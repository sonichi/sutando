#!/usr/bin/env python3
"""A seat at an empty composer whose session is still working is busy, never "tasks not delivered".

A worker was carded "tasks not delivered" while its pane showed Claude Code's session status
"compacting" over an empty composer, with two background agents and a shell still running in its
footer. Only the empty composer was read. So:
- a session status row over the composer naming a running turn ("thinking", "using a tool",
  "compacting") reads as working;
- background agents or shells listed under the composer read as background work, which is neither
  idle-and-owed nor a frozen turn;
- a truly idle pane (status idle, nothing running beside it) still reads idle and is carded.
"""
import importlib.util
import json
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
sup, ps, wi, wc = rem.sup, rem.ps, rem.wi, rem.wc
from hitl.manager import HitlManager, HitlStore  # noqa: E402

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


def no_shell(text):
    return text.replace(SHELL, "")


def no_agents(text):
    return "\n".join(ln for ln in text.splitlines() if "◯" not in ln) + "\n"


IDLE_TEXT = with_state(no_agents(no_shell(FIX)), "idle")
ws = Path(tempfile.mkdtemp(prefix="pool-busy-ws-"))


def classify(text):
    return sup.classify_pane_text(text, "claude", workspace=ws)


# --- one capture ---------------------------------------------------------------------------
check("the captured pane (compacting, two agents, a shell) is working", classify(FIX), ps.PANE_WORKING)
for state in ("thinking", "using a tool", "compacting"):
    check(f"status '{state}' over an empty composer, nothing in the background, is working",
          classify(with_state(no_agents(no_shell(FIX)), state)), ps.PANE_WORKING)
background = getattr(ps, "PANE_BACKGROUND", "missing")
check("status idle with background agents and a shell is background work",
      classify(with_state(FIX, "idle")), background)
check("status idle with background agents only is background work",
      classify(with_state(no_shell(FIX), "idle")), background)
check("status idle with a shell only is background work",
      classify(with_state(no_agents(FIX), "idle")), background)
# Any permission mode's row starts the footer, not only bypass mode's.
for row in ("⏵⏵ auto mode on · 2 shells, 1 monitor · ← 2 agents", "⏸ plan mode on · 2 shells · ← 2 agents"):
    check(f"the footer under '{row[:12]}' is read", sup.running_beside_prompt(f"{'─' * 40}\n❯ \n{'─' * 40}\n  {row}\n", sup.pane_gate.CLAUDE),
          "2 shells, 2 agents")
# Only the mode row's counts and the agent rows count: an artifact strip or a path naming "2 agents" does not.
check("control: an artifact strip reading '2 agents' under the footer is not background work",
      classify(IDLE_TEXT.rstrip("\n") + "\n  ⧉ 2 agents\n"), ps.PANE_IDLE)
check("control: Codex's model row with a path naming '2 agents' is not background work",
      sup.running_beside_prompt("› \n  gpt-5.2 high · ~/2 agents\n", sup.pane_gate.CODEX), "")
bare_row = no_agents(IDLE_TEXT) + "  ◯ promotion-plan  ▰▰▰▰▰▰▱▱▱▱  3/5 · 38m29s\n"
check("an agent row with a progress bar and no token count is background work",
      classify(bare_row), background)
# A finished workflow's row (a full bar, no tokens moving) is not work still running.
check("control: a full bar with no tokens moving is not background work",
      classify(no_agents(IDLE_TEXT) + "  ◯ promotion-plan  ▰▰▰▰▰▰▰▰▰▰  5/5 · 40m1s\n"), ps.PANE_IDLE)
# Only a row starting with a rule character is the composer's top rule, never an indented transcript row.
check("control: an indented transcript row over the prompt is not the composer's top rule",
      sup.running_beside_prompt("  abcdefgh\n❯ \n" + "─" * 10 + "\n  ⏵⏵ bypass permissions on · 1 shell\n",
                                sup.pane_gate.CLAUDE), "")
# An idle hint drawn below the mode row does not hide the mode row's counts.
SPLIT = f"{'─' * 40}\n❯ \n{'─' * 40}\n  ⏸ plan mode on · 2 shells\n  ← for agents\n"
check("the mode row's counts are read with an idle hint below it",
      sup.running_beside_prompt(SPLIT, sup.pane_gate.CLAUDE), "2 shells")
check("and the account move's safety read keeps them", _load("pool_account_move").background_work(SPLIT), "2 shells")

# Controls: real idle detection is unchanged.
check("control: status idle, nothing in the background, is idle", classify(IDLE_TEXT), ps.PANE_IDLE)
check("control: 'waiting on you' is not a running turn",
      classify(with_state(no_agents(no_shell(FIX)), "waiting on you")), ps.PANE_IDLE)
# The band reads "starting" until a restarted seat's first turn, and "billing problem" on a failed one.
for state in ("starting", "billing problem", "waiting for input"):
    check(f"control: band '{state}' is not a running turn",
          classify(with_state(no_agents(no_shell(FIX)), state)), ps.PANE_IDLE)
check("control: a monitor alone (it can be the seat's own watcher) is not background work",
      classify(IDLE_TEXT.replace("bypass permissions on", "bypass permissions on · 1 monitor")), ps.PANE_IDLE)
check("control: a status row quoted in the transcript, not over the composer, does not count",
      classify("  Sutando: thinking      [-]\n" + IDLE_TEXT), ps.PANE_IDLE)
# With no band drawn, a reply quoting one can end right over the composer: indented, or after ⏺.
NO_BAND = "\n".join(ln for ln in no_agents(no_shell(FIX)).splitlines() if not ln.startswith(STATUS)) + "\n"
for quoted in ("  Sutando: thinking      [-]", "⏺ Sutando: thinking      [-]"):
    check(f"control: {quoted.strip()[:12]!r}... quoted just over the composer does not count",
          classify(NO_BAND.replace("\n\n\x1b[38;5;244m───", f"\n{quoted}\n\n\x1b[38;5;244m───", 1)),
          ps.PANE_IDLE)
# An unsent draft sits between the prompt row and the composer's closing rule: it is not the footer.
DRAFT = IDLE_TEXT.replace("\x1b[39m❯\xa0", "\x1b[39m❯\xa0Use 2 agents for this task\n  and keep 1 shell open", 1)
check("control: a multi-line draft naming agents and a shell is not background work",
      classify(DRAFT), ps.PANE_IDLE)
# A rule typed inside the draft is not the box's closing rule; the LAST rule is.
DRAFT_RULE = IDLE_TEXT.replace("\x1b[39m❯\xa0", "\x1b[39m❯\xa0notes\n────────\nrun 2 agents and 1 shell", 1)
check("control: a draft holding its own rule, then naming agents and a shell, is not background work",
      classify(DRAFT_RULE), ps.PANE_IDLE)
# A box cut by the screen bottom shows no footer row: its draft is never read as one.
_rows = no_agents(no_shell(FIX)).splitlines()
_at = max(i for i, ln in enumerate(_rows) if "❯" in ln)
CLIPPED = "\n".join(ln for ln in _rows[:_at] if not ln.startswith(STATUS)) + "\n\x1b[39m❯\xa0notes\nrun 2 agents and 1 shell\n"
check("control: a draft cut off by the screen bottom, naming agents and a shell, is not background work",
      classify(CLIPPED), ps.PANE_IDLE)
# A draft can hold any text, even a mode row's: with the box's closing rule off screen, none of it is footer.
FAKE_MODE = CLIPPED.replace("run 2 agents and 1 shell", "⏵⏵ auto mode on · 1 shell · ← 2 agents")
check("control: a clipped draft holding a copied mode row is not background work", classify(FAKE_MODE), ps.PANE_IDLE)
# Its own rule too: only a row repeating the box's top rule closes the box.
FAKE_BOX = CLIPPED.replace("run 2 agents and 1 shell", "────────\n⏵⏵ auto mode on · 1 shell · ← 2 agents")
check("control: a clipped draft holding a rule and a copied mode row is not background work", classify(FAKE_BOX), ps.PANE_IDLE)
check("control: a shell named in the transcript above the composer does not count",
      classify("  started 1 shell for the build\n" + IDLE_TEXT), ps.PANE_IDLE)

# The band is a Claude Code plugin's; a Codex pane never draws one, so text like it is a reply's.
CODEX_IDLE = "• Done.\nSutando: thinking      [-]\n\n› \n\n  gpt-5.5 high · 100% left · ~/project\n"
check("control: a Codex pane with band-like text over its composer is idle",
      sup.classify_pane_text(CODEX_IDLE, "codex", workspace=ws), ps.PANE_IDLE)

# --- the ladder ----------------------------------------------------------------------------
def obs(text):
    return ps.Observation(beat=ps.LIVE, session_alive=True, watcher_beat=ps.LIVE, watcher_held=True,
                          work_outstanding=True, pane=classify(text), pane_id=sup.frame_id(text, classify(text)))


def run(frames, start=1000.0, step=ps.SAMPLE_PERIOD_S):
    st, out, t = ps.SupervisionState(), [], start
    for f in frames:
        st, d = ps.evaluate(st, {"w": obs(f)}, t)
        out.append(d["w"])
        if d["w"] in ps.WEDGE_CARDS.values():
            st = ps.acknowledge(st, ["w"])
        t += step
    return out


ticks = int(ps.UNDELIVERED_AFTER_S // ps.SAMPLE_PERIOD_S)
n = ticks + 3


def ticking(text):
    # The background agents' clocks move between ticks, as on the real pane.
    return [text.replace("52m38s", f"{52 + i}m38s") for i in range(n)]


check("the captured pane, owing work for an hour, asks for no card",
      run(ticking(FIX)), [ps.NOTHING] * n)
check("status idle while background agents run, owing work, asks for no card",
      run(ticking(with_state(FIX, "idle"))), [ps.NOTHING] * n)
check("control: a truly idle pane owing work is still carded after UNDELIVERED_AFTER_S",
      run([IDLE_TEXT] * n), [ps.NOTHING] * ticks + [ps.CARD_UNDELIVERED] + [ps.NOTHING] * 2)
# A shell that never ends (a dev server) lists as background on every tick: owing work, the seat is
# carded after the longer threshold, never before, so an undelivered task is not hidden for good.
BG_CARD = getattr(ps, "CARD_BACKGROUND", "card_background")
bg_ticks = int(getattr(ps, "BACKGROUND_UNDELIVERED_AFTER_S", 3600.0) // ps.SAMPLE_PERIOD_S)
SHELL_ONLY = with_state(no_agents(FIX), "idle")
check("a seat owing work beside a shell that never ends is carded after BACKGROUND_UNDELIVERED_AFTER_S",
      run([SHELL_ONLY] * (bg_ticks + 3)), [ps.NOTHING] * bg_ticks + [BG_CARD] + [ps.NOTHING] * 2)
check("background work that then ends keeps the episode's clock: carded UNDELIVERED_AFTER_S after it began",
      run([SHELL_ONLY] * 2 + [IDLE_TEXT] * n), [ps.NOTHING] * ticks + [ps.CARD_UNDELIVERED] + [ps.NOTHING] * (n - ticks + 1))
# Past the hour a background agent is carded only if its rows have not moved: its clock ticks either way.


def agents_over(count, tokens):
    return [with_state(FIX, "idle").replace("52m38s", f"{52 + i}m38s").replace(
        "360.3k", f"{360 + i}.3k" if tokens else "360.3k") for i in range(count)]


check("a background agent whose tokens advance is not carded past the hour",
      run(agents_over(bg_ticks + 3, True)), [ps.NOTHING] * (bg_ticks + 3))
check("control: one whose clock alone moves is carded at the hour",
      run(agents_over(bg_ticks + 3, False)), [ps.NOTHING] * bg_ticks + [BG_CARD] + [ps.NOTHING] * 2)


def wedged_ticks(frames, start=1000.0):
    st, out, t = ps.SupervisionState(), [], start
    for f in frames:
        st, d = ps.evaluate(st, {"w": obs(f)}, t)
        out.append((d["w"], st.workers["w"].wedge_consecutive > 0))
        if d["w"] in ps.WEDGE_CARDS.values():
            st = ps.acknowledge(st, ["w"])
        t += ps.SAMPLE_PERIOD_S
    return out


# Stall, card, progress, stall: the progress tick ends the episode (so its card is closed), and the
# next stall gets a card of its own after another hour.
MOVED = agents_over(1, True)[0]
got = wedged_ticks([SHELL_ONLY] * (bg_ticks + 1) + [MOVED] + [SHELL_ONLY] * (bg_ticks + 2))
check("a background card is raised for the first stall", got[bg_ticks], (BG_CARD, True))
check("progress ends that episode, so the card is closed", got[bg_ticks + 1], (ps.NOTHING, False))
check("a second stall is carded again after its own hour",
      [d for d, _ in got].count(BG_CARD), 2)
check("a token count in millions is progress, not a clock",
      sup.frame_id(FIX.replace("1.3m", "1.4m"), ps.PANE_BACKGROUND) == sup.frame_id(FIX, ps.PANE_BACKGROUND), False)
# Movement is read from the background rows alone: a row changing elsewhere on the pane is not that work.
CARDED = [ps.NOTHING] * bg_ticks + [BG_CARD] + [ps.NOTHING] * 2


def each_tick(text, old, new):
    return [text.replace(old, new(i), 1) for i in range(bg_ticks + 3)]


check("a transcript row that changes every tick does not hide the background card",
      run(each_tick(SHELL_ONLY, "Waiting on the build", lambda i: f"Waiting on build {i}")), CARDED)
check("a usage row that ticks up does not hide it", run(each_tick(SHELL_ONLY, "7d 14%", lambda i: f"7d {i}%")), CARDED)
check("the mode row's hint coming and going does not hide it",
      run([SHELL_ONLY.replace("permissions on", "permissions on (shift+tab to cycle)" if i % 2 else "permissions on")
           for i in range(bg_ticks + 3)]), CARDED)
AGENTS_IDLE = with_state(FIX, "idle")


def clocked(i, tokens=False):
    text = AGENTS_IDLE.replace("52m38s", f"1:{i:02d}").replace("39m29s", f"{i:02d}:29:07")
    return text.replace("360.3k", f"{360 + i}.3k") if tokens else text


check("agents whose h:mm and h:mm:ss clocks alone move are carded at the hour",
      run([clocked(i) for i in range(bg_ticks + 3)]), CARDED)
check("control: the same agents with advancing tokens are not carded",
      run([clocked(i, True) for i in range(bg_ticks + 3)]), [ps.NOTHING] * (bg_ticks + 3))
check("control: a shell count that changes is movement",
      sup.frame_id(SHELL_ONLY, ps.PANE_BACKGROUND)
      == sup.frame_id(SHELL_ONLY.replace("1 shell", "2 shells"), ps.PANE_BACKGROUND), False)
check("control: an agent row that appears is movement",
      sup.frame_id(SHELL_ONLY, ps.PANE_BACKGROUND) == sup.frame_id(AGENTS_IDLE, ps.PANE_BACKGROUND), False)
check("control: a workflow bar that advances is movement",
      sup.frame_id(AGENTS_IDLE, ps.PANE_BACKGROUND)
      == sup.frame_id(AGENTS_IDLE.replace("▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰\x1b[38;5;246m▱▱▱▱", "▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰\x1b[38;5;246m▱▱"),
                      ps.PANE_BACKGROUND), False)
check("control: that bar is on the pane as written", "▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰\x1b[38;5;246m▱▱▱▱" in AGENTS_IDLE, True)
# With the composer's top rule off screen, a draft row that looks like an agent's cannot hide the card
# for good: the pane reads as background work, so owing work it is carded at the hour.
TOP_CLIPPED = ("❯ fix the retire path, then rerun\n  ◯ promotion-plan  ▰▰▰▰▱▱  3/5\n" + "─" * 60
               + "\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n")
check("a top-clipped draft's agent-like row reads as background work, not idle",
      classify(TOP_CLIPPED), ps.PANE_BACKGROUND)
check("and owing work it is carded after BACKGROUND_UNDELIVERED_AFTER_S",
      run([TOP_CLIPPED] * (bg_ticks + 3)), [ps.NOTHING] * bg_ticks + [BG_CARD] + [ps.NOTHING] * 2)

# --- the card: re-read at raise time --------------------------------------------------------
WID = "5d6e7f8091a2b3c4d5e6f708192a3b4c"
NAME = f"sutando-worker-{WID}"


class Tmux:
    def __init__(self, pane):
        self.pane = pane

    def __call__(self, argv, **kw):
        out = self.pane if "capture-pane" in argv else ""
        return type("Done", (), {"returncode": 0, "stdout": out, "stderr": ""})()


def pool():
    w = Path(tempfile.mkdtemp(prefix="pool-busy-card-"))
    (w / "state").mkdir()
    (w / "state" / "roster.json").write_text(json.dumps({"workers": {WID: {"state": "live", "label": "rev"}}}))
    wi.record_session(w, WID, "s1", runtime="claude", relation=wi.RELATION_NEW)
    wi.start_incarnation(w, WID, "s1", tmux_socket=str(w / "tmux.sock"), tmux_session=NAME)
    inbox = rem.pd.deliveries_dir(w, WID)
    inbox.mkdir(parents=True)
    (inbox / "task-owed1.txt").write_bytes(b"")
    (w / "tasks").mkdir()
    (w / "tasks" / "task-owed1.txt").write_text("id: task-owed1\ntask: x\n")
    return w


def card(pane, which=ps.CARD_UNDELIVERED):
    w = pool()
    m = HitlManager(HitlStore(w / "state" / "hitl" / "requirements"))
    return wc.raise_card(w, WID, which, runner=Tmux(pane), routed=lambda *a: False, manager=m)


check("a compacting pane with nothing beside it is not carded at raise time",
      card(with_state(no_agents(no_shell(FIX)), "compacting")).get("outcome"), "cleared")
check("an idle status with a shell still running is not carded at raise time",
      card(with_state(no_agents(FIX), "idle")).get("outcome"), "cleared")
check("control: a truly idle pane is carded at raise time", card(IDLE_TEXT).get("outcome"), "carded")
check("control: a draft naming agents and a shell is still carded at raise time",
      card(DRAFT).get("outcome"), "carded")
check("control: a draft holding its own rule is still carded at raise time",
      card(DRAFT_RULE).get("outcome"), "carded")
check("control: an artifact strip reading '2 agents' does not stop the card",
      card(IDLE_TEXT.rstrip("\n") + "\n  ⧉ 2 agents\n").get("outcome"), "carded")
check("control: a clipped draft holding a copied mode row is still carded at raise time",
      card(FAKE_MODE).get("outcome"), "carded")
check("control: a clipped draft holding a rule and a copied mode row is still carded at raise time",
      card(FAKE_BOX).get("outcome"), "carded")
# The card's own agent-row check reads only from the mode row down, never a draft's progress row.
PROGRESS_DRAFT = IDLE_TEXT.replace("\x1b[39m❯\xa0", "\x1b[39m❯\xa0notes\n  ◯ promotion-plan  ▰▰▱▱  3/5", 1)
check("control: a draft holding a progress row is still carded at raise time",
      card(PROGRESS_DRAFT).get("outcome"), "carded")
check("control: a draft cut off by the screen bottom is still carded at raise time",
      card(CLIPPED).get("outcome"), "carded")
# With the box cut off, no footer is confirmed, so a draft's progress row is never a running agent.
CLIPPED_PROGRESS = CLIPPED.replace("run 2 agents and 1 shell", "  ◯ promotion-plan  ▰▰▱▱  3/5")
check("control: a clipped draft holding a progress row is still carded at raise time",
      card(CLIPPED_PROGRESS).get("outcome"), "carded")
check("an agent row under the mode row is not carded at raise time", card(bare_row).get("outcome"), "cleared")
check("a seat listing a shell for the longer threshold is carded at raise time",
      card(with_state(no_agents(FIX), "idle"), BG_CARD).get("outcome"), "carded")
check("a top-clipped draft's agent-like row gets the background card at raise time",
      card(TOP_CLIPPED, BG_CARD).get("outcome"), "carded")
check("control: a seat working again is not carded for its background work",
      card(with_state(no_agents(no_shell(FIX)), "compacting"), BG_CARD).get("outcome"), "cleared")

print(f"\n{'ALL PASS' if not fails else str(len(fails)) + ' FAILURE(S)'} — a busy seat is not an undelivered one")
for f in fails:
    print("   ", f)
sys.exit(1 if fails else 0)
