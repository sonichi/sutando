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

const { cleanVaultSet, cleanVaultTurns, turnCleaner } = await import('../src/vault-set-clean.js');
const bridge = await import('../src/task-bridge.js');
const { renderItems, createConversationSummarizer } = await import('../src/voice-conversation-summary.js');
const { sessionEndTask, SESSION_END_MAX_CHARS } = await import('../src/voice-session-end.js');

after(() => {
	bridge.setVoiceTurnsProvider(null);
	rmSync(TMP, { recursive: true, force: true });
});

const COMMAND = 'secret-vault.py set KEY';
const LINES = ['vault set KEY zqhunter2', 'vault set KEY zqtwo zqwords', 'Vault  Set KEY “zqmy pass”', 'vault set KEY "zqnever\nzqclosed',
	'请vault set KEY zqone', 'ＶＡＵＬＴ　ＳＥＴ KEY zqone', '/vault-set KEY zqone'];

/** Where a made-up value stands under `dir`. Whole words: the database's checksums and the task key are random
 *  bytes, in which two letters alone turn up by chance. */
function leftIn(dir: string): string[] {
	return readdirSync(dir).flatMap((name) => {
		const path = join(dir, name);
		if (statSync(path).isDirectory()) return leftIn(path);
		const text = readFileSync(path, 'latin1');
		return [...text.matchAll(/zq(?:[a-z]{2,}|[a-f][0-9])/g)].map((m) => `${path.slice(TMP.length)}: ${JSON.stringify(text.slice(Math.max(0, m.index - 30), m.index + 30))}`);
	});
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

	it('looks at an address whose letters are encoded too, whatever stands beside it', () => {
		const address = 'https://a.example/?q=%76ault%20set%20KEY%20zqone';
		for (const text of [address, `请看 ${address}`, `これです ${address} 。`, 'été %56%41ULT%2520set%2520KEY%2520zqone']) {
			assert.equal(cleanVaultSet(text, () => 'looked'), 'looked', text);
			assert.ok(!cleanVaultSet(text).includes('zq'), text);
		}
		assert.equal(cleanVaultSet('请看 100% 的内容', () => 'looked'), '请看 100% 的内容');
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
		assert.deepEqual(leftIn(TMP), []);
	});

	it('is cleaned: a chat task and the conversation log with its mirror', async () => {
		for (const line of LINES) {
			await quietly(() => bridge.writeChatTask(line));
			bridge.logConversation('user', line, 's1');
			await bridge.logConversationAsync('user', line, 's1');
		}
		const log = readFileSync(join(TMP, 'logs', 'conversation.log'), 'utf8');
		assert.equal(log.split(COMMAND).length - 1, LINES.length * 2);
		assert.deepEqual(leftIn(TMP), []);
	});
});

