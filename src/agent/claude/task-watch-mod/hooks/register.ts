// The task-watch Mod: runs the session's task watcher, starts a turn with each task it announces, and names owner
// tasks that arrive mid-turn after the next tool result.

import type { EngineInterface, Register, ToolCallResult } from 'claude-code'
import { MIN_CLAUDE_VERSION } from './version'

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
/** How long one submit may stay unsettled before its announcement is taken back and sent again. */
export const SUBMIT_TIMEOUT_MS = 30_000
/** How long after a submit resolves a main turn may take to start before the submit counts as not delivered. */
export const TURN_START_WAIT_MS = 15_000
const RESEND_MAX_MS = 60_000
// task_disposition.py is asked about each held task right before a submit: this long per answer, this many at once.
const DISPOSITION_TIMEOUT_MS = 10_000
const DISPOSITION_AT_ONCE = 4
const DISPOSITIONS = ['pending', 'claimed', 'answered', 'archived', 'missing']
// The engine's own refusal after the person pressed Stop, as a `{ drop }` reason. Claude Code 2.1.322 words
// it "the session was stopped and nobody has sent input since"; its types say "a Stop stands".
const STOP_DROP_RE = /\bstop/i
// The prompt.submit origins that are a person's own input; only these are known to end a standing Stop.
const PERSON_ORIGINS = new Set(['composer', 'bridge', 'sdk'])
// Turns the engine injects itself (a session cron, a background task's notice, a plugin's submit): never the person.
const MACHINE_ORIGINS = new Set(['scheduled-trigger', 'task-notification', 'plugin'])
/** How long a Stop may hold tasks before the owner is told, once per hold. */
export const HOLD_NOTICE_MS = 300_000
const HOLD_RECHECK_MS = 60_000
// After a release whose outcome is unknown, how long to wait for its turn before trying the next one.
export const RELEASE_SETTLE_MS = 60_000
const RELEASE_SETTLE_POLL_MS = 1_000
// tmux-send-line.sh exits after which nothing was typed. 9 typed the line but withheld Enter (RELEASE_LEFT);
// 0 is sent; anything else (125 may have applied, 1 a shell error, a signal, no answer) is unknown.
const RELEASE_REFUSED = new Set(['2', '3', '4', '5', '6', '7', '8', '75', '124'])
const RELEASE_LEFT = '9'
// Types one line into this session's own tmux pane ($TMUX_PANE, never the session's selected one) through the
// one guarded sender. $1 the sender, $2 the line. Always exits 0 and prints `rc=<exit>`; rc=3 when no pane is known.
const PANE_SEND_SH = 'sock="${TMUX%%,*}"; t="$(command -v tmux)"; s=""; [ -n "$sock" ] && [ -n "${TMUX_PANE:-}" ] && [ -n "$t" ] && s="$("$t" -S "$sock" display-message -p -t "$TMUX_PANE" \'#{session_name}\' 2>/dev/null)"; [ -n "$s" ] || { echo "rc=3"; exit 0; }; bash "$1" "$s" "$2" --socket "$sock" --pane "$TMUX_PANE" --refuse-if-pending; echo "rc=$?"'
// $1 python, $2 result_publish.py, $3 the result file, $4 its body (read on stdin). Always exits 0 and prints
// `rc=<publisher's exit>`, so a missing line means the run itself failed and its outcome is unknown.
// Each argument's mtime in epoch ms, one per line; an unreadable file prints an empty line.
const MTIMES_PY = 'import os, sys\nfor p in sys.argv[1:]:\n    try: print(int(os.stat(p).st_mtime * 1000))\n    except OSError: print()'
const PUBLISH_SH = 'printf \'%s\\n\' "$4" | "$1" "$2" "$3"; echo "rc=$?"'
// result_publish.py's exit when the file was renamed into place but its directory sync failed: it is visible.
const PUBLISHED_UNCONFIRMED = 3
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
  const r = root.replace(/\/+$/, '')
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
 */
