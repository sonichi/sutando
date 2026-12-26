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
/** src/vault_turns.py's answer; `open`: a name or value may still follow; `waiting`: a later turn may still be withheld. */
export type CleanedTurns = { texts: string[]; withheld: boolean[]; open: boolean; waiting: boolean };
export type TurnsCleaner = (turns: Array<[role: string, text: string]>) => CleanedTurns;

const run = (args: string[], input: string) => execFileSync(requirePython(), [join(SRC, args[0]), ...args.slice(1)], {
	input, encoding: 'utf8', timeout: 5_000, maxBuffer: 16 * 1024 * 1024, stdio: ['pipe', 'pipe', 'ignore'],
});
const runCleaner: Cleaner = (text) => run(['task_body_guard.py', 'clean-vault'], text);
const runTurns: TurnsCleaner = (turns) => JSON.parse(run(['vault_turns.py'], JSON.stringify(turns)));
const ASCII = /^[\x00-\x7f]*$/;
/** The two looks before `plain` are native and never narrower: it is the slow part, and runs on the voice loop. */
const namesIt = (text: string) => ASCII.test(text) ? NAMES_IT.test(text) : /vault/i.test(text.normalize('NFKD')) && NAMES_IT.test(plain(text));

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
/** A wait lasts at most this many of the user's turns: eight for a name or a value, four for more of it. */
const LONGEST_WAIT = 12;
/** Turns withheld once stay so, also when the turn with the command has left the live conversation. */
const withheldTurns = new WeakMap<object, string>();

/** A call's turns, each cleaned on its own, in one run and only when one names the command. The user's turns
 *  after a command without a value are withheld, so give every turn there is and cut or select afterwards. */
export function cleanVaultTurns(
	items: ReadonlyArray<{ role: string; content?: string | null }>, clean: TurnsCleaner = runTurns,
): { texts: string[]; open: boolean; waiting: boolean } {
	const said = items.map((i) => (typeof i?.content === 'string' ? i.content : ''));
	const theirs = items.map((i, n) => i?.role === 'user' && !NOT_OWNER_WORDS.some((m) => said[n].trimStart().startsWith(m)));
	const first = said.findIndex(namesIt);
	let texts = said;
	let open = false;
	let waiting = false;
	if (first >= 0) {
		try {
			const done = clean(said.map((text, n) => [theirs[n] ? 'user' : 'other', text]));
			if (done.texts.length !== said.length || !done.texts.every((t) => typeof t === 'string')) throw new Error('unusable');
			({ texts, open, waiting } = done);
			done.withheld.forEach((hidden, n) => { if (hidden) withheldTurns.set(items[n], texts[n]); });
		} catch {
			// Which turn holds a value cannot be told: every user's turn from the first command on.
			texts = said.map((text, n) => (n >= first && (theirs[n] || namesIt(text)) ? WITHHELD : text));
			const last = said.length - 1 - [...said].reverse().findIndex(namesIt);
			open = waiting = theirs.filter((user, n) => user && n > last).length < LONGEST_WAIT;
			// Nothing waits for a value any more, so the command may be forgotten: what it hid stays hidden.
			if (!open) texts.forEach((text, n) => { if (text === WITHHELD && items[n]) withheldTurns.set(items[n], WITHHELD); });
		}
	}
	return { texts: texts.map((text, n) => withheldTurns.get(items[n]) ?? text), open, waiting };
}

/** Turns kept at most while a value is waited for, should the wait not end (the cleaning cannot be run). */
const MOST_KEPT = 200;

/** Cleans a call's turns as they come: give each new turn once, in order, and get its text. The turns before it
 *  are remembered while a value may still come, also when the live conversation is cleared or reset. */
export function turnCleaner(clean?: TurnsCleaner): (items: ReadonlyArray<{ role: string; content?: string | null }>) => string[] {
	let before: Array<{ role: string; content?: string | null }> = [];
	return (items) => {
		// The usual turn: nothing is waited for and nothing names the command.
		if (!before.length && !items.some((i) => typeof i?.content === 'string' && namesIt(i.content)))
			return items.map((i) => (typeof i?.content === 'string' ? withheldTurns.get(i) ?? i.content : ''));
		const said = [...before, ...items];
		const { texts, waiting } = cleanVaultTurns(said, clean);
		before = waiting ? said.slice(-MOST_KEPT) : [];
		return texts.slice(said.length - items.length);
	};
}
