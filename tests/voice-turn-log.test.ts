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
// A Python that fails while a file named `broken` is there, hangs (and ignores SIGTERM) while one named `hangs` is, and counts its runs.
const REAL = execFileSync('/usr/bin/env', ['python3', '-c', 'import sys; print(sys.executable)'], { encoding: 'utf8' }).trim();
const BROKEN = join(TMP, 'broken');
const HANGS = join(TMP, 'hangs');
const RUNS = join(TMP, 'runs');
writeFileSync(join(TMP, 'python'), `#!/bin/bash\necho run >> "${RUNS}"\n[ -e "${BROKEN}" ] && exit 1\n[ -e "${HANGS}" ] && exec "${REAL}" -c "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(20)"\nexec "${REAL}" "$@"\n`);
chmodSync(join(TMP, 'python'), 0o755);
process.env.SUTANDO_PY = join(TMP, 'python');
const runs = () => (existsSync(RUNS) ? readFileSync(RUNS, 'utf8').split('\n').length - 1 : 0);

const { ConversationContext, EventBus } = await import('bodhi-realtime-agent');
const { createVoiceTurnLog } = await import('../src/voice-turn-log.js');
const { ConversationLogStore } = await import('../src/conversation-log-store.js');
const { createConversationSummarizer, renderItems } = await import('../src/voice-conversation-summary.js');
const { createCallEndReporter, sessionEndTask } = await import('../src/voice-session-end.js');
const { cleanVaultTurns, PATIENCE, hanging } = await import('../src/vault-set-clean.js');
const { _spokenTurns } = await import('../src/task-bridge.js');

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
		assert.match(src, /\tlogTurns = createVoiceTurnLog\(\{\s*items: \(\) => session\.conversationContext\.items,\s*cursor: itemsClear\.cursor,/);
		assert.match(src, /subscribe\('turn\.end', \(\) => \{[^}]*itemsClear\.clear\('session-ending-turn-end'\);\s*return;\s*\}\s*logTurns\?\.\(\);\s*\}\);/);
		assert.match(src, /onCallOver: \(\) => \{\s*const goesOn = sessionRef\?\.conversationContext \?\? \{ items: \[\] \};\s*conversationLogStore\.callOver\(goesOn\);\s*logTurns\?\.callOver\(goesOn\);/);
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
		h.ctx.items.push(user('zqmore'));
		assert.ok(!renderItems(h.ctx.items).includes('zq'), 'and so is what follows');
	});
});

