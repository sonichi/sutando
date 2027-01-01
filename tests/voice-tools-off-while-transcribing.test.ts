/**
 * Voice tools are off while a meeting is being transcribed, and lines from the meeting stay out of the
 * end-of-call task and of a later session. Runs the real voice agent offline, in an empty home, against a local stand-in for Google.
 * Run: npx tsx --test --test-force-exit tests/voice-tools-off-while-transcribing.test.ts
 */
import { after, describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, type ChildProcess } from 'node:child_process';
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer, type AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { WebSocketServer, type WebSocket as ServerSocket } from 'ws';

const REPO_ROOT = join(fileURLToPath(new URL('.', import.meta.url)), '..');
const cleanups: Array<() => void> = [];
after(() => { for (const c of cleanups.reverse()) c(); });

async function until<T>(what: string, get: () => T | undefined | false, ms = 30_000): Promise<T> {
	for (const end = Date.now() + ms; Date.now() < end; await delay(20)) {
		const v = get();
		if (v) return v;
	}
	throw new Error(`timed out waiting for ${what}`);
}

interface ToolReply { id: string; name: string; scheduling?: string; response: Record<string, unknown> }
interface Conn { ws: ServerSocket; toolReplies: ToolReply[] }

/** Stands in for Google; the test itself plays the model's side. */
async function fakeGoogle() {
	const state = { voice: [] as Conn[], notes: [] as Conn[], holdNotes: false, quiet: false, resumable: true, received: '' };
	const wss = new WebSocketServer({ port: 0, host: '127.0.0.1' });
	cleanups.push(() => { for (const c of wss.clients) c.terminate(); wss.close(); });
	wss.on('connection', (ws) => {
		const conn: Conn = { ws, toolReplies: [] };
		let kind: Conn[] | undefined;
		const send = (o: unknown) => ws.send(JSON.stringify(o));
		ws.on('message', (raw) => {
			const msg = JSON.parse(String(raw));
			if (!msg.realtimeInput?.audio) state.received += String(raw);
			if (msg.setup) {
				kind = String(msg.setup.model).includes('transcribe') ? state.notes : state.voice;
				kind.push(conn);
				if (kind === state.notes && state.holdNotes) return;
				send({ setupComplete: {} });
				if (kind === state.voice && state.resumable) send({ sessionResumptionUpdate: { newHandle: 'handle-1', resumable: true } });
				return;
			}
			if (msg.toolResponse) { conn.toolReplies.push(...msg.toolResponse.functionResponses); return; }
			if (msg.realtimeInput?.audio) return;
			if (kind === state.voice) send({ serverContent: { ...(state.quiet ? {} : { outputTranscription: { text: 'Hello.' } }), turnComplete: true } });
		});
	});
	await new Promise((r) => wss.once('listening', r));
	return { state, port: (wss.address() as AddressInfo).port };
}

async function freePort(): Promise<number> {
	const srv = createServer();
	await new Promise<void>((r) => srv.listen(0, '127.0.0.1', r));
	const { port } = srv.address() as AddressInfo;
	await new Promise((r) => srv.close(r));
	return port;
}

/** 100 ms of a loud 16 kHz tone: speech, to the energy checks. */
const TONE = Buffer.alloc(3200);
for (let i = 0; i < 1600; i++) TONE.writeInt16LE(Math.round(12_000 * Math.sin(i / 6)), i * 2);

