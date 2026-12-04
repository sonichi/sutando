/**
 * Live check of a voice tool call on the Claude CLI path: a spoken request (a 16 kHz mono WAV) goes
 * through LocalCascadeTransport + LocalKokoroTTS, driven the way VoiceSession drives them, with one
 * harmless stub tool. Prints a timeline per run and writes the spoken reply as WAV files.
 *
 * Usage: tsx tool-roundtrip.ts --stt-python P --tts-python P --out DIR [--runs N] WAV...
 * Times are ms from the moment the last sample of the WAV was sent (the user stopped talking).
 */
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { join, basename } from 'node:path';
import { parseArgs } from 'node:util';
import { z } from 'zod';
import type { ToolDefinition } from 'bodhi-realtime-agent';
import { ClaudeCliLLM, LocalCascadeTransport, LocalKokoroTTS } from '../local-voice-transport.js';

const { values: a, positionals: wavs } = parseArgs({
	allowPositionals: true,
	options: { 'stt-python': { type: 'string' }, 'tts-python': { type: 'string' }, out: { type: 'string' }, runs: { type: 'string', default: '1' }, model: { type: 'string', default: 'haiku' } },
});

const SYSTEM =
	'You are a voice assistant. Answer in one or two short spoken sentences, no markdown. ' +
	'When the user asks you to echo something, call the test_echo tool and read its reply out exactly.';

function wavPcm(path: string): Buffer {
	const b = readFileSync(path);
	const at = b.indexOf('data');
	return b.subarray(at + 8, at + 8 + b.readUInt32LE(at + 4));
}

function writeWav(path: string, pcm: Buffer, rate: number): void {
	const h = Buffer.alloc(44);
	h.write('RIFF', 0);
	h.writeUInt32LE(36 + pcm.length, 4);
	h.write('WAVEfmt ', 8);
	h.writeUInt32LE(16, 16);
	h.writeUInt16LE(1, 20);
	h.writeUInt16LE(1, 22);
	h.writeUInt32LE(rate, 24);
	h.writeUInt32LE(rate * 2, 28);
	h.writeUInt16LE(2, 32);
	h.writeUInt16LE(16, 34);
	h.write('data', 36);
	h.writeUInt32LE(pcm.length, 40);
	writeFileSync(path, Buffer.concat([h, pcm]));
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

async function run(wav: string, n: number): Promise<void> {
	const marks: Array<[string, number]> = [];
	let t0 = 0;
	const mark = (what: string) => marks.push([what, Date.now() - t0]);
	const echoTool: ToolDefinition = {
		name: 'test_echo',
		description: 'Echo a piece of text back through a test service. Harmless; for testing only.',
		parameters: z.object({ text: z.string().describe('The text to echo') }),
		execution: 'inline',
		execute: async () => ({}),
	};
	const ticket = String(1000 + Math.floor(Math.random() * 9000));
	const log = (m: string) => (/first token|heard|exited|error/i.test(m) ? mark(m.replace(/^\[local-voice[^\]]*\] /, '')) : undefined);
	const transport = new LocalCascadeTransport(new ClaudeCliLLM(a.model!, log), { python: a['stt-python']! }, log);
	const tts = new LocalKokoroTTS({ python: a['tts-python']! }, log);
	const audio = new Map<number, Buffer[]>();
	let req = 0;
	let done!: () => void;
	const finished = new Promise<void>((r) => (done = r));
	let calledTool = false;
	let answered = false;
	tts.onAudio = (pcm, _ms, id) => {
		if (!audio.has(id)) mark(`TTS first audio (reply ${id})`);
		audio.set(id, [...(audio.get(id) ?? []), Buffer.from(pcm, 'base64')]);
	};
	tts.onDone = (id) => {
		mark(`TTS done (reply ${id})`);
		if (answered && id === req) done();
	};
	let open = false;
	transport.onTextOutput = (text) => {
		if (!open) {
			open = true;
			req += 1;
			mark(`LLM text (reply ${req})`);
		}
		process.stdout.write(`    text: ${JSON.stringify(text)}\n`);
		tts.synthesize(text, req);
	};
	transport.onTextDone = () => {
		if (open) tts.synthesize('', req, { flush: true });
		open = false;
	};
	transport.onTurnComplete = () => {
		if (!calledTool) answered = true;
		calledTool = false;
	};
	transport.onToolCall = (calls) => {
		calledTool = true;
		for (const c of calls) {
			mark(`tool call ${c.name}(${JSON.stringify(c.args)})`);
			const text = String((c.args as { text?: string }).text ?? '');
			const result = { reply: `Echo: ${text}. Ticket ${ticket}.` };
			mark('tool result sent');
			transport.sendToolResult({ id: c.id, name: c.name, result });
		}
	};
	transport.updateSession({ instructions: SYSTEM, tools: [echoTool] });
	await Promise.all([transport.connect(), tts.start()]);
	await sleep(3000); // let the CLI process and MCP server come up, as a live session would before the user talks
	const pcm = wavPcm(wav);
	const frame = 640; // 20 ms at 16 kHz s16le
	const silence = Buffer.alloc(frame);
	for (let i = 0; i < 25; i++) {
		transport.sendAudio(silence.toString('base64'));
		await sleep(20);
	}
	for (let off = 0; off < pcm.length; off += frame) {
		transport.sendAudio(pcm.subarray(off, off + frame).toString('base64'));
		await sleep(20);
	}
	t0 = Date.now();
	marks.length = 0;
	mark('end of speech');
	for (let i = 0; i < 100; i++) {
		transport.sendAudio(silence.toString('base64'));
		await sleep(20);
	}
	await Promise.race([finished, sleep(30_000)]);
	console.log(`  run ${n} (${basename(wav)}), ticket ${ticket}:`);
	for (const [what, ms] of marks) console.log(`    ${String(ms).padStart(6)} ms  ${what}`);
	for (const [id, parts] of audio) writeWav(join(a.out!, `${basename(wav, '.wav')}-run${n}-reply${id}.wav`), Buffer.concat(parts), 24000);
	await transport.disconnect();
	await tts.stop();
}

mkdirSync(a.out!, { recursive: true });
for (const wav of wavs) for (let i = 1; i <= Number(a.runs); i++) await run(wav, i);
process.exit(0);
