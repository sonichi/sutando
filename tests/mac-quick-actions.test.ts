/** mac-quick-actions: name rules and the folder-and-move plan on a temp directory. */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, linkSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, renameSync, rmSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { isPlainName, makeFolderAndMove, planFolderAndMove } from '../skills/mac-quick-actions/actions.js';
import { tools, voiceSurface } from '../skills/mac-quick-actions/tools.js';

function home(): string {
	const h = mkdtempSync(join(tmpdir(), 'mqa-'));
	for (const d of ['Desktop', 'Documents', 'Downloads']) mkdirSync(join(h, d));
	return h;
}

describe('plain names', () => {
	it('accepts ordinary names', () => {
		for (const n of ['Bench', 'test.txt', 'Q4 report (final).pdf', 'résumé']) assert.ok(isPlainName(n), n);
	});
	it('refuses anything that could leave the folder or hide', () => {
		for (const n of ['', '  ', '..', '../x', 'a/b', 'a\\b', '.ssh', 'a:b', 'x\0y', 'n'.repeat(256),
			'a\nb', 'a\tb', 'a\u202Eb', 'a\u200Bb', 'a\u2215b', 'a\uFF0Fb']) assert.ok(!isPlainName(n), JSON.stringify(n));
	});
});

describe('make a folder and move a file', () => {
	it('makes the folder and moves the named file into it', () => {
		const h = home();
		writeFileSync(join(h, 'Desktop', 'test.txt'), 'hello');
		const r = makeFolderAndMove(h, 'desktop', 'Bench', 'test.txt');
		assert.equal(r.status, 'ok');
		assert.equal(r.created, true);
		assert.equal(r.moved, 'test.txt');
		assert.equal(readFileSync(join(h, 'Desktop', 'Bench', 'test.txt'), 'utf8'), 'hello');
		assert.ok(!existsSync(join(h, 'Desktop', 'test.txt')));
	});

	it('only makes the folder when no file is named, and is fine when it exists', () => {
		const h = home();
		assert.equal(makeFolderAndMove(h, 'documents', 'Taxes').created, true);
		const again = makeFolderAndMove(h, 'documents', 'Taxes');
		assert.equal(again.status, 'ok');
		assert.equal(again.created, false);
	});

	it('finds a file said without its extension, and asks when several fit', () => {
		const h = home();
		writeFileSync(join(h, 'Desktop', 'Notes.md'), 'a');
		assert.equal(planFolderAndMove(h, 'desktop', 'Bench', 'notes').from, join(h, 'Desktop', 'Notes.md'));
		writeFileSync(join(h, 'Desktop', 'notes.txt'), 'b');
		const r = planFolderAndMove(h, 'desktop', 'Bench', 'notes');
		assert.equal(r.status, 'ambiguous');
		assert.deepEqual([...(r.candidates ?? [])].sort(), ['Notes.md', 'notes.txt']);
	});

	it('never overwrites, and changes nothing when it refuses', () => {
		const h = home();
		mkdirSync(join(h, 'Desktop', 'Bench'));
		writeFileSync(join(h, 'Desktop', 'Bench', 'test.txt'), 'old');
		writeFileSync(join(h, 'Desktop', 'test.txt'), 'new');
		const r = makeFolderAndMove(h, 'desktop', 'Bench', 'test.txt');
		assert.equal(r.status, 'already_there');
		assert.equal(readFileSync(join(h, 'Desktop', 'Bench', 'test.txt'), 'utf8'), 'old');
		assert.equal(readFileSync(join(h, 'Desktop', 'test.txt'), 'utf8'), 'new');
	});

	it('makes nothing when the file is missing or a name is not plain', () => {
		const h = home();
		assert.equal(makeFolderAndMove(h, 'desktop', 'Bench', 'nope.txt').status, 'not_found');
		assert.ok(!existsSync(join(h, 'Desktop', 'Bench')));
		assert.equal(makeFolderAndMove(h, 'desktop', '../Escape').status, 'invalid_name');
		assert.equal(makeFolderAndMove(h, 'desktop', 'Bench', '../../etc/passwd').status, 'invalid_name');
		assert.ok(!existsSync(join(h, 'Escape')));
	});

	it('refuses a name that is already a file, and a folder into itself', () => {
		const h = home();
		writeFileSync(join(h, 'Desktop', 'Bench'), 'x');
		assert.equal(makeFolderAndMove(h, 'desktop', 'Bench').status, 'not_a_folder');
		mkdirSync(join(h, 'Documents', 'Box'));
		assert.equal(makeFolderAndMove(h, 'documents', 'Box', 'Box').status, 'invalid_name');
		assert.equal(makeFolderAndMove(h, 'documents', 'box', 'Box').status, 'invalid_name');
	});
});

