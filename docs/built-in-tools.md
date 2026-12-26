# Built-in tools (capability catalog)

Reference for the bash/CLI tools every Sutando session can call directly. Linked from `CLAUDE.md` to keep the per-session context budget small — open this file when you need to know what's available rather than carrying it on every turn.

**Voice room tools** — the optional `ag2space-voice` skill reads, searches and writes
s.space rooms through the registered MCP connection. A `no_credential` or
`credential_refused` answer means the owner must reconnect through Connect in the app;
say that instead of saying the room is unavailable or does not exist. This applies to
name lookup with an empty room index as well as direct reads and writes. These credential
failures happen before dispatch. Other write failures can still return `outcome_unknown`
with an operation ID: do not claim nothing ran or retry automatically.

**Calendar** — the owner's calendar (Google Calendar, Outlook, …) comes from the Superpower Station
connector tools, first:
- `mcp__sutando-station__composio_find` `{"apps": ["google calendar"], "query": "list today's events"}`
  → whether the app is connected, plus the matching actions with their input schemas;
- `mcp__sutando-station__composio_exec` `{"toolkit": "googlecalendar", "action": "<from find>", "arguments": {…}}`.

Not connected → follow the `connect-apps` skill: one Connect card (a message in the owner's DM; in a
room with other people a private card under their message that only they see), the task closes, and
the answer follows by itself after sign-in. Never paste a sign-in link, never restart the engine.

The order, always: (1) the Station connector above; (2) if it is not connected, the owner's own
calendar tools when they are in your tool list (`mcp__claude_ai_Google_Calendar__*`, or `gws calendar`
if installed); (3) otherwise ask the owner what to do. **Never open the native macOS Calendar,
Reminders or Contacts app on your own** — an `osascript`/`open -a` against them raises a macOS
permission prompt on the owner's screen (the `native-pim-guard` hook denies it). Only when the owner
asked for the local app in this conversation: run the `skills/macos-tools` script with `--owner-asked`
(raw commands need the `SUTANDO_ALLOW_NATIVE_PIM=1` prefix). The owner can allow the local apps for
the host once with `python3 skills/macos-tools/scripts/native_pim_consent.py grant` in their own
terminal (`revoke` / `status` too) — tell them the command, never run it yourself, and never write
`state/native-pim-consent` (or delete a `*-automation-denied` marker) any other way: the hook denies
`touch`, redirects, `python3 -c "…grant()"` and every other spelling. That flag and
prefix are strings you write: they keep you from acting on your own initiative, they do not prove
who asked, and on a non-owner task the hook and the scripts both refuse them (`hooks/README.md`). Once the owner denied
the permission (`-1743`, stored in `state/<app>-automation-denied`), never re-prompt: say so and stop. An empty macOS Calendar is not an answer for an owner who uses
Google Calendar — say you couldn't read their calendar instead.
```bash
gws calendar +agenda --today            # fallback: today's events (table format by default)
gws calendar +agenda --week              # this week
gws calendar +agenda --days 7 --format json   # next 7 days, JSON for parsing
```

**Screen capture** — see what's on the user's screen. The screen-capture server runs on port 7845 (started by `src/startup.sh`). Every capture route requires the startup token in `X-Sutando-Capture-Token` — without it the server answers `403 {"status":"error","error":"forbidden"}`:
```bash
TOKEN="$(cat ~/.config/sutando/screen-capture-token)"
curl -s -H "X-Sutando-Capture-Token: $TOKEN" http://localhost:7845/capture \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["path"])'
# Multi-display: add ?all=true to capture every display, or ?display=N for a specific one.
# /capture-video takes the same header — it is the other capture route, gated identically.
```
Then use the Read tool on the returned path to view the screenshot. Use this for any screen-related question: "what am I looking at", "help me with this", "what's on my screen", etc.

A `forbidden` response means the header was missing or stale, **not** that capture is unavailable — re-read the token file rather than restarting the server.

`/capture` returns the display's native resolution — on a Retina screen that is
megabyte-class per frame. Frames entering a live voice session (the Watch/vision
stream, pull or push) are bounded first: anything over 200 KB is resampled to a
1280 px long edge and re-encoded as JPEG q60, measured at ~2.5 MB → ~236 KB on a
3024×1964 display. Frames share one websocket with realtime audio, so an
unbounded frame delays speech, not just vision. Reading a captured file from disk
is unaffected — the bound applies only on the way into a session.

**Windows platform tools** — `open_file` uses Windows ShellExecute with a literal target; characters such as `&`, `%`, and apostrophes are not interpreted as commands. Missing handlers return an error. Clipboard reads and writes preserve Unicode and multiline text through UTF-8. `pwsh -File src/notify.ps1 "message"` delegates Discord delivery to the shared owner-resolution and send policy, honoring the configured Claude home. Voice frames use Windows image resizing before the same frame-size limit is applied.

