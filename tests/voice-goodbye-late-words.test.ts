// A goodbye closes the client while words said just before it are still untranscribed; their
// transcript comes only after the next client connected. A real VoiceSession (no network) with voice-agent's
// goodbye wiring and bodhi's own history writer; words come through transport.handleMessage, as from Gemini.
// Run: npx tsx --test --test-force-exit tests/voice-goodbye-late-words.test.ts
import { describe, it, after, afterEach, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { VoiceSession } from 'bodhi-realtime-agent';

const TMP = mkdtempSync(join(tmpdir(), 'goodbye-late-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_CONVERSATION_DB = join(TMP, 'data', 'conversation.sqlite');
for (const d of ['logs', 'data', 'state']) mkdirSync(join(TMP, d), { recursive: true });
after(() => rmSync(TMP, { recursive: true, force: true }));
const LOG = join(TMP, 'logs', 'conversation.log');

const bridge = await import('../src/task-bridge.js');
const { ConversationLogStore } = await import('../src/conversation-log-store.js');
const { createGoodbyeWindow, scheduleGoodbyeClose, mayCloseNow, GOODBYE_SPEECH_WAIT_MS, LATE_TRANSCRIPT_MS } = await import('../src/goodbye-window.js');
const { wireGoodbye, goodbyeClientConnecting } = await import('../src/goodbye-wiring.js');
const { createConversationClearHelper } = await import('../src/voice-continuity.js');

const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms));
/** Waits for the condition, not for a time: generous limit for a slow or loaded machine. */
async function until(cond: () => boolean, ms = 30_000): Promise<void> {
	const stop = Date.now() + ms;
	while (!cond()) { assert.ok(Date.now() < stop, 'the condition did not come true'); await tick(10); }
}
const logText = () => readFileSync(LOG, 'utf-8');
const roles = () => logText().trim().split('\n').filter(Boolean).map((l) => l.split('|').slice(1).join('|'));

// Every rig a test made: its boundary timer (20 ms) must not fire into the next test's log.
const rigs: Array<{ drain(): Promise<void> }> = [];
const settle = async () => { for (const r of rigs.splice(0)) await r.drain(); };

/**
 * A real VoiceSession (no network) with voice-agent's goodbye wiring: bodhi's own history writer feeds the
 * log store from its constructor, wireGoodbye comes next, then the handler that moves the logging cursor.
 * Words arrive the way the Gemini transport delivers them: transport.handleMessage(serverContent).
 */
function rig(opts: { slowFirstWrite?: number; waitMs?: number } = {}) {
	let now = 0;
	const win = createGoodbyeWindow(() => now);
	const closingItems = new WeakSet<object>();
	let slow = (opts.slowFirstWrite ?? 0) > 0;
	const store = new ConversationLogStore({
		log: async (role, text, id, when) => { if (slow) { slow = false; await tick(opts.slowFirstWrite ?? 0); } await bridge.logConversationAsync(role, text, id, when); },
		boundary: (reason) => bridge.logSessionBoundaryAsync(reason),
		suppress: (item) => closingItems.has(item),
		settled: async () => { await (session as unknown as { historyWriter?: { drain(): Promise<void> } }).historyWriter?.drain(); },
	}, opts.waitMs ?? 20);
	const session = new VoiceSession({
		sessionId: 's1', userId: 'user', apiKey: 'test-key', port: 0, host: '127.0.0.1',
		agents: [{ name: 'main', instructions: '', tools: [] }], initialAgent: 'main',
		conversationHistoryStores: [store],
	} as never);
	session.sessionManager.transitionTo('CONNECTING');
	session.sessionManager.transitionTo('ACTIVE');
	// As in voice-agent: every clear of ours first hands the words over (flush the transcript, mark).
	let handOverWords = () => {};
	const itemsClear = createConversationClearHelper((reason) => { handOverWords(); return session.resetConversationContext(reason).cleared; });
	handOverWords = wireGoodbye(session as never, { win, closingItems, itemsClear }).handOver;
	session.eventBus.subscribe('turn.end', () => { itemsClear.cursor.index = session.conversationContext.items.length; });
	const transport = (session as unknown as { transport: { handleMessage(m: unknown): void } }).transport;
	const bus = session.eventBus as unknown as { publish(event: string, payload: unknown): void };
	const client = (event: 'started' | 'ended' | 'aborted') => bus.publish(`speech.user_${event}`, { sessionId: 's1', source: 'client-vad' });
	/** The provider's transcript of the user's words, then the end of the turn (with the model's words, if any). */
	const turn = async (user: string | null, model?: string) => {
		if (user) transport.handleMessage({ serverContent: { inputTranscription: { text: user } } });
		if (model) transport.handleMessage({ serverContent: { outputTranscription: { text: model } } });
		transport.handleMessage({ serverContent: { turnComplete: true } });
		await tick(5);
	};
	// Done when no mark is still waiting for its timer and both queues are empty: nothing fires into a later test's log.
	const drain = async () => {
		const writer = (session as unknown as { historyWriter: { drain(): Promise<void> } }).historyWriter;
		for (;;) {
			await tick(5);
			await until(() => !(store as unknown as { pending: unknown[] }).pending.length);
			await writer.drain(); await store.drain();
			if (!(store as unknown as { pending: unknown[] }).pending.length) return;
		}
	};
	rigs.push({ drain });
	let connections = 0;
	return {
		win, store, session, client, turn, transport,
		items: () => session.conversationContext.items.map((i) => `${i.role}:${i.content}`),
		advance: (ms: number) => { now += ms; },
		connect: () => { connections++; goodbyeClientConnecting({ win, itemsClear }); win.reset(); },
		/** The goodbye's close, as voice-agent runs it: the client is gone, then the context is cleared. */
		closeClient: () => { win.clientClosed(); itemsClear.clear('voice_goodbye'); },
		itemsClear,
		connections: () => connections,
		// the goodbye with the last words still being said, the client closing before their transcript
		async goodbyeWithWordsPending() {
			client('started');
			await turn('thanks goodbye', 'farewell');
			win.goodbye();
			store.markBoundary('voice_goodbye');
			client('ended');
			win.clientClosed();
		},
		drain,
	};
}

describe('words said while a goodbye closes the client', () => {
	afterEach(settle);
	beforeEach(() => writeFileSync(LOG, ''));

	it('the live order: late words 0.2 s after the connect, with the provider\'s own start events, are after-end and not in the new session', async () => {
		const r = rig();
		await r.turn('what color was the cat', 'orange');
		await r.goodbyeWithWordsPending();
		assert.equal(r.win.speechPending(), true, 'the close waits for the words');
		r.advance(12_000);
		r.connect(); // client connected again
		r.advance(200);
		await r.turn('marker phrase copper walrus', 'welcome back'); // the late transcript, then turn complete
		assert.deepEqual(r.items(), [], 'swept from the live context');
		// then new speech: a normal turn
		r.client('started');
		await r.turn('what did I just say', 'I do not know');
		assert.deepEqual(r.items(), ['user:what did I just say', 'assistant:I do not know']);
		await r.drain();

		const file = readFileSync(LOG, 'utf-8');
		assert.match(file, /\|user-after-end\|marker phrase copper walrus/);
		assert.doesNotMatch(file, /\|user\|marker phrase/);
		assert.ok(file.indexOf('|SESSION_END|') < file.indexOf('marker phrase'));
		assert.equal(bridge.getRecentConversation(8), 'user: what did I just say\nassistant: I do not know');
	});

	for (const slowMs of [300, 2_000]) {
		it(`a slow disk (first write ${slowMs} ms) loses nothing and keeps every line on its side of the mark, also with a mark timer shorter than the write`, async () => {
			const r = rig({ slowFirstWrite: slowMs, waitMs: 20 });
			await r.turn('what color was the cat', 'orange'); // its write is slow: later turns queue behind it
			await r.goodbyeWithWordsPending();
			r.advance(12_000);
			r.connect();
			r.advance(200);
			await r.turn('marker phrase copper walrus', 'welcome back'); // the late transcript, then turn complete
			r.client('started');
			await r.turn('what did I just say', 'nothing');
			const expected = [
				'user|what color was the cat', 'assistant|orange',
				'user|thanks goodbye', 'assistant|farewell',
				'SESSION_END|voice_goodbye',
				'user-after-end|marker phrase copper walrus', 'assistant-after-end|welcome back',
				'user|what did I just say', 'assistant|nothing',
			];
			await until(() => roles().length >= expected.length);
			await r.drain();
			assert.deepEqual(roles(), expected);
			assert.equal(bridge.getRecentConversation(8), 'user: what did I just say\nassistant: nothing');
		});
	}

	it('the provider\'s own speech starts (one with every transcript chunk, never an end) leave nothing pending', async () => {
		const r = rig();
		await r.turn('a sentence from the provider');
		assert.equal(r.win.speechPending(), false);
		r.transport.handleMessage({ serverContent: { inputTranscription: { text: 'a chunk' } } }); // a start, no end, no turn yet
		assert.equal(r.win.speechPending(), false, 'a provider start is not the user speaking');
	});

	it('a short noise that is dropped leaves no words outstanding', async () => {
		const r = rig();
		r.client('started');
		r.client('aborted'); // user_started, then user_aborted, no user_ended
		assert.equal(r.win.speechPending(), false);
		await r.turn('hello');
		r.win.goodbye();
		assert.equal(r.win.speechPending(), false, 'the goodbye need not wait');
	});

	it('noise at the goodbye and a new session hours later: its first sentence is a normal turn', async () => {
		const r = rig();
		await r.goodbyeWithWordsPending(); // a cough counted as speech
		r.advance(3 * 3600_000);
		r.connect();
		await r.turn(null, 'welcome back'); // the greeting
		assert.deepEqual(r.items(), ['assistant:welcome back']);
		r.advance(2_000);
		r.client('started');
		await r.turn('first real sentence', 'sure');
		await r.drain();
		assert.match(readFileSync(LOG, 'utf-8'), /\|user\|first real sentence/);
		assert.equal(r.win.ending(), false);
	});

	it('late words that never come: the window ends with the first new speech or after the time limit', async () => {
		const r = rig();
		await r.goodbyeWithWordsPending();
		r.connect();
		r.advance(LATE_TRANSCRIPT_MS + 1);
		await r.turn('a sentence long after');
		assert.equal(r.win.ending(), false);
		assert.deepEqual(r.items(), ['user:a sentence long after']);
		const r2 = rig();
		await r2.goodbyeWithWordsPending();
		r2.connect();
		r2.client('started'); // new speech at once, no late transcript
		await r2.turn('hello again');
		assert.deepEqual(r2.items(), ['user:hello again']);
		await r.drain(); await r2.drain();
		assert.match(readFileSync(LOG, 'utf-8'), /\|user\|hello again/);
	});

	it('the time limit: late words 4 s after the connect belong to the closed session, 6 s to the new one', async () => {
		assert.equal(LATE_TRANSCRIPT_MS, 5_000);
		for (const [ms, swept] of [[4_000, true], [6_000, false]] as const) {
			const r = rig();
			await r.goodbyeWithWordsPending();
			r.connect();
			r.advance(ms);
			await r.turn(`words at ${ms}`);
			assert.equal(r.items().length === 0, swept, `${ms} ms`);
			await r.drain();
		}
	});

	it('words transcribed before the client closes are after-end too (the goodbye path never set the flag)', async () => {
		const r = rig();
		r.client('started');
		r.win.goodbye();
		r.store.markBoundary('voice_goodbye');
		r.client('ended');
		await r.turn('one more sentence');
		assert.deepEqual(r.items(), []);
		assert.equal(r.win.speechPending(), false, 'the close need not wait');
		r.win.clientClosed();
		r.connect();
		assert.equal(r.win.ending(), false, 'nothing outstanding: the next session starts clean');
		await r.drain();
		assert.match(readFileSync(LOG, 'utf-8'), /\|user-after-end\|one more sentence/);
		assert.equal(bridge.getRecentConversation(8), '');
	});

	it('without a goodbye nothing is swept or relabelled', async () => {
		const r = rig();
		r.client('started');
		r.client('ended');
		await r.turn('hello');
		assert.deepEqual(r.items(), ['user:hello']);
		await r.drain();
		assert.equal(bridge.getRecentConversation(8), 'user: hello');
	});
});

// Every way words reach bodhi's history writer, in a real VoiceSession: a turn's end, the clear at the
// goodbye's close, the clear at the next connect, an interrupted turn, and the session's own close.
// (A transfer, a transport loss, tool and text turns add items to the same context and are handed over
// by these same four points; they are not driven separately.)
const PATHS = ['turn end', 'interrupted turn', 'close of the client', 'next connect', 'shutdown'] as const;
type HandOverPath = typeof PATHS[number];

async function handOverTable(path: HandOverPath, goodbye: boolean) {
	const r = rig({ slowFirstWrite: 300, waitMs: 20 });
	await r.turn('an earlier sentence', 'sure'); // its write is slow: everything after queues behind it
	r.client('started');
	await r.turn('thanks goodbye', 'farewell');
	if (goodbye) { r.win.goodbye(); r.store.markBoundary('voice_goodbye'); }
	r.client('ended');
	// the words after the goodbye: transcribed, their turn not ended
	const said = 'bye bye now';
	r.transport.handleMessage({ serverContent: { inputTranscription: { text: said } } });
	let connected = false;
	if (path === 'turn end') await r.turn(null);
	else if (path === 'interrupted turn') { r.transport.handleMessage({ serverContent: { interrupted: true } }); await tick(5); }
	else if (path === 'close of the client') r.closeClient();
	else if (path === 'next connect') { r.win.clientClosed(); r.connect(); connected = true; }
	else await r.session.close('user_hangup');
	// An interrupted turn leaves bodhi ignoring the next server turn end until a model turn starts: no new topic then.
	if (path !== 'shutdown') {
		if (!connected) r.connect();
		if (path !== 'interrupted turn') { r.client('started'); await r.turn('a new topic', 'ok'); }
	}
	await until(() => roles().some((l) => l.endsWith(`|${said}`)));
	await r.drain();
	return { r, said };
}

describe('every way words reach the history writer, with a goodbye: after the mark, as after-end, once, never in the next session', () => {
	afterEach(settle);
	beforeEach(() => writeFileSync(LOG, ''));
	for (const path of PATHS) {
		it(path, async () => {
			const { r, said } = await handOverTable(path, true);
			const lines = roles();
			assert.equal(lines.filter((l) => l.endsWith(`|${said}`)).length, 1, `once: ${lines.join(' / ')}`);
			const mark = lines.indexOf('SESSION_END|voice_goodbye');
			assert.ok(mark >= 0, 'the mark is there');
			assert.ok(lines.indexOf(`user-after-end|${said}`) > mark, `after the mark, as after-end: ${lines.join(' / ')}`);
			assert.ok(lines.indexOf('user|thanks goodbye') < mark && lines.indexOf('assistant|farewell') < mark, 'the goodbye turn before the mark, as itself');
			if (path !== 'shutdown') {
				assert.ok(!r.items().some((i) => i.includes('bye')), `not in the new session's items: ${r.items().join(' / ')}`);
				assert.ok(!JSON.stringify(r.session.conversationContext.toReplayContent()).includes('bye bye'), 'nor in what a reconnect would replay');
				const prompt = path === 'interrupted turn' ? '' : 'user: a new topic\nassistant: ok';
				assert.equal(bridge.getRecentConversation(8), prompt, 'nor in the next prompt');
				if (prompt) assert.ok(lines.indexOf('user|a new topic') > mark);
			}
		});
	}
});

describe('the same paths without a goodbye: everything plain, once', () => {
	afterEach(settle);
	beforeEach(() => writeFileSync(LOG, ''));
	// (Without a goodbye a connect clears nothing: the words stay in the turn that is still open.)
	for (const path of PATHS.filter((p) => p !== 'next connect')) {
		it(path, async () => {
			const { r, said } = await handOverTable(path, false);
			const lines = roles();
			assert.equal(lines.filter((l) => l.endsWith(`|${said}`)).length, 1, `once: ${lines.join(' / ')}`);
			assert.ok(lines.includes(`user|${said}`), `plain: ${lines.join(' / ')}`);
			assert.ok(!lines.some((l) => l.includes('after-end') || l.startsWith('SESSION_END')), 'no mark, no after-end');
			void r;
		});
	}
});

describe('the window and the marks, smaller points', () => {
	afterEach(settle);
	beforeEach(() => writeFileSync(LOG, ''));

	it('a dropped noise keeps earlier words pending, and a noise just after the reconnect does not end the late window', async () => {
		const w = createGoodbyeWindow();
		w.speechStarted(); w.speechEnded(); // words still to be transcribed
		w.speechStarted(); w.speechAborted(); // then a noise
		assert.equal(w.speechPending(), true, 'the earlier words are still outstanding');
		const r = rig();
		await r.goodbyeWithWordsPending();
		r.connect();
		r.client('started'); r.client('aborted'); // a short noise right after the connect
		r.advance(200);
		await r.turn('late words after a noise', 'welcome back');
		assert.deepEqual(r.items(), [], 'the late words are still the closed session\'s');
		await r.drain();
		assert.match(logText(), /\|user-after-end\|late words after a noise/);
	});

	it('two goodbyes close together with a slow write between them leave two marks, each with its own reason', async () => {
		const r = rig({ slowFirstWrite: 300, waitMs: 20 });
		await r.turn('first session', 'ok'); // a slow write holds everything behind it
		r.win.goodbye(); r.store.markBoundary('first_goodbye');
		r.win.goodbye(); r.store.markBoundary('second_goodbye');
		await until(() => roles().filter((l) => l.startsWith('SESSION_END')).length === 2);
		await r.drain();
		assert.deepEqual(roles(), ['user|first session', 'assistant|ok', 'SESSION_END|first_goodbye', 'SESSION_END|second_goodbye']);
	});

	it('voice-agent lets the end mark wait for the history writer', () => {
		const src = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf-8');
		assert.match(src, /settled: async \(\) => \{ await \(voiceSessionRef as any\)\?\.historyWriter\?\.drain\?\.\(\); \},/);
	});
});

describe('the close of a goodbye', () => {
	it('a person who keeps talking cannot hold the close open past the wait', () => {
		const win = createGoodbyeWindow();
		win.speechStarted(); // never ends
		const closeAt = 1_000_000;
		assert.equal(mayCloseNow(win, closeAt, closeAt), false);
		assert.equal(mayCloseNow(win, closeAt + GOODBYE_SPEECH_WAIT_MS - 1, closeAt), false);
		assert.equal(mayCloseNow(win, closeAt + GOODBYE_SPEECH_WAIT_MS, closeAt), true);
		assert.equal(mayCloseNow(createGoodbyeWindow(), closeAt, closeAt), true, 'nothing pending: at once');
	});

	/** Timers on a manual clock. */
	function clock() {
		let now = 0;
		const timers: Array<{ at: number; fn: () => void }> = [];
		return {
			now: () => now,
			after: (ms: number, fn: () => void) => { timers.push({ at: now + ms, fn }); },
			run(until: number) {
				for (;;) {
					timers.sort((a, b) => a.at - b.at);
					const next = timers[0];
					if (!next || next.at > until) break;
					timers.shift(); now = next.at; next.fn();
				}
				now = until;
			},
		};
	}

	it('closes at 3 s; with words pending at most 2.5 s later; never another client than the one it was started for', () => {
		const first = { name: 'first' };
		const second = { name: 'second' };
		// [words pending, the client attached after the delay, when it changes, expected close time (0: no close)]
		const cases: Array<[boolean, unknown, number, number]> = [
			[false, first, 0, 3_000], [true, first, 0, 5_500],
			[false, second, 1_000, 0], [true, second, 4_000, 0], // another client attached: not closed
			[false, null, 1_000, 3_000], // the client left by itself: the close steps still run
		];
		for (const [pending, after, changeAt, expected] of cases) {
			const c = clock();
			const win = createGoodbyeWindow();
			if (pending) win.speechStarted();
			let attached: unknown = first;
			let closedAt = 0;
			scheduleGoodbyeClose({ win, client: () => attached, now: c.now, after: c.after, close: () => { closedAt = c.now(); } });
			if (changeAt) { c.run(changeAt); attached = after; }
			c.run(10_000);
			assert.equal(closedAt, expected, `pending=${pending} change at ${changeAt}`);
		}
	});
});

describe('voice-agent wiring', () => {
	const src = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf-8');
	const wiring = readFileSync(new URL('../src/goodbye-wiring.ts', import.meta.url), 'utf-8');
	it('hands the log store the per-item mark, and wires the session events once, after the history writer and the report', () => {
		assert.match(src, /suppress: \(item\) => closingItems\.has\(item\),/);
		assert.match(src, /session\.eventBus\.subscribe\('turn\.end', \(\) => callEnd\.collect\(\)\);\n[^\n]*\n\thandOverWords = wireGoodbye\(session as never, \{ win: goodbyeWindow, closingItems, itemsClear, afterTurnEnd: \(\) => relayAsk\.onTurnEnd\(\) \}\)\.handOver;/);
		assert.match(src, /\(reason\) => \{\n\t\thandOverWords\(\);\n\t\tbeforeConversationClear\(\);/, 'every clear of ours hands the words over first');
		assert.ok(src.indexOf('wireGoodbye(session') < src.indexOf('const cleaned = cleanVaultTurns(items).texts;'), 'before the logger handler');
		assert.doesNotMatch(src, /goodbyeWindow\.speech(Started|Ended|Aborted)\(\)|transcriptArrived/, 'only wireGoodbye feeds those, and only from the client');
		assert.match(wiring, /fromClient\(e\)\) d\.win\.speechStarted\(\)[\s\S]*fromClient\(e\)\) d\.win\.speechEnded\(\)[\s\S]*fromClient\(e\)\) d\.win\.speechAborted\(\)/);
	});
	it('wires the goodbye path, the bounded close for the client it was said to, the watchdog and the connect', () => {
		assert.match(src, /goodbyeWindow\.goodbye\(\);\n\t\t\tconversationLogStore\.markBoundary\('voice_goodbye'\);/);
		assert.match(src, /scheduleGoodbyeClose\(\{\n\t\t\t\twin: goodbyeWindow,\n\t\t\t\tclient: \(\) => \(voiceSessionRef as any\)\?\.clientTransport\?\.client,/);
		assert.match(src, /reconnector\?\.disarmResponseWatchdog\?\.\(\)/);
		assert.match(src, /goodbyeClientConnecting\(\{ win: goodbyeWindow, itemsClear \}\);\n\t\t\taudioHealth\.onClientConnected\(\);/);
	});
	it('sends session_end at once, outside the close timer', () => {
		const goodbye = src.indexOf("markBoundary('voice_goodbye')");
		const sent = src.indexOf("sendJsonToClient?.({ type: 'session_end'", goodbye);
		const schedule = src.indexOf('scheduleGoodbyeClose({', goodbye);
		assert.ok(sent > 0 && sent < schedule, 'session_end goes out before the close is scheduled');
		assert.doesNotMatch(src.slice(schedule, src.indexOf('});', schedule)), /session_end/);
	});
});