async function startAgent(config: Record<string, unknown> = {}, home = mkdtempSync(join(tmpdir(), 'meeting-tools-')), behaviour: { quiet?: boolean; resumable?: boolean } = {}) {
	const google = await fakeGoogle();
	Object.assign(google.state, behaviour);
	const ws = join(home, 'workspace');
	mkdirSync(join(ws, 'state'), { recursive: true });
	for (const d of [join(home, 'config'), join(home, 'tmp'), join(ws, 'config')]) mkdirSync(d, { recursive: true });
	writeFileSync(join(ws, 'config', 'voice-agent.json'), JSON.stringify(config));
	const port = await freePort();
	const child: ChildProcess = spawn(process.execPath, ['--import', 'tsx', '--import', './tests/fixtures/voice-agent-offline.mjs', 'src/voice-agent.ts'], {
		cwd: REPO_ROOT,
		env: {
			PATH: process.env.PATH, TMPDIR: join(home, 'tmp'), HOME: home, CLAUDE_CONFIG_DIR: join(home, 'config'),
			SUTANDO_WORKSPACE: ws, SUTANDO_TEST_MODE: '1', GOOGLE_FAKE_PORT: String(google.port), GEMINI_API_KEY: `AIza${'x'.repeat(35)}`,
			PORT: String(port), VISION_CONTROL_PORT: String(await freePort()),
		},
		stdio: ['ignore', 'pipe', 'pipe'],
	});
	let log = '';
	child.stdout?.on('data', (c) => { log += String(c); });
	child.stderr?.on('data', (c) => { log += String(c); });
	cleanups.push(() => { child.kill('SIGKILL'); rmSync(home, { recursive: true, force: true, maxRetries: 5 }); });
	let client: WebSocket | undefined;
	for (const end = Date.now() + 90_000; !client; await delay(300)) {
		assert.ok(Date.now() < end && child.exitCode === null, `the agent did not start:\n${log.slice(-3000)}`);
		const sock = new WebSocket(`ws://127.0.0.1:${port}/`);
		client = await new Promise((r) => { sock.onopen = () => r(sock); sock.onerror = () => r(undefined); });
	}
	let mic = client;
	cleanups.push(() => mic.close());
	const files = () => (readdirSync(ws, { recursive: true }) as string[]);
	const read = (f: string) => { try { return readFileSync(join(ws, f), 'utf-8'); } catch { return ''; } };
	await until('the conversation to be live', () => read('state/voice-lifecycle.json').includes('"live"'), 40_000)
		.catch((e) => { throw new Error(`${e.message}\n${log.slice(-3000)}`); });
	const voice = google.state.voice[0];
	const send = (o: unknown) => voice.ws.send(JSON.stringify(o));
	const count = (text: string) => log.split(text).length - 1;
	const tasks = () => files().filter((f) => /^tasks\/.*\.txt$/.test(f)).map(read);
	const request = (mode: string) => writeFileSync(join(ws, 'state', 'voice-mode.request'), mode);
	return {
		voice, tasks, request, count, home,
		conversation: () => read('logs/conversation.log'),
		kill: async () => { child.kill('SIGKILL'); await until('the agent to be gone', () => child.signalCode); },
		type: (text: string) => mic.send(JSON.stringify({ type: 'text_input', text })),
		calls: (...functionCalls: Array<{ id: string; name: string; args: object }>) => send({ toolCall: { functionCalls } }),
		google: google.state,
		log: () => log,
		sent: (text: string) => tasks().some((t) => t.includes(text)),
		note: (slug: string) => files().includes(`notes/${slug}.md`),
		talk: async (ms: number) => { for (let t = 0; t < ms; t += 100) { mic.send(TONE); await delay(100); } },
		call: (id: string, name: string, args: object) => send({ toolCall: { functionCalls: [{ id, name, args }] } }),
		/** The user's words as the model heard them, still waiting for the turn to end. */
		hear: (text: string) => send({ serverContent: { inputTranscription: { text } } }),
		/** A turn the model speaks. */
		say: (text: string) => send({ serverContent: { outputTranscription: { text }, turnComplete: true } }),
		/** The model's words, their turn not ended yet. */
		speak: (text: string) => send({ serverContent: { outputTranscription: { text } } }),
		/** The same person's client drops and comes back within the call. */
		reconnect: async () => {
			const greeted = google.state.received.length;
			mic.close();
			await delay(500);
			mic = new WebSocket(`ws://127.0.0.1:${port}/`);
			await until('the client to be back', () => mic.readyState === WebSocket.OPEN);
			await until('the greeting', () => google.state.received.length > greeted, 10_000);
			await delay(500);
		},
		connected: () => mic.readyState === WebSocket.OPEN,
		prompts: () => read('prompts.txt'),
		endTurn: () => send({ serverContent: { turnComplete: true } }),
		/** A line of the meeting, as the note-taking hears it. */
		noteLine: (text: string) => google.state.notes.at(-1)!.ws.send(JSON.stringify({ serverContent: { inputTranscription: { text } } })),
		meeting: async () => {
			const n = count('transcribing to');
			request('meeting');
			await until('the meeting', () => count('transcribing to') > n);
		},
		/** Whether a menu choice still waits to be read. */
		pending: () => files().includes('state/voice-mode.request'),
		back: (n = 1) => until('agent mode', () => count('back to agent mode') >= n),
		stop: async () => { child.kill('SIGTERM'); await until('the end-of-call task', () => tasks().some((t) => t.includes('VOICE_SESSION_ENDED'))); return tasks().find((t) => t.includes('VOICE_SESSION_ENDED'))!; },
	};
}

