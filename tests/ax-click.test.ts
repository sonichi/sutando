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
		assert.equal(args[4], '--');
		assert.equal(args[5], name);
		assert.ok(!args[3].includes(name));
	});

	it('has no argument that could override the rule', () => {
		assert.equal(axClickArgs('Send').length, 12);
		assert.equal(axClickArgs('Send')[6], 'click');
		assert.equal(axClickArgs('Send', { mode: 'find' })[6], 'find');
		assert.equal(axClickArgs('Send')[7], COMMIT_LABEL_SOURCE);
	});

	it('ends option parsing before the name, so a name starting with a dash is never an option', () => {
		for (const name of ['-e return 1', '-ereturn 1', '-l AppleScript', '--', '-s o']) {
			const args = axClickArgs(name);
			assert.equal(args.indexOf('--'), 4, 'the separator comes right after the script');
			assert.equal(args[5], name);
			assert.equal(args.filter(a => a === '-e').length, 1, 'only the tool\u2019s own -e is an option');
		}
	});

	it('passes the way-out pattern, and a background app only when asked', () => {
		assert.equal(axClickArgs('OK')[10], '');
		assert.equal(axClickArgs('OK', { bundleId: 'com.example.app' })[10], 'com.example.app');
		assert.equal(axClickArgs('OK')[11], WAY_OUT_LABEL_SOURCE);
	});
});

const SIDEBAR = [{ role: 'AXRow', subrole: '' }, { role: 'AXOutline', subrole: '' }, { role: 'AXScrollArea', subrole: '' }, { role: 'AXWindow', subrole: 'AXStandardWindow' }];
const MESSAGES = [{ role: 'AXRow', subrole: '' }, { role: 'AXTable', subrole: '' }, { role: 'AXWindow', subrole: 'AXStandardWindow' }];
const TOOLBAR = [{ role: 'AXButton', subrole: '' }, { role: 'AXToolbar', subrole: '' }, { role: 'AXWindow', subrole: 'AXStandardWindow' }];
const DIALOG = [{ role: 'AXButton', subrole: '' }, { role: 'AXWindow', subrole: 'AXDialog' }];
const DIALOG_SIDEBAR = [{ role: 'AXRow', subrole: '' }, { role: 'AXOutline', subrole: '' }, { role: 'AXSheet', subrole: '' }, { role: 'AXWindow', subrole: 'AXStandardWindow' }];
const gate = (role: string, label: string, ancestors: Array<{ role: string; subrole: string }>, own: string[] = [label]) =>
	pressGate(role, label, own, ancestors, COMMIT_LABEL_SOURCE, WAY_OUT_LABEL_SOURCE);

