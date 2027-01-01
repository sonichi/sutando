---
name: mac-quick-actions
description: "Direct voice tools for small Mac jobs that otherwise go to the core as a task: make a folder on the Desktop, in Documents or in Downloads, and bring a window to the front by its title. Loaded at voice-agent startup as a manifest skill; not slash-invoked."
user-invocable: false
---

# mac-quick-actions

Voice tools that finish in about a second, for requests the voice agent used to hand to the core
(about 28 s in the voice log). Offered to the desk voice session on a Mac only: never on the
phone agent's tool table, and not at all on another platform.

## Tools

| Tool | What it does | What it never does |
|------|--------------|--------------------|
| `make_folder` | Makes a new, empty folder on the Desktop, in Documents or in Downloads. | Move, rename, overwrite or delete anything, or touch anything outside those three folders. |
| `focus_window` | Brings one open window to the front by words from its title (or the app's name), optionally only in one app. Several equally good matches answer `ambiguous` and nothing moves. | Click, type, close or change anything inside the window. |

## Rules

- A folder name is a plain name: no `/`, no `..`, no leading dot, no control or lookalike characters.
- The place itself must be a real folder, not a link.
- A folder that is already there is left exactly as it is. A file or a link with that name is refused.
- Every tool here is an action tool: the relay's turn check is told what it did and how it went, so the core gets only what is left of the request.

## Not here

Moving a file into the folder. A move is only safe as one operation that cannot replace anything
and cannot be redirected while it runs; until the tool has that, moving stays with the core.

## Tests

`tests/mac-quick-actions.test.ts` covers the name rules, making a folder in a temporary home, and
where the tools are offered. `tests/mac-quick-actions-window.test.ts` covers the window choice, the
script that embeds it, and `focus_window` against a fake accessibility layer.
