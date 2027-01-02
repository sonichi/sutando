// The task-watch Mod: runs the session's task watcher, starts a turn with each task it announces, and names owner
// tasks that arrive mid-turn after the next tool result.

import type { EngineInterface, Register, ToolCallResult } from 'claude-code'
import { MIN_CLAUDE_VERSION, STOP_EVENT_VERSION } from './version'

const PLUGIN = 'task-watch'
const MOD_DIR = '/src/agent/claude/task-watch-mod'
const HELD_POLL_MS = 30_000
// The watcher prints QUEUE after a second process answers; a Monitor's 200 ms batch usually carries both.
const QUEUE_WAIT_MS = 1_500
const BACKOFF_BASE_MS = 5_000
const BACKOFF_MAX_MS = 300_000
const HEALTHY_RUN_MS = 600_000
const MAX_EARLY_EXITS = 8
const RETRY_SUBMIT_MS = 5_000
/** A message whose turn an error cut off in the middle of the work goes out again after these waits; then the owner is told. */
export const CUT_OFF_AGAIN_MS = [60_000, 480_000, 1_800_000, 3 * 3_600_000]
/** At a usage limit it waits for the end of that, looked at each minute; a limit's line can outlast the limit, so once in so long it goes out anyway. */
export const CUT_OFF_AT_LIMIT_MS = 3 * 3_600_000
/** How long one submit may stay unsettled before its announcement is taken back and sent again. */
export const SUBMIT_TIMEOUT_MS = 30_000
/** How long after a submit resolves a main turn may take to start before the submit counts as not delivered. */
export const TURN_START_WAIT_MS = 15_000
const RESEND_MAX_MS = 60_000
/** How long a submit may stay open before it is given up and what is pending is announced again. */
const OPEN_SUBMIT_MAX_MS = 600_000
// task_disposition.py is asked about each held task right before a submit: this long per answer, this many at once.
const DISPOSITION_TIMEOUT_MS = 10_000
const DISPOSITION_AT_ONCE = 4
const DISPOSITIONS = ['pending', 'held', 'claimed', 'answered', 'archived', 'missing']
/** A task that a background agent works on is looked at again so often, and one it can't be told of so many times at most. */
const HELD_LOOK_MS = 60_000
const UNSURE_LOOKS = 10
// The engine's own refusal after the person pressed Stop, as a `{ drop }` reason. Claude Code 2.1.322 words
// it "the session was stopped and nobody has sent input since"; its types say "a Stop stands".
const STOP_DROP_RE = /\bstop/i
// The prompt.submit origins that are a person's own input; only these are known to end a standing Stop.
const PERSON_ORIGINS = new Set(['composer', 'bridge', 'sdk'])
// Turns the engine injects itself (a session cron, a background task's notice, a plugin's submit): never the person.
const MACHINE_ORIGINS = new Set(['scheduled-trigger', 'task-notification', 'plugin'])
/** Failed starts that long, and the owner is told; once more after AGAIN_MS. Time the computer sleeps does not count. */
export const FAILED_STARTS_MS = 600_000
export const FAILED_STARTS_AGAIN_MS = 3 * 3_600_000
/**
 * So many refusals make a run; of submits that stay open or start no turn, and of turns that die, FAILED_STARTS_SURE
 * are enough: one can be a passing fault of the server.
 */
export const FAILED_STARTS = 5
const FAILED_STARTS_SURE = 2
/** A message whose turn died, or was answered in words only, goes out again after these waits, each message by its own count;
 *  the last one for good, a few times a day. The second try falls before the first notice. */
export const DEAD_TURN_AGAIN_MS = [60_000, 480_000, ...Array.from({ length: 6 }, () => 1_800_000), 3 * 3_600_000]
/** Other work in the session brings a message back at once, unless it died more often than this while that work went well:
 *  then the fault is the message's own. */
const DEATHS_PASSING = 2
/** So many turns that died on one message, in a session that works otherwise, and its owner hears of it. */
const DEATHS_TOLD = 5
const STUCK_TICK_MS = 60_000
// Every so many ticks it is asked whether anything of the run still waits.
const STUCK_CHECK_TICKS = 5
/** How long the next copy of a submit given up with no turn since may stay open: the engine still holds the first. */
const OPEN_SUBMIT_AGAIN_MS = 2 * 3_600_000
// A Stop (watchHold) and a usage limit have notices of their own: known by the engine's words, a limit also by the monitor's.
// Only a limit on use: a context or size limit has no other notice.
const TOLD_ELSEWHERE_RE = /\bsession was stopped\b|\ba stop stands\b|\b(?:usage|session|weekly|hourly|\d+-hour|rate|spend(?:ing)?)[ -]limit\b|\bhit your\b[^.]*\blimit\b/i
const LIMIT_KIND_RE = /limit/
const OTHER_ACCOUNT_RE = /\bbelongs to another (?:account|organization)\b/i
// session_account_gate.KIND, as the input monitor writes it when it sees the account question.
const ACCOUNT_KIND = 'session-account'
/** A task whose turns only ever answer in words is announced again so many times, then left where it is. */
const WORDS_ONLY_AGAIN = 3
/** A line the person typed during a turn starts a turn of its own this soon after it, or was taken into that turn. */
const QUEUED_LINE_MS = 2_000
/** How often our line for the person is tried again while something stands in the input box. */
const GO_ON_AGAIN_MS = 10_000
// Only into an empty box, and Enter only while it holds exactly this line and this very pane, with the same process, is the session's window in
// front, where the sender types. $1 the shared sender, $2 the tmux socket, $3 this pane, $4 the line. Prints `rc=<the sender's exit>`.
const GO_ON_SH = 's="$(tmux -S "$2" display-message -p -t "$3" "#{session_name}")" && i="$(tmux -S "$2" display-message -p -t "$3" "#{pane_id} #{pane_pid}")" && [ -n "$s" ] && [ -n "$i" ] || exit 1; w="$(printf \'[ "$(tmux -S %q display-message -p -t %q "#{pane_id} #{pane_pid}")" = %q ]\' "$2" "$s" "$i")"; bash "$1" "$s" "$4" --socket "$2" --runtime claude --refuse-if-pending --only-while "$w" >/dev/null 2>&1; echo "rc=$?"'
// The sender's exits after which the line may stand in the box or have been sent: never typed a second time. After 10 it
// was taken out again and no Enter went, so that is tried again like text in the box (5) or a question there (11).
const GO_ON_UNSURE = new Set(['9', '125'])
/** How near to the end of a stopped turn our own Escape must have gone out to be the one that stopped it. */
const OWN_STOP_MS = 10_000
/** How long a Stop may hold tasks before the owner is told, once per hold. */
export const HOLD_NOTICE_MS = 300_000
const HOLD_RECHECK_MS = 60_000
// $1 python, $2 result_publish.py, $3 the result file, $4 its body (read on stdin). Always exits 0 and prints
// `rc=<publisher's exit>`, so a missing line means the run itself failed and its outcome is unknown.
const PUBLISH_SH = 'printf \'%s\\n\' "$4" | "$1" "$2" "$3" --machine-notice; echo "rc=$?"'
// result_publish.py's exit when the file was renamed into place but its directory sync failed: it is visible.
const PUBLISHED_UNCONFIRMED = 3
// result_publish.py exits that wrote nothing: failed, refused, a result gate's refusal, a gate that cannot run.
const DEFINITE_NON_PUBLISH = new Set(['1', '2', '4', '5'])
// proactive_routing's grammar: argv 3 is the destination ("" lets owner routing pick), argv 4 the pool worker.
const NOTICE_NAME_PY = 'import sys; sys.path.insert(0, sys.argv[1]); from proactive_routing import proactive_filename; print(proactive_filename(sys.argv[2], sys.argv[3] or None, sys.argv[4] or None))'
// A pool worker's own lane delivers its notices (proactive_routing.WORKER_LANE_CHANNEL); a core leaves it to routing.
const WORKER_LANE_CHANNEL = 'ag2space'
// The delivery trail, under the workspace: what the watcher said, what was submitted, and how each submit ended.
const TRAIL_FILE = 'logs/task-watch-mod.log'
const TRAIL_LINE_MAX = 2_000
const APPEND_SH = 'f="$1"; shift; mkdir -p "$(dirname "$f")" && for l in "$@"; do printf \'%s %s\\n\' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$l"; done >> "$f"'
// watch-tasks-stream.sh exits 0 when it hands off (the inbox is held, or it was told to stop) and 64 on a usage refusal.
const EXIT_HANDOFF = 0
const EXIT_USAGE = 64

const TASK_RE = /^TASK_FILE: (.+)$/
const QUEUE_RE = /^QUEUE: [0-9]{1,6} pending after this$/
/** What the watcher prints below a task it announces again (`queue_line` in src/task-emit.sh), word for word. */
export const AGAIN_LINE = 'NOTE: you may already be working on this task. If you are, go on and do not start it a second time. If not, do it now.'
const NAME_RE = /^[A-Za-z0-9._~+@:-]{1,255}$/
const CONTROL_RE = /[\u0000-\u001f\u007f]/

/** Whether dotted release `have` is at least `min`; a `-dev` or other suffix is ignored. */
export function versionAtLeast(have: string, min: string): boolean {
  const parse = (v: string) => (v.match(/^\s*(\d+(?:\.\d+)*)/)?.[1] ?? '').split('.').filter(Boolean).map(Number)
  const a = parse(have)
  const b = parse(min)
  if (!a.length || !b.length) return false
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const x = a[i] ?? 0
    const y = b[i] ?? 0
    if (x !== y) return x > y
  }
  return true
}

/** The repo checkout this Mod ships in, from its plugin root; null when it is not where the repo puts it. */
export function repoFromPluginRoot(root: string): string | null {
  // Windows names it with backslashes; elsewhere one can belong to a folder's name.
  const r = (/^([A-Za-z]:|\\)\\/.test(root) ? root.replace(/\\/g, '/') : root).replace(/\/+$/, '')
  return r.endsWith(MOD_DIR) && r.length > MOD_DIR.length ? r.slice(0, -MOD_DIR.length) : null
}

/** True for a watcher announcement whose name is a plain file name, or an absolute path ending in one. */
export function isTaskLine(line: string): boolean {
  const m = TASK_RE.exec(line)
  if (!m || line.length > 4096 || CONTROL_RE.test(line)) return false
  const name = m[1]
  const slash = name.lastIndexOf('/')
  if (slash >= 0 && !name.startsWith('/')) return false
  return NAME_RE.test(name.slice(slash + 1))
}

/** The complete lines in `buffer`, and the unfinished tail. */
export function takeLines(buffer: string): { lines: string[]; rest: string } {
  const parts = buffer.split('\n')
  const rest = parts.pop() ?? ''
  return { lines: parts.map((l) => l.replace(/\r$/, '')), rest }
}

/** The wait before restart number `failures` (1-based): doubling from 5 s, capped at 5 min. */
export function backoffMs(failures: number): number {
  return Math.min(BACKOFF_BASE_MS * 2 ** Math.max(0, failures - 1), BACKOFF_MAX_MS)
}

/** The names of the tasks a message announces, in order, each once. */
export function taskNames(text: string): string[] {
  const names = text.split('\n').map((l) => TASK_RE.exec(l)?.[1]).filter((n): n is string => n !== undefined)
  return [...new Set(names)]
}

