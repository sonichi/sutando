// Voice usage is metered only while a real client is attached AND the Gemini upstream is ACTIVE.
//
// Drives bodhi's real SessionManager/EventBus (the same `session.stateChange` events the voice
// agent sees), the real SessionRecorder with its default voice ticker, and the real collector
// map, under fake timers: every POSTed payload is mapped to the `voice.seconds` records billing reads.
import { test, before, beforeEach, afterEach, mock } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { EventBus, HooksManager, SessionManager } from 'bodhi-realtime-agent';
import { mapRealtime, type RawRealtimeUsage } from '../src/observability/realtime-map.js';
import type { UsageRecord } from '../src/observability/usage.js';

type Runtime = typeof import('../src/live-agent-runtime.js');
let runtime: Runtime;

before(async () => {
	process.env.SUTANDO_CONVERSATION_DB = join(mkdtempSync(join(tmpdir(), 'sutando-voice-meter-')), 'test.sqlite');
	// After the env is set: conversation-store reads its DB path at module init.
	runtime = await import('../src/live-agent-runtime.js');
});

const T0 = 1_800_000_000_000;
const TICK = 30_000;
const MODEL = 'gemini-live-test';
const realFetch = globalThis.fetch;
let posted: RawRealtimeUsage[];

beforeEach(() => {
	posted = [];
	process.env.SUTANDO_OBS_ENDPOINT = 'http://collector.test';
	globalThis.fetch = (async (_url: unknown, init?: { body?: string }) => {
		posted.push(JSON.parse(String(init?.body)));
		return new Response('{}');
	}) as typeof fetch;
	mock.timers.enable({ apis: ['setInterval', 'Date'], now: T0 });
});

afterEach(() => {
	mock.timers.reset();
	globalThis.fetch = realFetch;
	delete process.env.SUTANDO_OBS_ENDPOINT;
});

function voiceSeconds(): UsageRecord[] {
	return posted
		.flatMap((p) => mapRealtime(p, { node: 'test', receivedAt: T0 / 1000 }).usage)
		.filter((u) => u.meter === 'voice.seconds');
}

/** A voice session as the gate sees it: bodhi's state machine plus the attached-client flag. */
function harness(sessionId: string) {
	const eventBus = new EventBus();
	const sessionManager = new SessionManager({ sessionId, userId: 'user', initialAgent: 'main' } as never, eventBus, new HooksManager());
	let attached = false;
	const session = { eventBus, sessionManager, get clientConnected() { return attached; } };
	const recorder = runtime.createSessionRecorder('voice', sessionId);
	const sync = runtime.bindVoiceUsageMeter(recorder, MODEL, session);
	return {
		recorder,
		to: (state: Parameters<SessionManager['transitionTo']>[0]) => sessionManager.transitionTo(state),
		attach: () => { attached = true; sync(); },
		detach: () => { attached = false; sync(); },
		advance,
	};
}

/** Mock tick() runs an interval at most once per call and with the end time as now: step it. */
function advance(ms: number): void {
	for (let left = ms; left > 0; left -= 1_000) mock.timers.tick(Math.min(1_000, left));
}

test('(a) boot with no client, past the idle park: zero voice.seconds records', () => {
	const h = harness('sess-boot');
	h.to('CONNECTING');
	h.to('ACTIVE'); // session.start() dials with nobody attached
	h.advance(60_000);
	h.to('UPSTREAM_LOST'); // idle park
	h.advance(10 * 60_000);
	assert.deepEqual(voiceSeconds(), [], 'no voice usage may be recorded while no client is attached');
	h.recorder.flush();
	assert.deepEqual(voiceSeconds(), [], 'shutdown flush has no bucket to emit');
});

test('(b) client attached with the upstream ACTIVE: a voice.seconds bucket every tick', () => {
	const h = harness('sess-live');
	h.to('CONNECTING');
	h.to('ACTIVE');
	h.advance(5_000); // unattached time before the client arrives is not billed
	h.attach();
	h.advance(3 * TICK);
	const recs = voiceSeconds();
	assert.deepEqual(recs.map((r) => r.quantity), [30, 30, 30]);
	assert.deepEqual(recs.map((r) => r.usage_id), [0, 1, 2].map((i) => `voice.seconds:sess-live:b${T0 + 5_000 + i * TICK}`));
});

test('a sub-second resumption blip: the restarted bucket keeps its own usage_id', () => {
	// The receiver dedups on usage_id: a bucket sharing the previous one's id would be dropped.
	const h = harness('sess-blip');
	h.to('CONNECTING');
	h.to('ACTIVE');
	h.attach();
	h.advance(600);
	h.to('RECONNECTING');
	h.advance(200);
	h.to('ACTIVE');
	h.advance(TICK);
	const recs = voiceSeconds();
	assert.deepEqual(recs.map((r) => r.quantity), [1, 30]);
	assert.equal(new Set(recs.map((r) => r.usage_id)).size, 2, `colliding ids: ${recs.map((r) => r.usage_id).join(', ')}`);
});

test('(c) upstream lost or parked while metering: records stop', () => {
	const h = harness('sess-lost');
	h.to('CONNECTING');
	h.to('ACTIVE');
	h.attach();
	h.advance(45_000);
	h.to('UPSTREAM_LOST'); // closes the bucket in progress
	assert.deepEqual(voiceSeconds().map((r) => r.quantity), [30, 15]);
	h.advance(10 * 60_000);
	h.to('RECONNECTING'); // a redial still in flight is not a connected upstream
	h.advance(5 * 60_000);
	h.to('UPSTREAM_LOST');
	h.advance(10 * 60_000);
	assert.deepEqual(voiceSeconds().map((r) => r.quantity), [30, 15], 'nothing metered while the upstream is down');
});