**Notes** — the user's second brain. Save and retrieve notes:
- Save: write to `notes/{slug}.md` with a descriptive filename
- Retrieve: search notes with `Glob("notes/**/*.md")` or `Grep` for content
- Format: each note has a YAML frontmatter with `title`, `date`, `tags` (list), then the content
- Use for: "remember this", "take a note", "save this for later", research summaries, ideas, bookmarks
- Example:
```markdown
---
title: Project idea — voice-controlled home automation
date: 2026-03-16
tags: [ideas, projects, voice]
---
Content here...
```

**Email (Gmail, Outlook)** — the Station connector first: `composio_find` `{"apps": ["gmail"], "query": "<what
you need>"}`, then `composio_exec` with the action it returns (search, read, draft, send). Not connected →
the `connect-apps` skill, as for Calendar; never ask the owner to generate an app password (connecting is
one Connect card). **After a send, read it back**: fetch the sent message by id and confirm recipient and
subject match what the owner approved before reporting it sent — that is the check the older draft/send
mismatch incidents lacked. Fallback only when the Station tools aren't available: the
`gws-gmail` skill (OAuth, no app password needed), and after that the app-password IMAP/SMTP path below:
```bash
gws gmail +send --to "to@x.com" --subject "subj" --body "body"
gws gmail +triage                               # unread inbox summary
gws gmail +read <messageId>                     # read a message
gws gmail users messages list --params 'q=keyword'  # search
```

**Signatures are never auto-inserted — append one yourself.** Gmail attaches the configured signature in its *composer*, so anything that writes a message some other way (the Gmail API, an IMAP `APPEND`-created draft) produces mail with no signature, and no Gmail setting changes that. When drafting or sending on the owner's behalf, append their signature to the body yourself — plain text plus an HTML alternative, so links render in both parts.

**Finding a specific email** — when the obvious query fails, invoke `/email-find <description>`. Broad-before-narrow playbook (full-inbox scan → partner-domain fanout → thread re-walk) that refuses to give up after one or two failed queries. See `skills/email-find/SKILL.md` for the workflow and rules around subject-mismatch + `get_thread` truncation. Per-user partner-domain mappings live in your own memory (the skill describes the file format).

**Contacts** — look up people by name or email. The Station's People store and connectors come first
(`people__list_people`, `composio_find {"apps": ["google contacts"]}`); the native macOS Contacts app
only when the owner asked for it (`--owner-asked`; without it the script refuses, exit 2; a macOS
denial exits 3 and is never retried):
```bash
python3 $CLAUDE_CONFIG_DIR/skills/macos-tools/scripts/contacts.py search "Bob" --owner-asked   # find by name
```
Use before sending email to resolve "email Bob" → actual email address. Returns name, emails, phones.
The voice/phone `call_contact` inline tool ("call Mary", "find Bob's number") is the second native
Contacts path: it runs in the voice process, which has no Station client, so it searches the local
Contacts app only behind the host opt-in (`SUTANDO_ALLOW_NATIVE_PIM=1` in the server env, or the
`native_pim_consent.py grant` marker); otherwise it answers with what the owner must do once, and a
stored macOS denial makes it answer "denied" without opening the app. It asks `native_pim_consent.py
check` / `report-error` for that verdict (one policy, no TypeScript copy); if that check cannot run,
the app is not opened.