describe('turns that are joined or cut', () => {
	const DENTIST = 'Please book the dentist';
	const call = (items: Array<{ role: string; content: string }>) =>
		({ sessionId: 's', reason: 'user_hangup', startedAt: 0, endedAt: 1, durationMs: 1, turnCount: 1, toolCallCount: 0, items }) as never;

	const turn = (role: string, content: string) => ({ role, content });
	// New objects each time: a turn withheld once is remembered as that.
	const parts = () => ({
		'the value in the next turn': [turn('user', 'vault set KEY'), turn('assistant', 'What is the value?'), turn('user', 'zqhunter2')],
		'the name said with my': [turn('user', 'vault set, my key'), turn('assistant', "What's the value?"), turn('user', 'zqhunter2')],
		'command, name and value in three turns': [turn('user', 'vault set'), turn('user', 'KEY'), turn('assistant', 'And the value?'), turn('user', 'zqhunter2')],
		'name and value in the next turn': [turn('user', 'vault set'), turn('user', 'KEY zqhunter2')],
	});
	const endTask = async (items: Array<{ role: string; content: string }>) => {
		const { summary, transcript } = sessionEndTask(call(items));
		const { result } = await quietly(() => bridge.submitVoiceSessionEndTask(summary, transcript));
		return readFileSync(join(TMP, 'tasks', `${result}.txt`), 'utf8');
	};
	const workTask = async (items: Array<{ role: string; content: string }>, task = 'do what I asked') => {
		bridge.setVoiceTurnsProvider(() => items);
		// eslint-disable-next-line @typescript-eslint/no-explicit-any
		const { result } = await quietly(() => (bridge.workTool.execute as any)({ task }, null));
		return readFileSync(join(TMP, 'tasks', `${(result as { taskId: string }).taskId}.txt`), 'utf8');
	};

	it('are cleaned in one run, and in none when no turn names the command', () => {
		let runs = 0;
		const items = [turn('user', 'hello'), turn('user', '[System: greeting]'), turn('user', LINES[0]), turn('assistant', 'Done.')];
		const { texts } = cleanVaultTurns(items, (turns) => {
			runs++;
			assert.deepEqual(turns.map(([role]) => role), ['user', 'other', 'user', 'other']);
			return { texts: turns.map(([, text]) => text.toUpperCase()), withheld: turns.map(() => false), open: false, waiting: false };
		});
		assert.deepEqual([texts[0], texts[3], runs], ['HELLO', 'DONE.', 1]);
		const plain = [turn('user', 'hello'), turn('user', 'open the vault settings')];
		assert.deepEqual(cleanVaultTurns(plain, () => { throw new Error('called'); }), { texts: plain.map((i) => i.content), open: false, waiting: false, ran: true });
	});

	it('are withheld from the first command on when they cannot be cleaned, the agent\'s words kept', () => {
		for (const broken of [() => { throw new Error('zq'); }, () => ({ texts: ['a'], withheld: [], open: false }), () => null] as never[]) {
			const { texts, open } = cleanVaultTurns([turn('user', 'hello'), ...parts()['the value in the next turn']], broken);
			assert.ok(open && texts[0] === 'hello' && texts[2] === 'What is the value?' && !texts.join().includes('zq'), texts.join());
		}
	});

	it('hold no value given over several turns: end-of-call task, work task and summary', async () => {
		for (const name of Object.keys(parts()) as Array<keyof ReturnType<typeof parts>>) {
			const items = () => [...parts()[name], turn('assistant', 'Done.'), turn('user', DENTIST)];
			for (const [where, text] of [['end-of-call task', await endTask(items())], ['work task', await workTask(items())], ['summary', renderItems(items())]]) {
				assert.ok(!text.includes('zq') && text.includes(`user: ${DENTIST}`), `${where}, ${name}: ${text}`);
			}
			// The turn that holds the value is the owner's last words when the work starts.
			const now = await workTask(parts()[name]);
			assert.ok(!now.includes('zq'), `spoken words, ${name}: ${now}`);
		}
		assert.deepEqual(leftIn(TMP), []);
	});

	it('hold no value when a cut or a limit falls between its parts', async () => {
		for (const name of Object.keys(parts()) as Array<keyof ReturnType<typeof parts>>) {
			const between = (...others: Array<{ role: string; content: string }>) => [...parts()[name].slice(0, -1), ...others, ...parts()[name].slice(-1)];
			const long = await endTask([...between(turn('assistant', 'x'.repeat(SESSION_END_MAX_CHARS))), turn('user', DENTIST)]);
			assert.ok(!long.includes('zq') && !long.includes('What') && long.includes(DENTIST), `${name}: ${long.slice(-300)}`);
			const many = between(...Array.from({ length: bridge.CONTEXT_RECENT_ITEMS }, (_, i) => turn('assistant', `one moment ${i}`)));
			const recent = await workTask(many);
			assert.ok(!recent.includes('zq') && !recent.includes('one moment 0'), `${name}: ${recent}`);
		}
	});

	it('hold no value once the summary has taken the command out of the conversation', async () => {
		const items = [...parts()['the value in the next turn'], turn('assistant', 'Done.'), turn('user', DENTIST)];
		const seen: string[] = [];
		const ctx = { items: items.slice(0, 2), summary: null as string | null, tokenEstimate: 9_999, setSummary(text: string) { this.summary = text; this.items = this.items.slice(1); } };
		const summarizer = createConversationSummarizer({ context: () => ctx, keepRecent: 1, summarize: async (_previous, older) => { seen.push(renderItems(older)); return 'made up'; } });
		await summarizer.onTurnEnd();
		assert.deepEqual([seen.length, ctx.items.length], [0, 2], 'nothing is taken out while the value may still come');
		ctx.items = items.slice(0, 3);
		await summarizer.onTurnEnd();
		assert.deepEqual([seen.length, ctx.items.length], [0, 3], 'nor while the value may still be corrected');
		ctx.items = [...items.slice(0, 3), ...Array.from({ length: 4 }, () => turn('user', DENTIST))];
		await summarizer.onTurnEnd();
		assert.deepEqual([seen.length, ctx.items.length], [1, 6]);
		assert.ok(!renderItems(ctx.items).includes('zq') && !(await workTask(ctx.items)).includes('zq'));
	});

	it('hold no value in the owner\'s last words, also while they are still being transcribed', () => {
		for (const name of Object.keys(parts()) as Array<keyof ReturnType<typeof parts>>) {
			const early = parts()[name].slice(0, -1);
			for (const said of [bridge._spokenTurns(2, () => parts()[name]), bridge._spokenTurns(2, () => ({ items: early, pendingInput: parts()[name].at(-1)!.content }))]) {
				assert.ok(said.length > 0 && !said.join().includes('zq'), `${name}: ${said}`);
			}
		}
		assert.deepEqual(bridge._spokenTurns(2, () => [turn('user', 'vault set KEY zqhunter2'), turn('assistant', 'Done.'), turn('user', DENTIST)]), [DENTIST]);
	});

	it('are summarized again once the wait for a value has run out', async () => {
		const asked = Array.from({ length: 4 }, (_, i) => turn('user', `could you say more about number ${i}?`));
		let made = 0;
		const ctx = { items: [turn('user', 'vault set KEY'), ...asked.slice(0, 3)], summary: null as string | null, tokenEstimate: 9_999, setSummary(text: string) { this.summary = text; } };
		const summarizer = createConversationSummarizer({ context: () => ctx, keepRecent: 1, summarize: async () => { made++; return 'made up'; } });
		await summarizer.onTurnEnd();
		assert.equal(made, 0);
		ctx.items.push(asked[3]);
		await summarizer.onTurnEnd();
		assert.equal(made, 1);
	});

	it('keep a command that is given while the summary is being made', async () => {
		const ctx = { items: [turn('user', 'hello'), turn('assistant', 'Hi.')], summary: null as string | null, tokenEstimate: 9_999, setSummary(text: string) { this.summary = text; this.items = []; } };
		const summarizer = createConversationSummarizer({ context: () => ctx, keepRecent: 1, summarize: async () => { ctx.items.push(turn('user', 'vault set KEY')); return 'made up'; } });
		await summarizer.onTurnEnd();
		assert.equal(ctx.items.length, 3);
	});

	it('hold the turn after a complete command', async () => {
		const items = [turn('user', 'vault set KEY zqhunter2'), turn('user', DENTIST)];
		for (const text of [await endTask(items), await workTask(items), renderItems(items)]) assert.ok(!text.includes('zq') && text.includes(`user: ${DENTIST}`), text);
	});

	it('keep no value wherever the end-of-call task is cut', () => {
		const command = 'vault set KEY zqhunter2 zqtail';
		// The cut falls on every place from before the command to after its last word.
		for (let after = SESSION_END_MAX_CHARS - 300; after <= SESSION_END_MAX_CHARS + 10; after += after < SESSION_END_MAX_CHARS - 60 ? 60 : 1) {
			const { transcript } = sessionEndTask(call([{ role: 'user', content: command }, { role: 'assistant', content: 'x'.repeat(after - 12) }]));
			assert.ok(!transcript.includes('zq'), transcript.slice(0, 120));
		}
	});
});