/**
 * `text` without the tasks in `handled`: unchanged when it names none of them, null when nothing is left.
 * Otherwise its QUEUE lines are written again, because the watcher counted tasks that are now done: each
 * task left gets the number of other tasks left in this message, and no line at 0, as the watcher prints it.
 * A task's AGAIN_LINE stays with it.
 */
export function withoutHandled(text: string, handled: ReadonlySet<string>): string | null {
  const lines = text.split('\n')
  const tasks = lines.flatMap((l, i) => (TASK_RE.test(l) ? [{ line: l, again: lines[i + 1] === AGAIN_LINE }] : []))
  const kept = tasks.filter((t) => !handled.has(TASK_RE.exec(t.line)?.[1] ?? ''))
    .map((t) => (t.again ? `${t.line}\n${AGAIN_LINE}` : t.line))
  if (kept.length === tasks.length) return text
  if (!kept.length) return null
  const others = kept.length - 1
  return kept.map((l) => (others ? `${l}\nQUEUE: ${others} pending after this` : l)).join('\n')
}

/**
 * Which of `names` are owner tasks, from the tier helper's output (one tier per name, in order). Only an exact
 * `owner` counts: a missing line, any other word, or a helper that failed (null) leaves the task for the idle path.
 */
export function ownerTasks(names: readonly string[], tiers: string | null): string[] {
  if (tiers === null) return []
  const lines = tiers.split('\n')
  return names.filter((_, i) => lines[i]?.trim() === 'owner')
}

/** The names of the tasks in `text` that are announced again. */
export function announcedAgain(text: string): Set<string> {
  const lines = text.split('\n')
  return new Set(lines.flatMap((l, i) => (lines[i + 1] === AGAIN_LINE ? taskNames(l) : [])))
}

/** The line the model reads after a tool result when owner tasks arrived during its turn. */
export function midTurnNotice(names: readonly string[], again: ReadonlySet<string> = new Set()): string {
  return [
    'New task(s) arrived while you were working (task-watch):',
    ...names.map((n) => (again.has(n) ? `TASK_FILE: ${n}\n${AGAIN_LINE}` : `TASK_FILE: ${n}`)),
    'Read each one. If it is quick, handle it fully now; otherwise say what you will do and when, then resume your current work.',
  ].join('\n')
}

/** What goes with a message that a turn was cut off on: part of its work may be done, and must not be done twice. */
export function cutOffLine(names: readonly string[]): string {
  return `A turn on ${names.join(', ')} was cut off in the middle: look at what is already done, and whether it is still running, before you go on, and send or post nothing a second time. If all of it is done, only write its result.`
}

/** The owner's one message about a message whose turns are always cut off. */
export function cutOffNotice(times: number, since: number, worker: string, which: string): string {
  return `I couldn't finish ${which || 'a message'}, which I was working on at ${clockTime(since)}: ${sessionName(worker)} was cut off by an error in the middle of it ${times} times. `
    + 'Part of it may be done. It stays open, and I take it up again when I next finish something else, so there is no need to ask again.'
}

/** The tasks that a tool call names by their file, by their ids. */
export function tasksNamed(call: unknown): string[] {
  return [...new Set([...JSON.stringify(call ?? '').matchAll(/(task-[A-Za-z0-9._~+@:-]{1,250}?)\.txt/g)].map((m) => m[1]))]
}

/** The tasks whose file a tool's result shows, by the header it begins with. */
export function tasksShown(text: unknown): string[] {
  return typeof text === 'string' ? [...new Set([...text.matchAll(/(?:^|\s)id: (task-[A-Za-z0-9._~+@:-]{1,250})(?=\s|$)/g)].map((m) => m[1]))] : []
}

/** One owner notice: its result name, fixed at the first try. */
interface Notice {
  name: string | null
}

/** The owner's one message about tasks held behind a Stop: what is wrong and the one step that fixes it. */
export function holdNotice(n: number): string {
  return [
    `${n} new message${n === 1 ? ' is' : 's are'} waiting for me: my core session was stopped at its terminal (Esc or Stop),`,
    'and it takes no new work until someone types there.',
    'To fix it, type anything (for example "go on") into my core terminal; the waiting messages then go out in order.',
  ].join(' ')
}

/** The same after an Escape of our own, for a cancelled task, whose next line could not be typed: nobody pressed Stop. */
export function ownStopNotice(n: number, worker: string): string {
  const terminal = worker ? "that worker's terminal" : 'my core terminal'
  return [
    `${n} new message${n === 1 ? ' is' : 's are'} waiting for me: I stopped a cancelled task myself, and ${sessionName(worker)} takes nothing new until`,
    'something is typed there. I could not do that, because text, a question or somebody typing is in the way.',
    `Please look at ${terminal}, send or clear what stands there, and type "go on"; the waiting messages then go out in order.`,
  ].join(' ')
}

/** The same after a turn that was cut off with no Stop heard: Claude Code takes nothing new, and nobody is said to have pressed anything. */
export function cutOffHoldNotice(n: number, worker: string): string {
  const terminal = worker ? "that worker's terminal" : 'my core terminal'
  return [
    `${n} new message${n === 1 ? ' is' : 's are'} waiting for me: the last turn of ${sessionName(worker)} was cut off and Claude Code takes nothing new since.`,
    'I saw nobody press Esc or Stop; a full context can be the cause.',
    `To fix it, type "go on" into ${terminal}; the waiting messages then go out in order.`,
  ].join(' ')
}

/** "1:08 AM", on this computer's clock. */
function clockTime(ms: number): string {
  const d = new Date(ms)
  return `${d.getHours() % 12 || 12}:${String(d.getMinutes()).padStart(2, '0')} ${d.getHours() < 12 ? 'AM' : 'PM'}`
}

/** What the owner's messages call the session: the core, or a worker by its short id. */
const sessionName = (worker: string) => (worker ? `my session (worker ${worker.slice(0, 8)})` : 'my core session')

/** The owner's message about a session in which no message starts a turn. The engine's own text is never quoted. */
export function stuckNotice(n: number, since: number, worker: string, account: boolean, again: boolean): string {
  const terminal = worker ? "that worker's terminal" : 'my core terminal'
  const [reason, fix] = account
    ? ['it belongs to another account than the one signed in now, and has to be told once which account to use',
      `type anything (for example "go on") into ${terminal} and choose the account there`]
    : ['no new message starts anything there, and I can\'t see why', `have a look at ${terminal}, answer what it asks, or type anything there (for example "go on")`]
  return [
    `${again ? 'Still stuck: ' : ''}${n} new message${n === 1 ? ' has' : 's have'} been waiting for me since ${clockTime(since)}: ${sessionName(worker)} doesn't take them.`,
    `The reason: ${reason}.`,
    `To fix it, ${fix}; the waiting messages then go out in order.`,
    ...(again ? ['Messages that wait for many hours can be closed without an answer.'] : []),
  ].join(' ')
}

/** The owner's message about one message that turn after turn ended without an answer for; it is not announced again.
 *  `which` is task_watch_owner.py's: "your message from 9:05 AM in ..." for one the owner sent, else "a message ...". */
export function unansweredNotice(times: number, worker: string, which: string, goesOn = false): string {
  return `I gave no answer to ${which || 'a message'}: ${sessionName(worker)} took it up ${times} times and wrote none. `
    + (goesOn ? 'I go on trying a few times a day.' : 'It stays open, and I take it up again when I next finish something else, so there is no need to ask again.')
}

/** The one line after a stuckNotice, once the session works again. */
export function runningAgainNotice(worker: string): string {
  const name = sessionName(worker)
  return `${name[0].toUpperCase()}${name.slice(1)} is running again and takes messages.`
}

/** How a start failed: refused by the engine (with its words), or taken, open or begun without anything coming of it. */
type Failure = 'refused' | 'no turn' | 'still open' | 'a turn without a tool call'

/** A message that a turn of ours took and left open: since when, how many turns died on it before a tool call, how many of
 *  them with other work going well since the one before (`own`, by `worked`), how many cut it off in the middle of its work,
 *  how many had only words, whether the last one was a cut, and the turn whose wait counts (0: none waits). */
interface Again {
  since: number
  deaths: number
  own: number
  cuts: number
  worked: number
  words: number
  cut: boolean
  turn: number
}

/** One run of failed starts: since when, how long the computer was awake in it, its tasks, and the owner's notices. */
interface Stuck {
  since: number
  waited: number
  refusals: number
  sure: number
  why: string
  names: Set<string>
  told: number
  nextTell: number
  notice: Notice
}

/**
 * A tool result with `ask`'s line added to its context. A denied call, no line, or anything thrown on the way
 * returns `result` untouched: the Mod never fails or alters a tool call.
 */
export async function withTaskContext<R extends ToolCallResult>(result: R, ask: () => string | null | Promise<string | null>): Promise<R> {
  try {
    if (result.deny !== undefined) return result
    const line = await ask()
    if (!line) return result
    return { ...result, context: [...(result.context ?? []), line] }
  } catch {
    return result
  }
}

/**
 * The watcher's stdout turned into the text a Monitor notification carries: each TASK_FILE line, with the
 * AGAIN_LINE and the QUEUE line that follow it. Every other line is returned to the caller to log and is never submitted.
 */
export class Announcements {
  private open: string | null = null
  private ready: string[] = []
  feed(line: string): 'task' | 'again' | 'queue' | 'other' {
    if (isTaskLine(line)) {
      this.close()
      this.open = line
      return 'task'
    }
    if (line === AGAIN_LINE && this.open !== null && isTaskLine(this.open)) {
      this.open = `${this.open}\n${line}`
      return 'again'
    }
    if (this.open !== null && QUEUE_RE.test(line)) {
      this.ready.push(`${this.open}\n${line}`)
      this.open = null
      return 'queue'
    }
    this.close()
    return 'other'
  }
  hasOpen(): boolean {
    return this.open !== null
  }
  close(): void {
    if (this.open !== null) this.ready.push(this.open)
    this.open = null
  }
  /** Everything ready, as one message, or null; the caller puts it back with `unshift` if it could not send it. */
  take(): string | null {
    if (!this.ready.length) return null
    const text = this.ready.join('\n')
    this.ready = []
    return text
  }
  unshift(text: string): void {
    this.ready.unshift(text)
  }
  /** The names of every task held, ready or open. */
  names(): string[] {
    return taskNames([...this.ready, this.open ?? ''].join('\n'))
  }
  /** Takes back the text `unshift` put at the front, if it is still there. */
  shift(text: string): void {
    if (this.ready[0] === text) this.ready.shift()
  }
  /** How many tasks are held: every TASK_FILE line not yet taken. */
  count(): number {
    const held = this.ready.reduce((n, text) => n + text.split('\n').filter((l) => TASK_RE.test(l)).length, 0)
    return held + (this.open !== null ? 1 : 0)
  }
}

type Plan = { argv: string[]; inbox: string; py: string }
export type End = { code: number | null; signal: string | null }
export type Piece = { stream: string; text: string }
export type Child = { next: () => Promise<IteratorResult<Piece, End>>; return: (v?: unknown) => Promise<unknown> }

