// One spoken turn of more than 2,000 characters, as the Gemini transport delivers it (several
// inputTranscription pieces, then one turnComplete), through a real VoiceSession with bodhi's own
// history writer and the production log store and mirror: the whole turn, down to its last word,
// is in conversation.log and in the database copy.
// Run: npx tsx --test --test-force-exit tests/voice-long-turn-whole.test.ts
import { describe, it, after } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { VoiceSession } from 'bodhi-realtime-agent';

const TMP = mkdtempSync(join(tmpdir(), 'long-turn-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_CONVERSATION_DB = join(TMP, 'data', 'conversation.sqlite');
delete process.env.SUTANDO_LOG_LINE_MAX_CHARS;
for (const d of ['logs', 'data', 'state']) mkdirSync(join(TMP, d), { recursive: true });
after(() => rmSync(TMP, { recursive: true, force: true }));
const LOG = join(TMP, 'logs', 'conversation.log');

const bridge = await import('../src/task-bridge.js');
const { ConversationLogStore } = await import('../src/conversation-log-store.js');

const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms));
async function until(cond: () => boolean, ms = 30_000): Promise<void> {
	const stop = Date.now() + ms;
	while (!cond()) { assert.ok(Date.now() < stop, 'the condition did not come true'); await tick(10); }
}

const sentence = (n: number) => ` Piece ${n} of the made-up story says that the lamp keeper counted twelve green lanterns by the harbor wall, one after another, while seven cats watched from the windowsill.`;
const pieces = Array.from({ length: 12 }, (_, i) => sentence(i + 1));
pieces[pieces.length - 1] += ' ENDWORD';

const logText = () => { try { return readFileSync(LOG, 'utf-8'); } catch { return ''; } };

const rows = () => {
	if (!existsSync(process.env.SUTANDO_CONVERSATION_DB!)) return [];
	const db = new DatabaseSync(process.env.SUTANDO_CONVERSATION_DB!);
	try { return (db.prepare("SELECT kind, text FROM voice WHERE kind = 'user' ORDER BY id").all() as Array<{ kind: string; text: string }>).map((r) => r.text); }
	finally { db.close(); }
};

describe('a spoken turn of more than 2,000 characters', () => {
	it('is whole, down to its last word, in the file and in the database copy', async () => {
		// The production wiring of voice-agent: the real store, writing through the real log writers.
		const store = new ConversationLogStore({
			log: (role, text, sessionId, at) => bridge.logConversationAsync(role, text, sessionId, at),
			boundary: (reason) => bridge.logSessionBoundaryAsync(reason),
			suppress: () => false,
		});
		const session = new VoiceSession({
			sessionId: 'long1', userId: 'user', apiKey: 'test-key', port: 0, host: '127.0.0.1',
			agents: [{ name: 'main', instructions: '', tools: [] }], initialAgent: 'main',
			conversationHistoryStores: [store],
		} as never);
		session.sessionManager.transitionTo('CONNECTING');
		session.sessionManager.transitionTo('ACTIVE');
		const transport = (session as unknown as { transport: { handleMessage(m: unknown): void } }).transport;

		for (const text of pieces) transport.handleMessage({ serverContent: { inputTranscription: { text } } });
		transport.handleMessage({ serverContent: { turnComplete: true } });

		// What the session holds as the user's turn is the reference: the pieces, as the session joins them.
		const turn = session.conversationContext.items.find((i) => i.role === 'user');
		assert.ok(turn?.content, 'the session made one user turn');
		const said = turn.content.replace(/\n/g, ' ');
		assert.ok(said.length > 2_000, `the turn is long: ${said.length} characters`);
		assert.ok(said.endsWith('ENDWORD'), 'the session kept the last word');

		await until(() => logText().split('\n').some((l) => l.split('|')[1] === 'user'));
		await until(() => rows().length > 0);
		await tick(50);

		const lines = logText().trim().split('\n').filter((l) => l.split('|')[1] === 'user');
		assert.equal(lines.length, 1, 'one line for the turn');
		const inFile = lines[0].split('|').slice(2).join('|');
		assert.equal(inFile.length, said.length, `file: ${inFile.length} of ${said.length} characters`);
		assert.ok(inFile.endsWith('ENDWORD'), 'the file line ends with the last word');
		assert.equal(inFile, said);

		const inDatabase = rows();
		assert.equal(inDatabase.length, 1, 'one row for the turn');
		assert.equal(inDatabase[0].length, said.length, `database: ${inDatabase[0].length} of ${said.length} characters`);
		assert.ok(inDatabase[0].endsWith('ENDWORD'), 'the database row ends with the last word');
		assert.equal(inDatabase[0], said);
	});
});
