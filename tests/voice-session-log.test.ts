// The voice library's own lines go to the log without the words that were said. Made-up words only; no connection is made.
// Run: npx tsx --test --test-force-exit tests/voice-session-log.test.ts
import { it, mock } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { VoiceSession } from 'bodhi-realtime-agent';
import { sessionLog } from '../src/voice-turn-log.js';

/** The two places of the library where words arrive. */
type Library = { transport: { onInputTranscription(said: string): void }; shadowStt: { commit(turn: number): void; handleShadowTranscript(said: string, turn: number): void } };

/** The library's session, given `said` as its provider does, with a second transcription that heard `shadow`. */
function linesOf(log: ((line: string) => void) | undefined, said: string, shadow: string): string[] {
	const lines: string[] = [];
	const spy = mock.method(console, 'log', (line: unknown) => { lines.push(String(line)); });
	try {
		const provider = { start: async () => {}, stop: async () => {}, feedAudio() {}, commit() {}, configure() {}, onTranscript: undefined as unknown };
		const session = new VoiceSession({
			sessionId: 's', userId: 'u', apiKey: 'unused', port: 0, geminiModel: 'unused', upstreamLossPolicy: 'hold',
			agents: [{ name: 'main', instructions: 'x', tools: [] }], initialAgent: 'main', shadowSttProvider: provider, log,
		} as never) as unknown as Library;
		session.transport.onInputTranscription(said);
		session.transport.onInputTranscription(`${said}\nand "more"`);
		session.shadowStt.commit(1);
		session.shadowStt.handleShadowTranscript(shadow, 1);
	} finally { spy.mock.restore(); }
	return lines;
}

it('what was said is left out of the lines, and the rest of them stays', () => {
	const plain = linesOf(undefined, 'the zqgreen horse', 'a zqblue house').join('\n');
	assert.match(plain, /Input transcription update .*zqgreen/, 'the library writes the words by itself');
	assert.match(plain, /DIVERGENCE .*zqblue/);
	const lines = linesOf(sessionLog, 'the zqgreen horse', 'a zqblue house');
	assert.doesNotMatch(lines.join('\n'), /zq|horse|house|more/);
	assert.ok(lines.some((l) => /\[Latency\] Input transcription update \(provider; chars=17; text="…"\)$/.test(l)), lines.join('\n'));
	assert.ok(lines.some((l) => /\[ShadowSTT\] DIVERGENCE turn=1 live="…"$/.test(l)));
});

it('a line without words is written as it is', () => {
	const spy = mock.method(console, 'log', () => {});
	try { sessionLog('12:00:00.000 [VoiceSession] Turn complete: turn_7 (path="x)'); } finally { spy.mock.restore(); }
	assert.equal(spy.mock.calls[0].arguments[0], '12:00:00.000 [VoiceSession] Turn complete: turn_7 (path="x)');
});

it('the voice agent and the phone both give it to the library', () => {
	for (const file of ['src/voice-agent.ts', 'skills/phone-conversation/scripts/conversation-server.ts']) {
		const src = readFileSync(join(import.meta.dirname ?? '.', '..', file), 'utf-8');
		assert.equal(src.split('new VoiceSession({').length, 2, file);
		assert.match(src.slice(src.indexOf('new VoiceSession({')).slice(0, 200), /^\s*log: sessionLog,$/m, file);
	}
});
