/**
 * What the voice agent writes into its log: when, who, how long and which id, never the words.
 *
 * The source check reads every log call of the files below and asks what each logged value is. A size,
 * a count, a time or a fixed word passes by its form; any other value has to stand in KNOWN_SAFE, so a
 * new one is a decision and not an accident.
 */
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';
import { CartesiaSTTProvider } from '../src/cartesia-stt-provider.js';
import { openUrlTool } from '../src/browser-tools.js';
import { RelayAgent, createVoiceTaskStore } from '../src/relay-agent.js';
import { createGeminiWorkCheck } from '../src/work-request-check.js';
import { phoneErrorForLog } from '../skills/phone-conversation/scripts/log-error.js';

const src = (name: string) => fileURLToPath(new URL(`../src/${name}`, import.meta.url));

// file -> values that are no words of anybody: ids, states, models, paths, and errors of this program.
const KNOWN_SAFE: Record<string, readonly string[]> = {
	'voice-agent.ts': [
		// ids, names of parts, states and settings
		'process.platform', 'name', 'res.holderPid', 'WORKSPACE_DIR', 'PIDFILE', 'VOICE_AGENT_CONFIG_PATH', '_migration.backup',
		'VOICE_SESSION_TUNING.compressionConfig.triggerTokens', 'VOICE_SESSION_TUNING.compressionConfig.targetTokens',
		'VOICE_SESSION_TUNING.mediaResolution', 'new Date().toISOString().slice(11, 23)', 'mode', 'counts.pending', 'counts.working',
		'counts.doneNotHeard', 'userTurnCount', 'userHasInterrupted', 'ct?.client?.readyState', 'memDir', 'had', 'turnId', 'attemptEpoch',
		'e.sessionId', 'e.reason', 'e?.turnId', 'e?.segments?.totalE2EMs', 'e.toolName', 'e.execution', 'toolName', 'e.status', 'e.durationMs',
		'e.subagentName', 'e.stepNumber', "e.toolCalls.join(',')", 'e.component', 'e.severity', "ended.join(', ')", 'r.model', 'outcome',
		'item.role', 'PORT', 'crashRecordPath', 'stopped.frames', '(err as Error)?.name', 'session.sessionManager.state', 'shadow.verdict',
		"shadow.reasons.join('; ')", 'matrix.verdict', "matrix.reasons.join('; ')", 'status', 'seg', 'visionSeg', 'why', 'pf', 'SESSION_ID',
		'VOICE_MODEL', 'VOICE_NATIVE_AUDIO_MODEL', 'VOICE_GOOGLE_SEARCH', 'VOICE_NAME', 'CRASH_RECORD_PATH',
		// errors, and what the provider said when it closed: diagnosis and the health check read these
		'py.detail', 'fix', 'res.detail', '(e as Error).message', '(e as Error)?.message', '(err as Error)?.message', 'err.message', 'err?.message',
		'e.message', 'e.error.message', 'err', 'e', 'msg', 'detail', 'message', 'c.category', 'c.userMessage', 'c.rawReason',
		// the finished line of another module, which writes its own
		'm',
	],
	'cartesia-stt-provider.ts': ['this.model', 'this.sampleRate', 'chunkBytes', 'MAX_BUFFER_BYTES', 'turnId'],
	'recording-tools.ts': [
		'envBin', 'bin', 'err', 'demoStateRef.value', 'outPath', 'ffmpegBin', 'new Date().toLocaleTimeString()', 'reason', 'rawDuration',
		'MAX_DURATION', 'pageHeight', 'subtitled', 'recommended', 'sinceLast', 'sinceBlock', 'capped', 'duration_seconds', 'action',
		// the recorder's own state: files and seconds
		'JSON.stringify({ ...parsed, files, duration_seconds })', 'result', 'descIntervalMs', 'durationMs', 'MAX_SPEAKING_TIME',
	],
	'browser-tools.ts': [
		// the front app, what moved, where, and the state of a permission
		'frontApp', 'direction', 'isChrome', 'd.moved', 'd.via', 'd.cands', 'inf', 'targetSelector', 'd.found', 'd.b4', 'd.aft', 'axTrusted()',
		'_scrollMoved', '_keyDenied', 'x', 'y', 'shortcut', 'cmd.nx', 'cmd.ny', 'new Date().toLocaleTimeString()',
		'result.status', 'result.app', 'result.scanned', 'result.ms',
		// an address without its query, and errors: "why" is one with the address taken out
		'redactQuery(url)', 'redactQuery(target)', 'why', 'err', 'e.message', 'e', 'reason',
	],
	'meeting-dictation.ts': ['(err as Error).message', 'notePath', 'path'],
	'relay-agent.ts': [
		'err.message', 'err', 'String(submitted.status)', 'taskId', 'id', 'name',
		// a hand-off is labelled with its task id
		'current?.h.label', 'h.label', 'current.h.label',
	],
	'work-request-check.ts': ['opts.what', 'why', 'verdict.action', 'verdict.of'],
	'work-request-rules.ts': ['v.action', 'v.of', 'v.lane'],
	'task-bridge.ts': [
		'e', 'err', 'taskId', 'file', 'id', 'row.delivery', 'source', 'minutes', 'origin.target', 'verified.target', 'lane', 'NOTE_VIEWING_FILE',
		'event.slug', 'waited', 'RESULT_DIR', 'answeredIn',
	],
	'../skills/phone-conversation/scripts/conversation-server.ts': [
		'new Date().toISOString().slice(11, 23)', 'PHONE_VOICE_CONFIG_PATH', 'taskId', 'callSession.pendingTasks', 'callSession.callSid',
		'e.toolName', 'e.execution', 'toolName', 'e.status', 'e.durationMs', 'e.component', 'e.severity', 'bodhiPort', 'params.callSid', 'name',
		'callSid', 'summaryTaskId', 'session.parentCallSid', 'pid', 'port', 'code', 'signal', 'ngrokScheduler.attempts', 'url', 'WEBHOOK_BASE_URL',
		'activeCalls.size', 'req.method', 'path', 'remote', 'sid', 'childSid', 'body.parentCallSid', 'body.callSid', 'body.path', 'session.callSid',
		'existingMeeting?.callSid', 'platform', 'isZoom', 'stirVerstat', "form.get('CallSid')", 'status', 'isMeeting', 'callerVerified', 'isOwner',
		'VERIFIED_CALLERS.size', 'mediaEventCount', 'seekSec', 'PORT', 'String(PORT).padEnd(27)', 'WEBHOOK_BASE_URL.slice(0, 40).padEnd(40)',
		// which parameters came, not what they say; whether a number is set
		"Object.keys(cp).join(', ')", 'phoneStatus.padEnd(40)',
		// the meeting service's dial-in line
		'dialIn',
		// errors of this program, and the finished line of another module or of ngrok
		'(e as Error).message', 'e', 'err', 'e.error.message', 'err.message', 'String(err)', 'msg', 'line',
	],
	'../skills/phone-conversation/scripts/upstream-recovery-wiring.ts': ['e.reason', 'e.code', 'e.detail'],
};

