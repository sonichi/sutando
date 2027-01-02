---
name: pending-questions
description: Ask the owner a decision you need, list what is waiting on him, close a question once he has answered, or run the reminder. Use when blocked on the owner's word, or asked "what are you waiting on me for?".
---

# pending-questions

One CLI over the owner's pending questions, and the one store behind them: the
"Pending questions" database in the owner's room. Each question is a row carrying its
Host; a host reads and writes only its own rows, and the owner sets a row's Status
himself (code never writes it — its own marks live in the Recovery and Closed cells).

The room is `PENDING_QUESTIONS_ROOM`: env, then this manifest's `config`, then the host's
`<workspace>/state/pending-questions-room`; unset, the owner's DM. Point every host of the
owner at one room shared by him and all his Sutandos. The collab service is the room
capability's own, unless `PENDING_QUESTIONS_COLLAB_URL` names one (env, then this manifest's
`config`, per `skills/MANIFEST.md`); the adapter's `room_store(..., collab_url=)` is the CLI
tier above both.

```bash
python3 skills/pending-questions/scripts/pq.py ask "<question>" [--context "<why / options>"] \
    [--task-file <workspace>/tasks/<task>.txt] [--urgency live|durable] \
    [--default-action "<what Approve does>" --reason "<why>"] [--option "Hold=wait"] \
    [--acts-on-answer self] [--priority High|Medium|Low]
python3 skills/pending-questions/scripts/pq.py list [--json]
python3 skills/pending-questions/scripts/pq.py reconcile
python3 skills/pending-questions/scripts/pq.py resolve <ask-id> [--answered] [--how chat|superseded|expired]
python3 skills/pending-questions/scripts/pq.py remind [--force]
python3 skills/pending-questions/scripts/pq.py clicks [--json]
python3 skills/pending-questions/scripts/pq.py ack <ask-id> --token <token>
```

**Trigger: any time you would write a question for the owner into terminal or summary text, file
it instead** with `ask` (or `scripts/ask-owner.py`; add `--unless-open` to file nothing when an
open row already has that question — it reports `already open: [<id>]`). The terminal and a compaction summary reach no one.
This skill's `hooks/compact-carry.py` keeps owner questions out of compaction summaries and, after
one, has the core file any never-asked question it carried; `session-state.md` shows only the
count (`python3 src/pending_questions_reader.py summary`).

- `ask` queues the question to the owner (the task's conversation only for an
  owner-tier task in his DM; otherwise his DM), saves it to the outbox, writes the row born
  with its `**Sent:**` record, and once that exact row is confirmed complete commits the
  store-history marker and THEN deletes the outbox file — a marker that cannot be written
  keeps the file (`history: FAILED` in the report) so the local evidence outlives the
  failure. Only after that confirmation does it reconcile the older backlog. Room subprocess
  calls share one operation budget (90 seconds by default), so failures cannot renew the
  timeout for each older question; the held entries remain for a later explicit reconcile.
  The shared reconcile pass applies that budget to every caller, including `pq reconcile`
  and reminders. Resolving an answer shares it across reconciliation and the row close.
  If the outbox cannot hold the question, NO row is written: the owner is still
  asked, and the report says nothing holds it. Read the output: a `FAILED` line is not an
  ask. Then continue; never block.
- From a pool worker that acts as its own agent, the text ask is queued under the name
  `result_publish.worker_published_path` gives it (`.by-<worker>`, unless it is bound for
  Discord, Slack or Telegram, which deliver it themselves), so that worker's own lane asks as its
  agent, the row's `Asked by` names that agent, and the text says it is from that worker
  ("<name> (a worker on <host>)", with its agent's display name, else its roster label; else just
  "a worker on <host>"). A decision card it asks is its own too: the card
  names the worker, only that worker's lane posts it (in its own DM, where the click comes back),
  the row's `Asked by` names its agent, and its fallback text and pointer go through that lane.
- `list` is READ-ONLY — it writes no file, not even the history marker — and lists each ask
  id in exactly one bucket, by precedence: a terminal or locally closed row is done; a
  complete open row waits; an open row whose body has not landed is stood in for by its held
  entry; a held entry with no row waits, marked `(not yet in the room)`, or is done when
  closed locally; a local close naming neither is `closed locally; its row is not in view
  yet` (neither open nor done, `pending_close` in `count`). When the room cannot be read it
  prints `pending questions: UNKNOWN — room unreachable (…)` and only what is held locally;
  it never prints a zero it did not measure. Once a row of this workspace was ever confirmed
  (written, replayed, ingested or observed by a reconcile), a room that cannot be reached is
  an outage, not an empty outbox — whatever became of the one-time introduction message.