/** What the watch needs from the engine; register() builds it from `$`, the tests from fakes. */
export type Host = {
  /** A command's stdout when it exits 0, else null; `timeoutMs` shortens the 20 s it is given. */
  run: (argv: string[], timeoutMs?: number) => Promise<string | null>
  spawn: (argv: string[], cwd: string) => Child
  sleep: (ms: number) => Promise<void>
  now: () => Promise<number>
  /** Resolves once the engine answered: with the engine's reason when the prompt did not enter, else nothing. */
  submit: (text: string) => Promise<string | null | void>
  /** Appends the lines, each with the time, to a file; best-effort, never rejects. */
  record: (file: string, lines: string[]) => Promise<void>
  log: (text: string, debug?: boolean) => Promise<void>
  /** The Mod's one status line under the prompt; undefined removes it. Never throws. */
  status: (text: string | undefined) => void
  /** A toast under the Mod's name. Never throws. */
  toast: (text: string) => void
}

// A promise left running rejects when the module unloads under it; that is the expected end, not an error.
function detach(p: Promise<unknown>): void {
  p.catch(() => undefined)
}

/** One session's watcher: spawned, read, restarted, and stopped with the session. */
export class TaskWatch {
  stopped = false
  private turnRunning = false
  private child: Child | null = null
  private openToken = 0
  private ann = new Announcements()
  private sending = false
  private sent: Promise<void> = Promise.resolve()
  private submits = 0
  private mainTurns = 0
  private idleWaiters: (() => void)[] = []
  private starts: string[] = []
  private startWaiters: (() => void)[] = []
  private doubted: string | null = null
  private paused = false
  private toasted = false
  private shown = 0
  private unstarted = 0
  private trail: string | null = null
  private py: string | null = null
  private ws: string | null = null
  private inbox: string | null = null
  private checkBroken = false
  // Per held task, decided while a turn runs and before any tool call needs it: may it be named mid-turn?
  private verdicts = new Map<string, boolean>()
  private classifying = false
  private lastMidNote = ''
  // Tasks named to a running turn: checked again when it ends, and announced then if still pending.
  private noticed: string[] = []
  private turnText = ''
  private resendWait = false
  private notes: string[] = []
  private noteWake: (() => void) | null = null
  // One hold spans every Stop refusal until the person's input or a submit that enters ends it (endHold).
  private holdId = 0
  private holdOn = false
  private origin: string | undefined
  private personSpoke = false
  // A turn was stopped, and no turn of the person's own has started since: the engine takes no plugin input.
  private stopSeen = false
  // The person typed during a turn after that Stop. The engine counts only input that starts a turn (goOnForPerson).
  private askedMidTurn = false
  // A line of theirs already waited when that turn was stopped: its own turn does not end the engine's Stop.
  private queuedAtStop = false
  private probing = false
  private bounced = false
  private stillNoted = false
  // The turn that ended last was stopped by our own Escape (noteOwnStop), not by the person.
  private ownStop = false
  // Whether this engine tells of a person's Stop (session.stop), and whether one stands.
  // `undefined`: not known, one from before this module loaded may still stand.
  hearsStops = false
  private stopHeard: boolean | undefined = undefined
  // That Stop came after the person's last prompt: the turn this prompt starts does not clear it.
  private stopAfterPrompt = false
  // How the last main turn ended, in the engine's word.
  private lastEnd: unknown = undefined
  // Typed after a turn that ended by itself: each task once, and nothing more until a turn has answered again.
  private typedAlone = new Set<string>()
  private aloneSpent = false
  private stuck: Stuck | null = null
  // The owner was told that the session is stuck, and has not heard since that it works again.
  private toldStuck = false
  // What a turn the person stopped had taken: looked at again after a later turn.
  private takenInVain = new Set<string>()
  private again = new Map<string, Again>()
  // Counts the turns that worked, by their tool calls.
  private worked = 0
  private toolsRunning = 0
  private turnTools = 0
  private turnBy: string | undefined
  private givenUp = false
  private worker: string | null = null
  // Messages with work that may be half done, until their tasks are closed: every copy of one says so (warned).
  private half = new Set<string>()
  // Writes of the same knowledge to disk (src/half_done.py), one after the other: it outlives this process.
  private kept: Promise<unknown> = Promise.resolve()
  // What the process before this one had under way is on record as cut off (markStarted).
  private marked = false
  // Messages the owner was told of, until their tasks are closed: not told again.
  private toldOf = new Set<string>()
  // Open tasks not sent now, each looked at again by itself (lookAgain); and those it never got an answer for.
  private looking = new Set<string>()
  private asked = new Set<string>()
  // The tasks this turn has begun with, not only been told of (begun).
  private touched = new Set<string>()
  // What midTurn named in the running turn.
  private named: string[] = []
  private warnedTurn = 0
  constructor(private host: Host, private repo: string, private submitTimeoutMs = SUBMIT_TIMEOUT_MS, private turnStartWaitMs = TURN_START_WAIT_MS, private holdNoticeMs = HOLD_NOTICE_MS) {}

  /** A main-loop prompt.submit: where it came from (`origin.kind`), for the turn it starts or joins. */
  promptSubmitted(origin: string | undefined): void {
    this.origin = origin
    if (!this.turnRunning) this.queuedAtStop = false
    if (origin === undefined || !PERSON_ORIGINS.has(origin)) return
    this.stopAfterPrompt = false
    if (this.turnRunning) this.askedMidTurn ||= this.paused || this.stopSeen
    else if (this.paused) this.personSpoke = true
  }

  /** The engine's `session.stop`: somebody, or an app, pressed Stop. */
  stopPressed(from = ''): void {
    this.stopHeard = this.stopAfterPrompt = true
    this.note(`a Stop was pressed${from && ` (${from})`}`)
  }

  /** The last turn died of an error and no Stop was heard. False where the engine can't tell: then the hold stays a person's. */
  private endedByItself(): boolean {
    return this.hearsStops && this.stopHeard === false && this.lastEnd === 'error'
  }

  // turn.start and turn.complete also fire for each subagent's loop, with its `agentId`; only the main
  // loop's (no `agentId`) say whether the session is idle, so a subagent's are ignored in all three calls.
  turnStart(agentId?: string, text = ''): void {
    if (agentId !== undefined) return
    if (this.paused) this.lift(this.origin)
    this.turnBy = this.origin
    if (this.origin !== undefined && PERSON_ORIGINS.has(this.origin)) {
      this.askedMidTurn = this.queuedAtStop
      this.stopSeen = this.queuedAtStop
      if (!this.queuedAtStop && !this.stopAfterPrompt) this.stopHeard = false
    }
    this.queuedAtStop = false
    this.ownStop = false
    this.origin = undefined
    this.turnRunning = true
    this.turnTools = 0
    this.named = []
    this.touched.clear()
    this.turnText = text
    this.mainTurns++
    this.starts.push(text)
    for (const wake of this.startWaiters.splice(0)) wake()
  }

  /** `how`: the end of the turn as the engine tells it, its reason and its final answer. */
  turnIdle(agentId?: string, how: { reason?: unknown; answer?: unknown } = {}): void {
    if (agentId !== undefined) return
    this.turnRunning = false
    this.toolsRunning = 0       // a call that was interrupted may never come back to its hook
    // Claude Code 2.1.353 ends a turn as 'completed' with the answer, as 'error' with an empty one (sign-in, credit, rate
    // limit, a server's fault) and as 'aborted' when the person stops it. The words of the account refusal are no answer.
    const answered = how.reason !== 'error' && typeof how.answer === 'string' && how.answer.trim() !== '' && !OTHER_ACCOUNT_RE.test(how.answer)
    const ours = taskNames(this.turnText)
    const took = [...new Set([...ours, ...this.named])]
    // All it had under way, on disk; before any wait below begins (comeBack).
    this.keep((how.reason === 'error' || how.reason === 'aborted') && this.turnTools ? 'cut' : 'end')
    // Not after a turn of ours: two tasks answered in words only would bring each other back for ever.
    if (!ours.length && (answered || this.turnBy !== undefined && PERSON_ORIGINS.has(this.turnBy))) this.takeUpAgain()
    const died = how.reason === 'error' || !this.turnTools && !answered && how.reason !== 'aborted'
    for (const n of took) {
      const broken = how.reason === 'error' && (this.turnTools > 0 || this.again.get(n)?.cut === true)
      if ((broken || how.reason === 'aborted' && this.turnTools) && this.touched.has(n)) this.half.add(n)
      else if (this.half.has(n)) detach(this.stillPending(`TASK_FILE: ${n}`, true))     // forgets it once closed
      if (broken) this.noticed = this.noticed.filter((m) => m !== n)
      if (!broken && !ours.includes(n)) continue       // only named in it: checked again below, as ever
      // Cut off in the middle only where something was begun; of the others the turn just died.
      if (died) detach(this.comeBack(n, broken && this.half.has(n) ? 'cut' : 'dead'))
      else if (answered && !this.turnTools) detach(this.comeBack(n, 'words'))
      else {
        this.again.delete(n)
        if (!this.turnTools) this.takenInVain.add(n)
      }
    }
    if (ours.length && died && !this.turnTools) this.failedStart('a turn without a tool call', ours)
    this.turnBy = undefined
    this.lastEnd = how.reason
    if (answered) this.aloneSpent = false
    if (how.reason === 'aborted') {
      this.stopSeen = true
      this.askedMidTurn = false         // stopped again, after what they typed
      this.queuedAtStop = this.origin !== undefined && PERSON_ORIGINS.has(this.origin)
      detach(this.noteOwnStop())
    }
    if (this.paused && this.askedMidTurn) detach(this.goOnForPerson())
    this.turnText = ''
    this.requeueNoticed()
    for (const wake of this.idleWaiters.splice(0)) wake()
  }

  /**
   * A turn of ours ended and left `n` open: it died without a tool call, or an error (a usage limit most of all) cut it off
   * in the middle of its work, or it had only words. The engine runs no Stop hook after an error, and an idle session has no
   * later turn, so each such message has a clock of its own. Whether its task is still open is asked right before the
   * submit, as for any other (drain). At a usage limit it waits for the end of that, and no death is counted.
   */
  private async comeBack(n: string, how: 'cut' | 'dead' | 'words'): Promise<void> {
    const c = this.again.get(n) ?? { since: 0, deaths: 0, own: 0, cuts: 0, worked: -1, words: 0, cut: false, turn: 0 }
    const turn = c.turn = this.mainTurns
    this.again.set(n, c)
    c.cut = how === 'cut'
    if (how === 'cut') c.cuts++
    else if (how === 'dead') {
      c.deaths++
      if (c.worked !== this.worked) c.own++
      c.worked = this.worked
    } else if (++c.words > WORDS_ONLY_AGAIN) {
      c.turn = 0
      this.note(`${n} was answered in words only ${c.words} times and still waits; not announced again`)
      return this.tellUnanswered(n, c.words)
    }
    const waits = c.cut ? CUT_OFF_AGAIN_MS : DEAD_TURN_AGAIN_MS
    const over = () => this.stopped || this.again.get(n) !== c || c.turn !== turn
    const atLimit = async () => LIMIT_KIND_RE.test((await this.screen())?.kind ?? '')
    c.since ||= await this.host.now()
    await this.kept
    await this.host.sleep(waits[0])
    if (over()) return
    if (await atLimit()) {
      if (how === 'cut') c.cuts--
      else if (how === 'dead') c.deaths--
      for (let waited = 0; !over() && waited < CUT_OFF_AT_LIMIT_MS && await atLimit(); waited += STUCK_TICK_MS) await this.host.sleep(STUCK_TICK_MS)
    } else if (c.cut && c.cuts > waits.length) {
      return over() ? undefined : this.tellCutOff(n, c)
    } else {
      if (how === 'dead' && c.deaths >= DEATHS_TOLD && !this.toldStuck) detach(this.tellUnanswered(n, c.deaths, true))
      await this.host.sleep(waits[Math.min(how === 'words' ? c.words : c.cut ? c.cuts : c.deaths, waits.length) - 1] - waits[0])
    }
    if (over() || this.turnRunning && this.turnText.includes(`TASK_FILE: ${n}`)) return
    c.turn = 0
    this.note(`sending again what a turn left open (${c.deaths} died on it, ${c.cuts} were cut off, ${c.words} had only words): ${n}`)
    this.noticed.push(n)
    if (this.turnRunning) return        // checked and sent when that turn ends
    this.requeueNoticed()
    await this.deliver()
  }

