---
name: account-switch
description: "The core's account card in the owner's DM: which account the core (Codex or Claude) is signed in to, a switch to an account saved on this Mac (Codex core: restarts the core and confirms; self-run Claude core: through this Mac's Keychain, no restart), and adding another (self-run Claude core: a sign-in from the card, its code only in an encrypted box, or an Anthropic API key pasted into an encrypted box and used with no restart; Codex core: an OpenAI API key pasted into the same encrypted box, used through Codex's own login and a restart; elsewhere a pointer to Settings). Owner-only, DM-only; a sign-in code or API key never travels as a chat message."
user-invocable: true
---

# account-switch

Use it when the **owner, in their DM**, asks to switch, change or add the core's account, or asks
which account the core is on and wants to change it. Anyone else, or any other room: say the
account is switched from the owner's DM and do nothing.

```bash
python3 skills/account-switch/scripts/account_card.py post --room <owner DM> [--reply-to <event>]
python3 skills/account-switch/scripts/account_card.py post --room <owner DM> --print   # the card, not sent
python3 skills/account-switch/scripts/account_card.py status                          # JSON: in use + saved
```

Posting the menu as your own ask of the owner (they did not ask for it)? Add `--asks`: it waits on
them (`pending`, with an end a day out) and is closed under its own id once they press.

The Codex app-server seat runs `account_card.py post --signed-out` itself (no `--room`: the core's checked
owner DM) when the core's login is refused even after it restarted the app-server on the login on disk;
that card leads with "Codex isn't signed in anymore." and offers the same switch.

`post --owner-dm --lead <words>` posts the same card, unasked, to the core's checked owner DM with
`<words>` opening it: the core's quota notice (`src/core_quota_notice.py`) sends it once per usage
limit, from the Codex seat and the Claude Code core's monitor, with `--retry` adding a Retry button
that sends the owner's "retry now" (the Claude core's limit hold acts on it; a Codex core's card has none). Never post it that way yourself.
`--owner-dm` and leaving out `--room` go to the same DM; with `--signed-out`, `--lead` replaces the
"isn't signed in anymore" line.

