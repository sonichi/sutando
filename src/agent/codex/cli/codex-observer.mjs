#!/usr/bin/env node
// Read-only observer of the Codex core: publishes its runtime observation record from the rollout
// file the core's process holds open. Args: --engine --tmux-socket --session [--workspace] [--seat].
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import crypto from 'node:crypto';
import { execFile } from 'node:child_process';
import { pathToFileURL } from 'node:url';

export const OBSERVER = 'codex-observer';
export const VERSION = '0.2.0';
const TICK_MS = 1000;
const DISCOVER_EVERY = 10;
const FLUSH_DELAY_MS = 250;
const HEARTBEAT_MS = 15000;
const RUN_TIMEOUT_MS = 5000;
export const TAIL_BYTES = 256 * 1024;
const TOOL_CALLS = new Set(['function_call', 'custom_tool_call', 'local_shell_call', 'web_search_call', 'mcp_tool_call']);
const TOOL_OUTPUTS = new Set(['function_call_output', 'custom_tool_call_output', 'local_shell_call_output', 'mcp_tool_call_output']);

export function newState() {
  return {phase: 'unknown', motion: 'unknown', condition: 'unknown', reason: null, seq: 0, changedAt: 0,
    conditionSince: null, lastSuccessAt: null, lastCompletedAt: null, turnSucceeded: false, activeTask: null, completedTask: null, failedTask: null};
}

export function errorReason(error) {
  const info = error?.codex_error_info;
  if (info === 'unauthorized') return 'needs-login';
  if (info === 'usage_limit_exceeded' || info === 'session_budget_exceeded') return 'quota-limit';
  return 'api-error';
}

// Evidence a model request completed: an item the model produced. token_count is not: Codex
// writes one from the session's running totals before returning a usage-limit failure.
function modelOutput(p) {
  return TOOL_CALLS.has(p.type) || p.type === 'reasoning' || (p.type === 'message' && p.role === 'assistant');
}

function epoch(ts, fallback) {
  const ms = Date.parse(ts);
  return Number.isFinite(ms) ? ms / 1000 : fallback;
}

// The user item has no turn_id: accept it only after the matching start/context pair.
// Only its exact digest survives; incomplete tails and extra inputs provide no receipt.
function taskChange(state, line) {
  const p = line?.payload || {};
  const at = epoch(line?.timestamp, null);
  const validId = (id) => typeof id === 'string' && id.length > 0 && id.length <= 128;
  const clear = {activeTask: null, completedTask: null, failedTask: null};
  if (line?.type === 'event_msg' && p.type === 'task_started') {
    return {...clear, activeTask: validId(p.turn_id) && at > 0
      ? {turnId: p.turn_id, startedAt: at, contextSeen: false} : null};
  }
  if (line?.type === 'turn_context') {
    if (!state.activeTask || p.turn_id !== state.activeTask.turnId) return clear;
    return {activeTask: {...state.activeTask, contextSeen: true}};
  }
  if (line?.type === 'response_item' && p.type === 'message' && p.role === 'user') {
    const active = state.activeTask;
    // Codex's own first message is not the prompt. Newer versions label each part and may write it after
    // turn_context; without labels only the known text, ahead of turn_context, counts.
    const kinds = p.internal_chat_message_metadata_passthrough?.content_item_kinds;
    const labelled = Array.isArray(kinds) && ['environments.environment_context',
      'agents_md.instructions,environments.environment_context'].includes(kinds.join());
    const startupContext = Array.isArray(kinds) ? labelled : !active?.contextSeen
      && Array.isArray(p.content) && p.content.length === 2 && p.content.every((part) => part?.type === 'input_text'
      && typeof part.text === 'string') && p.content[0].text.startsWith('# AGENTS.md instructions for ')
      && p.content[0].text.trimEnd().endsWith('</INSTRUCTIONS>')
      && p.content[1].text.startsWith('<environment_context>')
      && p.content[1].text.trimEnd().endsWith('</environment_context>');
    if (active && !active.promptSha256 && !active.startupContextSeen && startupContext && at >= active.startedAt) {
      return {activeTask: {...active, startupContextSeen: true}};
    }
    if (startupContext || !active?.contextSeen || active.promptSha256 || state.turnSucceeded || !(at >= active.startedAt)
        || p.content?.length !== 1 || p.content[0]?.type !== 'input_text'
        || typeof p.content[0].text !== 'string' || !p.content[0].text) return clear;
    return {completedTask: null, failedTask: null, activeTask: {...active, acceptedAt: at,
      promptSha256: crypto.createHash('sha256').update(p.content[0].text, 'utf8').digest('hex')}};
  }
  if (line?.type === 'event_msg' && p.type === 'turn_aborted') return clear;
  if (line?.type === 'event_msg' && p.type === 'task_complete') {
    const active = state.activeTask;
    if (p.error && active?.promptSha256 && p.turn_id === active.turnId && at >= active.acceptedAt) {
      return {...clear, failedTask: {turn_id: active.turnId, prompt_sha256: active.promptSha256,
        accepted_at: active.acceptedAt, completed_at: at,
        error_kind: p.error.codex_error_info === 'server_overloaded' ? 'server-overloaded' : errorReason(p.error)}};
    }
    if (p.error || !state.turnSucceeded || !active?.promptSha256
        || p.turn_id !== active.turnId || !(at >= active.acceptedAt)) return clear;
    return {activeTask: null, lastCompletedAt: at, completedTask: {prompt_sha256: active.promptSha256,
      accepted_at: active.acceptedAt, completed_at: at}};
  }
  return null;
}

