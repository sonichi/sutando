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

const { cleanVaultSet } = await import('../src/vault-set-clean.js');
const bridge = await import('../src/task-bridge.js');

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
		for (const kept of ['recorder.transcript.push({ role: evtRole, text: said })', '${label}: ${said}\\n', '[${item.role}] ${said}']) {
			assert.ok(voice.includes(kept), kept);
		}
		for (const kept of ["{ role: 'caller', text: said }", "'phone-caller', said,", 'Caller: ${said}\\n', "{ role: 'sutando', text: said }",
			"'phone-agent', said,", 'Sutando: ${said}\\n', 'const taskDescription = cleanVaultSet(said);']) {
			assert.ok(phone.includes(kept), kept);
		}
	});
});
