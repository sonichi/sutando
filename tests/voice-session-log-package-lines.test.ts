// The voice library's log lines that quote words, in the shape the installed package writes them
// (read from its source here, so a new version that changes a line fails this test).
// Run: npx tsx --test --test-force-exit tests/voice-session-log-package-lines.test.ts
import { describe, it, mock } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, join } from 'node:path';
import { sessionLog } from '../src/voice-session-log.js';

const dist = join(dirname(createRequire(import.meta.url).resolve('bodhi-realtime-agent')), 'index.js');
const source = readFileSync(dist, 'utf8');

/** The package's template literal that holds `marker`, with each ${...} filled from `values`. */
function packageLine(marker: string, values: Record<string, string>): string {
	const template = [...source.matchAll(/`([^`]*)`/g)].map((m) => m[1]).find((t) => t.includes(marker));
	assert.ok(template, `the package no longer has a log line with "${marker}": review voice-session-log.ts`);
	return `00:00:00.000 [VoiceSession] ${template.replace(/\$\{([^}]*)\}/g, (_m, expr: string) => values[Object.keys(values).find((k) => expr.includes(k)) ?? ''] ?? '1')}`;
}

function written(line: string): string {
	const spy = mock.method(console, 'log', () => {});
	try { sessionLog(line); return String(spy.mock.calls[0].arguments[0]); } finally { spy.mock.restore(); }
}

describe('the package lines that hold words (from node_modules)', () => {
	it('"Input transcription update" quotes the user\'s words as text="…"', () => {
		const line = packageLine('Input transcription update', { preview: 'zqsecret words' });
		assert.match(line, /text="zqsecret words"/);
		const out = written(line);
		assert.ok(!out.includes('zqsecret'), out);
		assert.match(out, /Input transcription update \(.*chars=.*text="…"\)$/);
	});

	it('"Reinforcing directives" quotes the instruction text', () => {
		const line = packageLine('Reinforcing directives', { 'text.slice': 'zqsecret directive' });
		assert.match(line, /Reinforcing directives: zqsecret directive\.\.\./);
		const out = written(line);
		assert.ok(!out.includes('zqsecret'), out);
		assert.match(out, /\[VoiceSession\] Reinforcing directives: …$/);
	});

	it('"[ShadowSTT] DIVERGENCE" quotes both transcripts (only with shadowStt on)', () => {
		const line = packageLine('[ShadowSTT] DIVERGENCE', { normalizedLive: 'zqlive words "quoted"', normalizedShadow: 'zqshadow words' });
		assert.match(line, /DIVERGENCE turn=1 live="zqlive words "quoted"" shadow="zqshadow words"/);
		const out = written(line);
		assert.ok(!out.includes('zq'), out);
		assert.match(out, /\[ShadowSTT\] DIVERGENCE turn=1 live="…" shadow="…"$/);
	});

	it('a line without words is written as it is', () => {
		assert.equal(written('00:00:00.000 [VoiceSession] Client connected (geminiActive=true)'), '00:00:00.000 [VoiceSession] Client connected (geminiActive=true)');
	});

	it('the "Failed to parse message" lines belong to the Cartesia and ElevenLabs providers, which log through console, not through this option', () => {
		const lines = source.split('\n').filter((l) => l.includes('Failed to parse message'));
		assert.ok(lines.length > 0 && lines.every((l) => l.includes('this._log(')), 'a provider line, not a VoiceSession one');
		assert.match(source, /console\.log\(`\$\{t\} \[CartesiaTTS\] \$\{msg\}`\)/);
	});
});