// One rollout line -> change, or null. A failure is the error on the turn's completion; it
// stands until a model output proves a later request completed.
function healthChange(state, line) {
  const p = line?.payload || {};
  if (line?.type === 'event_msg') {
    if (p.type === 'task_started') {
      return {phase: 'requesting', motion: 'moving', turnSucceeded: false, ...(state.condition === 'abnormal' ? {} : {condition: 'unknown'})};
    }
    if (p.type === 'task_complete' && p.error) {
      return {phase: 'failed', motion: 'idle', condition: 'abnormal', reason: errorReason(p.error)};
    }
    if (p.type === 'task_complete') return {phase: 'idle', motion: 'idle'};
    if (p.type === 'turn_aborted') return {phase: 'idle', motion: 'idle'};
    return null;
  }
  if (line?.type !== 'response_item') return null;
  if (modelOutput(p)) {
    const phase = state.motion === 'moving' && TOOL_CALLS.has(p.type) ? {phase: 'tool'} : {};
    return {success: true, condition: 'healthy', reason: null, turnSucceeded: true, ...phase};
  }
  if (state.motion === 'moving' && TOOL_OUTPUTS.has(p.type)) return {phase: 'requesting'};
  return null;
}

export function lineChange(state, line) {
  const health = healthChange(state, line);
  const task = taskChange(state, line);
  return health || task ? {...health, ...task} : null;
}

// A Codex tool call as the tool vocabulary phase_line.rules_phase reads, or null for no tool call.
// The input never leaves this machine: phase_line takes the phase from it and stores no text.
const ASKS = {request_user_input_async: 'AskUserQuestion', send_message: 'SendMessage', followup_task: 'SendMessage',
  spawn_agent: 'Agent'};
function argsOf(p) {
  if (typeof p.arguments !== 'string') return {};
  try { const a = JSON.parse(p.arguments); return a && typeof a === 'object' && !Array.isArray(a) ? a : {}; } catch { return {}; }
}
export function toolStep(p) {
  if (!p || !TOOL_CALLS.has(p.type)) return null;
  if (p.type === 'web_search_call') return {tool: 'WebSearch', input: {}};
  if (p.type === 'mcp_tool_call') return {tool: `mcp__codex__${p.name || 'tool'}`, input: argsOf(p)};
  const name = p.name || '';
  if (name === 'apply_patch') return {tool: 'Edit', input: {}};
  if (name === 'sleep' || name === 'wait') return {tool: 'Monitor', input: {}};
  if (ASKS[name]) return {tool: ASKS[name], input: {}};
  const a = argsOf(p);
  const cmd = typeof p.input === 'string' ? p.input
    : Array.isArray(a.command) ? a.command.join(' ') : typeof a.command === 'string' ? a.command
    : typeof a.cmd === 'string' ? a.cmd : '';
  return {tool: 'Bash', input: {command: cmd}};
}

