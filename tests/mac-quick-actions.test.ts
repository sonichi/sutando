/** mac-quick-actions: name rules and the folder-and-move plan on a temp directory. */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { isPlainName, makeFolderAndMove, planFolderAndMove } from '../skills/mac-quick-actions/actions.js';
import { tools } from '../skills/mac-quick-actions/tools.js';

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

describe('tool table', () => {
	it('exports the tool as an inline tool', () => {
		assert.deepEqual(tools.map(t => t.name), ['make_folder_and_move']);
		for (const t of tools) assert.equal(t.execution, 'inline');
	});
});
