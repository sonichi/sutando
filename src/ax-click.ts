/** Find a control in the frontmost macOS app by its accessible name in one osascript call, and act
 *  only on navigation: put the cursor in a text field, or select a sidebar row. Nothing is pressed. */

import { execFile } from 'node:child_process';

/** Labels that commit something: a second check behind the navigation-only rule. */
export const COMMIT_LABEL_SOURCE =
	'\\b(send|sent|delete|remove|erase|trash|empty|discard|pay|buy|purchase|order|checkout|check out|donate|' +
	'transfer|post|publish|tweet|submit|confirm|accept|agree|allow|authorize|approve|sign|merge|deploy|' +
	'install|uninstall|reset|format|unsubscribe|book|reply all|forward|share|log out|sign out|quit)\\b';

const COMMIT_LABEL = new RegExp(COMMIT_LABEL_SOURCE, 'i');

export function isCommitLabel(label: string): boolean {
	return COMMIT_LABEL.test(label);
}

/** The only row labels this tool selects inside a sheet, dialog or alert. */
export const WAY_OUT_LABEL_SOURCE = "^(cancel|close|don['\u2019]t allow|not now|dismiss|back|go back)$";

/** Why this tool does not act on a control, or '' when it may. Nothing overrides it.
 *  'commit_label' and 'in_dialog' mark a protected control; 'not_navigation' an ordinary one it skips.
 *  It acts only on what is navigation by structure: a text field (focus) and a row of an outline,
 *  such as a sidebar (select). A role or a label alone never earns a press.
 *  Self-contained on purpose: its source is placed in the lookup script, so both run the same code. */
export function pressGate(role: string, matched: string, own: string[], ancestors: Array<{ role?: string; subrole?: string }>,
	commitSource: string, wayOutSource: string): '' | 'not_navigation' | 'commit_label' | 'in_dialog' {
	if (['AXTextField', 'AXTextArea', 'AXComboBox', 'AXSearchField'].indexOf(role) >= 0) return '';
	const commit = new RegExp(commitSource, 'i');
	const wayOut = new RegExp(wayOutSource, 'i');
	let inOutline = false;
	let inDialog = false;
	for (const a of ancestors) {
		if (a.role === 'AXOutline') inOutline = true;
		if (a.role === 'AXSheet' || a.role === 'AXPopover' || ['AXDialog', 'AXSystemDialog', 'AXApplicationDialog',
			'AXApplicationAlertDialog', 'AXApplicationAlert'].indexOf(a.subrole || '') >= 0) inDialog = true;
	}
	// Protected next, for anything that would be pressed or selected. Judged on the control's own
	// labels as well as the text that matched; only the control's own label can make it a way out,
	// so a control with no label of its own is never one.
	const ownLabels = own.map(l => String(l || '').trim()).filter(l => l);
	const labels = [String(matched || '').trim()].concat(ownLabels).filter(l => l);
	if (labels.some(l => commit.test(l) && !wayOut.test(l))) return 'commit_label';
	const isWayOut = ownLabels.length > 0 && ownLabels.every(l => wayOut.test(l));
	if (inDialog && !isWayOut) return 'in_dialog';
	return role === 'AXRow' && inOutline ? '' : 'not_navigation';
}

export type AxClickStatus =
	| 'focused' | 'selected' | 'found'
	| 'user_must_press' | 'not_navigation' | 'ambiguous' | 'not_found' | 'disabled'
	| 'not_clickable' | 'no_window' | 'not_trusted' | 'failed';

export interface AxClickResult {
	status: AxClickStatus;
	app?: string;
	role?: string;
	label?: string;
	candidates?: string[];
	/** How many controls matched equally well, when more than one did. */
	matches?: number;
	/** True when the window was too large to rule out a second control with that name. */
	incomplete?: boolean;
	/** Why a control is protected: only the user may press it, by any route. */
	reason?: 'commit_label' | 'in_dialog';
	scanned?: number;
	ms?: number;
	error?: string;
}

export interface AxClickOptions {
	/** `find` reports the match and presses nothing. */
	mode?: 'click' | 'find';
	maxElements?: number;
	maxMs?: number;
	/** Look in this app instead of the frontmost one; for probing a background app by hand. */
	bundleId?: string;
}

