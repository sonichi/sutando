// Words said while a session closes are kept in conversation.log and the sqlite mirror, after the
// session-end mark, and no prompt reader takes them as the next session's context.
// Run: npx tsx --test --test-force-exit tests/conversation-log-after-end.test.ts
import { describe, it, after, afterEach, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';

const TMP = mkdtempSync(join(tmpdir(), 'convlog-afterend-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_CONVERSATION_DB = join(TMP, 'data', 'conversation.sqlite');
for (const d of ['logs', 'data', 'state']) mkdirSync(join(TMP, d), { recursive: true });
after(() => rmSync(TMP, { recursive: true, force: true }));
const LOG = join(TMP, 'logs', 'conversation.log');

const bridge = await import('../src/task-bridge.js');
const { ConversationLogStore } = await import('../src/conversation-log-store.js');
const { kindFromRole } = await import('../src/conversation-store.js');
const { getSafeContext } = await import('../skills/phone-conversation/scripts/phone-agent-config.js');

const sqlRows = () => {
	const db = new DatabaseSync(process.env.SUTANDO_CONVERSATION_DB!);
	try { return db.prepare('SELECT kind, text FROM voice ORDER BY id').all() as Array<{ kind: string; text: string }>; }
	finally { db.close(); }
};
const at = (n: number) => new Date(Date.UTC(2026, 11, 29, 18, 0, n));

// Every store a test made: its boundary timer (20 ms) must not fire into the next test's log.
const stores: Array<{ drain(): Promise<void> }> = [];
const settle = async () => {
	for (const s of stores.splice(0)) {
		const stop = Date.now() + 30_000;
		while ((s as unknown as { pending: unknown[] }).pending.length) { assert.ok(Date.now() < stop, 'a mark is still waiting for its timer'); await new Promise((r) => setTimeout(r, 5)); }
		await s.drain();
	}
};

// The store as voice-agent wires it: the real async writers, suppress() while the session closes.
function session() {
	let closing = false;
	const store = new ConversationLogStore({
		log: (role, text, id, when) => bridge.logConversationAsync(role, text, id, when),
		boundary: (reason) => bridge.logSessionBoundaryAsync(reason),
		suppress: () => closing,
	}, 20);
	const say = (role: 'user' | 'assistant', content: string, n: number) =>
		store.addItems('s1', [{ role, content, timestamp: at(n).getTime() } as never]);
	stores.push(store);
	return { store, say, reopen: () => { closing = false; }, close: () => { closing = true; store.markBoundary('user_goodbye'); } };
}

describe('lines added while a meeting is transcribed', () => {
	afterEach(settle);
	it('are in the file and the mirror under a role of their own, and no prompt reader replays them', async () => {
		writeFileSync(LOG, '');
		let meeting = false;
		const store = new ConversationLogStore({
			log: (role, text, id, when) => bridge.logConversationAsync(role, text, id, when),
			boundary: (reason) => bridge.logSessionBoundaryAsync(reason),
			suppress: () => false,
			duringMeeting: () => meeting,
		}, 20);
		stores.push(store);
		const say = (role: 'user' | 'assistant', content: string, when: Date) => store.addItems('s2', [{ role, content, timestamp: when.getTime() } as never]);
		await say('user', 'Line before.', at(1));
		meeting = true;
		await say('user', 'Line during.', at(2));
		await say('assistant', 'Answer during.', new Date());
		await store.drain();
		assert.match(readFileSync(LOG, 'utf-8'), /\|user-in-meeting\|Line during\.\n.*\|assistant-in-meeting\|Answer during\./);
		assert.deepEqual(sqlRows().filter((r) => r.text.includes('during')).map((r) => r.kind), ['user-in-meeting', 'agent-in-meeting']);
		assert.equal(bridge.getRecentConversation(1), 'user: Line before.', 'they take no place among the last lines either');
		assert.equal(getSafeContext(), 'Owner said: Line before.');
		assert.ok(bridge.getSecondsSinceLastTurn()! < 60, 'the time since the last turn still counts them');
		writeFileSync(LOG, `${at(1).toISOString()}|user|An older line.\n`);
		assert.equal(bridge.getRecentConversation(), 'user: An older line.', 'lines without a mark stay as they were');
	});
});

describe('words after a goodbye', () => {
	afterEach(settle);
	beforeEach(() => writeFileSync(LOG, ''));

	it('goodbye, two more turns, a new session: the words are in the file and the mirror, not in the new context', async () => {
		const s = session();
		await s.say('user', 'check the build', 1);
		await s.say('assistant', 'the build is green', 2);
		s.close();
		await s.say('user', 'wait one more thing', 4);
		await s.say('assistant', 'farewell for real', 5);
		await s.store.drain();

		const file = readFileSync(LOG, 'utf-8');
		assert.match(file, /\|user-after-end\|wait one more thing/);
		assert.match(file, /\|assistant-after-end\|farewell for real/);
		assert.ok(file.indexOf('|SESSION_END|') < file.indexOf('wait one more thing'), 'after the mark');
		const mirror = sqlRows();
		assert.deepEqual(mirror.slice(-2).map((r) => ({ ...r })), [
			{ kind: 'user-after-end', text: 'wait one more thing' },
			{ kind: 'agent-after-end', text: 'farewell for real' },
		]);

		// A new session: nothing of the closing words reaches its context or its quiet gap.
		assert.equal(bridge.getRecentConversation(8), '');
		assert.equal(bridge.getSecondsSinceLastTurn(), null);
		s.reopen();
		await s.say('user', 'hello again', 60);
		assert.equal(bridge.getRecentConversation(8), 'user: hello again');
	});

	it('after-end lines do not push a new session\'s own lines out of the window or change its gap', async () => {
		bridge.logConversation('user', 'q1', undefined, new Date(Date.now() - 30_000));
		bridge.logConversation('assistant', 'a1', undefined, new Date(Date.now() - 20_000));
		for (let i = 0; i < 10; i++) bridge.logConversation('assistant-after-end', `late ${i}`);
		assert.equal(bridge.getRecentConversation(2), 'user: q1\nassistant: a1');
		const gap = bridge.getSecondsSinceLastTurn()!;
		assert.ok(gap >= 19 && gap < 25, `the gap runs from the last real turn, got ${gap}`);
	});

	it('the phone prompt context skips the closing words and keeps its 5-line window', async () => {
		bridge.logConversation('user', 'u1');
		bridge.logConversation('assistant', 'a1');
		for (let i = 0; i < 6; i++) bridge.logConversation(i % 2 ? 'assistant-after-end' : 'user-after-end', `late ${i}`);
		assert.equal(getSafeContext(), 'Owner said: u1\nYou (Sutando) replied: a1');
	});

	it('the mirror kind keeps the side: user and agent', () => {
		assert.equal(kindFromRole('user-after-end'), 'user-after-end');
		assert.equal(kindFromRole('assistant-after-end'), 'agent-after-end');
	});
});
