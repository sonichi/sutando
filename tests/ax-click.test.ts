/**
 * click_control: the pure parts of the by-name click, and the contract that keeps
 * a committing control from being pressed without the caller's confirmation.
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
			assert.ok(isCommitLabel(label), `${label} must need confirmation`);
		}
	});

	it('leaves navigation and drafting controls alone', () => {
		for (const label of ['Reload', 'Back', 'Search', 'New Folder', 'Reply', 'File', 'Desktop', 'Compose', 'Postpone', 'Sender', 'Payments history', 'Formatting']) {
			assert.ok(!isCommitLabel(label), `${label} must not need confirmation`);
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
		const args = axClickArgs(name, { confirmed: false });
		assert.deepEqual(args.slice(0, 3), ['-l', 'JavaScript', '-e']);
		assert.equal(args[3], AX_CLICK_JXA);
		assert.equal(args[4], name);
		assert.ok(!args[3].includes(name));
	});

	it('sends confirmation only when the caller gave it', () => {
		assert.equal(axClickArgs('Send')[6], '0');
		assert.equal(axClickArgs('Send', { confirmed: true })[6], '1');
		assert.equal(axClickArgs('Send', { mode: 'find' })[5], 'find');
	});

	it('passes the way-out pattern, and a background app only when asked', () => {
		assert.equal(axClickArgs('OK')[10], '');
		assert.equal(axClickArgs('OK', { bundleId: 'com.example.app' })[10], 'com.example.app');
		assert.equal(axClickArgs('OK')[11], WAY_OUT_LABEL_SOURCE);
	});
});

const WINDOW = [{ role: 'AXButton', subrole: '' }, { role: 'AXToolbar', subrole: '' }, { role: 'AXWindow', subrole: 'AXStandardWindow' }];
const SHEET = [{ role: 'AXButton', subrole: '' }, { role: 'AXSheet', subrole: '' }, { role: 'AXWindow', subrole: 'AXStandardWindow' }];
const DIALOG = [{ role: 'AXButton', subrole: '' }, { role: 'AXWindow', subrole: 'AXDialog' }];
const gate = (label: string, ancestors: typeof WINDOW, confirmed = false) =>
	pressGate(label, ancestors, confirmed, COMMIT_LABEL_SOURCE, WAY_OUT_LABEL_SOURCE);

describe('ask-first rule', () => {
	it('holds the OK of an "are you sure" dialog until the user has said yes', () => {
		assert.equal(gate('OK', DIALOG), 'in_dialog');
		assert.equal(gate('OK', DIALOG, true), '');
	});

	it('holds every button in a sheet, dialog or system dialog that is not a way out', () => {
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

	it('leaves an ordinary window control alone, and still holds a committing label there', () => {
		assert.equal(gate('OK', WINDOW), '');
		assert.equal(gate('Reload', WINDOW), '');
		assert.equal(gate('Send', WINDOW), 'commit_label');
		assert.equal(gate('Send', WINDOW, true), '');
	});

	it('does not let a way-out word excuse a longer label', () => {
		assert.equal(gate('Cancel Subscription', DIALOG), 'in_dialog');
		assert.equal(gate('Close and Delete', DIALOG), 'commit_label');
	});
});

describe('lookup script', () => {
	it('runs the same ask-first rule the tests call', () => {
		assert.ok(AX_CLICK_JXA.startsWith('var pressGate = '), 'the rule\u2019s source must lead the script');
		const embedded = new Function(`${AX_CLICK_JXA.slice(0, AX_CLICK_JXA.indexOf("ObjC.import('ApplicationServices')"))}; return pressGate;`)();
		assert.equal(embedded('OK', DIALOG, false, COMMIT_LABEL_SOURCE, WAY_OUT_LABEL_SOURCE), 'in_dialog');
		assert.equal(embedded('Cancel', DIALOG, false, COMMIT_LABEL_SOURCE, WAY_OUT_LABEL_SOURCE), '');
	});

	it('asks the rule before any press or row selection', () => {
		const guard = AX_CLICK_JXA.indexOf('var why = pressGate(hit.label, ancestors, confirmed, commitSource, wayOutSource)');
		assert.ok(guard > 0, 'the confirmation guard must exist');
		assert.ok(AX_CLICK_JXA.indexOf("return done('needs_confirmation')") > guard);
		for (const act of ['AXUIElementPerformAction(target', "$('AXSelected')"]) {
			assert.ok(AX_CLICK_JXA.indexOf(act) > guard, `${act} must come after the confirmation guard`);
		}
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

	it('passes confirmation through only as a strict true', () => {
		assert.ok(TOOLS.includes('confirmed: confirmed === true'));
	});
});