/** The lookup, as JavaScript for Automation. argv: name, mode, commit regex, max elements, max ms, bundle id, way-out regex. */
export const AX_CLICK_JXA = `var pressGate = ${pressGate.toString()};\n` + String.raw`
ObjC.import('ApplicationServices');
ObjC.import('AppKit');
ObjC.bindFunction('AXUIElementCreateApplication', ['id', ['int']]);
ObjC.bindFunction('AXUIElementCopyAttributeValue', ['int', ['id', 'id', 'id*']]);
ObjC.bindFunction('AXUIElementSetAttributeValue', ['int', ['id', 'id', 'id']]);
ObjC.bindFunction('AXIsProcessTrusted', ['bool', []]);

var PRESS = ['AXButton', 'AXLink', 'AXCheckBox', 'AXRadioButton', 'AXMenuItem', 'AXMenuBarItem',
	'AXPopUpButton', 'AXMenuButton', 'AXDisclosureTriangle', 'AXTab', 'AXSwitch', 'AXToggle'];
var FOCUS = ['AXTextField', 'AXTextArea', 'AXComboBox', 'AXSearchField'];
var TEXT = ['AXStaticText', 'AXCell', 'AXRow'];
var LEAF = ['AXStaticText', 'AXImage', 'AXScrollBar', 'AXValueIndicator', 'AXMenuBar'];

function attr(el, name) {
	var ref = Ref();
	return $.AXUIElementCopyAttributeValue(el, $(name), ref) === 0 ? ref[0] : null;
}
function text(el, name) {
	var v = attr(el, name);
	if (!v) return '';
	try { var s = ObjC.unwrap(v); return typeof s === 'string' ? s.trim() : ''; } catch (e) { return ''; }
}
function rankOf(label, wanted) {
	var l = label.toLowerCase();
	if (!l) return 9;
	if (l === wanted) return 0;
	if (l.indexOf(wanted) === 0) return 1;
	if (l.indexOf(wanted) >= 0) return 2;
	return 9;
}

function run(argv) {
	var t0 = Date.now();
	var wanted = String(argv[0] || '').trim().toLowerCase();
	var mode = argv[1] || 'click';
	var commitSource = argv[2] || '$^';
	var wayOutSource = argv[6] || '$^';
	var maxElements = Number(argv[3]) || 15000;
	var maxMs = Number(argv[4]) || 3000;
	var out = function (o) { o.ms = Date.now() - t0; return JSON.stringify(o); };
	if (!wanted) return out({ status: 'failed', error: 'no name given' });
	if (!$.AXIsProcessTrusted()) return out({ status: 'not_trusted' });

	var front = $.NSWorkspace.sharedWorkspace.frontmostApplication;
	if (argv[5]) {
		var named = $.NSRunningApplication.runningApplicationsWithBundleIdentifier($(argv[5]));
		front = Number(named.count) > 0 ? named.objectAtIndex(0) : null;
	}
	if (!front || front.isNil()) return out({ status: 'no_window' });
	var appName = ObjC.unwrap(front.localizedName) || '';
	var app = $.AXUIElementCreateApplication(front.processIdentifier);

	var scanned = 0;
	var complete = true;
	var best = [];
	var bestKey = 99;
	function search(root, maxDepth) {
		var queue = [{ el: root, parent: null, depth: 0 }];
		for (var i = 0; i < queue.length; i++) {
			if (scanned >= maxElements || Date.now() - t0 > maxMs) { complete = false; return; }
			var node = queue[i];
			scanned++;
			var role = text(node.el, 'AXRole');
			var kind = PRESS.indexOf(role) >= 0 ? 0 : FOCUS.indexOf(role) >= 0 ? 0 : TEXT.indexOf(role) >= 0 ? 1 : -1;
			if (kind >= 0) {
				var labels = [text(node.el, 'AXTitle'), text(node.el, 'AXDescription')];
				if (kind === 1) labels.push(text(node.el, 'AXValue'));
				var rank = 9, label = '';
				for (var j = 0; j < labels.length; j++) {
					var r = rankOf(labels[j], wanted);
					if (r < rank) { rank = r; label = labels[j]; }
				}
				if (rank < 9) {
					var key = rank * 2 + kind;
					if (key < bestKey) { bestKey = key; best = []; }
					if (key === bestKey && best.length < 12) best.push({ node: node, role: role, label: label });
				}
			}
			if (LEAF.indexOf(role) >= 0 || node.depth >= maxDepth) continue;
			var kids = attr(node.el, 'AXChildren');
			if (!kids) continue;
			var n = Number(kids.count) || 0;
			for (var k = 0; k < n; k++) queue.push({ el: kids.objectAtIndex(k), parent: node, depth: node.depth + 1 });
		}
	}

	var win = attr(app, 'AXFocusedWindow') || attr(app, 'AXMainWindow');
	if (!win) {
		var wins = attr(app, 'AXWindows');
		if (wins && Number(wins.count) > 0) win = wins.objectAtIndex(0);
	}
	if (win) search(win, 60);
	if (bestKey > 1) {
		var bar = attr(app, 'AXMenuBar');
		if (bar) {
			var kids = attr(bar, 'AXChildren');
			var n = kids ? Number(kids.count) || 0 : 0;
			for (var k = 0; k < n; k++) search(kids.objectAtIndex(k), 4);
		}
	}
	if (!best.length) return out({ status: win ? 'not_found' : 'no_window', app: appName, scanned: scanned });

	var names = [];
	for (var b = 0; b < best.length; b++) if (names.indexOf(best[b].label) < 0) names.push(best[b].label);
	if (best.length > 1) {
		return out({ status: 'ambiguous', app: appName, candidates: names.slice(0, 6), matches: best.length, scanned: scanned });
	}
	if (!complete) {
		return out({ status: 'ambiguous', app: appName, candidates: names, incomplete: true, scanned: scanned });
	}
	var hit = best[0];
	var base = { app: appName, role: hit.role, label: hit.label, scanned: scanned };
	var done = function (status, extra) { base.status = status; if (extra) base.error = extra; return out(base); };
	if (mode === 'find') return done('found');

	var target = hit.node;
	var role = hit.role;
	if (TEXT.indexOf(role) >= 0) {
		var up = target;
		for (var d = 0; d < 6 && up; d++) {
			var r = text(up.el, 'AXRole');
			if (PRESS.indexOf(r) >= 0 || r === 'AXRow') { target = up; role = r; break; }
			up = up.parent;
		}
		if (PRESS.indexOf(role) < 0 && role !== 'AXRow') return done('not_clickable');
	}
	var enabled = attr(target.el, 'AXEnabled');
	if (enabled && ObjC.unwrap(enabled) === false) return done('disabled');
	var ancestors = [];
	for (var at = target; at; at = at.parent) ancestors.push({ role: text(at.el, 'AXRole'), subrole: text(at.el, 'AXSubrole') });
	var own = [text(target.el, 'AXTitle'), text(target.el, 'AXDescription')];
	var why = pressGate(role, hit.label, own, ancestors, commitSource, wayOutSource);
	if (why === 'not_navigation') return done('not_navigation');
	if (why) { base.reason = why; return done('user_must_press'); }
	var yes = $.NSNumber.numberWithBool(true);
	var err;
	if (role === 'AXRow') {
		// Selecting through the outline is what an app acts on; a row's own flag alone can be ignored.
		var outline = null;
		for (var o = target.parent; o && !outline; o = o.parent) if (text(o.el, 'AXRole') === 'AXOutline') outline = o;
		err = $.AXUIElementSetAttributeValue(outline.el, $('AXSelectedRows'), $.NSArray.arrayWithObject(target.el));
		if (err !== 0) return done('failed', 'AXSelectedRows ' + err);
		var now = attr(target.el, 'AXSelected');
		return now && ObjC.unwrap(now) === true ? done('selected') : done('failed', 'the row did not become selected');
	}
	err = $.AXUIElementSetAttributeValue(target.el, $('AXFocused'), yes);
	return err === 0 ? done('focused') : done('failed', 'AXFocused ' + err);
}
`;

