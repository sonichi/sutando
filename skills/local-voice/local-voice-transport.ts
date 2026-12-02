/**
 * Local cascaded voice backend for bodhi's VoiceSession (prototype, opt-in).
 *
 *   client PCM16 16 kHz -> [stt_worker.py: webrtcvad endpointing + mlx-whisper]
 *     -> TextLLM (Claude Code CLI with the voice tools over MCP, or any OpenAI-compatible endpoint)
 *     -> text deltas -> [tts_worker.py: Kokoro, clause/sentence chunks] -> PCM16 24 kHz
 *
 * LocalCascadeTransport fills bodhi's LLMTransport seam in text-response mode; LocalKokoroTTS fills
 * the TTSProvider seam. Nothing here is loaded unless voice-agent.json sets `localPipeline.enabled`.
 * Design, measurements and gaps: docs/local-voice-pipeline.md.
 */
import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process';
import { existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { createSdkMcpServer, query, type Query, type SDKMessage, type SDKUserMessage } from '@anthropic-ai/claude-agent-sdk';
import { zodToJsonSchema } from 'bodhi-realtime-agent';
import type { ZodTypeAny } from 'zod';
import type {
	AudioFormatSpec,
	ContentTurn,
	LLMTransport,
	LLMTransportConfig,
	LLMTransportError,
	ReplayItem,
	SessionUpdate,
	ToolDefinition,
	TransportCapabilities,
	TransportToolCall,
	TransportToolResult,
	TTSAudioConfig,
	TTSProvider,
} from 'bodhi-realtime-agent';

const SCRIPTS = join(dirname(fileURLToPath(import.meta.url)), 'scripts');

export interface LocalPipelineConfig {
	enabled?: boolean;
	/** 'claude' (default): the core's Claude Code CLI, the voice tools as its only (MCP) tools. 'openai-compatible': mlx_lm.server, Ollama, LM Studio. */
	llm?: 'claude' | 'openai-compatible';
	llmModel?: string;
	llmBaseUrl?: string;
	/** Silence that ends a user turn. 300 ms measured ~180 ms faster than 500 ms; shorter cuts people off. */
	hangMs?: number;
	sttModel?: string;
	ttsVoice?: string;
	/** Python of the venv with webrtcvad-wheels + mlx-whisper. Default <workspace>/venvs/voice-local. */
	sttPython?: string;
	/** Python of the local-tts venv (mlx-audio + Kokoro). Default <workspace>/venvs/tts. */
	ttsPython?: string;
}

type Log = (msg: string) => void;
type WorkerEvent = Record<string, unknown> & { ev?: string };

/** A long-lived Python worker speaking JSON lines; keeps its model warm between turns. */
class JsonWorker {
	private proc?: ChildProcessWithoutNullStreams;
	private readyWaiters: Array<(e: WorkerEvent) => void> = [];
	constructor(
		private readonly name: string,
		private readonly argv: string[],
		private readonly onEvent: (e: WorkerEvent) => void,
		private readonly log: Log,
	) {}

	start(): Promise<WorkerEvent> {
		if (this.proc) return Promise.resolve({ ev: 'ready' });
		const [cmd, ...args] = this.argv;
		const proc = spawn(cmd, args, { stdio: ['pipe', 'pipe', 'pipe'] });
		this.proc = proc;
		createInterface({ input: proc.stdout }).on('line', (line) => {
			let e: WorkerEvent;
			try {
				e = JSON.parse(line) as WorkerEvent;
			} catch {
				return;
			}
			if (e.ev === 'ready') this.readyWaiters.splice(0).forEach((w) => w(e));
			else this.onEvent(e);
		});
		createInterface({ input: proc.stderr }).on('line', (l) => {
			if (/error|traceback/i.test(l)) this.log(`[local-voice:${this.name}] ${l.slice(0, 300)}`);
		});
		proc.on('exit', (code) => {
			this.log(`[local-voice:${this.name}] exited (${code})`);
			this.proc = undefined;
			this.onEvent({ ev: 'exit', code });
		});
		return new Promise((resolve, reject) => {
			this.readyWaiters.push(resolve);
			proc.on('error', reject);
		});
	}

	send(msg: Record<string, unknown>): void {
		if (this.proc?.stdin.writable) this.proc.stdin.write(`${JSON.stringify(msg)}\n`);
	}

	stop(): void {
		this.send({ op: 'quit' });
		const p = this.proc;
		setTimeout(() => p?.kill(), 3_000).unref();
	}
}

// ---------------------------------------------------------------- LLM step (pluggable)

export type ChatMessage =
	| { role: 'user' | 'system'; content: string }
	| { role: 'assistant'; content: string; tool_calls?: Array<{ id: string; type: 'function'; function: { name: string; arguments: string } }> }
	| { role: 'tool'; tool_call_id: string; content: string };

export type LLMChunk = { type: 'text'; text: string } | { type: 'tool'; call: TransportToolCall };

export interface TextLLM {
	readonly supportsTools: boolean;
	stream(system: string, messages: ChatMessage[], tools: ToolDefinition[], signal: AbortSignal): AsyncGenerator<LLMChunk>;
	/** Start whatever the first turn would otherwise wait for (a process, a connection). */
	warm?(system: string, tools?: ToolDefinition[]): void;
	close(): void;
}

/** Any OpenAI-compatible /chat/completions endpoint, streamed; tool calls via function calling. */
export class OpenAICompatLLM implements TextLLM {
	readonly supportsTools = true;
	constructor(private readonly baseUrl: string, private readonly model: string) {}

	async *stream(system: string, messages: ChatMessage[], tools: ToolDefinition[], signal: AbortSignal): AsyncGenerator<LLMChunk> {
		const body = {
			model: this.model,
			stream: true,
			messages: [{ role: 'system', content: system }, ...messages],
			...(tools.length
				? { tools: tools.map((t) => ({ type: 'function', function: { name: t.name, description: t.description, parameters: zodToJsonSchema(t.parameters) } })) }
				: {}),
		};
		const res = await fetch(`${this.baseUrl.replace(/\/$/, '')}/chat/completions`, {
			method: 'POST',
			headers: { 'content-type': 'application/json' },
			body: JSON.stringify(body),
			signal,
		});
		if (!res.ok || !res.body) throw new Error(`LLM endpoint answered ${res.status}`);
		const calls = new Map<number, { id: string; name: string; args: string }>();
		const decoder = new TextDecoder();
		let pending = '';
		for await (const part of res.body as unknown as AsyncIterable<Uint8Array>) {
			pending += decoder.decode(part, { stream: true });
			const lines = pending.split('\n');
			pending = lines.pop() ?? '';
			for (const raw of lines) {
				const line = raw.trim();
				if (!line.startsWith('data:') || line.endsWith('[DONE]')) continue;
				const delta = JSON.parse(line.slice(5))?.choices?.[0]?.delta ?? {};
				if (delta.content) yield { type: 'text', text: delta.content as string };
				for (const tc of (delta.tool_calls ?? []) as Array<{ index: number; id?: string; function?: { name?: string; arguments?: string } }>) {
					const c = calls.get(tc.index) ?? { id: tc.id ?? `call_${tc.index}_${Date.now()}`, name: '', args: '' };
					c.name += tc.function?.name ?? '';
					c.args += tc.function?.arguments ?? '';
					calls.set(tc.index, c);
				}
			}
		}
		for (const c of calls.values()) {
			let args: Record<string, unknown> = {};
			try {
				args = c.args ? JSON.parse(c.args) : {};
			} catch {
				/* a malformed argument string reaches the tool as {} and fails its validation */
			}
			yield { type: 'tool', call: { id: c.id, name: c.name, args } };
		}
	}

	close(): void {}
}

/** A push-fed async iterable: the CLI's input stream, as the Agent SDK takes it. */
class Inbox<T> implements AsyncIterable<T> {
	private items: T[] = [];
	private wake?: () => void;
	private closed = false;
	push(item: T): void {
		this.items.push(item);
		this.wake?.();
	}
	close(): void {
		this.closed = true;
		this.wake?.();
	}
	async *[Symbol.asyncIterator](): AsyncIterator<T> {
		for (;;) {
			while (this.items.length) yield this.items.shift()!;
			if (this.closed) return;
			await new Promise<void>((r) => (this.wake = r));
			this.wake = undefined;
		}
	}
}

/** The MCP input shape the Agent SDK takes: the voice tool's own zod object, unwrapped. */
export function zodShape(schema: unknown): Record<string, ZodTypeAny> | undefined {
	let s = schema as { shape?: unknown; _def?: { schema?: unknown; innerType?: unknown } } | undefined;
	for (let i = 0; i < 4 && s; i++) {
		if (s.shape && typeof s.shape === 'object') return s.shape as Record<string, ZodTypeAny>;
		s = (s._def?.schema ?? s._def?.innerType) as typeof s;
	}
	return undefined;
}

function findOnPath(cmd: string): string | undefined {
	for (const dir of (process.env.PATH ?? '').split(':')) {
		if (dir && existsSync(join(dir, cmd))) return join(dir, cmd);
	}
	return undefined;
}

const INTERRUPTED = 'Not run: the user interrupted.';
type CallToolResult = { content: Array<{ type: 'text'; text: string }>; isError?: boolean };
type CliEvent = SDKMessage | { type: 'tool_call'; call: TransportToolCall } | { type: 'exit' };

/**
 * The core's Claude Code CLI kept alive through the Agent SDK, so a turn pays the API's first token
 * and not a process start. The session's voice tools reach the CLI as an in-process MCP server and
 * are its only tools. A call suspends the CLI's turn inside the MCP handler: stream() yields it and
 * returns, and the next stream(), whose history carries the result, resumes that same turn.
 */
export class ClaudeCliLLM implements TextLLM {
	readonly supportsTools = true;
	private q?: Query;
	private inbox?: Inbox<SDKUserMessage>;
	private abortCtl?: AbortController;
	private key = '';
	private sent = 0;
	private nextCall = 0;
	/** A user message went to the CLI and its result has not come back. */
	private turnOpen = false;
	private readonly events: CliEvent[] = [];
	private wake?: () => void;
	private readonly pending = new Map<string, (r: CallToolResult) => void>();
	private idle: Promise<void> = Promise.resolve();

	constructor(
		private readonly model: string,
		private readonly log: Log,
		private readonly opts: { executable?: string; startQuery?: typeof query } = {},
	) {}

	private push(e: CliEvent): void {
		this.events.push(e);
		this.wake?.();
	}

	private async next(): Promise<CliEvent> {
		while (!this.events.length) await new Promise<void>((r) => (this.wake = r));
		return this.events.shift()!;
	}

	private ensure(system: string, tools: ToolDefinition[]): void {
		const key = `${system}\0${tools.map((t) => t.name).join(',')}`;
		if (this.q && key === this.key) return;
		this.close();
		this.key = key;
		this.sent = 0;
		const defs = tools.flatMap((t) => {
			const shape = zodShape(t.parameters);
			if (!shape) {
				this.log(`[local-voice] tool ${t.name} has no object schema; not offered to Claude`);
				return [];
			}
			const handler = (args: Record<string, unknown>) =>
				new Promise<CallToolResult>((resolve) => {
					const id = `cc_${++this.nextCall}`;
					this.pending.set(id, resolve);
					this.push({ type: 'tool_call', call: { id, name: t.name, args } });
				});
			return [{ name: t.name, description: t.description, inputSchema: shape, handler }];
		});
		const inbox = new Inbox<SDKUserMessage>();
		const abortCtl = new AbortController();
		const q = (this.opts.startQuery ?? query)({
			prompt: inbox,
			options: {
				model: this.model,
				systemPrompt: system,
				pathToClaudeCodeExecutable: this.opts.executable ?? findOnPath('claude'),
				tools: [],
				...(defs.length
					? {
						mcpServers: { voice: createSdkMcpServer({ name: 'voice', version: '1.0.0', tools: defs }) },
						allowedTools: defs.map((d) => `mcp__voice__${d.name}`),
					}
					: {}),
				strictMcpConfig: true,
				settingSources: [],
				permissionMode: 'dontAsk',
				includePartialMessages: true,
				persistSession: false,
				extraArgs: { 'disable-slash-commands': null },
				abortController: abortCtl,
			},
		});
		this.q = q;
		this.inbox = inbox;
		this.abortCtl = abortCtl;
		void (async () => {
			try {
				for await (const m of q) if (this.q === q) this.push(m);
			} catch (err) {
				if (this.q === q) this.log(`[local-voice:claude] ${(err as Error).message.slice(0, 300)}`);
			}
			if (this.q === q) {
				this.q = undefined;
				this.push({ type: 'exit' });
			}
		})();
	}

	warm(system: string, tools: ToolDefinition[] = []): void {
		this.ensure(system, tools);
	}

	private resolveAll(text: string): void {
		for (const [id, resolve] of this.pending) {
			this.pending.delete(id);
			resolve({ content: [{ type: 'text', text }], isError: true });
		}
	}

	/** Ends an open turn nobody will hear the rest of: the user spoke over a pending tool call. */
	private async discardTurn(): Promise<void> {
		void this.q?.interrupt().catch(() => {});
		this.resolveAll(INTERRUPTED);
		while (this.turnOpen) {
			const e = await this.next();
			if (e.type === 'tool_call') this.resolveAll(INTERRUPTED);
			if (e.type === 'result' || e.type === 'exit') this.turnOpen = false;
		}
	}

	async *stream(system: string, messages: ChatMessage[], tools: ToolDefinition[], signal: AbortSignal): AsyncGenerator<LLMChunk> {
		// One reader of the CLI at a time: a superseded turn drains to its result before the next starts.
		const prev = this.idle;
		let done!: () => void;
		this.idle = new Promise<void>((r) => (done = r));
		try {
			await prev;
			yield* this.turn(system, messages, tools, signal);
		} finally {
			done();
		}
	}

	private async *turn(system: string, messages: ChatMessage[], tools: ToolDefinition[], signal: AbortSignal): AsyncGenerator<LLMChunk> {
		this.ensure(system, tools);
		const fresh = messages.slice(this.sent);
		this.sent = messages.length;
		const parts: string[] = [];
		for (const m of fresh) {
			if (m.role === 'tool') {
				const resolve = this.pending.get(m.tool_call_id);
				this.pending.delete(m.tool_call_id);
				if (resolve) resolve({ content: [{ type: 'text', text: m.content }] });
				else parts.push(`[A tool call finished after its turn ended. Result: ${m.content}]`);
			} else if (m.role === 'user') parts.push(m.content);
		}
		if (parts.length) {
			// A turn still open here was held on a tool result that came silent, late or not at all.
			if (this.turnOpen) await this.discardTurn();
			this.inbox!.push({ type: 'user', message: { role: 'user', content: parts.join('\n') }, parent_tool_use_id: null, session_id: '' });
			this.turnOpen = true;
		}
		const onAbort = () => {
			void this.q?.interrupt().catch(() => {});
			this.resolveAll(INTERRUPTED);
		};
		signal.addEventListener('abort', onAbort, { once: true });
		try {
			while (this.turnOpen) {
				const e = await this.next();
				if (e.type === 'result' || e.type === 'exit') {
					this.turnOpen = false;
				} else if (e.type === 'tool_call') {
					// An aborted turn still drains to its result, so the next turn starts clean.
					if (signal.aborted) {
						this.resolveAll(INTERRUPTED);
						continue;
					}
					yield { type: 'tool', call: e.call };
					// Parallel calls the CLI already made go out with this one; the turn waits for their results.
					while (this.events[0]?.type === 'tool_call') yield { type: 'tool', call: (this.events.shift() as { call: TransportToolCall }).call };
					return;
				} else if (e.type === 'stream_event' && !signal.aborted) {
					const delta = (e.event as { delta?: { type?: string; text?: string } }).delta;
					if (delta?.type === 'text_delta' && delta.text) yield { type: 'text', text: delta.text };
				}
			}
		} finally {
			signal.removeEventListener('abort', onAbort);
		}
	}

	close(): void {
		this.resolveAll('Not run: the voice session ended.');
		this.inbox?.close();
		this.abortCtl?.abort();
		this.q = undefined;
		this.inbox = undefined;
		this.turnOpen = false;
		this.events.length = 0;
	}
}

// ---------------------------------------------------------------- transport

const CAPABILITIES: TransportCapabilities = {
	messageTruncation: false,
	turnDetection: true,
	userTranscription: true,
	inPlaceSessionUpdate: true,
	sessionResumption: false,
	contextCompression: false,
	groundingMetadata: false,
	textResponseModality: true,
	parallelToolCalls: true,
	explicitGenerationTrigger: true,
	playbackGatedTurnComplete: false,
	frameworkOwnsInterrupt: false,
	bufferedUncancellableAudio: false,
};

export class LocalCascadeTransport implements LLMTransport {
	readonly capabilities = CAPABILITIES;
	readonly audioFormat: AudioFormatSpec = { inputSampleRate: 16000, outputSampleRate: 24000, channels: 1, bitDepth: 16, encoding: 'pcm' };
	isConnected = false;

	private readonly stt: JsonWorker;
	private instructions = '';
	private tools: ToolDefinition[] = [];
	private history: ChatMessage[] = [];
	private abort?: AbortController;
	private generation = 0;
	private serverTurn = 0;
	private awaitingTools = new Set<string>();

	onAudioOutput?: (base64Data: string) => void;
	onToolCall?: (calls: TransportToolCall[]) => void;
	onToolCallCancel?: (ids: string[]) => void;
	onTurnComplete?: (serverTurnId?: number) => void;
	onInterrupted?: (serverTurnId?: number) => void;
	onInputTranscription?: (text: string) => void;
	onOutputTranscription?: (text: string) => void;
	onSessionReady?: (sessionId: string) => void;
	onError?: (error: LLMTransportError) => void;
	onClose?: (code?: number, reason?: string) => void;
	onModelTurnStart?: (generationId?: string) => void;
	onGenerationStart?: (generationId: string) => void;
	onGenerationEnd?: (generationId: string, reason: 'generationComplete' | 'interrupted' | 'superseded' | 'disconnected') => void;
	onTextOutput?: (text: string) => void;
	onTextDone?: () => void;
	onSpeechStarted?: () => void;
	onUserSpeechStopped?: () => void;

	constructor(
		private readonly llm: TextLLM,
		opts: { python: string; model?: string; hangMs?: number },
		private readonly log: Log = console.log,
	) {
		this.stt = new JsonWorker(
			'stt',
			[opts.python, join(SCRIPTS, 'stt_worker.py'), '--hang-ms', String(opts.hangMs ?? 300), ...(opts.model ? ['--model', opts.model] : [])],
			(e) => this.onSttEvent(e),
			log,
		);
	}

	async connect(config?: LLMTransportConfig): Promise<void> {
		if (config?.instructions !== undefined) this.instructions = config.instructions;
		if (config?.tools) this.tools = config.tools;
		if (this.tools.length && !this.llm.supportsTools) {
			this.log(`[local-voice] LLM backend has no tool calls: ${this.tools.length} voice tools unavailable this session`);
		}
		this.llm.warm?.(this.instructions, this.tools);
		const ready = await this.stt.start();
		this.log(`[local-voice] STT ready (load ${String(ready.load_ms ?? '?')} ms)`);
		this.isConnected = true;
		this.onSessionReady?.(`local-${Date.now()}`);
	}

	async disconnect(): Promise<void> {
		this.cancelGeneration('disconnected');
		this.stt.stop();
		this.llm.close();
		this.isConnected = false;
	}

	async reconnect(): Promise<void> {
		// The conversation lives in this process, so a reconnect only needs the worker back.
		await this.connect();
	}

	replayHistory(items: readonly ReplayItem[]): void {
		for (const it of items) if (it.type === 'text') this.history.push({ role: it.role, content: it.text });
	}

	sendAudio(base64Data: string): void {
		this.stt.send({ op: 'audio', pcm: base64Data });
	}

	commitAudio(): void {}

	clearAudio(): void {
		this.stt.send({ op: 'reset' });
	}

	async cancelResponse(): Promise<void> {
		this.cancelGeneration('interrupted');
	}

	updateSession(config: SessionUpdate): void {
		if (config.instructions !== undefined) this.instructions = config.instructions;
		if (config.tools) this.tools = config.tools;
	}

	async transferSession(config: SessionUpdate): Promise<void> {
		this.updateSession(config);
	}

	sendContent(turns: ContentTurn[], turnComplete = true): void {
		for (const t of turns) this.history.push({ role: t.role, content: t.text });
		if (turnComplete && turns.at(-1)?.role === 'user') void this.respond();
	}

	sendLiveText(turns: ContentTurn[]): boolean {
		if (!turns.some((t) => t.text.trim())) return false;
		this.sendContent(turns, true);
		return true;
	}

	sendFile(_base64Data: string, mimeType: string): void {
		this.log(`[local-voice] dropped ${mimeType} input: the local pipeline has no vision`);
	}

	sendToolResult(result: TransportToolResult): void {
		const content = typeof result.result === 'string' ? result.result : JSON.stringify(result.result ?? null);
		this.history.push({ role: 'tool', tool_call_id: result.id, content });
		this.awaitingTools.delete(result.id);
		if (!this.awaitingTools.size && result.scheduling !== 'silent') void this.respond();
	}

	triggerGeneration(instructions?: string): void {
		void this.respond(instructions);
	}

	private onSttEvent(e: WorkerEvent): void {
		if (e.ev === 'speech_start') {
			this.onSpeechStarted?.();
			if (this.abort) {
				// Barge-in while the LLM is still producing: stop it. TTS already playing is cancelled by
				// VoiceSession on onSpeechStarted/onInterrupted.
				this.cancelGeneration('interrupted');
				this.onInterrupted?.(this.serverTurn);
			}
		} else if (e.ev === 'speech_end') {
			this.onUserSpeechStopped?.();
		} else if (e.ev === 'transcript') {
			const text = String(e.text ?? '').trim();
			if (!text) return;
			this.log(`[local-voice] heard (${String(e.stt_ms)} ms STT): ${text.slice(0, 120)}`);
			this.onInputTranscription?.(text);
			this.history.push({ role: 'user', content: text });
			void this.respond();
		} else if (e.ev === 'exit' && this.isConnected) {
			this.isConnected = false;
			this.onError?.({ error: new Error('local STT worker exited'), recoverable: true });
			this.onClose?.(1011, 'stt worker exited');
		}
	}

	private cancelGeneration(reason: 'interrupted' | 'superseded' | 'disconnected'): void {
		if (!this.abort) return;
		this.abort.abort();
		this.abort = undefined;
		this.onGenerationEnd?.(`g${this.generation}`, reason);
	}

	private async respond(extraInstructions?: string): Promise<void> {
		this.cancelGeneration('superseded');
		const ctl = new AbortController();
		this.abort = ctl;
		const gen = `g${++this.generation}`;
		this.serverTurn += 1;
		this.onModelTurnStart?.(gen);
		this.onGenerationStart?.(gen);
		const system = extraInstructions ? `${this.instructions}\n\n${extraInstructions}` : this.instructions;
		let text = '';
		const calls: TransportToolCall[] = [];
		const t0 = Date.now();
		try {
			for await (const c of this.llm.stream(system, this.history, this.tools, ctl.signal)) {
				if (ctl.signal.aborted) return;
				if (c.type === 'text') {
					if (!text) this.log(`[local-voice] LLM first token ${Date.now() - t0} ms`);
					text += c.text;
					this.onTextOutput?.(c.text);
				} else calls.push(c.call);
			}
		} catch (err) {
			if (ctl.signal.aborted) return;
			this.onError?.({ error: err as Error, recoverable: true });
		}
		if (ctl.signal.aborted) return;
		this.abort = undefined;
		if (text || calls.length) {
			this.history.push({
				role: 'assistant',
				content: text,
				...(calls.length
					? { tool_calls: calls.map((c) => ({ id: c.id, type: 'function' as const, function: { name: c.name, arguments: JSON.stringify(c.args) } })) }
					: {}),
			});
		}
		this.onTextDone?.();
		if (calls.length) {
			calls.forEach((c) => this.awaitingTools.add(c.id));
			this.onToolCall?.(calls);
		}
		this.onTurnComplete?.(this.serverTurn);
		this.onGenerationEnd?.(gen, 'generationComplete');
	}
}

// ---------------------------------------------------------------- TTS

/** Splits streamed text into speakable chunks: the first clause early (24+ chars), then sentences. */
export class SpeechChunker {
	private buf = '';
	private first = true;
	push(text: string): string[] {
		this.buf += text;
		const out: string[] = [];
		for (;;) {
			const re = this.first ? /[.!?,;:](\s|$)/g : /[.!?](\s|$)/g;
			let m: RegExpExecArray | null;
			let cut = -1;
			while ((m = re.exec(this.buf))) {
				if (!this.first || m.index + 1 >= 24 || /[.!?]/.test(m[0][0])) {
					cut = m.index + 1;
					break;
				}
			}
			if (cut < 0 || cut >= this.buf.length) break;
			out.push(this.buf.slice(0, cut).trim());
			this.buf = this.buf.slice(cut);
			this.first = false;
		}
		return out.filter(Boolean);
	}
	flush(): string[] {
		const rest = this.buf.trim();
		this.buf = '';
		this.first = true;
		return rest ? [rest] : [];
	}
}

export class LocalKokoroTTS implements TTSProvider {
	onAudio?: (base64Pcm: string, durationMs: number, requestId: number) => void;
	onDone?: (requestId: number) => void;
	onError?: (error: Error, fatal: boolean) => void;

	private readonly worker: JsonWorker;
	private nextJob = 1;
	private readonly jobOwner = new Map<number, number>();
	private readonly open = new Map<number, { chunker: SpeechChunker; outstanding: number; flushed: boolean }>();

	constructor(opts: { python: string; voice?: string }, log: Log = console.log) {
		this.worker = new JsonWorker(
			'tts',
			[opts.python, join(SCRIPTS, 'tts_worker.py'), ...(opts.voice ? ['--voice', opts.voice] : [])],
			(e) => this.onWorkerEvent(e),
			log,
		);
	}

	configure(_preferred: TTSAudioConfig): TTSAudioConfig {
		return { sampleRate: 24000, bitDepth: 16, channels: 1, encoding: 'pcm' };
	}

	async start(): Promise<void> {
		await this.worker.start();
	}

	async stop(): Promise<void> {
		this.worker.stop();
	}

	synthesize(text: string, requestId: number, options?: { flush?: boolean }): void {
		let req = this.open.get(requestId);
		if (!req) this.open.set(requestId, (req = { chunker: new SpeechChunker(), outstanding: 0, flushed: false }));
		const chunks = req.chunker.push(text);
		if (options?.flush) {
			chunks.push(...req.chunker.flush());
			req.flushed = true;
		}
		for (const c of chunks) {
			const job = this.nextJob++;
			this.jobOwner.set(job, requestId);
			req.outstanding += 1;
			this.worker.send({ op: 'say', id: job, text: c });
		}
		this.maybeDone(requestId);
	}

	cancel(): void {
		this.worker.send({ op: 'cancel' });
		this.jobOwner.clear();
		this.open.clear();
	}

	private maybeDone(requestId: number): void {
		const req = this.open.get(requestId);
		if (req?.flushed && req.outstanding === 0) {
			this.open.delete(requestId);
			this.onDone?.(requestId);
		}
	}

	private onWorkerEvent(e: WorkerEvent): void {
		const owner = this.jobOwner.get(Number(e.id));
		if (e.ev === 'exit') {
			this.onError?.(new Error('local TTS worker exited'), true);
			return;
		}
		if (owner === undefined) return; // a cancelled job's late output
		if (e.ev === 'audio') this.onAudio?.(String(e.pcm), Number(e.ms) || 0, owner);
		else if (e.ev === 'error') this.onError?.(new Error(String(e.message)), false);
		else if (e.ev === 'done') {
			this.jobOwner.delete(Number(e.id));
			const req = this.open.get(owner);
			if (req) req.outstanding -= 1;
			this.maybeDone(owner);
		}
	}
}

/** Builds the transport + TTS pair from voice-agent.json's `localPipeline` block. */
export function createLocalVoiceBackend(cfg: LocalPipelineConfig, workspaceDir: string, log: Log = console.log) {
	const sttPython = cfg.sttPython || join(workspaceDir, 'venvs', 'voice-local', 'bin', 'python');
	const ttsPython = cfg.ttsPython || join(workspaceDir, 'venvs', 'tts', 'bin', 'python');
	const llm: TextLLM =
		cfg.llm === 'openai-compatible'
			? new OpenAICompatLLM(cfg.llmBaseUrl || 'http://127.0.0.1:8080/v1', cfg.llmModel || 'default')
			: new ClaudeCliLLM(cfg.llmModel || 'haiku', log);
	return {
		transport: new LocalCascadeTransport(llm, { python: sttPython, model: cfg.sttModel, hangMs: cfg.hangMs }, log),
		ttsProvider: new LocalKokoroTTS({ python: ttsPython, voice: cfg.ttsVoice }, log),
	};
}
