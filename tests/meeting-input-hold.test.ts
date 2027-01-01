// In meeting mode (bodhi transcription mode) the voice model must not speak. Text written
// straight to the Gemini transport bypasses bodhi's own check, so those paths hold it, and a
// task result that lands mid-meeting waits until the meeting ends.
// Run: npx tsx --test --test-force-exit tests/meeting-input-hold.test.ts
import { describe, it, after } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const TMP = mkdtempSync(join(tmpdir(), 'sutando-meeting-hold-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
mkdirSync(join(TMP, 'tasks'), { recursive: true });
mkdirSync(join(TMP, 'results'), { recursive: true });

const { injectText, injectSilentContext } = await import('../src/browser-tools.js');
const { wireDurableChannels } = await import('../src/live-agent-runtime.js');
const { RelayAgent } = await import('../src/relay-agent.js');
const { voiceTaskStore } = await import('../src/task-bridge.js');
/** The relay agent owning the result queue, as voice-agent wires it. */
const relay = () => new RelayAgent({ submit: async () => ({}), store: voiceTaskStore });

after(() => rmSync(TMP, { recursive: true, force: true }));

const tick = (ms: number) => new Promise((r) => setTimeout(r, ms));

function fakeSession(mode: { value: 'agent' | 'transcription' }) {
	const sent: string[] = [];
	const handlers: Record<string, Array<() => void>> = {};
	return {
		sent,
		emit: (event: string) => { for (const h of handlers[event] ?? []) h(); },
		eventBus: { subscribe: (event: string, h: () => void) => { (handlers[event] ??= []).push(h); } },
		getTranscriptionMode: () => mode.value,
		sessionManager: { isActive: true },
		clientConnected: true,
		// The relay queue hands results over through the session's notification path.
		tryPublishSystemNotification: (text: string) => { sent.push(text); return true; },
		transport: {
			session: { sendRealtimeInput: ({ text }: { text: string }) => sent.push(text) },
			sendContent: (turns: Array<{ text: string }>) => sent.push(turns[0].text),
		},
	};
}

describe('what a fresh connection gets of the conversation', () => {
	it('has no lines from a meeting on either way to it, and the conversation keeps them', async () => {
		const { VoiceSession } = await import('bodhi-realtime-agent');
		const { replayWithoutMeetings } = await import('../src/meeting-input-hold.js');
		const agent = { name: 'main', instructions: 'x', tools: [] };
		// eslint-disable-next-line @typescript-eslint/no-explicit-any
		const s = new VoiceSession({ sessionId: 's', userId: 'u', apiKey: 'x', agents: [agent], initialAgent: 'main', port: 0, model: 'x', log: () => {} } as never) as any;
		const sent: string[] = [];
		s.transport.sendContent = (turns: Array<{ text: string }>) => { sent.push(turns[0].text); };
		for (const line of ['Line before.', 'Line during.', 'Line after.']) s.conversationContext.addUserMessage(line);
		replayWithoutMeetings(s, { during: (i) => (i as unknown as { content: string }).content === 'Line during.' });
		s.injectRecentContext('client-reconnect-context');
		for (const text of [JSON.stringify(s.conversationContext.toReplayContent()), sent.join()]) {
			assert.ok(text.includes('Line before.') && text.includes('Line after.') && !text.includes('during'), text);
		}
		assert.equal(s.conversationContext.items.length, 3);
	});
});

describe('meeting mode holds direct model input', () => {
	it('injectText and injectSilentContext send nothing in transcription mode', () => {
		const mode = { value: 'transcription' as 'agent' | 'transcription' };
		const s = fakeSession(mode);
		injectText(s, 'hello');
		assert.equal(injectSilentContext(s, 'context'), false);
		assert.deepEqual(s.sent, []);
		mode.value = 'agent';
		injectText(s, 'hello');
		assert.equal(injectSilentContext(s, 'context'), true);
		assert.deepEqual(s.sent, ['hello', 'context']);
	});

	it('a task result that lands during a meeting is delivered after it ends', async () => {
		const mode = { value: 'transcription' as 'agent' | 'transcription' };
		const s = fakeSession(mode);
		// eslint-disable-next-line @typescript-eslint/no-explicit-any
		wireDurableChannels(s as any, { relay: relay(), handoffConfirmMs: 100 });
		writeFileSync(join(TMP, 'results', 'task-1.txt'), 'Health check: all services up.');
		await tick(5_000);
		assert.deepEqual(s.sent, [], 'nothing reaches the model during the meeting');
		mode.value = 'agent';
		await tick(6_500);
		assert.equal(s.sent.length, 1);
		assert.match(s.sent[0], /Health check: all services up\./);
	});

	it('after a meeting, the held task result and call result are both handed over, none to the DM', async () => {
		const mode = { value: 'transcription' as 'agent' | 'transcription' };
		const s = fakeSession(mode);
		// eslint-disable-next-line @typescript-eslint/no-explicit-any
		const durable = wireDurableChannels(s as any, { relay: relay(), handoffConfirmMs: 100 });
		// Straight into the queue: the watcher started by the test above would claim a result file.
		durable.enqueue({ text: 'Test result: the build finished successfully.', taskId: 'task-2' });
		durable.enqueue({ text: '[System: The phone call just completed.]\n\nCall transcript:\nThe dentist confirmed Tuesday at 3 pm.', framed: true });
		await tick(5_000);
		assert.deepEqual(s.sent, [], 'nothing reaches the model during the meeting');
		// When the model may speak is bodhi's: its notification path delivers after the current turn.
		mode.value = 'agent';
		for (let w = 0; w < 40 && !s.sent.join('\n').includes('Tuesday at 3 pm'); w++) {
			await tick(250);
			s.emit('turn.end');
		}
		const all = s.sent.join('\n');
		assert.match(all, /the build finished successfully/);
		assert.match(all, /The dentist confirmed Tuesday at 3 pm/);
	});
});

describe('the phone call-result poller', () => {
	it('leaves latest-result.json in place during a meeting instead of deleting it unsent', async () => {
		const { readFileSync } = await import('node:fs');
		const src = readFileSync(join(import.meta.dirname, '..', 'src', 'voice-agent.ts'), 'utf-8');
		const poller = src.slice(src.indexOf("join(CALL_RESULTS_DIR, 'latest-result.json')"));
		const guard = poller.indexOf('meetingHoldsModel(session)');
		assert.ok(guard !== -1 && guard < poller.indexOf('unlinkSync(callResultFile)'), 'the meeting check returns before the file is deleted');
	});
});

describe('results the session cannot take', () => {
	it('each result in a batch gets its own DM fallback: a task result as its offline copy, anything else as its own file', async () => {
		const mode = { value: 'agent' as 'agent' | 'transcription' };
		const s = fakeSession(mode);
		s.sessionManager.isActive = false;   // reconnecting, and it does not come back
		// eslint-disable-next-line @typescript-eslint/no-explicit-any
		const durable = wireDurableChannels(s as any, { relay: relay(), notReadyRetriesMs: [10, 10], handoffConfirmMs: 100 });
		for (const pr of ['3509', '5140', '5167']) durable.enqueue({ text: `PR ${pr} status`, taskId: `task-${pr}` });
		durable.enqueue({ text: '[System: The phone call just completed.]\n\nCall transcript:\nfirst call', framed: true });
		durable.enqueue({ text: '[System: The phone call just completed.]\n\nCall transcript:\nsecond call', framed: true });
		await tick(2_500);
		const { readdirSync, readFileSync } = await import('node:fs');
		const all = readdirSync(join(TMP, 'results'));
		for (const pr of ['3509', '5140', '5167']) {
			const copy = all.find((f) => f.startsWith(`proactive-result-task-${pr}-`));
			assert.ok(copy, `task-${pr} has its offline copy`);
			assert.equal(readFileSync(join(TMP, 'results', copy!), 'utf-8'), `PR ${pr} status`);
		}
		const stuck = all.filter((f) => f.startsWith('proactive-voice-stuck-')).map((f) => readFileSync(join(TMP, 'results', f), 'utf-8')).join('\n');
		assert.match(stuck, /first call/);
		assert.match(stuck, /second call/, 'two in the same second do not overwrite each other');
		assert.deepEqual(s.sent, []);
	});

	it('a reconnect shorter than the wait is waited out: the results are spoken, not sent to the DM', async () => {
		const mode = { value: 'agent' as 'agent' | 'transcription' };
		const s = fakeSession(mode);
		s.sessionManager.isActive = false;
		// eslint-disable-next-line @typescript-eslint/no-explicit-any
		const durable = wireDurableChannels(s as any, { relay: relay(), notReadyRetriesMs: Array(20).fill(200), handoffConfirmMs: 100 });
		durable.enqueue({ text: 'PR 4200 status', taskId: 'task-4200' });
		await tick(3_000);
		s.sessionManager.isActive = true;   // the reconnect completes
		await tick(3_500);                    // a fresh gather and pause after it, never straight in
		assert.equal(s.sent.length, 1);
		assert.match(s.sent[0], /PR 4200 status/);
	});
});

describe('which lines belong to a meeting', () => {
	it('goes by when a line was added, also for lines added in the millisecond the meeting begins or ends', async () => {
		const { watchMeetings } = await import('../src/meeting-input-hold.js');
		let change: (e: { mode: string }) => void = () => {};
		let clock = 100;
		const items: Array<{ timestamp: number }> = [];
		const add = () => { const i = { timestamp: clock }; items.push(i); return i; };
		let waiting: (() => void) | undefined;
		const session = {
			setTranscriptionMode: async () => {},
			eventBus: { subscribe: (_: string, fn: typeof change) => { change = fn; } },
			conversationContext: { items },
			transcriptManager: { flush: () => { waiting?.(); waiting = undefined; } },
		};
		const watch = watchMeetings(session, () => clock);
		const before = add();
		let waitingAtStart: { timestamp: number } | undefined;
		waiting = () => { waitingAtStart = add(); };
		change({ mode: 'transcription' });
		assert.ok(watch.transcribing());
		const first = add();
		clock = 200;
		let waitingAtEnd: { timestamp: number } | undefined;
		waiting = () => { waitingAtEnd = add(); };
		change({ mode: 'agent' });
		assert.ok(!watch.transcribing());
		const next = add();
		clock = 300;
		const later = add();
		assert.deepEqual([before, waitingAtStart!, first, waitingAtEnd!, next, later].map((i) => watch.during(i)), [false, false, true, true, false, false]);
	});

	it('a meeting begins with the request, and one that could not start is none', async () => {
		const { watchMeetings } = await import('../src/meeting-input-hold.js');
		let clock = 100;
		let settle: { resolve: () => void; reject: (e: Error) => void };
		const session = {
			setTranscriptionMode: (_: string) => new Promise<void>((resolve, reject) => { settle = { resolve, reject }; }),
			eventBus: { subscribe: () => {} },
			conversationContext: { items: [] },
		};
		const watch = watchMeetings(session as never, () => clock);
		const line = () => ({ timestamp: ++clock });
		const failing = session.setTranscriptionMode('transcription');
		const early = line();
		assert.ok(watch.transcribing() && watch.during(early));
		settle!.reject(new Error('no connection'));
		await assert.rejects(failing, /no connection/);
		assert.deepEqual([watch.transcribing(), watch.during(early), watch.during(line())], [false, false, false]);
		const starting = session.setTranscriptionMode('transcription');
		const first = line();
		settle!.resolve();
		await starting;
		assert.ok(watch.transcribing() && watch.during(first) && watch.during(line()));
	});
});

describe('the switch back made by the model', () => {
	const switched = async () => {
		const { createSwitchBackHold } = await import('../src/meeting-input-hold.js');
		const hold = createSwitchBackHold(() => false);
		const state = () => [hold.holding(), hold.unconfirmed()];
		assert.deepEqual(state(), [false, false]);
		hold.modelSwitched();
		hold.heard();
		assert.deepEqual(state(), [true, true], 'speech from before the turn ended counted');
		hold.turnEnded();
		return { hold, state };
	};

	it('speech after the turn frees the calls, but does not confirm the switch', async () => {
		const { hold, state } = await switched();
		hold.heard();
		hold.turnEnded();
		hold.heard();
		assert.deepEqual(state(), [false, true]);
	});

	it('the person confirms it, before or after they speak', async () => {
		for (const speak of [false, true]) {
			const { hold, state } = await switched();
			if (speak) hold.heard();
			hold.release();
			assert.deepEqual(state(), [false, false]);
		}
	});
});
