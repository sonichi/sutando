/**
 * The relay's default work check: local rules, no model call.
 * Run: npx tsx --test tests/work-request-rules.test.ts
 */
import { describe, it, after } from 'node:test';
import assert from 'node:assert/strict';
import { ruleWorkCheck, ruleLane, sameRequest, relayChecksFor, createRuleWorkCheck } from '../src/work-request-rules.js';
import { RelayAgent, createVoiceTaskStore } from '../src/relay-agent.js';
import type { WorkCheck, WorkCheckInput } from '../src/work-request-check.js';
import { resolveRelayCheck } from '../src/voice-config.js';

const check = (task: string, recentConversation = '', extra: Partial<WorkCheckInput> = {}): WorkCheck =>
	ruleWorkCheck({ task, recentConversation, ...extra });

describe('rules: ask only when a request names a kind of thing but not which one', () => {
	const cases: Array<[string, string, string, WorkCheck]> = [
		// [why, task, recent words, verdict]  — the Gemini prompt's own examples first.
		['prompt example: "the PR", Chinese user', 'Check the status of the PR', 'user: 帮我查一下那个 PR 的状态', { action: 'ask', question: '你说的是哪个 PR？' }],
		['prompt example: PR with its number', 'Check the status of PR 5302', 'user: 帮我查一下 PR5302 的状态', { action: 'submit', lane: 'quick' }],
		['prompt example: "the meeting notes"', 'Summarize the meeting notes', 'user: 帮我总结一下会议纪要', { action: 'ask', question: '你说的是哪个会议？' }],
		['prompt example: a set, not one thing', 'List the PRs merged this week in sonichi/sutando', '', { action: 'submit', lane: 'quick' }],
		['prompt example: a bare number', 'Check 5332', 'user: 帮我查一下 5428 改了什么\nuser: 帮我查一下 5332', { action: 'submit', lane: 'quick' }],
		['prompt example: not filled in from the earlier request', 'Check the status of that PR', 'user: 帮我查一下 PR 5302 的状态\nassistant: PR 5302 is merged.\nuser: 帮我查一下那个 PR 的状态', { action: 'ask', question: '你说的是哪个 PR？' }],
		['English user gets an English question', 'Can you check that PR?', 'user: can you check that PR?', { action: 'ask', question: 'Which PR do you mean?' }],
		['Chinese task, Chinese noun', '帮我总结一下那场会议', 'user: 帮我总结一下那场会议', { action: 'ask', question: '你说的是哪个会议？' }],
		['a restaurant, said the Chinese way', '那个餐馆的 menu', 'user: 帮我查一下那个餐馆的 menu', { action: 'ask', question: '你说的是哪个餐馆？' }],
		['a person', 'Email that person the agenda', 'user: email that person the agenda', { action: 'ask', question: 'Who do you mean?' }],
		['the possessive is still unnamed', "What's the PR's status?", "user: what's the PR's status?", { action: 'ask', question: 'Which PR do you mean?' }],
		['the user answering "which one?"', 'Check the status of the PR', 'assistant: 你说的是哪个 PR？\nuser: 5302', { action: 'submit', lane: 'quick' }],
		['a name identifies it', 'Check the PR Susan opened', '', { action: 'submit', lane: 'quick' }],
		['a qualifier identifies it', 'Open the file I sent yesterday', '', { action: 'submit', lane: 'quick' }],
		['a file name identifies it', 'Summarize the file notes.md', '', { action: 'submit', lane: 'quick' }],
		['a quoted title identifies it', 'Find the document "Q3 plan"', '', { action: 'submit', lane: 'quick' }],
		['a selector picks one', 'Check the latest PR', '', { action: 'submit', lane: 'quick' }],
		['a Chinese modifier identifies it', '帮我查一下那个修登录的 PR', '', { action: 'submit', lane: 'quick' }],
		['an indefinite question is about no specific thing', 'What is a pull request?', '', { action: 'submit', lane: 'quick' }],
		['"the problem" is not "the PR"', 'Explain the problem with caching', '', { action: 'submit' }],
		['这个人工智能 is not "this person"', '介绍一下这个人工智能产品', '', { action: 'submit' }],
		['"the doc" names one, "the docs" is a set', 'Read the docs on caching', '', { action: 'submit', lane: 'quick' }],
	];
	for (const [why, task, recent, want] of cases) {
		it(why, () => assert.deepEqual(check(task, recent), want));
	}
});

