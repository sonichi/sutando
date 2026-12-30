// The voice library's own log lines are written without the words they quote.
// Run: npx tsx --test --test-force-exit tests/voice-session-log-lines.test.ts
import { describe, it, mock } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { sessionLog } from '../src/voice-session-log.js';

function written(line: string): string {
	const spy = mock.method(console, 'log', () => {});
	try { sessionLog(line); return String(spy.mock.calls[0].arguments[0]); } finally { spy.mock.restore(); }
}

describe('sessionLog', () => {
	it('hides the quoted user words, also when they hold quotes or lines', () => {
		const out = written('00:00:00.000 [VoiceSession] [Latency] Input transcription update (provider; chars=20; 670ms after client audio VAD end; text="zqone said "hi"\nzqtwo")');
		assert.ok(!out.includes('zq'), out);
		assert.match(out, /chars=20; 670ms after client audio VAD end; text="…"\)$/);
	});

	it('hides the directive text', () => {
		const out = written('00:00:00.000 [VoiceSession] Reinforcing directives: zqone do not say zqtwo...');
		assert.equal(out, '00:00:00.000 [VoiceSession] Reinforcing directives: …');
	});

	it('leaves other lines as they are', () => {
		const line = '00:00:00.000 [VoiceSession] Turn complete: turn_13';
		assert.equal(written(line), line);
	});

	it('the voice agent and the phone server hand it to the library', () => {
		for (const [file, anchor] of [['../src/voice-agent.ts', 'new VoiceSession({'], ['../skills/phone-conversation/scripts/conversation-server.ts', 'new VoiceSession({']] as const) {
			const src = readFileSync(new URL(file, import.meta.url), 'utf-8');
			assert.match(src.slice(src.indexOf(anchor)).slice(0, 80), /^\s*log: sessionLog,$/m, file);
		}
	});
});
