/** mac-quick-actions: the folder name rules, making a folder in a temp home, a Mail script with no send, and where the tools are offered. */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readdirSync, statSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { MAIL_REPLY_DRAFT_SCRIPT, isPlainName, mailDraftArgs, makeFolder, parseMailDraftOutput } from '../skills/mac-quick-actions/actions.js';
import { tools, voiceSurface } from '../skills/mac-quick-actions/tools.js';

function home(): string {
	const h = mkdtempSync(join(tmpdir(), 'mqa-'));
	for (const d of ['Desktop', 'Documents', 'Downloads']) mkdirSync(join(h, d));
	return h;
}

describe('plain names', () => {
	it('accepts ordinary names', () => {
		for (const n of ['Bench', 'Q4 report (final)', 'r\u00e9sum\u00e9', 'v1.2']) assert.ok(isPlainName(n), n);
	});
	it('refuses anything that could leave the place, hide, or mislead', () => {
		for (const n of ['', '  ', '..', '../x', 'a/b', 'a\\b', '.ssh', 'a:b', 'x\0y', 'n'.repeat(256),
			'a\nb', 'a\tb', 'a\u202Eb', 'a\u200Bb', 'a\u2215b', 'a\uFF0Fb']) assert.ok(!isPlainName(n), JSON.stringify(n));
	});
});

describe('make a folder', () => {
	it('makes an empty folder in the place, and says it did', () => {
		const h = home();
		assert.deepEqual(makeFolder(h, 'desktop', 'Bench'), { status: 'ok', created: true });
		assert.ok(statSync(join(h, 'Desktop', 'Bench')).isDirectory());
		assert.deepEqual(readdirSync(join(h, 'Desktop', 'Bench')), []);
		assert.deepEqual(makeFolder(h, 'documents', ' Taxes '), { status: 'ok', created: true });
		assert.ok(existsSync(join(h, 'Documents', 'Taxes')));
	});

	it('leaves a folder that is already there exactly as it is', () => {
		const h = home();
		mkdirSync(join(h, 'Desktop', 'Bench'));
		writeFileSync(join(h, 'Desktop', 'Bench', 'keep.txt'), 'x');
		assert.deepEqual(makeFolder(h, 'desktop', 'Bench'), { status: 'ok', created: false });
		assert.deepEqual(readdirSync(join(h, 'Desktop', 'Bench')), ['keep.txt']);
	});

	it('replaces nothing: a file or a link with that name is refused and untouched', () => {
		const h = home();
		writeFileSync(join(h, 'Desktop', 'Bench'), 'a file');
		assert.equal(makeFolder(h, 'desktop', 'Bench').status, 'not_a_folder');
		assert.ok(statSync(join(h, 'Desktop', 'Bench')).isFile());
		const outside = mkdtempSync(join(tmpdir(), 'mqa-out-'));
		symlinkSync(outside, join(h, 'Desktop', 'Linked'));
		assert.equal(makeFolder(h, 'desktop', 'Linked').status, 'not_a_folder');
		assert.deepEqual(readdirSync(outside), []);
	});

	it('makes nothing for a name that is not plain', () => {
		const h = home();
		for (const n of ['../Escape', 'a/b', '.hidden', '']) assert.equal(makeFolder(h, 'desktop', n).status, 'invalid_name', n);
		assert.deepEqual(readdirSync(h).sort(), ['Desktop', 'Documents', 'Downloads']);
		assert.deepEqual(readdirSync(join(h, 'Desktop')), []);
	});

	it('refuses a place that is missing or is itself a link', () => {
		const h = mkdtempSync(join(tmpdir(), 'mqa-'));
		assert.equal(makeFolder(h, 'desktop', 'Bench').status, 'place_unavailable');
		const elsewhere = mkdtempSync(join(tmpdir(), 'mqa-else-'));
		symlinkSync(elsewhere, join(h, 'Desktop'));
		assert.equal(makeFolder(h, 'desktop', 'Bench').status, 'place_unavailable');
		assert.deepEqual(readdirSync(elsewhere), []);
	});
});

