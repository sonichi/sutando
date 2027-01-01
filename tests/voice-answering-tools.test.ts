/** Which voice tools answer a turn outright, and how an action on this computer is reported to the turn check. */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { SCREEN_ACTION_TOOLS, actionArgs, actionOutcome, answeringToolNames, reportActions, STILL_RUNNING, WORKED_STATUSES } from '../src/voice-answering-tools.js';

const src = (f: string) => readFileSync(join(import.meta.dirname ?? '.', '..', 'src', f), 'utf-8');

describe('answering tools', () => {
	it('every screen action names an inline tool on the owner\'s table', () => {
		const declared = src('inline-tools.ts') + src('browser-tools.ts');
		const owner = /export const ownerOnlyTools = forHostPlatform\(\[([\s\S]*?)\]\);/.exec(src('inline-tools.ts'))?.[1] ?? '';
		for (const name of SCREEN_ACTION_TOOLS) {
			assert.match(declared, new RegExp(`name: '${name}',`), `${name} is declared`);
			const id = name.replace(/_(\w)/g, (_m, c: string) => c.toUpperCase()) + 'Tool';
			assert.match(owner, new RegExp(`\\b${id}\\b`), `${name} is owner-only`);
		}
	});

	it('is the skills\' answering tools and cancel_task; a screen action, looking, status and work leave the turn to the check', () => {
		assert.deepEqual([...answeringToolNames(['read_room'])], ['read_room', 'cancel_task']);
	});
});