// The task a tool call opens: the last `tasks/task-….txt` its text names (never a result's path).
const TASK_PATH = /(?:^|[\/"'\s])tasks\/(task-[A-Za-z0-9_~.-]{1,120})\.txt/g;
export function taskTouched(p) {
  const text = typeof p?.input === 'string' ? p.input : typeof p?.arguments === 'string' ? p.arguments : '';
  let id = null;
  for (const m of text.matchAll(TASK_PATH)) id = m[1];
  return id;
}

// Applies a change at `at` (epoch s); true when the record changed.
export function apply(state, change, at) {
  if (!change) return false;
  let changed = false;
  if (change.success) { state.lastSuccessAt = at; changed = true; }
  if ('turnSucceeded' in change) state.turnSucceeded = change.turnSucceeded;
  for (const key of ['activeTask', 'completedTask', 'failedTask', 'lastCompletedAt']) {
    if (key in change) { state[key] = change[key]; changed = true; }
  }
  const was = {condition: state.condition, reason: state.reason};
  for (const key of ['phase', 'motion', 'condition', 'reason']) {
    if (change[key] !== undefined && change[key] !== state[key]) { state[key] = change[key]; state.changedAt = at; changed = true; }
  }
  if (state.condition !== 'abnormal') {
    state.reason = null;
    state.conditionSince = null;
  } else if (was.condition !== 'abnormal' || was.reason !== state.reason) {
    state.conditionSince = at;
  }
  if (changed) state.seq += 1;
  return changed;
}

export function buildRecord(state, ident, now) {
  return {
    ...(state.lastCompletedAt ? {last_completed_at: state.lastCompletedAt} : {}),
    ...(state.completedTask && ident.coreIncarnation
      ? {completed_task: {...state.completedTask, core_incarnation: ident.coreIncarnation}} : {}),
    ...(state.failedTask && state.phase === 'failed' && state.condition === 'abnormal' && ident.coreIncarnation
      ? {failed_task: {...state.failedTask, core_incarnation: ident.coreIncarnation}} : {}),
    ...(ident.coreIncarnation ? {core_incarnation: ident.coreIncarnation} : {}),
    schema: 1, observer: OBSERVER, observer_version: VERSION, observer_id: ident.observerId,
    observer_started_at: ident.startedAt, seat: ident.seat || 'core', session: ident.session, claude_session_id: null,
    seq: state.seq, changed_at: state.changedAt || ident.startedAt, condition_since: state.conditionSince,
    last_success_at: state.lastSuccessAt, heartbeat_at: now, phase: state.phase, motion: state.motion,
    condition: state.condition, reason: state.condition === 'abnormal' ? (state.reason || 'api-error') : null,
  };
}

// The core's own rollout among those its processes hold open: the one top-level thread. Subagents'
// rollouts name a parent; an unreadable one could be top-level, so it is as ambiguous as a second.
export function pickRollout(metas) {
  if (metas.some((m) => !m)) return null;
  const top = metas.filter((m) => !m.parent_thread_id && !m.agent_path && !m.subagent);
  return top.length === 1 ? top[0].path : null;
}

const threadKind = (meta) => ({parent_thread_id: meta.parent_thread_id || null, agent_path: meta.agent_path || null,
  subagent: Boolean(meta.source?.subagent)});

export function descendants(rootPid, psText) {
  const children = new Map();
  for (const row of psText.split('\n')) {
    const [pid, ppid] = row.trim().split(/\s+/).map(Number);
    if (pid && ppid) children.set(ppid, [...(children.get(ppid) || []), pid]);
  }
  const out = [rootPid];
  for (let i = 0; i < out.length; i++) out.push(...(children.get(out[i]) || []));
  return out;
}

export function rolloutPaths(lsofText) {
  return [...new Set(lsofText.split('\n').filter((l) => l.startsWith('n') && /\/rollout-[^/]*\.jsonl$/.test(l))
    .map((l) => l.slice(1)))];
}

export class Observer {
  constructor(opts, deps) {
    this.opts = opts;
    this.deps = deps;
    this.state = newState();
    this.target = null;
    this.offset = 0;
    this.rest = '';
    this.ticks = 0;
    this.gone = 0;
    this.misses = 0;
    this.ident = {observerId: crypto.randomBytes(8).toString('hex'), startedAt: deps.now(), session: opts.session,
      seat: opts.seat || 'core'};
    this.dirty = false;
    this.bound = [];
    this.steps = [];
    this.timer = null;
    this.inFlight = false;
    this.python = '';
    this.metas = new Map();
  }

  // false once the core session is gone, so the caller can stop. One failed probe proves
  // nothing: a session or a rollout counts as gone on the second miss in a row.
  async discover() {
    const panePid = await this.deps.panePid();
    if (!panePid) {
      if (++this.gone < 2) return true;
      this.select(null);
      return false;
    }
    this.gone = 0;
    const incarnation = this.deps.coreIncarnation ? await this.deps.coreIncarnation(panePid) : '';
    if (incarnation !== this.ident.coreIncarnation) {
      this.select(null);
      this.ident.coreIncarnation = incarnation;
    }
    const paths = await this.deps.openRollouts(panePid, incarnation);
    // Only the open files' classification is kept; an unreadable session_meta is retried.
    const kept = new Map();
    for (const p of paths) {
      let kind = this.metas.get(p);
      if (!kind) {
        const meta = await this.deps.readMeta(p);
        if (meta) kind = threadKind(meta);
      }
      if (kind) kept.set(p, kind);
    }
    this.metas = kept;
    const file = pickRollout(paths.map((p) => (kept.has(p) ? {...kept.get(p), path: p} : null)));
    if (file === null && this.target && ++this.misses < 2) return true;
    this.misses = 0;
    this.select(file);
    return true;
  }

  select(file) {
    if (file === this.target) return;
    this.target = file;
    // The writer refuses a lower seq from the same observer_id, so seq never goes back.
    this.state = {...newState(), seq: this.state.seq};
    this.rest = '';
    if (!file) return;
    const {text, size} = this.deps.readTail(file, TAIL_BYTES);
    this.offset = size;
    // A tail read can start mid-line; that fragment fails to parse and is skipped. History binds
    // the task the core is on but records no step: its steps happened before this observer.
    this.bound = [];
    this.steps = [];
    this.feed(text, true);
    this.markDirty();
  }

  follow() {
    if (!this.target) return;
    const chunk = this.deps.readFrom(this.target, this.offset);
    if (!chunk) return;
    this.offset += chunk.bytes;
    this.feed(chunk.text);
  }

  feed(text, history = false) {
    const lines = (this.rest + text).split('\n');
    this.rest = lines.pop();
    let changed = false;
    for (const raw of lines) {
      let line;
      try { line = JSON.parse(raw); } catch { continue; }
      changed = apply(this.state, lineChange(this.state, line), epoch(line.timestamp, this.deps.now())) || changed;
      if (line?.type !== 'response_item') continue;
      // As the Claude hook binds: the first touch of an OPEN task file, never a later mention.
      const touched = taskTouched(line.payload);
      if (touched && !this.bound.includes(touched) && this.deps.taskOpen(touched)) this.bound.push(touched);
      const step = toolStep(line.payload);
      const task = step && this.currentTask();
      if (step && task && !history) { this.steps.push({task, ...step}); changed = true; }
    }
    if (changed) this.markDirty();
  }

  // The newest bound task still open: a finished task's steps fall back to the one before it.
  currentTask() {
    for (let i = this.bound.length - 1; i >= 0; i--) {
      if (this.deps.taskOpen(this.bound[i])) return this.bound[i];
      this.bound.splice(i, 1);
    }
    return null;
  }

  async tick() {
    if (this.ticks++ % DISCOVER_EVERY === 0 && !(await this.discover())) return false;
    this.follow();
    return true;
  }

  markDirty() {
    this.dirty = true;
    if (this.timer || !this.target) return;
    this.timer = this.deps.after(FLUSH_DELAY_MS, () => { this.timer = null; this.flush(); });
  }

  heartbeat() {
    if (this.target) this.markDirty();
  }

  async flush() {
    if (this.inFlight || !this.target || !this.dirty) return;
    this.inFlight = true;
    this.dirty = false;
    try {
      this.python ||= await this.deps.resolvePython();
      if (!this.python) return;
      await this.deps.write(this.python, buildRecord(this.state, this.ident, this.deps.now()));
      const steps = this.steps.splice(0);
      if (steps.length && this.deps.steps) await this.deps.steps(this.python, steps);
    } catch {
      // The record is best effort; its lease lapses into "no opinion".
    } finally {
      this.inFlight = false;
      if (this.dirty) this.markDirty();
    }
  }
}

export function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 2) {
    const key = argv[i]?.replace(/^--/, '');
    if (!key || argv[i + 1] === undefined) throw new Error(`bad argument ${argv[i]}`);
    out[key] = argv[i + 1];
  }
  for (const key of ['engine', 'tmux-socket', 'session']) if (!out[key]) throw new Error(`missing --${key}`);
  // The seat the record is written for: the core, or a pool worker by its 32-hex id.
  const seat = out.seat || 'core';
  if (!/^(core|[0-9a-f]{32})$/.test(seat)) throw new Error('bad --seat');
  // The last two are given by a Windows launcher, where neither lsof nor a bare bash answers.
  return {engine: out.engine, tmuxSocket: out['tmux-socket'], session: out.session, workspace: out.workspace || '', seat,
    ...(out['codex-home'] ? {codexHome: out['codex-home']} : {}), ...(out.python ? {python: out.python} : {})};
}

