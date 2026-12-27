// Later words are cleaned too, whoever says them. Every value is made up and carries the mark `zq`.
// Run: npx tsx --test --test-force-exit tests/voice-later-words.test.ts
import { describe, it, after, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const TMP = mkdtempSync(join(tmpdir(), 'voice-later-words-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_TELEMETRY = '0';
for (const d of ['tasks', 'results', 'logs', 'data', 'state']) mkdirSync(join(TMP, d), { recursive: true });
after(() => rmSync(TMP, { recursive: true, force: true }));

const { cleanVaultSet, cleanVaultTurns, forgetRemoved, turnCleaner } = await import('../src/vault-set-clean.js');
const { renderItems } = await import('../src/voice-conversation-summary.js');
const { ConversationLogStore } = await import('../src/conversation-log-store.js');

const user = (content: string) => ({ role: 'user', content });
const agent = (content: string) => ({ role: 'assistant', content });
const texts = (...items: Array<{ role: string; content: string }>) => cleanVaultTurns(items).texts;
beforeEach(() => forgetRemoved());

describe('what was removed once', () => {
	it('is removed from what the assistant says, however it says it, and the rest of the line stays', () => {
		for (const said of ['I stored zq81-Tw4x.', 'I stored ZQ81 TW4X.', 'I stored z q 8 1 t w 4 x.', 'I stored zq81Tw4x.', 'I stored ｚｑ81-Tw4x.'])
			assert.match(texts(user('vault set TEST_KEY zq81-Tw4x'), agent(said))[1], /^I stored \[vault: removed[^\]]*\]\.$/, said);
		assert.equal(texts(user('vault set TEST_KEY'), agent('Which value?'), user('zq81tw4x'), agent('好的，zq81tw4x已保存'))[3], '好的，[vault: removed, it was given for the vault before]已保存');
	});

	it('is found when read out in words, and the other way round', () => {
		for (const [given, said] of [['zq81-Tw4x', 'z q eight one dash T w four x'], ['zq81-Tw4x', 'zq81 minus capital T w 4 x'], ['482137', 'four eight two one three seven'], ['482137', '四八二一三七'],
			['48213765', '4821、3765'], ['48213765', '「4821」・3765'], ['4821', '4 8 2 1'], ['4821', '48-21']]) {
			forgetRemoved();
			assert.match(texts(user(`vault set TEST_KEY ${given}`), agent(`It is ${said}`))[1], /^It is 「?\[vault: removed/, said);
		}
		forgetRemoved();
		assert.doesNotMatch(texts(user('vault set TEST_KEY'), agent('Which value?'), user('zq eight one dash Tw4x'), agent('I stored zq81-Tw4x'))[3], /zq81/);
	});

	it('four digits count only when they stand together', () => {
		for (const said of ['at 12:24', 'on 12/24', 'I have 12. 24 are missing', '12, 24'])
			assert.equal(texts(user('vault set TEST_KEY 1224'), agent(said))[1], said);
	});

	it('digits read out one by one are found with any sign between them', () => {
		for (const said of ['4, 8, 2, 1', '四、八、二、一', 'four eight, two one', 'four eight dash two one'])
			assert.match(texts(user('vault set TEST_KEY 4821'), agent(`It is ${said}`))[1], /^It is \[vault: removed[^\]]*\]$/, said);
	});

	it('an ordinary answer after a question about the command stays in every later request', () => {
		for (const [answer, asks] of [['555-012-3456', 'Call 555-012-3456'], ['20271224', 'Book a table for 20271224'], ['1299.50', 'Send an invoice over 1299.50'], ['A7b-10115', 'Send it to A7b-10115']]) {
			forgetRemoved();
			texts(user('can you do a vault set?'), agent('Yes. What else can I do?'), user(answer));
			assert.deepEqual(texts(user(asks), agent('Done.')), [asks, 'Done.']);
			assert.equal(cleanVaultSet(asks), asks);
		}
	});

	it('a short answer with numbers leaves later sentences whole', () => {
		const line = 'Steps 1 and 2 are done.';
		assert.equal(texts(user('vault set TEST_KEY'), agent('Which value?'), user('one and two'), agent(line))[3], line);
	});

	it('is removed from a request that speaks of the vault, a password, a code or a key, and from no other', () => {
		for (const [given, asks, other] of [['4821', ['Save 4821 with my passwords', 'Put 4821 in the volt', 'Keep 4821 with the other codes', 'Store 4821 as TEST_KEY in the vault', 'Set the door code to 4821', '把密码改成4821'], 'Check PR 4821'],
			['zq eight one dash cd', ['Store zq81-cd as TEST_KEY'], 'Look at zq81-cd'], ['PR5334', [], 'Check the code in PR5334']] as const) {
			forgetRemoved();
			texts(user('vault set TEST_KEY'), agent('Which value?'), user(given === 'PR5334' ? 'check PR5334' : given));
			for (const text of asks) assert.match(cleanVaultSet(text), /\[vault: removed/, text);
			assert.equal(cleanVaultSet(other), other);
		}
	});

	it('a number of volts is no vault', () => {
		texts(user('vault set TEST_KEY'), agent('Which value?'), user('4821'));
		for (const text of ['Order the 4821 volt supply', 'Is 4821 volts too much?', 'Read the codes in PR 4821']) assert.equal(cleanVaultSet(text), text);
	});

	it('is remembered when it came encoded, also beside Chinese words', () => {
		for (const said of ['https://example.com/?q=vault%20set%20TEST_KEY%20zq81-Tw4x', '请打开 https://example.com/?q=%76ault%20set%20TEST_KEY%20zq81-Tw4x']) {
			forgetRemoved();
			const [first, then] = texts(user(said), agent('zq81-Tw4x is stored'));
			assert.doesNotMatch(first + then, /zq81/, said);
			assert.match(then, /is stored$/);
			assert.doesNotMatch(cleanVaultSet('Store zq81-Tw4x'), /zq81/);
		}
	});

	it('a sentence about a key keeps its ordinary words, and gives up only the value', () => {
		const after = (said: string, ...later: Array<ReturnType<typeof user>>) => {
			forgetRemoved();
			texts(user('vault set TEST_KEY zq99-Yy8x'), agent('Stored.'), user(said));
			return cleanVaultTurns(later).texts;
		};
		const compare = 'compare gpt-4o with the other one';
		assert.deepEqual(after('the token model is gpt-4o', user(compare)), [compare]);
		assert.deepEqual(after('rename it to PROD_KEY', agent('PROD_KEY is stored')), ['PROD_KEY is stored']);
		for (const said of ['The password is zq81tw4x for the front door', 'https://example.com/?page=2&q=vault%20set%20KEY%20zq81tw4x', 'vault%20set KEY zq81tw4x'])
			for (const text of after(said, user('try zq81tw4x on the back door as well'), agent('zq81tw4x is stored'))) assert.doesNotMatch(text, /zq81/, said);
	});

	it('is remembered whoever wrote the command', () => {
		assert.doesNotMatch(texts(user('volt set'), agent('I run vault set TEST_KEY zq81-Tw4x'), agent('zq81-Tw4x is stored'))[2], /zq81/);
		forgetRemoved();
		cleanVaultSet('Please run vault set TEST_KEY zq81-Tw4x');
		assert.doesNotMatch(cleanVaultSet('Store zq81-Tw4x'), /zq81/);
	});

	it('is removed from later turns and texts, also when the command has left the conversation', () => {
		const clean = turnCleaner();
		clean([user('vault set TEST_KEY zq81-Tw4x')]);
		for (let n = 0; n < 9; n++) assert.deepEqual(clean([user(`Point ${n} is done`)]), [`Point ${n} is done`]);
		for (const text of [clean([agent('zq81-Tw4x is safe')])[0], clean([user('is zq81-Tw4x safe?')])[0], cleanVaultSet('Store zq81-Tw4x'), renderItems([agent('zq81-Tw4x!')])])
			assert.doesNotMatch(text, /zq81/);
	});

	it('never takes ordinary words with it', () => {
		for (const value of ['yes', '42', '2026', 'sunny', "'next week'"]) {
			const said = `Yes, 42 people come next week, a sunny one in 2026: ${value}`;
			assert.equal(texts(user(`vault set TEST_KEY ${value}`), agent(said))[1], said);
		}
		const other = 'PR 5334 has zq81, and zq81-Tw4xy too';
		assert.equal(texts(user('vault set TEST_KEY zq81-Tw4x'), agent(other))[1], other, 'only the whole of it counts');
	});

	it('a request made while a value was waited for passes when the user makes it again', () => {
		const [, first, , again] = texts(user('vault set TEST_KEY'), user('check PR5334'), agent('Which value?'), user('please have a look at PR5334'));
		assert.match(first, /removed/);
		assert.equal(again, 'please have a look at PR5334');
	});

	it('is forgotten when the call is over, and kept when the next one goes on with the command', () => {
		const items = [user('vault set TEST_KEY zq81-Tw4x')];
		cleanVaultTurns(items);
		forgetRemoved({ items });
		assert.doesNotMatch(cleanVaultSet('zq81-Tw4x'), /zq81/);
		forgetRemoved({ items: [], summary: 'They set a key.' });
		assert.doesNotMatch(cleanVaultSet('zq81-Tw4x'), /zq81/);
		forgetRemoved({ items: [] });
		assert.equal(cleanVaultSet('zq81-Tw4x'), 'zq81-Tw4x');
	});

	it('is not in the log', async () => {
		const lines: string[] = [];
		const log = new ConversationLogStore({ log: async (_r, text) => { lines.push(text); }, boundary: async () => {}, suppress: () => false });
		await log.addItems('s', [user('vault set TEST_KEY zq81-Tw4x'), agent('I stored zq81-Tw4x')].map((i) => ({ ...i, timestamp: 1 })) as never);
		assert.equal(lines.length, 2);
		assert.doesNotMatch(lines.join('\n'), /zq81/);
	});

	it('is forgotten by the voice agent after a call and by the phone after its last one', () => {
		const at = join(import.meta.dirname ?? '.', '..');
		assert.ok(/conversationLogStore\.drain\(\)\.then\(\(\) => forgetRemoved\(goesOn\)\)/.test(readFileSync(join(at, 'src/voice-agent.ts'), 'utf-8')));
		assert.ok(/\.finally\(\(\) => \{ if \(!activeCalls\.size\) forgetRemoved\(\); \}\)/.test(readFileSync(join(at, 'skills/phone-conversation/scripts/conversation-server.ts'), 'utf-8')));
	});
});

describe('a request the model words itself', () => {
	it('is clean in the task file, the log and the state, when the command came in one turn and the rest in the next', async () => {
		const bridge = await import('../src/task-bridge.js');
		const { RelayAgent } = await import('../src/relay-agent.js');
		forgetRemoved();
		const items = [user('vault set TEST_KEY'), agent('Which value?'), user('zq81-Tw4x')];
		bridge.setVoiceTurnsProvider(() => ({ items }));
		const relay = new RelayAgent({ submit: bridge.submitWorkTask, captureOrigin: bridge.captureWorkOrigin, store: bridge.voiceTaskStore });
		const lines: string[] = [];
		const real = { log: console.log, error: console.error };
		console.log = console.error = (...said: unknown[]) => { lines.push(said.join(' ')); };
		const stop = new AbortController();
		try {
			const call = relay.invoke('', { task: 'Store zq81-Tw4x as TEST_KEY' }, stop.signal);
			for (let n = 0; n < 100 && !readdirSync(join(TMP, 'tasks')).length; n++) await new Promise((r) => setTimeout(r, 50));
			await new Promise((r) => setTimeout(r, 100));
			stop.abort();
			await call;
		} finally { Object.assign(console, real); bridge.setVoiceTurnsProvider(null); }
		const files = readdirSync(TMP, { recursive: true, withFileTypes: true }).filter((f) => f.isFile()).map((f) => join(f.parentPath, f.name));
		assert.equal(files.filter((f) => f.startsWith(join(TMP, 'tasks'))).length, 1);
		assert.ok(files.some((f) => f.startsWith(join(TMP, 'state'))), files.join('\n'));
		for (const file of files) assert.ok(!readFileSync(file).includes('zq81'), file);
		assert.match(lines.join('\n'), /Task task-\d+.*Store \[vault: removed/);
		assert.doesNotMatch(lines.join('\n') + JSON.stringify(bridge.voiceTaskStore.list()), /zq81/);
	});
});