/** Read the script's one line of JSON; anything else is a failure, never a click. */
export function parseAxClickOutput(stdout: string): AxClickResult {
	try {
		const parsed = JSON.parse(stdout.trim()) as AxClickResult;
		if (parsed && typeof parsed.status === 'string') return parsed;
	} catch { /* fall through */ }
	return { status: 'failed', error: `unreadable lookup output: ${stdout.trim().slice(0, 120)}` };
}

export function axClickArgs(name: string, opts: AxClickOptions = {}): string[] {
	return [
		'-l', 'JavaScript', '-e', AX_CLICK_JXA,
		// Ends option parsing: a name that starts with a dash is a name, never an option.
		'--', name, opts.mode ?? 'click', COMMIT_LABEL_SOURCE,
		String(opts.maxElements ?? 15000), String(opts.maxMs ?? 3000), opts.bundleId ?? '', WAY_OUT_LABEL_SOURCE,
	];
}

/** Find the named control in the frontmost app and focus or select it. Never throws. */
export function clickControlByName(name: string, opts: AxClickOptions = {}): Promise<AxClickResult> {
	return new Promise(resolve => {
		execFile('osascript', axClickArgs(name, opts), { timeout: (opts.maxMs ?? 3000) + 4000 }, (err, stdout) => {
			if (err && !stdout) {
				resolve({ status: 'failed', error: err.message.split('\n')[0].slice(0, 200) });
				return;
			}
			resolve(parseAxClickOutput(String(stdout)));
		});
	});
}