// partialOk: exit 1 with output is a result (lsof exits 1 when one listed pid has gone).
// A timeout, signal or overflow is never one: its output may be cut short.
function run(file, args, input, partialOk = false) {
  return new Promise((resolve) => {
    const child = execFile(file, args, {timeout: RUN_TIMEOUT_MS, maxBuffer: 4 * 1024 * 1024}, (err, stdout) => {
      const partial = partialOk && err && err.code === 1 && !err.killed && !err.signal && stdout;
      resolve(err && !partial ? null : stdout);
    });
    if (input !== undefined) child.stdin.end(input);
  });
}

export async function lsofRollouts(pids) {
  return rolloutPaths((await run('lsof', ['-a', '-p', pids.join(','), '-Fn'], undefined, true)) || '');
}

// Epoch seconds of the start time in a `<pid>:<lstart, UTC>` incarnation; 0 when unreadable.
export function incarnationStart(incarnation) {
  const at = String(incarnation || '').indexOf(':');
  const ms = at < 0 ? NaN : Date.parse(`${incarnation.slice(at + 1)} UTC`);
  return Number.isFinite(ms) ? ms / 1000 : 0;
}

// Rollouts under <codexHome>/sessions/YYYY/MM/DD created at or after `since` (epoch s), oldest
// first. Day directories are named in local time: two days of slack cover any zone.
export function sessionRollouts(codexHome, since, io = fs) {
  const list = (dir, pattern) => {
    try { return io.readdirSync(dir).filter((name) => pattern.test(name)).sort(); } catch { return []; }
  };
  const root = path.join(codexHome, 'sessions');
  const found = [];
  for (const y of list(root, /^\d{4}$/)) {
    for (const m of list(path.join(root, y), /^\d{2}$/)) {
      for (const d of list(path.join(root, y, m), /^\d{2}$/)) {
        if (Date.UTC(Number(y), Number(m) - 1, Number(d) + 2) / 1000 < since) continue;
        const day = path.join(root, y, m, d);
        for (const name of list(day, /^rollout-.*\.jsonl$/)) {
          try {
            const born = io.statSync(path.join(day, name)).birthtimeMs / 1000;
            if (born >= since) found.push({path: path.join(day, name), born});
          } catch { /* gone between the listing and the stat */ }
        }
      }
    }
  }
  return found.sort((a, b) => a.born - b.born || (a.path < b.path ? -1 : 1)).map((f) => f.path);
}

