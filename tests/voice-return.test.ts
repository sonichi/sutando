// Coming back to the voice agent: a real VoiceSession and Gemini transport whose dial never leaves this process,
// wired as voice-agent.ts wires it, greeted with the real greeting text.
// Run: npx tsx --test --test-force-exit tests/voice-return.test.ts
import { after, afterEach, test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { VoiceSession } from 'bodhi-realtime-agent';

const TMP = mkdtempSync(join(tmpdir(), 'voice-return-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
for (const d of ['logs', 'state']) mkdirSync(join(TMP, d), { recursive: true });
after(() => rmSync(TMP, { recursive: true, force: true }));

const { createVoiceReturn, signsReturn, RETURN_SIGN, RETURN_SIGN_AFTER_S, RETURN_SIGN_PROMPT } = await import('../src/voice-return.js');
const { buildGreeting } = await import('../src/voice-agent-config.js');

// The Google client bodhi itself loads: its dial is answered here.
const bodhiRequire = createRequire(fileURLToPath(import.meta.resolve('bodhi-realtime-agent')));
const { Live } = await import(pathToFileURL(join(dirname(bodhiRequire.resolve('@google/genai')), 'index.mjs')).href);
let sent: string[] = [];
let dials: Array<() => void> = [];
Live.prototype.connect = async (p: { callbacks: { onopen?(): void; onmessage(m: unknown): void; onclose?(e: unknown): void } }) => {
	dials.push(() => { p.callbacks.onopen?.(); p.callbacks.onmessage({ setupComplete: {} }); });
	const note = (x: unknown) => { const text = JSON.stringify(x); sent.push(text.includes('[System:') ? text : 'REPLAY'); };
	return { sendRealtimeInput: note, sendClientContent: note, sendToolResponse: note, close: () => setTimeout(() => p.callbacks.onclose?.({ code: 1000, reason: '' }), 1) };
};

const LISTEN = 60;
const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms));
async function until(cond: () => boolean, what: string): Promise<void> {
	const stop = Date.now() + 20_000;
	while (!cond()) { assert.ok(Date.now() < stop, `never happened: ${what}`); await tick(5); }
}
const open: Array<{ close(reason?: string): Promise<void> }> = [];
afterEach(async () => { for (const s of open.splice(0)) await s.close('test').catch(() => {}); });

const HISTORY = 'User: what is the weather\nSutando: Sunny.';

type Seam = { handleClientConnected(): void; handleClientDisconnected(): void; eventBus: { publish(e: string, p: unknown): void }; sessionManager: { state: string } };

/** `gap`: seconds since the last spoken line. The clock only moves with `pass`. */
async function rig(o: { recent?: string; gap?: number | null; mode?: 'meeting' | 'presenter'; busy?: boolean; early?: boolean } = {}) {
	let now = 1_000_000;
	const state = { recent: o.recent ?? HISTORY, busy: o.busy ?? false };
	const mode = { marker: '', isMeeting: o.mode === 'meeting', isPresenter: o.mode === 'presenter' } as never;
	const ret = createVoiceReturn({
		conversationGoesOn: () => state.recent !== '',
		mustStayQuiet: () => o.mode !== undefined,
		modelIsBusy: () => state.busy,
		secondsSinceLastTurn: () => o.gap ?? null,
		now: () => now,
		listenFirstMs: LISTEN,
	});
	sent = []; dials = [];
	const gate: Array<[boolean, string | undefined]> = [];
	let seam: Seam | undefined;
	const session = new VoiceSession({
		sessionId: 's', userId: 'u', apiKey: 'unused', port: 0, host: '127.0.0.1', geminiModel: 'gemini-3.1-flash-live-preview',
		agents: [{
			name: 'main', instructions: '', tools: [],
			get greeting() {
				return buildGreeting({ resolveCurrentMode: () => mode, isMeetingActive: () => false, googleSearch: false, resetSessionGates: () => {}, resetNoteViewingDebounce: () => {}, getRecentConversation: () => state.recent, getSecondsAway: ret.secondsAway } as never, { agentName: 'Test Agent' });
			},
		}],
		initialAgent: 'main', upstreamLossPolicy: 'hold', upstreamRecovery: { idleParkMs: 3_600_000 },
		suppressClientAutoActions: () => { gate.push([ret.holdsAutoGreeting(), seam?.sessionManager.state]); return ret.holdsAutoGreeting(); }, onClientDisconnected: () => ret.clientDisconnected(), log: () => {},
	} as never);
	open.push(session as never);
	const host = seam = session as unknown as Seam;
	const orig = host.handleClientConnected.bind(session);
	host.handleClientConnected = () => ret.clientConnecting(session as never, orig);
	const dialed = async () => { await until(() => dials.length > 0, 'a dial'); dials.shift()!(); await until(() => host.sessionManager.state === 'ACTIVE', 'a live upstream'); };
	const started = session.start(); if (!o.early) { await dialed(); await started; }
	return {
		session, ret, gate, state, dialed,
		/** What was sent since the last call, other than the replayed history. */
		said: () => sent.splice(0).filter((x) => x !== 'REPLAY'),
		get sent() { return sent; },
		attach: () => host.handleClientConnected(),
		leave: () => host.handleClientDisconnected(),
		pass: (seconds: number) => { now += seconds * 1000; },
		park: async () => { await session.parkUpstream('idle'); await until(() => host.sessionManager.state === 'UPSTREAM_LOST', 'a parked upstream'); },
		speak: (source = 'client-vad') => host.eventBus.publish('speech.user_started', { sessionId: 's', atMs: 0, source }),
		speech: (what: 'ended' | 'aborted') => host.eventBus.publish(`speech.user_${what}`, { sessionId: 's', atMs: 0, source: 'client-vad' }),
		type: (text: string) => (session as unknown as { handleTextInput(t: string): Promise<void> }).handleTextInput(text),
		hear: (text: string) => (session as unknown as { transport: { handleMessage(m: unknown): void } }).transport.handleMessage({ serverContent: { inputTranscription: { text } } }),
		modelSpeaks: () => host.eventBus.publish('response.first_audio', { sessionId: 's' }),
		/** A piece of a spoken answer, as Gemini sends it; `end` closes the turn. */
		answers: (end = false) => (session as unknown as { transport: { handleMessage(m: unknown): void } }).transport.handleMessage({ serverContent: end ? { turnComplete: true } : { modelTurn: { parts: [{ inlineData: { mimeType: 'audio/pcm;rate=24000', data: 'AAAA' } }] } } }),
		listened: () => tick(LISTEN * 3),
	};
}
type Rig = Awaited<ReturnType<typeof rig>>;
/** A client was here, talked, and left. */
async function hangUp(r: Rig, away: number, parked: boolean) {
	r.attach(); await r.listened();
	r.session.conversationContext.addUserMessage('what is the weather');
	r.leave(); if (parked) await r.park();
	r.pass(away); r.sent.length = 0;
}
const isSign = (texts: string[]) => { assert.equal(texts.length, 1, `one greeting, got ${texts.length}`); assert.ok(texts[0].includes(JSON.stringify(RETURN_SIGN_PROMPT).slice(1, -1))); };

test('the limit: under it a blip, from it on a return; unknown is a return', () => {
	assert.deepEqual([0, RETURN_SIGN_AFTER_S - 0.1, RETURN_SIGN_AFTER_S, 3600, null].map(signsReturn), [false, false, true, true, true]);
	assert.equal(RETURN_SIGN_AFTER_S, 10);
	assert.ok(RETURN_SIGN_PROMPT.includes(`"${RETURN_SIGN}"`) && RETURN_SIGN_PROMPT.includes('in the language the user spoke last'));
});

for (const away of [10, 21, 59, 61]) test(`back after ${away} s on a live upstream: one sign`, async () => {
	const r = await rig(); await hangUp(r, away, false);
	r.attach(); assert.deepEqual(r.said(), [], 'it listens first');
	await r.listened(); isSign(r.said());
	await r.listened(); assert.deepEqual(r.said(), []);
});

for (const away of [0.2, 3, 5, 9.9]) test(`back after ${away} s: the model is sent nothing, neither our note nor bodhi's own greeting`, async () => {
	const r = await rig(); await hangUp(r, away, false); r.gate.length = 0;
	r.attach(); assert.deepEqual(r.gate, [[true, 'ACTIVE']], 'bodhi asked whether to greet, and was told no');
	await r.listened(); assert.deepEqual(r.sent, []);
	assert.equal(r.ret.holdsAutoGreeting(), false);
});

test('back after 5 s, then the upstream is lost and dialed again: still nothing is said', async () => {
	const r = await rig(); await hangUp(r, 5, false);
	r.attach(); await r.listened();
	await r.park(); r.session.recoverUpstream({ reason: 'human-retry', skipContextInjection: false, holdSyntheticUntilFreshSpeech: false }); await r.dialed(); await r.listened();
	assert.deepEqual(r.said(), []);
});

test('two short breaks that add up to more than 10 s are two blips; a real break after them gets its one sign', async () => {
	const r = await rig(); await hangUp(r, 6, false);
	r.attach(); r.pass(1); r.leave(); r.pass(7); r.attach(); await r.listened(); assert.deepEqual(r.sent, []);
	r.pass(1); r.leave(); r.pass(10); r.attach(); await r.listened(); isSign(r.said());
	await r.listened(); assert.deepEqual(r.said(), []);
});

test('back after 5 s on an upstream that was lost meanwhile: nothing is said', async () => {
	const r = await rig(); await hangUp(r, 5, true);
	r.attach(); await r.dialed(); await r.listened(); assert.deepEqual(r.said(), []);
});

test('bodhi keeps its recovery: its greeting is held only while a return attaches to a live upstream', async () => {
	const live = await rig(); await hangUp(live, 65, false); live.gate.length = 0;
	live.attach(); assert.equal(live.ret.holdsAutoGreeting(), false); await live.listened();
	assert.deepEqual(live.gate.filter(([held]) => held), [[true, 'ACTIVE']]);
	const parked = await rig(); await hangUp(parked, 65, true); parked.gate.length = 0;
	parked.attach(); await parked.dialed(); await parked.listened();
	assert.ok(parked.gate.length > 0 && parked.gate.every(([held]) => !held));
});

test('a second window opened after a return is no return', async () => {
	const r = await rig(); await hangUp(r, 20, false);
	r.attach(); await r.listened(); isSign(r.said());
	r.pass(30); r.attach(); await r.listened(); assert.deepEqual(r.sent, []);
});

test('back after a minute on a parked upstream: one sign after the replayed history, none on a later redial', async () => {
	const r = await rig(); await hangUp(r, 65, true);
	r.attach(); await r.dialed(); await r.listened();
	assert.equal(r.sent[0], 'REPLAY'); isSign(r.said());
	await r.park(); r.session.recoverUpstream({ reason: 'human-retry', skipContextInjection: false, holdSyntheticUntilFreshSpeech: false }); await r.dialed(); await r.listened();
	assert.deepEqual(r.said(), []);
});

for (const parked of [false, true]) {
	const where = parked ? 'parked' : 'live';
	test(`${where}: the person already speaks: no sign`, async () => {
		const r = await rig(); await hangUp(r, 65, parked);
		r.attach(); if (parked) await r.dialed();
		r.speak(); await r.listened(); assert.deepEqual(r.said(), []);
	});
	test(`${where}: a provider's speech mark alone is not the person speaking`, async () => {
		const r = await rig(); await hangUp(r, 65, parked);
		r.attach(); if (parked) await r.dialed();
		r.speak('provider'); await r.listened(); isSign(r.said());
	});
	test(`${where}: the person already typed: no sign over the request`, async () => {
		const r = await rig(); await hangUp(r, 65, parked);
		r.attach(); if (parked) await r.dialed();
		await r.type('open the door'); await r.listened(); assert.ok(!r.sent.join().includes(RETURN_SIGN));
	});
	test(`${where}: a noise that was not speech only delays the sign; speech that ended cancels it`, async () => {
		for (const what of ['aborted', 'ended'] as const) {
			const r = await rig(); await hangUp(r, 65, parked);
			r.attach(); if (parked) await r.dialed();
			r.speak(); await r.listened(); r.speech(what); assert.deepEqual(r.said(), []);
			await r.listened(); if (what === 'aborted') isSign(r.said()); else assert.deepEqual(r.said(), []);
		}
	});
	test(`${where}: a noise after the person's words brings no sign; nor does a new connection while they speak`, async () => {
		const r = await rig(); await hangUp(r, 65, parked);
		r.attach(); if (parked) await r.dialed();
		r.speak(); (r.session as unknown as Seam).eventBus.publish('session.stateChange', { sessionId: 's', fromState: 'CONNECTING', toState: 'ACTIVE' });
		await r.listened(); assert.deepEqual(r.said(), []);
		r.speech('ended'); r.speak(); r.speech('aborted'); await r.listened(); assert.deepEqual(r.said(), []);
	});
	test(`${where}: words the microphone detection missed but the provider heard: no sign over them`, async () => {
		const r = await rig(); await hangUp(r, 65, parked);
		r.attach(); if (parked) await r.dialed();
		r.hear('open the door'); await r.listened(); assert.deepEqual(r.said(), []);
	});
	test(`${where}: the model already speaks: no sign over it`, async () => {
		const r = await rig(); await hangUp(r, 65, parked);
		r.attach(); if (parked) await r.dialed();
		r.modelSpeaks(); await r.listened(); assert.deepEqual(r.said(), []);
	});
	test(`${where}: a result is on its way to the person: no sign over it`, async () => {
		const r = await rig(); await hangUp(r, 65, parked); r.state.busy = true;
		r.attach(); if (parked) await r.dialed();
		await r.listened(); assert.deepEqual(r.said(), []);
	});
	test(`${where}: gone again before the sign: the next return gets it, once`, async () => {
		const r = await rig(); await hangUp(r, 65, parked);
		r.attach(); r.leave(); r.pass(15); r.attach(); if (parked) await r.dialed();
		await r.listened(); isSign(r.said());
	});
	for (const mode of ['meeting', 'presenter'] as const) test(`${where}: ${mode}: silent`, async () => {
		const r = await rig({ mode }); await hangUp(r, 65, parked);
		r.attach(); if (parked) await r.dialed();
		assert.deepEqual(r.said(), []); await r.listened(); assert.deepEqual(r.said(), []);
	});
	test(`${where}: after a goodbye it is a new conversation: the introduction, once`, async () => {
		const r = await rig(); await hangUp(r, 65, parked); r.state.recent = '';
		r.attach(); if (parked) await r.dialed();
		await r.listened(); const said = r.said();
		assert.equal(said.length, 1); assert.match(said[0], /introduce yourself as Test Agent/); assert.match(said[0], /comes from the app, not from the user: never mention it/);
		assert.match(said[0], /first thing the user says is a question about what they just said[^.]*; once they have said something, answer from that/);
	});
}

test('a new start on a live upstream is greeted at once, as before', async () => {
	const r = await rig({ recent: '' }); r.attach();
	assert.match(r.said()[0], /introduce yourself/); await r.listened(); assert.deepEqual(r.said(), []);
});

test('after a restart the last spoken line tells how long the person was away; a second window is no return', async () => {
	const recent = await rig({ gap: 4 }); recent.attach(); await recent.listened(); assert.match(recent.said()[0], /Stay completely silent/);
	const old = await rig({ gap: 40 }); old.attach(); await old.listened(); isSign(old.said());
	old.pass(100); old.attach(); await old.listened(); assert.match(old.said()[0], /Stay completely silent/);
});

for (const early of [false, true]) test(`after a restart the greeting carries the earlier conversation, so it is sent at once${early ? ', also when the client is there before the agent is up' : ''}`, async () => {
	const r = await rig({ early, gap: 40 }); r.attach(); if (early) await r.dialed();
	const said = r.said(); isSign(said); assert.ok(said[0].includes('what is the weather'));
	r.speak(); await r.listened(); assert.deepEqual(r.said(), []);
	assert.ok(r.gate.every(([held]) => !held));
});

test('after a restart with the upstream lost, the earlier conversation is told as soon as it is back', async () => {
	const r = await rig({ gap: 40 }); await r.park(); r.sent.length = 0;
	r.attach(); await r.dialed(); await tick(5); const said = r.said(); isSign(said); assert.ok(said[0].includes('what is the weather'));
});

test('a new start before the agent is up is greeted at once, as before', async () => {
	const r = await rig({ early: true, recent: '' }); r.attach(); await r.dialed();
	assert.equal(r.said().length, 1); await r.listened(); assert.deepEqual(r.said(), []);
});

test('an answer that began before the person came back is not talked over; one that has ended leaves room for the sign', async () => {
	for (const ended of [false, true]) {
		const r = await rig(); await hangUp(r, 20, false);
		r.answers(); if (ended) r.answers(true); r.sent.length = 0;
		r.attach(); await r.listened();
		if (ended) isSign(r.said()); else assert.deepEqual(r.said(), []);
	}
});

test('a turn the person began and the model never answered does not keep the assistant silent', async () => {
	const r = await rig(); await hangUp(r, 20, false);
	(r.session as unknown as { turns: { ensureCurrent(): unknown } }).turns.ensureCurrent();
	r.attach(); await r.listened(); isSign(r.said());
});

test('an answer lost with the upstream does not keep the assistant silent', async () => {
	const r = await rig(); await hangUp(r, 65, false);
	r.answers(); await r.park(); r.sent.length = 0;
	r.attach(); await r.dialed(); await r.listened(); isSign(r.said());
});

test('voice-agent.ts is wired to it', () => {
	const src = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf-8');
	for (const line of ['voiceReturn.clientConnecting(session as unknown as ReturnSession, origConnect);', 'suppressClientAutoActions: () => voiceReturn.holdsAutoGreeting(),', 'voiceReturn.clientDisconnected();', 'getSecondsAway: () => voiceReturn.secondsAway(),', 'modelIsBusy: () => resultsOnTheirWay() > 0,'])
		assert.equal(src.split(line).length, 2, line);
});