export function withoutHandled(text: string, handled: ReadonlySet<string>): string | null {
  const tasks = text.split('\n').filter((l) => TASK_RE.test(l))
  const kept = tasks.filter((l) => !handled.has(TASK_RE.exec(l)?.[1] ?? ''))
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

/** The line the model reads after a tool result when owner tasks arrived during its turn. */
export function midTurnNotice(names: readonly string[]): string {
  return [
    'New task(s) arrived while you were working (task-watch):',
    ...names.map((n) => `TASK_FILE: ${n}`),
    'Read each one. If it is quick, handle it fully now; otherwise say what you will do and when, then resume your current work.',
  ].join('\n')
}

/** One hold's owner notice: its result name, fixed at the first try. */
interface Notice {
  name: string | null
}

/** The owner's one message about tasks held behind a Stop: what is wrong and the one step that fixes it. */
export function holdNotice(n: number): string {
  return [
    `${n} new message${n === 1 ? ' is' : 's are'} waiting for me: my core session was stopped at its terminal (Esc or Stop),`,
    'and it takes no new work until someone types there.',
    'To fix it, type anything (for example "go on") into my core terminal, or send "go on" in our DM;',
    'the waiting messages then go out in order.',
  ].join(' ')
}

/** The line typed into the core's own terminal for the owner's release from their DM: the person's input, by proxy. */
export function releaseLine(name: string): string {
  return `(task-watch) The owner released the Stop from their DM (${name}); the held messages follow in order.`
}

/** The owner's DM line when their "go on" could not be typed into the core terminal; `rc` is the sender's exit. */
/** The owner's DM line when the terminal's answer to their "go on" was unclear and no turn started in the window. */
export function releaseUnclearNotice(): string {
  return 'Your "go on" may not have reached my terminal. If I\'m still stopped, send "go on" again.'
}

export function releaseFailedNotice(rc: string | null): string {
  if (rc === RELEASE_LEFT) return 'Your "go on" left a line in my terminal without sending it; type Enter there or clear it, then send "go on" again.'
  const why = rc === '5' ? 'something is already typed in my terminal\'s input box'
    : rc === '3' ? 'I could not find my terminal'
    : `my terminal did not take it (${rc === null ? 'no answer' : `exit ${rc}`})`
  return `Your "go on" couldn't release my Stop (${why}). Type in my terminal, or send "go on" again.`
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
 * QUEUE line that follows it. Every other line is returned to the caller to log and is never submitted.
 */
export class Announcements {
  private open: string | null = null
  private ready: string[] = []
  feed(line: string): 'task' | 'queue' | 'other' {
    if (isTaskLine(line)) {
      this.close()
      this.open = line
      return 'task'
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
  private probing = false
  private bounced = false
  private stillNoted = false
  // Held tasks already asked whether they release the Stop, and whether a release is being typed now.
  private releaseAsked = new Set<string>()
  private releasing = false
  // Held owner releases not yet typed, in arrival order; and whether a check was asked for while one ran.
  private releaseQueue: string[] = []
  private releaseRecheck = false
  // After a release with an unknown outcome: releases held back from typing, the hold and engine-refusal count it
  // began at, and when its settle window ended (only a "go on" whose file is newer than that may then be tried).
  private releaseParked: string[] = []
  private releaseGuard: { hold: number; refusals: number } | null = null
  private releaseExpiredAt: number | null = null
  private stopRefusals = 0
  constructor(private host: Host, private repo: string, private submitTimeoutMs = SUBMIT_TIMEOUT_MS, private turnStartWaitMs = TURN_START_WAIT_MS, private holdNoticeMs = HOLD_NOTICE_MS) {}

  /** A main-loop prompt.submit: where it came from (`origin.kind`), for the turn it starts or joins. */
  promptSubmitted(origin: string | undefined): void {
    this.origin = origin
    if (this.paused && origin !== undefined && PERSON_ORIGINS.has(origin)) this.personSpoke = true
  }

  // turn.start and turn.complete also fire for each subagent's loop, with its `agentId`; only the main
  // loop's (no `agentId`) say whether the session is idle, so a subagent's are ignored in all three calls.
  turnStart(agentId?: string, text = ''): void {
    if (agentId !== undefined) return
    if (this.paused) this.lift(this.origin)
    this.origin = undefined
    this.turnRunning = true
    this.turnText = text
    this.mainTurns++
    this.starts.push(text)
    for (const wake of this.startWaiters.splice(0)) wake()
  }

  turnIdle(agentId?: string): void {
    if (agentId !== undefined) return
    this.turnRunning = false
    if (this.paused && this.personSpoke) this.lift('composer')
    this.requeueNoticed()
    for (const wake of this.idleWaiters.splice(0)) wake()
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
    this.showWaiting()
    if (this.holdOn) return
    this.holdOn = true
    detach(this.watchHold(++this.holdId))
  }

  // A held owner's-DM "go on" (task_watch_owner.py --stop-release) is typed into this session's terminal: the
  // turn it starts ends the Stop through lift, as a keystroke does, and every held task then goes out in order.
  private async checkRelease(): Promise<void> {
    const py = this.py
    const ws = this.ws
    const inbox = this.inbox
    if (!py || !ws || !inbox) return
    if (this.releasing) return void (this.releaseRecheck = true)
    this.releasing = true
    try {
      // Each release is typed at most once; a refused one leaves the rest, and anything that arrived meanwhile, to try.
      for (;;) {
        this.releaseRecheck = false
        if (!this.paused || this.stopped) return void this.clearReleaseGuard()
        const guard = this.releaseGuard
        if (guard && guard.hold !== this.holdId) this.clearReleaseGuard()
        else if (guard && this.stopRefusals > guard.refusals) {
          // The engine refused input after that send, so the Stop still stands: the held-back releases may go.
          this.note('the engine still refuses input: the release did not land; trying the held-back releases')
          this.releaseQueue = [...this.releaseParked, ...this.releaseQueue]
          this.releaseParked = []
          this.clearReleaseGuard()
        }
        const held = this.ann.names()
        for (const n of [...this.releaseAsked]) if (!held.includes(n)) this.releaseAsked.delete(n)
        this.releaseQueue = this.releaseQueue.filter((n) => held.includes(n))
        this.releaseParked = this.releaseParked.filter((n) => held.includes(n))
        const fresh = held.filter((n) => !this.releaseAsked.has(n) && !this.releaseQueue.includes(n) && !this.releaseParked.includes(n))
        if (fresh.length) {
          const paths = fresh.map((n) => (n.startsWith('/') ? n : `${inbox}/${n}`))
          const out = await this.host.run([py, `${this.repo}/src/task_watch_owner.py`, '--stop-release', '--workspace', ws, '--', ...paths])
          const lines = (out ?? '').split('\n')
          const releases = fresh.filter((n, i) => lines[i]?.trim() === 'release')
          for (const n of fresh) if (!releases.includes(n)) this.releaseAsked.add(n)
          const fromNow = this.releaseGuard ? await this.arrivedAfter(releases.map((n) => paths[fresh.indexOf(n)]), this.releaseExpiredAt) : releases.map(() => true)
          releases.forEach((n, i) => (fromNow[i] ? this.releaseQueue : this.releaseParked).push(n))
          continue
        }
        const name = this.releaseQueue.shift()
        if (!name) {
          if (this.releaseRecheck) continue
          return
        }
        this.releaseAsked.add(name)
        const outcome = await this.typeRelease(name)
        if (outcome === 'refused') continue
        if (outcome === 'left') {
          // The line waits in the input box, where the guard refuses any other: only a "go on" written after now is
          // tried, and an engine refusal does not lift this.
          this.releaseParked.push(...this.releaseQueue)
          this.releaseQueue = []
          this.releaseGuard = { hold: this.holdId, refusals: Number.POSITIVE_INFINITY }
          this.releaseExpiredAt = await this.host.now()
          continue
        }
        // Sent or unknown: its turn may yet start. Nothing more is typed until a turn ends the Stop, the engine shows
        // it still stands, or the window ends; then only a "go on" that arrives after the window is tried.
        this.releaseParked.push(...this.releaseQueue)
        this.releaseQueue = []
        this.releaseExpiredAt = null
        this.releaseGuard = { hold: this.holdId, refusals: this.stopRefusals }
        const settled = await this.settleRelease(this.releaseGuard)
        if (settled === 'ended') return void this.clearReleaseGuard()
        if (settled === 'expired') {
          this.releaseExpiredAt = await this.host.now()
          await this.tellRelease(releaseUnclearNotice())
        }
      }
    } finally {
      this.releasing = false
    }
  }

  private clearReleaseGuard(): void {
    this.releaseGuard = null
    this.releaseExpiredAt = null
    if (!this.paused || this.stopped) this.releaseParked = []
  }

  /** For each task file, whether it was written after `since`; before the window ends, or unreadable, it was not. */
  private async arrivedAfter(paths: string[], since: number | null): Promise<boolean[]> {
    const py = this.py
    if (since === null || !py || !paths.length) return paths.map(() => false)
    const lines = ((await this.host.run([py, '-c', MTIMES_PY, ...paths])) ?? '').split('\n')
    return paths.map((_, i) => {
      const ms = Number(lines[i]?.trim() || NaN)
      return Number.isFinite(ms) && ms > since
    })
  }

  /** Types one owner release into this session's own pane. Only a definite refusal is told to the owner here. */
  private async typeRelease(name: string): Promise<'sent' | 'refused' | 'left' | 'unknown'> {
    this.note(`the owner asked to release the Stop from their DM (${name}): typing it into the core terminal`)
    const sent = await this.host.run(['bash', '-c', PANE_SEND_SH, 'bash', `${this.repo}/scripts/tmux-send-line.sh`, releaseLine(name)])
    const rc = sent === null ? null : /(?:^|\n)rc=(\d+)\s*$/.exec(sent)?.[1] ?? null
    const what = rc === null ? 'no answer' : `exit ${rc}`
    if (rc === '0') {
      this.note(`typed the owner's release into the core terminal; the Stop ends when its turn starts`)
      return 'sent'
    }
    if (rc === RELEASE_LEFT) {
      this.note(`the owner's release was typed into the core terminal but not sent (exit 9); the Stop still stands, nothing more is typed`)
      await this.host.log(`the owner's release from their DM was left unsent in the core terminal's input box (exit 9); the Stop still stands`)
      await this.tellRelease(releaseFailedNotice(rc))
      return 'left'
    }
    if (rc === null || !RELEASE_REFUSED.has(rc)) {
      this.note(`the owner's release may or may not have reached the core terminal (${what}); waiting for its turn before anything else is typed`)
      await this.host.log(`the owner's release from their DM has an unknown outcome (${what}); not typing another until its turn starts or ${RELEASE_SETTLE_MS / 1000} s pass`)
      return 'unknown'
    }
    this.note(`could not type the owner's release into the core terminal (${what}); the Stop still stands`)
    await this.host.log(`could not type the owner's release from their DM into the core terminal (${what}); the Stop still stands`)
    await this.tellRelease(releaseFailedNotice(rc))
    return 'refused'
  }

  /**
   * After an unknown outcome, until RELEASE_SETTLE_MS pass: `ended` when that hold ends (a person's or the release's
   * turn; a machine turn never ends it) or the watch stops, `confirmed` when the engine refuses input again.
   */
  private async settleRelease(guard: { hold: number; refusals: number }): Promise<'ended' | 'confirmed' | 'expired'> {
    const until = (await this.host.now()) + RELEASE_SETTLE_MS
    while ((await this.host.now()) < until) {
      await this.host.sleep(RELEASE_SETTLE_POLL_MS)
      if (this.stopped || !this.paused || this.holdId !== guard.hold) return 'ended'
      if (this.stopRefusals > guard.refusals) return 'confirmed'
    }
    return 'expired'
  }

  private async tellRelease(text: string): Promise<void> {
    const told = await this.publishToOwner(text)
    this.note(told === '0' || told === String(PUBLISHED_UNCONFIRMED) ? 'told the owner about their release' : `could not tell the owner about their release (${told === null ? 'no answer' : `exit ${told}`})`)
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

  /** A fresh proactive result name for an owner notice, or null when none could be made. */
  private async noticeName(py: string): Promise<string | null> {
    const ts = Math.floor(await this.host.now())
    const worker = (await this.host.run(['printenv', 'SUTANDO_WORKER_ID']))?.trim() ?? ''
    const channel = worker ? WORKER_LANE_CHANNEL : ''
    const name = (await this.host.run([py, '-c', NOTICE_NAME_PY, `${this.repo}/src`, String(ts), channel, worker]))?.trim()
    return !name || name.includes('/') || !name.endsWith('.txt') ? null : name
  }

  /** One owner notice, published once and never retried; answers the publisher's exit, or null when unknown. */
  private async publishToOwner(text: string): Promise<string | null> {
    const py = this.py
    const ws = this.ws
    if (!py || !ws) return null
    const name = await this.noticeName(py)
    if (!name) return null
    const out = await this.host.run(['bash', '-c', PUBLISH_SH, 'bash', py, `${this.repo}/src/result_publish.py`, `${ws.replace(/\/+$/, '')}/results/${name}`, text])
    return out === null ? null : /(?:^|\n)rc=(\d+)\s*$/.exec(out)?.[1] ?? null
  }

  /** Whether hold `hold` still stands: the watch runs, no other hold replaced it, and no input ended it. */
  private holding(hold: number): boolean {
    return !this.stopped && hold === this.holdId && this.holdOn
  }

  /**
   * One owner notice per hold, under one name chosen at the first try, so a retry can never make a second one.
   * True when it is out, its outcome is unknown, or the hold ended; false (a definite non-publish) to try again.
   */
  private async tellOwner(hold: number, notice: Notice): Promise<boolean> {
    const py = this.py
    const ws = this.ws
    if (!py || !ws) return false
    const results = `${ws.replace(/\/+$/, '')}/results`
    if (!notice.name) {
      const name = await this.noticeName(py)
      if (!name) return false
      notice.name = name
    }
    // Checked after the last await: input that ended the hold meanwhile means no notice, and the count is current.
    if (!this.holding(hold)) return true
    const n = this.ann.count()
    if (!n) return false
    const out = await this.host.run(['bash', '-c', PUBLISH_SH, 'bash', py, `${this.repo}/src/result_publish.py`, `${results}/${notice.name}`, holdNotice(n)])
    const rc = out === null ? null : /(?:^|\n)rc=(\d+)\s*$/.exec(out)?.[1] ?? null
    if (rc === '0' || rc === String(PUBLISHED_UNCONFIRMED)) {
      this.note(`told the owner: ${n} task(s) held behind a Stop${rc === '0' ? '' : ' (published, its directory sync unconfirmed)'}`)
      return true
    }
    // Only 1 and 2 are a definite non-publish. No rc line, a signal (>= 128) or any other exit may follow the
    // rename, and a bridge may already have delivered and removed it: no retry for this hold.
    if (rc !== '1' && rc !== '2') {
      this.note('the owner notice about the held task(s) may or may not have gone out (outcome unknown); not retried for this hold')
      await this.host.log('the owner notice about tasks held behind a Stop has an unknown outcome; not retrying it for this hold')
      return true
    }
    this.note(`could not tell the owner about the held task(s) (exit ${rc}); trying again in a minute`)
    await this.host.log('could not publish the owner notice about tasks held behind a Stop; retrying')
    return false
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
   * missing) means there is nothing to announce. A check that fails, times out or prints anything else keeps
   * its task, which is announced as before; once a whole round of checks fails the rest are not asked.
   */
  private async stillPending(text: string): Promise<string | null> {
    const py = this.py
    const ws = this.ws
    if (!py || !ws) return text
    const names = taskNames(text)
    const handled = new Set<string>()
    let failed = 0
    for (let i = 0; i < names.length; i += DISPOSITION_AT_ONCE) {
      const round = names.slice(i, i + DISPOSITION_AT_ONCE)
      const words = await Promise.all(round.map(async (name) => {
        try {
          return ((await this.host.run([py, `${this.repo}/src/task_disposition.py`, '--workspace', ws, '--', name], DISPOSITION_TIMEOUT_MS)) ?? '').trim()
        } catch {
          return ''
        }
      }))
      let roundFailed = 0
      words.forEach((word, at) => {
        if (!DISPOSITIONS.includes(word)) {
          roundFailed++
          this.note(`task_disposition gave no answer for ${round[at]}; announced anyway`)
        } else if (word !== 'pending') {
          handled.add(round[at])
          this.note(`not announced: ${round[at]} is ${word}`)
        }
      })
      failed += roundFailed
      if (roundFailed === round.length && i + DISPOSITION_AT_ONCE < names.length) {
        this.note(`task_disposition is not answering; the other ${names.length - i - round.length} task(s) are announced unchecked`)
        break
      }
    }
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
    if (agentId !== undefined || this.stopped || !this.ann.count()) return null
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
    this.lastMidNote = ''
    this.note(`delivered mid-turn via tool result: ${named.join(' ')}`)
    this.refreshWaiting()
    return midTurnNotice(named)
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
   * Submits what is ready, one message at a time, in order. A submit that throws, or that has not settled
   * within the timeout, keeps its text: it goes back to the front after a wait and is sent again. A timed-out
   * submit that settles during that wait did deliver, and is not sent again; one that settles later than that
   * delivers its text a second time, which is the price of never losing one.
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
        const text = await this.stillPending(held)
        if (this.stopped) return
        if (text === null) {
          this.nothingLeft()
          continue
        }
        if (this.turnRunning || this.paused) {
          // A main turn began, or a Stop landed, during the check: back in front, checked again at the next flush.
          this.ann.unshift(text)
          this.showWaiting()
          continue
        }
        if (text !== held) this.showWaiting(taskNames(text).length)
        const id = ++this.submits
        let timedOut = false
        let landedLate = false
        this.starts = []
        this.note(`submit #${id} start: ${text.replace(/\n/g, ' | ')}`)
        const settled = (async () => this.host.submit(text))().then(
          (drop) => {
            const dropped = typeof drop === 'string' ? drop : null
            if (timedOut && dropped === null) {
              landedLate = true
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
        if (result && result.error === null) {
          timeouts = 0
          let why = `the engine did not take it (${result.dropped})`
          if (result.dropped !== null && STOP_DROP_RE.test(result.dropped)) {
            if (this.probing) this.bounced = true
            this.probing = false
            this.stopRefusals++
            this.stopStands(`the engine refused submit #${id}: ${result.dropped}`)
          }
          if (result.dropped === null) {
            this.note(`submit #${id} ok`)
            const seen = await this.turnStarted(text)
            if (this.stopped) return
            if (seen === 'ours' || (seen === 'other' && this.doubted === text)) {
              this.started()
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
            detach(this.checkRelease())
            continue
          }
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
        let wait = RETRY_SUBMIT_MS
        if (result) {
          this.note(`submit #${id} failed (${result.error}); kept, retrying in ${wait / 1000}s`)
          await this.host.log(`could not start a turn (${result.error}); retrying`)
        } else {
          timedOut = true
          wait = backoffMs(++timeouts)
          this.note(`submit #${id} timeout after ${this.submitTimeoutMs}ms; kept, retrying in ${wait / 1000}s`)
          await this.host.log(`a turn did not start within ${this.submitTimeoutMs / 1000}s (submit #${id}); retrying in ${wait / 1000}s`)
        }
        await this.host.sleep(wait)
        if (landedLate) {
          timeouts = 0
          this.note(`submit #${id} is not sent again: it was delivered late`)
          continue
        }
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
        detach(this.checkRelease())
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
    watch?.turnIdle(e.agentId)
    const done = await next(e)
    // Not awaited: this hook must return even when the submit it starts never settles.
    if (watch) detach(watch.flush(e.agentId))
    return done
  })

  // A main loop's tool call carries the owner tasks that arrived during its turn; see TaskWatch.midTurn.
  on('tool.call', async ($, e, next) => {
    const result = await next(e)
    const w = watch
    if (!w || e.agentId !== undefined) return result
    return withTaskContext(result, () => w.midTurn(e.agentId, next.signal))
  }).catch(($, e, next) => next(e)) // A hook that fails or overruns: next replays the tool's own result, untouched.

  // session.stop is not hooked here: on an engine without that event (2.1.322 has none) naming it stops this
  // whole module loading. The hold starts from the `{ drop }` a refused submit answers with; see stopStands.

  on('session.end', async ($, e, next) => {
    watch?.end(String(e.reason))
    return next(e)
  })
}