describe('Mail reply draft', () => {
	it('has no send in its script', () => {
		assert.ok(!/\bsend\b/i.test(MAIL_REPLY_DRAFT_SCRIPT), 'the draft script must never send');
		assert.ok(MAIL_REPLY_DRAFT_SCRIPT.includes('with opening window'));
	});

	it('ends option parsing before the reply text, so text starting with a dash is never an option', () => {
		for (const text of ['-e return 1', '-ereturn 1', '- I will be there at 3', '--']) {
			const args = mailDraftArgs(text, false);
			assert.deepEqual(args.slice(0, 3), ['-e', MAIL_REPLY_DRAFT_SCRIPT, '--']);
			assert.equal(args[3], text);
			assert.equal(args[4], 'one');
		}
		assert.equal(mailDraftArgs('hi', true)[4], 'all');
	});

	it('takes the reply text as an argument, not as script text', () => {
		assert.ok(MAIL_REPLY_DRAFT_SCRIPT.includes('set replyText to item 1 of argv'));
	});

	it('pastes only into the reply\u2019s own window: one that was not there before, still in front', () => {
		const before = MAIL_REPLY_DRAFT_SCRIPT.indexOf('set windowsBefore to id of every window');
		const found = MAIL_REPLY_DRAFT_SCRIPT.indexOf('if frontId is not in windowsBefore then set replyWindow to frontId');
		const check = MAIL_REPLY_DRAFT_SCRIPT.indexOf('((id of window 1) is replyWindow)');
		const paste = MAIL_REPLY_DRAFT_SCRIPT.indexOf('keystroke "v"');
		assert.ok(before > 0 && found > before && check > found && paste > check);
		assert.ok(MAIL_REPLY_DRAFT_SCRIPT.includes('if stillFront and (frontmost of process "Mail") then'));
		assert.equal(MAIL_REPLY_DRAFT_SCRIPT.slice(check, paste).includes('delay'), false, 'nothing may wait between the check and the paste');
		assert.ok(MAIL_REPLY_DRAFT_SCRIPT.includes('if replyWindow is missing value then return "not_ready"'));
	});

	it('keeps the clipboard whole, and stops before touching anything when it cannot', () => {
		const save = MAIL_REPLY_DRAFT_SCRIPT.indexOf('set saved to (the clipboard as record)');
		const stop = MAIL_REPLY_DRAFT_SCRIPT.indexOf('return "clipboard_unsaved"');
		const reply = MAIL_REPLY_DRAFT_SCRIPT.indexOf('reply original with opening window');
		const overwrite = MAIL_REPLY_DRAFT_SCRIPT.indexOf('set the clipboard to replyText');
		assert.ok(save > 0 && stop > save && reply > stop && overwrite > reply, 'the save and its refusal come before the reply opens and before the clipboard is written');
		assert.ok(!MAIL_REPLY_DRAFT_SCRIPT.includes('the clipboard as text'));
		assert.ok(MAIL_REPLY_DRAFT_SCRIPT.indexOf('set the clipboard to saved') > MAIL_REPLY_DRAFT_SCRIPT.indexOf('keystroke "v"'));
		assert.ok(MAIL_REPLY_DRAFT_SCRIPT.includes('set clip to "not_restored"'));
		assert.equal(parseMailDraftOutput('clipboard_unsaved\n').status, 'clipboard_unsaved');
	});

	it('returns nothing read from the message', () => {
		assert.ok(!/subject|sender|content of/i.test(MAIL_REPLY_DRAFT_SCRIPT));
		assert.deepEqual(parseMailDraftOutput('drafted\trestored\n'), { status: 'drafted', clipboard_restored: true });
		assert.deepEqual(parseMailDraftOutput('drafted\tnot_restored\n'), { status: 'drafted', clipboard_restored: false });
	});

	it('reports every other answer as not drafted', () => {
		assert.equal(parseMailDraftOutput('no_selection\n').status, 'no_selection');
		assert.equal(parseMailDraftOutput('not_ready\n').status, 'not_ready');
		assert.equal(parseMailDraftOutput('not_front\trestored\n').status, 'not_front');
		for (const out of ['', 'drafted', 'execution error: nope', 'drafted and sent']) assert.equal(parseMailDraftOutput(out).status, 'failed', out);
	});
});

describe('where the tool is offered', () => {
	it('is never on the shared tool table, which the phone agent also gets', () => {
		assert.deepEqual(tools, []);
	});

	it('is offered to the desk voice session on a Mac only', () => {
		const offered = (voiceSurface().tools ?? []).map(t => t.name);
		assert.deepEqual(offered, process.platform === 'darwin' ? ['make_folder', 'mail_reply_draft'] : []);
		for (const t of voiceSurface().tools ?? []) assert.equal(t.execution, 'inline');
	});
});