describe('staying inside the place, and moving only files', () => {
	it('refuses a target folder that is a link to somewhere else', () => {
		const h = home();
		const outside = mkdtempSync(join(tmpdir(), 'mqa-out-'));
		symlinkSync(outside, join(h, 'Desktop', 'Bench'));
		writeFileSync(join(h, 'Desktop', 'test.txt'), 'x');
		const r = makeFolderAndMove(h, 'desktop', 'Bench', 'test.txt');
		assert.equal(r.status, 'not_a_folder');
		assert.ok(existsSync(join(h, 'Desktop', 'test.txt')));
		assert.ok(!existsSync(join(outside, 'test.txt')));
	});

	it('moves a file, and refuses a folder or a link named as the file', () => {
		const h = home();
		mkdirSync(join(h, 'Desktop', 'Photos'));
		assert.equal(makeFolderAndMove(h, 'desktop', 'Bench', 'Photos').status, 'not_a_file');
		symlinkSync(join(h, 'Documents'), join(h, 'Desktop', 'shortcut'));
		assert.equal(makeFolderAndMove(h, 'desktop', 'Bench', 'shortcut').status, 'not_a_file');
		assert.ok(!existsSync(join(h, 'Desktop', 'Bench')), 'nothing is made when the file is refused');
	});

	it('does not replace a dangling link at the destination', () => {
		const h = home();
		mkdirSync(join(h, 'Desktop', 'Bench'));
		symlinkSync(join(h, 'nowhere'), join(h, 'Desktop', 'Bench', 'test.txt'));
		writeFileSync(join(h, 'Desktop', 'test.txt'), 'x');
		assert.equal(makeFolderAndMove(h, 'desktop', 'Bench', 'test.txt').status, 'already_there');
		assert.ok(existsSync(join(h, 'Desktop', 'test.txt')));
	});
});

describe('the boundary holds at the moment of the move', () => {
	it('refuses a place that is itself a link', () => {
		const h = mkdtempSync(join(tmpdir(), 'mqa-'));
		const elsewhere = mkdtempSync(join(tmpdir(), 'mqa-else-'));
		symlinkSync(elsewhere, join(h, 'Desktop'));
		assert.equal(makeFolderAndMove(h, 'desktop', 'Bench').status, 'place_unavailable');
		assert.deepEqual(readdirSync(elsewhere), []);
	});

	it('moves nothing when the folder is swapped for a link during the move', () => {
		const h = home();
		const outside = mkdtempSync(join(tmpdir(), 'mqa-out-'));
		writeFileSync(join(h, 'Desktop', 'test.txt'), 'mine');
		const r = makeFolderAndMove(h, 'desktop', 'Bench', 'test.txt', {
			link: (from) => {
				rmSync(join(h, 'Desktop', 'Bench'), { recursive: true });
				symlinkSync(outside, join(h, 'Desktop', 'Bench'));
				linkSync(from, join(outside, 'test.txt'));
			},
			unlink: unlinkSync,
		});
		assert.equal(r.status, 'failed');
		assert.equal(readFileSync(join(h, 'Desktop', 'test.txt'), 'utf8'), 'mine');
		assert.deepEqual(readdirSync(outside), [], 'the copy outside is taken back');
	});

	it('leaves a file that replaced the source alone, and takes the move back', () => {
		const h = home();
		writeFileSync(join(h, 'Desktop', 'test.txt'), 'mine');
		const r = makeFolderAndMove(h, 'desktop', 'Bench', 'test.txt', {
			link: (from, to) => {
				linkSync(from, to);
				renameSync(from, join(h, 'Documents', 'kept.txt'));
				writeFileSync(from, 'someone else');
			},
			unlink: unlinkSync,
		});
		assert.equal(r.status, 'failed');
		assert.equal(readFileSync(join(h, 'Desktop', 'test.txt'), 'utf8'), 'someone else');
		assert.ok(!existsSync(join(h, 'Desktop', 'Bench', 'test.txt')));
		assert.equal(readFileSync(join(h, 'Documents', 'kept.txt'), 'utf8'), 'mine');
	});

	it('takes the move back when the old name cannot be removed, so the file has one name', () => {
		const h = home();
		writeFileSync(join(h, 'Desktop', 'test.txt'), 'mine');
		const from = join(h, 'Desktop', 'test.txt');
		const r = makeFolderAndMove(h, 'desktop', 'Bench', 'test.txt', {
			link: linkSync,
			unlink: (p) => { if (p === from) throw Object.assign(new Error('busy'), { code: 'EBUSY' }); unlinkSync(p); },
		});
		assert.equal(r.status, 'failed');
		assert.equal(r.created, true);
		assert.equal(readFileSync(from, 'utf8'), 'mine');
		assert.ok(!existsSync(join(h, 'Desktop', 'Bench', 'test.txt')));
	});

	it('fails closed where files cannot be linked', () => {
		const h = home();
		writeFileSync(join(h, 'Desktop', 'test.txt'), 'mine');
		const r = makeFolderAndMove(h, 'desktop', 'Bench', 'test.txt', {
			link: () => { throw Object.assign(new Error('no links'), { code: 'ENOTSUP' }); },
			unlink: unlinkSync,
		});
		assert.equal(r.status, 'failed');
		assert.equal(readFileSync(join(h, 'Desktop', 'test.txt'), 'utf8'), 'mine');
	});
});

describe('where the tool is offered', () => {
	it('is never on the shared tool table, which the phone agent also gets', () => {
		assert.deepEqual(tools, []);
	});

	it('is offered to the desk voice session on a Mac only', () => {
		const offered = (voiceSurface().tools ?? []).map(t => t.name);
		assert.deepEqual(offered, process.platform === 'darwin' ? ['make_folder_and_move'] : []);
		for (const t of voiceSurface().tools ?? []) assert.equal(t.execution, 'inline');
	});
});
