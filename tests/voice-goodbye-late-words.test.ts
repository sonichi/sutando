// A goodbye closes the client while words said just before it are still untranscribed; their
// transcript comes only after the next client connected. Replays that order with stand-ins.
// Run: npx tsx --test --test-force-exit tests/voice-goodbye-late-words.test.ts
import { describe, it, after, beforeEach } from 'node:test';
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
const { createGoodbyeWindow } = await import('../src/goodbye-window.js');

const at = (s: number) => new Date(Date.UTC(2026, 11, 29, 18, 36, 0) + s * 1000).getTime();

// voice-agent's wiring: the store samples the window when a turn ends, the sweep reads it after.
function rig() {
	const win = createGoodbyeWindow();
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
	return { win, store, turn, itemsLeft: () => items };
}

describe('words said while a goodbye closes the client', () => {
	beforeEach(() => writeFileSync(LOG, ''));

	it('a transcript that comes after the next client connected is after-end, swept, and not next session context', async () => {
		const r = rig();
		r.turn([['user', 'what color was the cat'], ['assistant', 'orange']], 15);
		// 51.688 speech starts; 51.876 turn ends with the goodbye; 51.878 goodbye recognized
		r.win.speechStarted();
		r.turn([['user', 'thanks goodbye'], ['assistant', 'farewell']], 51.8);
		r.win.goodbye();
		r.store.markBoundary('voice_goodbye');
		r.win.speechEnded(); // 54.790
		assert.equal(r.win.speechPending(), true, 'the close waits for the words');
		r.win.clientClosed(); // 54.884: nothing transcribed yet
		// 59.8 watchdog is disarmed; 66.394 the next client connects and the gates reset
		r.win.clientConnected();
		r.win.reset();
		assert.equal(r.win.ending(), true, 'the window stays open for the outstanding words');
		// 66.588 the late transcript, 73.383 its turn completes
		assert.equal(r.turn([['user', 'marker phrase copper walrus'], ['assistant', 'welcome back']], 73), true);
		assert.equal(r.itemsLeft(), 0, 'swept from the live context');
		// the next session's own turn
		assert.equal(r.turn([['user', 'what did I just say'], ['assistant', 'I do not know']], 80), false);
		await r.store.drain();

		const file = readFileSync(LOG, 'utf-8');
		assert.match(file, /\|user-after-end\|marker phrase copper walrus/);
		assert.ok(file.indexOf('|SESSION_END|') < file.indexOf('marker phrase'));
		assert.match(file, /\|user\|what did I just say/);
		assert.equal(bridge.getRecentConversation(8), 'user: what did I just say\nassistant: I do not know');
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
		r.win.clientConnected();
		r.win.reset();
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

	it('voice-agent wires the goodbye path, the speech events, the close wait and the watchdog', () => {
		const src = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf-8');
		assert.match(src, /goodbyeWindow\.goodbye\(\);\n\t\t\tconversationLogStore\.markBoundary\('voice_goodbye'\);/);
		assert.match(src, /goodbyeWindow\.speechStarted\(\)/);
		assert.match(src, /goodbyeWindow\.speechEnded\(\)/);
		assert.match(src, /goodbyeWindow\.speechPending\(\) && Date\.now\(\) < closeAt \+ GOODBYE_SPEECH_WAIT_MS/);
		assert.match(src, /reconnector\?\.disarmResponseWatchdog\?\.\(\)/);
		assert.match(src, /goodbyeWindow\.clientConnected\(\);\n\t\t\taudioHealth\.onClientConnected\(\);/);
	});
});