const ASK_AT_ONCE = 20;
const ASK_AGAIN_MS = 60000;
const ASK_NEWER_TIMES = 3;

// Windows has no lsof, so the system is asked which program has each rollout open
// (src/windows_file_holders.py), and the seat's are those its own processes hold: a thread of another
// Codex in the same home and folder is never taken. `ask(incarnation, paths)` answers
// {files: [[holder, pid], ...]} or {error}; `say(why)` gets one line when there is no session to follow.
// A start time only narrows down what to ask about. Each file takes about a tenth of a second, so once
// the seat's one thread is found, only that file (once a minute, for a seat that goes back to an older
// thread) and newer ones (a few times) are asked about.
export function heldRollouts(codexHome, readMeta, ask, say, io = fs, clock = Date.now) {
  let seen = '', known = new Map(), found = '', said = '';
  const tell = (why) => { if (why !== said) { said = why; if (why) say(why); } };
  const due = (files) => files.filter((file, n) => {
    const was = known.get(file);
    if (!was) return true;
    if (was.kind?.exec) return false;
    if (was.holder === 'own' && !found) return true;  // after /new two are open until Codex closes the older one
    // Again after a while: a program that only reads the file can be named for a moment, and Codex can
    // open it a moment after it is there.
    if (clock() - was.asked <= ASK_AGAIN_MS) return false;
    return !found || file === found || (n > files.indexOf(found) && was.holder !== 'own' && was.times < ASK_NEWER_TIMES);
  });
  const learn = async (incarnation, files) => {
    for (let i = 0; i < files.length; i += ASK_AT_ONCE) {
      const paths = files.slice(i, i + ASK_AT_ONCE);
      const answer = await ask(incarnation, paths);
      if (!Array.isArray(answer?.files) || answer.files.length !== paths.length) return answer?.error || 'no answer';
      for (const [n, [holder, pid]] of answer.files.entries()) {
        const was = known.get(paths[n]);
        known.set(paths[n], {holder, pid, asked: clock(), times: (was?.times || 0) + 1, kind: was?.kind});
      }
    }
    return '';
  };
  return async (panePid, incarnation) => {
    const since = incarnationStart(incarnation);
    if (!since) return [];
    if (incarnation !== seen) [seen, known, found] = [incarnation, new Map(), ''];
    const files = sessionRollouts(codexHome, since, io);
    for (const file of known.keys()) if (!files.includes(file)) known.delete(file);
    const failed = await learn(incarnation, due(files));
    if (failed) {
      found = '';
      tell(`no session: Windows did not say which program has a session file open (${failed})`);
      return [];
    }
    const own = [];
    for (const file of files) {
      const was = known.get(file);
      if (was.holder !== 'own') continue;
      const meta = !was.kind && await readMeta(file);
      if (meta) was.kind = {...threadKind(meta), exec: meta.source === 'exec'};
      if (!was.kind?.exec) own.push(file);  // a `codex exec` the core runs is not its thread
    }
    const kinds = own.map((file) => known.get(file).kind);
    found = pickRollout(kinds.map((kind, n) => kind && {...kind, path: own[n]})) || '';
    const last = files.at(-1);
    if (found || !last) tell('');
    else if (kinds.some((kind) => !kind)) tell('no session yet: one this seat has open has no first line');
    else if (kinds.filter((kind) => !kind.subagent && !kind.parent_thread_id && !kind.agent_path).length > 1) {
      tell('no session yet: this seat has more than one open; after /new, Codex closes the older one within a minute or so');
    } else if (own.length || known.get(last).holder === 'own') tell('no session yet: this seat has only a side thread open');
    else if (known.get(last).holder === 'none') tell(`no session: no program has ${path.basename(last)} open`);
    else tell(`no session: ${path.basename(last)} is open in process ${known.get(last).pid}, not in this seat's`);
    return kinds.every(Boolean) ? own : [];
  };
}