  /** It is given up: the owner hears of it once, if its task still waits. */
  private async tellCutOff(n: string, c: Again): Promise<void> {
    if (this.toldOf.has(n)) return
    const worker = await this.workerId()
    const path = n.startsWith('/') ? n : `${this.inbox}/${n}`
    const which = this.py && this.ws
      ? (await this.host.run([this.py, `${this.repo}/src/task_watch_owner.py`, '--workspace', this.ws, '--which', '--', path]))?.trim() ?? '' : ''
    const notice: Notice = { name: null }
    while (!this.stopped && this.again.get(n) === c) {
      if (!(await this.openStill(n))) return
      const { end } = await this.publish(notice, () => (this.stopped || this.again.get(n) !== c ? null : cutOffNotice(c.cuts, c.since, worker, which)))
      if (end === 'sent' || end === 'unknown') this.toldOf.add(n)
      this.note(`${n} was cut off ${c.cuts} times and is not sent again; the owner notice: ${end}`)
      if (end === 'sent' || end === 'unknown') return
      await this.host.sleep(HOLD_RECHECK_MS)
    }
  }

  /** A turn on `names` began its work, ended, or was cut off: src/half_done.py keeps it for the next process and the Stop hook. */
  private keep(what: 'begin' | 'cut' | 'end', names: readonly string[] = [], ...how: string[]): void {
    const py = this.py
    const ws = this.ws
    if (py && ws) this.kept = this.kept.then(() => this.host.run([py, `${this.repo}/src/half_done.py`, '--workspace', ws, ...how, what, '--', ...names])).catch(() => null)
  }

  /** Once for each process, until it has worked: what this session's last process had under way was cut off. */
  private async markStarted(py: string, ws: string): Promise<boolean> {
    return this.marked ||= (await this.host.run([py, `${this.repo}/src/half_done.py`, '--workspace', ws, 'started'])) !== null
  }

  /** Which of `names` may be half done by what an earlier process, or another session, left on record; all, when it can't be told. */
  private async recall(names: readonly string[]): Promise<void> {
    if (!this.py || !this.ws || !names.length) return
    const out = await this.markStarted(this.py, this.ws)
      ? await this.host.run([this.py, `${this.repo}/src/half_done.py`, '--workspace', this.ws, 'which', '--', ...names]) : null
    if (out === null) this.note(`src/half_done.py gave no answer; said to be cut off: ${names.join(' ')}`)
    for (const n of out === null ? names : out.split('\n')) if (names.includes(n)) this.half.add(n)
  }

  /** What task_disposition.py says of `n`: one of DISPOSITIONS, or '' when it gives no answer. */
  private async disposition(n: string): Promise<string> {
    try {
      const word = ((await this.host.run([this.py!, `${this.repo}/src/task_disposition.py`, '--held', '--workspace', this.ws!, '--', n], DISPOSITION_TIMEOUT_MS)) ?? '').trim()
      return DISPOSITIONS.includes(word) ? word : ''
    } catch {
      return ''
    }
  }

  /** `n` is not sent now, since a background agent may be at work on it: asked again each minute. It goes out, with the
   *  warning, once the agent is through without a result. No try is used up meanwhile. */
  private async lookAgain(n: string, word: string): Promise<void> {
    if (this.looking.has(n)) return
    this.looking.add(n)
    this.half.add(n)
    this.keep('cut', [n])               // its session may die before the agent is through
    this.note(`not sent now: ${n} ${word ? 'is with a background agent' : 'may be half done, and nothing says whether it is being worked on'}`)
    for (let silent = word ? 0 : 1; !this.stopped && (word === 'held' || !word && silent <= UNSURE_LOOKS); silent += word ? 0 : 1) {
      await this.host.sleep(HELD_LOOK_MS)
      word = await this.disposition(n)
    }
    this.looking.delete(n)
    if (this.stopped) return
    if (!word) this.asked.add(n)
    this.note(`no longer waiting for an agent on ${n}: ${word || 'no answer'}`)
    this.noticed.push(n)
    if (this.turnRunning) return
    this.requeueNoticed()
    await this.deliver()
  }

  /** Whether `n` still waits, so its owner may hear of it: not while an agent works on it. No answer counts as open. */
  private async openStill(n: string): Promise<boolean> {
    for (;;) {
      const word = await this.disposition(n)
      if (word !== 'held' || this.stopped) return !word || word === 'pending'
      await this.host.sleep(HELD_LOOK_MS)
    }
  }

  /**
   * `text`, or the part of it that goes out now: a message that a turn left open before goes alone, after the new ones, so
   * one that kills its turn takes no other with it. The rest goes back in front of the buffer.
   */
  private apart(text: string): string {
    const names = taskNames(text)
    const before = names.filter((n) => this.again.has(n))
    if (names.length < 2 || !before.length) return text
    const now = before.length < names.length ? names.filter((n) => !this.again.has(n)) : before.slice(0, 1)
    this.ann.unshift(withoutHandled(text, new Set(now)) ?? '')
    return withoutHandled(text, new Set(names.filter((n) => !now.includes(n)))) ?? text
  }

  /** `text` with the warning for those of its messages that a turn was cut off on. */
  private warned(text: string): string {
    const cut = taskNames(text).filter((n) => this.half.has(n))
    return cut.length ? `${text}\n${cutOffLine(cut)}` : text
  }

  /**
   * The person pressed Stop (the `session.stop` event, or a submit the engine refused for it). By the engine's
   * design no plugin input enters until the person sends input, so nothing is submitted or resent meanwhile:
   * announcements are held in order, and the wait is shown. The person's next input ends it (see lift); a
   * hold that outlasts holdNoticeMs with tasks waiting is told to the owner once (watchHold).
   */
  stopStands(why: string): void {
    if (this.paused || this.stopped) return
    this.paused = true
    this.toasted = false
    this.personSpoke = false
    this.stillNoted = false
    this.note(`a Stop stands (${why}): holding announcements, no submit until the person sends input`)
    this.note(`the last turn ended as ${String(this.lastEnd)}; a Stop pressed since: ${!this.hearsStops || this.stopHeard === undefined ? 'not known' : this.stopHeard ? 'yes' : 'no'}`)
    this.showWaiting()
    if (this.askedMidTurn && !this.turnRunning) detach(this.goOnForPerson())
    else if (this.endedByItself() && !this.turnRunning) detach(this.goOnForPerson(true))
    if (this.holdOn) return
    this.holdOn = true
    detach(this.watchHold(++this.holdId))
  }

  /**
   * A main turn while a Stop stands. The person's input (a PERSON_ORIGINS prompt) ends it; an engine-injected
   * turn (MACHINE_ORIGINS, e.g. a session cron) never does. Any other turn, or one with no origin, may try the
   * held tasks once per hold; refused for the Stop again, only the person's input lifts the hold.
   */
  private lift(origin: string | undefined): void {
    const n = this.ann.count()
    if (!this.personSpoke && origin !== undefined && PERSON_ORIGINS.has(origin)) this.personSpoke = true
    if (!this.personSpoke && (this.bounced || (origin !== undefined && MACHINE_ORIGINS.has(origin)))) {
      if (!this.stillNoted) this.note(`a main turn not from the person (${origin ?? 'no origin'}): the Stop still stands; ${n} task(s) stay held`)
      this.stillNoted = true
      return
    }
    this.paused = false
    this.shown = 0
    this.unstarted = 0
    this.host.status(undefined)
    if (this.personSpoke) {
      this.endHold()
      this.note(`the person sent input: the Stop is over; ${n} held task(s) go out when this turn ends`)
      return
    }
    this.probing = true
    this.note(`a main turn not attested as the person's (${origin ?? 'no origin'}): trying the ${n} held task(s) once when it ends`)
  }

  /**
   * The person typed during a turn while a Stop stood, and the turn took the line in: for the engine nobody has sent
   * input, so it goes on refusing. They asked to go on, so the next held announcement is typed for them through the
   * shared sender, never over text that stands there; as input of its own it ends the Stop, and lift does the rest.
   * `alone`: nobody asked, but nobody pressed Stop either (endedByItself). The same way, once: the turn may die again.
   */
  private async goOnForPerson(alone = false): Promise<void> {
    const turns = this.mainTurns
    const over = () => this.stopped || !this.paused || this.turnRunning || this.mainTurns !== turns || (alone ? !this.endedByItself() : !this.askedMidTurn)
    await this.host.sleep(QUEUED_LINE_MS)
    if (over()) return                  // it started a turn of its own
    this.origin = undefined
    const socket = (await this.host.run(['printenv', 'TMUX']))?.trim().split(',')[0]
    const pane = (await this.host.run(['printenv', 'TMUX_PANE']))?.trim()
    let last: string | null = null
    for (;;) {
      if (over()) return
      // Taken out before the check, as drain does: what arrives meanwhile is never dropped with what was checked.
      const held = this.ann.take()
      const left = held === null ? null : await this.stillPending(held)
      if (left !== null) this.ann.unshift(left)
      this.showWaiting()
      if (over()) return detach(this.deliver())
      if (left === null && this.ann.count()) {
        await this.host.sleep(QUEUE_WAIT_MS)
        continue
      }
      if (left === null) {
        // Nothing to type: they asked to go on, so no hold is left; the next task that is refused comes back here.
        this.paused = false
        this.started()
        if (!alone) this.stopSeen = this.askedMidTurn = true
        return
      }
      const name = taskNames(left)[0]
      if (alone && (this.aloneSpent || this.typedAlone.has(name))) return
      await this.recall([name])         // the typed line has no room for the warning; its first tool result brings it
      if (over()) return
      if (alone) {
        this.aloneSpent = true
        this.typedAlone.add(name)
      }
      const out = socket && pane
        ? await this.host.run(['bash', '-c', GO_ON_SH, 'bash', `${this.repo}/scripts/tmux-send-line.sh`, socket, pane, `TASK_FILE: ${name}`], 60_000) : null
      const rc = out === null ? null : /rc=(\d+)\s*$/.exec(out)?.[1] ?? null
      if (rc !== last || rc === null) this.note(`${alone ? `the last turn ended by itself and nobody pressed Stop: typing ${name} once` : `the person typed during a turn, which the engine does not count: typing ${name} for them`} (${rc === null ? 'not possible here' : `exit ${rc}`})`)
      last = rc
      if (rc === '0') return
      if (!over()) this.host.status(alone ? `${this.ann.count()} waiting — type anything to resume` : `${this.ann.count()} waiting — type once more to resume`)
      if (rc === null || GO_ON_UNSURE.has(rc)) return
      if (alone) {          // a definite "not typed"
        this.aloneSpent = false
        this.typedAlone.delete(name)
      }
      await this.host.sleep(GO_ON_AGAIN_MS)
    }
  }