const LOG_CALL = /^console\.(log|error|warn|info|debug)$|(^|\.)log$/;

/** The logged values of `text` whose form does not show that they are safe. */
export function openValues(text: string): string[] {
	const file = ts.createSourceFile('x.ts', text, ts.ScriptTarget.Latest, true);
	const open: string[] = [];
	const value = (e: ts.Expression): void => {
		if (ts.isParenthesizedExpression(e) || ts.isAsExpression(e) || ts.isNonNullExpression(e)) return value(e.expression);
		if (ts.isStringLiteralLike(e) || ts.isNumericLiteral(e)) return;
		if (ts.isTemplateExpression(e)) return e.templateSpans.forEach((s) => value(s.expression));
		if (ts.isConditionalExpression(e)) { value(e.whenTrue); value(e.whenFalse); return; }
		if (ts.isPrefixUnaryExpression(e)) return; // !x, -x: a yes/no or a number
		if (ts.isBinaryExpression(e)) {
			if (['-', '*', '/', '%', '===', '!==', '<', '>', '<=', '>='].includes(e.operatorToken.getText())) return;
			value(e.left); value(e.right); return;
		}
		if (ts.isPropertyAccessExpression(e) && e.name.text === 'length') return;
		if (ts.isCallExpression(e) && /^(ts|textSize|errorForLog|phoneErrorForLog|Math\.round|Date\.now)$|\.toFixed$/.test(e.expression.getText())) return;
		open.push(e.getText().replace(/\s+/g, ' '));
	};
	const walk = (n: ts.Node): void => {
		if (ts.isCallExpression(n) && LOG_CALL.test(n.expression.getText()) && n.expression.getText() !== 'Math.log') n.arguments.forEach(value);
		ts.forEachChild(n, walk);
	};
	walk(file);
	return open;
}