test('(d) client re-attaches after a park: metering resumes, no second counted twice', () => {
	const h = harness('sess-reattach');
	h.to('CONNECTING');
	h.to('ACTIVE');
	const windows: Array<[number, number]> = [];
	let start = Date.now();
	h.attach();
	h.advance(40_000);
	h.detach();
	windows.push([start, Date.now()]);
	h.recorder.flush(); // the voice agent records the session on detach
	h.advance(60_000);
	h.to('UPSTREAM_LOST'); // idle park
	h.advance(5 * 60_000);
	h.attach(); // parked: not metered until the redial lands
	h.to('RECONNECTING');
	h.advance(2_000);
	h.to('ACTIVE');
	start = Date.now();
	h.advance(65_000);
	h.to('RECONNECTING'); // a resumption blip closes the bucket
	windows.push([start, Date.now()]);
	h.advance(1_500);
	h.to('ACTIVE');
	start = Date.now();
	h.advance(20_000);
	h.detach();
	windows.push([start, Date.now()]);
	h.recorder.flush();
	h.advance(10 * 60_000);

	const recs = voiceSeconds();
	const meteredMs = windows.reduce((s, [a, b]) => s + (b - a), 0);
	assert.equal(recs.reduce((s, r) => s + r.quantity, 0), meteredMs / 1000, 'billed seconds equal attached-and-ACTIVE seconds');
	assert.equal(new Set(recs.map((r) => r.usage_id)).size, recs.length, 'every bucket has its own usage_id');
	const spans = posted.map((p) => [p.bucketStartMs!, p.bucketStartMs! + p.durationMs] as const).sort((x, y) => x[0] - y[0]);
	for (let i = 1; i < spans.length; i++) assert.ok(spans[i][0] >= spans[i - 1][1], `bucket ${i} overlaps the one before it`);
	for (const [a, b] of spans) assert.ok(windows.some(([wa, wb]) => a >= wa && b <= wb), `bucket [${a}, ${b}] lies outside every metered window`);
});

test('a CLOSED session stops the ticker before onSessionEnd flushes, and flush emits nothing more', () => {
	const h = harness('sess-closed');
	h.to('CONNECTING');
	h.to('ACTIVE');
	h.attach();
	h.advance(TICK + 10_000);
	h.to('CLOSED');
	h.recorder.flush();
	h.advance(5 * 60_000);
	assert.deepEqual(voiceSeconds().map((r) => r.quantity), [30, 10]);
});

/** Attach, then meter `windows` ACTIVE spans separated by resumption blips; returns billed seconds. */
function meterWindows(sessionId: string, windows: number[]): number {
	const h = harness(sessionId);
	h.to('CONNECTING');
	h.to('ACTIVE');
	h.attach();
	windows.forEach((ms, i) => {
		if (i > 0) h.to('ACTIVE');
		h.advance(ms);
		h.to('RECONNECTING');
		h.advance(200);
	});
	return voiceSeconds().reduce((s, r) => s + r.quantity, 0);
}

test('ten 350 ms ACTIVE windows bill 3 to 4 s in total, not 0', () => {
	const billed = meterWindows('sess-short', Array(10).fill(350));
	assert.ok(billed >= 3 && billed <= 4, `3.5 s metered, ${billed} s billed`);
});

test('ten 600 ms ACTIVE windows bill 6 s in total, not 10', () => {
	assert.equal(meterWindows('sess-medium', Array(10).fill(600)), 6);
});

test('any run of windows bills within half a second of the time metered', () => {
	let seed = 7;
	const next = () => (seed = (seed * 48_271) % 2_147_483_647);
	const windows = Array.from({ length: 200 }, () => 1 + (next() % 70_000));
	const meteredS = windows.reduce((s, ms) => s + ms, 0) / 1000;
	const billed = meterWindows('sess-mixed', windows);
	assert.ok(Math.abs(billed - meteredS) <= 0.5, `${meteredS} s metered, ${billed} s billed`);
});

test('setMetering is level-triggered: repeated calls neither restart nor split a bucket', () => {
	const rec = runtime.createSessionRecorder('voice', 'sess-level');
	rec.setMetering(true, MODEL);
	advance(10_000);
	rec.setMetering(true, MODEL);
	advance(TICK - 10_000);
	rec.setMetering(false, MODEL);
	rec.setMetering(false, MODEL);
	assert.deepEqual(voiceSeconds().map((r) => r.quantity), [30], 'one bucket, no zero-length split');
});

test('structural: voice-agent starts the usage ticker only through bindVoiceUsageMeter', () => {
	// Data pin on the wiring the behavioral tests above cannot reach: voice-agent.ts runs main() on import.
	const src = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf-8');
	assert.doesNotMatch(src, /\.startTicker\(/, 'a direct startTicker() meters without the client/upstream gate');
	assert.match(src, /bindVoiceUsageMeter\(recorder,/);
	assert.ok((src.match(/syncUsageMeter\(\)/g)?.length ?? 0) >= 2, 'the gate is re-read on client attach and on detach');
});