  /**
   * After a stopped turn: whether stop_interrupt.py pressed Escape for it, by the mark it leaves for this very pane and
   * tmux server just before the key and confirms just after. One mark is used up by one stopped turn, so the person's own
   * Stop is never taken for ours. It changes no hold: it says whom the wait comes from (tellOwner).
   */
  private async noteOwnStop(): Promise<void> {
    const ended = await this.host.now()
    const turns = this.mainTurns
    const server = (await this.host.run(['printenv', 'TMUX']))?.trim().split(',')[1]
    const pane = (await this.host.run(['printenv', 'TMUX_PANE']))?.trim()
    if (!this.ws || !server || !pane?.startsWith('%')) return
    const file = `${this.ws.replace(/\/+$/, '')}/state/stop-interrupts/own-stop.${server}-${pane.slice(1)}.json`
    for (let look = 0; look < 3; look++) {
      if (look) await this.host.sleep(1_000)
      let mark: { server?: unknown; pane?: unknown; task?: unknown; sent?: unknown; at?: unknown } | null = null
      try {
        mark = JSON.parse((await this.host.run(['cat', file])) ?? 'null')
      } catch {
        // Half written, or not a mark: looked at again.
      }
      if (!mark || mark.server !== server || mark.pane !== pane || typeof mark.at !== 'number') continue
      if (Math.abs(mark.at * 1000 - ended) > OWN_STOP_MS) return
      if (mark.sent !== true) continue
      if ((await this.host.run(['rm', file])) === null) return
      // The cancelled task is over: it does not come back with what stopped turns left.
      const task = (id: string) => id.slice(id.lastIndexOf('/') + 1).replace(/\.txt$/, '').replace(/~~\d+$/, '')
      for (const n of [...this.takenInVain]) if (task(n) === task(`${mark.task}`)) this.takenInVain.delete(n)
      if (this.mainTurns !== turns) return
      this.ownStop = true
      this.note('that turn was stopped by our own Escape, for a cancelled task')
      return
    }
  }

  /** The Stop is over: the person sent input, or a submit entered. */
  private endHold(): void {
    if (!this.holdOn) return
    this.holdOn = false
    this.holdId++
    this.personSpoke = false
    this.probing = false
    this.bounced = false
  }

  /** Past holdNoticeMs with tasks still held, the owner is told once per hold through a proactive result. */
  private async watchHold(hold: number): Promise<void> {
    const since = await this.host.now()
    const notice: Notice = { name: null }
    let wait = this.holdNoticeMs
    for (;;) {
      await this.host.sleep(wait)
      if (!this.holding(hold)) return
      wait = HOLD_RECHECK_MS
      if (!this.ann.count() || (await this.host.now()) - since < this.holdNoticeMs) continue
      if (await this.tellOwner(hold, notice)) return
    }
  }

  /** Whether hold `hold` still stands: the watch runs, no other hold replaced it, and no input ended it. */
  private holding(hold: number): boolean {
    return !this.stopped && hold === this.holdId && this.holdOn
  }

  /** The pool worker this session is, or '' for a core. */
  private async workerId(): Promise<string> {
    this.worker ??= (await this.host.run(['printenv', 'SUTANDO_WORKER_ID']))?.trim() ?? ''
    return this.worker
  }

  /**
   * One owner notice as a proactive result, under one name chosen at the first try, so a retry can never make a
   * second one. `body` is asked after the last await, so it speaks of the state right then; null publishes nothing.
   * `skipped` and `failed` wrote nothing; `unknown` may be out, and is never tried again.
   */
  private async publish(notice: Notice, body: () => string | null): Promise<{ end: 'sent' | 'unknown' | 'failed' | 'skipped'; rc: string | null }> {
    const nothing = { end: 'skipped' as const, rc: null }
    const py = this.py
    const ws = this.ws
    if (!py || !ws) return nothing
    const results = `${ws.replace(/\/+$/, '')}/results`
    if (!notice.name) {
      const ts = Math.floor(await this.host.now())
      const worker = await this.workerId()
      const channel = worker ? WORKER_LANE_CHANNEL : ''
      const name = (await this.host.run([py, '-c', NOTICE_NAME_PY, `${this.repo}/src`, String(ts), channel, worker]))?.trim()
      if (!name || name.includes('/') || !name.endsWith('.txt')) return nothing
      notice.name = name
    }
    const said = body()
    if (said === null) return nothing
    const out = await this.host.run(['bash', '-c', PUBLISH_SH, 'bash', py, `${this.repo}/src/result_publish.py`, `${results}/${notice.name}`, said])
    const rc = out === null ? null : /(?:^|\n)rc=(\d+)\s*$/.exec(out)?.[1] ?? null
    if (rc === '0' || rc === String(PUBLISHED_UNCONFIRMED)) return { end: 'sent', rc }
    // 1, 2, 4 and 5 are a definite non-publish. No rc line, a signal (>= 128) or any other exit may follow
    // the rename, and a bridge may already have delivered and removed it.
    return { end: rc === null || !DEFINITE_NON_PUBLISH.has(rc) ? 'unknown' : 'failed', rc }
  }

  private holdWords(n: number, worker: string): string {
    if (this.ownStop) return ownStopNotice(n, worker)
    const cut = this.lastEnd === 'error' || this.lastEnd === 'aborted'
    return this.hearsStops && this.stopHeard === false && cut ? cutOffHoldNotice(n, worker) : holdNotice(n)
  }

  /**
   * One owner notice per hold. True when it is out, its outcome is unknown, or the hold ended; false (a definite
   * non-publish) to try again.
   */
  private async tellOwner(hold: number, notice: Notice): Promise<boolean> {
    let n = 0
    const worker = await this.workerId()
    // Input that ended the hold meanwhile means no notice, and the count is current.
    const { end, rc } = await this.publish(notice, () => (this.holding(hold) && (n = this.ann.count()) ? this.holdWords(n, worker) : null))
    if (end === 'skipped') return !this.holding(hold)
    if (end === 'sent') {
      this.note(`told the owner: ${n} task(s) held behind a Stop${rc === '0' ? '' : ' (published, its directory sync unconfirmed)'}`)
      return true
    }
    if (end === 'unknown') {
      this.note('the owner notice about the held task(s) may or may not have gone out (outcome unknown); not retried for this hold')
      await this.host.log('the owner notice about tasks held behind a Stop has an unknown outcome; not retrying it for this hold')
      return true
    }
    this.note(`could not tell the owner about the held task(s) (exit ${rc}); trying again in a minute`)
    await this.host.log('could not publish the owner notice about tasks held behind a Stop; retrying')
    return false
  }

  /** What the input monitor last wrote of this session's screen, or null when it is not running: it writes on a change
   *  alone, so what a stopped one left behind says nothing about now. */
  private async screen(): Promise<{ state: string; kind: string } | null> {
    const worker = await this.workerId()
    const file = `${(this.ws ?? '').replace(/\/+$/, '')}/state/core-supervisor${worker ? `.sutando-worker-${worker}` : ''}.json`
    try {
      if (!(await this.host.run(['pgrep', '-f', `core-input-watch.py .*${file.replace(/[\\^$.|?*+()[\]{}]/g, '\\$&')}`]))?.trim()) return null
      const seen = JSON.parse((await this.host.run(['cat', file])) ?? 'null')
      return seen && typeof seen === 'object' ? { state: String(seen.state ?? ''), kind: String(seen.kind ?? '') } : null
    } catch {
      return null
    }
  }

  /**
   * A start that failed, for the tasks in `names`: a submit refused (`why` has the engine's words), taken with no turn
   * after it, or open while the session is idle (once per waiting step), or a turn of ours without a tool call. The
   * first one opens a run (watchStuck); a tool call ends it (works).
   */
  private failedStart(how: Failure, names: readonly string[], why = ''): void {
    if (TOLD_ELSEWHERE_RE.test(why)) return this.brokenOff()
    if (this.stopped) return
    const run = this.stuck ?? { since: 0, waited: 0, refusals: 0, sure: 0, why: '', names: new Set<string>(), told: 0, nextTell: 0, notice: { name: null } }
    if (how === 'refused') run.refusals++
    else run.sure++
    run.why = why || run.why
    for (const n of names) run.names.add(n)
    if (this.stuck) return
    this.stuck = run
    detach(this.watchStuck(run))
  }

  /**
   * The life of one run of failed starts. Each tick adds the time that passed, at most a tick, so a computer that slept
   * adds nothing; time behind a main turn or a tool call is not counted. Once it is long enough the owner is told, and
   * once more after hours. When none of its tasks waits any more the run is over without a word: that proves nothing.
   */
  private async watchStuck(run: Stuck): Promise<void> {
    run.since = await this.host.now()
    for (let tick = 1; ; tick++) {
      const from = await this.host.now()
      await this.host.sleep(STUCK_TICK_MS)
      if (this.stopped || this.stuck !== run) return
      if (this.turnRunning || this.toolsRunning) continue
      const now = await this.host.now()
      run.waited += Math.min(Math.max(0, now - from), STUCK_TICK_MS)
      const due = run.told < 2 && (run.refusals >= FAILED_STARTS || run.sure >= FAILED_STARTS_SURE) && now >= run.nextTell
        && run.waited >= (run.told ? FAILED_STARTS_AGAIN_MS : FAILED_STARTS_MS)
      if (!due && tick % STUCK_CHECK_TICKS) continue
      const all = [...new Set([...run.names, ...this.ann.names()])]
      const left = await this.stillPending(all.map((n) => `TASK_FILE: ${n}`).join('\n'), true)
      if (this.stopped || this.stuck !== run) return
      if (left === null) return this.brokenOff()
      if (due) await this.tellStuck(run, taskNames(left).length, now)
    }
  }

  private async tellStuck(run: Stuck, n: number, now: number): Promise<void> {
    const turns = this.mainTurns
    const screen = await this.screen()
    if (screen && LIMIT_KIND_RE.test(screen.kind)) return this.brokenOff()
    if (screen?.state === 'running') {      // mid-turn by its screen: a turn this module has not seen begin
      run.waited = 0
      return
    }
    const worker = await this.workerId()
    const account = screen?.kind === ACCOUNT_KIND || OTHER_ACCOUNT_RE.test(run.why)
    // A main turn or a tool call that began meanwhile may have mended it: the next tick decides.
    const { end, rc } = await this.publish(run.notice, () => (this.stopped || this.stuck !== run || this.toolsRunning || this.mainTurns !== turns ? null
      : stuckNotice(n, run.since, worker, account, run.told > 0)))
    if (end === 'skipped') return
    run.nextTell = now + HOLD_RECHECK_MS
    if (end !== 'failed') {
      run.told++
      run.notice = { name: null }
      this.toldStuck = true
    }
    this.note(end === 'sent' ? `told the owner: nothing starts here since ${new Date(run.since).toISOString()} (${run.refusals} refused, ${run.sure} without effect)`
      : end === 'unknown' ? 'the owner notice about failed starts may or may not have gone out (outcome unknown); not retried'
        : `could not tell the owner about failed starts (exit ${rc}); trying again after a minute`)
  }