Each switch this skill makes on a self-run Claude core (a tap or the automatic one) is kept in
`state/claude-signin-moves.json` (`scripts/signin_moves.py`: folder, account key, time, tap or auto;
identifiers only). A session's monitor reads it through `account_card.py session-account [--seat <tmux
session>] --start <a> --dest <b> --org <org>` when that session's Claude Code asks "This session belongs to
another account". It copies the session only when the account is the one this skill last moved the folder
to, within 7 days, the folder still holds it, and the owner has approved that exact pair (start account,
destination address, destination organisation as the screen draws it). The owner approves a pair
before a switch: when the pair a "Use" pick will draw (the account the folder is on, then the new one) is not
approved yet, the pick posts one question that says the open sessions, workers included, continue on the new
account, that this copies their history and files there, that it can't be undone, and that it covers later
switches between the two, automatic ones too. Only its "Switch" button (within 5 minutes, once, while the folder
is still on that account) switches and approves; "Keep the account in use" does neither. It approves exactly the pairs its words were
built from; when they are no longer what the switch would draw (an account's organisation name was learned since),
nothing is switched or approved and the question is asked again with the new words. When the question can't
be shown, or a switch is made without it (Settings, `claude_signins.py switch`), the switch approves nothing and
each session's screen asks. An automatic switch approves nothing and uses a pair already approved. Pressing "Switch" on that question is itself the consent for the sessions that were on the account the switch
left: the switch's record keeps the account left (its address and organisation) and that the owner confirmed it,
and a session's screen is covered when its "Started as" is that account (its address and organisation) and its
login is the account switched to (its address and organisation). An organisation drawn must be the saved one of
that account (one address can sit in several organisations, each another account); none drawn counts for a
personal account only, since the recorded screens draw a team's name, so a team's account, or one whose
organisation is not saved, with none drawn asks.
Both screens are one flow, and the yes is used up by the answer: one function (`session_account_gate.answer_and_close`)
presses Continue for the monitor and for the owner's tap alike and closes the seat's flow with the answer, whichever
way it went (an unknown outcome closes it too, and the owner is asked). Only a seat parked on a second screen with
nothing pressed on it keeps it, within 15 minutes and the same pane process. Any first screen drawn that the switch does
not cover closes the flow before any "already tried" check. The drawn screen is kept once per distinct drawing in `<workspace>/state/account-screens/` (at most six), local only: addresses and
organisation names (and every other word that is not fixed screen text) are replaced by letters of the same width so the wrapping is kept, accents and vowel signs are dropped, and the row marker is ignored when deciding whether a drawing is new, with the pane width (of the pane the screen is read from), the Claude Code
version and what was decided; it never goes into a card, a room, the relay or a PR. A try
that could not confirm its selection is read again every 8 seconds, up to six times; its one card follows a
minute after the screen was first seen. Each answer's line in `logs/account-move.log` carries the seat, the
switch, the outcome and, when it stopped short, `detail`: why (no row to select, the selection not drawn, a move
not sent, the screen differing after the moves, the screen not moving on, ...). A switch made by a plain "Use"
pick, in Settings, by `claude_signins.py switch` or automatically is not covered: each session's screen asks.
Otherwise the owner gets one card:
"Continue, and don't ask again" (keeps the pair, `--approve`, and copies the session; the screen's own row of that
name is chosen only when the account has no organisation, because the screen after it may not name one),
"Continue this once" or "Leave it".
Never run it yourself.

Never start a sign-in yourself, and never ask for, accept or repeat a sign-in code, link code,
token or API key in chat. If the owner pastes one, do not use it; tell them to paste it into the add card's
encrypted box (a self-run Claude core, or a Codex core for an API key) or in Settings, in the app's own box. An API
key pasted in chat is in the room's history: tell them to delete it (Anthropic Console or OpenAI dashboard) and add
a new key with "Add API key…".

## The card

- **In use.** A Codex core (TUI or app-server seat) is read by `src/codex_account.py`; a Claude core
  by `claude auth status --json` under the core's config dir. Addresses are masked (first letter and
  domain) on the card. The account in use reads "email · organisation" (one email can be in several
  organisations): a Claude core's from the folder's `.claude.json` `oauthAccount` organisation name when it
  names that email, a Codex core's from the workspace name Codex reports; the email alone when there is no
  name, never an id. A label too long for a button keeps the email whole and cuts the organisation ("…").
- **Saved accounts, one store per runtime, on every install.** The engine keeps them, with or without the
  desktop app, and the desktop's Settings reads and writes the same stores through their command lines (below).
  A Codex core's ChatGPT sign-ins are kept by `scripts/codex_signins.py`: each whole `auth.json` in this
  computer's Keychain (service `Sutando saved Codex sign-in`, in base64 parts because one `security -i` line
  cannot carry a whole one), and `<workspace>/state/codex-signins.json` (0600) naming per key the label (the
  email), which write is current and a domain-separated fingerprint of it; never a token. A new copy is read back whole
  before the index names it, and only then is the previous one removed. `post` saves the signed-in account
  first, so a later sign-in never loses it. The other saved accounts are items of the "Account" menu (below).
  The key on a button is 16 hex of a hash of Codex's account id and the person's email (one ChatGPT workspace
  id is shared by everyone in it); it names no account and carries no credential. A button made with an
  earlier engine's workspace-only key never switches: it asks for a fresh card.
- **Add account.** On a self-run Claude core, see "Add account… on a self-run Claude core" below.
  Anywhere else it answers with where to sign in: Settings → Connections → the Sutando (on this
  computer) row → "Switch account". The app's sign-in terminal shows the link and takes the code in its
  own box. Then the owner asks for the card again.

**One store, moved once.** The desktop app used to keep its own copies: Claude sign-ins under
`<app support>/accounts/claude/` (keyed by the email alone, so one email in two organisations kept one copy)
and Codex sign-ins as files under `<app support>/accounts/codex/` (and `codex-external/` for a core it did not
bundle). `import-desktop` adds each of them here once and never drops one: a Claude copy goes under the account
its token is (Anthropic's profile answer, else the identity the desktop kept beside it), a copy this store
already holds (same token) or a working copy of that account already saved is kept as it is, a saved copy
marked expired is replaced; a copy with no sign-in or no account that can be told is left and reported. The
card runs it once per data folder (copies only); the desktop runs it with `--retire`, which leaves in its own
index or folder only what was left, once each moved copy reads back here. No Keychain item is deleted.

**An owner the profile has not confirmed is not remembered.** When the profile gives no answer, or refuses
the copy's token (as it does an expired sign-in), a desktop copy can only be filed by the identity the desktop
kept beside it, which can name another organisation on the same email. Beside an account already saved here,
working or marked expired, such a copy changes nothing: it is not counted as already held, it replaces no
expired sign-in, nothing is remembered about it, and `--retire` leaves its desktop entry. It is reported in
`left`. After no answer, with `retry: true` ("… has not been confirmed yet, so it was left for the next
start"): the next run asks the profile again and files it under its own organisation. After a refusal (401
or 403), with `retry: false` ("Anthropic didn't accept it, so whose it is can't be confirmed …"): asking again will not change it, the
usual case being an older, expired copy of an account that is saved and working, so the import can settle.
Beside a saved account marked expired a refusal keeps `retry: true`: only the copy's access token was refused, and
it may be the sign-in that still works. The import never tries its renewal token, since a renewal uses it up.
With no account of that name saved here, a copy the profile has not confirmed is still added under the kept
identity, as before, unless it may be an account that was removed (below).

**Removed stays removed.** `forget` first records the account's store key (16 hex, no address, no secret) in
`<workspace>/state/claude-signins-forgotten.json` or `codex-signins-forgotten.json` (0600; no cap, since a
dropped key would let that account back in while the desktop's copy remains: about 40 bytes per removal).
`import-desktop` does not add a desktop copy of a recorded account again, once Anthropic's profile or a known sign-in
says that it is that account's: it counts it in `forgotten` and leaves
the desktop's copy where it is. Saving that account again on purpose (`save-current` with it signed in, `adopt`
of a new sign-in) takes it off the record. If the record exists but is not, as a whole, what this version writes
(invalid JSON, or valid JSON with any entry out of shape, another `v`, or an unknown field), it is never written over:
`import-desktop` adds nothing new and reports each such copy in `left` with `retry: true`, and `forget` is
refused with nothing removed, until the file is put right by hand; both answers name it by its path in the
workspace (`state/claude-signins-forgotten.json`). Never delete it, and never advise that: it is the only record of
the removals. While it cannot be read, each account card of the core says so and names it.

A desktop copy that names only part of an account (an email alone, as an older desktop kept it) has another
key than the whole account, so the key alone cannot tell it is the one removed. For a Claude sign-in `forget`
therefore also keeps, in `state/claude-signins-forgotten-who.json` (0600, read whole or not at all like the
record), a short hash each of the removed account's id, organisation id and email, and the fingerprints of its
sign-ins that the saved list held (at most eight, the same hashes); it names no account. Saving the account again
takes all of it off. When only this file cannot be read, `forget` still removes the account and names this file as
the one to repair, each account card of the core names it too, and `import-desktop` holds back what it cannot tell.
Never delete it either: every earlier removal would then count as one recorded without parts (the last points here).
A copy that holds one of those sign-ins is the removed account, whatever it names, and the profile is not asked.
Otherwise `import-desktop` compares a copy by the parts when its key is not a removed whole account:

- When both name an account id and an organisation id, those decide and the email does not. The same two ids
  under another email (another spelling, a changed address) are the removed account: counted in `forgotten`
  when Anthropic's profile names them, held when only the desktop's kept identity does. Ids that differ (the
  same email in another organisation) are two accounts once the profile has named the copy's: the other one is
  added, and a saved one is never touched. The store key itself is unchanged.
- A copy that cannot be told from a removed account is **held**: not added and not counted in `forgotten`. That is
  a part copy that agrees with a removed account on every part both name; any copy on a removed account's email
  while the profile has not confirmed it, since the desktop's kept identity can name another organisation there;
  any copy on the email of an account that was removed while only its email was known; a copy whose kept identity
  is the removed account itself, for the same reason; and one that an earlier run found to be a removed account.
- With no answer from the profile, a held copy is reported with `retry: true` and tried again at the next start.
  Once the profile says whose it is, it is counted in `forgotten`, or added.
- When asking again changes nothing (the profile refused the token, or named the owner and the removal names only
  part of an account), it is reported with `retry: false`, `held: true`, `fp` and `name`, and the import settles.
  With `kept`, the profile did name the account, and only the address the desktop kept is a removed one's: `name` is
  the account's address now. The core's account card then says once for each such copy that it was not brought over, that nothing was
  deleted, and that "Add account" brings it back (three addresses at most, then how many more); the card's
  fallback line says it in short. It counts as said only after a card with it was posted
  (`state/claude-signins-desktop-told.json`); until then the import is not marked done. After a crash right after
  the post, or from two cards built at the same moment, it can come twice.
- A copy held against an account removed by its email alone is settled only by the owner signing in to that
  account again, which saves that one account. The removal stays on record (saving an account takes its own
  key off the record and no other), so other organisations on that email stay held.
- A removal recorded before the parts were kept has none on record: while one exists, every part copy is held
  until the profile answers, an unrelated account's too, and a whole copy is held when one of its part forms is a
  removed key.
- Ways back that remain, each for a sign-in never saved here. While the profile does not confirm the copy: one that
  names only an earlier email of the removed account; and, after a removal recorded without parts, a whole copy
  that names another organisation on that email. After a removal recorded without parts, also when the profile
  confirms it: the same account under another spelling of its email or a changed one, when the desktop's copy does
  not name the email as it was removed either, since that record is a digest of the email as written. (When it does,
  the profile's ids with that email are the removed key, and the copy counts as removed.) After a removal that names
  an email alone, or one recorded without parts: a copy the desktop kept under a different account that is saved here,
  once the profile names the removed account under an address it changed to since. Never say that a removed account
  cannot come back.
- What the owner is not told: a refused copy beside a working saved account of the name it was kept under settles
  without a word (usually an older copy of that account, but it can be another organisation's); a copy waits for
  as long as the profile gives no usable answer; and another organisation's sign-in that was once saved under the
  removed account, because the profile gave no answer then, counts as that account's for good, also when the profile
  could name its owner. "Add account" is the way back.

```bash
python3 skills/account-switch/scripts/claude_signins.py version            # {"ok":true,"api":2,...}
python3 skills/account-switch/scripts/claude_signins.py --workspace WS [--config-dir DIR] \
    list [--used-by] | save-current | switch KEY [--expect KEY] [--unsaved save|leave] | sign-out [--unsaved save|leave] | forget KEY | adopt STAGING
