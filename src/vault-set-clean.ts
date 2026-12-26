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

/** Wider than the command on purpose: what it lets through is read by the one grammar. */
const NAMES_IT = /vault[^a-z0-9]*set(?![a-z0-9])/i;
const WITHHELD = '[vault: this text named the vault command and could not be cleaned, so it was withheld]';
const HERE = dirname(fileURLToPath(import.meta.url));
const SCRIPT = join(findRepoRoot(HERE) ?? join(HERE, '..'), 'src', 'task_body_guard.py');

export type Cleaner = (text: string) => string;

const runCleaner: Cleaner = (text) => execFileSync(requirePython(), [SCRIPT, 'clean-vault'], {
	input: text, encoding: 'utf8', timeout: 5_000, maxBuffer: 16 * 1024 * 1024, stdio: ['pipe', 'pipe', 'ignore'],
});

export function cleanVaultSet(text: string, clean: Cleaner = runCleaner): string {
	if (!text || !NAMES_IT.test(text.normalize('NFKC'))) return text;
	try {
		return clean(text);
	} catch {
		return WITHHELD;
	}
}
