// The task the core gets when a call ends carries what was said after the goodbye, marked, with the same note.
// Run: npx tsx --test --test-force-exit tests/voice-session-end-after-goodbye.test.ts
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';

const { createCallEndReporter, sessionEndTask, DEFAULT_CALL_END_INSTRUCTION } = await import('../src/voice-session-end.js');
const { AFTER_GOODBYE_RULE } = await import('../src/closing-tools.js');

const item = (role: string, content: string, timestamp: number) => ({ role, content, timestamp }) as never;
const tick = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** One call: a request, a goodbye, then a late request that the voice agent refused. */
async function endedCall(late: (i: object) => boolean) {
	const items = [item('user', 'add milk to my list', 10), item('assistant', 'Done.', 11), item('user', 'Goodbye', 12), item('assistant', 'Goodbye!', 13), item('user', 'Oh, call Mary', 14)];
	let got: Parameters<typeof sessionEndTask>[0] | undefined;
	const rep = createCallEndReporter({ sessionId: 's', items: () => items, onEnded: (s) => { got = s; }, afterGoodbye: late, graceMs: 5, now: () => 1 });
	rep.clientConnected();
	rep.collect();
	rep.clientDisconnected();
	await tick(40);
	assert.ok(got, 'the call was reported');
	return got!;
}

describe('the end-of-call task and what was said after the goodbye', () => {
	it('marks those lines and adds the note once', async () => {
		const call = await endedCall((i) => ['Oh, call Mary', 'Goodbye!'].includes((i as { content: string }).content));
		const { summary, transcript } = sessionEndTask(call);
		assert.match(transcript, /^user: add milk to my list$/m);
		assert.match(transcript, /^user \(said after the goodbye\): Oh, call Mary$/m);
		assert.match(transcript, /^assistant \(said after the goodbye\): Goodbye!$/m);
		assert.equal(summary.split(AFTER_GOODBYE_RULE).length - 1, 1);
		assert.match(summary, /refused[^.]*handed over[^.]*not to be done again/);
	});

	it('is byte for byte as before when nothing was said after a goodbye', async () => {
		const call = await endedCall(() => false);
		const { summary, transcript } = sessionEndTask(call);
		assert.equal(transcript, 'user: add milk to my list\nassistant: Done.\nuser: Goodbye\nassistant: Goodbye!\nuser: Oh, call Mary');
		assert.ok(summary.endsWith(DEFAULT_CALL_END_INSTRUCTION));
		assert.ok(!summary.includes('goodbye'));
		const plain = { ...call, afterGoodbye: undefined };
		assert.deepEqual(sessionEndTask(plain), { summary, transcript });
	});

	it('adds the note after a host instruction too', async () => {
		const call = await endedCall((i) => (i as { content: string }).content === 'Oh, call Mary');
		assert.ok(sessionEndTask(call, 'Do what was asked.').summary.includes(AFTER_GOODBYE_RULE));
	});
});
