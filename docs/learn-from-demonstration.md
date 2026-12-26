# Learn from demonstration (moved from CLAUDE.md 2026-08-17)

## Learn from demonstration

When the user says "learn this", "remember my preference", "I always do it this way", or demonstrates a pattern:

1. **Extract the durable fact.** What is the user teaching? A preference, a workflow, a style choice, a correction?
2. **Classify it:**
   - *Preference* → update `<workspace>/.claude-sutando/projects/<slug>/memory/user_profile.md` (add to "Observed additions")
   - *Feedback/correction* → create or update a feedback core-memory file at `<workspace>/.claude-sutando/projects/<slug>/memory/feedback_*.md`
   - *Process/workflow* → save as a note in `notes/` with tag `[workflow, learned]`
3. **Update the core-memory index** `MEMORY.md` if a new file was created. For a rule that must last, state the rule itself in its `MEMORY.md` line, whether the memory file is new or one you added to.
4. **Read it back, then confirm briefly.** Run `python3 src/saved_rule_check.py --file <the file you wrote> --text "<the rule>"` and say what it prints, naming the file:
   - `loaded-every-session` → "saved to <file>; configured to load every session; actual load unverified". Only this outcome may be called a standing rule, and only as one that is configured to load every session: never say it was loaded. The check reads files and settings; it cannot see managed or launch-time settings, or that the CLI delivered the text. What upgrades the conclusion is a real signed-in session (fresh, resume, clear, compact, fork) in which the rule is seen in context. For a memory rule, the file to check and name is `MEMORY.md`.
   - `load-unverified` → "saved to <file> and read back; that every session loads it is not verified", with the reason it prints (the hook is not registered for every session start, hooks or auto memory are turned off, or the working folder is not recorded as trusted). Not a standing rule until that is fixed and the check run again.
   - `read-on-demand` → "saved to <file>; it is read on demand".
   - `not-saved` (the read-back failed, the file is a handoff note, or the file is in a memory folder the CLI does not load) → say it was not saved and why. Never confirm a save from the write alone.

### Where a rule that must last is kept

"Saved" means the write succeeded and the rule's text was read back from a place a later session is given or can load from: not a handoff note, and not a memory folder other than the one the CLI loads (below). "Loaded every session" is a second, separate fact: the rule's own text is in context without anyone opening a file, and the settings the CLI reads show that the mechanism is on (the hook registered for every session start and hooks not turned off, the working folder trusted, auto memory on). The hook script running by hand proves none of that; where the settings do not show it, the answer is `load-unverified`. It holds only for:

- `PERSONAL_CLAUDE.md`, the part above the `<!-- COMPACT-CORE-END -->` line (the whole file when it has no such line): `src/personal-claude-compact-hint.sh` injects it whenever a session starts (every source Claude Code documents: `startup`, `resume`, `clear`, `compact`, `fork`), in core sessions only (`SUTANDO_CORE_SESSION=1`). Two limits: Claude Code delivers at most 10,000 characters of a hook's text, and over that the session gets a file path and a preview of up to 2,000 characters, so a rule in an injected part longer than that is read on demand until the marker is moved up or the part shortened; and a subagent is not counted, because whether this hook runs for one is not documented.
- The core-memory index `MEMORY.md`, as the CLI loads it: the first 200 lines or 25,000 bytes, whichever ends first. A rule counts only when an index line inside that part states the rule itself. A line that only points to a memory file does not: the rule's text is then not in context.
- `CLAUDE.md` / `AGENTS.md`, for rules shared by every install (a change to the repository, not a per-user save).

Read on demand only:

- A topic memory file (`user_profile.md`, `feedback_*.md`). Nothing loads it; a session opens it when an index line sends it there. A rule written only there is saved and read on demand, however its index line reads.
- `PERSONAL_CLAUDE.md` below the marker, the same file in a session that is not the core or when its injected part is over 10,000 characters, and `notes/`.

Not a place to keep a rule:

- A handoff (relay) note. `session-state.md` shows it for one handoff and the next handoff rebuilds the file without it (`skills/relay/SKILL.md`). The note may at most point to where the rule was saved.

**Which memory folder.** The CLI loads memory from `autoMemoryDirectory` when the settings name one, else from `<claude home>/projects/<slug of the project folder>/memory`. The project folder is the repository that holds the core's working folder (the one `scripts/core-working-dir.sh` resolves): every worktree and subfolder of a repository shares the main checkout's one memory folder, and outside a repository it is the working folder itself. Where git cannot say which repository that is, the answer is `load-unverified`. The engine reads `$SUTANDO_MEMORY_DIR` when set, else a folder named after its own checkout. The two differ when the core is launched from a separate working folder or a worktree, or an override is set. When they differ, `saved_rule_check.py` answers by where the file is. In the folder the CLI loads: the normal answer, with a note that the engine reads a different folder. Only in the engine's folder: `not-saved`, naming the folder to save it in; do not claim the save.

Examples:
- "I prefer dark mode mockups" → update user_profile.md with design preference
- "When you draft emails, always start with the ask, not the context" → create feedback_email_style.md
- "Here's how I deploy: git push, then run make deploy, then check /status" → note with [workflow, learned]

