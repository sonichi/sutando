/**
 * Removes a `vault set KEY VALUE` from a text before it is written, logged or kept: src/task_body_guard.py's
 * `clean-vault`, called rather than copied. Only a text that names the command pays for the call; when it
 * cannot be made, the whole text is withheld.
 */
import { execFileSync } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { requirePython } from './python-binary.js';
import { findRepoRoot } from './sutando_config.js';

/** Never narrower than the grammar, which reads what this finds. */
const NAMES_IT = /vault[^a-z0-9]*set(?![a-z0-9])/i;
/** One character at a time, as the grammar does: over the whole text a mark would join a letter or split off one. */
const plain = (text: string) => Array.from(text, (c) => {
	const one = c.normalize('NFKC');
	return [...one].length === 1 ? one : c;
}).join('');
const WITHHELD = '[vault: this text named the vault command and could not be cleaned, so it was withheld]';
const HERE = dirname(fileURLToPath(import.meta.url));
const SCRIPT = join(findRepoRoot(HERE) ?? join(HERE, '..'), 'src', 'task_body_guard.py');

export type Cleaner = (text: string) => string;

const runCleaner: Cleaner = (text) => execFileSync(requirePython(), [SCRIPT, 'clean-vault'], {
	input: text, encoding: 'utf8', timeout: 5_000, maxBuffer: 16 * 1024 * 1024, stdio: ['pipe', 'pipe', 'ignore'],
});

export function cleanVaultSet(text: string, clean: Cleaner = runCleaner): string {
	if (!text || !NAMES_IT.test(plain(text))) return text;
	try {
		return clean(text);
	} catch {
		return WITHHELD;
	}
}