describe('actions on this computer', () => {
	it('say in code whether it worked: only a word from the closed list reads as done', () => {
		assert.equal(actionOutcome({ status: 'switched', app: 'Slack' }), 'switched');
		assert.equal(actionOutcome({ status: 'failed', error: 'no  such\napp' }), 'failed: not found');
		// A miss that is not worded "failed": the tool answered, and the action did not go through.
		for (const miss of ['not_found', 'no_window', 'setup_required', 'ambiguous', 'at_limit', 'not_trusted', 'found', 'disabled']) {
			assert.equal(actionOutcome({ status: miss }), `not done: ${miss}`);
		}
		for (const odd of [undefined, null, 'ok', {}, { status: 3 }, { status: '' }]) assert.equal(actionOutcome(odd), 'not done: finished, result unknown');
		for (const word of WORKED_STATUSES) assert.equal(actionOutcome({ status: word }), word);
		assert.match(STILL_RUNNING, /^left to the user: /);
		assert.ok(actionOutcome({ error: 'x'.repeat(900) }).length < 180);
	});

	it('tell only the safe argument values: no typed text, no query, no values of unknown fields', () => {
		assert.equal(actionArgs('type_text', { text: 'hunter2 is my password', mode: 'append' }), '{"text":"22 chars","mode":"append"}');
		assert.equal(actionArgs('open_url', { url: 'https://me:pw@example.com/a/b?token=s3cret#frag' }), '{"url":"https://example.com/a/b"}');
		assert.equal(actionArgs('open_url', { url: 'example.com/x?code=s3cret' }), '{"url":"example.com/x"}');
		assert.equal(actionArgs('open_url', { url: 'mailto:ana@example.com?body=s3cret' }), '{"url":"mailto:"}');
		assert.equal(actionArgs('open_file', { path: '/Users/me/private/report.pdf' }), '{"path":"report.pdf"}');
		assert.equal(actionArgs('press_key', { key: 'enter', modifiers: ['command'], app: 'Slack' }), '{"key":"enter","modifiers":["command"],"app":"Slack"}');
		assert.equal(actionArgs('press_key', { key: 'hunter2' }), '{"key":"7 chars"}');
		assert.equal(actionArgs('click', { shortcut: 'cmd+shift+5' }), '{"shortcut":"cmd+shift+5"}');
		assert.equal(actionArgs('click_control', { name: 'Downloads', extra: 's3cret' }), '{"name":"Downloads","extra":"(not shown)"}');
		assert.equal(actionArgs('brand_new_tool', { secret: 's3cret', n: 4 }), '{"secret":"(not shown)","n":"(not shown)"}');
		assert.equal(actionArgs('focus_window', { title: 'Budget', app: 'Numbers' }, ['title', 'app']), '{"title":"Budget","app":"Numbers"}');
		assert.equal(actionArgs('type_text', { text: 'abc' }, ['text']), '{"text":"3 chars"}', 'a skill cannot widen an inline tool');
		assert.equal(actionArgs('close_tab', undefined), '{}');
	});

	it('the report carries the safe values, not the raw arguments', async () => {
		const seen: string[] = [];
		const [tool] = reportActions([{ name: 'type_text', execute: async (_a: object) => ({ status: 'typed' }) }], new Set(['type_text']), (_n, a) => { seen.push(a); });
		await tool.execute({ text: 'hunter2' });
		assert.deepEqual(seen, ['{"text":"7 chars"}']);
	});

	it('tell an error as its class, never its text', () => {
		const echoed = 'Type: Command failed: osascript -e tell application "System Events" to keystroke "hunter2"';
		assert.equal(actionOutcome({ error: echoed }), 'failed: error');
		assert.equal(actionOutcome({ error: 'Failed to open https://x.test/?t=s3cret: spawnSync osascript ETIMEDOUT' }), 'failed: timed out');
		assert.equal(actionOutcome({ error: 'No Chrome tab found matching "s3cret"' }), 'failed: not found');
		assert.equal(actionOutcome({ error: 'press_key: could not switch to Nope, so no key was pressed.' }), 'failed: app switch failed');
	});

	it('a press only the user may make is final, not work left over', () => {
		assert.equal(actionOutcome({ status: 'user_must_press' }), 'left to the user: user_must_press');
	});

	it('a scroll whose key went through is done, though nobody saw the page move: the core would only press the same key again', () => {
		assert.equal(actionOutcome({ status: 'scrolled', moved: null }), 'scrolled');
		assert.equal(actionOutcome({ status: 'scrolled', moved: true }), 'scrolled');
		assert.equal(actionOutcome({ status: 'at_limit', moved: false }), 'not done: at_limit');
		assert.equal(actionOutcome({ status: 'setup_required', moved: false }), 'not done: setup_required');
	});

	it('a skill tool\'s safe fields reach the report', async () => {
		const seen: string[] = [];
		const [tool] = reportActions([{ name: 'make_folder', execute: async (_a: object) => ({ status: 'ok' }) }], new Set(['make_folder']), (_n, a) => { seen.push(a); }, { make_folder: ['folder'] });
		await tool.execute({ folder: 'Bench' });
		assert.deepEqual(seen, ['{"folder":"Bench"}']);
		assert.match(src('voice-agent.ts'), /noteInlineAction\(\.\.\.a\), personalVoiceSurface\.actionFields\);/);
	});

	it('are reported when they start; the result and a throw reach the caller unchanged, and other tools are not touched', async () => {
		const seen: Array<[string, string, Promise<string>]> = [];
		const boom = new Error('no permission');
		const tools = [
			{ name: 'switch_app', execute: async (a: { app: string }) => ({ status: 'switched', app: a.app }) },
			{ name: 'scroll', execute: async () => { throw boom; } },
			{ name: 'work', execute: async () => ({ status: 'pending' }) },
		];
		const [app, scroll, work] = reportActions(tools as never, new Set(['switch_app', 'scroll']), (...a) => { seen.push(a); }) as typeof tools;
		assert.equal(work, tools[2]);
		assert.deepEqual(await app.execute({ app: 'Slack' }), { status: 'switched', app: 'Slack' });
		await assert.rejects(scroll.execute({} as never), boom);
		assert.deepEqual(await Promise.all(seen.map(async ([n, a, o]) => [n, a, await o])), [['switch_app', '{"app":"Slack"}', 'switched'], ['scroll', '{}', 'failed: permission needed']]);
	});

	it('the voice agent wires the screen actions and the skills\' actions to the session\'s relay agent', () => {
		const agent = src('voice-agent.ts');
		assert.match(agent, /new Set\(\[\.\.\.SCREEN_ACTION_TOOLS, \.\.\.personalVoiceSurface\.actionTools\]\)/);
		assert.match(agent, /noteInlineAction = \(\.\.\.a\) => relayAgent\.noteInlineAction\(\.\.\.a\);/);
	});
});
