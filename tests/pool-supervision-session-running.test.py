#!/usr/bin/env python3
"""A seat whose band says its turn is running is working, never "tasks not delivered".

A worker was carded "tasks not delivered" while its pane showed the claude-observer band
"Sutando: compacting" over an empty composer: a compaction draws no spinner row, so pane_gate read
the empty composer as idle. So:
- the band's running labels ("thinking", "using a tool", "compacting") read as working;
- its other labels ("idle", "starting", a failure) and a band quoted in the transcript do not;
- a compaction that holds still past the threshold is a frozen turn, not an undelivered task;
- a truly idle pane that owes work is still carded.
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


def bare(text):
    """The pane with nothing running beside the composer."""
    return "\n".join(ln for ln in text.replace(SHELL, "").splitlines() if "◯" not in ln) + "\n"


IDLE_TEXT = with_state(bare(FIX), "idle")
ws = Path(tempfile.mkdtemp(prefix="pool-running-ws-"))


def classify(text):
    return sup.classify_pane_text(text, "claude", workspace=ws)


# --- one capture ---------------------------------------------------------------------------
check("the captured pane (compacting over an empty composer) is working", classify(FIX), ps.PANE_WORKING)
for state in ("thinking", "using a tool", "compacting"):
    check(f"band '{state}' over an empty composer, nothing beside it, is working",
          classify(with_state(bare(FIX), state)), ps.PANE_WORKING)

check("control: band 'idle' is idle", classify(IDLE_TEXT), ps.PANE_IDLE)
# "starting" precedes a restarted seat's first turn; the others are the band's failure labels.
for state in ("starting", "billing problem", "waiting for input", "request failed"):
    check(f"control: band '{state}' is not a running turn",
          classify(with_state(bare(FIX), state)), ps.PANE_IDLE)
check("control: a band quoted in the transcript, not over the composer, does not count",
      classify("  Sutando: thinking      [-]\n" + IDLE_TEXT), ps.PANE_IDLE)
# With no band drawn, a reply quoting one can end right over the composer: indented, or after ⏺.
NO_BAND = "\n".join(ln for ln in bare(FIX).splitlines() if not ln.startswith(STATUS)) + "\n"
for quoted in ("  Sutando: thinking      [-]", "⏺ Sutando: thinking      [-]"):
    check(f"control: {quoted.strip()[:12]!r}... quoted just over the composer does not count",
          classify(NO_BAND.replace("\n\n\x1b[38;5;244m───", f"\n{quoted}\n\n\x1b[38;5;244m───", 1)),
          ps.PANE_IDLE)

# The band is a Claude Code plugin's; a Codex pane never draws one, so text like it is a reply's.
CODEX_IDLE = "• Done.\nSutando: thinking      [-]\n\n› \n\n  gpt-5.5 high · 100% left · ~/project\n"
check("control: a Codex pane with band-like text over its composer is idle",
      sup.classify_pane_text(CODEX_IDLE, "codex", workspace=ws), ps.PANE_IDLE)

# --- the ladder ----------------------------------------------------------------------------
def obs(text):
    return ps.Observation(beat=ps.LIVE, session_alive=True, watcher_beat=ps.LIVE, watcher_held=True,
                          work_outstanding=True, pane=classify(text), pane_id=sup.frame_id(text))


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
moving = [FIX.replace("52m38s", f"{52 + i}m38s") for i in range(n)]
check("the captured pane, owing work while it moves, asks for no card", run(moving), [ps.NOTHING] * n)
frozen = run([with_state(bare(FIX), "compacting")] * n)
check("a compaction that holds still is a frozen turn, never an undelivered task",
      (ps.CARD_FROZEN in frozen, ps.CARD_UNDELIVERED in frozen), (True, False))
check("control: a truly idle pane owing work is still carded after UNDELIVERED_AFTER_S",
      run([IDLE_TEXT] * n), [ps.NOTHING] * ticks + [ps.CARD_UNDELIVERED] + [ps.NOTHING] * 2)

# --- the card: re-read at raise time --------------------------------------------------------
WID = "0123456789abcdef" * 2
NAME = f"sutando-worker-{WID}"


class Tmux:
    def __init__(self, pane):
        self.pane = pane

    def __call__(self, argv, **kw):
        out = self.pane if "capture-pane" in argv else ""
        return type("Done", (), {"returncode": 0, "stdout": out, "stderr": ""})()


def pool():
    w = Path(tempfile.mkdtemp(prefix="pool-running-card-"))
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


def card(pane):
    w = pool()
    m = HitlManager(HitlStore(w / "state" / "hitl" / "requirements"))
    return wc.raise_card(w, WID, ps.CARD_UNDELIVERED, runner=Tmux(pane), routed=lambda *a: False, manager=m)


check("a compacting pane with nothing beside it is not carded at raise time",
      card(with_state(bare(FIX), "compacting")).get("outcome"), "cleared")
check("control: a truly idle pane is carded at raise time", card(IDLE_TEXT).get("outcome"), "carded")

print(f"\n{'ALL PASS' if not fails else str(len(fails)) + ' FAILURE(S)'} — a running turn is not an undelivered one")
for f in fails:
    print("   ", f)
sys.exit(1 if fails else 0)