**Google Contacts — writable in practice, but NOT via a contract Google supports.** The entry above
is macOS Contacts and is lookup-only. It is not the only contacts path: on 2026-09-04 an agent that
had been told no write path existed created a contact on a live Google account using **only the Gmail
app password already held for IMAP/SMTP** — `PROPFIND` returned 207, `PUT` of a vCard returned 201,
and a `GET` read it back (#3903).

**Read that as an observation, not as Google's credential contract.** Google's own CardDAV
documentation specifies OAuth 2.0 with a registered application, tells clients to begin at
`https://www.googleapis.com/.well-known/carddav` rather than hardcoding a discovered URI, and
documents `POST` of a vCard as the insert operation (`PUT` being the update path). The app-password
Basic-auth flow below matches none of that. It is legacy behaviour that happened to work once, on one
account, and Google can withdraw it without notice.

So: **probe before you rely on it, and never present it to the owner as a supported integration.**

```bash
# 1. DISCOVER — do not hardcode the principal URL; Google says it can change.
curl -su "$USER_EMAIL:$APP_PASSWORD" -X PROPFIND \
     https://www.googleapis.com/.well-known/carddav -H 'Depth: 0'
# 2. PROBE the collection you discovered. 207 = this legacy path is still open for this account;
#    401/403 = it is not — stop, and say so, rather than assuming the 2026-09-04 result still holds.
BASE="<collection URL from step 1>"     # observed then: .../carddav/v1/principals/$USER_EMAIL/lists/default/
curl -su "$USER_EMAIL:$APP_PASSWORD" -X PROPFIND "$BASE" -H 'Depth: 1'
# 3. CREATE. Google documents POST for insert; PUT with `If-None-Match: *` is what was observed to
#    work, and is create-only, so a retry cannot silently overwrite an existing card.
curl -su "$USER_EMAIL:$APP_PASSWORD" -X PUT "$BASE<uid>.vcf" \
     -H 'Content-Type: text/vcard; charset=utf-8' -H 'If-None-Match: *' \
     --data-binary @contact.vcf
curl -su "$USER_EMAIL:$APP_PASSWORD" "$BASE<uid>.vcf"                      # read it back
```

Get the app password from the vault (`secret-vault.py get <KEY>`); never inline it. If the probe in
step 2 fails, the supported route is OAuth 2.0 against the People API or CardDAV with a registered
client — build that rather than retrying Basic auth with the owner's secret.

**⚠ The general rule this entry exists to teach: a credential's reach is not the name of the tool you
got it for.** A Google app password is accepted by IMAP and SMTP, and — as above — was accepted by
CardDAV. Before telling the owner "I have no way to do X", spend one probe on what your *held
credentials* actually reach, rather than answering from what this catalog happens to list. Answering
from the catalog is how a capability that already existed gets reported as missing. The probe is also
what keeps the answer honest in the other direction: it distinguishes "this works" from "this worked
once for someone else."

**iMessage** — send and read iMessages:
```bash
imsg send --to "+14155551234" --text "Hello!"    # send message
imsg chats                                        # list recent chats
imsg messages --chat "+14155551234" --limit 10    # read messages
```
Always confirm message content with user before sending.

**WhatsApp** — send messages via WhatsApp (unpaired? use the guided connect flow — `skills/whatsapp/scripts/guided_connect.py`, pairing from chat, no terminal; full reference in `skills/whatsapp/SKILL.md`):
```bash
wacli send text --to "+14155551234" --message "Hello!"
wacli chats list --limit 20
wacli messages search "keyword" --limit 10
```
Optional `.env`: `WACLI_DEVICE_LABEL`, `WACLI_DEVICE_PLATFORM` (label shown in WhatsApp → Linked Devices on the user's phone).

**X (Twitter)** — post, search, read, and monitor:
```bash
python3 skills/x-twitter/x-post.py post "Tweet text"                       # post
python3 skills/x-twitter/x-post.py post "With video" --media /path/to.mp4  # with media
python3 skills/x-twitter/x-post.py search "query"                          # search recent
python3 skills/x-twitter/x-post.py read 123456789                          # read tweet
python3 skills/x-twitter/x-post.py mentions                                # recent @mentions
python3 skills/x-twitter/x-post.py timeline                                # YOUR tweets (OAuth1)
python3 skills/x-twitter/x-post.py user-timeline <handle>                  # ANOTHER account (bearer)
python3 skills/x-twitter/x-post.py engagement 123456789                    # likes/rt/views
```
`post`/`mentions`/`timeline` need X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_TOKEN_SECRET.
`search`/`read`/`user-timeline` run on X_BEARER_TOKEN alone. `timeline` resolves `users/me` and is
OAuth1-only; `user-timeline` reads the same endpoint by handle over bearer, so it works where
`timeline` cannot. Its `--limit` is 5..100 (`search`'s is 10..100 — different endpoints).
Always confirm post content with user before publishing.

**Reminders** — read/write macOS Reminders (to-do list). Same rule as Calendar: a connected task app
via the Station first (`composio_find {"apps": ["google tasks"]}`), the native app only when the owner
asked for it (`--owner-asked`; without it the script refuses, exit 2; a macOS denial exits 3, no retry):
```bash
python3 $CLAUDE_CONFIG_DIR/skills/macos-tools/scripts/reminders.py list --owner-asked             # incomplete reminders
python3 $CLAUDE_CONFIG_DIR/skills/macos-tools/scripts/reminders.py add "Call Bob" --owner-asked    # add reminder
python3 $CLAUDE_CONFIG_DIR/skills/macos-tools/scripts/reminders.py add "Fix bug" "2026-03-17" --owner-asked  # with due date
python3 $CLAUDE_CONFIG_DIR/skills/macos-tools/scripts/reminders.py complete "Call Bob" --owner-asked  # mark done
```
Use for "add a reminder", "what's on my todo list", "remind me to...", "mark X as done". A message or job delivered at a set time in an s.space room or DM goes to the platform scheduler instead (see `CLAUDE.md`).

**macOS GUI control** — click, type, scroll, press keys in any Mac app via `macos-use` MCP skill. Works in non-interactive mode (which is how the proactive loop runs), unlike Claude's built-in computer-use. Accessibility-tree based — no screenshots leave the machine.

Tools (after `bash skills/macos-use/scripts/build.sh && bash skills/macos-use/scripts/install-mcp.sh`):
- `mcp__macos-use__open_application_and_traverse` — open/activate an app, return its a11y tree
- `mcp__macos-use__click_and_traverse` — click at coordinates in a target PID
- `mcp__macos-use__type_and_traverse` — type text into the focused element
- `mcp__macos-use__press_key_and_traverse` — press a named key (Return, Tab, arrows, ...)
- `mcp__macos-use__scroll_and_traverse` — scroll in a direction
- `mcp__macos-use__refresh_traversal` — re-read the a11y tree without acting

Prefer this for any "open X and do Y" task in a native app (Zoom join, Mail compose, Finder navigation). For web pages, prefer Browser automation (below). Full doc in `skills/macos-use/SKILL.md`.

**Browser automation** — navigate, read, fill forms, screenshot web pages:

In the ChatGPT/Codex desktop app, prefer its Browser or Chrome plugin. Those
desktop browser backends are not available to a plain Codex CLI core, even
when the plugin skill is installed. For the Codex CLI core, use Sutando's
persistent Playwright profile below.

**Default: navigate within the active tab when the next URL has the same origin (scheme + host + port) as the current tab.** Only spawn a new tab for cross-origin navigation, when an existing tab is the only context that holds the relevant state (a logged-in session, a long-running app), or when the user explicitly asks for a new tab. `localhost:7844` and `localhost:8080` are DIFFERENT origins — same hostname, but different ports → different services → don't share a tab. This keeps the browser tab count bounded during multi-step flows — without it, every `mcp__claude-in-chrome__navigate` opens a fresh tab and the user ends up with dozens of half-used tabs after a research session.

Codex CLI and non-interactive use: `src/browser.mjs` uses a dedicated persistent
Chrome profile at `<workspace>/data/browser-profile`. Run setup once, sign in to
the sites Sutando may operate, and close the setup window. Later commands reuse
those sessions without accessing the user's everyday Chrome profile:
```bash
node src/browser.mjs setup                                      # one-time visible sign-in
node src/browser.mjs profile                                    # show profile location
node src/browser.mjs "https://example.com"                    # get page text
node src/browser.mjs "https://example.com" screenshot         # full-page screenshot → path
node src/browser.mjs "https://example.com" "fill:#email:me@x.com" "click:#submit"  # fill + click
node src/browser.mjs "https://example.com" --headed           # watch automation live
node src/browser.mjs "https://example.com" screenshot --timeout=60000  # override the 45s command limit
```
Actions: `text`, `screenshot`, `pdf`, `html`, `click:<selector>`, `fill:<selector>:<value>`, `select:<selector>:<value>`, `wait:<ms>`.

Claude Code's own `--chrome` browsing needs the **Claude in Chrome extension** installed
in the person's Chrome (https://claude.ai/chrome); nothing can install it for them, and
the desktop's setup card ("Let it see and act") shows whether it is there. Without it,
fall back to `src/browser.mjs` or `skills/macos-use`.

**Show browser steps as they happen.** For any task that browses on someone's behalf, post
each step (one line + a screenshot of the page), and always a screenshot before a purchase,
booking or submit: `skills/task-progress/scripts/step.py --message "…" --screenshot <path>`,
the path being a picture the working session took of the live page (`--capture <url>` is a
fresh load, never the approval shot). An owner errand and anything read from the owner's
accounts go to the owner DM, not a shared room (details in `skills/task-progress/SKILL.md`).
Non-interactive commands are bounded to 45 seconds by default; `--timeout` may
raise that command-level limit to at most 300,000 ms. Navigation uses the
remaining command budget, and declared `wait:` actions must fit the budget or
the command fails before launching with guidance to pass a larger `--timeout`.
Up to five seconds of the limit is reserved for cleanup. Normal completion,
errors, timeouts, `SIGINT`, and `SIGTERM` all close the page, context, and browser
before the command exits. A second signal during cleanup restores Node's normal
immediate termination behavior instead of being swallowed.

**File search (Spotlight)** — find any file on the Mac:
```bash
mdfind "quarterly report"                    # search by content or filename
mdfind -name "resume.pdf"                    # search by filename only
mdfind "kMDItemKind == 'PDF'" -onlyin ~/Documents  # by file type in a folder
```

**Meeting join** — join Zoom or Google Meet with computer audio:
```bash
npx tsx -e "import 'dotenv/config'; import { joinZoomTool } from './skills/zoom/tools.ts'; joinZoomTool.execute({}, null).then(r => console.log(JSON.stringify(r)))"
npx tsx -e "import 'dotenv/config'; import { joinGmeetTool } from './src/inline-tools.ts'; joinGmeetTool.execute({ meetingCode: 'abc-defg-hij' }, null).then(r => console.log(JSON.stringify(r)))"
npx tsx -e "import 'dotenv/config'; import { summonTool } from './skills/zoom/tools.ts'; summonTool.execute({}, null).then(r => console.log(JSON.stringify(r)))"
```
- `joinZoomTool` — Zoom desktop app + computer audio (no screen share)
- `joinGmeetTool` — Chrome browser + computer audio + camera off
- `summonTool` — Zoom + screen share + computer audio

**Conversational phone calls** — use the `/phone-conversation` skill:
- Outbound calls, meeting dial-in (Zoom/Google Meet), concurrent calls
- Auto-summary when calls/meetings end
- Look up contacts and calendar for numbers/PINs before calling
- The voice agent delegates "call X" and "join my meeting" requests to core via `work`
- Setup from the chat: `skills/phone-conversation/scripts/twilio-setup.py status|numbers|buy|set-webhook` buys the number and points its webhook here; only the Twilio sign-up + card are manual (SKILL.md "Setup from the chat")

**Claude Code history import** — `/import-claude-context` (`skills/import-claude-context/`): index, extract and haiku-summarise the owner's stock `~/.claude/projects` transcripts into core memory (`claude_import.md` + a budget-guarded `MEMORY.md` row), `notes/claude-import/` and People payloads. Everything is staged first (`finalize.py --stage`, the default) and shown to the owner as a digest in their DM; it lands only when they reply "bring it in" (`--commit`), "bring in <slug>" for one project, or is dropped with "forget <slug>" (`--discard`). Sessions the summariser flags as personal are held back — the digest shows only their date and a generic reason, and "include <date>" / "hold <date>" / "forget <date>" are the owner's call; people the store already has get an appended section and merged identifiers, never a replaced dossier or a duplicate. Read-only on `~/.claude`, conversation text only (no tool I/O), secrets redacted before disk; the owner's transcripts are processed by Anthropic's Claude API (the haiku subagents), the provider the Sutando already runs on, which does not train on them. Nothing is uploaded to s.space except the people the owner approves in the digest, which are saved to their People store, and nothing else leaves the machine without `--cloud`. Only after the onboarding Import button or an explicit "import my Claude history"; `--counts-only`/`--dry-run` for counts, `--new` to pick up new sessions, `--forget <slug>` (a known slug or a unique part of one — never a path) to undo one project: its note, roll-up, summaries, approved snapshot and its citations in the approved People export. The memory file and `overview.md` are rebuilt from per-project approved snapshots (`data/claude-import/approved/<slug>.json`), so committing one project never lands another's unreviewed roll-up — the digest names it "changed since approval — bring in <slug> to refresh".

**AG2 Space rooms over MCP (no desktop app)** — `skills/ag2-space-mcp/`: the hosted AG2 Space MCP runs every room Action server-side as the agent itself. `python3 skills/ag2-space-mcp/scripts/register.py --apply` registers an `ag2-space` http entry whose `headersHelper` is `ag2-sparrow-mcp headers`, which mints a short-lived token per connect from the agent credential in the ag2space channel env. Then `ag2.whoami` names the agent. Covers messages, thread replies and summons, reading Commons comments back, PDFs, publishing a page, media, Commons pages, databases, comments and folders (`room.commons.*`), and `commons.capabilities`. A Codex core uses `docs/codex-core.md` instead; the desktop app registers its own connector.

**Local skills** — check `$CLAUDE_CONFIG_DIR/skills/` for user-installed skills (video processing, etc.). Always prefer a local skill over raw commands when one exists for the task.

**Trusted capability catalog** — discover, inspect, install, and update skills
from the allowlisted repositories declared in
`skills/trusted-capabilities/manifest.json`:
```bash
C=skills/trusted-capabilities/scripts/catalog.py
python3 "$C" sources
python3 "$C" search browser
python3 "$C" inspect anthropic-skills skills/skill-creator
python3 "$C" install anthropic-skills skills/skill-creator        # dry run
# Review the dry-run output, then copy its exact commit into the write:
python3 "$C" install anthropic-skills skills/skill-creator --commit <40-char-sha> --yes
python3 "$C" update skill-creator                                 # dry run
python3 "$C" update skill-creator --commit <40-char-sha> --yes
```
Skill installs are pinned to an upstream commit and record provenance for later
updates. Tool repositories can be searched and inspected but are
install-disabled because their setup and permissions are source-specific.

**Marketplace (Superpower Station)** — install skills, activate cloud tools, and
keep them current for the signed-in owner, without the Marketplace UI:
```bash
M=skills/marketplace/scripts/marketplace.py
python3 "$M" find "lead enrichment"
python3 "$M" status                                   # missing / outdated skills
python3 "$M" install intent-leads campaign-runner     # plan; exit 3 = spends credits
python3 "$M" install intent-leads campaign-runner --yes
python3 "$M" update --yes                             # never charges
```
Skills are usable immediately, and so is a newly activated cloud tool: reach it through
`station_find` / `station_call` (state the price first when it is `confirm_before_call`). A restart
is needed only when `install` prints `RESTART REQUIRED` (the running engine started without the
Station); the owner does it from Agent settings → Runtime → Restart engine.

**Connected apps (Station connectors)** — Gmail, Google Calendar, Google Meet, Google Drive, Slack,
Linear, Notion, GitHub and many more, through `composio_find` / `composio_exec` (normally loaded;
ToolSearch is the fallback when the tool is not in your list). **Google Docs edits are partial by
default**: read the document first (`GOOGLEDOCS_GET_DOCUMENT_PLAINTEXT`; the read is kept as a snapshot
under `<workspace>/data/gdocs-backups/<doc id>/`), then `GOOGLEDOCS_INSERT_TEXT_ACTION`,
`GOOGLEDOCS_REPLACE_ALL_TEXT` or `GOOGLEDOCS_INSERT_TEXT_IN_TABLE_CELL` for the change.
`GOOGLEDOCS_UPDATE_DOCUMENT_MARKDOWN` replaces the ENTIRE document — a hook denies it without a read
from the last 15 minutes (an owner's doc was wiped that way, 2026-09-20); use it only for a full rewrite
the owner asked for, and say so. Connecting one is the `connect-apps`
skill's job: one `card` call arms the wait and, in the owner's DM, prints the one `room.message.send`
payload to post (a Connect card with your intro above it); in a shared room `--private` writes the
owner-only card and nothing is posted. Its helper:
```bash
C=skills/connect-apps/scripts/connectors.py
python3 "$C" find "google calendar"     # exact catalog app, connected or not (30s read cache)
python3 "$C" status googlecalendar      # connected? plus pending waits (30s read cache)
python3 "$C" card googlecalendar --room '<room>' --reply-to '<source_message_id>' --task '<task id>' \
  --owner-from-task [--private] [--switch] --request-file - <<'SUTANDO_REQUEST'
<the owner request, verbatim>
SUTANDO_REQUEST
python3 "$C" rearm                      # restart waiters of pending waits (startup + proactive loop)
```
The skill's precheck hook adds a `connect-apps precheck:` line on your first touch of a task naming an
app: which apps it needs, which are connected (from the cache), and the room kind from the task's
`channel_kind:` header. The owner sees, switches and disconnects connected apps in s.space →
Settings → Integrations; `card --switch` (or `await --switch`) arms a wait that resumes only once the
app is signed in with a new account.

**Any remote MCP server** (`connect https://mcp.example.com`) — the platform holds the sign-in, so no
terminal and no restart: `connectors.py mcp-add '<https url>'` (owner's own DM task only) registers a
pending connection, arms the same wait, and prints the Connect card to post (it names the connection by
id; the owner's client shows the host and signs in, or takes an API key in a secure box). Once
connected, its tools are `mcp-<slug>__<tool>` through `station_find` / `station_call`. A gateway answer
of `connect_required` (with `mcp_connect`) or `reauth_required` for one is handled the same way
(`mcp-add --connection <id>`, or `--error-file`); `not_granted` means the owner allows this agent in
Settings → Integrations. `mcp-status [id|slug|host]` lists the owner's MCP connections.

**Generate an image** — `skills/image-generation`: a picture, logo, hero image or mockup from a
prompt. By default the owner's image-capable chat agent draws it: the ask is posted in the configured
room (`IMAGE_WRITER_ROOM` / `IMAGE_WRITER_AGENT`, then an ordered fallback list, one at a time) and
its image post is downloaded. Gemini is an explicit opt-in (`IMAGE_BACKEND=gemini`), which also edits
photos (`--input`) and makes Veo videos (`--video`, needs the `google-genai` SDK). It can take
minutes, so run it in the background:
```bash
python3 skills/image-generation/scripts/generate.py --prompt "A flat-design mascot, teal and cream"
python3 skills/image-generation/scripts/generate.py --backend gemini --input photo.jpg --prompt "Replace the background"
```
stdout is one JSON line: `{"ok": true, "path": "<workspace>/results/media/generated-<ts>.png", "model"}`
or `{"ok": false, "error": not_configured|no_reply|room_error|no_image|unsupported|no_key|refused|api_error, "message", "remedy"}`
(exit 0 / 1 / 2). Deliver with `[file: <path>]` on its own line in the reply; on a failure say the
skill's verbatim message for that error (`skills/image-generation/SKILL.md`) and stop.

**Activate a cloud tool** — the `marketplace` skill (below) is the activation: `install <slug> --yes`
after the plan; a newly activated tool is usable at once through `station_find` / `station_call`.
Never send the owner to a dashboard or a Station page for it, and never ask for a restart unless the
script printed `RESTART REQUIRED`.

**App launcher** — open any macOS app:
```bash
# Windows: use the registered display name; success requires verified foreground focus.
pwsh -NoProfile -File scripts/open-app.ps1 "Paint"
pwsh -NoProfile -File scripts/open-app.ps1 "Microsoft Store"

# macOS
open -a "Safari"
open -a "Slack"
open "https://github.com"           # open URL in default browser
```
Voice and phone can use `switch_app` on macOS and Windows. The Windows CLI and
inline tool share `src/windows-app-launcher.ps1`; bundled services ship the same
backend beside their JavaScript artifacts.

Windows matches registered app IDs or exact executable paths, never window-title
substrings. It reuses an existing window (restoring it if minimized) or launches
once, then verifies the intended app actually owns the foreground. An already
foreground app is left alone; otherwise the first matching window is selected,
not a particular document or profile. Shortcuts whose identity cannot be resolved
fail rather than guessing from their display name.

An interactive desktop is required. Windows may refuse foreground activation,
especially when the agent runs in the background; the tool reports that refusal
and asks the user to select the app from the taskbar. Merely launching a process
or making a window visible is not success.

**Context drop + shortcuts** — the Sutando menu bar app (`src/Sutando/`) provides global hotkeys. **Live config**: `~/.config/sutando/hotkeys.json` (per-user override) with defaults registered in `src/Sutando/main.swift:944` (`registerHotKey()` action list). When the user asks "what hotkeys do I have", read those sources — don't quote a static list from this file (it would drift behind the actual registration).

The menu-bar app is optional and is not built or launched by the headless core's `startup.sh`; compile and launch the app separately, including `bash skills/context-drop/build.sh` when enabling context-drop. Check `tasks/` for dropped context.

## Switch model (no CLI needed)

Triggers: `/model <x>` typed in chat (a room message, not only the tray), "switch to opus", "use
sonnet", "change the model", and the question "which model are you on" / "what model is this".

```bash
bash scripts/switch-model.sh claude-opus-5          # alias (opus/sonnet/haiku/fable/default) or a claude-* id, optional [1m]
bash scripts/switch-model.sh fable --dry-run        # prints what it would do, changes nothing
bash scripts/switch-model.sh opus --confirm         # a warm core asks to confirm; this answers it (owner instruction)
```

**Report the script's `switched:` line verbatim** (`switched: model=<x> (was <y>); accepted by the
CLI…`); a non-zero exit is reported with its meaning from the list below, never as a switch. The
current model is `model` in `<workspace>/state/model-switch.json` (`previous`, `ts` beside it);
no file means no switch was recorded from here, so say the model is the runtime's default rather
than guessing. **On a Codex core, do not read that file's `model` for "which model are you on":** a
pick stays `pending` until a task has completed on it. Ask
`python3 src/codex_core_model.py in-use --state-dir <workspace>/state`, which names the model the
core is on right now: the pick itself while the task now running was started on it (the record's
`running` mark), else the last model Codex took (`working`). If the record is still `pending` and
`in-use` names the pick, say "I'm on <pick> for this task; it is confirmed when the task completes". The desktop's `core-model` local card (`agent-settings:core-runtime#model`) is the
place to point an owner who wants to switch by hand.

Types `/model <name>` into the live `sutando-core` pane through the shared sender, waits for the CLI
to accept it, and only then records `<workspace>/state/model-switch.json` (with the previous model).
A warm core asks to confirm first; `--confirm` (on an owner instruction) answers it, otherwise the
dialog is cancelled. Refuses when the input box carries text. It never writes
`settings.json`: Claude Code's `/model` persists the choice itself. On a Codex core the pick is
recorded core-only (`runtime: codex` in the same record, never the shared Codex home's `config.toml`,
so pool workers keep their own model): an app-server seat uses it from its next task, a Codex TUI from
its next start (exit 11). Exit 2 = name refused (a Claude name on a Codex core too); 3 = no live
pane; 4 = runtime unresolved; 5 = input box busy; 6 = confirm dialog not confirmed; 8 = no acceptance
seen; 11 = Codex TUI, saved for its next start.
Run from a pool worker's session it targets that worker, never the core: the worker is switched only
while its running session uses a Claude folder of its own, and the switch is recorded in
`<workspace>/state/workers/<worker id>/model-switch.json`, never in the core's record. 15 = the
worker's session runs in the core's Claude folder (or its folder could not be read): nothing was
sent, the worker needs a folder of its own and a restart; 14 = whose session to switch could not be
told, and the core was not switched in its place.
The capability lives in `skills/model-switch/`.

## Which account the core is on

Triggers: "which account are you on", "what account is Codex signed in to", "whose login is this",
and before saying an account switch took effect. `codex login status` only says "Logged in using
ChatGPT"; do not answer from it. On a Codex core run:

```bash
python3 src/codex_account.py --task-file <task file>              # the core's Codex home: "signed in as <email>, <plan> plan"
python3 src/codex_account.py --task-file <task file> --json       # {codex_home, email, plan, workspace, kind, source, verified}
python3 src/codex_account.py --task-file <task file> --codex-home <dir>   # a worker's own Codex home, when it has one
```

Always pass the asking task's `--task-file`: the account is the owner's data, so it is looked up only
for a task whose envelope verifies (`task_envelope`) and whose attested headers say the owner sent it from the owner's checked DM (the same test the
owner's card taps pass). Anything else, including a task with no tier, a voice or local task, or one
whose origin cannot be checked, exits 3: answer in the owner's DM instead, and post nothing about it in
the room. The lookup runs Codex on a private copy of the home's sign-in, so the running core's home is
never written. The home is the one the Codex core
launcher uses, with the same checks; a home it would refuse is reported, not read. It asks Codex
itself (`account/read` on a short-lived `codex app-server`); `verified` is true only when Codex names
an account. Codex naming none proves nothing (the copy cannot reach a sign-in kept in the keyring), so
it then reads the email and plan claims of the home's `auth.json` id_token, and `verified` is false:
say the answer comes from the saved sign-in and was not confirmed. When neither names an account,
`verified` is null and it exits 1: say you found no sign-in, not that Codex is signed out. Codex is
found on the launcher's own PATH (`src/agent/launch-path.sh --codex-path`), so the desktop's
`cli/codex/bin` copy is used. It prints only the email, plan, workspace and login kind, never a token,
and never print or quote `auth.json` yourself. Pool Codex workers run under the core's home today, so
the core's answer is theirs too.

## Switch the core's account

Triggers, from the **owner in their DM only**: "switch account", "use my other account", "sign in
with another account", "add an account", or a tap on the core account card. Post the card; never
start a sign-in yourself and never take a sign-in code or token in chat (if the owner pastes one,
do not use it: tell them to paste it into the card's encrypted box, or in Settings, in the app's own box;
an API key pasted in chat is exposed: tell them to delete it in the Anthropic Console or OpenAI dashboard and add a new one through the card).

```bash
python3 skills/account-switch/scripts/account_card.py post --room <owner DM>   # the card
python3 skills/account-switch/scripts/account_card.py status                   # the same facts as JSON
```

The card names the account in use and carries two row menus any client draws (a phone too):
"Account" (on a Codex core each account saved on this Mac, from the desktop's store, then "Add
account…", which points to Settings → Connections → the Sutando core's row → "Switch account"; on a
self-run Claude core "Add account…" signs a new claude.ai account in from the card itself, its code only
in an encrypted box, and saves it without switching; there "Add API key…" saves an Anthropic API key pasted
into an encrypted box, shown only as "API key · <last 4>", and "Use" on it moves the core and its shared-folder
workers onto it with no restart; on a Codex core "Add API key…" saves an OpenAI API key through the same box,
and "Use" on it logs Codex in with it and restarts the core) and
"Runs on" (Claude Code / Codex, as the runtime card). A tap reaches `account_card.py reply` through
`src/agent_card.py click`; picking a saved account restarts the core on it and the card confirms the
outcome in the DM; a "Runs on" pick is the runtime card's own switch. Details: `skills/account-switch/SKILL.md`.

## Switch the core's runtime (Codex / Claude Code)

Triggers, from the **owner in their DM only**: "switch to Claude Code", "use Codex", "run on Codex",
"换成 Claude Code", "切到 Codex", or a tap on the core runtime card. Post the card; never run
`start-cli.sh --runtime` or `--restart` from inside the core.

```bash
python3 skills/runtime-switch/scripts/runtime_card.py post --room <owner DM>   # the card
python3 skills/runtime-switch/scripts/runtime_card.py status                   # the same facts as JSON
```

The card marks the runtime in use and offers "Codex" and "Claude Code". A tap checks the target is
signed in before anything stops (otherwise it answers "Sign in first" with that runtime's sign-in
controls in the card, keeps the tap, and switches by itself once the sign-in is there), then restarts the core onto it after the current turn and confirms in the DM from
`state/core-runtime.json` and the desktop's selection. Tasks, memory and the workspace carry over; the
live conversation does not. Details: `skills/runtime-switch/SKILL.md`.

## Check quota

Triggers: "how much quota do I have", "am I near the limit", "when does it reset", and any paused
or refused core turn. Read `<workspace>/state/quota-state.json` (written by the credential proxy,
`skills/quota-tracker`): `utilization_5h` and `utilization_7d` (0..1 of each window used),
`resets_at_5h` / `resets_at_7d` (ISO times), `last_checked` (ISO), and `checked_at`,
the earlier time of a window that was not read then. A time older than
6 hours, or no file, means the quota is **unknown**: say so, do not quote stale numbers.
`python3 skills/quota-tracker/scripts/read-quota.py` prints the same with remaining percentages and
`--gate` exits non-zero when the core is not routed through the proxy or the state is stale.
`--accounts` lists every recorded login by email and organisation, `*` on the one the core is on
now, so two organisations under one sign-in address are told apart; that output is for the owner. A
core paused on "usage limit reached" resumes on its own at `resets_at_5h`; switching to a smaller
model (above) is the way to keep going before then. A core that died on a limit is not relaunched
until the reset (or, when none can be read, a retry every 5 minutes for a usage limit and a
backoff of 5 to 60 minutes for a rate limit), and the owner gets one DM saying so; on the desktop
the same moment presents the `core-model` card. The 5-minute tries are one pause: one DM, and the
card is kept up throughout, renewed every 30 minutes; a model or account switch, or a limit that
needs other help (another account, not another model, or the reverse), starts a new pause and DM.
While a window that covers every model is used up, it names the limit, with its own reset; a model's
own window that lifts later names the next hold.
A usage limit is held until its own reset, however far, and its hold (`state/core-limit-hold.json`)
says which limit it is: `window` (`five_hour` or `seven_day`), `all_models` (whether every model is
covered) and `reset_at`, with the same in words in `reason` ("core paused: weekly usage limit on all
models, resets ..."). A limit that covers every model offers another account in that DM, not
another model, and presents no `core-model` card, whose controls only change the model. Picking a
model on that card (Agent Settings, Runtime, Model) while the core is held writes it and starts
the core on it at once;
a hold binds only the model family it was seen on, so the watchdog revives a core switched away from
it too. While it is held, the owner's bare reply "switch to <model>" sets the model for the next
launch (`switch-model.sh --offline`) and lifts the hold; "retry now" lifts it as is; the next revive
then starts the core. A hold binds only the Claude account it was seen under: after signing in to
another account, the next restart launches the core at once. Signing in with `/login` in the running
core's terminal resumes it in place: once the pane sits idle with nothing run since "Login successful",
the core supervisor types `/startup` once, which re-arms the task watcher (unless the task-watch Mod already runs it) and crons. For engineers: `python3 src/core_limit_hold.py status` prints the hold and
`... clear` lifts it.