// One fd, one size snapshot: the returned end is exactly where the bytes read stop, so a write
// landing during the read is picked up by the next follow, never skipped or read twice.
function readRange(io, file, startOf) {
  const fd = io.openSync(file, 'r');
  try {
    const size = io.fstatSync(fd).size;
    const start = Math.min(startOf(size), size);
    const buf = Buffer.alloc(size - start);
    const n = buf.length ? io.readSync(fd, buf, 0, buf.length, start) : 0;
    return {buf: buf.subarray(0, n), end: start + n};
  } finally {
    io.closeSync(fd);
  }
}

// session_meta carries the base instructions, so the first line can run to hundreds of KB.
function firstLine(file, limit = 4 * 1024 * 1024) {
  const fd = fs.openSync(file, 'r');
  try {
    const parts = [];
    const chunk = Buffer.alloc(256 * 1024);
    for (let pos = 0; pos < limit;) {
      const n = fs.readSync(fd, chunk, 0, chunk.length, pos);
      if (!n) break;
      const nl = chunk.subarray(0, n).indexOf(10);
      parts.push(Buffer.from(chunk.subarray(0, nl < 0 ? n : nl)));
      if (nl >= 0) break;
      pos += n;
    }
    return Buffer.concat(parts).toString('utf8');
  } finally {
    fs.closeSync(fd);
  }
}

