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
export type EachCleaner = (texts: string[]) => string[];

const run = (mode: string, input: string) => execFileSync(requirePython(), [SCRIPT, mode], {
	input, encoding: 'utf8', timeout: 5_000, maxBuffer: 16 * 1024 * 1024, stdio: ['pipe', 'pipe', 'ignore'],
});
const runCleaner: Cleaner = (text) => run('clean-vault', text);
const runEach: EachCleaner = (texts) => JSON.parse(run('clean-vault-each', JSON.stringify(texts)));
const namesIt = (text: string) => !!text && NAMES_IT.test(plain(text));

export function cleanVaultSet(text: string, clean: Cleaner = runCleaner): string {
	if (!namesIt(text)) return text;
	try {
		return clean(text);
	} catch {
		return WITHHELD;
	}
}

/** Each text cleaned on its own, all in one run: for turns that are joined or cut afterwards. Cleaned after
 *  that, a cut can hide the command and leave its value, and a command takes the later turns with it. */
export function cleanVaultSetEach(texts: readonly string[], clean: EachCleaner = runEach): string[] {
	const named = texts.filter(namesIt);
	if (!named.length) return [...texts];
	let cleaned: string[] = [];
	try { cleaned = clean(named); } catch { /* withheld below */ }
	const usable = Array.isArray(cleaned) && cleaned.length === named.length && cleaned.every((t) => typeof t === 'string');
	let at = 0;
	return texts.map((text) => (namesIt(text) ? (usable ? cleaned[at++] : WITHHELD) : text));
}
