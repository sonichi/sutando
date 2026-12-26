// A `vault set KEY VALUE` said or typed into the voice session is removed before any copy of it is kept:
// the task file, the conversation log and its sqlite mirror, the owner's last activity, the console.
// Every value is made up and carries the mark `zq`.
// Run: npx tsx --test --test-force-exit tests/vault-set-clean.test.ts
import { describe, it, after } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { requirePython } from '../src/python-binary.js';
import { join } from 'node:path';

const TMP = mkdtempSync(join(tmpdir(), 'sutando-vault-clean-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_TELEMETRY = '0';
delete process.env.SUTANDO_CONVERSATION_DB;
for (const d of ['tasks', 'results', 'logs', 'data', 'state']) mkdirSync(join(TMP, d), { recursive: true });

const { cleanVaultSet, cleanVaultSetEach } = await import('../src/vault-set-clean.js');
const bridge = await import('../src/task-bridge.js');
const { renderItems } = await import('../src/voice-conversation-summary.js');
const { sessionEndTask, SESSION_END_MAX_CHARS } = await import('../src/voice-session-end.js');

after(() => {
	bridge.setVoiceTurnsProvider(null);
	rmSync(TMP, { recursive: true, force: true });
});

const COMMAND = 'secret-vault.py set KEY';
const LINES = ['vault set KEY zqhunter2', 'vault set KEY zqtwo zqwords', 'Vault  Set KEY “zqmy pass”', 'vault set KEY "zqnever\nzqclosed',
	'请vault set KEY zqone', 'ＶＡＵＬＴ　ＳＥＴ KEY zqone', '/vault-set KEY zqone'];

function everything(dir: string): string {
	return readdirSync(dir).map((name) => {
		const path = join(dir, name);
		return statSync(path).isDirectory() ? everything(path) : readFileSync(path, 'latin1');
	}).join('\n');
}

async function quietly<T>(run: () => Promise<T> | T): Promise<{ result: T; printed: string }> {
	const real = console.log;
	let printed = '';
	console.log = (...args: unknown[]) => { printed += `${args.join(' ')}\n`; };
	try { return { result: await run(), printed }; } finally { console.log = real; }
}

describe('cleanVaultSet', () => {
	it('removes the command and names the one at the computer', () => {
		for (const line of LINES) {
			const out = cleanVaultSet(`keep this\n${line}`);
			assert.match(out, /^keep this\n[请/]?vault set KEY \[vault: not stored here/);
			assert.ok(out.includes(COMMAND) && !out.includes('zq'), out);
			assert.equal(cleanVaultSet(out), out, 'a second pass changes nothing');
		}
	});

	it('leaves a text without the command alone, and never starts a program for it', () => {
		const never = () => { throw new Error('called'); };
		for (const text of ['', 'set the vault', 'open the vault settings']) assert.equal(cleanVaultSet(text, never), text);
		assert.equal(cleanVaultSet('the vault set command works fine, thanks'), 'the vault set command works fine, thanks');
	});

	it('cleans every shape of the Python tests, and looks at every line the grammar finds', () => {
		const helper = fileURLToPath(new URL('./_helpers/vault_shapes.py', import.meta.url));
		const { shapes, lines } = JSON.parse(execFileSync(requirePython(), [helper], { encoding: 'utf8', maxBuffer: 1 << 26 }));
		assert.ok(shapes.length > 80 && lines.length > 2000);
		for (const [text, cleaned] of shapes) assert.equal(cleanVaultSet(text), cleaned);
		for (const line of lines) assert.equal(cleanVaultSet(line, () => 'looked'), 'looked', JSON.stringify(line));
	});

	it('withholds the whole text when it cannot be cleaned', () => {
		const out = cleanVaultSet('keep this\nvault set KEY zqhunter2', () => { throw new Error('zq'); });
		assert.ok(!out.includes('zq') && out.startsWith('[vault: '), out);
	});
});

describe('every copy the voice session keeps', () => {
	it('is cleaned: task file, spoken words, activity, console', async () => {
		for (const line of LINES) {
			bridge.setVoiceTurnsProvider(() => [{ role: 'user', content: line }]);
			// eslint-disable-next-line @typescript-eslint/no-explicit-any
			const { result, printed } = await quietly(() => (bridge.workTool.execute as any)({ task: `please do this: ${line}` }, null));
			const task = readFileSync(join(TMP, 'tasks', `${(result as { taskId: string }).taskId}.txt`), 'utf8');
			assert.ok(task.includes('please do this') && task.includes(COMMAND), task);
			assert.ok(!printed.includes('zq'), printed);
		}
		assert.ok(!everything(TMP).includes('zq'));
	});

	it('is cleaned: a chat task and the conversation log with its mirror', async () => {
		for (const line of LINES) {
			await quietly(() => bridge.writeChatTask(line));
			bridge.logConversation('user', line, 's1');
			await bridge.logConversationAsync('user', line, 's1');
		}
		const log = readFileSync(join(TMP, 'logs', 'conversation.log'), 'utf8');
		assert.equal(log.split(COMMAND).length - 1, LINES.length * 2);
		assert.ok(!everything(TMP).includes('zq'));
	});
});

describe('turns that are joined or cut', () => {
	const DENTIST = 'Please book the dentist';
	const call = (items: Array<{ role: string; content: string }>) =>
		({ sessionId: 's', reason: 'user_hangup', startedAt: 0, endedAt: 1, durationMs: 1, turnCount: 1, toolCallCount: 0, items }) as never;

	it('are cleaned one by one, in one run, and only those that name the command', () => {
		const runs: string[][] = [];
		const out = cleanVaultSetEach(['hello', LINES[0], '', 'open the vault settings', LINES[1]], (texts) => { runs.push(texts); return texts.map(() => 'cleaned'); });
		assert.deepEqual(out, ['hello', 'cleaned', '', 'open the vault settings', 'cleaned']);
		assert.deepEqual(runs, [[LINES[0], LINES[1]]]);
		assert.deepEqual(cleanVaultSetEach(['hello', 'bye'], () => { throw new Error('called'); }), ['hello', 'bye']);
		assert.deepEqual(cleanVaultSetEach([...LINES, 'x']), [...LINES.map((line) => cleanVaultSet(line)), 'x'], 'the real cleaner agrees');
	});

	it('are withheld, only those that name the command, when they cannot be cleaned', () => {
		for (const broken of [() => { throw new Error('zq'); }, () => [], () => ['a', 'b'], () => [3]] as never[]) {
			const out = cleanVaultSetEach(['hello', LINES[0]], broken);
			assert.ok(out[0] === 'hello' && out[1].startsWith('[vault: ') && !out[1].includes('zq'), out[1]);
		}
	});

	it('keep no value wherever the end-of-call task is cut', () => {
		const command = 'vault set KEY zqhunter2 zqtail';
		// The cut falls on every place from before the command to after its last word.
		for (let after = SESSION_END_MAX_CHARS - 300; after <= SESSION_END_MAX_CHARS + 10; after += after < SESSION_END_MAX_CHARS - 60 ? 60 : 1) {
			const { transcript } = sessionEndTask(call([{ role: 'user', content: command }, { role: 'assistant', content: 'x'.repeat(after - 12) }]));
			assert.ok(!transcript.includes('zq'), transcript.slice(0, 120));
		}
	});

	it('keep what is said after the command, to the end-of-call task file', async () => {
		const items = [{ role: 'user', content: LINES[1] }, { role: 'assistant', content: 'I left that out.' }, { role: 'user', content: DENTIST }];
		const { summary, transcript } = sessionEndTask(call(items));
		const { result } = await quietly(() => bridge.submitVoiceSessionEndTask(summary, transcript));
		const task = readFileSync(join(TMP, 'tasks', `${result}.txt`), 'utf8');
		assert.ok(task.includes(`user: ${DENTIST}`) && task.includes('I left that out.') && task.includes(COMMAND) && !task.includes('zq'), task);
	});

	it('keep what is said after the command, in the summary\'s lines and a work task\'s', async () => {
		const items = [{ role: 'user', content: LINES[1] }, { role: 'user', content: DENTIST }];
		const lines = renderItems(items);
		assert.ok(lines.endsWith(`\nuser: ${DENTIST}`) && lines.includes(COMMAND) && !lines.includes('zq'), lines);
		bridge.setVoiceTurnsProvider(() => items);
		// eslint-disable-next-line @typescript-eslint/no-explicit-any
		const { result } = await quietly(() => (bridge.workTool.execute as any)({ task: 'do what I asked' }, null));
		const task = readFileSync(join(TMP, 'tasks', `${(result as { taskId: string }).taskId}.txt`), 'utf8');
		assert.equal(task.split(`user: ${DENTIST}`).length - 1, 2, `the spoken words and the turns before: ${task}`);
		assert.ok(!task.includes('zq'), task);
	});
});

describe('a dropped context', () => {
	it('is cleaned before it is logged, written as a task or handed to the voice session', async () => {
		const handed: string[] = [];
		const { printed } = await quietly(async () => {
			writeFileSync(join(TMP, 'context-drop.txt'), 'see this\nvault set KEY "zqone zqtwo"\nzqlast');
			bridge.startContextDropWatcher((content) => { handed.push(content); });
			for (let i = 0; i < 100 && !handed.length; i++) await new Promise((r) => setTimeout(r, 100));
		});
		assert.equal(handed.length, 1);
		assert.ok(handed[0].startsWith('see this\nvault set KEY [vault: not stored here'), handed[0]);
		assert.ok(printed.includes('Context drop detected: see this') && !(printed + handed[0]).includes('zq'), printed);
		assert.ok(!everything(TMP).includes('zq'));
	});
});

describe('the live transcripts', () => {
	it('keep only the cleaned words', () => {
		const voice = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf8');
		const phone = readFileSync(new URL('../skills/phone-conversation/scripts/conversation-server.ts', import.meta.url), 'utf8');
		for (const kept of ["const said = cleanVaultSet(item.content || '');", 'recorder.transcript.push({ role: evtRole, text: said })', '${label}: ${said}\\n', '[${item.role}] ${said}']) {
			assert.ok(voice.includes(kept), kept);
		}
		for (const kept of ['const said = cleanVaultSet(item.content);', "{ role: 'caller', text: said }", "'phone-caller', said,", 'Caller: ${said}\\n', "{ role: 'sutando', text: said }",
			"'phone-agent', said,", 'Sutando: ${said}\\n', 'const taskDescription = cleanVaultSet(said);']) {
			assert.ok(phone.includes(kept), kept);
		}
	});
});
