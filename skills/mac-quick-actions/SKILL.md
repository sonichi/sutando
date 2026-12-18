---
name: mac-quick-actions
description: "Direct voice tools for small Mac jobs that otherwise go to the core as a task: make a folder and move a file into it. Loaded at voice-agent startup as a manifest skill; not slash-invoked."
user-invocable: false
---

# mac-quick-actions

Voice tools that finish in about a second, for requests the voice agent used to hand to the core
(about 28 s in the voice log). Offered to the desk voice session on a Mac only: never on the
phone agent's tool table, and not at all on another platform.

## Tools

| Tool | What it does | What it never does |
|------|--------------|--------------------|
| `make_folder_and_move` | Makes a folder on the Desktop, in Documents or in Downloads, and optionally moves one file from that same place into it. | Overwrite, delete, or touch anything outside those three folders. |

## Rules

- A folder or file name is a plain name: no `/`, no `..`, no leading dot.
- A file is matched by its exact name, or by its name without the extension when exactly one file
  matches. Several matches are returned as candidates.
- A move is refused when something with that name is already in the folder, and nothing that
  appears there meanwhile is replaced.
- Only a regular file is moved, never a folder or a link. A target folder that is a link to
  somewhere else is refused.
- The boundary is checked again at the moment of the move: the file is linked in, confirmed to
  be the same file inside the same real folders, and only then is the old name removed. If any
  check fails, or the disk cannot link files, the move is taken back and nothing changes.

## Tests

`tests/mac-quick-actions.test.ts` covers the name rules and the move plan against a temporary
directory.