describe('while a meeting is being transcribed', () => {
	it('voice tools are off, except the switch back; a request accepted before carries on', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		// Still talking when the call comes, so it waits for the turn to end while the meeting begins.
		const talking = t.talk(1500);
		await delay(1000);
		t.call('before', 'work', { task: 'Task from before.' });
		await until('the first call', () => t.log().includes('Background task started: work'));
		t.request('meeting');
		await talking;
		await until('the meeting', () => t.log().includes('transcribing to'));
		await until('the task of the call made before', () => t.sent('Task from before.'), 45_000);

		t.call('m1', 'save_note', { title: 'note during', content: 'x' });
		t.call('m2', 'work', { task: 'Task from during.' });
		await delay(6000);
		assert.ok(!t.note('note-during'), 'an inline tool ran during the meeting');
		assert.ok(!t.sent('Task from during.'), 'a work call was taken during the meeting');
		t.call('m3', 'switch_mode', { mode: 'presenter' });
		await delay(500);
		assert.ok(!t.log().includes('Mode switched to: presenter'), 'switch_mode did something else than end the meeting');

		t.call('leave', 'switch_mode', { mode: 'active' });
		await t.back();
		await until('the answer to the switch', () => t.voice.toolReplies.some((r) => r.id === 'leave'));
		t.endTurn();
		await delay(300);
		await t.talk(500);
		t.call('after', 'save_note', { title: 'note after', content: 'x' });
		t.call('after-2', 'work', { task: 'Task from after.' });
		await until('the tools after the meeting', () => t.note('note-after') && t.sent('Task from after.'), 15_000);
		assert.ok(!t.note('note-during') && !t.sent('Task from during.'), 'a call refused earlier ran later');
	});

	it('a call the model makes with or after its own switch back does not run until the person speaks or types', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		const reply = (id: string) => t.voice.toolReplies.find((r) => r.id === id);
		const leaveWithCalls = async (n: number) => {
			await t.meeting();
			t.calls(
				{ id: `w${n}`, name: 'work', args: { task: 'Task held.' } },
				{ id: `leave${n}`, name: 'switch_mode', args: { mode: 'active' } },
				{ id: `n${n}`, name: 'save_note', args: { title: 'note held', content: 'x' } },
			);
			await t.back(n);
			await until('the answers', () => reply(`w${n}`) && reply(`n${n}`) && reply(`leave${n}`));
			for (const id of [`w${n}`, `n${n}`]) assert.match(JSON.stringify(reply(id)!.response), /Ask the user in one short sentence to say the request again/, id);
			assert.notEqual(reply(`w${n}`)!.scheduling, 'SILENT', 'the model is not prompted to ask');
			t.endTurn();
			await delay(300);
			t.call(`later${n}`, 'save_note', { title: 'note held', content: 'x' });
			await until('the answer to the later call', () => reply(`later${n}`));
			assert.match(JSON.stringify(reply(`later${n}`)!.response), /say the request again/);
		};
		await leaveWithCalls(1);
		await t.talk(500);
		t.call('spoken', 'save_note', { title: 'note spoken', content: 'x' });
		await until('the note asked for again', () => t.note('note-spoken'), 10_000);
		await leaveWithCalls(2);
		t.type('Save the note.');
		await delay(300);
		t.call('typed', 'save_note', { title: 'note typed', content: 'x' });
		await until('the note asked for in writing', () => t.note('note-typed'), 10_000);
		assert.ok(!t.note('note-held') && !t.sent('Task held.'), 'a held call ran');
	});

	it('after the switch back by the model, tools that act outside the conversation stay off until the person confirms the switch', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		let n = 0;
		const answer = async (name: string, args: object) => {
			const id = `c${++n}`;
			t.call(id, name, args);
			return JSON.stringify((await until(`the answer to ${name}`, () => t.voice.toolReplies.find((r) => r.id === id), 15_000)).response);
		};
		// With such a path, a call that runs answers with an error and opens nothing.
		const open = () => answer('open_file', { path: '$NOT_SET_IN_THIS_TEST/x' });
		const off = /stay off until the user confirms the switch/;
		const modelLeaves = async (back: number) => {
			await t.meeting();
			t.call(`leave${back}`, 'switch_mode', { mode: 'active' });
			await t.back(back);
			await until('the answer to the switch', () => t.voice.toolReplies.some((r) => r.id === `leave${back}`));
			t.endTurn();
			await delay(300);
			await t.talk(500);
			assert.match(await open(), off);
		};
		const ran = /Unresolved env var/;
		assert.match(await open(), ran);

		await modelLeaves(1);
		await answer('save_note', { title: 'note harmless', content: 'x' });
		assert.ok(t.note('note-harmless'), 'a tool that stays inside the conversation did not run');
		t.call('w', 'work', { task: 'Task unconfirmed.' });
		await until('the task', () => t.sent('Task unconfirmed.'), 45_000);
		assert.match(t.tasks().find((x) => x.includes('task: Task unconfirmed.'))!, /before the switch back to active mode was confirmed\. Ask first, and wait for a new yes/);
		await t.reconnect();
		assert.match(await open(), off, 'a reconnect is no confirmation');
		t.type('Yes, go on.');
		await delay(300);
		assert.match(await open(), ran, 'typed words');

		await modelLeaves(2);
		t.request('active');
		await until('the menu choice to be read', () => !t.pending(), 5_000);
		assert.match(await open(), ran, 'the menu');

		await modelLeaves(3);
		// Started by the model, so that only the phrase can confirm.
		const started = t.count('transcribing to');
		t.call('enter', 'switch_mode', { mode: 'meeting' });
		await delay(500);
		t.endTurn();
		await until('the meeting the model started', () => t.count('transcribing to') > started);
		t.noteLine('Sutando, come back.');
		await t.back(4);
		await delay(300);
		assert.match(await open(), ran, 'the exit phrase');

		await modelLeaves(5);
		assert.match(await t.stop(), /was not confirmed on this call\. Ask first, and wait for a new yes/);
	});

	it('they are still off while the meeting is ending, and on once the user is told so', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		await t.meeting();
		t.request('active');
		await until('the end to begin', () => t.log().includes('External request applied: mode=active'));
		t.call('ending', 'save_note', { title: 'note ending', content: 'x' });
		await t.back();
		await delay(500);
		assert.ok(!t.note('note-ending'), 'a tool ran before the session was back in agent mode');

		await t.meeting();
		t.noteLine('Sutando, come back and save a note.');
		await t.back(2);
		t.call('asked', 'save_note', { title: 'note asked', content: 'x' });
		await until('the note asked for with the exit phrase', () => t.note('note-asked'), 10_000);
	});

	it('a call is refused silently, with one log line that names the tool only', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		await t.meeting();
		t.call('s1', 'work', { task: 'Quiet words.' });
		t.call('s2', 'save_note', { title: 'quiet words', content: 'Quiet words.' });
		const reply = (id: string) => t.voice.toolReplies.find((r) => r.id === id);
		await until('the answer to the work call', () => reply('s1'), 5_000);
		assert.equal(reply('s1')!.scheduling, 'SILENT', 'work is answered at once, without a spoken answer');
		assert.equal(reply('s2'), undefined, 'nothing the model would speak about is sent during the meeting');
		t.request('active');
		await until('the answer to the note call', () => reply('s2'));
		for (const id of ['s1', 's2']) assert.match(JSON.stringify(reply(id)!.response), /Say nothing about this call, now or after the meeting/);
		for (const name of ['work', 'save_note']) assert.equal(t.count(`[Meeting] ${name} not run`), 1, name);
		assert.ok(!/quiet words/i.test(t.log()), 'the log carries no arguments');
	});

	it('lines from the meeting stay out of the end-of-call task', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		const turn = async (text: string) => { t.hear(text); await delay(200); t.endTurn(); await delay(300); };
		await turn('Line one before.');
		t.hear('Line two before.'); // its turn has not ended when the meeting begins
		await delay(200);
		await t.meeting();
		t.endTurn();
		await delay(300);
		await turn('Line one during.');
		t.hear('Line two during.'); // its turn has not ended when the meeting ends
		await delay(200);
		t.request('active');
		await t.back();
		t.endTurn();
		await delay(300);
		await turn('Line after.');
		const task = await t.stop();
		for (const line of ['Line one before.', 'Line two before.', 'Line after.']) assert.ok(task.includes(`user: ${line}`), `${line} is missing`);
		assert.ok(!task.includes('during.'), 'a line from the meeting is in the end-of-call task');
	});

	it('lines from the meeting stay out of later tasks', { timeout: 240_000 }, async () => {
		const t = await startAgent({ relayCheck: { judge: 'gemini' } });
		const turn = async (text: string) => { t.hear(text); await delay(200); t.endTurn(); await delay(300); };
		await t.meeting();
		await turn('Line one during.');
		t.request('active');
		await t.back();
		t.call('first', 'work', { task: 'First task.' });
		await until('the first task', () => t.sent('First task.'), 15_000);
		await turn('Line between.');
		await t.meeting();
		await turn('Line two during.');
		t.request('active');
		await t.back(2);
		await turn('Line after.');
		t.call('second', 'work', { task: 'Second task.' });
		await until('the second task', () => t.sent('Second task.'), 15_000);
		const second = t.tasks().find((x) => x.includes('Second task.'))!;
		for (const line of ['Line between.', 'Line after.']) assert.ok(second.includes(`user: ${line}`), `${line} is missing`);
		assert.ok(!t.tasks().some((x) => x.includes('during.')), 'a line from the meeting is in a later task');
		assert.ok(t.prompts().includes('Line between.') && !t.prompts().includes('during.'), 'a line from the meeting is in the check of a later request');
	});

	it('lines from the meeting are not replayed into a later session, also after a restart in the middle of it', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		const turn = async (text: string) => { t.hear(text); await delay(200); t.endTurn(); await delay(300); };
		await turn('Line before.');
		await t.meeting();
		await turn('Line during.');
		await until('the line in the log', () => t.conversation().includes('Line during.'));
		await t.kill();
		const next = await startAgent({}, t.home, { quiet: true });
		await until('the history given to the model', () => next.google.received.includes('Line before.'));
		next.call('early', 'work', { task: 'Early task.' });
		await until('the early task', () => next.sent('Early task.'), 15_000);
		assert.ok(next.tasks().find((x) => x.includes('Early task.'))!.includes('Line before.'), 'the task has no lines from the log');
		assert.deepEqual({ replayed: next.google.received.includes('Line during.'), inTask: next.tasks().some((x) => x.includes('Line during.')) }, { replayed: false, inTask: false });
		assert.ok(next.conversation().includes('Line during.'), 'the log lost a line');
	});

	it('lines from the meeting are not replayed into a fresh connection', { timeout: 240_000 }, async () => {
		const t = await startAgent({}, undefined, { resumable: false });
		const turn = async (text: string) => { t.hear(text); await delay(200); t.endTurn(); await delay(300); };
		await turn('Line before.');
		await t.meeting();
		await turn('Line during.');
		t.request('active');
		await t.back();
		await delay(500);
		t.google.received = '';
		t.voice.ws.close(1011, 'gone');
		await until('the fresh connection', () => t.google.voice.length === 2 && t.google.received.includes('Line before.'));
		await delay(500);
		assert.ok(!t.google.received.includes('Line during.'), 'a line from the meeting was replayed');
	});

	it('a call does not end by itself', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		await t.meeting();
		t.say('Goodbye.');
		await delay(5000);
		assert.ok(t.connected() && !t.log().includes('Strict goodbye'), 'the call ended during the meeting');
		t.google.quiet = true;
		t.speak('Bye.'); // its turn has not ended when the meeting ends
		await delay(200);
		t.request('active');
		await t.back();
		t.endTurn();
		await delay(5000);
		assert.ok(t.connected() && !t.log().includes('Strict goodbye'), 'the call ended for a line from the meeting');
		t.say('Goodbye.');
		await until('the call to end', () => !t.connected(), 10_000);
	});

	it('the turn check is off as well', { timeout: 240_000 }, async () => {
		const t = await startAgent({ relayCheck: { judge: 'gemini' } });
		const turn = async (text: string) => { t.hear(text); await delay(200); t.endTurn(); await delay(300); };
		await turn('Line before.');
		await until('the turn before the meeting', () => t.sent('Checked: Line before.'), 15_000);
		await t.meeting();
		await turn('Line during.');
		await delay(3000);
		assert.ok(!t.sent('Checked: Line during.'), 'the turn check ran during the meeting');
		t.request('active');
		await t.back();
		await turn('Line after.');
		await until('the turn after the meeting', () => t.sent('Checked: Line after.'), 15_000);
		assert.ok(!t.tasks().some((x) => /^task:.*during/m.test(x)));
	});

	it('a refused tool answers no turn: the first turn afterwards is checked', { timeout: 240_000 }, async () => {
		const t = await startAgent({ relayCheck: { judge: 'gemini' } });
		await t.meeting();
		t.call('off', 'cancel_task', { list: true });
		await until('the refusal', () => t.count('[Meeting] cancel_task not run') === 1, 5_000);
		t.request('active');
		await t.back();
		t.hear('Line after.');
		await delay(200);
		t.endTurn();
		await until('the turn after the meeting', () => t.sent('Checked: Line after.'), 15_000);
	});
});

