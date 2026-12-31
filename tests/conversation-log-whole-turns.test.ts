// A spoken turn reaches conversation.log and its sqlite mirror whole; prompts that replay the log keep their size.
// Run: npx tsx --test --test-force-exit tests/conversation-log-whole-turns.test.ts
import { describe, it, after, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { appendFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';

const TMP = mkdtempSync(join(tmpdir(), 'convlog-whole-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_CONVERSATION_DB = join(TMP, 'data', 'conversation.sqlite');
delete process.env.SUTANDO_LOG_LINE_MAX_CHARS;
for (const d of ['logs', 'data', 'state']) mkdirSync(join(TMP, d), { recursive: true });
after(() => rmSync(TMP, { recursive: true, force: true }));
const LOG = join(TMP, 'logs', 'conversation.log');

const bridge = await import('../src/task-bridge.js');
const { recordConversation } = await import('../src/conversation-store.js');
const { phoneLogText } = await import('../src/conversation-line-limit.js');
const { getSafeContext } = await import('../skills/phone-conversation/scripts/phone-agent-config.js');

const LONG = 'abcdefghij'.repeat(500); // 5,000 characters
const logLines = () => readFileSync(LOG, 'utf-8').trim().split('\n');
const sqlText = (table: string) => {
	const db = new DatabaseSync(process.env.SUTANDO_CONVERSATION_DB!);
	try { return (db.prepare(`SELECT text FROM ${table} ORDER BY id`).all() as Array<{ text: string }>).map((r) => r.text); }
	finally { db.close(); }
};

describe('whole spoken turns', () => {
	beforeEach(() => writeFileSync(LOG, ''));

	it('a 5,000-character voice turn is whole in the file and the mirror, on both writers', async () => {
		bridge.logConversation('user', LONG);
		await bridge.logConversationAsync('assistant', LONG);
		const lines = logLines();
		assert.equal(lines.length, 2);
		assert.equal(lines[0].split('|')[2], LONG);
		assert.equal(lines[1].split('|')[2], LONG);
		assert.deepEqual(sqlText('voice').slice(-2), [LONG, LONG]);
	});

	it('a line stays one line: newlines become spaces', async () => {
		await bridge.logConversationAsync('user', `${LONG}\n${LONG}`);
		assert.equal(logLines().length, 1);
		assert.equal(logLines()[0].split('|')[2], `${LONG} ${LONG}`);
	});

	it('a 5,000-character phone turn is whole in the file and the mirror', () => {
		appendFileSync(LOG, `2026-12-29T00:00:00.000Z|phone-caller|${phoneLogText('call-+15550100', LONG)}\n`);
		recordConversation('phone-caller', LONG, 'CA1');
		assert.equal(logLines()[0].split('|')[2], `[call-+15550100] ${LONG}`);
		assert.equal(sqlText('phone').at(-1), LONG);
	});

	it('the phone server writes its log line through phoneLogText, with no 200-character cut', () => {
		const src = readFileSync(new URL('../skills/phone-conversation/scripts/conversation-server.ts', import.meta.url), 'utf-8');
		assert.match(src, /const text = phoneLogText\(callType, t\.text\);/);
		assert.doesNotMatch(src, /\[\$\{callType\}\][^\n]*slice\(0, 200\)/);
	});

	it('a task result keeps the long-standing size', () => {
		bridge.logConversation('core-agent', `[task:t1] ${LONG}`, undefined, undefined, 2000);
		assert.equal(logLines()[0].split('|')[2].length, 2000);
	});
});

describe('prompt readers keep the size they had', () => {
	beforeEach(() => writeFileSync(LOG, ''));

	it('getRecentConversation takes 2000 characters of a voice line and the tag plus 200 of a phone line', async () => {
		await bridge.logConversationAsync('user', LONG);
		appendFileSync(LOG, `2026-12-29T00:00:00.000Z|phone-agent|${phoneLogText('call-+15550100', LONG)}\n`);
		const [voice, phone] = bridge.getRecentConversation(8).split('\n');
		assert.equal(voice, `user: ${LONG.slice(0, 2000)}`);
		assert.equal(phone, `phone-agent: [call-+15550100] ${LONG.slice(0, 200)}`);
	});

	it('the phone prompt context takes 2000 characters of a voice line', async () => {
		await bridge.logConversationAsync('user', LONG);
		assert.equal(getSafeContext(), `Owner said: ${LONG.slice(0, 2000)}`);
	});
});
