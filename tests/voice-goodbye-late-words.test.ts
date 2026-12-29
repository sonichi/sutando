// A goodbye closes the client while words said just before it are still untranscribed; their
// transcript comes only after the next client connected. Replays that order with stand-ins.
// Run: npx tsx --test --test-force-exit tests/voice-goodbye-late-words.test.ts
import { describe, it, after, afterEach, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const TMP = mkdtempSync(join(tmpdir(), 'goodbye-late-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_CONVERSATION_DB = join(TMP, 'data', 'conversation.sqlite');
for (const d of ['logs', 'data', 'state']) mkdirSync(join(TMP, d), { recursive: true });
after(() => rmSync(TMP, { recursive: true, force: true }));
const LOG = join(TMP, 'logs', 'conversation.log');

const bridge = await import('../src/task-bridge.js');
const { ConversationLogStore } = await import('../src/conversation-log-store.js');
const { createGoodbyeWindow, mayCloseNow, GOODBYE_SPEECH_WAIT_MS, LATE_TRANSCRIPT_MS } = await import('../src/goodbye-window.js');

const at = (s: number) => new Date(Date.UTC(2026, 11, 29, 18, 36, 0) + s * 1000).getTime();

// Every store a test made: its boundary timer (20 ms) must not fire into the next test's log.
const rigs: Array<{ drain(): Promise<void> }> = [];
const settle = async () => { await new Promise((r) => setTimeout(r, 60)); for (const s of rigs.splice(0)) await s.drain(); };

// voice-agent's wiring: the store samples the window when a turn ends, the sweep reads it after.
function rig() {
	let now = 0;
	const win = createGoodbyeWindow(() => now);
	const store = new ConversationLogStore({
		log: (role, text, id, when) => bridge.logConversationAsync(role, text, id, when),
		boundary: (reason) => bridge.logSessionBoundaryAsync(reason),
		suppress: () => win.ending(),
	}, 20);
	let items = 0;
	const turn = (said: Array<['user' | 'assistant', string]>, s: number) => {
		store.addItems('s1', said.map(([role, content], i) => ({ role, content, timestamp: at(s) + i }) as never));
		items += said.length;
		const swept = win.turnEnded();
		if (swept) items = 0;
		return swept;
	};
	// the goodbye at 51.9 s with the last words still being said, the client closing at 54.9 s
	const goodbyeWithWordsPending = () => {
		win.speechStarted();
		turn([['user', 'thanks goodbye'], ['assistant', 'farewell']], 51.8);
		win.goodbye();
		store.markBoundary('voice_goodbye');
		win.speechEnded();
		win.clientClosed();
	};
	const connect = () => { win.clientConnected(); win.reset(); };
	rigs.push(store);
	return { win, store, turn, goodbyeWithWordsPending, connect, advance: (ms: number) => { now += ms; }, itemsLeft: () => items };
}

describe('words said while a goodbye closes the client', () => {
	afterEach(settle);
	beforeEach(() => writeFileSync(LOG, ''));

	it('the live order: a transcript after the next connect, before new speech, is after-end; the new speech completes first', async () => {
		const r = rig();
		r.turn([['user', 'what color was the cat'], ['assistant', 'orange']], 15);
		r.goodbyeWithWordsPending();
		assert.equal(r.win.speechPending(), true, 'the close waits for the words');
		r.advance(12_000);
		r.connect(); // 06.394
		assert.equal(r.win.ending(), false, 'a greeting alone is not a closing turn');
		r.advance(200);
		r.win.transcriptArrived(); // 06.588
		r.advance(6_600);
		r.win.speechStarted(); // 13.222: new speech, before the late turn completes
		assert.equal(r.turn([['user', 'marker phrase copper walrus'], ['assistant', 'welcome back']], 73), true); // 13.383
		assert.equal(r.itemsLeft(), 0, 'swept from the live context');
		r.win.speechEnded();
		r.win.transcriptArrived();
		assert.equal(r.turn([['user', 'what did I just say'], ['assistant', 'I do not know']], 80), false);
		await r.store.drain();

		const file = readFileSync(LOG, 'utf-8');
		assert.match(file, /\|user-after-end\|marker phrase copper walrus/);
		assert.ok(file.indexOf('|SESSION_END|') < file.indexOf('marker phrase'));
		assert.equal(bridge.getRecentConversation(8), 'user: what did I just say\nassistant: I do not know');
	});

	it('noise at the goodbye and a new session hours later: its first sentence is a normal turn', async () => {
		const r = rig();
		r.goodbyeWithWordsPending(); // a cough counted as speech
		r.advance(3 * 3600_000);
		r.connect();
		assert.equal(r.turn([['assistant', 'welcome back']], 90), false, 'the greeting');
		r.advance(2_000);
		r.win.speechStarted();
		r.win.transcriptArrived();
		r.win.speechEnded();
		assert.equal(r.turn([['user', 'first real sentence'], ['assistant', 'sure']], 100), false);
		assert.equal(r.itemsLeft(), 5, 'nothing swept');
		await r.store.drain();
		assert.match(readFileSync(LOG, 'utf-8'), /\|user\|first real sentence/);
		assert.equal(r.win.ending(), false);
	});

	it('late words that never come: the window ends with the first new speech or after the time limit', async () => {
		const r = rig();
		r.goodbyeWithWordsPending();
		r.connect();
		r.advance(LATE_TRANSCRIPT_MS + 1);
		r.win.transcriptArrived(); // too late to count
		assert.equal(r.turn([['user', 'a sentence long after']], 95), false);
		assert.equal(r.win.ending(), false);
		const r2 = rig();
		r2.goodbyeWithWordsPending();
		r2.connect();
		r2.win.speechStarted(); // new speech at once, no late transcript
		r2.win.transcriptArrived();
		assert.equal(r2.turn([['user', 'hello again']], 96), false);
		await r.store.drain(); await r2.store.drain();
		assert.match(readFileSync(LOG, 'utf-8'), /\|user\|hello again/);
	});

	it('the time limit: a transcript 4 s after the connect belongs to the closed session, one at 6 s to the new one', async () => {
		assert.equal(LATE_TRANSCRIPT_MS, 5_000);
		for (const [ms, closed] of [[4_000, true], [6_000, false]] as const) {
			const r = rig();
			r.goodbyeWithWordsPending();
			r.connect();
			r.advance(ms);
			r.win.transcriptArrived();
			assert.equal(r.turn([['user', `words at ${ms}`]], 90), closed, `${ms} ms`);
		}
	});

	it('words transcribed before the client closes are after-end too (the goodbye path never set the flag)', async () => {
		const r = rig();
		r.win.speechStarted();
		r.win.goodbye();
		r.store.markBoundary('voice_goodbye');
		r.win.speechEnded();
		assert.equal(r.turn([['user', 'one more sentence']], 54), true);
		assert.equal(r.win.speechPending(), false, 'the close need not wait');
		r.win.clientClosed();
		r.connect();
		assert.equal(r.win.ending(), false, 'nothing outstanding: the next session starts clean');
		await r.store.drain();
		assert.match(readFileSync(LOG, 'utf-8'), /\|user-after-end\|one more sentence/);
		assert.equal(bridge.getRecentConversation(8), '');
	});

	it('without a goodbye nothing is swept or relabelled', async () => {
		const r = rig();
		r.win.speechStarted();
		r.win.speechEnded();
		assert.equal(r.turn([['user', 'hello']], 1), false);
		await r.store.drain();
		assert.equal(bridge.getRecentConversation(8), 'user: hello');
	});

	it('a person who keeps talking cannot hold the close open past the wait', () => {
		const win = createGoodbyeWindow();
		win.speechStarted(); // never ends
		const closeAt = 1_000_000;
		assert.equal(mayCloseNow(win, closeAt, closeAt), false);
		assert.equal(mayCloseNow(win, closeAt + GOODBYE_SPEECH_WAIT_MS - 1, closeAt), false);
		assert.equal(mayCloseNow(win, closeAt + GOODBYE_SPEECH_WAIT_MS, closeAt), true);
		assert.equal(mayCloseNow(createGoodbyeWindow(), closeAt, closeAt), true, 'nothing pending: at once');
	});

	it('voice-agent wires the goodbye path, the speech and transcript events, the bounded close and the watchdog', () => {
		const src = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf-8');
		assert.match(src, /goodbyeWindow\.goodbye\(\);\n\t\t\tconversationLogStore\.markBoundary\('voice_goodbye'\);/);
		assert.match(src, /goodbyeWindow\.speechStarted\(\)/);
		assert.match(src, /goodbyeWindow\.speechEnded\(\)/);
		assert.match(src, /goodbyeWindow\.transcriptArrived\(\); heard\(text\);/);
		assert.match(src, /if \(!mayCloseNow\(goodbyeWindow, Date\.now\(\), closeAt\)\)/);
		assert.match(src, /reconnector\?\.disarmResponseWatchdog\?\.\(\)/);
		assert.match(src, /goodbyeWindow\.clientConnected\(\);\n\t\t\taudioHealth\.onClientConnected\(\);/);
		const goodbye = src.indexOf("markBoundary('voice_goodbye')");
		assert.ok(src.indexOf("sendJsonToClient?.({ type: 'session_end'", goodbye) < src.indexOf('const closeClient', goodbye), 'session_end goes out at once, before the close timer');
		assert.doesNotMatch(src.slice(src.indexOf('const closeClient'), src.indexOf('setTimeout(closeClient, 3000)')), /session_end/);
	});
});