  /** The run ends without a sign that the session works: another notice covers it, or nothing of it waits any more. */
  private brokenOff(): void {
    this.stuck = null
  }

  /**
   * The session works: only a tool call shows that. An owner who was told otherwise hears it, and the
   * tasks that dead turns took are looked at again when this turn ends: they were delivered, and maybe not handled.
   */
  private works(): void {
    this.worked++
    this.takeUpAgain()
    this.stuck = null
    this.givenUp = false
    if (!this.toldStuck) return
    this.toldStuck = false
    detach(this.tellRunningAgain())
  }

  /** A turn that worked brings back, when it ends, what stopped turns took and what died for the session's sake; what dies while
   *  other work goes well waits for its own time. Not what this very turn is about, nor what was cut off in the middle of its work. */
  private takeUpAgain(): void {
    const other = (n: string) => !this.turnText.includes(`TASK_FILE: ${n}`)
    this.noticed.push(...[...this.takenInVain].filter(other))
    this.takenInVain.clear()
    for (const [n, c] of this.again) {
      if (!c.turn || c.cut || c.own > DEATHS_PASSING || c.words > 1 || !other(n)) continue
      c.turn = 0
      this.noticed.push(n)
    }
  }

  /** A main-loop tool call runs: the session works, also when its turn began before this module was loaded. */
  toolBegan(agentId?: string, call?: unknown): void {
    const told = [...taskNames(this.turnText), ...this.named]
    this.begun(call === undefined ? told : tasksNamed(call), agentId)     // a call that can't be read may be on any of them
    if (agentId !== undefined) return
    this.toolsRunning++
    this.turnTools++
    this.works()
  }

  /** The session, or a subagent of it, has begun with these tasks: a call names their file, or a result shows their text. */
  begun(tasks: readonly string[], agentId?: string): void {
    const told = [...taskNames(this.turnText), ...this.named]
    const names = tasks.map((t) => told.find((n) => n === t || n.slice(n.lastIndexOf('/') + 1) === `${t}.txt`) ?? (t.endsWith('.txt') ? t : `${t}.txt`))
    const fresh = agentId === undefined ? names.filter((n) => !this.touched.has(n)) : names
    for (const n of fresh) if (agentId === undefined) this.touched.add(n)
    if (fresh.length) this.keep('begin', fresh, ...(agentId === undefined ? [] : ['--agent']))
  }

  toolEnded(agentId?: string): void {
    if (agentId === undefined && this.toolsRunning) this.toolsRunning--
  }

  /** Once for each message given up; a definite failure is tried again, an unknown outcome is not. */
  private async tellUnanswered(name: string, times: number, goesOn = false): Promise<void> {
    if (this.toldOf.has(name)) return
    this.toldOf.add(name)
    const worker = await this.workerId()
    const path = name.startsWith('/') ? name : `${this.inbox}/${name}`
    const which = this.py && this.ws
      ? (await this.host.run([this.py, `${this.repo}/src/task_watch_owner.py`, '--workspace', this.ws, '--which', '--', path]))?.trim() ?? '' : ''
    const notice: Notice = { name: null }
    while (!this.stopped) {
      if (!(await this.openStill(name))) return
      const { end } = await this.publish(notice, () => (this.stopped ? null : unansweredNotice(times, worker, which, goesOn)))
      this.note(`the owner notice about a message without an answer: ${end}`)
      if (end === 'sent' || end === 'unknown') return
      await this.host.sleep(HOLD_RECHECK_MS)
    }
  }

  private async tellRunningAgain(): Promise<void> {
    const worker = await this.workerId()
    const notice: Notice = { name: null }
    while (!this.stopped && !this.stuck) {
      const { end } = await this.publish(notice, () => (this.stopped || this.stuck ? null : runningAgainNotice(worker)))
      if (end === 'sent') this.note('told the owner: the session works again')
      if (end === 'unknown') this.note('the owner notice that the session works again has an unknown outcome; not retried')
      if (end === 'sent' || end === 'unknown') return
      await this.host.sleep(HOLD_RECHECK_MS)
    }
  }

  /** While a Stop stands, or submits start no turn: the status line with the count, and one toast per wait. */
  private showWaiting(inFlight = 0): void {
    const n = this.paused || this.unstarted > 0 ? this.ann.count() + inFlight : 0
    if (!n || n === this.shown) return
    this.shown = n
    const line = `${n} task${n === 1 ? '' : 's'} waiting — type anything to resume`
    this.host.status(line)
    this.note(`${n} waiting, shown on the status line`)
    if (this.toasted) return
    this.toasted = true
    this.host.toast(line)
  }

  /** Submits start turns again, so no Stop stands: the wait is over and its status line goes. */
  private started(): void {
    this.endHold()
    this.stopSeen = this.askedMidTurn = false
    this.givenUp = false
    this.unstarted = 0
    if (this.paused || !this.shown) return
    this.shown = 0
    this.toasted = false
    this.host.status(undefined)
  }

  /** Nothing was left to submit: with nothing else held either, the wait is over and its status line goes. */
  private nothingLeft(): void {
    this.note('nothing left to announce: every held task was already handled; no submit')
    if (this.ann.count()) {
      this.showWaiting()
      return
    }
    this.unstarted = 0
    if (!this.shown) return
    this.shown = 0
    this.toasted = false
    this.host.status(undefined)
  }

  /**
   * What is left of `text` once the tasks that are no longer pending are taken out. Asked right before each
   * submit, not when the watcher announces: a task that arrives mid-turn is pending then, and the Stop hook
   * has usually handed it to the model, which answered it, before the turn ends. src/task_disposition.py owns
   * the answer; this never looks for a result itself. Any word but `pending` (answered, archived, claimed,
   * missing) means there is nothing to announce; `held`, not yet (lookAgain). A check that fails, times out or prints anything else keeps
   * its task, which is announced as before, but one that may be half done is asked about again first; once a whole round of checks fails the rest are not asked.
   */
  private async stillPending(text: string, quiet = false): Promise<string | null> {
    const py = this.py
    const ws = this.ws
    if (!py || !ws) return text
    const names = taskNames(text)
    const handled = new Set<string>()
    let failed = 0
    for (let i = 0; i < names.length; i += DISPOSITION_AT_ONCE) {
      const round = names.slice(i, i + DISPOSITION_AT_ONCE)
      const words = await Promise.all(round.map((name) => this.disposition(name)))
      let roundFailed = 0
      words.forEach((word, at) => {
        const n = round[at]
        if (word === 'held' || !word && !quiet && this.half.has(n) && !this.asked.delete(n)) {
          handled.add(n)
          if (!quiet) detach(this.lookAgain(n, word))
          return
        }
        if (!word) {
          roundFailed++
          if (!quiet) this.note(`task_disposition gave no answer for ${round[at]}; announced anyway`)
        } else if (word !== 'pending') {
          handled.add(round[at])
          this.half.delete(round[at])
          this.toldOf.delete(round[at])
          if (!quiet) this.note(`not announced: ${round[at]} is ${word}`)
        }
      })
      failed += roundFailed
      if (roundFailed === round.length && i + DISPOSITION_AT_ONCE < names.length) {
        if (!quiet) this.note(`task_disposition is not answering; the other ${names.length - i - round.length} task(s) are announced unchecked`)
        break
      }
    }
    if (quiet) return withoutHandled(text, handled)
    if (failed && !this.checkBroken) await this.host.log(`could not check ${failed} task(s) with task_disposition.py; announcing them anyway`)
    this.checkBroken = failed > 0
    return withoutHandled(text, handled)
  }

  /**
   * Decides, outside any hook, which held tasks a running turn may be told about: task_watch_owner.py's human
   * owner, and still pending by stillPending. Run from the watcher's own loop, so a tool.call hook the person
   * interrupts never waits on a process or a timer of its own, which may then never settle.
   */
  private async classify(): Promise<void> {
    const py = this.py
    const ws = this.ws
    const inbox = this.inbox
    if (this.classifying || !this.turnRunning || !py || !ws || !inbox) return
    this.classifying = true
    try {
      for (;;) {
        const held = this.ann.names()
        for (const n of [...this.verdicts.keys()]) if (!held.includes(n)) this.verdicts.delete(n)
        const fresh = held.filter((n) => !this.verdicts.has(n))
        if (!fresh.length) return
        await this.recall(fresh)
        const paths = fresh.map((n) => (n.startsWith('/') ? n : `${inbox}/${n}`))
        const owners = ownerTasks(fresh, await this.host.run([py, `${this.repo}/src/task_watch_owner.py`, '--workspace', ws, '--', ...paths]))
        const left = owners.length ? await this.stillPending(owners.map((n) => `TASK_FILE: ${n}`).join('\n')) : null
        const pending = new Set(left === null ? [] : taskNames(left))
        for (const n of fresh) {
          this.verdicts.set(n, pending.has(n))
          this.note(pending.has(n) ? `may be named mid-turn: ${n}` : `kept for the turn's end: ${n} is not the human owner's pending task (or could not be read)`)
        }
      }
    } finally {
      this.classifying = false
    }
  }

  /**
   * The context line for a main-loop tool call while a main turn runs, or null; it never waits on anything.
   * Held tasks `classify` cleared are named once and taken out of the buffer into `noticed`, checked again when
   * the turn ends (requeueNoticed). Nothing is named for a subagent's call (`agentId`), while a Stop stands or a
   * resend waits, for an interrupted call (`signal`), or for the task the turn was submitted for.
   */
  midTurn(agentId?: string, signal?: AbortSignal): string | null {
    if (agentId !== undefined || this.stopped) return null
    // A line typed for a person (goOnForPerson) has no room for the warning: it goes with the turn's first tool result.
    const bare = this.warnedTurn === this.mainTurns || !this.turnRunning || signal?.aborted ? []
      : taskNames(this.turnText).filter((n) => this.half.has(n) && !this.turnText.includes(cutOffLine([n]).slice(-60)))
    if (bare.length) {
      this.warnedTurn = this.mainTurns
      this.note(`said with the first tool result that a turn on it was cut off: ${bare.join(' ')}`)
      return cutOffLine(bare)
    }
    if (!this.ann.count()) return null
    const skip = !this.turnRunning ? 'no main turn runs' : this.paused ? 'a Stop stands' : this.resendWait ? 'a resend is waiting'
      : signal?.aborted ? 'the tool call was interrupted' : null
    if (skip) return this.midNote(`mid-turn: nothing named (${skip}); held: ${this.ann.names().join(' ')}`)
    const held = this.ann.take()
    if (!held) return this.midNote(`mid-turn: nothing named (still collecting): ${this.ann.names().join(' ')}`)
    const names = taskNames(held)
    const why = (n: string) => (this.turnText.includes(`TASK_FILE: ${n}`) ? 'this turn is about it'
      : !this.verdicts.has(n) ? 'not checked yet' : this.verdicts.get(n) ? null : "not the owner's pending task")
    const named = names.filter((n) => why(n) === null)
    const back = withoutHandled(held, new Set(named))
    if (back !== null) this.ann.unshift(back)
    if (!named.length) return this.midNote(`mid-turn: nothing named; put back: ${names.map((n) => `${n} (${why(n)})`).join(' ')}`)
    for (const n of named) this.verdicts.delete(n)
    this.noticed.push(...named)
    this.named.push(...named)
    this.lastMidNote = ''
    this.note(`delivered mid-turn via tool result: ${named.join(' ')}`)
    this.refreshWaiting()
    return this.warned(midTurnNotice(named, announcedAgain(held)))
  }

