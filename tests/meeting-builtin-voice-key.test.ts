/**
 * Meeting mode with the app's built-in voice key, a temporary Gemini Live token (`auth_tokens/…`).
 * Runs the real voice agent offline, in an empty home, against a local stand-in for Google that
 * accepts such a token only as `access_token` on the constrained endpoint.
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
const TOKEN = 'auth_tokens/not-a-real-token';
const BROKEN_OFF = 'I was rest';
const cleanups: Array<() => void> = [];
after(() => { for (const c of cleanups.reverse()) c(); });

async function until<T>(what: string, get: () => T | undefined | false, ms = 30_000): Promise<T> {
	for (const end = Date.now() + ms; Date.now() < end; await delay(100)) {
		const v = get();
		if (v) return v;
	}
	throw new Error(`timed out waiting for ${what}`);
}

async function fakeGoogle() {
	const state = { refuseNotes: false, breakOffOn: '', notes: [] as Array<{ url: string; ws: ServerSocket; ready: boolean }>, toModel: '' };
	const wss = new WebSocketServer({ port: 0, host: '127.0.0.1' });
	cleanups.push(() => { for (const c of wss.clients) c.terminate(); wss.close(); });
	wss.on('connection', (ws, req) => {
		const url = req.url ?? '';
		const signedIn = url.includes('BidiGenerateContentConstrained?') && url.includes(`access_token=${TOKEN}`);
		ws.on('message', (raw) => {
			const msg = JSON.parse(String(raw));
			if (!msg.setup) {
				if (msg.realtimeInput?.audio) return;
				state.toModel += JSON.stringify(msg);
				const audio = { inlineData: { mimeType: 'audio/pcm;rate=24000', data: Buffer.alloc(4800).toString('base64') } };
				ws.send(JSON.stringify({ serverContent: { modelTurn: { parts: [audio] } } }));
				if (state.breakOffOn && JSON.stringify(msg).includes(state.breakOffOn)) ws.send(JSON.stringify({ serverContent: { outputTranscription: { text: BROKEN_OFF } } }));
				else ws.send(JSON.stringify({ serverContent: { outputTranscription: { text: 'Hello.' }, turnComplete: true } }));
				return;
			}
			const notes = String(msg.setup.model).includes('transcribe') ? { url, ws, ready: false } : null;
			if (notes) state.notes.push(notes);
			if (!signedIn || (notes && state.refuseNotes)) return ws.close(1007, 'API key not valid. Please pass a valid API key.');
			ws.send(JSON.stringify({ setupComplete: {} }));
			if (notes) notes.ready = true;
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

/** The agent with the built-in key, one client attached and its conversation live. */
async function startAgent(before: Record<string, string> = {}, breakOffOn = '') {
	const google = await fakeGoogle();
	google.state.breakOffOn = breakOffOn;
	const home = mkdtempSync(join(tmpdir(), 'meeting-key-'));
	const ws = join(home, 'workspace');
	mkdirSync(join(ws, 'state', 'auth'), { recursive: true });
	mkdirSync(join(home, 'config'));
	for (const [name, text] of Object.entries(before)) writeFileSync(join(ws, 'state', name), text);
	const expireTime = new Date(Date.now() + 3_600_000).toISOString();
	writeFileSync(join(ws, 'state', 'auth', 'managed-credentials.json'), JSON.stringify({ version: 1, capabilities: { 'gemini-voice': { key: TOKEN, expireTime } } }));
	const port = await freePort();
	const child: ChildProcess = spawn(process.execPath, ['--import', 'tsx', '--import', './tests/fixtures/google-to-local.mjs', 'src/voice-agent.ts'], {
		cwd: REPO_ROOT,
		env: {
			PATH: process.env.PATH, TMPDIR: process.env.TMPDIR, HOME: home, CLAUDE_CONFIG_DIR: join(home, 'config'),
			SUTANDO_WORKSPACE: ws, SUTANDO_TEST_MODE: '1', GOOGLE_FAKE_PORT: String(google.port),
			PORT: String(port), VISION_CONTROL_PORT: String(await freePort()),
		},
		stdio: ['ignore', 'pipe', 'pipe'],
	});
	let log = '';
	child.stdout?.on('data', (c) => { log += String(c); });
	child.stderr?.on('data', (c) => { log += String(c); });
	cleanups.push(() => { child.kill('SIGKILL'); rmSync(home, { recursive: true, force: true, maxRetries: 5 }); });
	let client: WebSocket | undefined;
	let toClient = '';
	const connect = async () => {
		client = undefined;
		for (const end = Date.now() + 90_000; !client; await delay(300)) {
			assert.ok(Date.now() < end && child.exitCode === null, `the agent did not start:\n${log.slice(-3000)}`);
			const sock = new WebSocket(`ws://127.0.0.1:${port}/`);
			client = await new Promise((r) => { sock.onopen = () => r(sock); sock.onerror = () => r(undefined); });
			if (client) client.onmessage = (e) => { if (typeof e.data === 'string') toClient += e.data; };
		}
	};
	await connect();
	cleanups.push(() => client?.close());
	const file = (rel: string) => { try { return readFileSync(join(ws, rel), 'utf-8'); } catch { return ''; } };
	await until('the conversation to be live', () => file('state/voice-lifecycle.json').includes('"live"'), 40_000)
		.catch((e) => { throw new Error(`${e.message}\n${log.slice(-3000)}`); });
	return {
		google: google.state, connect,
		leave: async () => { const n = log.split('Client disconnected').length; client?.close(); await until('the client to be gone', () => log.split('Client disconnected').length > n); },
		stop: async () => { child.kill('SIGTERM'); await until('the agent to stop', () => child.exitCode !== null || child.signalCode !== null); },
		log: () => log,
		toClient: () => toClient,
		mode: () => file('state/voice-mode.txt'),
		stateFiles: () => readdirSync(join(ws, 'state')),
		startMeeting: () => writeFileSync(join(ws, 'state', 'voice-mode.request'), 'meeting'),
		note: () => {
			const all = readdirSync(ws, { recursive: true }) as string[];
			const name = all.find((f) => /meeting-[\d-]+\.md$/.test(f));
			return name ? file(name) : '';
		},
	};
}

