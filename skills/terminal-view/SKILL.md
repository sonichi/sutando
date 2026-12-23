---
name: terminal-view
description: Background worker that lets an agent's owner watch that agent's terminal from the web, a phone or another computer. Read-only, one tmux session per agent, dialled out through the agent's own relay. Off by default (TERMINAL_VIEW_ENABLED). Not slash-invoked.
---

# terminal-view

This computer opens no port. The worker dials out to the relay the agent already uses and waits.
When the agent's owner opens the terminal somewhere else, the relay asks for a view, and the worker
attaches a read-only tmux client and sends what it draws.

## What it does and does not do

- **Watch only.** Nothing received from the relay is ever written to a terminal. The only requests
  it acts on are "open a view" and "close a view".
- **Only the sessions you name.** `TERMINAL_VIEW_SESSIONS` maps a tmux session to the credential of
  the agent it belongs to. The relay shows that session to that agent's owner and nobody else.
- **It never changes the window's size.** The client takes the window's own size and follows it.
- **At most 4 views per session.**
- **The screen is sent as it is.** A terminal can show private content, and it passes through the
  relay's servers unencrypted beyond TLS on each hop. Name only sessions you accept that for.

## Turning it on

Set these where the host keeps its environment (CLI > env > host `.env` > manifest):

| Key | Value |
|---|---|
| `TERMINAL_VIEW_PYTHON` | a Python 3.11+ that has `websockets` 14 or newer; unset, the worker is not started |
| `TERMINAL_VIEW_ENABLED` | `1` |
| `TERMINAL_VIEW_SOCKET` | the tmux server's socket path |
| `TERMINAL_VIEW_SESSIONS` | JSON, `{"<tmux session>": "<path of that agent's token file>"}` |

In a host `.env`, put the JSON in single quotes: `TERMINAL_VIEW_SESSIONS='{"my-session": "/path/token"}'`.

A token file holds one line, `<relay url>|<secret>`. It must be yours, mode 0600 and not a symlink,
and the relay must be `https` (plain `http` is accepted for this computer only). Two sessions cannot
share a credential: the relay keeps one connection per agent, and the newer one replaces the older.

Every setting but the interpreter is re-read every 30 seconds, so turning it off ends open views without a restart. The token file is checked every 5 seconds while connected: changing it, removing it or loosening its mode ends the connection and its open views.

## Files

- `scripts/terminal_view.py`: the worker. `src/terminal_session.py` owns every tmux command it runs.
- `tests/terminal-view.test.py`: a real throwaway tmux server and an in-memory relay connection.
