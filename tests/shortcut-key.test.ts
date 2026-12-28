/** The click tool's shortcut key: one character or a named key, and nothing else. */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { shortcutKeyTerm, shortcutModifierTerms } from '../src/shortcut-key.js';

const SRC = readFileSync(join(dirname(fileURLToPath(import.meta.url)), '../src/browser-tools.ts'), 'utf8');

describe('shortcut key', () => {
	it('quotes a single character', () => {
		assert.equal(shortcutKeyTerm('5'), '"5"');
		assert.equal(shortcutKeyTerm('a'), '"a"');
		assert.equal(shortcutKeyTerm(' '), '" "');
		assert.equal(shortcutKeyTerm('\u00e9'), '"\u00e9"');
	});

	it('escapes the two characters that would end or bend a quoted string', () => {
		assert.equal(shortcutKeyTerm('"'), '"\\""');
		assert.equal(shortcutKeyTerm('\\'), '"\\\\"');
	});

	it('accepts the named keys it knows', () => {
		assert.equal(shortcutKeyTerm('return'), 'return');
		assert.equal(shortcutKeyTerm('enter'), 'return');
		assert.equal(shortcutKeyTerm('tab'), 'tab');
		assert.equal(shortcutKeyTerm('space'), 'space');
	});

	it('refuses every other key', () => {
		for (const key of ['', 'escape', 'f5', 'return ', 'return\ntab', 'tab & space', 'ab', '\n', '\t', '\u202e', 'constructor', 'toString', '__proto__']) {
			assert.equal(shortcutKeyTerm(key), null, JSON.stringify(key));
		}
	});

	it('maps the modifiers it knows, once each', () => {
		assert.deepEqual(shortcutModifierTerms([]), []);
		assert.deepEqual(shortcutModifierTerms(['cmd', 'shift']), ['command down', 'shift down']);
		assert.deepEqual(shortcutModifierTerms(['command', 'control', 'option']), ['command down', 'control down', 'option down']);
		assert.deepEqual(shortcutModifierTerms(['ctrl', 'alt', 'cmd', 'command']), ['control down', 'option down', 'command down']);
	});

	it('refuses the whole shortcut when a modifier is not known, so a different shortcut is never pressed', () => {
		for (const names of [['meta'], ['cmd', 'super'], ['cmd', ''], ['cmd down'], ['constructor'], ['cmd', 'shift}, {x']]) {
			assert.equal(shortcutModifierTerms(names), null, JSON.stringify(names));
		}
		const at = SRC.indexOf('const modifierTerms = shortcutModifierTerms(parts);');
		const refuse = SRC.indexOf('if (modifierTerms === null) return { error:', at);
		assert.ok(at > 0 && refuse > at && SRC.indexOf("execFileSync('osascript', ['-e', cmd]", at) > refuse);
	});

	it('is what the click tool uses, and an unsupported key presses nothing', () => {
		const at = SRC.indexOf('const keyCode = shortcutKeyTerm(key);');
		const refuse = SRC.indexOf('if (keyCode === null) return { error:', at);
		const run = SRC.indexOf("execFileSync('osascript', ['-e', cmd]", at);
		assert.ok(at > 0 && refuse > at && run > refuse);
		assert.ok(!SRC.includes('key.length === 1 ? `"${key}"` : `${key}`'));
	});
});