python3 skills/account-switch/scripts/claude_signins.py --workspace WS import-desktop STORE [--retire]
python3 skills/account-switch/scripts/codex_signins.py --workspace WS \
    list [--auth-file F] | save-current --auth-file F | forget KEY [--auth-file F] | import-desktop DIR... [--retire]
```

Each prints one JSON object and never a secret.
`claude_signins.py save-current` answers `"unsaved": true` when the sign-in in use was not saved, so replacing it loses
it; its `note` alone does not say so, as it may be about something else.

**A worker's own folder** (`<core folder>-workers/<worker id>`, told by its path) can be the `--config-dir` of
`claude_signins.py` from `api` 2 on. Give the folder exactly as the worker is started in it: Claude Code names its
Keychain item by that text. What differs from the core's folder:

- `switch` away from an account that is not saved changes nothing and answers `"unsaved": true`. Ask the owner, then
  repeat it with `--unsaved save` (the account joins the saved list, also when it was removed from it) or
  `--unsaved leave` (its sign-in is gone from this computer). `save-current` adds no account for such a folder.
  It answers the same when the account is saved but the sign-in in use could not be saved over that copy: the account may
  then need a new sign-in later. There, `save` keeps it by the name in the folder's settings.
- An account that was signed in again since the worker took it: the later saved copy is never written over with the
  worker's older one, and `switch` to the same account gives the worker the later one. When the worker's own copy is
  one no saved copy knows, that takes `--unsaved leave`. A later copy that Anthropic refused is the exception: the one
  in use, the core's too, is saved over it.
- An API key set for the folder (`apiKeyHelper`) is not taken out; a `switch` says that its sessions keep using it.
- `sign-out` (a worker's folder only) takes its sign-in out, for a worker that is being removed: otherwise its account
  stays in use there and no other folder can take it. It asks about an account that is not saved in the same way.

When the core leaves an account that a worker is signed in to in a folder of its own, the core can't take it again
until that worker leaves it. The core's card says so in its question before the switch, also when the switch is already
approved (that question then approves nothing); an outcome says it when the question could not be shown, and so does the
line after an automatic switch at a limit. When a worker's account can't be read, each of them says that the way back
can't be confirmed. `claude_signins.py switch` does not: read `list --used-by` first.

For every folder, the core's included: `switch` also works when the folder has no sign-in (one that fails leaves it
without one). A core with none whose settings still name an account is refused: its sessions may read theirs elsewhere. It refuses an account in use in another of these folders, and `forget` refuses one in use in any.
Putting a new sign-in in use in the core ("Sign in again") is held to the same rule. A worker without a folder of its
own shares the core's, so it is no second user. `forget` is also refused while the core's folder is not known.
`list` gives each account's `email` and reads no Keychain item. `list --used-by` reads each folder's to add `used_by`
(`"core"` and worker ids; null when the workers' folders could not be read; where only a folder's Keychain item could
not be, the account its settings name).
A worker's folder that still holds a sign-in counts as using it, whether that worker is running or not.

A **Claude core** (any; "self-run" below means the same) keeps its saved sign-ins in this computer's Keychain
(`scripts/claude_signins.py`):

- **Save.** Each `post` saves the folder's current sign-in: the `claudeAiOauth` object of Claude Code's
  Keychain item for the folder (`Claude Code-credentials-<8 hex of sha256(folder)>`) becomes a
  generic-password item of service `Sutando saved Claude sign-in`, account = the account's key (16 hex of
  a hash of the non-secret `oauthAccount` ids; it names no account). `<workspace>/state/claude-signins.json`
  (0600) keeps per key the label ("email · organisation", the email alone without an organisation name;
  never an id) and the non-secret `oauthAccount` identity. No token is ever in a file, a log, an output or
  any process's arguments: reads use `security find-generic-password -w` (stdout to a pipe), writes use
  `security -i` with the command and the secret on stdin.
- **Use.** Made at once, no restart: the current sign-in is saved first (so a switch can always be undone
  with "Use" on the previous account), the saved one replaces `claudeAiOauth` in the folder's item (the
  rest of the item kept) and is read back, then `.claude.json` `oauthAccount` takes the saved identity
  (written whole). A failure puts the previous item back; a settings write that failed is read back
  first: the switch is told as made only when the new identity is in place and the Keychain item reads
  back as the new sign-in (by fingerprint); otherwise both stores are put back and read back, and the
  answer says "Nothing changed." only when they were, else what it could not confirm. Answer: "Switched to <label>. Sessions follow on their next request." Running sessions re-read the item within about 30 s; the core is not restarted.
- **Only a working sign-in is switched to.** Before the write, a saved sign-in expiring within 5 minutes
  is refreshed with its refresh token at Claude Code's token endpoint; the renewed one is saved back to
  its item and used. Refused by the endpoint with `invalid_grant` (400/401/403): "<label>'s saved sign-in has expired, so I kept
  the account in use. Tap "Add account" to sign <label> in again." No answer, another status, a refusal
  without `invalid_grant` (a proxy's 403), or an
  answer without a token and an expiry more than 5 minutes away is "I couldn't check …", never taken as working. Either way the folder is untouched.
  When the folder is already on <label> with a sign-in no saved copy knows (a terminal `/login`),
  "Use <label>" changes nothing, whatever the saved copy's state: it answers "You're already on <label>…"
  with a fresh card whose "Replace saved sign-in" is the only way to keep the one in use; it never writes
  the saved copy over it or sends the owner to "Add account". If that card can't be posted, the answer
  says nothing changed and to open the account card again.
  When the sign-in being left was not saved, the answer names that account, not the one switched to.
- **Each saved sign-in is its own row.** A saved sign-in is keyed by its account id, organisation id and
  email together, so two under one email never share a copy. When two saved sign-ins share an email, each
  label names its organisation, the personal one included ("<email> · <email>'s Organization"); a
  personal organisation is otherwise left out. Labels that still read alike get " #1", " #2".
- **A sign-in known not to refresh is not offered as a switch.** When the token endpoint refuses a saved
  sign-in's refresh token (`invalid_grant`), the list notes it (no secret). The card then shows that
  account as "<label> (sign in again)", whose tap is the ordinary "Add account" (its words say so), and
  says "<label> can't be switched to: its saved sign-in no longer works. Pick it in the menu to add an
  account, and sign in to that same account and organisation: the sign-in is saved for whichever one you
  choose on the sign-in page." The new sign-in is saved under the account it turns out to be, never
  under the entry tapped. A check that
  could not be made (no answer, a proxy's refusal, another status) never marks it. Saving that account's
  sign-in again clears the note.
- **Leaving an unsaved sign-in asks first.** While the card says the sign-in in use isn't saved, each
  "Use" asks: "The sign-in in use isn't saved, so going back to it may need a new sign-in. To keep it,
  cancel and tap "Replace saved sign-in" first. Switch anyway?" Then the switch is not refused. On a card that did not ask,
  because the sign-in was saved when it was posted, a "Use" changes nothing and a fresh card that asks takes its place.
  An automatic switch at a limit goes on, and its line says that the sign-in it left wasn't saved.
- **Held while the pool would restart workers.** The worker pool's sweep runs its account move after any
  change of the folder's account, tapped or not, and on this version that move restarts idle workers. So
  "Use" is refused, and the card says so, while `skills/worker-pool/scripts/pool_account_move.py` exists
  without `adopts` (the no-restart move). With no pool installed, or a pool whose move adopts the
  sign-in in place, the switch is made and the pool's move (`follow`) is started, adding its one sentence about the workers.
- **Whose sign-in is in the folder** is told by the token, never by `.claude.json` or by time: the index
  keeps a fingerprint (16 hex of a hash) of each refresh token saved. A token saved under K means the
  folder is on K: the card marks K as current, K's copy is refreshed, and `.claude.json` is put back to K
  if something rewrote it. A token new to this computer is saved as a new entry, for an account
  `.claude.json` names that has no saved copy yet. Over a saved copy it is saved only with proof: a late
  refresh write-back of the previous account, a refresh that rotated the token (Claude Code stores the
  refresh token a refresh answers with) and a sign-in made elsewhere look the same on this computer, so
  on each card and before each switch the token's access token is asked about at Anthropic's profile
  endpoint (`GET https://api.anthropic.com/api/oauth/profile`, the request Claude Code itself makes; the
  token travels only as that request's bearer, a redirect is not followed). Only an answer naming the
  same account id, organisation id and email as the account `.claude.json` names saves it over that
  account's copy and records its fingerprint, so a sign-in whose token was rotated while in use is still
  there to switch back to. The item is read again after the answer: if Claude Code refreshed it meanwhile,
  nothing is saved. A switch reads the item once more just before it replaces it, whatever the checks
  before it answered (this one, or the refresh of the saved sign-in): if it is no longer the item the
  switch started from, it answers "The sign-in in use changed while I was checking, so I didn't switch to
  <label>. Nothing changed. Tap it again." No answer, a refusal, a partial answer or another account's saves nothing:
  the card then says "This sign-in isn't saved yet. …" and offers **Replace saved
  sign-in** with a confirm ("Keep this as the saved sign-in for <label>? I can't tell whose it is: choose
  this only if you signed in to <label> again or it was refreshed, not if you just switched away from
  another account."). The tap acts only
  on the sign-in the card showed (its fingerprint is kept with the card); a changed one is refused.
  Switching away is always
  allowed; when the sign-in left was not saved, the answer adds "The sign-in you left wasn't saved, so
  going back to <label> may need a new sign-in."
- **Refused** when `<folder>/.credentials.json` exists (sessions read that file, not the Keychain, so a
  switch would not reach them); the card says so, and that file is never read or changed. Refused too
  when the folder has no Claude Code Keychain item (none is created), and when a record is too large for
  one `security -i` line (4095 bytes, so about 4 KB); nothing changed. That record is Claude Code's sign-in and, beside
  it, the sign-ins of its connected apps (`mcpOAuth`), which belong to this computer, not to the account: they are
  kept as they are and never dropped to make room. It is told at the tap, before any confirmation, with its size and what to
  do: `/login` in the terminal this agent runs in (another Claude Code signs in another folder), or `/mcp` there to clear an app's sign-in. The card, and nothing else (not its
  fallback line, the script's output or a log), names up to three apps with the largest sign-ins, read from the record's keys. No other writer is used:
  another program's write (the Security framework from Python, say) makes macOS reset the item's partition list from
  `apple-tool:` to that program's own, and `security`, which Claude Code reads the item with, is then no longer on it. Each
  saved sign-in holds `claudeAiOauth` alone (under 1 KB), so it always fits and is not kept in parts.
- **Forget.** A third row, "Saved", has a "Forget" menu of the saved accounts other than the one in use;
  each asks to confirm, then deletes that account's Keychain item and index entry. When the item is gone
  but the list could not be updated, the answer says so, and Forget again finishes it.

- **Add account… on a self-run Claude core** (`scripts/claude_add.py`, through the shared
  `src/claude_signin_handoff.py` the claude-local adapter signs in with too). Subscription (claude.ai)
  accounts only. The tap starts `claude auth login --claudeai` under a detached supervisor with
  `CLAUDE_CONFIG_DIR` a new folder `<workspace>/state/claude-add/home` (0700), `BROWSER=/usr/bin/true`, stdin a
  private FIFO, and no `CLAUDECODE`, `CLAUDE_CODE_CHILD_SESSION`, `CLAUDE_CODE_OAUTH_*`, `ANTHROPIC_BASE_URL`,
  `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN`. A card ("Add account", its own id) shows "Open sign-in page", a
  code box sealed to a public key made for this sign-in (`card_seal`), "Submit code" and "Cancel". The buttons of
  this box and of the API key boxes carry the command kind `account-input`, not `account`, so a client that runs
  account picks itself sends them to the core; a box posted earlier with `account` works until it expires. The client
  encrypts the pasted `code#state`; the gateway keeps only that ciphertext (`card_input`, `card_click.input_ref`);
  the card opens it once and writes it to the sign-in's stdin. A value that is missing or not sealed for this
  sign-in is dropped unread and ends it. On exit 0, `claude auth status --json` in that folder must say
  claude.ai; then `claude_signins.adopt` saves the folder's Keychain item as that account's saved sign-in
  (replacing a saved copy of the same account; the account the core is already on is not added again,
  since every card refreshes its saved copy from the core's folder), the folder's item is deleted and the folder removed. The
  code card becomes "Added <label>. It's saved and not in use yet." and a fresh account card follows; adding
  never switches. A refused code, Cancel, or the 600 s wait (told by a detached `add-watch`) ends the sign-in by
  its recorded pid and start time, deletes the key, the folder's item and the folder, and the card says nothing
  changed in the core; whatever a crash leaves is swept on the next card or tap. The card never shows what the CLI printed: a
  failure is one of a fixed set of reasons. Before the Keychain is written, an intent (the account's key, its
  non-secret identity and the new token's fingerprint) goes in `state/claude-signins.pending.json`, and is cleared
  once the item and the list agree. A failed write puts the item back as it was (removed, or the previous copy
  restored) and says whether the Keychain or the list failed (one that cannot be put back is told as saved
  only when a fresh read finds the new item with its fingerprint, else as unconfirmed); one that cannot be put back, or an add cut off by a
  crash, is finished by the next card or tap: the item is listed only when its fingerprint and account match the
  intent, and that card says so once. One add at a time; refused
  while a switch holds the saved sign-ins' lock. The core's folder, Keychain item, `.claude.json` and
  `.credentials.json` are never read or written by an add.
- **Sign in again on a self-run Claude core** (`claude_add.begin(renew=True)`). The signed-out card (`post
  --signed-out`) leads with a "Sign in again" button (`card:account:core:signin`) on a self-run Claude core whose
  folder keeps its sign-in in the Keychain. It is the Add account sign-in above, card titled "Sign in again",
  with two differences: the account the core is already on is signed in too (its saved copy is replaced by the
  new sign-in, never by the expired one), and on success `claude_signins.put_in_use` writes the new sign-in into
  the core's folder item in place of the one there (the rest of the item kept, read back), `.claude.json` takes
  its identity when it names another account, and the account left is saved as a switch saves it. Answer:
  "Signed in again as <label>. Sessions follow on their next request." Nothing restarts. The core folder's item is
  marked (a 16-hex hash, never the item) when the tap starts the sign-in; if the item differs from that mark at
  the end (a switch made while the sign-in page was open), or the saved copy changed meanwhile, the new sign-in
  is not put in use, and the card says it is saved. The mark is bound to the folder's item name, so the same
  item copied to another folder does not pass. No Sign in again while the core signs its requests with an API
  key (an `apiKeyHelper`, ours or another): the button is not offered, and a sign-in that finds one is saved,
  not put in use, and the card says so. While the core
  is signed out, the task watcher runs these taps itself (below).
- **Add API key… on a self-run Claude core** (`scripts/claude_api_keys.py`). A card ("Add API key", its own id)
  shows a box sealed to a key pair made for that one box (`card_seal`), "Save key" and "Cancel"; the owner pastes
  an Anthropic key (`sk-ant-…`), optionally followed by a space and a name. The gateway keeps only ciphertext
  (`card_input`); a value missing, unsealed or sealed for another box is dropped unread, and the answer says an
  unencrypted key may have travelled in the clear. The key becomes a generic-password item of service
  `Sutando saved Anthropic API key`, account its id (16 hex of a hash of the key), written with `security -i`;
  `<workspace>/state/claude-api-keys.json` (0600) keeps only its last four characters and the name. Its label is
  "API key · <last 4>" (then " · <name>"). Saving never switches. The box closes after 600 s.
- **Use on an API key.** Claude Code (checked on 2.1.333) signs requests with the key its `apiKeyHelper` setting
  prints whenever one is set, and leaves the folder's claude.ai sign-in unused meanwhile; it watches the folder's
  `settings.json` and clears its cached key on a change. So "Use" sets `<folder>/settings.json` `apiKeyHelper`
  to `/usr/bin/security find-generic-password -s 'Sutando saved Anthropic API key' -a <id> -w` (the rest of the
  file kept, read back). The core and every worker sharing the folder move on their next request; nothing
  restarts and the folder's Keychain item and `.claude.json` are untouched. "Use" on a subscription account takes
  the setting out again, after switching the folder's sign-in when it is another account (a failed switch leaves
  the key in use). An `apiKeyHelper` this card did not set is never changed: both kinds of "Use" are refused
  while it is there. "Forget" deletes a key not in use (it still works until revoked in the Console).
- **Add API key… on a Codex core** (`scripts/codex_api_keys.py`). The same sealed box, index and Keychain code
  (`claude_api_keys.Kind`), its own card id (`core-account-add-openai-key`): an OpenAI key (`sk-…`, never
  `sk-ant-…`), kept as service `Sutando saved OpenAI API key`, indexed in `state/codex-api-keys.json` (0600, last
  four and name only). "Use" on it is a Codex switch (below): the key is read from the Keychain and given to
  `codex login --with-api-key` on its stdin under the core's `CODEX_HOME`, so Codex's own `auth.json` is the only
  file that holds it; then the core restarts. After the restart the login is checked in place (that file holds
  the key's id), never through a Codex lookup, which would copy `auth.json` to a scratch home (`codex_account.snapshot`: the bytes checked are the bytes copied). A "Saved" row forgets a key the core's `auth.json` does not hold,
  and keeps it when that file can't be read. An API-key `auth.json` whose key is one of these counts as saved, so
  the core can switch from it to a ChatGPT account; any other API key is still never replaced.
- **Quota on an API key.** No 5-hour or 7-day window applies, so `quota_availability` treats the core as having
  no record while its folder names an `apiKeyHelper`: the sidebar block, the dashboard and `read-quota.py` show
  no numbers (not 0%), and no limit hold binds.
- **The choices are two rows** any client draws (the desktop, the web, a phone), each a `menu` row action
  of `reply` items (agent_panel v1; no client needs v2 for it). Saved accounts are not repeated as buttons; "Add another
  account" is also a button, for a client that draws no row menus. On the quota card (`--retry`) the
  "Account" row says "Not signed in" only for a refused login, never from the probe at the limit:
  - "Account" (its value the account in use): the account in use, marked " (current)" and disabled; each
    other saved account or API key (`card:account:core:<key>` / `card:account:core:apikey-<id>`, words
    "Use <account>"); "Add account…" (`card:account:core:add`); on a self-run Claude core or a Codex core "Add API key…"
    (`card:account:core:apikey-add`). At most 8 items: the others by label as many as fit, and the card's text
    says how many more are saved. A signed-out card lists no account in use.
  - "Runs on" (its value the runtime in use): Claude Code / Codex, the one in use marked and disabled,
    with the core runtime card's own words and commands (`card:runtime:core:<claude|codex>`).
  The card keeps `account_controls`, by which the desktop on the core's computer draws its own controls.

## The workers on the same sign-in

A pool worker asked for its account in the owner's DM with it (`/account`, "switch account") posts a card of
its own there, as itself (`worker-account-switch`). When it signs in from the core's folder, on a self-run
Claude core, the card says so and lists the core's saved sign-ins. A "Use" there (`switch-ask.<key>`, a verb no
client acts on itself, with no client-side question) never switches: the worker
posts a confirmation card (`worker-account-switch-confirm`) that says it switches the core and every worker
that shares its sign-in to that account, with "Switch the core and every worker" and "Keep the account in
use". The confirm button carries a nonce the engine keeps (`switch-confirm.<nonce>`, in
`state/account-card-keys.json`, one open confirmation per worker). Only the owner's tap on that button, in that
DM, on that card, within 5 minutes and once, runs the same switch as the core's card on that shared folder.
Cancel, a second tap, an older confirmation, a nonce issued in another DM, for another owner or for another
account, a newer account card or a newer confirmation: nothing changes and the answer says so. The
confirmation card is the one question the owner is asked.
A tap on a worker's card is answered only as that worker, on its own connection. When the worker cannot be
told (the lookup fails or finds none, two workers claim the DM, the worker has no connection of its own, the
card was posted on another connection) or the card's ledger cannot be read, the tap is refused in one line and
nothing changes: it is never handed to the core's handlers, and no card of the core's is posted.
Adding an account or an API key stays on the core's card. A worker on a folder of its own, or one whose folder
cannot be told, gets one line and no picks. Only the owner's click on that card, in that DM, acts; the
worker's watcher runs it only for a card posted on a worker's own connection.

Claude Code sessions that share one Claude folder pick up a sign-in made there by themselves, on
their next request, unless the folder holds a stored sign-in file (`.credentials.json`). When a
Claude core's switch is made, the card also starts the worker pool's pass
(`skills/worker-pool/scripts/pool_account_move.py follow`, detached; only when that skill is installed)
and its outcome adds one sentence saying so. The pool keeps one card, "Moving sessions to the new
account". With no stored sign-in file nothing restarts: each session "will use the new account from its
next request", and a worker stopped at its usage limit is sent "continue" once (once more if
nobody saw it taken and the worker still stands there); the card closes when each was seen going on,
or after a day, saying that it stopped tracking them. With one, the card says
why and the pool falls back to restarting each worker that shares the core's folder into its own
conversation once its turn and background work have ended ("Move now" for background work). Nothing
claims a session is on the new account before a launch record shows it. Codex workers and workers with
their own Claude folder are not part of it. No sign-in is copied or stored for this, and the stored
sign-in file is only checked for, never opened: a core moves its workers onto whatever account the
folder is signed in to.

