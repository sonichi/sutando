// The voice session's turn.end handler over bodhi's own event bus and conversation, with the real cleaner, and
// what the summary, the log and the end-of-call task do while that cleaner cannot run and once it can again.
// Every value is made up and carries the mark `zq`.
// Run: npx tsx --test --test-force-exit tests/voice-turn-log.test.ts
import { describe, it, after, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const TMP = mkdtempSync(join(tmpdir(), 'voice-turn-log-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_TELEMETRY = '0';
for (const d of ['tasks', 'results', 'logs', 'data', 'state']) mkdirSync(join(TMP, d), { recursive: true });
// A Python that fails while a file named `broken` is there, and counts its runs.
const REAL = execFileSync('/usr/bin/env', ['python3', '-c', 'import sys; print(sys.executable)'], { encoding: 'utf8' }).trim();
const BROKEN = join(TMP, 'broken');
const RUNS = join(TMP, 'runs');
writeFileSync(join(TMP, 'python'), `#!/bin/bash\necho run >> "${RUNS}"\n[ -e "${BROKEN}" ] && exit 1\nexec "${REAL}" "$@"\n`);
chmodSync(join(TMP, 'python'), 0o755);
process.env.SUTANDO_PY = join(TMP, 'python');
const runs = () => (existsSync(RUNS) ? readFileSync(RUNS, 'utf8').split('\n').length - 1 : 0);

const { ConversationContext, EventBus } = await import('bodhi-realtime-agent');
const { createVoiceTurnLog } = await import('../src/voice-turn-log.js');
const { ConversationLogStore } = await import('../src/conversation-log-store.js');
const { createConversationSummarizer, renderItems } = await import('../src/voice-conversation-summary.js');
const { createCallEndReporter, sessionEndTask } = await import('../src/voice-session-end.js');
const { cleanVaultTurns } = await import('../src/vault-set-clean.js');

after(() => rmSync(TMP, { recursive: true, force: true }));
beforeEach(() => rmSync(BROKEN, { force: true }));
const DENTIST = 'Please book the dentist';
const user = (content: string) => ({ role: 'user', content, timestamp: 1 });
const agent = (content: string) => ({ role: 'assistant', content, timestamp: 1 });
const ended = (items: unknown[]) => sessionEndTask({ sessionId: 's', reason: 'user_hangup', startedAt: 0, endedAt: 1, durationMs: 1, turnCount: 1, toolCallCount: 0, items } as never).transcript;

/** The handler as voice-agent wires it: on turn.end, over the live conversation. */
function live() {
	const ctx = new ConversationContext();
	const bus = new EventBus();
	const lines: string[] = [];
	const asked: string[] = [];
	const cursor = { index: 0 };
	bus.subscribe('turn.end', createVoiceTurnLog({
		items: () => ctx.items, cursor, line: (role, said) => lines.push(`${role}|${said}`), onUserTurn: (said) => asked.push(said),
	}));
	const say = (role: 'user' | 'assistant', text: string) => {
		if (role === 'user') ctx.addUserMessage(text); else ctx.addAssistantMessage(text);
		bus.publish('turn.end', { sessionId: 's', turnId: 't' } as never);
	};
	return { ctx, bus, lines, asked, cursor, say };
}

describe('the live turn.end handler', () => {
	it('passes every line on once, in order, unchanged, and starts no program when nobody says the command', () => {
		const h = live();
		const before = runs();
		h.ctx.addToolCall({ toolCallId: 'c', toolName: 'work', args: {} });
		h.say('user', '[System: greeting]');
		h.say('assistant', 'Hi, how can I help?');
		h.say('user', 'open the vault settings, please');
		h.bus.publish('turn.end', { sessionId: 's', turnId: 't' } as never);
		assert.deepEqual(h.lines, ['user|[System: greeting]', 'assistant|Hi, how can I help?', 'user|open the vault settings, please']);
		assert.deepEqual(h.asked, ['open the vault settings, please'], 'a system prompt is not speech');
		assert.equal(h.cursor.index, h.ctx.items.length);
		assert.equal(runs(), before);
	});

	it('withholds a value given in a later turn, and what the relay gets is the same text', () => {
		const h = live();
		for (const [role, text] of [['user', 'vault set API key'], ['assistant', 'What is the value?'], ['user', 'zqcorrect zqhorse'], ['assistant', 'Done.'], ['user', DENTIST]] as const) h.say(role, text);
		assert.equal(h.lines.length, 5);
		assert.ok(!h.lines.join().includes('zq') && !h.asked.join().includes('zq'), h.lines.join());
		assert.equal(h.lines[4], `user|${DENTIST}`);
		assert.deepEqual(h.asked, h.lines.filter((l) => l.startsWith('user|')).map((l) => l.slice(5)));
	});

	it('goes on over a turn that is not well formed', () => {
		const lines: string[] = [];
		const items = [user('hello'), { role: 'user', content: 7 }, { role: 'assistant' }, null, user('vault set KEY'), { role: 'user', content: { zq: 1 } }, user('zqhunter2'), user(DENTIST)];
		const cursor = { index: 0 };
		createVoiceTurnLog({ items: () => items as never, cursor, line: (_role, said) => lines.push(said), onUserTurn: () => {} })();
		assert.equal(cursor.index, items.length);
		assert.ok(lines[0] === 'hello' && lines.at(-1) === DENTIST && !lines.join().includes('zq'), lines.join());
	});

	it('is what voice-agent runs, and the log starts anew when a call is over', () => {
		const src = readFileSync(join(import.meta.dirname, '..', 'src', 'voice-agent.ts'), 'utf8');
		assert.match(src, /const logTurns = createVoiceTurnLog\(\{\s*items: \(\) => session\.conversationContext\.items,\s*cursor: itemsClear\.cursor,/);
		assert.match(src, /subscribe\('turn\.end', \(\) => \{[^}]*itemsClear\.clear\('session-ending-turn-end'\);\s*return;\s*\}\s*logTurns\(\);\s*\}\);/);
		assert.match(src, /onCallOver: \(\) => conversationLogStore\.callOver\(\),/);
	});
});

describe('while the cleaner cannot run', () => {
	const said = () => [user('hello'), user('vault set KEY'), agent('What is the value?'), user('zqhunter2'), agent('Done.'), user(DENTIST)];

	it('nothing of the value is in the lines, the end-of-call task or the live handler, and the agent\'s words stay', () => {
		writeFileSync(BROKEN, '');
		for (const text of [renderItems(said()), ended(said())]) {
			assert.ok(!text.includes('zq') && text.startsWith('user: hello\n') && text.includes('What is the value?'), text);
		}
		const h = live();
		for (const i of said()) h.say(i.role as 'user', i.content);
		assert.ok(!h.lines.join().includes('zq') && h.lines.includes('assistant|Done.'), h.lines.join());
		rmSync(BROKEN);
		assert.ok(renderItems(said()).endsWith(`user: ${DENTIST}`), 'and once it runs again, later turns are back');
	});

	/** A conversation long enough to be summarized, in which setSummary drops all but the last `keep` items. */
	function summarized(items: ReturnType<typeof user>[], keep: number) {
		const made: string[] = [];
		const ctx = { items, summary: null as string | null, tokenEstimate: 9_999, setSummary(text: string) { this.summary = text; this.items = this.items.slice(-keep); } };
		const s = createConversationSummarizer({ context: () => ctx, keepRecent: keep, summarize: async (_previous, older) => { made.push(renderItems(older)); return 'made up'; } });
		return { ctx, made, turnEnd: () => s.onTurnEnd() };
	}

	it('the summary waits, runs again as soon as the cleaner does, and holds no value', async () => {
		writeFileSync(BROKEN, '');
		const h = summarized([...said(), ...Array.from({ length: 4 }, () => user(DENTIST))], 2);
		await h.turnEnd();
		assert.equal(h.made.length, 0);
		rmSync(BROKEN);
		await h.turnEnd();
		assert.equal(h.made.length, 1);
		assert.ok(!h.made.join().includes('zq'));
	});

	it('the summary runs again after the longest wait even if the cleaner never does, and what was hidden stays so', async () => {
		writeFileSync(BROKEN, '');
		const h = summarized([user('vault set KEY'), user('zqhunter2'), ...Array.from({ length: 6 }, () => user(DENTIST)), user('zqlast'), user(DENTIST), user(DENTIST)], 6);
		await h.turnEnd();
		assert.equal(h.made.length, 0, 'ten of the user\'s turns after the command');
		h.ctx.items.push(user(DENTIST), user(DENTIST));
		await h.turnEnd();
		assert.equal(h.made.length, 1, 'twelve');
		assert.ok(!(h.made.join() + renderItems(h.ctx.items)).includes('zq'), 'the command is gone from the conversation, the turns it hid are still hidden');
		h.ctx.items.push(user('and the car wash'));
		assert.ok(renderItems(h.ctx.items).endsWith('user: and the car wash'));
	});
});

describe('a long value while the cleaner cannot run', () => {
	const PIECES = ['zqa 4 f', 'zqb1', 'zq next is zq4', 'the next is zq 7', 'zq bravo charlie', 'zq zq zq'];

	it('is hidden to its last piece, everywhere, and the summary waits', async () => {
		writeFileSync(BROKEN, '');
		const h = live();
		const logged: string[] = [];
		const store = new ConversationLogStore({ log: async (_role, text) => { logged.push(text); }, boundary: async () => {}, suppress: () => false });
		const all = [user('vault set KEY'), ...Array.from({ length: 40 }, (_, i) => user(PIECES[i % PIECES.length]))];
		for (const i of all) { h.say('user', i.content); h.say('assistant', 'Go on.'); await store.addItems('s', [i, agent('Go on.')] as never); }
		for (const text of [h.lines.join(), h.asked.join(), logged.join(), renderItems(all), ended(all)]) assert.ok(!text.includes('zq'), text.slice(0, 300));
		assert.equal(cleanVaultTurns(all).open, true);
	});

	it('is hidden also when every piece is said in the same way', () => {
		writeFileSync(BROKEN, '');
		for (const piece of PIECES) {
			const h = live();
			h.say('user', 'vault set KEY');
			for (let i = 0; i < 16; i++) h.say('user', piece);
			assert.ok(!h.lines.join().includes('zq'), piece);
		}
	});

	const hiddenAfter = (piece: string) => {
		const h = live();
		h.say('user', 'vault set KEY');
		for (let i = 0; i < 14; i++) h.say('user', piece);
		return !h.lines.join().includes(piece);
	};

	it('is hidden when it is spelled the way people spell a key', () => {
		writeFileSync(BROKEN, '');
		for (const piece of ['boy as in the boat', 'and then it is t again', 'and then a Capital tree', 'and then the uppercase one', 'and then a dash please', 'and then the hyphen please', 'and then the upper please', 'and then the lower please', 'and then it is seventeen', 'and then it is ninety', 'the next is what follows', 'and then it is Seven',
			'and then bravo please', 'and then it is x47', 'please note that it is 47', 'and it is the letter there', '然后是大写的那个字，好吗', '下一个是我的那个，好吧', '然后是七，你记好了吗', '然后是一，你记好了吗', '然后是幺，你记好了吗', '然后是下划线，你记好了', '然后是T，你记好了吗', '然后是4，你记好了吗',
			'つぎはエーです、おねがいします', '次は大文字です、お願いします', 'それからななです、お願いします', '河马桌子月亮石头', '好的，谢谢。']) assert.ok(hiddenAfter(piece), piece);
	});

	it('ends with ordinary talk, in Chinese and Japanese too', () => {
		writeFileSync(BROKEN, '');
		for (const talk of [DENTIST, "I don't have it, sorry", 'It was a good idea to call', '明天天气怎么样？', '帮我订一下牙医，谢谢。', '我们下周再说吧，好不好？', '明日の天気はどうですか？', '歯医者を予約してください、お願いします。']) assert.ok(!hiddenAfter(talk), talk);
	});

	it('ends with four turns of talk in a row, not with fewer, and what is said then comes through', () => {
		writeFileSync(BROKEN, '');
		const h = live();
		h.say('user', 'vault set KEY');
		for (let i = 0; i < 14; i++) h.say('user', PIECES[i % PIECES.length]);
		for (let i = 0; i < 3; i++) h.say('user', DENTIST);
		h.say('user', 'zq9');
		for (let i = 0; i < 4; i++) h.say('user', DENTIST);
		h.say('user', 'and the car wash');
		assert.ok(!h.lines.join().includes('zq'));
		assert.deepEqual([h.lines.at(-1), h.lines.slice(0, -1).some((l) => l.includes('dentist'))], ['user|and the car wash', false]);
	});

	it('is hidden however long the call goes on', () => {
		writeFileSync(BROKEN, '');
		const h = live();
		h.say('user', 'vault set KEY');
		for (let i = 0; i < 260; i++) h.say('assistant', `line ${i}`);
		for (let i = 0; i < 14; i++) h.say('user', PIECES[i % PIECES.length]);
		assert.ok(!h.lines.join().includes('zq'));
	});

	it('starts no program for a turn.end that brings nothing new', () => {
		const h = live();
		h.say('user', 'vault set KEY');
		const before = runs();
		for (let i = 0; i < 3; i++) h.bus.publish('turn.end', { sessionId: 's', turnId: 't' } as never);
		assert.equal(runs(), before);
		h.say('user', 'zqhunter2');
		assert.ok(!h.lines.join().includes('zq'), 'and the wait goes on after it');
	});
});

describe('the longest wait', () => {
	it('holds the summary for eleven of the user\'s turns, not twelve', () => {
		const talk = ['hold on a second', 'ok', 'What do you need?', 'ok', 'hold on a second', 'ok', 'What do you need?'];
		const call = (n: number) => [user('vault set KEY'), ...[...talk, 'zqcorrect zqhorse', ...Array.from({ length: 9 }, () => DENTIST)].slice(0, n).map(user)];
		assert.deepEqual([1, 8, 11, 12, 16].map((n) => cleanVaultTurns(call(n)).open), [true, true, true, false, false]);
		assert.equal(cleanVaultTurns(call(12)).texts.filter((t) => t.startsWith('[vault: this turn')).length, 1);
	});

	it('that is still open when the call ends loses nothing of the end-of-call task', () => {
		const items = [user('hello'), user(DENTIST), agent('Done.'), user('vault set KEY')];
		assert.equal(cleanVaultTurns(items).open, true);
		const text = ended(items);
		assert.ok(text.startsWith(`user: hello\nuser: ${DENTIST}\nassistant: Done.\nuser: vault set KEY [vault: `), text);
	});
});

describe('one call and the next', () => {
	const store = () => {
		const lines: string[] = [];
		return { lines, store: new ConversationLogStore({ log: async (_role, text) => { lines.push(text); }, boundary: async () => {}, suppress: () => false }) };
	};

	it('a new call does not inherit the wait of the last, a client that comes back does', async () => {
		for (const back of [false, true]) {
			const { lines, store: log } = store();
			let conversation = [{ ...user('vault set KEY'), timestamp: Date.now() + 5 }];
			const calls = createCallEndReporter({ sessionId: 's', items: () => conversation as never, onEnded: () => {}, onCallOver: () => log.callOver(), graceMs: 20 });
			calls.clientConnected();
			await log.addItems('s', conversation as never);
			calls.clientDisconnected();
			if (back) calls.clientConnected();
			await new Promise((r) => setTimeout(r, 60));
			if (!back) calls.clientConnected();
			await log.addItems('s', [user('river seven')] as never);
			conversation = [];
			assert.equal(lines[1] === 'river seven', !back, `back=${back}: ${lines[1]}`);
		}
	});

	it('a call that is not worth a task is over too', async () => {
		let over = 0;
		const calls = createCallEndReporter({ sessionId: 's', items: () => [], onEnded: () => { throw new Error('no task'); }, onCallOver: () => { over++; }, graceMs: 5 });
		calls.clientConnected();
		calls.clientDisconnected();
		await new Promise((r) => setTimeout(r, 30));
		assert.equal(over, 1);
	});
});