  /** A mid-turn trail line, once per change: each tool call of a long turn would otherwise repeat it. */
  private midNote(line: string): null {
    if (line !== this.lastMidNote) this.note(line)
    this.lastMidNote = line
    return null
  }

  /** After the buffer changed outside a submit: the waiting status line follows the count, or goes. */
  private refreshWaiting(): void {
    if (!this.shown) return
    if (this.ann.count()) return this.showWaiting()
    this.shown = 0
    this.toasted = false
    this.host.status(undefined)
  }

  /**
   * At a main turn's end, tasks named mid-turn go back in front of the buffer, so the flush runs them through
   * stillPending: one answered, claimed or archived in the turn drops out, one still pending is announced once.
   */
  private requeueNoticed(): void {
    if (!this.noticed.length) return
    const held = new Set(this.ann.names())
    const again = [...new Set(this.noticed)].filter((n) => !held.has(n))
    this.noticed = []
    if (!again.length) return
    this.note(`checking again at the turn's end, as named mid-turn: ${again.join(' ')}`)
    this.ann.unshift(again.map((n) => `TASK_FILE: ${n}`).join('\n'))
  }

  /** Sends what waited for the turn to end; a hook must not await it, a submit can take its whole timeout. */
  flush(agentId?: string): Promise<void> {
    return agentId === undefined ? this.deliver() : Promise.resolve()
  }

  /** One line of the delivery trail, written in order and never awaited: a slow disk cannot hold a delivery. */
  private note(line: string): void {
    if (!this.trail) return
    this.notes.push(line.replace(/[\u0000-\u001f\u007f]+/g, ' ').slice(0, TRAIL_LINE_MAX))
    const wake = this.noteWake
    this.noteWake = null
    wake?.()
  }

  /**
   * Writes the trail for the life of the watch. One loop, started by run(): a note made inside a hook only wakes
   * it, so no write belongs to a hook dispatch the person may interrupt.
   */
  private async writeTrail(): Promise<void> {
    while (this.notes.length || !this.stopped) {
      if (this.notes.length && this.trail) await this.host.record(this.trail, this.notes.splice(0))
      else if (this.notes.length) this.notes = []
      else await new Promise<void>((wake) => { this.noteWake = wake })
    }
  }

  /** Kills the child this watch spawned, and nothing else; after /clear or a resume the process still owes its inbox a watcher. */
  end(reason: string): void {
    if (reason === 'clear' || reason === 'resume') return
    this.stopped = true
    if (this.shown) this.host.status(undefined)
    // A send waiting for the main turn to end is released, so no promise outlives the watch.
    for (const wake of [...this.idleWaiters.splice(0), ...this.startWaiters.splice(0)]) wake()
    const child = this.child
    this.child = null
    if (child) detach(child.return(undefined))
    const wake = this.noteWake
    this.noteWake = null
    wake?.()
  }

  /** Starts sending what is ready, unless a send is already under way; resolves when that send is over. */
  private deliver(): Promise<void> {
    if (!this.sending) this.sent = this.drain()
    return this.sent
  }

  /** Of the main turns started since the last submit was issued: one with this text, only others, or none. */
  private startSeen(text: string): 'ours' | 'other' | 'none' {
    if (this.starts.some((t) => t === '' || t.includes(text))) return 'ours'
    return this.starts.length ? 'other' : 'none'
  }

  /** Waits, up to the confirm window, for a main turn to start after a submit resolved. */
  private async turnStarted(text: string): Promise<'ours' | 'other' | 'none'> {
    const expired = this.host.sleep(this.turnStartWaitMs).then(() => true)
    for (;;) {
      const seen = this.startSeen(text)
      if (seen !== 'none' || this.stopped) return seen
      const woke = new Promise<boolean>((wake) => { this.startWaiters.push(() => wake(false)) })
      if (await Promise.race([expired, woke])) return this.startSeen(text)
    }
  }

  /**
   * Submits what is ready, one message at a time, in order. A submit that is refused keeps its text: it goes
   * back to the front after a wait and is sent again. One that has not settled within the timeout is still
   * open (the engine holds it until the session is idle): nothing else is sent until it settles or
   * OPEN_SUBMIT_MAX_MS (for a further copy OPEN_SUBMIT_AGAIN_MS) of idle time pass (a running turn is not counted), or a turn has started and ended since and 30 s of idle
   * time then went by (the session was free: the notice is lost), so a session that cannot start a turn is not given the same notice again and again;
   * after that the text goes back to be checked and sent, and the old submit's late settle changes nothing.
   *
   * Submits are only issued while no main turn runs, and the timeout only counts idle time: the engine holds
   * a submitted prompt until the session is idle, so one overtaken by a main turn is waiting, not stuck.
   *
   * A submit that resolves is not yet a delivery: after an interrupt the engine answers a submit and starts
   * no turn. The text is dropped only once a main turn starts with it (its `turn.start` text holds the
   * submitted text, or is empty). Refused by the engine, or with no main turn in the window, it goes back and
   * is sent again, waiting 5 s doubling to 60 s, for as long as it takes. A main turn with other text (the
   * person typed first) confirms nothing: the text is sent once more, and a second such turn is then taken
   * as delivery, so an engine that words its turns differently costs one repeat per announcement, not a loop.
   *
   * None of that runs while a Stop stands (stopStands): the loop ends, and whatever it holds goes back unsent.
   *
   * Everything taken from the buffer goes through stillPending first, so a first send, a resend and what a
   * Stop held are all checked at the moment they would be submitted.
   */
  private async drain(): Promise<void> {
    this.sending = true
    let timeouts = 0
    try {
      while (!this.stopped && !this.turnRunning && !this.paused) {
        const held = this.ann.take()
        if (!held) return
        const open = await this.stillPending(held)
        if (open !== null) await this.recall(taskNames(open))
        if (this.stopped) return
        if (open === null) {
          this.nothingLeft()
          continue
        }
        if (this.turnRunning || this.paused) {
          // A main turn began, or a Stop landed, during the check: back in front, checked again at the next flush.
          this.ann.unshift(open)
          this.showWaiting()
          continue
        }
        const text = this.apart(open)
        if (text !== held) this.showWaiting(taskNames(text).length)
        const id = ++this.submits
        let timedOut = false
        this.starts = []
        const turns0 = this.mainTurns
        const said = this.warned(text)
        this.note(`submit #${id} start: ${said.replace(/\n/g, ' | ')}`)
        const settled = (async () => this.host.submit(said))().then(
          (drop) => {
            const dropped = typeof drop === 'string' ? drop : null
            if (timedOut && dropped === null) {
              this.note(`submit #${id} settled after its timeout: delivered late`)
            }
            return { error: null as string | null, dropped }
          },
          (err) => {
            const error = err instanceof Error ? err.message : String(err)
            if (timedOut) this.note(`submit #${id} failed after its timeout (${error})`)
            return { error, dropped: null as string | null }
          },
        )
        let result: { error: string | null; dropped: string | null } | null = null
        for (;;) {
          const turnsBefore = this.mainTurns
          result = await Promise.race([settled, this.host.sleep(this.submitTimeoutMs).then(() => null)])
          if (result || this.stopped || (!this.turnRunning && this.mainTurns === turnsBefore)) break
          this.note(`submit #${id} still pending behind a main turn; not a timeout`)
          if (this.turnRunning) result = await Promise.race([settled, new Promise<null>((wake) => { this.idleWaiters.push(() => wake(null)) })])
          if (result || this.stopped) break
        }
        if (!result && this.stopped) return
        if (!result) {
          // The engine holds a submit until the session is idle, so one that timed out is still open: no second one.
          timedOut = true
          this.note(`submit #${id} timeout after ${this.submitTimeoutMs}ms; still open, not sent again`)
          await this.host.log(`a turn did not start within ${this.submitTimeoutMs / 1000}s (submit #${id}); waiting for it, not sending again`)
          this.failedStart('still open', taskNames(text))
          const most = this.givenUp ? OPEN_SUBMIT_AGAIN_MS : OPEN_SUBMIT_MAX_MS
          let waited = this.submitTimeoutMs
          // A turn that started and ended since the submit freed the session; the engine then had its 30 s: lost.
          let lost = this.mainTurns > turns0
          while (!result && !lost && waited < most) {
            if (this.turnRunning) {
              result = await Promise.race([settled, new Promise<null>((wake) => { this.idleWaiters.push(() => wake(null)) })])
              if (this.stopped) return
              continue
            }
            const before = this.mainTurns
            const freed = before > turns0
            const step = Math.min(freed ? this.submitTimeoutMs : backoffMs(++timeouts), most - waited)
            const turnEnds = new Promise<null>((wake) => { this.idleWaiters.push(() => wake(null)) })
            result = await Promise.race([settled, this.host.sleep(step).then(() => null), turnEnds])
            if (this.stopped) return
            if (result || this.turnRunning || this.mainTurns !== before) continue // a running turn is not idle time
            waited += step
            lost = freed
            if (!lost) this.failedStart('still open', taskNames(text))
          }
          if (!result) {
            timeouts = 0
            const why = lost || this.mainTurns > turns0 ? 'a turn has run since and it is still open' : `it never settled in ${waited / 1000}s`
            this.givenUp = this.mainTurns === turns0
            this.note(`submit #${id} given up: ${why}; announcing what is still pending again`)
            await this.host.log(`submit #${id} given up (${why}); announcing again what is still pending`)
            this.ann.unshift(text)
            continue
          }
        }
        if (result.error === null) {
          timeouts = 0
          let why = `the engine did not take it (${result.dropped})`
          if (result.dropped !== null && STOP_DROP_RE.test(result.dropped)) {
            this.brokenOff()
            if (this.probing) this.bounced = true
            this.probing = false
            this.stopStands(`the engine refused submit #${id}: ${result.dropped}`)
          }
          if (result.dropped === null) {
            this.note(`submit #${id} ok`)
            const seen = await this.turnStarted(text)
            if (this.stopped) return
            if (seen === 'ours' || (seen === 'other' && this.doubted === text)) {
              this.started()
              if (seen === 'ours') this.stopHeard ??= false     // taken under no Stop from before this module loaded
              this.doubted = null
              this.note(seen === 'ours' ? `submit #${id} confirmed: a main turn started with it` : `submit #${id} taken as delivered: a second main turn started with other text`)
              continue
            }
            if (seen === 'other') {
              this.doubted = text
              this.note(`submit #${id} resolved but the main turn that started has other text (${this.starts.map((t) => t.length).join(',')} chars); sending once more`)
              this.ann.unshift(text)
              continue
            }
            why = 'submit resolved but no turn started'
          }
          if (this.paused) {
            this.note(`submit #${id} did not start a turn; held, not resent`)
            this.ann.unshift(text)
            this.showWaiting()
            continue
          }
          this.failedStart(result.dropped === null ? 'no turn' : 'refused', taskNames(text), result.dropped ?? '')
          const again = Math.min(backoffMs(++this.unstarted), RESEND_MAX_MS)
          this.note(`submit #${id}: ${why}; resending in ${again / 1000}s`)
          await this.host.log(`${why}; resending in ${again / 1000}s`)
          // Back in the buffer for the wait, so it is counted on the status line; in front, so order holds.
          this.ann.unshift(text)
          this.showWaiting()
          // The text is in the buffer only to be counted: midTurn leaves it alone, or it would go out twice.
          this.resendWait = true
          try {
            await this.host.sleep(again)
          } finally {
            this.resendWait = false
          }
          if (result.dropped === null && this.startSeen(text) === 'ours') {
            this.ann.shift(text)
            this.started()
            this.note(`submit #${id} confirmed late: a main turn started with it; not sent again`)
          }
          continue
        }
        const wait = RETRY_SUBMIT_MS
        this.note(`submit #${id} failed (${result.error}); kept, retrying in ${wait / 1000}s`)
        await this.host.log(`could not start a turn (${result.error}); retrying`)
        this.failedStart('refused', taskNames(text), result.error)
        await this.host.sleep(wait)
        this.ann.unshift(text)
      }
    } finally {
      this.sending = false
    }
  }

