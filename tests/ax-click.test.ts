/**
 * click_control: the pure parts of the by-name click, and the contract that a
 * committing control is never pressed by the tool and a tie is never guessed.
 */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { AX_CLICK_JXA, COMMIT_LABEL_SOURCE, WAY_OUT_LABEL_SOURCE, axClickArgs, isCommitLabel, parseAxClickOutput, pressGate } from '../src/ax-click.js';

const here = dirname(fileURLToPath(import.meta.url));
const TOOLS = readFileSync(join(here, '../src/browser-tools.ts'), 'utf8');
const TABLE = readFileSync(join(here, '../src/inline-tools.ts'), 'utf8');

describe('commit labels', () => {
	it('treats sending, deleting, paying and posting controls as committing', () => {
		for (const label of ['Send', 'Send Message', 'Delete', 'Move to Trash', 'Empty Trash', 'Pay now', 'Buy',
			'Place Order', 'Post', 'Publish', 'Submit', 'Confirm', 'Reply All', 'Sign Out', 'Quit Safari', 'Don’t Save and Discard']) {
			assert.ok(isCommitLabel(label), `${label} must be left to the user`);
		}
	});

	it('leaves navigation and drafting controls alone', () => {
		for (const label of ['Reload', 'Back', 'Search', 'New Folder', 'Reply', 'File', 'Desktop', 'Compose', 'Postpone', 'Sender', 'Payments history', 'Formatting']) {
			assert.ok(!isCommitLabel(label), `${label} must be pressable`);
		}
	});

	it('is a pattern the lookup script can compile', () => {
		assert.doesNotThrow(() => new RegExp(COMMIT_LABEL_SOURCE, 'i'));
	});
});

describe('lookup output', () => {
	it('reads the one JSON line the script prints', () => {
		const r = parseAxClickOutput('{"status":"clicked","app":"Finder","role":"AXButton","label":"back","scanned":64,"ms":104}\n');
		assert.deepEqual(r, { status: 'clicked', app: 'Finder', role: 'AXButton', label: 'back', scanned: 64, ms: 104 });
	});

	it('reports anything else as a failure, never as a click', () => {
		for (const out of ['', 'execution error: nope', '{"app":"Finder"}', '[1,2]', 'null']) {
			assert.equal(parseAxClickOutput(out).status, 'failed', JSON.stringify(out));
		}
	});
});

describe('osascript arguments', () => {
	it('passes the spoken name as its own argument, never inside the script', () => {
		const name = `x'); $.NSTask.launch(); ('`;
		const args = axClickArgs(name);
		assert.deepEqual(args.slice(0, 3), ['-l', 'JavaScript', '-e']);
		assert.equal(args[3], AX_CLICK_JXA);
		assert.equal(args[4], name);
		assert.ok(!args[3].includes(name));
	});

	it('has no argument that could override the rule', () => {
		assert.equal(axClickArgs('Send').length, 11);
		assert.equal(axClickArgs('Send')[5], 'click');
		assert.equal(axClickArgs('Send', { mode: 'find' })[5], 'find');
		assert.equal(axClickArgs('Send')[6], COMMIT_LABEL_SOURCE);
	});

	it('passes the way-out pattern, and a background app only when asked', () => {
		assert.equal(axClickArgs('OK')[9], '');
		assert.equal(axClickArgs('OK', { bundleId: 'com.example.app' })[9], 'com.example.app');
		assert.equal(axClickArgs('OK')[10], WAY_OUT_LABEL_SOURCE);
	});
});

const WINDOW = [{ role: 'AXButton', subrole: '' }, { role: 'AXToolbar', subrole: '' }, { role: 'AXWindow', subrole: 'AXStandardWindow' }];
const SHEET = [{ role: 'AXButton', subrole: '' }, { role: 'AXSheet', subrole: '' }, { role: 'AXWindow', subrole: 'AXStandardWindow' }];
const DIALOG = [{ role: 'AXButton', subrole: '' }, { role: 'AXWindow', subrole: 'AXDialog' }];
const gate = (label: string, ancestors: typeof WINDOW) => pressGate(label, ancestors, COMMIT_LABEL_SOURCE, WAY_OUT_LABEL_SOURCE);

