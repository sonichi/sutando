/**
 * The local voice backend's turn logic, without its Python workers: the speech chunker, a transcript
 * starting a model turn, tool calls round-tripping, and barge-in cancelling a turn still generating;
 * and the Claude CLI path's MCP tool bridge against a stand-in for the CLI process.
 */

import { test } from 'node:test';
import assert from 'node:assert/strict';

import { z } from 'zod';

import {
	ClaudeCliLLM,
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

// ---- Claude CLI path: the voice tools reach the CLI as an in-process MCP server (Agent SDK).

type McpCall = (req: unknown, extra: unknown) => Promise<{ content: Array<{ text: string }>; isError?: boolean }>;

/**
 * Stands in for the CLI process behind the SDK's query(): reads the user messages it is fed and, per
 * turn, calls the voice MCP server the real way (its tools/call request handler, zod validation and
 * all) when the script says so.
 */
function fakeCli(turn: (text: string, callTool: (name: string, args: unknown) => Promise<string>, say: (t: string) => void) => Promise<void>) {
	const seen = { options: undefined as Record<string, any> | undefined, users: [] as string[], interrupts: 0, tools: [] as any[] };
	const startQuery = ((params: { prompt: AsyncIterable<{ message: { content: string } }>; options: Record<string, any> }) => {
		seen.options = params.options;
		const server = params.options.mcpServers?.voice?.instance?.server as { _requestHandlers: Map<string, McpCall> } | undefined;
		const out: unknown[] = [];
		let wake: (() => void) | undefined;
		const emit = (m: unknown) => {
			out.push(m);
			wake?.();
		};
		const callTool = async (name: string, args: unknown) => {
			const r = await server!._requestHandlers.get('tools/call')!({ method: 'tools/call', params: { name, arguments: args } }, { signal: new AbortController().signal });
			return `${r.isError ? 'ERROR ' : ''}${r.content.map((c) => c.text).join('')}`;
		};
		void (async () => {
			if (server) seen.tools = ((await server._requestHandlers.get('tools/list')!({ method: 'tools/list', params: {} }, {})) as unknown as { tools: any[] }).tools;
			for await (const m of params.prompt) {
				seen.users.push(m.message.content);
				await turn(m.message.content, callTool, (t) => emit({ type: 'stream_event', event: { delta: { type: 'text_delta', text: t } } }));
				emit({ type: 'result', subtype: 'success' });
			}
		})();
		return {
			async *[Symbol.asyncIterator]() {
				for (;;) {
					while (out.length) yield out.shift();
					await new Promise<void>((r) => (wake = r));
				}
			},
			interrupt: async () => {
				seen.interrupts += 1;
			},
		};
	}) as unknown as NonNullable<ConstructorParameters<typeof ClaudeCliLLM>[2]>['startQuery'];
	return { seen, startQuery };
}

const echoTool = {
	name: 'echo',
	description: 'Echo text back (test tool).',
	parameters: z.object({ text: z.string().describe('What to echo') }),
	execution: 'inline' as const,
	execute: async () => ({}),
};

const settle = async () => {
	for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 1));
};

test('claude path: the voice tools are the CLI\'s only tools, offered over MCP with their own schema', async () => {
	const { seen, startQuery } = fakeCli(async () => {});
	const llm = new ClaudeCliLLM('haiku', () => {}, { executable: '/bin/true', startQuery });
	llm.warm('sys', [echoTool]);
	await settle();
	assert.deepEqual(seen.options?.tools, []);
	assert.deepEqual(seen.options?.allowedTools, ['mcp__voice__echo']);
	assert.equal(seen.options?.permissionMode, 'dontAsk');
	assert.deepEqual(seen.options?.settingSources, []);
	assert.deepEqual(seen.options?.extraArgs, { 'disable-slash-commands': null });
	assert.deepEqual(seen.tools.map((t) => t.name), ['echo']);
	assert.deepEqual(seen.tools[0].inputSchema.required, ['text']);
	assert.equal(seen.tools[0].inputSchema.properties.text.description, 'What to echo');
	llm.close();
});

test('claude path: a tool call round-trips through the transport and the same CLI turn speaks its result', async () => {
	const { seen, startQuery } = fakeCli(async (_text, callTool, say) => {
		say('Let me check. ');
		const r = await callTool('echo', { text: 'banana' });
		say(`It said ${r}.`);
	});
	const { t, sttEvent } = transport(new ClaudeCliLLM('haiku', () => {}, { executable: '/bin/true', startQuery }));
	t.updateSession({ instructions: 'sys', tools: [echoTool] });
	const said: string[] = [];
	const calls: Array<{ id: string; name: string; args: unknown }> = [];
	t.onTextOutput = (x) => said.push(x);
	t.onToolCall = (c) => calls.push(...c);
	sttEvent({ ev: 'transcript', text: 'echo banana' });
	await settle();
	assert.deepEqual(said, ['Let me check. ']);
	assert.equal(calls.length, 1);
	assert.equal(calls[0].name, 'echo');
	assert.deepEqual(calls[0].args, { text: 'banana' });
	t.sendToolResult({ id: calls[0].id, name: 'echo', result: { echoed: 'banana' } });
	await settle();
	assert.deepEqual(said, ['Let me check. ', 'It said {"echoed":"banana"}.']);
	assert.deepEqual(seen.users, ['echo banana']);
});

test('claude path: speaking over a pending tool call ends that turn and starts a new one', async () => {
	const results: string[] = [];
	const { seen, startQuery } = fakeCli(async (text, callTool, say) => {
		if (text === 'echo banana') results.push(await callTool('echo', { text: 'banana' }));
		else say('OK.');
	});
	const { t, sttEvent } = transport(new ClaudeCliLLM('haiku', () => {}, { executable: '/bin/true', startQuery }));
	t.updateSession({ instructions: 'sys', tools: [echoTool] });
	const said: string[] = [];
	t.onTextOutput = (x) => said.push(x);
	sttEvent({ ev: 'transcript', text: 'echo banana' });
	await settle();
	sttEvent({ ev: 'transcript', text: 'never mind' });
	await settle();
	assert.deepEqual(results, ['ERROR Not run: the user interrupted.']);
	assert.equal(seen.interrupts, 1);
	assert.deepEqual(seen.users, ['echo banana', 'never mind']);
	assert.deepEqual(said, ['OK.']);
});
