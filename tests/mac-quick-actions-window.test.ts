/** focus_window: the pure window choice, the script that embeds it, and the tool against a fake accessibility layer. */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { runInNewContext } from 'node:vm';
import { FOCUS_WINDOW_JXA, chooseWindow, focusWindow, focusWindowArgs, parseFocusWindowOutput, type OsascriptRunner } from '../skills/mac-quick-actions/window.js';
import { createFocusWindowTool } from '../skills/mac-quick-actions/tools.js';
import { actionOutcome } from '../src/voice-answering-tools.js';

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

/** Runs the whole script against a fake System Events. A window list may reorder once one is un-minimized. */
function runScript(o: { trusted?: boolean; apps: Array<{ name: string; windows: string[] | null; minimized?: string }>; wanted: string }) {
	const raised: string[] = [];
	const procs = o.apps.map((a) => {
		let order = a.windows ?? [];
		let minimized = a.minimized;
		// A window is addressed by position, as a JXA specifier is: what it names can change.
		const at = (j: number) => ({
			name: () => order[j],
			attributes: { byName: () => ({
				get value() { return () => order[j] === minimized; },
				set value(_v: unknown) { order = [minimized!, ...order.filter((t) => t !== minimized)]; minimized = undefined; },
			}) },
			actions: { byName: () => ({ perform: () => { raised.push(order[j]); } }) },
		});
		const list = () => { if (!a.windows) throw new Error('not allowed assistive access'); return order.map((_t, j) => at(j)); };
		const windows = new Proxy(list, { get: (_t, j) => at(Number(j)) });
		return { name: () => a.name, windows };
	});
	const $ = { AXIsProcessTrusted: () => o.trusted ?? true };
	const ObjC = { import: () => {}, bindFunction: () => {} };
	const Application = () => ({ applicationProcesses: { whose: () => () => procs } });
	const run = runInNewContext(`${FOCUS_WINDOW_JXA}; run`, { $, ObjC, Application }) as (argv: string[]) => string;
	return { result: parseFocusWindowOutput(run([o.wanted, ''])), raised };
}

describe('the lookup script against a fake System Events', () => {
	it('without the Accessibility permission it says so, not that the window is missing', () => {
		const apps = [{ name: 'Numbers', windows: ['Budget'] }];
		assert.equal(runScript({ trusted: false, apps, wanted: 'Budget' }).result.status, 'not_trusted');
		assert.equal(runScript({ apps: [{ name: 'Numbers', windows: null }, { name: 'Notes', windows: null }], wanted: 'Budget' }).result.status, 'not_trusted');
		assert.equal(runScript({ apps: [{ name: 'Numbers', windows: null }, ...apps], wanted: 'Budget' }).result.status, 'raised');
		assert.equal(runScript({ apps, wanted: 'spotify' }).result.status, 'not_found');
	});

	it('raises the window it chose even when un-minimizing reorders the list', () => {
		const r = runScript({ apps: [{ name: 'Terminal', windows: ['logs', 'build'], minimized: 'build' }], wanted: 'build' });
		assert.equal(r.result.status, 'raised');
		assert.deepEqual(r.raised, ['build']);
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

	it('a missing Accessibility permission comes back with the setup step, and does not count as done', { skip: process.platform !== 'darwin' }, async () => {
		const r = await createFocusWindowTool(fake('{"status":"not_trusted"}').run).execute({ title: 'Budget' }, {} as never) as { status?: string; error?: string };
		assert.match(r.error ?? '', /Privacy & Security → Accessibility/);
		assert.equal(actionOutcome({ status: r.status }), 'not done: not_trusted');
		assert.equal(actionOutcome(r), 'failed: permission needed');
	});

	it('logs the sizes of the spoken title and app, never the words', { skip: process.platform !== 'darwin' }, async () => {
		const lines: string[] = [];
		const real = console.log;
		console.log = (m: string) => { lines.push(String(m)); };
		try {
			await createFocusWindowTool(fake('{"status":"not_found","scanned":3}').run).execute({ title: 'Secret plan', app: 'Notes' }, {} as never);
		} finally { console.log = real; }
		assert.match(lines.join('\n'), /focus_window title=11 characters in=5 characters → not_found/);
		assert.doesNotMatch(lines.join('\n'), /Secret|Notes/);
	});

	it('an ambiguous lookup is returned as is, so the model asks which one', { skip: process.platform !== 'darwin' }, async () => {
		const f = fake('{"status":"ambiguous","candidates":["Terminal: build — zsh","Terminal: logs — zsh"],"matches":2}');
		const r = await createFocusWindowTool(f.run).execute({ title: 'zsh' }, {} as never) as { status?: string; candidates?: string[] };
		assert.equal(r.status, 'ambiguous');
		assert.equal(r.candidates?.length, 2);
	});
});