describe('what the tool will not press', () => {
	it('never presses the OK of an "are you sure" dialog, and takes no argument that could make it', () => {
		assert.equal(gate('OK', DIALOG), 'in_dialog');
		assert.equal(pressGate.length, 4, 'label, ancestors and the two patterns: no confirmation argument');
	});

	it('leaves every button in a sheet, dialog or system dialog that is not a way out', () => {
		for (const label of ['OK', 'Yes', 'Continue', 'Done', 'Replace', 'Don\u2019t Save', "Don't Save", 'Move to Bin', 'Allow']) {
			assert.equal(gate(label, SHEET) !== '', true, `${label} in a sheet`);
			assert.equal(gate(label, DIALOG) !== '', true, `${label} in a dialog`);
			assert.equal(gate(label, [{ role: 'AXButton', subrole: '' }, { role: 'AXWindow', subrole: 'AXSystemDialog' }]) !== '', true, `${label} in a system dialog`);
		}
	});

	it('lets the ways out of a dialog through', () => {
		for (const label of ['Cancel', 'cancel', 'Close', 'Don\u2019t Allow', "Don't Allow", 'Not Now', ' Cancel ']) {
			assert.equal(gate(label, DIALOG), '', label);
		}
	});

	it('presses an ordinary window control, and never a committing label there', () => {
		assert.equal(gate('OK', WINDOW), '');
		assert.equal(gate('Reload', WINDOW), '');
		assert.equal(gate('Send', WINDOW), 'commit_label');
		assert.equal(gate('Delete', WINDOW), 'commit_label');
	});

	it('does not let a way-out word excuse a longer label', () => {
		assert.equal(gate('Cancel Subscription', DIALOG), 'in_dialog');
		assert.equal(gate('Close and Delete', DIALOG), 'commit_label');
	});
});

describe('lookup script', () => {
	it('runs the same rule the tests call', () => {
		assert.ok(AX_CLICK_JXA.startsWith('var pressGate = '), 'the rule\u2019s source must lead the script');
		const embedded = new Function(`${AX_CLICK_JXA.slice(0, AX_CLICK_JXA.indexOf("ObjC.import('ApplicationServices')"))}; return pressGate;`)();
		assert.equal(embedded('OK', DIALOG, COMMIT_LABEL_SOURCE, WAY_OUT_LABEL_SOURCE), 'in_dialog');
		assert.equal(embedded('Cancel', DIALOG, COMMIT_LABEL_SOURCE, WAY_OUT_LABEL_SOURCE), '');
	});

	it('asks the rule before any press or row selection', () => {
		const guard = AX_CLICK_JXA.indexOf('var why = pressGate(hit.label, ancestors, commitSource, wayOutSource)');
		assert.ok(guard > 0, 'the guard must exist');
		assert.ok(AX_CLICK_JXA.indexOf("return done('user_must_press')") > guard);
		for (const act of ['AXUIElementPerformAction(target', "$('AXSelected')"]) {
			assert.ok(AX_CLICK_JXA.indexOf(act) > guard, `${act} must come after the guard`);
		}
	});

	it('has no way to be told the user confirmed', () => {
		assert.ok(!/confirmed/.test(AX_CLICK_JXA));
		assert.ok(!/confirmed/.test(TOOLS.slice(TOOLS.indexOf("name: 'click_control'"), TOOLS.indexOf('// --- Point at'))));
	});

	it('never picks one of several equally good matches, and never stops at the first', () => {
		const tie = AX_CLICK_JXA.indexOf('if (best.length > 1)');
		const pick = AX_CLICK_JXA.indexOf('var hit = best[0]');
		assert.ok(tie > 0 && pick > tie, 'the tie check must come before a match is picked');
		assert.ok(AX_CLICK_JXA.slice(tie, pick).includes("status: 'ambiguous'"));
		assert.ok(!AX_CLICK_JXA.includes('if (key === 0) return'), 'the walk must not stop at the first exact match');
	});

	it('does not pick a match when the walk was cut short', () => {
		const cut = AX_CLICK_JXA.indexOf('if (!complete)');
		assert.ok(cut > 0 && cut < AX_CLICK_JXA.indexOf('var hit = best[0]'));
		assert.ok(AX_CLICK_JXA.includes('{ complete = false; return; }'));
	});

	it('gives the rule the matched control\u2019s whole ancestor chain', () => {
		assert.ok(AX_CLICK_JXA.includes('for (var at = target; at; at = at.parent)'));
		assert.ok(AX_CLICK_JXA.includes("subrole: text(at.el, 'AXSubrole')"));
	});

	it('refuses to act when the process is not trusted for accessibility', () => {
		assert.ok(AX_CLICK_JXA.includes("status: 'not_trusted'"));
	});

	it('bounds the walk by element count and by time', () => {
		assert.ok(AX_CLICK_JXA.includes('scanned >= maxElements || Date.now() - t0 > maxMs'));
	});
});

describe('click_control tool', () => {
	it('is declared beside click and offered to the owner only', () => {
		assert.ok(TOOLS.includes("name: 'click_control'"));
		const owner = TABLE.slice(TABLE.indexOf('export const ownerOnlyTools'));
		assert.ok(owner.includes('clickControlTool'), 'click_control must be an owner-only tool');
		const anyCaller = TABLE.slice(TABLE.indexOf('export const anyCallerTools'), TABLE.indexOf('export const ownerOnlyTools'));
		assert.ok(!anyCaller.includes('clickControlTool'), 'click_control must not reach unverified callers');
	});

	it('takes the name and nothing else', () => {
		assert.ok(TOOLS.includes('await clickControlByName(name);'));
	});
});