describe('rules: adversarial inputs submit, never ask or swallow', () => {
	const cases: Array<[string, string, WorkCheck]> = [
		['empty', '', { action: 'submit' }],
		['whitespace', '   \n\t ', { action: 'submit' }],
		['greeting', 'hello', { action: 'submit' }],
		['thanks', 'thanks!', { action: 'submit' }],
		['Chinese greeting', '你好', { action: 'submit' }],
		['punctuation only', '???', { action: 'submit' }],
		['a question', 'What time is it in Tokyo?', { action: 'submit', lane: 'quick' }],
		['a command', 'Send Bob the agenda', { action: 'submit', lane: 'quick' }],
	];
	for (const [why, task, want] of cases) {
		it(why, () => assert.deepEqual(check(task), want));
	}

	it('long dictation: decided at once, an identifier anywhere counts, a long verb wins', () => {
		const body = 'please write a report about the meeting with the vendors and include what everyone said about pricing and timelines '.repeat(400);
		const t0 = Date.now();
		assert.deepEqual(check(`${body} for the Q3 review`), { action: 'submit', lane: 'long' });
		assert.deepEqual(check('x'.repeat(50_000)), { action: 'submit' });
		assert.deepEqual(check('the '.repeat(20_000) + 'PR'), { action: 'ask', question: 'Which PR do you mean?' });
		assert.ok(Date.now() - t0 < 1_000, `took ${Date.now() - t0}ms`);
	});
});

describe('rules: lane', () => {
	const cases: Array<[string, string | undefined]> = [
		['Draw a picture of a squirrel', 'long'],
		['Create a calorie tracking app that estimates calories from food photos', 'long'],
		['Write a report comparing the three vendors', 'long'],
		['Research the best CRM for a small team', 'long'],
		['帮我画一只松鼠', 'long'],
		['帮我写一份周报', 'long'],
		['Check the status of PR 5302', 'quick'],
		['How many PRs were merged this week?', 'quick'],
		['Remind me at 5 to call mom', 'quick'],
		['Write an email to Bob saying I am late', 'quick'],
		['帮我查一下 5334 的状态', 'quick'],
		['hello', undefined],
	];
	for (const [task, want] of cases) it(task, () => assert.equal(ruleLane(task), want));
});

describe('rules: duplicate only for the same request again', () => {
	const open = [{ id: 'task-9', text: 'Check the status of PR 5333' }];
	const cases: Array<[string, string, WorkCheck]> = [
		['the same words', 'Check the status of PR 5333', { action: 'duplicate', of: 'task-9' }],
		['reworded with filler', 'can you check the status of PR 5333 please', { action: 'duplicate', of: 'task-9' }],
		['another number is another request', 'Check the status of PR 5334', { action: 'submit', lane: 'quick' }],
		['another ask on the same PR is new', 'Merge PR 5333', { action: 'submit', lane: 'quick' }],
		['a longer request on the same PR is new', 'Check the status of PR 5333 and post it to the team', { action: 'submit', lane: 'quick' }],
	];
	for (const [why, task, want] of cases) {
		it(why, () => assert.deepEqual(check(task, '', { openTasks: open }), want));
	}
	it('a task answered a moment ago counts too', () => {
		assert.deepEqual(check('Check the status of PR 5333', '', { answeredTasks: open }), { action: 'duplicate', of: 'task-9' });
	});
	it('the same words in another order are another request', () => {
		assert.equal(sameRequest('Move the report from Drafts to Archive', 'Move the report from Archive to Drafts'), false);
		const moved = [{ id: 'task-7', text: 'Move the report from Drafts to Archive' }];
		assert.equal(check('Move the report from Archive to Drafts', '', { openTasks: moved }).action, 'submit');
		assert.deepEqual(check('please move the report from Drafts to Archive', '', { openTasks: moved }), { action: 'duplicate', of: 'task-7' });
	});
	it('one changed qualifier is a correction, not a duplicate', () => {
		const ask = 'Summarize the December planning notes from the finance team, including vendor costs, renewal deadlines, staffing plans, and budget assumptions';
		const fix = ask.replace('including', 'excluding');
		assert.equal(sameRequest(ask, fix), false);
		assert.equal(check(fix, '', { openTasks: [{ id: 'task-8', text: ask }] }).action, 'submit');
		assert.equal(sameRequest('Do not merge PR 5333', 'Do merge PR 5333'), false);
	});
	it('prepositions, single letters and a leading minus make another request', () => {
		for (const [a, b] of [
			['Copy file A to B', 'Copy file B to A'],
			['Set the thermostat to -5', 'Set the thermostat to 5'],
			['Turn it up', 'Turn it'],
			['Add Alice to the team', 'Add Alice and the team'],
			['Reply to Bob for Alice', 'Reply for Bob to Alice'],
			['Turn on the lights', 'Turn the lights'],
		]) assert.equal(sameRequest(a, b), false, `${a} / ${b}`);
	});
	it('politeness around the same request changes nothing', () => {
		for (const [a, b] of [
			['Check PR 5333', 'check PR 5333 again'],
			['Check PR 5333', 'Could you please check PR 5333?'],
			['查一下 5334 的状态', '请帮我再查一下 5334 的状态'],
		]) assert.equal(sameRequest(a, b), true, `${a} / ${b}`);
	});
	it('empty texts never match', () => {
		assert.equal(sameRequest('', ''), false);
		assert.equal(sameRequest('???', '!!!'), false);
	});
});

