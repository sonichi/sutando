// The turn check (a request the voice model did not send with `work`) while a goodbye closes the conversation.
// Run: npx tsx --test --test-force-exit tests/relay-agent-goodbye.test.ts
import { after, afterEach, describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const workspace = mkdtempSync(join(tmpdir(), 'sutando-relay-goodbye-'));
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_WORKSPACE = workspace;
process.env.DO_NOT_TRACK = '1';
mkdirSync(join(workspace, 'logs'), { recursive: true });

const { submitWorkTask, captureWorkOrigin, joinWorkOrigins, setConversationClosingProbe, voiceTaskStore } = await import('../src/task-bridge.js');
const { RelayAgent, createSpeechGate } = await import('../src/relay-agent.js');
const { AFTER_GOODBYE_NOTE, AFTER_GOODBYE_HANDED_OVER, AFTER_GOODBYE_HANDED_OVER_BACK } = await import('../src/closing-tools.js');

afterEach(() => setConversationClosingProbe(null));
after(() => rmSync(workspace, { recursive: true, force: true }));

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
function holdingGate() {
	const speech = createSpeechGate({ quietMs: 200 });
	speech.onUserSpeechStarted();
	speech.onUserSpeechEnded();
	return speech;
}
type Verdict = Awaited<ReturnType<NonNullable<ConstructorParameters<typeof RelayAgent>[0]['classify']>>>;

function relayWith(verdict: Verdict, extra: Partial<ConstructorParameters<typeof RelayAgent>[0]> = {}) {
	const ids: string[] = [];
	const notices: Array<string | (() => string)> = [];
	const calls = { onCall: 0, onCheckEnd: 0 };
	const relay = new RelayAgent({
		submit: async (args, at) => {
			const r = await submitWorkTask(args, at as never);
			if (typeof r.taskId === 'string') ids.push(r.taskId);
			return r;
		},
		captureOrigin: captureWorkOrigin,
		joinOrigin: joinWorkOrigins,
		store: voiceTaskStore,
		speech: holdingGate(),
		classify: async () => verdict,
		notice: (t) => { notices.push(t); },
		onCall: () => { calls.onCall++; },
		onCheckEnd: () => { calls.onCheckEnd++; },
		...extra,
	});
	return { relay, ids, notices, calls };
}
const taskText = (id: string) => readFileSync(join(workspace, 'tasks', `${id}.txt`), 'utf-8');
async function untilSubmitted(ids: string[]) {
	for (let i = 0; i < 200 && ids.length === 0; i++) await sleep(10);
	await sleep(50);
	assert.equal(ids.length, 1);
	return ids[0];
}
const said = (n: string | (() => string)) => (typeof n === 'function' ? n() : n);

describe('the turn check while a goodbye closes the conversation', () => {
	it('turns taken together carry the note when one of them was said after the goodbye', { timeout: 5000 }, async () => {
		const { relay, ids } = relayWith({ action: 'work', task: 'call Mary' });
		setConversationClosingProbe(() => false);
		relay.onUserTurn('Goodbye');
		setConversationClosingProbe(() => true);
		relay.onUserTurn('Oh, call Mary');
		assert.ok(taskText(await untilSubmitted(ids)).includes(AFTER_GOODBYE_NOTE));
	});

	it('holds the close while it checks, and lets go when nothing is sent', { timeout: 5000 }, async () => {
		const { relay, calls } = relayWith({ action: 'none' });
		relay.onUserTurn('Thanks');
		for (let i = 0; i < 200 && calls.onCheckEnd === 0; i++) await sleep(10);
		assert.deepEqual(calls, { onCall: 1, onCheckEnd: 1 });
	});

	it('keeps the hold when a request is sent', { timeout: 5000 }, async () => {
		const { relay, ids, calls } = relayWith({ action: 'work', task: 'call Mary' });
		relay.onUserTurn('Call Mary');
		await untilSubmitted(ids);
		assert.deepEqual(calls, { onCall: 1, onCheckEnd: 0 });
	});

	it('does not say it is being looked into when the conversation is closing', { timeout: 5000 }, async () => {
		let closing = true;
		setConversationClosingProbe(() => closing);
		const { relay, ids, notices } = relayWith({ action: 'work', task: 'call Mary' }, { closing: () => closing });
		relay.onUserTurn('Oh, call Mary');
		await untilSubmitted(ids);
		assert.equal(notices.length, 1);
		assert.equal(said(notices[0]).includes(AFTER_GOODBYE_HANDED_OVER), true);
		assert.ok(!said(notices[0]).includes('being looked into'));
		// Decided when it is said: the person has come back by then.
		closing = false;
		assert.ok(said(notices[0]).includes(AFTER_GOODBYE_HANDED_OVER_BACK));
		assert.ok(!said(notices[0]).includes('is closing'));
	});

	it('says it is being looked into when no goodbye was said', { timeout: 5000 }, async () => {
		const { relay, ids, notices } = relayWith({ action: 'work', task: 'call Mary' });
		relay.onUserTurn('Call Mary');
		await untilSubmitted(ids);
		assert.equal(typeof notices[0], 'string');
		assert.ok(said(notices[0]).includes('being looked into'));
	});
});