export function fileDeps(opts, io = fs, platform = process.platform) {
  const deps = {
    now: () => Date.now() / 1000,
    after: (ms, fn) => setTimeout(fn, ms),
    panePid: async () => Number(((await run('tmux', ['-S', opts.tmuxSocket, 'list-panes', '-t', `=${opts.session}`,
      '-F', '#{pane_pid}'])) || '').split('\n')[0]) || 0,
    coreIncarnation: async (panePid) => {
      const started = await run('env', ['LC_ALL=C', 'TZ=UTC', 'ps', '-o', 'lstart=', '-p', String(panePid)]);
      return started?.trim() ? `${panePid}:${started.trim().replace(/\s+/g, ' ')}` : '';
    },
    openRollouts: async (panePid) => {
      return lsofRollouts(descendants(panePid, (await run('ps', ['-A', '-o', 'pid=,ppid='])) || ''));
    },
    readMeta: async (file) => {
      try {
        const first = JSON.parse(firstLine(file));
        return first.type === 'session_meta' ? first.payload : null;
      } catch { return null; }
    },
    readTail: (file, bytes) => {
      const {buf, end} = readRange(io, file, (size) => Math.max(0, size - bytes));
      return {text: buf.toString('utf8'), size: end};
    },
    readFrom: (file, offset) => {
      const {buf} = readRange(io, file, () => offset);
      return buf.length ? {text: buf.toString('utf8'), bytes: buf.length} : null;
    },
    resolvePython: async () => ((await run('bash', ['-c', '. "$1/scripts/python-binary.sh" && resolve_python "$1"', 'resolve', opts.engine])) || '').trim(),
    write: (python, record) => {
      const args = [path.join(opts.engine, 'src', 'runtime_observation.py'), 'write'];
      if (opts.workspace) args.push('--workspace', opts.workspace);
      return run(python, args, JSON.stringify(record));
    },
    // Open = its task file exists and no result does; without a workspace every task reads as open.
    taskOpen: (id) => !opts.workspace || (io.existsSync(path.join(opts.workspace, 'tasks', `${id}.txt`))
      && !io.existsSync(path.join(opts.workspace, 'results', `${id}.txt`))),
    steps: (python, steps) => {
      const args = [path.join(opts.engine, 'skills', 'agent-activity', 'scripts', 'phase_line.py'), 'steps'];
      if (opts.workspace) args.push('--workspace', opts.workspace);
      return run(python, args, JSON.stringify(steps));
    },
  };
  if (platform !== 'win32') return deps;
  // Windows: a pane pid is native, so ps cannot read it and there is no lsof; a bare `bash` can
  // be the WSL launcher, and a path it prints is not one node can open.
  let python = opts.python || '';
  const codexHome = opts.codexHome || process.env.CODEX_HOME || path.join(os.homedir(), '.codex');
  const resolvePython = async () => {
    python ||= ((await run(process.env.SUTANDO_BASH || 'bash', ['-c',
      '. "$1/scripts/python-binary.sh" && p="$(resolve_python "$1")" && [ -n "$p" ] && cygpath -m "$p"',
      'resolve', opts.engine])) || '').trim();
    return python;
  };
  return {
    ...deps,
    resolvePython,
    coreIncarnation: async (panePid) => {
      const py = await resolvePython();
      if (!py) return '';
      return ((await run(py, [path.join(opts.engine, 'src', 'process_incarnation.py'), String(panePid)])) || '').trim();
    },
    openRollouts: heldRollouts(codexHome, deps.readMeta, async (incarnation, paths) => {
      const py = await resolvePython();
      const said = py && await run(py, [path.join(opts.engine, 'src', 'windows_file_holders.py'), incarnation], JSON.stringify(paths));
      try { return JSON.parse(said); } catch { return null; }
    }, (why) => console.error(`codex-observer: ${why}`), io),
  };
}

// Runs ticks until the core is gone; a tick that throws is one bad read, not the end of the core.
export async function runLoop(observer, sleep) {
  for (;;) {
    let alive = true;
    try { alive = await observer.tick(); } catch { /* keep going */ }
    if (!alive) return;
    await sleep(TICK_MS);
  }
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const observer = new Observer(opts, fileDeps(opts));
  setInterval(() => observer.heartbeat(), HEARTBEAT_MS);
  await runLoop(observer, (ms) => new Promise((r) => setTimeout(r, ms)));
  process.exit(0);
}

// import.meta.url is the resolved path; argv[1] keeps a symlinked spelling such as /tmp.
export function isEntrypoint(argv1, moduleUrl) {
  try {
    return Boolean(argv1) && moduleUrl === pathToFileURL(fs.realpathSync(argv1)).href;
  } catch {
    return false;
  }
}

if (isEntrypoint(process.argv[1], import.meta.url)) main();
