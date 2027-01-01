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
const SRC = join(findRepoRoot(HERE) ?? join(HERE, '..'), 'src');

export type Cleaner = (text: string) => string;
/** src/vault_turns.py's answer; `open`: a name or value may still follow. */
export type CleanedTurns = { texts: string[]; withheld: boolean[]; open: boolean };
export type TurnsCleaner = (turns: Array<[role: string, text: string]>) => CleanedTurns;

const run = (args: string[], input: string) => execFileSync(requirePython(), [join(SRC, args[0]), ...args.slice(1)], {
	input, encoding: 'utf8', timeout: 5_000, maxBuffer: 16 * 1024 * 1024, stdio: ['pipe', 'pipe', 'ignore'],
});
const runCleaner: Cleaner = (text) => run(['task_body_guard.py', 'clean-vault'], text);
const runTurns: TurnsCleaner = (turns) => JSON.parse(run(['vault_turns.py'], JSON.stringify(turns)));
const namesIt = (text: string) => !!text && NAMES_IT.test(plain(text));

export function cleanVaultSet(text: string, clean: Cleaner = runCleaner): string {
	if (!namesIt(text)) return text;
	try {
		return clean(text);
	} catch {
		return WITHHELD;
	}
}

/** User items that are the runtime's own markers, not the owner's words. */
export const NOT_OWNER_WORDS = ['[System:', '[Uploaded file:'];
/** Turns withheld once stay so, also when the turn with the command has left the live conversation. */
const withheldTurns = new WeakMap<object, string>();

/** The items `keep` holds true for, and the words still waiting to become one. A kept turn may hold the value of
 *  a command in one that is left out, so all are cleaned first and what was removed stays removed. */
export function keepCleaned<T extends { role: string; content?: string | null }>(
	items: readonly T[], keep: (item: T) => boolean, pending?: string, clean?: TurnsCleaner,
): { items: T[]; pending?: string } {
	const kept = items.filter(keep);
	if (kept.length === items.length) return { items: kept, pending };
	const { texts } = cleanVaultTurns(pending ? [...items, { role: 'user', content: pending }] : items, clean);
	items.forEach((i, n) => { if (texts[n] !== (i.content ?? '')) withheldTurns.set(i, texts[n]); });
	return { items: kept, pending: pending && texts[items.length] };
}

/** A call's turns, each cleaned on its own, in one run and only when one names the command. The user's turns
 *  after a command without a value are withheld, so give every turn there is and cut or select afterwards. */
export function cleanVaultTurns(
	items: ReadonlyArray<{ role: string; content?: string | null }>, clean: TurnsCleaner = runTurns,
): { texts: string[]; open: boolean } {
	const said = items.map((i) => i.content ?? '');
	const theirs = items.map((i, n) => i.role === 'user' && !NOT_OWNER_WORDS.some((m) => said[n].trimStart().startsWith(m)));
	const first = said.findIndex(namesIt);
	let texts = said;
	let open = false;
	if (first >= 0) {
		try {
			const done = clean(said.map((text, n) => [theirs[n] ? 'user' : 'other', text]));
			if (done.texts.length !== said.length || !done.texts.every((t) => typeof t === 'string')) throw new Error('unusable');
			({ texts, open } = done);
			done.withheld.forEach((hidden, n) => { if (hidden) withheldTurns.set(items[n], texts[n]); });
		} catch {
			// Which turn holds a value cannot be told: every user's turn from the first command on.
			texts = said.map((text, n) => (n >= first && (theirs[n] || namesIt(text)) ? WITHHELD : text));
			open = true;
		}
	}
	return { texts: texts.map((text, n) => withheldTurns.get(items[n]) ?? text), open };
}
