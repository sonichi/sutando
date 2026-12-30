// A request spoken after the goodbye can still reach the core through `work` ("Goodbye. Oh, call Mary."):
// the task has to say so, because nobody is left in the conversation to correct a call or a message.
// Run: npx tsx --test --test-force-exit tests/task-after-goodbye.test.ts
import { describe, it, after } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const TMP = mkdtempSync(join(tmpdir(), 'sutando-after-goodbye-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
mkdirSync(join(TMP, 'tasks'), { recursive: true });
mkdirSync(join(TMP, 'results'), { recursive: true });

const { submitWorkTask, captureWorkOrigin, joinWorkOrigins, setConversationClosingProbe, setSwitchUnconfirmedProbe, setVoiceTurnsProvider, voiceTaskStore } = await import('../src/task-bridge.js');
const { AFTER_GOODBYE_HANDED_OVER, AFTER_GOODBYE_NOTE, AFTER_GOODBYE_RULE, SWITCH_UNCONFIRMED_NOTE } = await import('../src/closing-tools.js');
const { RelayAgent } = await import('../src/relay-agent.js');
const taskFile = (r: Record<string, unknown>) => readFileSync(join(TMP, 'tasks', `${r.taskId}.txt`), 'utf-8');
let closing = false;
setConversationClosingProbe(() => closing);
setVoiceTurnsProvider(() => [{ role: 'assistant', content: 'Goodbye!' }, { role: 'user', content: 'Oh, call Mary.' }]);

after(() => {
	setConversationClosingProbe(null);
	setSwitchUnconfirmedProbe(null);
	setVoiceTurnsProvider(null);
	rmSync(TMP, { recursive: true, force: true });
});

describe('a task asked for after the goodbye', () => {
	it('tells the core to ask before it contacts anyone, below the task line', async () => {
		closing = true;
		const text = taskFile(await submitWorkTask({ task: 'Call Mary' }));
		assert.ok(text.includes(AFTER_GOODBYE_NOTE), text);
		assert.ok(text.indexOf('task: Call Mary') < text.indexOf(AFTER_GOODBYE_NOTE));
	});

	it('does not read as permission: asks first, for a new yes, and the request is not that yes', () => {
		assert.match(AFTER_GOODBYE_NOTE, /^Said after a goodbye, while the conversation was closing\. /);
		assert.ok(AFTER_GOODBYE_NOTE.includes('Ask first, and wait for a new yes, before anything that reaches other people, costs money, records, or cannot be undone. The request itself is not that yes. For the rest, your usual rules apply.'));
		assert.ok(!AFTER_GOODBYE_NOTE.includes('can be done now'));
	});

	it('is still handed over when it contacts nobody, with the same note', async () => {
		closing = true;
		const text = taskFile(await submitWorkTask({ task: 'Add milk to my list' }));
		assert.ok(text.includes('task: Add milk to my list') && text.includes(AFTER_GOODBYE_NOTE), text);
	});

	it('has the voice model say it was handed over, not that it is being done', async () => {
		const notices: Array<string | (() => string)> = [];
		const relayDeps = { submit: (a: Record<string, unknown>, at?: unknown) => submitWorkTask(a, at as never), captureOrigin: captureWorkOrigin, store: voiceTaskStore, closing: () => closing, notice: (t: string | (() => string)) => { notices.push(t); } };
		for (const [now, said] of [[true, true], [false, false]] as const) {
			closing = now;
			const relay = new RelayAgent(relayDeps);
			relay.invoke('', { task: `Call Mary ${now}` }).catch(() => {}); // dispose ends it
			for (let i = 0; i < 200 && notices.length === 0; i++) await new Promise((r) => setTimeout(r, 10));
			assert.equal(notices.length, 1);
			const n = notices.pop()!;
			assert.equal((typeof n === 'function' ? n() : n).includes(AFTER_GOODBYE_HANDED_OVER), said);
			relay.dispose();
		}
	});

	it('carries no note while the conversation goes on', async () => {
		closing = false;
		assert.ok(!taskFile(await submitWorkTask({ task: 'Call Mary' })).includes(AFTER_GOODBYE_NOTE));
	});

	it('goes by the moment it was asked, not by when the task is written', async () => {
		closing = true;
		const asked = captureWorkOrigin();
		closing = false;
		assert.ok(taskFile(await submitWorkTask({ task: 'Call Mary' }, asked)).includes(AFTER_GOODBYE_NOTE));
		const before = captureWorkOrigin();
		closing = true;
		assert.ok(!taskFile(await submitWorkTask({ task: 'Add milk to my list' }, before)).includes(AFTER_GOODBYE_NOTE));
	});
});

describe('a task asked for before a switch back is confirmed', () => {
	it('carries the same rule, below the task line, by the moment it was asked', async () => {
		closing = false;
		let unconfirmed = true;
		setSwitchUnconfirmedProbe(() => unconfirmed);
		assert.ok(SWITCH_UNCONFIRMED_NOTE.endsWith(AFTER_GOODBYE_RULE));
		const asked = captureWorkOrigin();
		unconfirmed = false;
		const text = taskFile(await submitWorkTask({ task: 'Send the summary' }, asked));
		assert.ok(text.indexOf('task: Send the summary') < text.indexOf(SWITCH_UNCONFIRMED_NOTE), text);
		const later = captureWorkOrigin();
		assert.ok(!taskFile(await submitWorkTask({ task: 'Send it now' }, later)).includes(SWITCH_UNCONFIRMED_NOTE));
		for (const both of [joinWorkOrigins(asked, later), joinWorkOrigins(later, asked)]) assert.equal(both.unconfirmed, true);
	});
});
