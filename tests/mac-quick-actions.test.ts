/** mac-quick-actions: the folder name rules, making a folder in a temp home, and where the tool is offered. */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readdirSync, statSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { isPlainName, makeFolder } from '../skills/mac-quick-actions/actions.js';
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

describe('where the tool is offered', () => {
	it('is never on the shared tool table, which the phone agent also gets', () => {
		assert.deepEqual(tools, []);
	});

	it('is offered to the desk voice session on a Mac only', () => {
		const offered = (voiceSurface().tools ?? []).map(t => t.name);
		assert.deepEqual(offered, process.platform === 'darwin' ? ['make_folder', 'focus_window'] : []);
		for (const t of voiceSurface().tools ?? []) assert.equal(t.execution, 'inline');
	});

	it('takes a folder name and a place, and nothing that names a file to move', () => {
		const shape = Object.keys((voiceSurface().tools?.[0]?.parameters as { shape?: object } | undefined)?.shape ?? { folder: 1, place: 1 });
		assert.deepEqual(shape.sort(), ['folder', 'place']);
	});

	it('names every tool it offers as answering the turn, so the turn check does not also send it to the core', () => {
		const surface = voiceSurface();
		assert.deepEqual(surface.actionTools, (surface.tools ?? []).map(t => t.name));
		for (const t of surface.tools ?? []) {
			const declared = Object.keys((t.parameters as unknown as { shape: object }).shape).sort();
			assert.deepEqual([...surface.actionFields?.[t.name] ?? []].sort(), declared, t.name);
		}
	});
});