describe('meeting mode with the built-in voice key', () => {
	it('takes notes, and says so when note-taking stops by itself', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		t.startMeeting();
		const notes = await until('the note-taking connection', () => t.google.notes[0]);
		await until(`Google to accept the note-taking connection: ${notes.url.replace(TOKEN, '<token>')}`, () => notes.ready);
		notes.ws.send(JSON.stringify({ serverContent: { inputTranscription: { text: 'We ship on Friday.' } } }));
		await until('the line in the note', () => t.note().includes('We ship on Friday.'));
		assert.equal(t.mode(), 'meeting');

		const before = t.google.toModel;
		await t.leave();
		await t.connect();
		await delay(1500);
		assert.equal(t.google.toModel, before, 'a client that reconnects during the meeting is not greeted');

		t.google.refuseNotes = true;
		notes.ws.close(1011, 'internal error');
		await until('the agent to say note-taking stopped', () => t.google.toModel.includes('Note-taking stopped, so meeting mode is off'));
		assert.equal(t.mode(), 'active');
	});

	it('says so when note-taking cannot start', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		t.google.refuseNotes = true;
		t.startMeeting();
		await until('the agent to say it cannot take notes', () => t.google.toModel.includes("I couldn't start taking notes, so meeting mode is off"));
		assert.equal(t.mode(), 'active');
		assert.equal(t.note(), '');
	});

	it('says so to a client that was gone when note-taking failed', { timeout: 240_000 }, async () => {
		const t = await startAgent();
		t.google.refuseNotes = true;
		await t.leave();
		t.startMeeting();
		await until('the refused connection', () => t.google.notes[0]);
		await until('meeting mode to be off', () => t.log().includes('could not be said yet'));
		assert.ok(!t.google.toModel.includes("I couldn't start taking notes"));
		await t.connect();
		await until('the agent to say it cannot take notes', () => t.google.toModel.includes("I couldn't start taking notes"));
	});

	for (const [name, before] of [
		['a restart', { 'voice-mode.txt': 'meeting' }],
		['a restart before the last one, not said yet,', { 'voice-mode.txt': 'active', 'meeting-cut-short': '' }],
	] as const) it(`says so when ${name} cut the meeting short`, { timeout: 240_000 }, async () => {
		const t = await startAgent(before);
		await until('the agent to say the meeting was cut short', () => t.google.toModel.includes('I was restarted during the meeting, so meeting mode is off'));
		await until('the marker to go', () => !t.stateFiles().includes('meeting-cut-short'));
		assert.equal(t.mode(), 'active');
	});

	it('keeps the restart sentence for next time when the agent is stopped while saying it', { timeout: 240_000 }, async () => {
		const t = await startAgent({ 'voice-mode.txt': 'meeting' }, 'I was restarted during the meeting');
		await until('the client to hear the start of it', () => t.toClient().includes(BROKEN_OFF));
		await t.stop();
		assert.ok(t.stateFiles().includes('meeting-cut-short'));
	});
});