describe('what the tool acts on', () => {
	it('puts the cursor in a text field of any kind', () => {
		for (const role of ['AXTextField', 'AXTextArea', 'AXComboBox', 'AXSearchField']) assert.equal(gate(role, 'Search', TOOLBAR), '', role);
	});

	it('selects a row of an outline, such as a sidebar', () => {
		assert.equal(gate('AXRow', 'Downloads', SIDEBAR), '');
	});

	it('does not act on an ordinary button, link, checkbox, tab or menu item, whatever its label', () => {
		for (const role of ['AXButton', 'AXLink', 'AXCheckBox', 'AXRadioButton', 'AXTab', 'AXMenuItem', 'AXMenuBarItem', 'AXPopUpButton', 'AXDisclosureTriangle']) {
			for (const label of ['Back', 'Reload', 'Search', 'OK', 'File']) {
				assert.equal(gate(role, label, TOOLBAR), 'not_navigation', `${role} ${label}`);
			}
		}
	});

	it('does not act on a row that is not in an outline, such as a table of messages', () => {
		assert.equal(gate('AXRow', 'Inbox', MESSAGES), 'not_navigation');
	});

	it('marks a committing control as protected, whatever kind of control it is', () => {
		for (const role of ['AXButton', 'AXLink', 'AXMenuItem', 'AXCheckBox', 'AXRow']) {
			assert.equal(gate(role, 'Send', TOOLBAR), 'commit_label', role);
			assert.equal(gate(role, 'Delete account', SIDEBAR), 'commit_label', role);
		}
	});

	it('marks every control in a dialog as protected, except a way out', () => {
		for (const label of ['OK', 'Yes', 'Continue', 'Replace', "Don't Save"]) assert.equal(gate('AXButton', label, DIALOG), 'in_dialog', label);
		assert.equal(gate('AXRow', 'Downloads', DIALOG_SIDEBAR), 'in_dialog');
		assert.equal(gate('AXButton', 'Cancel', DIALOG), 'not_navigation', 'a way out is ordinary, not protected');
		assert.equal(gate('AXRow', 'Cancel', DIALOG_SIDEBAR), '');
		assert.equal(gate('AXButton', 'Cancel Subscription', DIALOG), 'in_dialog');
	});

	it('judges the control by its own name, not only by the text that matched', () => {
		assert.equal(gate('AXButton', 'Cancel', DIALOG, ['Delete']), 'commit_label', 'a Delete button reached through child text reading Cancel');
		assert.equal(gate('AXButton', 'Cancel', DIALOG, ['Continue']), 'in_dialog', 'child text cannot make a dialog button a way out');
		assert.equal(gate('AXButton', 'Message', TOOLBAR, ['Send']), 'commit_label', 'a Send button reached through other wording');
		assert.equal(gate('AXButton', 'Send', TOOLBAR, ['Compose']), 'commit_label', 'matched text that commits still protects');
		assert.equal(gate('AXButton', 'Cancel', DIALOG, ['Cancel', '']), 'not_navigation');
		assert.equal(gate('AXRow', 'Downloads', SIDEBAR, ['', '']), '', 'a row with no name of its own goes by the matched text');
	});

	it('keeps a dialog control with no name of its own protected, whatever its child text says', () => {
		const POPOVER = [{ role: 'AXButton', subrole: '' }, { role: 'AXPopover', subrole: '' }];
		for (const own of [[], ['', ''], ['  ']]) {
			assert.equal(gate('AXButton', 'Cancel', DIALOG, own), 'in_dialog', `dialog ${JSON.stringify(own)}`);
			assert.equal(gate('AXButton', 'Cancel', POPOVER, own), 'in_dialog', `popover ${JSON.stringify(own)}`);
			assert.equal(gate('AXRow', 'Close', DIALOG_SIDEBAR, own), 'in_dialog', `row ${JSON.stringify(own)}`);
		}
		assert.equal(gate('AXButton', 'Cancel', POPOVER, ['Cancel']), 'not_navigation', 'its own label being a way out is what counts');
	});

	it('treats web dialogs, alerts and popovers as dialogs', () => {
		for (const sub of ['AXApplicationDialog', 'AXApplicationAlertDialog', 'AXApplicationAlert']) {
			assert.equal(gate('AXButton', 'OK', [{ role: 'AXButton', subrole: '' }, { role: 'AXGroup', subrole: sub }, { role: 'AXWebArea', subrole: '' }]), 'in_dialog', sub);
		}
		assert.equal(gate('AXButton', 'Continue', [{ role: 'AXButton', subrole: '' }, { role: 'AXPopover', subrole: '' }]), 'in_dialog');
	});

	it('keeps protected apart from ordinary: only protected is final for the assistant', () => {
		const at = AX_CLICK_JXA.indexOf("if (why === 'not_navigation') return done('not_navigation');");
		assert.ok(at > 0 && AX_CLICK_JXA.indexOf("return done('user_must_press')") > at);
		const tool = TOOLS.slice(TOOLS.indexOf("name: 'click_control'"), TOOLS.indexOf('// --- Point at'));
		assert.ok(/user_must_press means the control is protected[\s\S]*That is final: do NOT press it with click, press_key or any/.test(tool.replace(/' \+\n\t\t'/g, '')));
		assert.ok(!/user_must_press[^.]*fall back/.test(tool.replace(/' \+\n\t\t'/g, '')));
	});

	it('takes no argument that could override it', () => {
		assert.equal(pressGate.length, 6, 'role, matched text, own labels, ancestors and the two patterns');
	});
});

describe('lookup script', () => {
	it('runs the same rule the tests call', () => {
		assert.ok(AX_CLICK_JXA.startsWith('var pressGate = '), 'the rule\u2019s source must lead the script');
		const embedded = new Function(`${AX_CLICK_JXA.slice(0, AX_CLICK_JXA.indexOf("ObjC.import('ApplicationServices')"))}; return pressGate;`)();
		assert.equal(embedded('AXButton', 'Back', ['Back'], TOOLBAR, COMMIT_LABEL_SOURCE, WAY_OUT_LABEL_SOURCE), 'not_navigation');
		assert.equal(embedded('AXRow', 'Downloads', [], SIDEBAR, COMMIT_LABEL_SOURCE, WAY_OUT_LABEL_SOURCE), '');
	});

	it('asks the rule before it focuses or selects anything', () => {
		const guard = AX_CLICK_JXA.indexOf('var why = pressGate(role, hit.label, own, ancestors, commitSource, wayOutSource)');
		assert.ok(guard > 0, 'the guard must exist');
		assert.ok(AX_CLICK_JXA.indexOf("return done('user_must_press')") > guard);
		assert.ok(AX_CLICK_JXA.indexOf("return done('not_navigation')") > guard);
		for (const act of ["$('AXSelectedRows')", "$('AXFocused')"]) {
			assert.ok(AX_CLICK_JXA.indexOf(act) > guard, `${act} must come after the guard`);
		}
	});

	it('cannot press anything', () => {
		assert.ok(!AX_CLICK_JXA.includes('AXUIElementPerformAction'), 'the script must not bind or call the press action');
		assert.ok(!AX_CLICK_JXA.includes('AXPress'));
	});

	it('selects through the outline and reports selected only once the row says so', () => {
		const set = AX_CLICK_JXA.indexOf("$('AXSelectedRows')");
		const read = AX_CLICK_JXA.indexOf("attr(target.el, 'AXSelected')");
		assert.ok(set > 0 && read > set);
		assert.ok(AX_CLICK_JXA.includes("done('failed', 'the row did not become selected')"));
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