describe('while transcription is starting', () => {
	it('lines stay out from the switch on, not only once it has started', { timeout: 240_000 }, async () => {
		const t = await startAgent({ relayCheck: { judge: 'gemini' } });
		const turn = async (text: string) => { t.hear(text); await delay(200); t.endTurn(); await delay(300); };
		await turn('Line before.');
		t.google.holdNotes = true;
		t.request('meeting');
		const notes = await until('the note-taking connection', () => t.google.notes[0]);
		await turn('Line during.');
		t.call('early', 'save_note', { title: 'note early', content: 'x' });
		await until('the refusal', () => t.count('[Meeting] save_note not run') === 1, 5_000);
		assert.ok(!t.log().includes('transcribing to'), 'transcription has started already');
		notes.ws.send(JSON.stringify({ setupComplete: {} }));
		await until('the meeting', () => t.log().includes('transcribing to'));
		await delay(3000);
		assert.ok(!t.sent('Checked: Line during.'), 'the turn check ran while transcription was starting');
		t.request('active');
		await t.back();
		await turn('Line after.');
		const task = await t.stop();
		assert.ok(task.includes('user: Line before.') && task.includes('user: Line after.'));
		assert.ok(!task.includes('during.'), 'a line from the start is in the end-of-call task');
	});

	it('a start that fails is no meeting: tools and lines work as usual again', { timeout: 240_000 }, async () => {
		const t = await startAgent({ relayCheck: { judge: 'gemini' } });
		const turn = async (text: string) => { t.hear(text); await delay(200); t.endTurn(); await delay(300); };
		t.google.holdNotes = true;
		t.request('meeting');
		(await until('the note-taking connection', () => t.google.notes[0])).ws.close(1008, 'refused');
		await until('the failed start', () => t.log().includes('enter failed'));
		t.call('ok', 'save_note', { title: 'note ok', content: 'x' });
		await turn('Line after.');
		await until('the tool and the turn check', () => t.note('note-ok') && t.sent('Checked: Line after.'), 15_000);
		assert.ok((await t.stop()).includes('user: Line after.'));
	});
});

describe('outside a meeting', () => {
	it('voice tools work as usual', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		t.call('n1', 'save_note', { title: 'plain note', content: 'x' });
		t.call('n2', 'work', { task: 'Plain task.' });
		await until('both', () => t.note('plain-note') && t.sent('Plain task.'), 15_000);
		assert.ok(!t.log().includes('not run: a meeting'));
	});
});
