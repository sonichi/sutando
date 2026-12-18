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

	it('puts the text in through Mail itself: no paste, no keystroke, no clipboard, no other app', () => {
		for (const banned of ['keystroke', 'clipboard', 'System Events', 'key code', 'click']) {
			assert.ok(!MAIL_REPLY_DRAFT_SCRIPT.includes(banned), `the script must not use ${banned}`);
		}
		assert.ok(MAIL_REPLY_DRAFT_SCRIPT.includes('set content of draft to replyText & return & return & (content of draft)'));
		assert.equal((MAIL_REPLY_DRAFT_SCRIPT.match(/tell application "/g) ?? []).length, 1, 'Mail is the only app it talks to');
	});

	it('acts on the reply it opened, by reference, never on whatever is in front', () => {
		assert.ok(MAIL_REPLY_DRAFT_SCRIPT.includes('set draft to reply original with opening window'));
		assert.ok(!/window 1|front window|frontmost/.test(MAIL_REPLY_DRAFT_SCRIPT));
	});

	it('says drafted only after reading the text back from that reply', () => {
		const set = MAIL_REPLY_DRAFT_SCRIPT.indexOf('set content of draft to');
		const read = MAIL_REPLY_DRAFT_SCRIPT.indexOf('set landed to ((content of draft) contains replyText)');
		const yes = MAIL_REPLY_DRAFT_SCRIPT.indexOf('if landed then return "drafted"');
		assert.ok(set > 0 && read > set && yes > read);
		assert.ok(MAIL_REPLY_DRAFT_SCRIPT.trim().endsWith('return "opened_empty"\nend run'), 'anything else leaves the reply open and says so');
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

	it('returns only fixed words, nothing read from the message', () => {
		const returns = [...MAIL_REPLY_DRAFT_SCRIPT.matchAll(/return ("[a-z_]+")$/gm)].map(m => m[1]).sort();
		assert.deepEqual([...new Set(returns)], ['"drafted"', '"no_selection"', '"opened_empty"']);
		assert.equal((MAIL_REPLY_DRAFT_SCRIPT.match(/\breturn\b(?! &)/g) ?? []).length - 0 >= returns.length, true);
		assert.deepEqual(parseMailDraftOutput('drafted\n'), { status: 'drafted' });
		assert.equal(parseMailDraftOutput('opened_empty\n').status, 'opened_empty');
		assert.equal(parseMailDraftOutput('no_selection\n').status, 'no_selection');
		for (const out of ['', 'drafted and sent', 'execution error: nope', 'drafted\tSubject']) assert.equal(parseMailDraftOutput(out).status, 'failed', out);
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