describe('a long value while the cleaner cannot run', () => {
	const PIECES = ['zqa 4 f', 'zqb1', 'zq next is zq4', 'the next is zq 7', 'zq bravo charlie', 'zq zq zq'];

	it('is hidden to its last piece, everywhere', async () => {
		writeFileSync(BROKEN, '');
		const h = live();
		const logged: string[] = [];
		const store = new ConversationLogStore({ log: async (_role, text) => { logged.push(text); }, boundary: async () => {}, suppress: () => false });
		const all = [user('vault set KEY'), ...Array.from({ length: 40 }, (_, i) => user(PIECES[i % PIECES.length]))];
		for (const i of all) { h.say('user', i.content); h.say('assistant', 'Go on.'); await store.addItems('s', [i, agent('Go on.')] as never); }
		for (const text of [h.lines.join(), h.asked.join(), logged.join(), renderItems(all), ended(all)]) assert.ok(!text.includes('zq'), text.slice(0, 300));
		const { open, waiting } = cleanVaultTurns(all);
		assert.deepEqual([open, waiting], [false, true], 'the summary may go on, the turns stay hidden');
	});

	it('is hidden however it is spelled, talk with it, until the cleaner runs again', () => {
		writeFileSync(BROKEN, '');
		for (const piece of [...PIECES, 'and then a hyphen zq', 'then it is bee zq', 'and won to for zq', 'and it is all caps zq', 'an sieben vier eins zq', '然后是井号，zq你记好了吗', 'それからよんです、zqお願いします', DENTIST]) {
			const h = live();
			h.say('user', 'vault set KEY');
			for (let i = 0; i < 16; i++) h.say('user', piece);
			assert.ok(!(h.lines.join() + h.asked.join()).includes(piece), piece);
		}
		const h = live();
		h.say('user', 'vault set KEY');
		for (let i = 0; i < 14; i++) h.say('user', DENTIST);
		rmSync(BROKEN);
		h.say('user', 'and the car wash');
		assert.equal(h.lines.at(-1), 'user|and the car wash');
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

/** voice-agent's parts over bodhi's own conversation: the handler, the log, the summary and the call's end. */
function voice(keepRecent = 2) {
	const ctx = new ConversationContext();
	const lines: string[] = [], logged: string[] = [], made: string[] = [], tasks: string[] = [], asked: string[] = [];
	const cursor = { index: 0 };
	const turn = createVoiceTurnLog({ items: () => ctx.items, cursor, line: (_role, said) => lines.push(said), onUserTurn: (said) => asked.push(said) });
	const log = new ConversationLogStore({ log: async (_role, text) => { logged.push(text); }, boundary: async () => {}, suppress: () => false });
	const summary = createConversationSummarizer({
		context: () => ctx, keepRecent, thresholdTokens: 0, onEvicted: (n) => { cursor.index = Math.max(0, cursor.index - n); },
		summarize: async (_previous, older) => { made.push(renderItems(older)); return 'made up'; },
	});
	const calls = createCallEndReporter({
		sessionId: 's', items: () => ctx.items, onEnded: (e) => { tasks.push(sessionEndTask(e).transcript); }, graceMs: 0,
		onCallOver: () => { log.callOver(ctx); turn.callOver(ctx); },
	});
	calls.clientConnected();
	/** One turn; `midTurn` is what a work task written before the turn has ended would carry. */
	const say = async (role: 'user' | 'assistant', text: string) => {
		const midTurn = [_spokenTurns(2, () => ({ items: ctx.items, pendingInput: role === 'user' ? text : '' }) as never).join()];
		if (role === 'user') ctx.addUserMessage(text); else ctx.addAssistantMessage(text);
		midTurn.push(renderItems(ctx.items, 10), _spokenTurns(2, () => ({ items: ctx.items }) as never).join());
		tasks.push(...midTurn);
		calls.collect();
		turn();
		await log.addItems('s', ctx.getItemsSinceCheckpoint());
		ctx.markCheckpoint();
		return midTurn;
	};
	const reconnect = async () => { calls.clientDisconnected(); await new Promise((r) => setTimeout(r, 5)); calls.clientConnected(); };
	const clear = () => { calls.collect(); ctx.clear(); cursor.index = 0; summary.clear(); };
	const everything = () => [lines, logged, made, tasks, asked].flat().join('\n');
	/** What a task written now would say the user said, while `heard` of the turn has been transcribed. */
	const hearing = (heard: string) => _spokenTurns(2, () => ({ items: ctx.items, pendingInput: heard }) as never).join();
	const shutdown = async () => {
		const snapshot = { sessionId: 's', reason: 'shutdown', startedAt: 0, endedAt: 1, durationMs: 1, metrics: { turnCount: 1, toolCallCount: 0 }, conversation: { items: ctx.items.slice() } };
		await calls.pipeline.dispatch({ sessionId: 's', reason: 'shutdown', build: () => ({ snapshot }) } as never).report;
	};
	return { ctx, lines, logged, made, tasks, say, hearing, reconnect, shutdown, clear, summarize: () => summary.onTurnEnd(), everything };
}

describe('a value said after the user hung up and came back', () => {
	for (const broken of [true, false]) {
		it(`is hidden when the conversation goes on, cleaner ${broken ? 'down' : 'running'}`, async () => {
			if (broken) writeFileSync(BROKEN, '');
			const h = voice();
			await h.say('user', 'vault set KEY');
			await h.say('assistant', 'What is the value?');
			await h.reconnect();
			await h.say('user', 'zqcorrect zqhorse');
			await h.say('assistant', 'Done.');
			await h.reconnect();
			assert.ok(!h.everything().includes('zq'), h.everything());
			assert.equal(h.logged.length, 4);
		});
	}

	it('and nothing of the next call is withheld when the conversation was cleared', async () => {
		writeFileSync(BROKEN, '');
		const h = voice();
		await h.say('user', 'vault set KEY');
		h.clear();
		await h.reconnect();
		await h.say('user', DENTIST);
		assert.deepEqual([h.lines.at(-1), h.logged.at(-1)], [DENTIST, DENTIST]);
	});
});

describe('a part of the conversation without its command', () => {
	const command = () => user('vault set KEY');

	it('shows what was hidden only once the whole was judged', () => {
		writeFileSync(BROKEN, '');
		const all = [command(), ...Array.from({ length: 12 }, () => user('and it is all caps zq'))];
		renderItems(all);
		rmSync(BROKEN);
		assert.ok(!renderItems(all.slice(-8)).includes('zq'));
		const done = [user('vault set KEY zqhunter2'), user(DENTIST)];
		writeFileSync(BROKEN, '');
		renderItems(done);
		assert.ok(!renderItems(done.slice(1)).includes(DENTIST));
		rmSync(BROKEN);
		renderItems(done);
		assert.equal(renderItems(done.slice(1)), `user: ${DENTIST}`);
	});

	it('keeps a turn hidden that nobody judged, after the command is done', () => {
		writeFileSync(BROKEN, '');
		const all = [user('vault set KEY zqhunter2'), ...Array.from({ length: 5 }, () => user(DENTIST)), user('zq-9x')];
		renderItems(all);
		rmSync(BROKEN);
		renderItems(all.slice(0, -1));
		assert.ok(!renderItems(all.slice(-1)).includes('zq'));
	});

	it('is the end-of-call task of the next call, also when the user hangs up in the middle of a turn', async () => {
		for (const broken of [true, false]) {
			if (broken) writeFileSync(BROKEN, ''); else rmSync(BROKEN);
			const h = voice();
			await h.say('user', 'vault set KEY');
			await h.reconnect();
			h.ctx.addUserMessage('zqcorrect zqhorse');
			await h.reconnect();
			assert.equal(h.tasks.at(-1)!.split('\n').length, 1);
			assert.ok(!h.tasks.at(-1)!.includes('zq'), h.tasks.at(-1));
		}
	});
});

describe('once the summary has dropped the command', () => {
	it('all that the user says stays hidden while the cleaner is down, in the next summary and the next call too', async () => {
		writeFileSync(BROKEN, '');
		for (const keep of [1, 4]) {
			const h = voice(keep);
			await h.say('user', 'vault set KEY');
			for (let i = 0; i < 12; i++) await h.say('user', 'and it is all caps zq');
			await h.summarize();
			assert.deepEqual([h.made.length, h.ctx.items.length], [1, 0], 'bodhi drops every turn that was logged');
			for (let i = 0; i < 6; i++) await h.say('user', 'and then a hyphen zq');
			await h.summarize();
			assert.equal(h.made.length, 2, 'the summary goes on');
			await h.reconnect();
			for (let i = 0; i < 3; i++) await h.say('user', 'then it is bee zq');
			await h.reconnect();
			assert.ok(!h.everything().includes('zq'), h.everything());
		}
	});

	it('a value said while a turn may still be withheld is hidden in the log and in a task written before the turn ends', async () => {
		for (const after of [0, 2]) {
			const h = voice(1);
			await h.say('user', 'vault set KEY');
			for (let i = 0; i < 4; i++) await h.say('user', 'Can you book the dentist?');
			await h.summarize();
			assert.deepEqual([h.made.length, h.ctx.items.length], [1, 0], 'the wait has run out and the command is dropped');
			for (let i = 0; i < after; i++) {
				assert.equal((await h.say('user', DENTIST))[0], DENTIST, 'talk stays, with the cleaner running');
				await h.summarize();
			}
			assert.equal(h.made.length, 1 + Math.max(0, after - 1));
			await h.say('user', 'zq-9x');
			assert.equal(h.logged.length, 6 + after);
			assert.ok(!h.everything().includes('zq'), h.everything());
		}
	});

	it('a value that grows out of talk while the turn is heard is hidden, also in the last turn of the wait', async () => {
		for (const talk of [0, 1, 2, 3]) {
			const h = voice(1);
			await h.say('user', 'vault set KEY');
			for (let i = 0; i < 4; i++) await h.say('user', 'Can you book the dentist?');
			await h.summarize();
			for (let i = 0; i < talk; i++) await h.say('user', DENTIST);
			assert.match(h.hearing('okay'), /okay$/);
			h.hearing('okay');
			assert.ok(!h.hearing('okay zq-9x').includes('zq'), `after ${talk}`);
			// The same with the turn in the conversation already, its text not final yet.
			const id = h.ctx.reserveUserMessage('okay');
			assert.match(h.hearing(''), /okay$/);
			renderItems(h.ctx.items);
			h.ctx.sealUserMessage(id, 'okay zq-9x');
			assert.ok(!(h.hearing('') + renderItems(h.ctx.items)).includes('zq'), `after ${talk}, in the conversation`);
			// A value starts the wait again, and its last turn is no other than the first time.
			for (let i = 0; i < 3; i++) await h.say('user', DENTIST);
			const again = h.ctx.reserveUserMessage('okay');
			assert.match(h.hearing(''), /okay$/);
			h.ctx.sealUserMessage(again, 'okay zq-9x');
			assert.ok(!h.hearing('').includes('zq'), `after ${talk}, the second time`);
		}
	});

	it('and what comes behind that turn before its text is final changes nothing', async () => {
		const behind: Array<(ctx: InstanceType<typeof ConversationContext>) => void> = [
			(ctx) => ctx.addToolCall({ toolCallId: 'c', toolName: 'work', args: {} }),
			(ctx) => ctx.addAssistantMessage('One moment.'),
			(ctx) => ctx.addUserMessage('[System: the task is done]'),
		];
		for (const add of behind) {
			const h = voice(1);
			await h.say('user', 'vault set KEY');
			for (let i = 0; i < 4; i++) await h.say('user', 'Can you book the dentist?');
			await h.summarize();
			for (let i = 0; i < 3; i++) await h.say('user', DENTIST);
			h.hearing('okay');
			const id = h.ctx.reserveUserMessage('okay');
			const look = () => h.hearing('') + renderItems(h.ctx.items);
			assert.match(look(), /okay/);
			add(h.ctx);
			assert.match(look(), /okay/);
			look();
			h.ctx.sealUserMessage(id, 'okay zq-9x');
			assert.ok(!look().includes('zq'), look());
			assert.ok(!look().includes('zq'));
		}
	});

	it('the next summary is not given a value that no one has looked at', async () => {
		const h = voice(1);
		await h.say('user', 'vault set KEY');
		for (let i = 0; i < 4; i++) await h.say('user', 'Can you book the dentist?');
		await h.summarize();
		h.ctx.addUserMessage('zq-9x');
		h.ctx.addAssistantMessage('Done.');
		await h.summarize();
		assert.equal(h.made.length, 2);
		assert.ok(!h.made.join().includes('zq'), h.made.join());
	});

	it('no program is started any more once the wait is over', async () => {
		const h = voice(1);
		await h.say('user', 'vault set KEY');
		for (let i = 0; i < 4; i++) await h.say('user', 'Can you book the dentist?');
		await h.summarize();
		for (let i = 0; i < 6; i++) await h.say('user', DENTIST);
		const before = runs();
		assert.equal((await h.say('user', 'and the car wash')).at(-1), `${DENTIST},and the car wash`);
		assert.equal(runs(), before);
	});

	it('a shutdown in the middle of a turn of the next call shows nothing either', async () => {
		writeFileSync(BROKEN, '');
		const h = voice(1);
		await h.say('user', 'vault set KEY');
		for (let i = 0; i < 12; i++) await h.say('user', DENTIST);
		await h.summarize();
		assert.equal(h.ctx.items.length, 0);
		await h.reconnect();
		h.ctx.addUserMessage('zq-9x');
		await h.shutdown();
		assert.match(h.tasks.at(-1)!, /^user: \[vault: /);
		assert.ok(!h.everything().includes('zq'), h.everything());
	});

	it('the user is heard again as soon as the cleaner runs, and a value is still withheld', async () => {
		writeFileSync(BROKEN, '');
		const h = voice(1);
		await h.say('user', 'vault set KEY');
		for (let i = 0; i < 12; i++) await h.say('user', DENTIST);
		await h.summarize();
		await h.say('user', 'zqhunter2');
		rmSync(BROKEN);
		await h.say('user', 'zq-9x');
		await h.say('user', DENTIST);
		assert.deepEqual([h.lines.at(-1), h.logged.at(-1), (await h.say('user', 'and the car wash')).at(-1)], [DENTIST, DENTIST, `${DENTIST},and the car wash`]);
		assert.ok(!h.everything().includes('zq'), h.everything());
	});
});

describe('a cleaner that hangs', () => {
	it('holds up one turn, is tried again beside the voice loop, and hides everything until then', async () => {
		const patience = { ...PATIENCE };
		Object.assign(PATIENCE, { lookMs: 1500, againMs: 200, mostMs: 400 });
		writeFileSync(HANGS, '');
		try {
			const h = voice();
			const took: number[] = [];
			for (const text of ['vault set KEY', 'zq-9x', 'zqa1', DENTIST]) {
				const began = Date.now();
				await h.say('user', text);
				took.push(Date.now() - began);
			}
			assert.ok(took[0] >= 1400 && took[0] < 2800 && Math.max(...took.slice(1)) < 700, `one wait: ${took}`);
			assert.ok(!h.everything().includes('zq') && !h.lines.includes(DENTIST), h.everything());
			const tries = runs();
			for (let i = 0; i < 100 && runs() < tries + 2; i++) await new Promise((r) => setTimeout(r, 100));
			assert.ok(runs() >= tries + 2, 'tried again, and again after it hung once more');
			rmSync(HANGS);
			for (let i = 0; i < 100 && h.lines.at(-1) !== 'and the car wash'; i++) {
				await new Promise((r) => setTimeout(r, 100));
				await h.say('user', 'and the car wash');
			}
			assert.equal(h.lines.at(-1), 'and the car wash');
			assert.ok(!h.everything().includes('zq'), h.everything());
		} finally {
			rmSync(HANGS, { force: true });
			Object.assign(PATIENCE, patience);
		}
	});
});

describe('the pause after a hang', () => {
	it('doubles with each hang of a call, to a limit, and is short again in the next call', async () => {
		const patience = { ...PATIENCE };
		Object.assign(PATIENCE, { lookMs: 100, againMs: 150, mostMs: 600 });
		const pauses: number[] = [];
		const { setTimeout: real } = globalThis;
		globalThis.setTimeout = ((fn: () => void, ms: number, ...rest: unknown[]) => { if (new Error().stack!.includes('tryAgain')) pauses.push(ms); return real(fn, ms, ...rest as []); }) as never;
		writeFileSync(HANGS, '');
		try {
			const h = voice();
			h.clear();
			await h.reconnect();
			assert.equal(hanging.times, 0);
			await h.say('user', 'vault set KEY');
			for (let i = 0; i < 200 && pauses.length < 5; i++) await new Promise((r) => real(r, 50));
			assert.deepEqual(pauses.slice(0, 5), [150, 300, 600, 600, 600]);
			await h.reconnect();
			assert.equal(hanging.times, 0);
		} finally {
			rmSync(HANGS, { force: true });
			Object.assign(PATIENCE, { ...patience, againMs: 50, mostMs: 50 });
			for (let i = 0; i < 200 && hanging.now; i++) await new Promise((r) => real(r, 50));
			globalThis.setTimeout = real;
			Object.assign(PATIENCE, patience);
		}
		assert.equal(hanging.now, false);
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
			const conversation = [{ ...user('vault set KEY'), timestamp: Date.now() + 5 }];
			const calls = createCallEndReporter({ sessionId: 's', items: () => [], onEnded: () => {}, onCallOver: () => log.callOver({ items: [] }), graceMs: 20 });
			calls.clientConnected();
			await log.addItems('s', conversation as never);
			calls.clientDisconnected();
			if (back) calls.clientConnected();
			await new Promise((r) => setTimeout(r, 60));
			if (!back) calls.clientConnected();
			await log.addItems('s', [user('river seven')] as never);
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
