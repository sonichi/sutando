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
/** Without the cleaner a wait ends after this many of the user's turns, as an ordinary one does at the latest, but
 *  only when the last TALK_TURNS are clearly talk: a value read out in pieces takes as long as it takes. */
const LONGEST_WAIT = 12;
const TALK_TURNS = 4;
const EVERYDAY = /\b(?:the|a|an|is|are|was|it|this|that|to|of|in|on|at|for|with|and|or|but|please|can|could|will|would|do|does|did|you|i|we|my|your|what|when|how|why|not|have|has)\b/i;
/** Words a key is spelled with. In ordinary talk they only make the wait longer. */
const SPELLING = new Set(('zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety '
	+ 'capital upper uppercase lower lowercase letter digit dash hyphen underscore dot slash next '
	+ 'alpha alfa bravo charlie delta echo foxtrot golf hotel india juliet juliett kilo lima mike november oscar papa quebec romeo sierra tango uniform victor whiskey xray yankee zulu').split(' '));
/** Chinese or Japanese talk: letters of it and marks of a sentence only, one everyday part, and nothing a key is
 *  read out with: digits, the words for letters and signs, and katakana, which spells Latin letters. */
const EAST_ASIAN_TALK = /^(?=(?:.*[\u3040-\u309f\u3400-\u9fff]){6})(?=.*(?:[的了吗嗎吧呢我你您们們请請谢謝不没沒]|什么|什麼|怎么|怎麼|可以|です|ます|ました|ください|ありがとう))[\u3005\u3040-\u309f\u3400-\u9fff\s，。、！？…；：「」,.!?]+$/u;
const EAST_ASIAN_SPELLING = /[零〇幺二两兩三四五六七八九十]|一(?![下个個些起样樣定直点點会會])|下一|大写|大寫|小写|小寫|大文字|小文字|字母|数字|數字|下划线|下劃線|横|橫|斜|次[はの]|いち|ろく|なな|はち|きゅう|ぜろ/u;
/** Three words or more, all of letters, one of them an everyday word; not a key spelled or read out in words. */
const isTalk = (text: string) => {
	if (EAST_ASIAN_TALK.test(text)) return !EAST_ASIAN_SPELLING.test(text);
	const words = text.split(/\s+/).map((w) => w.replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, '')).filter(Boolean);
	return words.every((w) => /^[\p{L}'’]+$/u.test(w)) && words.filter((w) => w.length > 1).length >= 3 && EVERYDAY.test(text)
		&& !words.some((w, n) => (w.length === 1 && !/[ai]/i.test(w)) || SPELLING.has(w.toLowerCase()) || (/^as$/i.test(w) && /^in$/i.test(words[n + 1] ?? '')));
};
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
			const since = said.filter((_text, n) => theirs[n] && n > last);
			open = waiting = since.length < LONGEST_WAIT || !since.slice(-TALK_TURNS).every(isTalk);
			// Nothing waits for a value any more, so the command may be forgotten: what it hid stays hidden.
			if (!open) texts.forEach((text, n) => { if (text === WITHHELD && items[n]) withheldTurns.set(items[n], WITHHELD); });
		}
	}
	return { texts: texts.map((text, n) => withheldTurns.get(items[n]) ?? text), open, waiting };
}

/** Turns kept at most while a value is waited for, and the command among them, should the wait not end. */
const MOST_KEPT = 200;

/** Cleans a call's turns as they come: give each new turn once, in order, and get its text. The turns before it
 *  are remembered while a value may still come, also when the live conversation is cleared or reset. */
export function turnCleaner(clean?: TurnsCleaner): (items: ReadonlyArray<{ role: string; content?: string | null }>) => string[] {
	let before: Array<{ role: string; content?: string | null }> = [];
	return (items) => {
		if (!items.length) return [];
		// The usual turn: nothing is waited for and nothing names the command.
		if (!before.length && !items.some((i) => typeof i?.content === 'string' && namesIt(i.content)))
			return items.map((i) => (typeof i?.content === 'string' ? withheldTurns.get(i) ?? i.content : ''));
		const said = [...before, ...items];
		const { texts, waiting } = cleanVaultTurns(said, clean);
		before = waiting ? said.slice(-MOST_KEPT) : [];
		const command = said.slice(0, said.length - before.length).reverse().find((i) => typeof i?.content === 'string' && namesIt(i.content));
		if (waiting && command && !before.some((i) => typeof i?.content === 'string' && namesIt(i.content))) before[0] = command;
		return texts.slice(said.length - items.length);
	};
}
