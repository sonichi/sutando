---
name: terminal-view
description: Background worker that lets an agent's owner watch that agent's terminal from the web, a phone or another computer. Watch-only unless typing is switched on too (TERMINAL_VIEW_TYPING); one tmux session per agent, dialled out through the agent's own relay. Off by default (TERMINAL_VIEW_ENABLED). Not slash-invoked.
---

# terminal-view

This computer opens no port. The worker dials out to the relay the agent already uses and waits.
When the agent's owner opens the terminal somewhere else, the relay asks for a view, and the worker
attaches a read-only tmux client and sends what it draws.

## What it does and does not do

- **Watch only, unless you allow typing.** With `TERMINAL_VIEW_TYPING` off, nothing received from the
  relay is ever written to a terminal.
- **Typing is one person's turn at a time.** With it on, the agent's owner can take the keyboard from a
  view. They can send printable text and named keys (Enter, Escape, Tab, arrows, Ctrl with a letter
  except D, S and Z). Line breaks, other control characters, invisible formatting characters and tmux's own
  shortcuts are refused. The newest view to take the keyboard has it.
- **Automated typing waits meanwhile.** Every guarded automated send to that pane reports "busy" until the
  turn ends. A turn never starts inside an automated line: it waits up to 5 seconds for that line's Enter,
  then is refused.
- **What ends a turn.** The person gives it back, closes the view or loses the connection; 5 minutes pass
  without a key, or 30 minutes in all; the setting is turned off (within 10 seconds); the session shows
  another pane, or its panes are synchronized; the program they took control of ends. If this worker dies
  or the computer sleeps, the turn lapses 30 seconds after it was last renewed.
- **Text left unsent is never sent for you.** When a turn ends in the middle of a line, automated typing
  still waits, so nothing is added to that line and no automated Enter submits it. Once the text has not
  changed for 2 minutes, the next automated message cuts it from the line first and logs that it did, never
  what it was. Ctrl+Y brings it back in Claude Code and Codex (the last line, if there were several).
  After every turn an automated message waits until the line has read empty for 3 seconds (this worker looks
  by itself, sending nothing), because the last
  keys may not be drawn yet. A program that has read them but takes longer than that to draw is not caught.
  Where no input box can be read (text taller than the window, a dialog, a plain shell), nothing automated is
  typed until a box shows again or the program is started again in a new pane. So a dialog open when your turn
  ends is not answered automatically: take the keyboard again and answer it, or restart the agent. Text that withstands three tries to cut it keeps automated typing waiting the same
  way. Health-check reports such a pane, never the text.
- **Stopping the agent does not wait.** A stop from the launcher ends the session at once and leaves out
  the usual `/exit`, so an unsent draft is dropped, never submitted.
- **"The program" is the pane's own process, or what its wrapper shell runs.** That inner program is
  checked just before each key, not in the same step as the key, so one key can still land in the moment
  it ends. Control taken at a shell prompt covers whatever that shell runs next. A program that opens
  another inside itself, such as an editor, receives keys as at the terminal.
- **Typing is as strong as sitting at the terminal.** Whoever owns the agent's account can run anything
  the program in that session can run. What they type passes through the relay like the screen does, and
  the relay can read it, so keep passwords out of it.
- **Only the sessions you name**, or the worker pool's too if you ask for that (below). `TERMINAL_VIEW_SESSIONS`
  maps a tmux session to the credential of the agent it belongs to. The relay shows that session to that agent's owner and nobody else.
- **Several terminals can share one connection.** Name them, and the owner sees a list and picks one. The relay
  is told a random id, the name you gave, whether each is working, idle or waiting for the owner, and for the
  last a fixed phrase such as "Waiting for a permission". Never a session name, a path or text from the screen.
  A view stays on the session it opened and ends with it; a session started later under the same name is a new
  terminal with a new id. Nothing drawn is sent until tmux has confirmed that the view is still on that session; if
  tmux moves it, or does not answer for 5 seconds, the view ends. Control is per terminal: taking one leaves the
  others and their automated typing alone.
- **It never changes the window's size.** The client takes the window's own size and follows it.
- **At most 4 views per connection**, over all its terminals.
- **The screen is sent as it is.** A terminal can show private content. It is encrypted between each
  device and the relay, but not end to end: the relay can read it, and so can anyone who can read traffic
  inside the relay's own network. Name only sessions you accept that for.

## The glance

With `AGENT_GLANCE_ENABLED` on too (the `agent-glance` skill), the same connection sends one small event for each coding agent in
the terminal list: what it is working on, its last lines and the question it asks. With `AGENT_GLANCE_ANSWERS` on, the owner can
answer that question. An agent that is not in the list sends nothing. The contract is `docs/agent-glance.md`. Both settings are
separate from `TERMINAL_VIEW_TYPING`: an answer goes to the hook that asked and types nothing. Each needs the relay's support.

