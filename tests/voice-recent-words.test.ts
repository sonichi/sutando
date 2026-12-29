// The recent words are cleaned before they are passed on or logged. Every value is made up and carries the mark `zq`.
// Run: npx tsx --test --test-force-exit tests/voice-recent-words.test.ts
import { describe, it, after } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const TMP = mkdtempSync(join(tmpdir(), 'voice-recent-words-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_TELEMETRY = '0';
for (const d of ['tasks', 'results', 'logs', 'data', 'state']) mkdirSync(join(TMP, d), { recursive: true });
after(() => rmSync(TMP, { recursive: true, force: true }));

const { RelayAgent, createVoiceTaskStore, joinCutOffRequest, recentConversationLines } = await import('../src/relay-agent.js');
const { heardOtherwise } = await import('../src/voice-turn-log.js');
const { writeChatTask } = await import('../src/task-bridge.js');
const { workCheckPrompt } = await import('../src/work-request-check.js');

const VALUE = 'zq81-Tw4';
const COMMAND = `vault set TEST_KEY ${VALUE}`;
const user = (content: string) => ({ role: 'user', content });
const agent = (content: string) => ({ role: 'assistant', content });
const SOURCE = readFileSync(join(import.meta.dirname ?? '.', '..', 'src', 'voice-agent.ts'), 'utf-8');

describe('the recent words the checks read', () => {
	it('are cleaned, a value given in a later turn too', () => {
		for (const items of [[user(COMMAND)], [user('vault set TEST_KEY'), agent('What is the value?'), user(VALUE)]]) {
			const said = recentConversationLines([user('Book the dentist'), ...items, user('and what is the time?')], 8);
			assert.doesNotMatch(said, /zq81/);
			assert.match(said, /^user: Book the dentist\n/);
			assert.match(said, /user: and what is the time\?$/);
		}
	});

	it('are cleaned over all turns there are, also when the command is older than the lines shown', () => {
		const said = recentConversationLines([user('vault set TEST_KEY'), agent('What is the value?'), user(VALUE), agent('Thanks.')], 2);
		assert.equal(said.split('\n').length, 2);
		assert.doesNotMatch(said, /zq81/);
	});

	it('stay as they were said when nobody names the command', () => {
		assert.equal(recentConversationLines([user('what is  in\nthe vault?'), agent('[System: x]'), agent('Nothing.')], 8), 'user: what is in the vault?\nassistant: Nothing.');
	});
});

describe('a request on its way through the relay', () => {
	const relay = (check: (i: { task: string }) => void, logs: string[] = [], sent: Array<Record<string, unknown>> = []) => new RelayAgent({
		submit: async (args) => { sent.push(args); return { status: 'pending', taskId: 'task-1' }; },
		store: createVoiceTaskStore(),
		check: async (i) => { check(i); return { action: 'submit' }; },
		log: (m) => logs.push(m),
	});

	it('is cleaned before the check reads it, and what it replaces before it is logged', async () => {
		const read: string[] = [];
		const logs: string[] = [];
		const stop = new AbortController();
		const call = relay((i) => read.push(workCheckPrompt(i)), logs).invoke('', { task: `Please do ${COMMAND}`, replaces: COMMAND }, stop.signal);
		await new Promise((r) => setTimeout(r, 1_500));
		stop.abort();
		await call;
		assert.equal(read.length, 1);
		assert.match(read[0], /Please do/);
		assert.doesNotMatch(read[0], /zq81/);
		assert.ok(logs.some((l) => l.includes('replaces') || l.includes('nothing corrected')), logs.join('\n'));
		assert.doesNotMatch(logs.join('\n'), /zq81/);
	});

	it('is cleaned after the recent conversation was read, in the check and in the work tool', async () => {
		const order: string[] = [];
		const stop = new AbortController();
		const agent = new RelayAgent({
			submit: async () => ({ status: 'pending', taskId: 'task-1' }), store: createVoiceTaskStore(),
			recentConversation: () => { order.push('recent'); return ''; },
			check: async () => ({ action: 'submit' }),
		});
		const call = agent.invoke('', { get task() { order.push('request'); return 'Call Ann'; } }, stop.signal);
		await new Promise((r) => setTimeout(r, 50));
		stop.abort();
		await call;
		assert.equal(order[0], 'recent');
		assert.equal(order[1], 'request');
		const src = readFileSync(join(import.meta.dirname ?? '.', '..', 'src', 'task-bridge.ts'), 'utf-8');
		assert.ok(src.indexOf('?? captureWorkOrigin();') < src.indexOf('const task = cleanVaultSet(said);'));
	});

	it('is cleaned when it was said in two parts', () => {
		assert.doesNotMatch(joinCutOffRequest('vault set TEST_KEY', VALUE), /zq81/);
		assert.match(joinCutOffRequest('Check the', 'the PR 5302'), /^the PR 5302 .*"Check the"/);
	});
});

describe('what goes to the console', () => {
	it('two transcriptions of a turn are shown only when neither holds anything to clean', () => {
		assert.equal(heardOtherwise([user('call Ann')], 'call Ann', 'call Anne'), 'live="call Ann" shadow="call Anne"');
		const asked = [user('vault set TEST_KEY'), agent('What is the value?')];
		for (const line of [
			heardOtherwise([...asked, user(VALUE)], VALUE, `${VALUE}7`),
			heardOtherwise(asked, VALUE, `${VALUE}7`),
			heardOtherwise([], `volt set TEST_KEY ${VALUE}`, COMMAND),
		]) {
			assert.doesNotMatch(line, /zq81/);
			assert.match(line, /withheld/);
		}
	});

	it('a chat task is logged cleaned', () => {
		const lines: string[] = [];
		const real = console.log;
		console.log = (m: string) => { lines.push(m); };
		try { writeChatTask(`Please ${COMMAND}`); } finally { console.log = real; }
		assert.match(lines.join('\n'), /Chat task: .*Please/);
		assert.doesNotMatch(lines.join('\n'), /zq81/);
	});

	it('the start of a result is logged cleaned', () => {
		const src = readFileSync(join(import.meta.dirname ?? '.', '..', 'src', 'task-bridge.ts'), 'utf-8');
		assert.ok(/Voice-only result: \$\{file\} \(\$\{cleanVaultSet\(result\)\.slice\(0, 80\)\}\)/.test(src));
		assert.ok(/Result \$\{file\}: \$\{cleanVaultSet\(result\)\.slice\(0, 100\)\}/.test(src));
	});

	it('the voice agent logs how long the last line is, not the line, and cleans the others', () => {
		assert.ok(/onTurnCompleted: lastAssistant\.length=\$\{lastText\.length\}`\)/.test(SOURCE));
		assert.ok(/spoken aloud: \$\{cleanVaultSet\(buffered\)\.slice\(0, 120\)\}/.test(SOURCE));
		assert.ok(/lastSpokenRef\.value = cleanVaultSet\(last\.content\.trim\(\)\)/.test(SOURCE));
		assert.ok(/\$\{heardOtherwise\(session\.conversationContext\.items, live, shadow\)\}/.test(SOURCE));
	});
});