describe('the voice log holds no message text', () => {
	for (const [name, safe] of Object.entries(KNOWN_SAFE)) {
		it(`${name}: every logged value is a size, a count or a known-safe name`, () => {
			const open = [...new Set(openValues(readFileSync(src(name), 'utf8')))];
			assert.deepEqual(open.filter((v) => !safe.includes(v)), [], 'log its size (textSize), or add it to KNOWN_SAFE when it can never hold what somebody said, wrote or was answered');
			assert.deepEqual(safe.filter((v) => !open.includes(v)), [], 'no longer logged: take it out of KNOWN_SAFE');
		});
	}

	it('reads a log call in any form', () => {
		assert.deepEqual(openValues('console.log(`a ${text.slice(0, 80)}`); deps.log?.("b" + said); console.error("c",\n who);'), ['text.slice(0, 80)', 'said', 'who']);
		assert.deepEqual(openValues('console.log(`${ts()} ${textSize(t)} ${t.length} ${ok ? "yes" : "no"}`)'), []);
	});

	const logged = async (run: () => unknown): Promise<string> => {
		const lines: string[] = [];
		const real = { log: console.log, error: console.error };
		console.log = console.error = (...a: unknown[]) => { lines.push(a.map(String).join(' ')); };
		try { await run(); await new Promise((r) => setTimeout(r, 20)); } finally { Object.assign(console, real); }
		return lines.join('\n');
	};

	it('a transcription: its turn and length are logged, and the text still arrives', async () => {
		const realFetch = globalThis.fetch;
		globalThis.fetch = (async () => new Response(JSON.stringify({ text: 'zebra lemon' }))) as typeof fetch;
		let heard = '';
		try {
			const log = await logged(() => {
				const p = new CartesiaSTTProvider({ apiKey: 'k' });
				p.onTranscript = (t: string) => { heard = t; };
				p.feedAudio(Buffer.alloc(4000).toString('base64'));
				p.commit(7);
			});
			assert.equal(heard, 'zebra lemon');
			assert.match(log, /Transcript \(turn 7\): 11 characters/);
			assert.doesNotMatch(log, /zebra|lemon/);
		} finally { globalThis.fetch = realFetch; }
	});

	it('a correction that names no request: its size is logged, not the words', () => {
		const lines: string[] = [];
		const relay = new RelayAgent({ store: createVoiceTaskStore(), submit: async () => ({ status: 'pending', taskId: 'task-1' }), log: (m: string) => lines.push(m) } as never);
		const supersede = (replaces: string) => (relay as unknown as { supersede(id: string, r: string): void }).supersede('task-2', replaces);
		supersede('the zebra email'); supersede('the "zebra" one and 5551234567'); supersede('task-999');
		assert.equal(lines.length, 3);
		assert.match(lines[0], /names no task or number \(15 characters\)/);
		assert.match(lines[1], /carries the 2 mark\(s\) named \(30 characters\)/);
		assert.match(lines[2], /carries task-999;/);
		assert.doesNotMatch(lines.join('\n'), /zebra|555/);
	});

	it('an answer that is not JSON: the error is named, not what it quotes', async () => {
		const realFetch = globalThis.fetch;
		globalThis.fetch = (async () => new Response('zebra lemon said the user')) as typeof fetch;
		const lines: string[] = [];
		try {
			await createGeminiWorkCheck({ apiKey: () => 'k', log: (m) => lines.push(m) })({ task: 'x', recentConversation: '', openTasks: [], answeredTasks: [] } as never);
			lines.push(await logged(() => {
				const p = new CartesiaSTTProvider({ apiKey: 'k' });
				p.onTranscript = () => {};
				p.feedAudio(Buffer.alloc(4000).toString('base64'));
				p.commit(7);
			}));
		} finally { globalThis.fetch = realFetch; }
		assert.match(lines[0], /work check failed \(SyntaxError\)/);
		assert.match(lines[1], /Transcription error: SyntaxError/);
		assert.doesNotMatch(lines.join('\n'), /zebra/);
	});

	it('an error of the phone server: no number, no request text, still where it happened', () => {
		const refused = phoneErrorForLog(new Error('Twilio error 400: {"code":21211,"message":"The number +15550001234 is not valid"}'));
		assert.match(refused, /Twilio error 400.*21211.*The number \(number\) is not valid/);
		assert.match(refused, /\n\s+at /);
		let broken: unknown;
		try { JSON.parse('zebra lemon'); } catch (e) { broken = e; }
		assert.match(phoneErrorForLog(broken), /^SyntaxError \(at /);
		assert.doesNotMatch(phoneErrorForLog(broken), /zebra|lemon/);
		assert.equal(phoneErrorForLog('plain'), 'plain');
		const phone = readFileSync(src('../skills/phone-conversation/scripts/conversation-server.ts'), 'utf8');
		for (const label of ['[Error]', '[WS] message error:']) assert.ok(phone.includes(`${label}\`, phoneErrorForLog(err))`), `${label}: the two places that read a request`);
	});

	it('a web address: cut at ? and #, without user and password', async () => {
		const platform = Object.getOwnPropertyDescriptor(process, 'platform')!;
		Object.defineProperty(process, 'platform', { ...platform, value: 'darwin' });
		try {
			// A space makes the tool refuse and log before it opens anything.
			const say = (url: string) => logged(() => openUrlTool.execute({ url } as never, {} as never));
			assert.match(await say('https://site.test/a#zebra x'), /"https:\/\/site\.test\/a#…"/);
			assert.match(await say('https://site.test/a?zebra x'), /"https:\/\/site\.test\/a\?…"/);
			assert.match(await say('https://zebra:lemon@site.test/a b'), /"https:\/\/…@site\.test\/a b"/);
			assert.match(await say('zebra:lemon@site.test/a b'), /"…@site\.test\/a b"/);
			assert.match(await say('https://site.test/@name b'), /"https:\/\/site\.test\/@name b"/);
		} finally { Object.defineProperty(process, 'platform', platform); }
	});

	it('an opened address, and one that could not be opened: neither the query nor the command is logged', async () => {
		const platform = Object.getOwnPropertyDescriptor(process, 'platform')!;
		const path = process.env.PATH;
		const bin = mkdtempSync(join(tmpdir(), 'osascript-'));
		Object.defineProperty(process, 'platform', { ...platform, value: 'darwin' });
		process.env.PATH = `${bin}:${path}`;
		try {
			for (const [exit, line] of [[0, /(opened new tab|reused active tab): "https:\/\/site\.test\/s\?…"/], [1, /FAILED url="https:\/\/site\.test\/s\?…" err=Command failed/]] as const) {
				writeFileSync(join(bin, 'osascript'), `#!/bin/sh\nexit ${exit}\n`, { mode: 0o755 });
				const log = await logged(() => openUrlTool.execute({ url: 'https://site.test/s?q=zebra+"lemon"' } as never, {} as never));
				assert.match(log, line);
				assert.doesNotMatch(log, /zebra|lemon/);
			}
		} finally {
			Object.defineProperty(process, 'platform', platform);
			process.env.PATH = path;
			rmSync(bin, { recursive: true });
		}
	});
});