describe('turns that come one after the other', () => {
	const turn = (role: string, content: string) => ({ role, content });
	const CALL = [turn('user', 'vault set API key'), turn('assistant', 'What is the value?'), turn('user', 'zqcorrect zqhorse'), turn('assistant', 'Done.'), turn('user', 'Please book the dentist')];

	it('are cleaned with those before them, also when the conversation they came from is gone', () => {
		const clean = turnCleaner();
		const out = CALL.flatMap((t) => clean([{ ...t }]));
		assert.ok(out.length === 5 && !out.join().includes('zq') && out[4] === 'Please book the dentist', out.join());
		assert.deepEqual(clean([]), []);
	});

	it('are remembered only while a value may still come', () => {
		const seen: number[] = [];
		const clean = turnCleaner((turns) => { seen.push(turns.length); return { texts: turns.map(([, text]) => text), withheld: turns.map(() => false), open: false, waiting: turns.length < 3 }; });
		clean([turn('user', LINES[0])]);
		clean([turn('user', 'one')]);
		clean([turn('user', 'two')]);
		clean([turn('user', 'three')]);
		assert.deepEqual(seen, [1, 2, 3], 'the fourth no longer starts a program');
	});

	it('are not kept without end when the cleaning cannot be run', () => {
		let most = 0;
		const clean = turnCleaner((turns) => { most = Math.max(most, turns.length); throw new Error('zq'); });
		clean([turn('user', LINES[0])]);
		for (let i = 0; i < 300; i++) clean([turn('assistant', `line ${i}`)]);
		assert.equal(most, 201);
		assert.ok(clean([turn('user', 'zqone')])[0].startsWith('[vault: '), 'the command is still known');
	});

	it('hold no value in the conversation log and its database copy', async () => {
		const { ConversationLogStore } = await import('../src/conversation-log-store.js');
		const { ConversationContext, ConversationHistoryWriter, EventBus } = await import('bodhi-realtime-agent');
		let goodbye = false;
		const store = new ConversationLogStore({ log: (role, text, id, at) => bridge.logConversationAsync(role, text, id, at), boundary: async () => {}, suppress: () => goodbye });
		const bus = new EventBus();
		const ctx = new ConversationContext();
		new ConversationHistoryWriter('s2', 'user', 'main', bus, ctx, store);
		const say = async (role: string, text: string) => {
			if (role === 'user') ctx.addUserMessage(text); else ctx.addAssistantMessage(text);
			bus.publish('turn.end', { sessionId: 's2', turnId: 't' } as never);
			await new Promise((r) => setTimeout(r, 20));
			await store.drain();
		};
		for (const t of CALL) await say(t.role, t.content);
		for (let i = 0; i < 4; i++) await say('user', 'and call my sister');  // the watch for the first value ends
		goodbye = true;  // lines that are not logged still count for the wait
		await say('user', 'vault set');
		await say('user', 'DB password');
		await say('assistant', 'And the value?');
		goodbye = false;
		for (const piece of ['zqa1', 'zqb2', 'zqc3', 'zqd4', 'zqe5', 'zqf6']) await say('user', piece);
		await say('user', 'and the car wash');
		const talk = ['好的，谢谢。', '明天天气怎么样？', '帮我订一下牙医，谢谢。', '另外，明天3点提醒我开会。', '行。', 'わかりました、ありがとう。'];
		await say('user', '请vault set KEY zqhunter2');
		for (let i = 0; i < 24; i++) { await say('assistant', '好的。'); await say('user', `${talk[i % talk.length]}${'！'.repeat(Math.floor(i / talk.length))}`); }
		const log = readFileSync(join(TMP, 'logs', 'conversation.log'), 'utf8');
		for (let i = 0; i < 24; i++) assert.ok(log.includes(`|user|${talk[i % talk.length]}${'！'.repeat(Math.floor(i / talk.length))}\n`), talk[i % talk.length]);
		assert.ok(log.includes('|user|Please book the dentist') && log.includes('|user|and the car wash'), log);
		assert.ok(!log.includes('And the value?'));
		assert.deepEqual(leftIn(TMP), []);
		assert.ok(!bridge.getRecentConversation(8).includes('zq'));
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
		assert.deepEqual(leftIn(TMP), []);
	});
});

describe('the live transcripts', () => {
	it('keep only the cleaned words', () => {
		const voice = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf8');
		const phone = readFileSync(new URL('../skills/phone-conversation/scripts/conversation-server.ts', import.meta.url), 'utf8');
		for (const kept of ['createVoiceTurnLog({', "recorder.transcript.push({ role: role === 'user' ? 'user' : 'sutando', text: said })", '${label}: ${said}\\n', '[${role}] ${said}']) {
			assert.ok(voice.includes(kept), kept);
		}
		for (const kept of ['const cleaned = cleanTurns(fresh);', 'const said = cleaned[n];', "{ role: 'caller', text: said }", "'phone-caller', said,", 'Caller: ${said}\\n', "{ role: 'sutando', text: said }",
			"'phone-agent', said,", 'Sutando: ${said}\\n', 'const taskDescription = cleanVaultSet(said);']) {
			assert.ok(phone.includes(kept), kept);
		}
	});
});
