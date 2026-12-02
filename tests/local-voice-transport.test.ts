/**
 * The local voice backend's turn logic, without its Python workers: the speech chunker, a transcript
 * starting a model turn, tool calls round-tripping, and barge-in cancelling a turn still generating.
 */

import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
	LocalCascadeTransport,
	SpeechChunker,
	type ChatMessage,
	type LLMChunk,
	type TextLLM,
} from '../skills/local-voice/local-voice-transport.js';

class FakeLLM implements TextLLM {
	readonly supportsTools = true;
	calls: ChatMessage[][] = [];
	constructor(private readonly script: LLMChunk[][], private readonly gate?: Promise<void>) {}
	async *stream(_s: string, messages: ChatMessage[], _t: unknown, signal: AbortSignal): AsyncGenerator<LLMChunk> {
		this.calls.push([...messages]);
		for (const c of this.script[this.calls.length - 1] ?? []) {
			if (this.gate) await this.gate;
			if (signal.aborted) return;
			yield c;
		}
	}
	close(): void {}
}

function transport(llm: TextLLM) {
	const t = new LocalCascadeTransport(llm, { python: '/nonexistent' }, () => {});
	const sttEvent = (e: Record<string, unknown>) => (t as unknown as { onSttEvent(e: unknown): void }).onSttEvent(e);
	return { t, sttEvent };
}

const tick = () => new Promise((r) => setTimeout(r, 0));

test('chunker: the first clause goes early once it is 24+ characters, later text by sentence', () => {
	const c = new SpeechChunker();
	assert.deepEqual(c.push('Sure, '), []);
	assert.deepEqual(c.push('the drive takes about six hours, '), ['Sure, the drive takes about six hours,']);
	assert.deepEqual(c.push('give or take, with traffic. Leave'), ['give or take, with traffic.']);
	assert.deepEqual(c.push(' early.'), []);
	assert.deepEqual(c.flush(), ['Leave early.']);
});

test('chunker: a decimal point inside a number is not a sentence end', () => {
	const c = new SpeechChunker();
	assert.deepEqual(c.push('It drifts about 3.'), []);
	assert.deepEqual(c.push('8 centimeters a year. Yes'), ['It drifts about 3.8 centimeters a year.']);
});

test('a transcript starts a turn: text streams out, then text-done and turn-complete', async () => {
	const llm = new FakeLLM([[{ type: 'text', text: 'Hello ' }, { type: 'text', text: 'there.' }]]);
	const { t, sttEvent } = transport(llm);
	const seen: string[] = [];
	t.onInputTranscription = (x) => seen.push(`in:${x}`);
	t.onTextOutput = (x) => seen.push(`out:${x}`);
	t.onTextDone = () => seen.push('text-done');
	t.onTurnComplete = () => seen.push('turn-complete');
	sttEvent({ ev: 'transcript', text: 'hi', stt_ms: 1 });
	await tick();
	await tick();
	assert.deepEqual(seen, ['in:hi', 'out:Hello ', 'out:there.', 'text-done', 'turn-complete']);
	assert.deepEqual(llm.calls[0], [{ role: 'user', content: 'hi' }]);
});

test('a tool call is surfaced, and its result starts the follow-up turn', async () => {
	const llm = new FakeLLM([
		[{ type: 'tool', call: { id: 'c1', name: 'work', args: { task: 'x' } } }],
		[{ type: 'text', text: 'Done.' }],
	]);
	const { t, sttEvent } = transport(llm);
	const tools: string[] = [];
	t.onToolCall = (calls) => tools.push(...calls.map((c) => c.name));
	sttEvent({ ev: 'transcript', text: 'do x' });
	await tick();
	await tick();
	assert.deepEqual(tools, ['work']);
	t.sendToolResult({ id: 'c1', name: 'work', result: { ok: true } });
	await tick();
	await tick();
	assert.equal(llm.calls.length, 2);
	assert.deepEqual(llm.calls[1].at(-1), { role: 'tool', tool_call_id: 'c1', content: '{"ok":true}' });
});

test('speech while the model is still generating interrupts the turn', async () => {
	let release!: () => void;
	const gate = new Promise<void>((r) => (release = r));
	const llm = new FakeLLM([[{ type: 'text', text: 'A long answer.' }]], gate);
	const { t, sttEvent } = transport(llm);
	const seen: string[] = [];
	t.onInterrupted = () => seen.push('interrupted');
	t.onSpeechStarted = () => seen.push('speech');
	t.onTextOutput = () => seen.push('text');
	t.onTurnComplete = () => seen.push('turn-complete');
	sttEvent({ ev: 'transcript', text: 'tell me a story' });
	await tick();
	sttEvent({ ev: 'speech_start' });
	release();
	await tick();
	await tick();
	assert.deepEqual(seen, ['speech', 'interrupted']);
});

test('speech with no turn in flight is not an interruption', () => {
	const { t, sttEvent } = transport(new FakeLLM([]));
	let interrupted = false;
	t.onInterrupted = () => (interrupted = true);
	sttEvent({ ev: 'speech_start' });
	assert.equal(interrupted, false);
});