- `reconcile` is the explicit pass: outbox replay, local close records, stale marks, the
  transitional legacy ingest, and the history backfill for rows that predate the marker.
  Legacy ingest refuses an archive boundary hidden by damaged Markdown before creating
  rows or marking source entries moved; it reports the affected line numbers.
  Every step commits the history marker before it releases local evidence (an outbox entry,
  a close record, a legacy file entry), and keeps that evidence when the commit fails. `ask`
  and `remind` run it; `list` does not.
- `resolve` closes a row as Resolved (or Answered with `--answered`). It never reopens a
  closed row. The id of the question's card (`hitl_…`) or row (`q-ask-…`) is turned into its ask id;
  one that names no question here is refused, and so is a cut-off id while the room cannot be read. When the room cannot be written, the closure is recorded locally
  (`<outbox>/closed/<ask_id>.json`) and applied by the next `reconcile` — but only for a
  question the outbox holds, or in outage mode (a row was confirmed here before); an unknown
  id with neither is refused and changes no count. The replay retires a local close only
  once its row is closed (or seen closed) AND complete — its body landed; a row the store
  view does not show is ambiguous and an incomplete one is still being filed, so in both
  cases the record stays and `reconcile` reports it.
- `remind` is the only way a reminder is sent (`src/check-pending-questions.py --notify`
  with this skill's adapter). Nothing is scheduled, and no pass surfaces questions: the
  owner is asked once, as questions come up, and reminded when he asks. The one exception
  completes that single ask: every pass, flagless included, sends the pointer for a decision
  card the gateway never posted (see The reminder, below).

## Room questions (the ask, on an owner DM task)

A question with `--default-action` and/or `--option` whose task is owner-tier, from the owner's own
s.space DM, and served with turn context (its file carries the relay's rule naming its `task_id`)
is a room question, for the core and every pool worker alike:

- **Order.** The question is held and its row written as for any ask, with the delivery record
  `**Sent:** room question requested (pq-<ask id>) for ag2space <room> at <time>`. The report
  prints the exact `room.action.execute` call (`room.question.ask` on that task and generation, in
  that DM, Approve first then the options, targeted at the owner, answerable by targets, placed on
  the asking message, `allow_free_text` false: the choices are the answer, so the card offers no
  field for another). The asking agent makes it through its own MCP tool, so its turn journal
  records the task waiting and the answer wakes that same task, whichever agent it is.
- **An answer in words.** The owner can always write instead of tapping. That arrives as an
  ordinary message in the same DM, a task of its own, and that task does the work. `pq.py list`
  prints the question id of each open one; when the words fit more than one, ask which was meant.
  A question a task asked by the rule in its own file has no row: its id is in that task's result
  note. Before acting, `src/pending_questions_reader.py words --question-id <id> --task-file <the
  message's task>` prints the next step, by the server's record. Words typed in a session have no
  task: leave `--task-file` out and the note names the session, which a resumed session shares.
  - open: close the card with the Action `room.question.close` (reason `answered_in_chat`), then
    run it again. The server lets the close or a tap win, never both. The task is noted on disk
    first (`room-closers/`), so the same task started again knows the close as its own; the server
    keeps no record that tells who closed it. If the close is refused or not available, the task does
    not act on the words and tells the owner to tap the card.
  - open, and another task is closing it: the words are an ordinary new message. Its note stands for
    180 seconds; a card still open after that is the next task's to close.
  - closed by this task: the words count; act, then `pq.py resolve <ask id> --answered --how chat`
    (refused while the card can still be tapped, or once a tap answered it). When the words pick one
    of the card's options, add `--chose <option id or exact label>`: the closed card and the row then
    say `Answered in chat: <label>`. It only records; an unknown option is refused, nothing changed.
  - closed for another task, or for another reason: the words are an ordinary new message ("yes",
    then "no, wait"), never dropped.
  - not to be seen from here (another agent's chat, another computer): the words are not acted on;
    the owner is asked to tap the card or to answer in that chat. The row stays open.
  - answered by a tap: the waiting task has it; words that ask for something else are a new message.
  - expired: the words count, after a look at what the waiting task did when it expired.
  The close wakes the waiting task, which is told that the owner answered in words and that it must
  not repeat the work.
- **Link.** `ask-owner.py --asked <ask id> --question-id <id>` links that id only once the
  platform shows that the ask's own operation posted that question, created by the agent the
  operation is bound to, with the ask's room, target, prompt and choices; then it re-holds the
  question naming the id (`**Sent:** room question <id> for …`) and reconciles, so the row carries
  it. The proof is the question's own record (`room.question.inspect`), because `operation.inspect`
  answers NOT_FOUND for a question card: all of its choices' ids and labels, its room, prompt, person
  asked and creator are the ask's. Each ask puts a mark of its own, 128 random bits, into the id of every
  choice but `approve` (`option-1.<mark>`; the owner sees only the label), and keeps it in its record
  before the call is printed. `approve` stays exactly that, because the phone app asks for a second tap
  only on that id; a question with no other choice is asked as a decision card. An ask without a mark, or
  whose asking agent cannot be told, is never linked this way: its words prove nothing, and it goes out as
  text, at once when the owner has answered its card. The answer is turned back into the asker's choice
  (`option-1`) by the ids the ask stored, never by cutting one. After an answer that is cut off or unclear, the
  asker repeats the same `room.question.ask` call with the same operation id: the server returns the
  question already there, and its id is the one to link (a repeat after the owner has answered still
  says `pending`; only `room.question.inspect` shows the answer). Any other id is refused and nothing changes. `--not-asked <ask id> --why <error>` runs the
  same look-up first: text goes out once in the same DM (`card_to_text`) when no such
  question is found; one that is found is linked instead; a record that leaves it open holds the ask
  and exits 1. A card may be on screen beside the text all the same (the server keeps no record of the
  card's operation): asked twice is better than never, and the first answer, by card or by text, closes
  the one row; the second changes nothing. That text's last line says so to the owner: "This may already
  be on screen as a card." Both commands and the
  reconcile pass share one check (`_posted_question`). An operation record is read in a fixed
  order, and its question id only after the rest: its own reference (operation id or client
  operation id) is the one asked for, its status is `succeeded`, and it names this action, room and
  bound agent. A pending, running or failed operation is held; only the server holding no such
  operation, or its record saying it was never dispatched, counts as not posted. A server record that lacks a field the
  check needs (the operation's action, room or bound actor; the question's room, prompt, choices,
  targets, status or creator) is an outcome that cannot be told: no link, no close, no text. The ask's own record (the room, the owner
  it was asked of, the task, the exact prompt and choices, the operation id, and once linked the
  question id, the operation that posted it and its creator) is kept under
  `state/pending-questions-outbox/room-asks/` until the ask is closed.
- **Answer.** On the woken task, `src/pending_questions_reader.py answered --task-file <task>` takes
  the task id, room and owner from the task's attested headers, finds the asks that task made, and
  reads each question with `room.question.inspect`. A row is closed Answered only when that record
  says the question is answered, by the owner it was asked of, who is its only target member, in
  the room and with the prompt and choices that were asked, created by the agent recorded at the
  link, and the link names the operation that posted it. The line the relay appends to the task is room
  text: it is printed, marked as such, and decides nothing. A pending, expired or cancelled
  question, or a record that cannot be read, leaves the row open.
- **Interrupted orderings.** An answer that arrives before `--asked` is linked first, from the
  stored operation id (`operation.inspect`, and each `room.question.ask` this host's Action journal
  ties to the task), then closed; the woken task's own pass turns an ask into text only when the owner answered a card that
  reads as this ask's and cannot be linked to it. A
  confirmed answer is written to
  `state/pending-questions-outbox/room-answers/` before the row is touched and removed only once the
  row is closed or a local close record stands in for it; every reconcile pass applies what is held.
- **Reminder and fallback.** A request never linked is looked up 30 minutes after it was recorded,
  then at most once every 30 minutes, on each reconcile pass: a posted question is linked; text is
  the fallback only when the platform holds no such operation and the journal shows no ask of that
  task that may have posted, with the same last line, and only while its row is open: one answered in chat
  meanwhile is not asked again. When that cannot be told, the request stays the ask with no text
  beside it for 24 hours (the platform's default expiry), then it is due again, never silent.
- **The owner stopped its task.** Every reconcile pass asks the server which of the tasks that asked were
  stopped by the owner (`room.task.list`, this agent's own tasks). An open question of such a task is closed
  with the reason `no_longer_needed`, and its row as Resolved; its decision card is cancelled. One asked after
  the stop stays, and so does one whose task is listed without the time of its last change. The exception: one
  asked after the stop but before the server confirmed it is closed too, as the list has no time for the stop
  itself. A task that ended in any other way keeps its question: you may ask, end the task with a reply and carry on when the
  answer comes. A close that fails is tried five times over about 14 hours; after that every pass reports it.
  Questions asked before this was recorded are left as they are, and so are those of another agent (a pool
  worker's), whose tasks this session cannot read.
- **A newer question names it, or its pull request is merged.** Ask with `--replaces <ask id>` when a question
  takes the place of one this session asked before: the older one is closed once the new one has been posted, also
  when that one is answered first and a first try to close the older one failed. The
  id of its card or row will do; one that isn't a waiting card or room question of this session is refused, and
  nothing is sent. One that isn't posted yet can still go out as text; then it stays open, and the command says so, as it
  does when the new one goes out as text. Nothing else makes a newer question replace an older one. Two that read the same, for the same
  task and about the same pull request, both stay open, since somebody may be waiting for each answer. So when you
  ask the same thing twice, name the first one. Name the pull request a question is about with `--pr`; none is ever
  read from its words or its links. One sent with `--kind merge` is closed too once
  GitHub (`gh`) says the pull request was merged after it was asked, or was closed then without a merge over an
  hour ago. That doesn't apply to a question sent with `--work-together`, which is about more than that one pull
  request.
- **A reason that was confirmed once stays.** It is written down with the question before the first close is tried, so a
  later pass carries on when the task is no longer listed, or when GitHub doesn't answer about a merge. The exception
  is a pull request that was closed without a merge: once it is open again, its question is needed again and stays
  open, unless the server had closed it already; then only its row is closed. While GitHub doesn't say which,
  nothing is sent.
- **What a withdrawn question shows.** The card's last line and the row's Answer say why ("No longer needed:
  #12 is merged."); the server words the last line of a room question itself. A press wins: the card is
  cancelled first, only while nobody has pressed it, and its row is closed after that, by a later pass if this
  one cannot. No answer is not a yes.
- **Verify (read-only).** `python3 src/pending_questions_reader.py verify --question-id <id>
  [--room <room>] [--expect-option <option id>] [--json]` prints the question's receipt from
  `room.question.inspect`: question id, room, status, who created it, when it expires, its target
  members, the respondent, the selected option id and label, and when it was accepted. It exits 0
  only when the question is answered, the respondent is one of its target members and, with
  `--expect-option` (the choice as asked, `approve` or `option-1`; also after the ask is closed, for 8 days, and
  by its full id always), that option was the one selected. It reads no table cell and changes nothing.
  The record does not carry an immutable subject (the action, repository, change, commit or acting
  agent the answer approves), a revoked or superseded state, or a receipt scoped to the owner and
  the acting agent: an agent that needs those must not infer them from a receipt.

Any other question with choices bound for s.space (no task, another conversation, no turn context,
more than ten choices) is a decision card, as below.

## Decision cards (the ask)

A question with `--default-action` and/or `--option` should carry `--acts-on-answer`: `self` when
the asking agent acts on the answer, else the id of the agent that does. Naming another agent is
refused (exit 5, nothing sent or recorded): that agent cannot verify an answer given in the
asker's conversation, so it sends the card itself, in its own conversation with the owner.
The flag is optional today, and is meant to become required once every recipe carries it: a card
without it is sent as before, with a one-line reminder on stderr for the asking agent.

A question asked with `--default-action` and/or `--option` whose destination is s.space (its
task's bridge, else the bridge the owner was last active on) is asked as a decision card, built by
`src/hitl/cards.py` (the one builder every card producer uses): one button per choice — with a
default, one per `ordered_options()` entry, Approve first and carrying it (an option named like
the default is that same choice: Approve takes its consequence and it is not shown twice); with options alone,
exactly the options as given, with no Approve — and `subject.choices` holding each consequence.

- **Order.** The card is built and its id allocated; the question is held in the outbox and its
  row is written, both naming that id (`**Sent:** card hitl_<id> for ag2space owner-dm (decision
  card) at <time>`); only then is the card stored, for the s.space gateway to post in the
  owner's DM: the asking task's own conversation when that is his s.space DM (`req.room`, so
  his click reaches the session bound to that room), else the gateway's default owner DM. No
  card exists without a durable question. The ask reports
  `stored, not yet shown: decision card hitl_<id>`: storing is not showing.
- **One surface.** Once a card exists, no text is sent for that question. `create_card` returns
  stored, not stored or unknown: a store that raised but whose card file is there, or one that
  cannot be checked, is kept as the card, and the report says no text was sent.
- **Text instead.** Only when the card cannot be built, the question cannot be held (then no card
  is stored), or the card is provably not stored; and for every other bridge. On a definite card
  failure the text goes to the question's own destination with the row's own link (the one the
  row write returned), and the question is held again, flagged `redeliver`, naming that file. For
  a landed row, in order: the store history is committed, the row is rewritten (one body write,
  `RoomDbStore.redeliver`), and only then does the held entry go — a history that cannot be
  written keeps the hold, so an outage never counts the question as zero;
  a row that could not be rewritten, or whose write was never confirmed, takes the record at the
  next reconcile, which replays the entry and rewrites the row before releasing it. A death
  before the hold leaves a record naming an absent card, which the next `--notify` reminder
  reads as due and texts.
- **The reminder.** It never sends text for a question whose card is live (pending or clicked) or
  whose store cannot say — `--force` included; such questions are left to the card. Once posted,
  the question's last-asked time is the gateway's `notified_at`. A live card with no post
  recorded 30 minutes (`CARD_POINTER_GRACE_SEC`) after it was stored gets a text pointer. Under the
  HITL store lock the card is re-checked (live, unposted, no pointer sent, no live claim) and a
  claim (a token with its own lease, `pointer_lease`) is stamped; only the claimant publishes,
  then marks it sent (`pointer_sent_at`). The claim's lease is the same elapsed-time lease as a
  click's (see Decision-card clicks): each reminder pass credits at most `POINTER_MAX_STEP_SEC`
  (150 s) and nothing for a backward step, and a claim whose lease has run 5 minutes
  (`POINTER_CLAIM_RETRY_SEC`) with no sent mark — its claimant died or failed to publish — is
  claimed again, with a new lease, and retried. So the pointer is at-least-once: overlapping
  reminders queue one per claim, a death before the publish is retried later, a death between
  the publish and the sent mark can deliver it twice, and no single clock step replaces a live
  claim (a rollback or a corrected spike moves its lease by at most one 150 s step).
  Just before the file is written the card is re-checked under the store lock
  (live, unposted, still this claim's), so a post recorded after the claim cancels the pointer;
  the gateway records a post only after its send returns, so the one window left is a send in
  flight — bounded by one projector send, and the pointer then only says the card may not have
  arrived. Marking a pointer sent never touches a settled or archived card. The pointer says the question waits as a card in
  his s.space DM and may not have arrived, and quotes its title, with no options, no approve
  wording, and a note that a reply does not answer it. Only a card that is gone leaves the
  question due for text. The pointer step runs on every pass of `src/check-pending-questions.py`,
  flagless included (the proactive loop's pass, or an old schedule), outside presenter mode, so an
  unposted card is pointed to without anyone asking; the text reminders still need `--notify`.

## Decision-card clicks

A question's decision card is a HITL `choice` requirement with runtime `pending-questions`, guard
and `subject.ask_id` set to the ask id and `subject.choices` mapping each action id to what it
does. The bridge owner-checks a click, records it (`chosen_action`) and, the card asking for a
turn, forwards it to the core as a task headed `hitl_click: true`. The core then runs
`python3 src/pending_questions_reader.py clicks` (`pq.py clicks` is the same), which reaches this
adapter's `clicks` (`scripts/pending_questions_clicks.py`):

- **Only the asker gets the answer.** A card records the session that sent it (`subject.asker`: a
  pool worker's id, else `core`), and a pass handles only its caller's own cards. Another
  session's click is not claimed, handed out or closed; the CLI names it as "waiting for …, not yours"
  (on stderr with `--json`). So that no answer is stranded, the core's pass also takes:
  a card with no recorded asker and no `by_worker` (sent before askers were recorded), and a card
  whose worker a valid roster shows as retired or no longer has. A worker that is only stopped
  keeps its answers, as it keeps its tasks. A missing or unreadable roster proves no worker gone.
  A click that has waited past the lease on another session is named, with that session, by the
  health check, with or without a roster; that alert never changes who may act on the click. The
  check's probe ages every session's lease so that session's next pass is re-offered at once.
  Retiring a worker withdraws its unanswered cards only.
- **The tap wakes the asker.** The gateway addresses the `hitl_click` task to the recorded asker
  (`requested_worker`), so the ordinary task router delivers it to that worker, or to the core when
  the worker is retired or unknown, or there is no pool. The task carries no click token.
  Words the owner typed with the tap follow the button's label in that task's text: read them with
  the choice. Typed on a card already answered or closed, they arrive as an ordinary message that
  says the tap did nothing more. `clicks` also ends the click's line with them, JSON-quoted and
  marked as the owner's words and as data; an object answer gives its `text` and `note`. Printed words go
  through the secret filter.
- **A pass is bounded, and holds nobody up.** One pass ends within 2 minutes
  (`PASS_DEADLINE_SEC`), a store call that never returns included, and closes at most 5 clicks
  (`MAX_CLOSES`), newest tap first; the CLI says how many it did not reach, and they are due for
  the next pass. A click whose close was deferred goes behind those tried less often, so one that
  always fails never holds up the rest. The second close of each pass goes to the click that has
  waited longest since its tap or its last try, so a steady flow of newer taps never starves an older
  one; a store that is down is asked once, and no click loses its place for it. Before closing anything the pass reads the rows once: the cards of questions closed
  already are retired from that read, all of them, outside the cap. The outbox is replayed only when
  a click's own row is missing, incomplete or carries a stale mark.
- **Two locks** beside the HITL store. `state/hitl/pending-questions-clicks.lock` covers one local
  state change at a time and is never held across a store call.
  `state/hitl/pending-questions-clicks-pass.<session>.lock` lets one pass at a time close that
  session's clicks. Each wait ends after 30 s with `busy, try again later`, naming the holder's pid;
  nothing was handed over, so run it again. The click path waits as long, and no longer, for the HITL
  store's own lock (`HitlStore.lock_timeout`; the store's other users still wait without a limit).
  Every claim save re-reads the card under the HITL store lock, so of two passes that closed one click
  only one hands it over; a stale verdict cancels a card only while its claim carries the token that
  verdict was judged by, since another pass may have claimed it and closed the row in between. A claim still marked
  `claiming` was left by a pass that died or ran out of time; it is retried with the same token.
- **An ack waits for no pass**: it is one write under the HITL store lock, so it lands inside the
  lease however long a pass runs, and an acked choice is never re-offered.
- **Acted on the tap as an ordinary message?** Then run `... ack <ask-id> --acted`, with no token:
  it settles the card and records the close here, with no store call and no wait for a pass, and the
  next reconcile writes it to the row. Only the session that sent the card can, and only before a
  pass handed the click out (then the token settles it). Without it the click stays owed and a later
  pass offers it as a new decision; a `chose` line says how old a tap is once it is a day old.
- The pass claims the click (a token, saved atomically on the card) and closes the row as
  Answered in one guarded write that requires the owner's Status to be open. The same write puts
  a plain `Answered@<host>` in Closed (what a reader that predates click tokens understands),
  the token in Recovery (`click:<token>@<host>`, which such a reader ignores) and what was pressed in
  Answer (see below). A refused close
  first checks the owner's Status: Answered or Resolved makes the click stale whatever any mark
  says. Otherwise a Recovery token equal to this claim's is the claim's own earlier close, and any
  other refusal (a close by code such as `resolve`) makes the click stale: "already answered — not
  a decision", and its card is cancelled.
- **Fail closed.** Only the room can say the owner's Status is open, so a click never closes
  through a local close record: when the room store is missing or unreachable, or the row is not
  in it yet, the click is deferred — nothing is handed over, the claim stays, and the next pass
  retries.
- On a close the claim is recorded `handed` (with `handed_at`) before it is returned. The choice
  prints once, as `[<ask-id>] chose <action-id> '<label>' -> <consequence> … ack with --token
  <token>`, to that caller alone. Later passes, by any consumer, print it as "handed out earlier,
  awaiting ack — not a new decision" for the lease (`HANDED_LEASE_SEC`, 10 minutes).
- The core acts, then runs `… ack <ask-id> --token <token>`, which settles the card. Publishing the press task's result settles it too, when the pass handed out this one choice alone. After a pass with several, `ack` each one you acted on. A handed claim
  whose lease has expired is re-offered as `chose` to the next pass, ONCE, with a fresh token and
  a new lease, so a consumer that died after the handoff does not strand the choice. After that
  single re-offer an unacked claim is listed as "NEEDS ATTENTION — handed out twice, never
  acknowledged" and never offered again; `clicks --due` (and so the health check) surfaces it.
- **What closed a row is in its Answer cell**, written by the same guarded write as the Closed mark (Closed keeps
  its `Answered@<host>` shape; the readers parse it). A card click or a room-question answer writes the pressed
  option's label and when (UTC): `Approve — answered 2026-12-23 14:51Z`. The owner's typed words follow it,
  quoted, only when the question's room is the room the rows live in; otherwise it says `with a note in the
  DM` and the words stay there. A close with no button says how: `resolve --how chat` (`answered in chat, no
  button pressed`), `--how superseded`, `--how expired`, and none: `closed by the asking agent, no button
  pressed`. An answer the owner gave by setting Status on the row himself has none. `status <ask-id>` prints it.
- To confirm an owner's tap on a card another agent filed: `python3 src/pending_questions_reader.py
  status <ask-id> [--json]` (also `q-<ask-id>` or `q-<ask-id>~<host hash>`, another host's row).
  Read-only: the row's owner Status, Closed mark and whether a click token is there (never the
  token), and the card from the shared HITL store, archive included: its status, chosen action and
  label, and when. It judges the tap as `clicks` does: exit 0 only once a `clicks` pass handed the
  choice over or the row carries that claim's close; 2 not verified (row unreadable, no `clicks`
  pass yet, or the row was closed for a tap whose card is on another computer); 4 refused (ruled stale, Status set by the owner first, or the row's ask id is another
  question's); 3 no tap; 1 nothing found; 64 a usage error, so a caller retrying on 2 never retries a
  malformed call. Whenever the row cannot be read and no card settles it, the exit is 2. A card record that will not load is skipped and named.
  `status` claims nothing: only the consumer holding the `clicks` token acts on the choice and
  `ack`s it within the lease; anyone else re-checks current state before acting.
  `verify` takes room question ids only and says so when given an ask or row id.
- **The lease** (`scripts/pending_questions_lease.py`) counts elapsed time, not wall-clock
  deadlines. Invariant: it expires exactly when the time credited to it reaches its window
  (`HANDED_LEASE_SEC`, 600 s); each pass credits `clamp(now - observed_at, 0, max_step)` and then
  sets `observed_at = now`. With `LEASE_MAX_STEP_SEC` (300 s, the health check's fallback cadence)
  below the window: a backward step credits nothing, so a rollback never expires a lease or raises
  NEEDS ATTENTION; a forward spike of any size credits at most one step, and once the clock is
  corrected normal time resumes, so a spike never freezes recovery; repeated passes at one time
  credit 0; no single pass expires a fresh lease; a handoff or re-offer starts a new lease. The
  trade-off, chosen on purpose: catching back up after a rollback is credited again, so a rollback
  can over-credit by at most one step — bounded, where refusing all double credit would freeze the
  lease for the whole span of a corrected forward spike. The passes are every `clicks` and every
  `clicks --due` (the health check), each crediting and saving the lease atomically under the
  clicks lock, so a restart resumes from the saved credit.
- **A retired card wins.** Each claim save re-checks the card under the HITL store lock and is
  refused for a card already settled (a concurrent `resolve` retiring it); the pass then hands
  nothing over and returns no token, printing "settled meanwhile — not a decision". An
  ack carrying a superseded token is refused as stale and changes nothing.
- **At-least-once, at most twice.** The core acts before it acks, so a consumer slower than the
  lease, or a clock jump, can let a second consumer receive the same `chose`. Rule: before acting
  on a `chose`, re-check the current state (the PR is not already merged, the question is not
  already resolved, the thing is not already done) and skip what is.
- `resolve` retires (cancels) the question's card whenever it closes the row or the room refuses
  the close.
- **Wakeup.** A deferred click, or a handoff whose lease ran out, owes a pass with no new task to
  trigger it. `src/health-check.py` (run every proactive-loop pass, and by the launchd fallback)
  reads that through the core reader (`clicks --due`, whose only write is crediting each handed
  lease with this pass) and warns
  `decision-card-clicks`, naming `… clicks` to run; the core handles that output as for a
  `hitl_click` task. While a pass runs within its time the check says nothing; a pass past its limit
  (5 minutes) is named with its pid and its session, the only one it holds up; a clicks lock or a
  store lock that is never released holds up every session, and is named too. A host that never runs the health check retries only on the next click task.

A pass that dies after recording `handed` and before its caller printed the choice leaves it
handed but unseen; it is shown as awaiting ack until the lease runs out, then re-offered.

## The outbox

`<workspace>/state/pending-questions-outbox/<ask_id>.json` holds a question while the room
is unreachable: one file per ask, written atomically before the room write, never edited,
deleted only when the complete row carrying that exact ask id is confirmed. Its record,
the ask-id grammar and the close record are this skill's (`scripts/pending_questions_outbox.py`
over core's generic record directory, `src/local_record.py`: an ask id outside
`[A-Za-z0-9][A-Za-z0-9._-]{0,119}` is refused before any path is built, a file whose stem
does not match its inner id is skipped, and deletion stays inside the directory). `reconcile`
replays each entry through the normal add_row path (which resumes a row left incomplete), so
a replay is idempotent by ask id. Without a room capability or an owner room, every ask stays
in the outbox and `list` says why. Two markers under `state/` are kept apart:
`pending-questions-store-history` (a row of this workspace was confirmed; from then on no
store is an outage) and `pending-questions-db-introduced` (the owner was told once where the
database lives).

## Who reads it

This skill's adapter, `scripts/pending_questions_room_db.py`, is the single reader and
writer (`room_store`, `gather`, `waiting`, `count`, `reconcile_pass`, `resolve`, `ask_owner`,
`remind`); the manifest's `pending_questions_store` field declares it (`skills/MANIFEST.md`),
and the store, the outbox and its replay, the queue/routing of the owner message, the legacy
ingest and the reminder are this skill's (`scripts/pending_questions_store.py`,
`scripts/pending_questions_outbox.py`, `scripts/pending_questions_ask.py`,
`scripts/pending_questions_compat.py`, `scripts/pending_questions_remind.py`,
`scripts/pending_questions_ledger.py`). Core — the dashboard, the morning briefing,
agent-api, friction-detector, session-handoff, obsidian-mirror, the reminder entry — reaches
it only through `src/pending_questions_reader.py`, injecting the adapter `src/skill_roots.py`
finds by that field across `<repo>/skills` and `<workspace>/skills`, and reads no file. Every
one of them shows "unknown" while the room cannot be read — and with no adapter installed,
since core has no store of its own; the briefing says only the count and where to open it.
Without this skill, `scripts/ask-owner.py` only queues the owner's DM and keeps one generic
record under `<workspace>/state/ask-owner/`, and says that nothing lists or closes it.

## The room capability

The adapter looks for the room capability's scripts (`room_collab_client.py`,
`room_collab.py`) in the `room-commons` skill first, then its `room-collab` alias, under
`<workspace>/skills/` then `<repo>/skills/`. Nothing else in the repo depends on either.

## Migration from the per-host file

- **Existing `<workspace>/hosts/<host>/pending-questions.md` files** are read-only history.
  The one transitional reader, `scripts/pending_questions_compat.ingest_legacy_file_entries`
  (called from `reconcile`), copies each open entry into this host's row once — an entry
  with an `**Ask id:**` line and a settled `**Sent:**` record (#5003 and this branch's
  earlier heads), a `## ` section without one (main's prose) keyed by a digest of its text,
  or main's `- **[label, ts]** …` bullet — and marks it `**Status:** moved — as row q-…` in
  place ONLY after the row is confirmed complete.
- **Rolling upgrade.** While an old head still writes the file, the new head's next
  `reconcile` ingests those entries; nothing is lost in the window. The ingest is removed
  under `docs/migration-transition-window.md`: ~30 days of zero source-side writes, checked
  with `python3 skills/pending-questions/scripts/pending_questions_compat.py report` (the
  last mutation of each host's legacy file; the clock starts at the newest).
- **Persisted schedules.** The `pending-questions` entry is gone from
  `skills/schedule-crons/crons.example.json`. An old `crons.json` entry that still runs
  `python3 src/check-pending-questions.py` (with no flag or the retired `--reconcile-only`)
  now reconciles and lists; it sends nothing but an owed decision-card pointer.

## Testing against an unreachable room

`PENDING_QUESTIONS_COLLAB_URL` (declared in this skill's `manifest.json` `config` block,
empty by default; the env override wins) points the adapter's collab service at that URL
for a run, so an outage can be rehearsed from the CLI:

```bash
PENDING_QUESTIONS_COLLAB_URL=https://unreachable.test.invalid \
    python3 skills/pending-questions/scripts/pq.py ask "outage rehearsal?" --urgency durable
PENDING_QUESTIONS_COLLAB_URL=https://unreachable.test.invalid \
    python3 skills/pending-questions/scripts/pq.py list
python3 skills/pending-questions/scripts/pq.py reconcile
```

`ask` leaves the question in the outbox (`recorded: OUTBOX …`), `list` says
`pending questions: UNKNOWN — room unreachable (…)` with the held question, and the
`reconcile` with the variable unset files it.