## Turning it on

Set these where the host keeps its environment (CLI > env > host `.env` > manifest):

| Key | Value |
|---|---|
| `TERMINAL_VIEW_PYTHON` | a Python 3.11+ that has `websockets` 14 or newer; unset, the worker is not started |
| `TERMINAL_VIEW_ENABLED` | `1` |
| `TERMINAL_VIEW_SOCKET` | the tmux server's socket path |
| `TERMINAL_VIEW_SESSIONS` | JSON, `{"<tmux session>": "<path of that agent's token file>"}`; for a list, `{"<tmux session>": {"token": "<path>", "name": "<shown name>"}}`; `"workers"` follows the pool |
| `TERMINAL_VIEW_TYPING` | `1` to let the owner type as well as watch; off by default |

In a host `.env`, put the JSON in single quotes: `TERMINAL_VIEW_SESSIONS='{"my-session": "/path/token"}'`.

A token file holds one line, `<relay url>|<secret>`. It must be yours, mode 0600 and not a symlink,
and the relay must be `https` (plain `http` is accepted for this computer only).

Sessions with the same token file are one connection's list, in the order written, the first being the default
(at most 16). One that is not running is left out until it is. Only list sessions that agent's owner may see.

### Following the worker pool

Add `"workers"` to the agent's own entry and its list follows the pool by itself, with no edit or restart:

`TERMINAL_VIEW_SESSIONS='{"<the agent's session>": {"token": "<path>", "name": "<shown name>", "workers": true}}'`

- Left out, nothing is followed. Every worker that is created from then on is shown too, so decide it for the pool, not
  for today's workers. Put it on the agent whose pool this is.
- `true` shows the workers with no agent of their own. `"all"` also shows those with an agent of their own, which workers
  get by default when they are created. The pool lets a worker have only an agent of the owner this computer already
  serves, so it is the same person who watches, but through this agent's connection. With `true` the log says how
  many are left out.
- A new worker, a new name and a retirement show within a few seconds. The entries written in the setting come first, then
  the workers, oldest first. A session the setting names itself, under any token file, stays as written there.
- Only running workers on `TERMINAL_VIEW_SOCKET` are shown, and never a Codex app-server seat: its pane is a log.
- It reads the pool's records (`state/roster.json`, `state/workers/<id>/incarnations.json`, and with `true`
  `state/connections.json`). While one cannot be read, the workers it decides are not shown (all of them for the
  roster or `state/connections.json`, that worker for a record of its own), and it is logged once. The sessions the
  setting names stay. No roster means no workers.
- An open view of a worker ends, and gives back the keyboard if it holds it, within a few seconds of the worker
  leaving the list, even while its session still runs.

To write the workers down once instead,
`python3 skills/worker-pool/scripts/pool_sessions.py terminal-view --socket <socket> --token <file> --first
<session>=<name>` prints this value for the pool's workers.

Every setting but the interpreter is re-read every 30 seconds, so turning it off ends open views without a restart. The token file is checked every 5 seconds while connected: changing it, removing it or loosening its mode ends the connection and its open views.

## Files

- `scripts/terminal_view.py`: the worker. `src/terminal_session.py` owns every tmux command it runs.
- `scripts/terminals.py`: the list, its ids and what it says about each terminal.
- `scripts/glances.py`: the glance: whose events are sent, and where an answer may land.
- `src/worker_terminals.py`: the pool's workers, read from the records the pool keeps.
- `src/pane_typist.py`: a person's turn at the keyboard. `src/tmux_pane_keys.py` makes automated sends wait for it.
- `tests/terminal-view.test.py`, `tests/pane-typist.test.py`, `tests/agent-glance-send.test.py`: a real throwaway tmux server and an in-memory relay connection.

## Sparrow status

For an already shared terminal without Glance hooks, the owner can opt in to status from Sparrow.
Use the CLI with session activity support in the worker's PATH. In a project with discovery enabled,
check `sparrow --agent glance list_agents`. Confirm the **full** id under `sessions` for the intended
interactive agent and its current program PID in that terminal. Do not use a session name, list position,
or a different thread in the same directory to infer identity.

Set `TERMINAL_VIEW_SPARROW` on the worker to a JSON object keyed by a terminal session name already
shared on this computer. For example, for a worker named `review`:

```json
{"review":{"pid":12345,"cwd":"/absolute/project","id":"full-session-id"}}
```

Use the actual process ID, absolute working directory and native session ID from your own run.
Replace the binding whenever the process or session changes. An empty object (default) does no polling.
The worker needs the same isolated CLI profiles as the terminal. It runs a local inventory in each
configured directory at most once per Glance refresh. It never sends the inventory to the relay.
Glance hooks take precedence. An unknown, ended, ambiguous or missing match has no status.
A wait can lead the owner to the right terminal. It cannot grant a permission or type for the owner.