  /** The watcher's argv, from watcher_rearm.py, the owner of which inbox and command a session owes. */
  private async plan(): Promise<Plan | string> {
    const config = `${this.repo}/scripts/sutando-config.sh`
    const py = (await this.host.run(['bash', config, 'python-bin']))?.trim()
    if (!py) return 'no Python interpreter resolved'
    const ws = (await this.host.run(['bash', config, 'workspace']))?.trim()
    if (!ws) return 'no workspace resolved'
    this.trail = `${ws.replace(/\/+$/, '')}/${TRAIL_FILE}`
    this.py = py
    await this.markStarted(py, ws)
    this.ws = ws
    const raw = await this.host.run([py, `${this.repo}/src/watcher_rearm.py`, 'watch-argv', '--repo', this.repo, '--workspace', ws])
    const argv = (raw ?? '').split('\n').filter((l) => l.length > 0)
    const at = argv.indexOf('--inbox')
    const inbox = at < 0 ? undefined : argv[at + 1]
    if (argv.length < 2 || !inbox) return 'watcher_rearm.py named no watcher command'
    this.inbox = inbox.replace(/\/+$/, '')
    return { argv, inbox, py }
  }

  /** yes, no or unknown: is a session-role watcher (ready or not) already on this inbox? */
  private async held(plan: Plan): Promise<string> {
    const r = await this.host.run([plan.py, `${this.repo}/src/watcher_identity.py`, 'role-present', 'session', '--inbox', plan.inbox])
    const word = (r ?? '').split(/\s+/)[0]
    return word === 'yes' || word === 'no' ? word : 'unknown'
  }

  private scheduleClose(): void {
    const token = ++this.openToken
    detach((async () => {
      await this.host.sleep(QUEUE_WAIT_MS)
      if (token !== this.openToken || !this.ann.hasOpen()) return
      this.ann.close()
      detach(this.classify())
      await this.deliver()
    })())
  }

  private async once(plan: Plan): Promise<End> {
    const child = this.host.spawn(plan.argv, this.repo)
    this.child = child
    let buffer = ''
    let lastErr = ''
    try {
      for (;;) {
        const r = await child.next()
        if (r.done) {
          this.note(`watcher ended (${r.value?.signal ?? `exit ${r.value?.code}`})`)
          if (lastErr) await this.host.log(`watcher said: ${lastErr}`, true)
          return (r.value ?? { code: null, signal: null }) as End
        }
        if (r.value.stream !== 'stdout') {
          lastErr = r.value.text.trim().split('\n').pop() ?? lastErr
          for (const said of r.value.text.split('\n')) if (said.trim()) this.note(`watcher stderr: ${said.trim()}`)
          continue
        }
        const taken = takeLines(buffer + r.value.text)
        buffer = taken.rest
        for (const line of taken.lines) {
          const kind = this.ann.feed(line)
          if (kind !== 'other') this.note(`watcher announced: ${line}`)
          if (kind !== 'other') this.showWaiting()
          if (kind === 'task') this.scheduleClose()
          else if (kind === 'other' && line.trim()) await this.host.log(line, !line.startsWith('WATCHER_HELD:'))
        }
        // Not awaited: a submit that does not settle must not stop this loop reading the watcher.
        detach(this.classify())
        detach(this.deliver())
      }
    } catch (err) {
      return { code: null, signal: `spawn failed: ${err instanceof Error ? err.message : String(err)}` }
    } finally {
      if (this.child === child) this.child = null
      this.ann.close()
      detach(this.deliver())
    }
  }

  async run(): Promise<void> {
    detach(this.writeTrail())
    let failures = 0
    let plan: Plan | null = null
    while (!this.stopped) {
      if (!plan) {
        const p = await this.plan()
        if (typeof p === 'string') {
          failures++
          if (failures > MAX_EARLY_EXITS) return void (await this.host.log(`giving up: ${p}; the Stop hook asks for a Monitor watcher instead`))
          await this.host.log(`${p}; retrying`, true)
          await this.host.sleep(backoffMs(failures))
          continue
        }
        plan = p
      }
      if ((await this.held(plan)) === 'yes') {
        await this.host.sleep(HELD_POLL_MS)
        continue
      }
      if (this.stopped) return
      const startedAt = await this.host.now()
      await this.host.log(`watching ${plan.inbox}`, true)
      this.note(`watcher starting on ${plan.inbox}`)
      const end = await this.once(plan)
      if (this.stopped) return
      if (end.code === EXIT_USAGE) return void (await this.host.log(`the watcher refused its arguments (exit ${EXIT_USAGE}); not restarting`))
      if (end.code === EXIT_HANDOFF) {
        failures = 0
        await this.host.log('the watcher handed off (exit 0); restarting only once no session watcher holds the inbox', true)
        await this.host.sleep(HELD_POLL_MS)
        continue
      }
      failures = (await this.host.now()) - startedAt >= HEALTHY_RUN_MS ? 1 : failures + 1
      const why = end.signal ?? `exit ${end.code}`
      if (failures > MAX_EARLY_EXITS) {
        return void (await this.host.log(`the watcher ended early ${failures} times (last: ${why}); giving up, the Stop hook asks for a Monitor watcher instead`))
      }
      await this.host.log(`the watcher ended (${why}); restarting in ${backoffMs(failures) / 1000}s`)
      await this.host.sleep(backoffMs(failures))
    }
  }
}

function hostOf($: EngineInterface): Host {
  const log = async (text: string, debug = false) => {
    try {
      await $.ui.log(`${PLUGIN}: ${text}`, debug ? { to: 'debug' } : {})
    } catch {
      // A log line that cannot be drawn must not stop the watcher.
    }
  }
  return {
    run: async (argv, timeoutMs = 20_000) => {
      try {
        const r = await $.process.run(argv, { timeoutMs })
        return r.exitCode === 0 ? String(r.stdout ?? '') : null
      } catch {
        return null
      }
    },
    spawn: (argv, cwd) => $.process.spawn({ argv, cwd }) as unknown as Child,
    sleep: (ms) => $.clock.sleep(ms),
    now: () => $.clock.now(),
    submit: async (text) => {
      const entered = await $.prompt.submit({ text })
      return typeof entered?.drop === 'string' ? entered.drop : null
    },
    record: async (file, lines) => {
      try {
        await $.process.run(['bash', '-c', APPEND_SH, 'bash', file, ...lines], { timeoutMs: 10_000 })
      } catch {
        // The trail is best-effort: a line that cannot be written must not stop the watcher.
      }
    },
    log,
    status: (text) => {
      try {
        $.ui.status(text)
      } catch {
        // A status line that cannot be drawn must not stop the watcher.
      }
    },
    toast: (text) => {
      try {
        $.ui.toast(text, { timeoutMs: 15_000 })
      } catch {
        // Nor a toast.
      }
    },
  }
}

// Module state: a reload starts it over, and the unload kills the child the old module spawned.
let watch: TaskWatch | null = null

export const register: Register = (on) => {
  on('session.start', async ($, e, next) => {
    const started = await next(e)
    if (watch && !watch.stopped) return started
    if ((await $.env.get('SUTANDO_TASK_WATCH_MOD')) !== '1') return started
    const host = hostOf($)
    let have = 'unknown'
    try {
      const v = await $.session.version()
      have = String(v.base ?? v.version)
    } catch {
      // An engine without session.version predates every version this Mod was verified on.
    }
    if (!versionAtLeast(have, MIN_CLAUDE_VERSION)) {
      await host.log(`Claude Code ${have} is older than ${MIN_CLAUDE_VERSION}; not watching (start the watcher with a Monitor)`)
      return started
    }
    const repo = repoFromPluginRoot($.plugin.root)
    if (!repo) {
      await host.log(`loaded from ${$.plugin.root}, not from a checkout's ${MOD_DIR.slice(1)}; not watching`)
      return started
    }
    const noticeS = Number(await $.env.get('SUTANDO_TASK_WATCH_HOLD_NOTICE_S'))
    const w = new TaskWatch(host, repo, SUBMIT_TIMEOUT_MS, TURN_START_WAIT_MS, noticeS > 0 ? noticeS * 1000 : HOLD_NOTICE_MS)
    watch = w
    w.hearsStops = versionAtLeast(have, STOP_EVENT_VERSION)
    detach(w.run().finally(() => { w.stopped = true }))
    return started
  })

  // The origin tells the person's input from a session cron's or a notification's turn; see TaskWatch.lift.
  on('prompt.submit', async ($, e, next) => {
    watch?.promptSubmitted(typeof e.origin?.kind === 'string' ? e.origin.kind : undefined)
    return next(e)
  })

  on('turn.start', async ($, e, next) => {
    watch?.turnStart(e.agentId, typeof e.text === 'string' ? e.text : '')
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    // Cleared before next(e): if anything beneath throws, held announcements must not wait forever.
    watch?.turnIdle(e.agentId, { reason: e.reason, answer: e.answer })
    const done = await next(e)
    // Not awaited: this hook must return even when the submit it starts never settles.
    if (watch) detach(watch.flush(e.agentId))
    return done
  })

  // A main loop's tool call carries the owner tasks that arrived during its turn; see TaskWatch.midTurn.
  on('tool.call', async ($, e, next) => {
    const w = watch
    w?.toolBegan(e.agentId, e)
    let result: ToolCallResult
    try {
      result = await next(e)
    } finally {
      w?.toolEnded(e.agentId)
    }
    w?.begun(tasksShown((result as { text?: unknown }).text), e.agentId)
    if (!w || e.agentId !== undefined) return result
    return withTaskContext(result, () => w.midTurn(e.agentId, next.signal))
  }).catch(($, e, next) => next(e)) // A hook that fails or overruns: next replays the tool's own result, untouched.

  // By the group, never by name: an engine that does not know session.stop (2.1.322) would refuse the whole module.
  on('session.*', async (_$, e, next) => {
    if (String(next.event) === 'session.stop') {
      const by = e as { source?: unknown; via?: unknown }
      watch?.stopPressed([by.source, by.via].filter((x) => typeof x === 'string').join(', '))
    }
    return next(e as never) as never
  })

  on('session.end', async ($, e, next) => {
    watch?.end(String(e.reason))
    return next(e)
  })
}