## A usage limit switches by itself

On a self-run Claude core, a usage limit no longer waits for a tap. The monitor that sees the limit
(the core's, or a pool worker's whose session signs in from the core's folder) runs
`account_card.py auto-switch` before any card, and `scripts/limit_switch.py` decides:

- **What it does.** Switches the core's folder to the next saved account through the same switch a
  "Use" tap makes, starts the same worker move, and posts one line in the owner's DM, for example
  "A hit its usage limit (resets 5:50 PM), so I switched to B." No card and no question. The core is
  sent its one "continue" by the monitor, as after a tap.
- **Which account.** `ACCOUNT_SWITCH_AUTO_ORDER` (comma-separated starts of account labels) first,
  then the account whose usage window resets soonest, so quota about to expire is spent first: its
  weekly reset as the quota record last kept it for that login (the week of a fresh usage report when it was read after the stored figure), else its 5-hour one, and only a
  reset still ahead. An account with no known reset comes after those with one; ties go to the most
  recently used. After a limit that names no reset the account is not tried again before its 5-hour window's reset (or five hours from the limit), whatever a report says; a report can only end the week-long part of a hold (`quota_status.hold_end`). Never the account in use, one marked "(sign in again)", one whose own limit is
  remembered as still standing, or one the quota record shows refused or used up until a reset still
  ahead. Nothing is checked beforehand: a saved sign-in the token
  service refuses is found by the switch, skipped, and named in that one line.
  A switch that fails without confirming
  that nothing changed stops there: no other account is tried, and the account card follows.
- **When it does not.** No other usable account, every other one at its own limit (the card's words
  then name the earliest reset), a second limit within `ACCOUNT_SWITCH_AUTO_MIN_GAP_MIN` minutes
  (default 10) of the last automatic switch, a switch from the card under way, or the core's
  "continue" from an earlier switch still unconfirmed: the account card follows as before. It also
  stays out where a tap would not switch in place (an API key in use, a
  stored sign-in file, a worker on a folder of its own). Nor for one model's own limit (it, or the
  refusal just above a limit menu, names the model in use) while the runtime offers another model:
  that is the model switch's (`src/limit_auto_switch.py` `model_only`), and the card says only that
  model is at its limit. An account whose limit reset is never switched back to by itself.
