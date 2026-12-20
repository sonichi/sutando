/** focus_window: the pure window choice, the script that embeds it, and the tool against a fake accessibility layer. */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { runInNewContext } from 'node:vm';
import { FOCUS_WINDOW_JXA, chooseWindow, focusWindow, focusWindowArgs, parseFocusWindowOutput, type OsascriptRunner } from '../skills/mac-quick-actions/window.js';
import { createFocusWindowTool } from '../skills/mac-quick-actions/tools.js';

const WINDOWS = [
	{ app: 'Google Chrome', title: 'Budget 2027 - Google Sheets' },
	{ app: 'Numbers', title: 'Budget' },
	{ app: 'Terminal', title: 'build — zsh' },
	{ app: 'Terminal', title: 'logs — zsh' },
	{ app: 'Notes', title: '' },
];

describe('which window', () => {
	it('prefers an exact title, then a title that starts with the words, then one that contains them', () => {
		assert.deepEqual(chooseWindow(WINDOWS, 'budget'), { status: 'match', index: 1 });
		assert.deepEqual(chooseWindow(WINDOWS, 'Budget 2027'), { status: 'match', index: 0 });
		assert.deepEqual(chooseWindow(WINDOWS, 'logs'), { status: 'match', index: 3 });
	});

	it('never guesses between equally good matches', () => {
		const r = chooseWindow(WINDOWS, 'zsh');
		assert.equal(r.status, 'ambiguous');
		assert.deepEqual(r.status === 'ambiguous' && r.candidates, ['Terminal: build — zsh', 'Terminal: logs — zsh']);
		assert.equal(chooseWindow([{ app: 'Notes', title: 'A' }, { app: 'Notes', title: 'A' }], 'a').status, 'ambiguous');
	});

	it('falls back to the app name only when no title matches', () => {
		assert.deepEqual(chooseWindow(WINDOWS, 'notes'), { status: 'match', index: 4 });
		assert.equal(chooseWindow([{ app: 'Notes', title: 'x' }, { app: 'Mail', title: 'Notes from Ana' }], 'notes').status, 'match');
		assert.deepEqual(chooseWindow([{ app: 'Notes', title: 'x' }, { app: 'Mail', title: 'Notes from Ana' }], 'notes'), { status: 'match', index: 1 });
	});

	it('finds nothing for an empty or unknown name', () => {
		assert.deepEqual(chooseWindow(WINDOWS, '  '), { status: 'not_found' });
		assert.deepEqual(chooseWindow(WINDOWS, 'spotify'), { status: 'not_found' });
	});
});

describe('the lookup script', () => {
	it('embeds the same choice, and it runs without the test runtime\'s helpers', () => {
		const head = FOCUS_WINDOW_JXA.slice(0, FOCUS_WINDOW_JXA.indexOf('function run('));
		const embedded = runInNewContext(`${head}; chooseWindow`) as typeof chooseWindow;
		for (const w of ['budget', 'zsh', 'notes', 'nothing', 'Budget 2027']) assert.deepEqual(JSON.parse(JSON.stringify(embedded(WINDOWS, w))), chooseWindow(WINDOWS, w), w);
	});

	it('only raises a window: no key, click, close or shell', () => {
		const body = FOCUS_WINDOW_JXA.slice(FOCUS_WINDOW_JXA.indexOf('function run('));
		assert.match(body, /actions\.byName\('AXRaise'\)\.perform\(\)/);
		for (const banned of [/keystroke/i, /keyCode/, /\bclick\b/i, /AXPress/, /AXCancel/, /close\(/, /delete/i, /doShellScript/, /quit/i]) {
			assert.doesNotMatch(body, banned);
		}
	});

	it('passes the spoken words after the option separator', () => {
		const args = focusWindowArgs('-e evil', 'Terminal');
		assert.deepEqual(args.slice(-3), ['--', '-e evil', 'Terminal']);
		assert.deepEqual(args.slice(0, 2), ['-l', 'JavaScript']);
	});

	it('reads only its own JSON; anything else is a failure, never a raise', () => {
		assert.deepEqual(parseFocusWindowOutput('{"status":"raised","app":"Numbers","title":"Budget"}\n'), { status: 'raised', app: 'Numbers', title: 'Budget' });
		assert.equal(parseFocusWindowOutput('garbage').status, 'failed');
		assert.equal(parseFocusWindowOutput('{"nope":1}').status, 'failed');
	});
});

describe('the tool, with a fake accessibility layer', () => {
	const fake = (stdout: string, error?: string): { run: OsascriptRunner; calls: string[][] } => {
		const calls: string[][] = [];
		return { calls, run: async (args) => { calls.push(args); return { stdout, error }; } };
	};

	it('hands the title and app to one lookup and returns what it raised', async () => {
		const f = fake('{"status":"raised","app":"Numbers","title":"Budget","scanned":5,"ms":210}');
		assert.equal((await focusWindow('Budget', 'Numbers', f.run)).status, 'raised');
		assert.deepEqual(f.calls.map(a => a.slice(-2)), [['Budget', 'Numbers']]);
	});

	it('a denied permission comes back as a setup step, not a bare error', { skip: process.platform !== 'darwin' }, async () => {
		const f = fake('', 'execution error: System Events got an error: osascript is not allowed assistive access. (-1719)');
		const r = await createFocusWindowTool(f.run).execute({ title: 'Budget' }, {} as never) as { status?: string; error?: string };
		assert.ok(r.status === 'setup_required' || /focus_window/.test(r.error ?? ''), JSON.stringify(r));
	});

	it('an ambiguous lookup is returned as is, so the model asks which one', { skip: process.platform !== 'darwin' }, async () => {
		const f = fake('{"status":"ambiguous","candidates":["Terminal: build — zsh","Terminal: logs — zsh"],"matches":2}');
		const r = await createFocusWindowTool(f.run).execute({ title: 'zsh' }, {} as never) as { status?: string; candidates?: string[] };
		assert.equal(r.status, 'ambiguous');
		assert.equal(r.candidates?.length, 2);
	});
});