describe('relayCheck choice: no model call unless the owner opted in to Gemini', () => {
	const realFetch = globalThis.fetch;
	after(() => { globalThis.fetch = realFetch; });

	it('the default runs the rules on the work call, has no turn check, and never fetches', async () => {
		let fetched = 0;
		globalThis.fetch = (async () => { fetched++; return new Response('{}'); }) as typeof fetch;
		const { check: c, classify } = relayChecksFor({ judge: 'rules' }, { apiKey: () => 'k' });
		assert.equal(classify, undefined);
		assert.deepEqual(await c!({ task: 'Check the status of the PR', recentConversation: 'user: check the status of the PR' }), { action: 'ask', question: 'Which PR do you mean?' });
		assert.equal(fetched, 0);
	});

	it('an install with no relayCheck key gets the rules and no turn classifier', () => {
		const { check: c, classify } = relayChecksFor(resolveRelayCheck({}, 'm0'), { apiKey: () => 'k' });
		assert.ok(c);
		assert.equal(classify, undefined);
	});

	it('off is no check at all', () => {
		assert.deepEqual(relayChecksFor(null, { apiKey: () => 'k' }), {});
	});

	it('the Gemini judge is kept as the opt-in, on both checks', async () => {
		const urls: string[] = [];
		globalThis.fetch = (async (u: unknown) => { urls.push(String(u)); return new Response(JSON.stringify({ candidates: [{ content: { parts: [{ text: '{"action":"submit","lane":"long"}' }] } }] })); }) as typeof fetch;
		const { check: c, classify } = relayChecksFor({ judge: 'gemini', model: 'gemini-x' }, { apiKey: () => 'k' });
		assert.ok(classify);
		assert.deepEqual(await c!({ task: 'build an app', recentConversation: '' }), { action: 'submit', lane: 'long' });
		assert.match(urls[0], /models\/gemini-x:generateContent/);
	});
});

describe('the relay with the rules', () => {
	const tick = (ms: number) => new Promise((r) => setTimeout(r, ms));
	const relayWith = (recent: string) => {
		const submitted: Array<Record<string, unknown>> = [];
		const relay = new RelayAgent({
			store: createVoiceTaskStore(),
			check: createRuleWorkCheck(),
			recentConversation: () => recent,
			submit: async (args) => { submitted.push(args); return { status: 'pending', taskId: `task-${submitted.length}`, queuedAhead: 0, watcherOnline: true, message: 'm' }; },
		});
		return { relay, submitted };
	};

	it('a request with a blank is not submitted; the user is asked once, then the answer goes as it is', async () => {
		const { relay, submitted } = relayWith('user: 帮我查一下那个 PR 的状态');
		assert.match(await relay.invoke('w', { task: 'Check the status of the PR' }), /你说的是哪个 PR？/);
		assert.deepEqual(submitted, []);
		void relay.invoke('w', { task: 'Check the status of the newest PR' });
		await tick(5);
		assert.deepEqual(submitted.map((a) => a.task), ['Check the status of the newest PR']);
	});

	it('a complete request goes with the rules\' lane', async () => {
		const { relay, submitted } = relayWith('user: draw me a squirrel');
		void relay.invoke('w', { task: 'Draw a picture of a squirrel', lane: 'quick' });
		await tick(5);
		assert.deepEqual(submitted, [{ task: 'Draw a picture of a squirrel', lane: 'long' }]);
	});
});