- **Once.** Every monitor asks the one command, which holds one lock and keeps
  `<workspace>/state/account-limit-switch.json` (which accounts hit a limit and until when, and the
  last automatic switch). A limit shown by a session that is not yet on the folder's account is the
  account already left, so a second session reporting the same limit changes nothing. If the session
  still shows its limit three minutes after a switch, the account card follows after all.
- **The setting.** `ACCOUNT_SWITCH_AUTO_ON_LIMIT` in this skill's `manifest.json` `config`, on by
  default; it belongs to the core agent, and only the owner (the host's environment or `.env`)
  changes it. `off` is the behaviour before this: the card, and a wait for the tap.

## A tap

`src/agent_card.py click` routes a tap to `account_card.py reply` (the recorded handler). A "Runs on"
pick is handed as it is to `skills/runtime-switch/scripts/runtime_card.py`'s own `reply`. Only the
owner's tap, in the DM the card was posted in, on a card this agent posted, acts
(`agent_card.click_verdict`). A "Use" tap acts only for a key that card offered and the store still
holds; a tap on the account already in use changes nothing; a second switch while one is under way is
refused. A tap on a card a newer account card replaced (the card posted again, or the fresh card a switch
posts) acts when the newer card offers the same choice; otherwise nothing acts: a "Use" of the account
already in use answers "You're already on X.", anything else answers that the card was out of date, with
the current card. The tap is the same from any client the owner uses (the desktop app, the web, a phone): it
carries only the choice, and the saved sign-in never leaves this computer. A tap message acts once (a
resent one starts no second switch), and each tap's outcome is one line in the owner-action audit
(`state/recovery/audit.jsonl`), ids only. Adding an account needs the computer that runs the core, except
on a self-run Claude core (above). The task watcher acts on a tap itself, whatever the core is doing
(`src/switch_card_intercept.py`), the quota card's Retry goes to the limit hold, and a tap is never answered with a new card, which would replace the one tapped. The watcher
claims such a tap before it runs the handler (`src/card_tap_outcome.py`), and a core that reaches it first acts
under the same claim: whoever reaches the task later, the
watcher's retry or the core, answers from that record and never runs the tap again; an outcome that was never
read (a timeout, lost output) is told as unconfirmed. A claim whose run can still finish holds the task for
any other watcher, and the task's one result has one writer at a time (a publishing lease, reclaimed
once its holder died or ran out, with the same recorded answer).

