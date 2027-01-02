/** Bring one open window to the front by the title the user said: one osascript call, no screenshot.
 *  It raises a window and changes nothing inside it. */

import { execFile } from 'node:child_process';

export interface WindowEntry {
	app: string;
	title: string;
}

export type WindowChoice =
	| { status: 'match'; index: number }
	| { status: 'ambiguous'; candidates: string[]; matches: number }
	| { status: 'not_found' };

/** Pick the window whose title (or, failing that, app name) best matches; a tie is never guessed.
 *  Self-contained on purpose: its source is placed in the lookup script, so both run the same code. */
export function chooseWindow(windows: Array<{ app: string; title: string }>, wanted: string): WindowChoice {
	const w = String(wanted || '').trim().toLowerCase();
	if (!w) return { status: 'not_found' };
	let best: number[] = [];
	let bestKey = 99;
	for (let i = 0; i < windows.length; i++) {
		// No inner functions: the transpiler may wrap them in helpers the script does not have.
		const ranks = [9, 9];
		const labels = [windows[i].title, windows[i].app];
		for (let k = 0; k < 2; k++) {
			const l = String(labels[k] || '').trim().toLowerCase();
			ranks[k] = !l ? 9 : l === w ? 0 : l.indexOf(w) === 0 ? 1 : l.indexOf(w) >= 0 ? 2 : 9;
		}
		// A title match always beats an app-name match: "Notes" is the window called Notes before the Notes app.
		const key = ranks[0] < 9 ? ranks[0] : ranks[1] < 9 ? 10 + ranks[1] : 99;
		if (key === 99) continue;
		if (key < bestKey) { bestKey = key; best = []; }
		if (key === bestKey) best.push(i);
	}
	if (!best.length) return { status: 'not_found' };
	if (best.length > 1) {
		const names: string[] = [];
		for (const i of best) {
			const n = windows[i].title ? `${windows[i].app}: ${windows[i].title}` : windows[i].app;
			if (names.indexOf(n) < 0) names.push(n);
		}
		return { status: 'ambiguous', candidates: names.slice(0, 6), matches: best.length };
	}
	return { status: 'match', index: best[0] };
}

export type FocusWindowStatus = 'raised' | 'ambiguous' | 'not_found' | 'not_trusted' | 'failed';

export interface FocusWindowResult {
	status: FocusWindowStatus;
	app?: string;
	title?: string;
	candidates?: string[];
	matches?: number;
	scanned?: number;
	ms?: number;
	error?: string;
}

/** The lookup, as JavaScript for Automation. argv: wanted title, app name (or ''). */
export const FOCUS_WINDOW_JXA = `var chooseWindow = ${chooseWindow.toString()};\n` + String.raw`
function run(argv) {
	var t0 = Date.now();
	var wanted = String(argv[0] || '').trim();
	var appOnly = String(argv[1] || '').trim().toLowerCase();
	var out = function (o) { o.ms = Date.now() - t0; return JSON.stringify(o); };
	if (!wanted) return out({ status: 'failed', error: 'no window name given' });
	ObjC.import('ApplicationServices');
	ObjC.bindFunction('AXIsProcessTrusted', ['bool', []]);
	if (!$.AXIsProcessTrusted()) return out({ status: 'not_trusted' });
	var se = Application('System Events');
	var procs = se.applicationProcesses.whose({ backgroundOnly: false })();
	var found = [];
	var asked = 0, refused = 0;
	for (var i = 0; i < procs.length; i++) {
		var name = '';
		try { name = procs[i].name(); } catch (e) { continue; }
		if (appOnly && name.toLowerCase() !== appOnly) continue;
		var wins = [];
		asked++;
		try { wins = procs[i].windows(); } catch (e) { refused++; continue; }
		for (var j = 0; j < wins.length; j++) {
			var title = '';
			try { title = wins[j].name() || ''; } catch (e) { /* untitled */ }
			found.push({ app: name, title: title, proc: i, win: j });
		}
	}
	if (asked && refused === asked) return out({ status: 'not_trusted' });
	var pick = chooseWindow(found, wanted);
	if (pick.status !== 'match') { pick.scanned = found.length; return out(pick); }
	var hit = found[pick.index];
	var win = procs[hit.proc].windows[hit.win];
	var restored = false;
	try { if (win.attributes.byName('AXMinimized').value()) { win.attributes.byName('AXMinimized').value = false; restored = true; } } catch (e) { /* not minimizable */ }
	// Windows are addressed by position, and un-minimizing can reorder them: find it again by title.
	if (restored && hit.title) {
		var again = procs[hit.proc].windows();
		for (var k = 0; k < again.length; k++) {
			try { if (again[k].name() === hit.title) { win = again[k]; break; } } catch (e) { /* untitled */ }
		}
	}
	win.actions.byName('AXRaise').perform();
	procs[hit.proc].frontmost = true;
	return out({ status: 'raised', app: hit.app, title: hit.title, scanned: found.length });
}
`;

/** Read the script's one line of JSON; anything else is a failure. */
export function parseFocusWindowOutput(stdout: string): FocusWindowResult {
	try {
		const parsed = JSON.parse(String(stdout).trim()) as FocusWindowResult;
		if (parsed && typeof parsed.status === 'string') return parsed;
	} catch { /* fall through */ }
	return { status: 'failed', error: `unreadable lookup output: ${String(stdout).trim().slice(0, 120)}` };
}

export function focusWindowArgs(title: string, app = ''): string[] {
	// `--` ends option parsing: a name that starts with a dash is a name, never an option.
	return ['-l', 'JavaScript', '-e', FOCUS_WINDOW_JXA, '--', title, app];
}

/** Runs osascript; replaceable so tests stand in for the accessibility layer. */
export type OsascriptRunner = (args: string[], timeoutMs: number) => Promise<{ stdout: string; error?: string }>;

export const runOsascript: OsascriptRunner = (args, timeoutMs) => new Promise(resolve => {
	execFile('osascript', args, { timeout: timeoutMs }, (err, stdout, stderr) => {
		resolve({ stdout: String(stdout ?? ''), error: err ? String(stderr || err.message) : undefined });
	});
});

/** Raise the named window. Never throws; `error` carries osascript's own text for the setup hint. */
export async function focusWindow(title: string, app = '', run: OsascriptRunner = runOsascript): Promise<FocusWindowResult> {
	const r = await run(focusWindowArgs(title, app), 8_000);
	if (r.error && !r.stdout.trim()) return { status: 'failed', error: r.error.split('\n')[0].slice(0, 300) };
	return parseFocusWindowOutput(r.stdout);
}