A "Use" tap answers at once ("Switching the core to X. It restarts once this turn has finished…") and
starts `account_card.py switch` detached, in its own session, because the core restarts. `switch`:

1. refuses, changing nothing, when another Codex on this computer (a local Codex agent's `CODEX_HOME`,
   from each `~/.config/ag2-sparrow/**/codex-local.conf`) keeps a login of its own for that account: a
   ChatGPT login's refresh token is replaced on each refresh, so two copies of it end each other within
   minutes ("Codex isn't signed in anymore"). An agent whose `auth.json` links to the core's own file
   shares the core's login and is not another holder. The owner signs in to that account with "Add another
   account" instead, which gives the core a login of its own;
2. refuses, changing nothing, when the current `auth.json` exists but cannot be read or cannot be saved
   to switch back to (an API key not saved by "Add API key…", a broken file); otherwise keeps it in memory and
   saves it in the store;
3. writes the saved one as the core's `<CODEX_HOME>/auth.json` (0600), or, for a saved API key, runs
   `codex login --with-api-key` there with the key on stdin and reads the file back;
   if that write fails and the previous sign-in can't be put back, it says "I can't confirm your previous
   sign-in is back" (card "Not confirmed", audit `switch_account_outcome:<key>` `unknown`) and does not restart;
4. runs `src/agent/graceful-restart.sh` (it waits for the core's turn to end, then
   `start-cli.sh --restart`; a seat core is replaced as a seat);
5. waits for a fresh heartbeat from the core session (its session and tmux socket), asks Codex's own
   `account/read` which account the saved sign-in is, and posts the outcome in the same DM: **"I asked
   the core to restart with X's sign-in, and its heartbeat came back after the request (or: I haven't
   seen a heartbeat from the core session since). Saved sign-in verified: Codex confirms it is X. The
   running core's own account isn't confirmed."**, or why the saved sign-in is not X. It never says
   the core restarted: a heartbeat shows the session alive, not which process or account answers in it
   (a known limit).
   When the restart definitely did not happen (exit 3 not ready, 4 put off, 5 rehearsal), the previous
   state is put back, absence included; after any other failure the new sign-in stays and the reply
   says the outcome is unknown. One switch runs at a time.

A self-run Claude core's "Use" and "Forget" taps are audited the same way (outcomes `switched`, `forgot`, …).

Its log is `<workspace>/logs/account-card.log`; nothing in it, in the cards or in the JSON output is a
token or a code.
